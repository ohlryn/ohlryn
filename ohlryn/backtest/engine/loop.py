"""The event-driven backtest loop.

One run walks the union timeline of every pair's candles. Within a candle the
stages resolve in a fixed order -- funding accrual, liquidation, stop losses,
entries, position adjustments, exits, grid levels, then take profits -- so that
an account-wide effect such as a cross-margin liquidation is decided before any
pair is allowed to create or increase exposure.
"""

import asyncio
import functools
import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd

from ohlryn.backtest._validation import SpecValidationError
from ohlryn.backtest.accounting import FillStyle
from ohlryn.backtest.engine.candle_cache import AFTER_CLOSE, CandleCache, build_candle_cache
from ohlryn.backtest.engine.data import (
    HistoricalDataSource,
    StrategyDataProxy,
    load_canonical_ohlcv,
)
from ohlryn.backtest.engine.market import MarketType
from ohlryn.backtest.engine.numbers import exact_number
from ohlryn.backtest.engine.orders import EntryTarget
from ohlryn.backtest.engine.parameters import auto_convert_strategy_params
from ohlryn.backtest.engine.positions import EnsemblePositionManager, PositionManager
from ohlryn.backtest.engine.repository import InMemoryRepository
from ohlryn.backtest.engine.schedule_params import build_parameter_schedule
from ohlryn.backtest.engine.sessions import normalize_session_name, strategy_history_start
from ohlryn.backtest.execution import (
    resolve_grid_entry_fill_price,
    resolve_limit_order_fill_price,
    resolve_long_entry_target_fill_price,
    resolve_order_spec,
    resolve_short_entry_target_fill_price,
    resolve_stop_loss_fill_price,
    resolve_take_profit_fill_price,
    resolve_take_profit_order,
)
from ohlryn.backtest.fx import FxRateBook
from ohlryn.backtest.risk import resolve_isolated_liquidation_price
from ohlryn.backtest.schedule import ParameterSchedule, ParameterScheduleCursor
from ohlryn.backtest.spec import (
    CostModelSpec,
    FxConversionSpec,
    InstrumentSpec,
    MarginPolicy,
    MarginSpec,
)
from ohlryn.calendar import TradingCalendar, get_calendar, is_order_eligible, session_bounds
from ohlryn.data import parse_timeframe
from ohlryn.data.equity_store import DataSources
from ohlryn.models.trade import (
    EntryCandidate,
    EntryTargetContext,
    OrderSpec,
    OrderType,
    PositionSide,
    StopLossTakeProfitContext,
    TakeProfitRequest,
    Trade,
)
from ohlryn.signal_inputs import SignalInput
from ohlryn.strategy import IStrategy, analyze_signals, entry_signals, wants_signal_exit
from ohlryn.strategy.capabilities import preflight_strategy
from ohlryn.strategy.portfolio_execution import portfolio_execution, require_one_execution
from ohlryn.strategy.schedule_metadata import (
    resolve_parameter_contracts,
    runtime_only_schedule_keys,
)
from ohlryn.strategy_data import IMMEDIATE, NEXT_SESSION_OPEN
from ohlryn.warmup import DEFAULT_WARMUP_BARS

logger = logging.getLogger(__name__)

# The reason a position closed because the run's candles ended. It is a fact
# about the data, not a decision the strategy made, and the two have to be
# distinguishable in the published trade record.
END_OF_DATA_EXIT = "end_of_data"


def _runtime_candle_frame(
    frame: pd.DataFrame,
    pair: str,
    timeframe: str,
    pair_market_map: Mapping[str, tuple[MarketType, str]],
    *,
    session_bars: bool = False,
) -> pd.DataFrame:
    """Map a daily session candle to the session open it executes at.

    A stock's daily date label, or a candle built per NYSE session from finer
    ones (``session_bars``). The source frame and its fingerprint keep their
    original date. This copy is only the simulation clock. Its signal is
    consumed from the prior row, after that row's session has closed.
    """
    if frame.empty:
        return frame
    stock = pair_market_map[pair][0] is MarketType.STOCK
    if not session_bars and (not stock or parse_timeframe(timeframe) != timedelta(days=1)):
        return frame
    calendar = get_calendar("nyse_rth")
    kept: list[int] = []
    opens: list[datetime] = []
    available: list[datetime] = []
    for index, source_time in enumerate(frame["date"]):
        bounds = session_bounds(calendar, pd.Timestamp(source_time).date())
        if bounds is not None:
            kept.append(index)
            opens.append(bounds.opens_at.astimezone(UTC))
            available.append(bounds.closes_at.astimezone(UTC))
    result = frame.iloc[kept].copy()
    result["source_timestamp"] = result["date"]
    result["available_at"] = pd.DatetimeIndex(available, tz="UTC")
    result["session_low"] = result["low"]
    result["session_high"] = result["high"]
    # The current day's range is not known when its opening auction executes.
    # Signals still see prior completed rows in the source/analyzed frame.
    result["low"] = result["open"]
    result["high"] = result["open"]
    result["date"] = pd.DatetimeIndex(opens, tz="UTC")
    result.index = pd.DatetimeIndex(result["date"])
    result.index.name = None
    return result


def _after_close_fills(
    frame: pd.DataFrame, *, market: pd.DataFrame, calendar: TradingCalendar, timeframe: str
) -> pd.DataFrame:
    """Add a fill row where a candle closes after its calendar does.

    A decision on such a candle -- the last of a session -- would otherwise
    wait for the next candle, at the next session's open. With
    ``after_close_fill: immediate`` it fills on the first market candle at or
    after the close, before that next candle: the row opens there at that
    candle's open, carries no signal of its own, and is where the strategy acts
    on the candle that closed. The next candle reads this row's empty signal,
    so nothing is acted on twice.
    """

    if frame.empty or market.empty:
        return frame
    opens = pd.DatetimeIndex(frame["date"])
    closes = (
        pd.DatetimeIndex(frame["available_at"])
        if "available_at" in frame.columns
        else opens + parse_timeframe(timeframe)
    )
    market_opens = pd.DatetimeIndex(market["date"])
    market_prices = market["open"].to_numpy(dtype=np.float64)
    fills: list[tuple[pd.Timestamp, float]] = []
    for row, close in enumerate(closes):
        following = opens[row + 1] if row + 1 < len(opens) else None
        if following is not None and close >= following:
            continue
        if is_order_eligible(calendar, close.to_pydatetime()):
            continue
        at = int(market_opens.searchsorted(close))
        if at == len(market_opens) or (following is not None and market_opens[at] >= following):
            continue
        fills.append((market_opens[at], float(market_prices[at])))
    if not fills:
        return frame
    prices = [price for _at, price in fills]
    added = pd.DataFrame(
        {
            "date": [at for at, _price in fills],
            "open": prices,
            "high": prices,
            "low": prices,
            "close": prices,
            AFTER_CLOSE: True,
        },
        index=pd.DatetimeIndex([at for at, _price in fills]),
    )
    result = pd.concat([frame, added]).sort_index(kind="stable")
    result[AFTER_CLOSE] = result[AFTER_CLOSE].astype("boolean").fillna(False).astype(bool)
    return result


def _managed_after_close(cache: CandleCache, key: tuple[str, str], index: int) -> bool:
    """Whether the candle row ``index`` reads was managed on a fill row after its close.

    That row and this one read the same closed candle, and a management
    callback is asked once per closed candle, as the live driver asks it.
    """

    previous = cache.prev_valid[key][index]
    return previous >= 0 and bool(cache.after_close[key][previous])


def _resolve_entry_target_fill_price(
    signal: EntryTarget,
    side: PositionSide,
    open_price: float,
    low_price: float,
    high_price: float,
) -> float | None:
    """Resolve the side-mirrored canonical entry target contracts."""
    if side is PositionSide.LONG:
        return resolve_long_entry_target_fill_price(
            trigger_price=signal.target_price,
            open_price=open_price,
            low_price=low_price,
            high_price=high_price,
        )
    return resolve_short_entry_target_fill_price(
        trigger_price=signal.target_price,
        open_price=open_price,
        low_price=low_price,
        high_price=high_price,
    )


def _as_utc(value: datetime) -> datetime:
    """Read a naive run bound as UTC."""
    timestamp = pd.Timestamp(value)
    if timestamp.tz is None:
        timestamp = timestamp.tz_localize("UTC")
    else:
        timestamp = timestamp.tz_convert("UTC")
    return timestamp.to_pydatetime()


def _freeze_param_value(value: Any) -> Any:
    """Turn a nested JSON parameter into a deterministic hashable variant key."""
    if isinstance(value, dict):
        return tuple(sorted((key, _freeze_param_value(item)) for key, item in value.items()))
    if isinstance(value, list):
        return tuple(_freeze_param_value(item) for item in value)
    return value


def _variant_key(keys: list[str], params: dict) -> tuple:
    return tuple((key, _freeze_param_value(params[key])) for key in keys)


def _parameter_schedule(strategy: IStrategy, strategy_id: str) -> ParameterSchedule:
    schedule = build_parameter_schedule(
        strategy.param_schedule,
        strategy_id=strategy_id,
        indicator_param_keys=getattr(strategy, "indicator_param_keys", ()),
        parameter_contracts=resolve_parameter_contracts(type(strategy)),
    )
    require_one_execution(strategy, (entry.parameters for entry in schedule.entries))
    return schedule


def _declares_own(cls: type, name: str) -> bool:
    """Whether ``cls`` overrides ``name`` rather than inheriting the contract default.

    The base-most class in the MRO that defines the name is the contract's own
    default implementation, whichever base a strategy derives from. Comparing
    against one specific base class instead would misread every strategy that
    derives from a different one.
    """
    return sum(1 for klass in cls.__mro__ if name in klass.__dict__) > 1


def elapsed_time(func):
    def wrapper(*args, **kwargs):
        start_time = time.time()
        result = func(*args, **kwargs)
        logger.debug(f"{func.__name__} elapsed: {time.time() - start_time:.3f}s")
        return result

    return wrapper


@dataclass
class StrategyRun:
    """One strategy and the pairs it trades within a run."""

    timeframe: str
    pairs: list[str]
    strategy_cls: type[IStrategy]
    # Values are assigned onto the strategy after being narrowed to the types
    # its class declares, so a mapping the strategy keys by integer survives a
    # document format that can only spell keys as text.
    strategy_params: dict | None = None
    pair_params: dict[str, dict] | None = None
    # Named signal filters. Resolving a name into a function is not part of this
    # contract and no capability provides it, so a run that states a non-empty
    # list here is refused when it is built rather than run with the names
    # ignored. A strategy that filters does so inside the signal callbacks it
    # already owns.
    filters: list[tuple[str, str]] | None = None
    capital_weight: float = 1.0
    strategy_id: str | None = None
    # The venue is the source of truth; the asset class follows from it. Both
    # may differ per strategy in a run that spans markets. When left unset the
    # run-level values apply.
    exchange: str | None = None
    market_type: MarketType | None = None
    # Which sessions this strategy's candles are drawn from. Stated here because
    # choosing when to act is the strategy's job: one strategy may work a
    # market's regular hours while another works what is left of the same
    # instrument's day. Left unset, the pair's own profile applies unchanged.
    calendar: str | None = None
    # Where the stop and the target are enforced live. A locally watched one
    # acts only inside ``calendar``; one resting at the venue fires on any
    # market candle, whatever the strategy's calendar says.
    stop_loss_placement: str = "local"
    take_profit_placement: str = "local"
    informative_timeframes: tuple[str, ...] = ()
    required_history_bars: int | dict[str, int] = DEFAULT_WARMUP_BARS
    # The symbols whose dividends the strategy declared it reads.
    dividends: tuple[str, ...] = ()
    # The macro series it declared it reads, as SOURCE:CODE:CADENCE.
    macro: tuple[str, ...] = ()
    # Declarations shared by live and historical signal reads.
    signal_inputs: tuple[SignalInput, ...] = ()
    # Finer candles its daily candles are built from, one per session of its
    # calendar, on a market that trades around the clock. They price the
    # instrument too.
    session_bars_from: str | None = None
    # When a decision on the last candle of a session fills: the next
    # session's open, or the first market candle after the close.
    after_close_fill: str = NEXT_SESSION_OPEN


def _stake_for_quantity(quantity: float, position: Trade, price: float) -> float:
    """The stake a quantity of one position is worth at a price.

    The inverse of the sizing the executor applies, so a reduce stated as a
    quantity reduces that quantity. Both directions carry the contract
    multiplier, or a take profit on a two-unit contract would close half of
    what it asked for.
    """

    return (quantity * price * position.multiplier) / position.leverage


class Backtester:
    """Run one or more strategies over a shared account and timeline."""

    def __init__(
        self,
        start_date: datetime,
        end_date: datetime,
        strategy_runs: list[StrategyRun],
        *,
        data_dir,
        market_type: MarketType | str,
        exchange: str,
        initial_capital: float,
        commission_rate: float,
        slippage_rate: float,
        margin_mode: MarginPolicy | str,
        maintenance_margin_rate: float,
        apply_funding_fee: bool,
        pair_session_map: dict[str, str],
        account_margin: MarginSpec | None = None,
        instruments: Sequence[InstrumentSpec] | None = None,
        settlement_currency: str | None = None,
        fx_conversion: FxConversionSpec | None = None,
        portfolio_margin: bool = False,
        data_provider: HistoricalDataSource | None = None,
        pair_market_map: dict[str, tuple[MarketType, str]] | None = None,
        strategy_cost_models: Mapping[str, CostModelSpec] | None = None,
        data_sources: DataSources | None = None,
    ):
        self._constructor_arguments = {
            key: value for key, value in locals().items() if key != "self"
        }
        self.strategy_runs = strategy_runs
        self.end_date = end_date
        self.start_date = start_date
        margin_mode = MarginPolicy(margin_mode)
        if account_margin is not None and account_margin.policy is not margin_mode:
            raise ValueError("account_margin policy must match margin_mode")
        if margin_mode is MarginPolicy.CASH and account_margin is None:
            # A cash account's permissions are fixed by the policy itself;
            # without them the executor would fall back to the permissive
            # margin default and fill a short or a leveraged entry.
            account_margin = MarginSpec(MarginPolicy.CASH)
        self.margin_mode = margin_mode
        self._cross_liquidation_pending = False
        self._active_market_pairs: set[str] | None = None
        self._active_market_timeframes: set[tuple[str, str]] | None = None
        self._signal_market_time: datetime | None = None
        self.maintenance_margin_rate = maintenance_margin_rate
        # Portfolio margin lets collateral in one instrument support margin in
        # another, so a long spot and short perpetual on the same underlying net
        # out at liquidation. Off by default, which values the two legs as
        # separate accounts and never nets a hedge; a delta-neutral basis run
        # has to opt in explicitly.
        self.portfolio_margin = portfolio_margin
        market_type = MarketType(market_type)
        self.market_type = market_type
        self._strategy_cost_models = dict(strategy_cost_models or {})
        self._default_apply_funding_fee = apply_funding_fee
        self._apply_funding_fee = self._default_apply_funding_fee or any(
            model.funding.enabled for model in self._strategy_cost_models.values()
        )
        # Asked of each strategy's own model: a run-wide default that every
        # strategy overrides charges nobody.
        if margin_mode is MarginPolicy.CASH and any(
            self.funding_enabled_for(run.strategy_id or f"strategy_{index}")
            for index, run in enumerate(strategy_runs)
        ):
            raise ValueError("a cash account settles no funding; disable funding in its cost model")
        self.repository = InMemoryRepository()
        # Without an explicit override, each pair takes its (asset class, venue)
        # from the strategy that trades it, falling back to the run-level pair.
        if pair_market_map is None:
            pair_market_map = {
                pair: (run.market_type or market_type, run.exchange or exchange)
                for run in strategy_runs
                for pair in run.pairs
            }
        self.pair_market_map = pair_market_map
        # The calendar profile of every pair is stated by the caller. Deriving
        # it here would put a venue-to-session policy inside the engine and let
        # an unstated pair silently trade a different timeline.
        run_pairs = {pair for run in strategy_runs for pair in run.pairs}
        missing = sorted(run_pairs - set(pair_session_map))
        if missing:
            raise ValueError(f"pair_session_map is missing a calendar profile for {missing}")
        pair_session_map = {
            pair: normalize_session_name(calendar_id)
            for pair, calendar_id in pair_session_map.items()
        }
        self.pair_session_map = pair_session_map
        # What each strategy actually reads. A strategy may narrow its pair's
        # profile; two on one instrument may narrow it differently, which is a
        # statement about when each acts rather than about the market.
        self.strategy_session_map = {
            (pair, run.strategy_id or f"strategy_{index}"): normalize_session_name(
                run.calendar if run.calendar is not None else pair_session_map[pair]
            )
            for index, run in enumerate(strategy_runs)
            for pair in run.pairs
        }
        # Protections the strategy watches itself act only in its own session;
        # one resting at the venue fills on any market candle.
        self._watched_stop = {
            (pair, run.strategy_id or f"strategy_{index}"): run.stop_loss_placement == "local"
            for index, run in enumerate(strategy_runs)
            for pair in run.pairs
        }
        # The strategies whose decisions on a session's last candle fill after
        # the close rather than at the next session's open.
        self._fills_after_close = {
            run.strategy_id or f"strategy_{index}"
            for index, run in enumerate(strategy_runs)
            if run.after_close_fill == IMMEDIATE
        }
        # The finer candles each session-candle strategy is built from.
        self._session_sources = {
            run.strategy_id or f"strategy_{index}": run.session_bars_from
            for index, run in enumerate(strategy_runs)
            if run.session_bars_from is not None
        }
        self._watched_target = {
            (pair, run.strategy_id or f"strategy_{index}"): run.take_profit_placement == "local"
            for index, run in enumerate(strategy_runs)
            for pair in run.pairs
        }
        self._strict_market_orders = (
            fx_conversion is not None
            or any(mt is MarketType.STOCK for mt, _venue in pair_market_map.values())
            or any(
                calendar != pair_session_map[pair]
                for (pair, _strategy_id), calendar in self.strategy_session_map.items()
            )
        )
        # The shared source is bounded by the instrument's market calendar.
        # Strategy calendars apply only in the strategy-scoped proxy.
        shared_session_map = dict(pair_session_map)
        if data_provider is not None:
            # The stated profiles govern, whoever loads the candles. Without
            # this an injected source keeps its own map and a pair the caller
            # declared as session-bound would trade around the clock.
            data_provider.pair_session_map = shared_session_map
        self.data_provider = data_provider or HistoricalDataSource(
            start_date=_as_utc(start_date),
            end_date=_as_utc(end_date),
            data_dir=data_dir,
            market_type=market_type,
            exchange=exchange,
            pair_market_map=pair_market_map,
            pair_session_map=shared_session_map,
            data_sources=data_sources,
        )
        # Injected in-memory providers need the run's traded-pair identity too;
        # their source map may start empty even while candles are already loaded.
        self.data_provider.traded_pairs = frozenset(run_pairs)
        self.fx_book = (
            FxRateBook(fx_conversion, data_dir=data_dir) if fx_conversion is not None else None
        )

        strategy_weights: dict[str, float] = {}
        self.strategy_map: dict[tuple[str, str], IStrategy] = {}
        self.pair_strategies: dict[str, list[str]] = {}
        # Portfolio strategies whose cycle could not be decided, and the
        # rebalance before which it would come out the same way again.
        self.portfolio_undecided_until: dict[str, datetime] = {}
        self.strategies: list[IStrategy] = []
        all_pairs: set[str] = set()

        # Replaced once the real executor exists below.
        placeholder_executor: PositionManager | None = None

        for i, strategy_run in enumerate(strategy_runs):
            strategy_id = strategy_run.strategy_id or f"strategy_{i}"
            strategy_weights[strategy_id] = strategy_run.capital_weight

            run_source = (
                strategy_run.market_type or market_type,
                strategy_run.exchange or exchange,
            )
            proxy = StrategyDataProxy(
                self.data_provider,
                strategy_run.calendar,
                run_source,
                timeframes=(strategy_run.timeframe, *strategy_run.informative_timeframes),
                dividends=strategy_run.dividends,
                macro=strategy_run.macro,
                signal_inputs=strategy_run.signal_inputs,
                session_bars_from=strategy_run.session_bars_from,
                signal_at_limit=lambda: self._signal_market_time,
            )

            strategy_instance = strategy_run.strategy_cls(
                timeframe=strategy_run.timeframe,
                data_provider=proxy,
                trade_executor=placeholder_executor,  # type: ignore[arg-type]
                filters=strategy_run.filters,
                repository=self.repository,
            )
            if strategy_run.strategy_params:
                strategy_params = auto_convert_strategy_params(
                    strategy_instance, strategy_run.strategy_params
                )
                for key, value in strategy_params.items():
                    setattr(strategy_instance, key, value)

            vars(strategy_instance)["_configured_parameter_keys"] = tuple(
                strategy_run.strategy_params or {}
            )
            pair_params = strategy_run.pair_params or {}
            if (
                strategy_run.after_close_fill == IMMEDIATE
                and strategy_instance.portfolio_rebalance_enable
            ):
                raise ValueError(
                    f"strategy {strategy_id!r}: after_close_fill 'immediate' fills a decision on "
                    "a session's last candle; a portfolio target orders on its own schedule"
                )
            if pair_params and strategy_instance.portfolio_rebalance_enable:
                raise ValueError("portfolio targets require one strategy configuration")
            base_used = False
            for pair in strategy_run.pairs:
                if pair in pair_params:
                    # A pair with its own overrides gets its own instance.
                    pair_proxy = StrategyDataProxy(
                        self.data_provider,
                        strategy_run.calendar,
                        run_source,
                        timeframes=(strategy_run.timeframe, *strategy_run.informative_timeframes),
                        dividends=strategy_run.dividends,
                        macro=strategy_run.macro,
                        signal_inputs=strategy_run.signal_inputs,
                        session_bars_from=strategy_run.session_bars_from,
                        signal_at_limit=lambda: self._signal_market_time,
                    )
                    pair_instance = strategy_run.strategy_cls(
                        timeframe=strategy_run.timeframe,
                        data_provider=pair_proxy,
                        trade_executor=placeholder_executor,  # type: ignore[arg-type]
                        filters=strategy_run.filters,
                        repository=self.repository,
                    )
                    # Base parameters first, then the pair's own overrides.
                    merged = {**(strategy_run.strategy_params or {}), **pair_params[pair]}
                    merged = auto_convert_strategy_params(pair_instance, merged)
                    for key, value in merged.items():
                        setattr(pair_instance, key, value)
                    self.strategies.append(pair_instance)
                    self.strategy_map[(pair, strategy_id)] = pair_instance
                else:
                    base_used = True
                    self.strategy_map[(pair, strategy_id)] = strategy_instance
                self.pair_strategies.setdefault(pair, []).append(strategy_id)
                all_pairs.add(pair)

            if base_used or not pair_params:
                self.strategies.append(strategy_instance)

        # Pair iteration order changes results. When capital runs short the
        # pair handled first takes the entry and the rest cannot, and a ranking
        # strategy has its tie-breaks decided by collection order. Iterating a
        # set would follow string hash order, which varies with the hash seed
        # and makes the same input answer differently between runs. Sorting
        # removes the dependency on both input order and hash seed.
        self.pairs = sorted(all_pairs)

        # Funding is an observed settlement series. Opening it here distinguishes
        # a present-but-empty series (no settlement in the run window) from a
        # missing input before the loop can render either state as a zero rate.
        if self._apply_funding_fee:
            for pair in self.pairs:
                if ":" in pair:
                    self.data_provider.load_funding_rate(pair)

        # A declared registry has to cover everything the run trades. Refusing
        # here rather than at the first fill keeps a pair the document never
        # declared from reaching the ledger under invented metadata, which is
        # the whole reason the registry is handed over.
        if instruments is not None:
            undeclared = sorted(set(self.pairs) - {instrument.id for instrument in instruments})
            if undeclared:
                raise ValueError(f"the instrument registry declares nothing for {undeclared}")
        self.executor = EnsemblePositionManager(
            initial_capital=initial_capital,
            commission_rate=commission_rate,
            slippage_rate=slippage_rate,
            market_type=market_type,
            repository=self.repository,
            strategy_weights=strategy_weights,
            strategy_cost_models=self._strategy_cost_models,
            account_margin=account_margin,
            instruments=instruments,
            settlement_currency=settlement_currency,
            fx_conversion=fx_conversion,
            fx_book=self.fx_book,
        )
        self.account_margin = self.executor.account_margin
        for strategy in self.strategies:
            strategy.executor = self.executor

        for i, strategy_run in enumerate(strategy_runs):
            sid = strategy_run.strategy_id or f"strategy_{i}"
            for pair in strategy_run.pairs:
                if (pair, sid) in self.strategy_map:
                    self.strategy_map[(pair, sid)].strategy_id = sid

        # The check is on the built instance and not on the class, because only
        # the instance carries what the constructor was handed. It runs here,
        # below injection and above the walk, so a strategy needing a capability
        # this runtime does not provide is refused rather than run with that
        # part of its behaviour dropped in silence.
        for strategy in self.strategies:
            preflight_strategy(strategy)

        # Detect which strategies rank candidates or place grid levels.
        self._has_ranking: dict[str, bool] = {}
        self._has_grid: dict[str, bool] = {}
        for i, strategy_run in enumerate(strategy_runs):
            strategy_id = strategy_run.strategy_id or f"strategy_{i}"
            sample_strategy = self.strategy_map[(strategy_run.pairs[0], strategy_id)]
            has_custom_rank = _declares_own(type(sample_strategy), "rank_candidates")
            has_max_open = getattr(sample_strategy, "max_open_trades", None) is not None
            self._has_ranking[strategy_id] = has_custom_rank or has_max_open
            self._has_grid[strategy_id] = _declares_own(type(sample_strategy), "grid_entries")

    @property
    def applies_funding_fee(self) -> bool:
        """Whether this run charges funding against the positions it holds open."""
        return self._apply_funding_fee

    @property
    def closes_ended_pairs(self) -> bool:
        """Whether a pair whose candles end is closed at its last mark on the next step.

        A run with no stock, no FX conversion and every strategy on its
        instrument's calendar does; a strict-market run holds the position, as
        no venue would close it for missing data.
        """
        return not self._strict_market_orders

    def funding_enabled_for(self, strategy_id: str) -> bool:
        """Whether one strategy accrues funding under its own cost model."""

        model = self._strategy_cost_models.get(strategy_id)
        return self._default_apply_funding_fee if model is None else bool(model.funding.enabled)

    def _count_open_trades(self, strategy_id: str) -> int:
        """How many positions this strategy currently holds."""
        count = 0
        for _pair, sid, _position in self.executor.get_all_positions():
            if sid == strategy_id:
                count += 1
        return count

    def _entry_target_context(
        self,
        strategy: IStrategy,
        current_time: datetime,
        pair: str,
        market_price: float,
        candle_open: float,
    ) -> EntryTargetContext:
        """Build the only market-data input supplied to an entry-target callback."""
        if isinstance(strategy.dp, StrategyDataProxy):
            strategy.dp._set_market_time(current_time)
        return EntryTargetContext(
            time=current_time,
            pair=pair,
            market_price=market_price,
            candle_open=candle_open,
        )

    async def _collect_entry_candidate(
        self,
        current_time: datetime,
        pair: str,
        strategy_id: str,
        strategy: IStrategy,
        prev_enter_long: int,
        prev_enter_short: int,
        prev_enter_tag: str | None,
        target_price: float,
        candle_open: float,
        low_price: float,
        high_price: float,
    ) -> EntryCandidate | None:
        """Collect an entry signal as a candidate. Ranking strategies only."""
        for signal_val, side, entry_target_fn in [
            (prev_enter_long, PositionSide.LONG, strategy.long_entry_target),
            (prev_enter_short, PositionSide.SHORT, strategy.short_entry_target),
        ]:
            if signal_val != 1:
                continue
            if side == PositionSide.SHORT and not strategy.can_short:
                continue

            enter_tag = prev_enter_tag
            signal_result = await entry_target_fn(
                self._entry_target_context(strategy, current_time, pair, target_price, candle_open),
                enter_tag,
            )

            # The callback may answer with a candidate directly.
            if isinstance(signal_result, EntryCandidate):
                candidate = signal_result
                candidate.strategy_id = strategy_id
                fill_price = _resolve_entry_target_fill_price(
                    EntryTarget(candidate.entry_price),
                    side,
                    target_price,
                    low_price,
                    high_price,
                )
                if fill_price is not None:
                    candidate.entry_price = fill_price
                    return candidate
                continue

            signal = EntryTarget.from_result(signal_result, default_tag=enter_tag)
            fill_price = (
                _resolve_entry_target_fill_price(signal, side, target_price, low_price, high_price)
                if signal
                else None
            )
            if fill_price is not None:
                return EntryCandidate(
                    pair=pair,
                    strategy_id=strategy_id,
                    side=side,
                    entry_price=fill_price,
                    tag=signal.tag if signal.tag else enter_tag,
                )
        return None

    def _resolve_strategy_id(self, pair: str, strategy_id: str | None) -> str:
        """Fall back to the first strategy registered for the pair."""
        if strategy_id is not None:
            return strategy_id
        sids = self.pair_strategies.get(pair, [])
        assert sids, f"No strategy registered for pair: {pair}"
        return sids[0]

    def _get_strategy(self, pair: str, strategy_id: str) -> IStrategy:
        return self.strategy_map[(pair, strategy_id)]

    async def _spec_fill_price(
        self,
        strategy: IStrategy,
        spec: OrderSpec,
        *,
        buying: bool,
        open_price: float,
        bounds: tuple[float, float] | None,
        label: str,
    ) -> float | None:
        """Where the order a strategy asked for filled this candle, or ``None``.

        The default answer is a market order, and a market order fills where
        this candle already said it would -- so a strategy that does not
        override the callback moves nothing. A limit is a level, and whether
        the candle reached it is the only question a candle can answer about
        one; ``None`` means it did not, and the trade does not happen.

        How long that limit rests, how often it is re-placed and whether it
        gives up and takes the market are read by the live driver and not
        here: they are measured in seconds inside a candle, which is a
        resolution this engine does not have and does not pretend to. The one
        it must not ignore is the fallback, and
        :attr:`~ohlryn.backtest.execution.ResolvedOrder.candle_level` is where
        that is decided rather than here.
        """

        limit_price = resolve_order_spec(spec, label=label).candle_level
        if limit_price is None:
            return open_price
        if bounds is None:
            raise SpecValidationError(
                f"{label} asked for a limit order, but this entry resolves no candle range "
                "to answer whether the level traded"
            )
        low, high = bounds
        return resolve_limit_order_fill_price(
            buying=buying,
            limit_price=exact_number(limit_price),
            open_price=exact_number(open_price),
            low_price=exact_number(low),
            high_price=exact_number(high),
        )

    async def _entry_order_price(
        self,
        *,
        current_time: datetime,
        pair: str,
        strategy_id: str,
        side: PositionSide,
        price: float,
        tag: str | None,
        bounds: tuple[float, float] | None,
    ) -> float | None:
        """The price this entry reaches the market at, or ``None`` if it does not.

        Resolved here rather than inside ``open_position`` so that the caller
        holds the answer: every entry site carries the filled price forward as
        the candle's working price for later stages, and a limit that filled
        away from the open has to be that number rather than the one the
        strategy was offered.
        """

        strategy = self._get_strategy(pair, strategy_id)
        return await self._spec_fill_price(
            strategy,
            await strategy.get_entry_order(
                current_time=current_time,
                pair=pair,
                price=price,
                side=side,
                retry_count=0,
                tag=tag,
            ),
            buying=side is PositionSide.LONG,
            open_price=price,
            bounds=bounds,
            label=f"{pair} entry order",
        )

    async def _close_chosen_position(
        self,
        *,
        pair: str,
        price: float,
        current_time: datetime,
        strategy_id: str,
        tag: str | None,
        bounds: tuple[float, float] | None,
    ) -> Trade | None:
        """Close a position because the strategy decided to, letting it choose how.

        Only an exit the strategy chose asks. A stop, a take profit, a
        liquidation, a delisting and the end of the data all close a position
        without the strategy deciding to, and offering an order choice there
        would let a limit that never traded keep a position the run has already
        established it cannot hold.
        """

        position = self.executor.get_position(pair, strategy_id=strategy_id)
        if position is None:
            return None
        strategy = self._get_strategy(pair, strategy_id)
        fill_price = await self._spec_fill_price(
            strategy,
            await strategy.get_exit_order(
                current_time=current_time,
                trade=position,
                price=price,
                side=position.side,
                retry_count=0,
                tag=tag,
            ),
            buying=position.side is PositionSide.SHORT,
            open_price=price,
            bounds=bounds,
            label=f"{pair} exit order",
        )
        if fill_price is None:
            return None
        return await self.close_position(
            pair=pair,
            price=fill_price,
            current_time=current_time,
            strategy_id=strategy_id,
            tag=tag,
        )

    async def open_position(
        self,
        current_time: datetime,
        pair: str,
        side: PositionSide,
        price: float,
        strategy_id: str | None = None,
        tag: str | None = None,
        stake_amount: float | None = None,
        quantity: float | None = None,
    ) -> Trade | None:
        strategy_id = self._resolve_strategy_id(pair, strategy_id)
        strategy = self._get_strategy(pair, strategy_id)
        if stake_amount is None:
            stake_amount = await strategy.custom_stake_amount(
                current_time=current_time,
                pair=pair,
                side=side,
                current_rate=price,
            )
        if stake_amount is None or pd.isna(stake_amount) or np.isinf(stake_amount):
            logger.info("%s: %s stake_amount is None or nan: %s", current_time, pair, stake_amount)
            return None

        # The account as this entry was sized against it, read before the
        # entry's own fee moves the cash.
        account_capital = self.executor.current_capital
        try:
            account_unrealized: float | None = self.executor.get_equity() - account_capital
        except SpecValidationError:
            # An FX account without a mark for every open position cannot be
            # valued; the realized capital still stands.
            account_unrealized = None
        capital_weight = getattr(self.executor, "strategy_weights", {}).get(strategy_id, 1.0)

        trade = await self.executor.open_position(
            pair=pair,
            side=side,
            price=price,
            timestamp=current_time,
            stake_amount=stake_amount,
            leverage=strategy.custom_leverage,
            tag=tag,
            strategy_id=strategy_id,
            **({"quantity": quantity} if quantity is not None else {}),
        )
        if trade is not None:
            trade.entry_account_capital = account_capital
            trade.entry_account_unrealized_pnl = account_unrealized
            trade.entry_capital_weight = capital_weight
            custom_stop_loss = await strategy.custom_stop_loss(
                current_time=current_time,
                trade=trade,
                current_rate=price,
                side=side,
                context=StopLossTakeProfitContext.INITIAL_ENTRY,
            )
            if custom_stop_loss:
                trade.stop_loss = custom_stop_loss
                trade.initial_stop_loss = custom_stop_loss
            custom_take_profit = await strategy.custom_take_profit(
                current_time=current_time,
                trade=trade,
                current_rate=price,
                side=side,
                context=StopLossTakeProfitContext.INITIAL_ENTRY,
            )
            if custom_take_profit:
                request = TakeProfitRequest.from_result(custom_take_profit)
                resolve_take_profit_order(
                    request.order_type, at_venue=not self._watched_target[(pair, strategy_id)]
                )
                trade.take_profit_request = request
        return trade

    async def close_position(
        self,
        pair: str,
        price: float,
        current_time: datetime,
        strategy_id: str | None = None,
        tag: str | None = None,
        fill_style: FillStyle = FillStyle.MARKET,
    ) -> Trade | None:
        strategy_id = self._resolve_strategy_id(pair, strategy_id)
        trade = await self.executor.close_position(
            fill_style=fill_style,
            pair=pair,
            price=price,
            current_time=current_time,
            tag=tag,
            strategy_id=strategy_id,
        )
        if trade is not None:
            strategy = self._get_strategy(pair, strategy_id)
            await strategy.after_close_position(current_time=current_time, pair=pair, trade=trade)
        return trade

    async def _settle_pending_daily_protection(
        self,
        position: Trade,
        current_time: datetime,
        open_price: float,
        strategy_id: str,
    ) -> bool:
        """Execute a daily-range trigger at the next real market open."""
        pending = position.get_custom_data("_daily_protection_pending")
        if pending is None:
            return False
        position.custom_data.pop("_daily_protection_pending", None)
        if pending["kind"] == "stop_loss":
            closed = await self.close_position(
                pair=position.pair,
                price=open_price,
                current_time=current_time,
                strategy_id=strategy_id,
                tag="stop_loss",
            )
            if closed is not None:
                closed.set_custom_data("protection_observed_at", pending["observed_at"])
            return True

        request = position.take_profit_request
        if request is None:
            return True
        fill_style = FillStyle.MARKET
        if request.order_type is OrderType.LIMIT:
            resolve_take_profit_order(
                request.order_type, at_venue=not self._watched_target[(position.pair, strategy_id)]
            )
            # The prior session reached a resting limit. At the next accounting
            # point use its limit, never a later open through that limit.
            open_price = request.price
            fill_style = FillStyle.RESTING_LIMIT
        quantity = position.current_amount
        if request.percent is not None:
            quantity *= request.percent
        elif request.amount is not None:
            quantity = min(quantity, request.amount)
        tag = request.tag or "take_profit"
        if quantity >= position.current_amount:
            closed = await self.close_position(
                pair=position.pair,
                price=open_price,
                current_time=current_time,
                strategy_id=strategy_id,
                tag=tag,
                fill_style=fill_style,
            )
            if closed is not None:
                closed.set_custom_data("protection_observed_at", pending["observed_at"])
        else:
            await self.executor.adjust_position(
                pair=position.pair,
                stake_amount=-1,
                price=open_price,
                timestamp=current_time,
                strategy_id=strategy_id,
                quantity=quantity,
                tag=tag,
                fill_style=fill_style,
            )
            position.take_profit_request = None
            position.set_custom_data("protection_observed_at", pending["observed_at"])
        return True

    async def _handle_stop_loss(
        self,
        current_time: datetime,
        current_position: Trade,
        low_price: float,
        high_price: float,
        target_price: float,
        strategy_id: str | None = None,
        refresh: bool = True,
    ) -> bool:
        """Answer whether the stop was hit and the position closed."""
        strategy_id = self._resolve_strategy_id(current_position.pair, strategy_id)
        if refresh:
            await self._refresh_stop_loss(current_time, current_position, target_price, strategy_id)

        stop_loss = current_position.stop_loss
        # A non-positive stop never triggers. Guard here because the canonical
        # resolver rejects a non-positive trigger outright.
        if stop_loss is None or stop_loss <= 0:
            return False

        # The canonical resolver owns trigger and gap fill semantics.
        fill_price = resolve_stop_loss_fill_price(
            side=current_position.side,
            trigger_price=exact_number(stop_loss),
            open_price=exact_number(target_price),
            low_price=exact_number(low_price),
            high_price=exact_number(high_price),
        )
        if fill_price is None:
            return False
        await self.close_position(
            pair=current_position.pair,
            price=fill_price,
            current_time=current_time,
            strategy_id=strategy_id,
            tag="stop_loss",
        )
        return True

    async def _refresh_stop_loss(
        self,
        current_time: datetime,
        current_position: Trade,
        target_price: float,
        strategy_id: str,
    ) -> None:
        """Ask the strategy for the position's stop, without acting on it."""
        strategy = self._get_strategy(current_position.pair, strategy_id)
        custom_stop_loss = await strategy.custom_stop_loss(
            current_time=current_time,
            trade=current_position,
            current_rate=target_price,
            side=current_position.side,
            context=StopLossTakeProfitContext.UPDATE,
        )
        if custom_stop_loss:
            current_position.stop_loss = custom_stop_loss

    async def _handle_take_profit(
        self,
        current_time: datetime,
        current_position: Trade,
        low_price: float,
        high_price: float,
        target_price: float,
        strategy_id: str | None = None,
        submitted_only: bool = False,
    ) -> bool:
        strategy_id = self._resolve_strategy_id(current_position.pair, strategy_id)
        strategy = self._get_strategy(current_position.pair, strategy_id)
        executed_any = False

        while current_position.is_open:
            tp_res = (
                None
                if submitted_only
                else await strategy.custom_take_profit(
                    current_time=current_time,
                    trade=current_position,
                    current_rate=target_price,
                    side=current_position.side,
                    context=StopLossTakeProfitContext.UPDATE,
                )
            )

            if tp_res is None:
                # Stop once a level has filled and the next answer is empty.
                if executed_any:
                    break
                # With no fresh level and none carried over, there is nothing.
                if current_position.take_profit_request is None:
                    break
                tp_req = current_position.take_profit_request
            else:
                tp_req = TakeProfitRequest.from_result(tp_res)

            fill_style = FillStyle.MARKET
            close_price = None
            if tp_req.order_type is OrderType.LIMIT and tp_req.price > 0:
                resolve_take_profit_order(
                    tp_req.order_type,
                    at_venue=not self._watched_target[(current_position.pair, strategy_id)],
                )
                close_price = resolve_limit_order_fill_price(
                    buying=current_position.side is PositionSide.SHORT,
                    limit_price=exact_number(tp_req.price),
                    open_price=exact_number(target_price),
                    low_price=exact_number(low_price),
                    high_price=exact_number(high_price),
                )
                # A carried limit is already on the book even if the market
                # gaps through it. Only a newly marketable limit crosses.
                carried = (
                    current_position.entry_date < current_time
                    and current_position.take_profit_request == tp_req
                )
                crosses = (target_price - tp_req.price) * current_position.side.value >= 0
                fill_style = (
                    FillStyle.CROSSING_LIMIT if crosses and not carried else FillStyle.RESTING_LIMIT
                )
            elif tp_req.price > 0:
                close_price = resolve_take_profit_fill_price(
                    side=current_position.side,
                    trigger_price=exact_number(tp_req.price),
                    open_price=exact_number(target_price),
                    low_price=exact_number(low_price),
                    high_price=exact_number(high_price),
                )

            if close_price is None:
                current_position.take_profit_request = tp_req
                break

            executed_any = True

            current_position.take_profit_request = tp_req

            is_full_close = True
            reduce_stake = 0.0

            if tp_req.percent is not None:
                if tp_req.percent < 1.0:
                    is_full_close = False
                    target_amount_to_reduce = current_position.current_amount * tp_req.percent
                    reduce_stake = _stake_for_quantity(
                        target_amount_to_reduce, current_position, close_price
                    )
            elif tp_req.amount is not None:
                if tp_req.amount < current_position.current_amount:
                    is_full_close = False
                    reduce_stake = _stake_for_quantity(tp_req.amount, current_position, close_price)

            tag = tp_req.tag if tp_req.tag else "take_profit"

            if is_full_close:
                await self.close_position(
                    pair=current_position.pair,
                    price=close_price,
                    current_time=current_time,
                    strategy_id=strategy_id,
                    tag=tag,
                    fill_style=fill_style,
                )
                return True  # The position is no longer open, so the loop ends.
            else:
                order = await self.executor.adjust_position(
                    pair=current_position.pair,
                    stake_amount=-reduce_stake,
                    price=close_price,
                    timestamp=current_time,
                    tag=tag,
                    fill_style=fill_style,
                    strategy_id=strategy_id,
                )
                if order is None:
                    # The adjustment did not fill; stop rather than spin.
                    break

                custom_stop_loss = await strategy.custom_stop_loss(
                    current_time=current_time,
                    trade=current_position,
                    current_rate=close_price,
                    side=current_position.side,
                    context=StopLossTakeProfitContext.POSITION_ADJUSTMENT,
                )
                if custom_stop_loss:
                    current_position.stop_loss = custom_stop_loss

                    # The new stop may already sit inside this same candle.
                    sl_triggered = False
                    if current_position.side == PositionSide.LONG:
                        if low_price <= current_position.stop_loss:
                            sl_triggered = True
                    elif current_position.side == PositionSide.SHORT:
                        if high_price >= current_position.stop_loss:
                            sl_triggered = True

                    if sl_triggered:
                        await self.close_position(
                            pair=current_position.pair,
                            price=current_position.stop_loss,
                            current_time=current_time,
                            strategy_id=strategy_id,
                            tag="stop_loss",
                        )
                        return True

                custom_take_profit = await strategy.custom_take_profit(
                    current_time=current_time,
                    trade=current_position,
                    current_rate=close_price,
                    side=current_position.side,
                    context=StopLossTakeProfitContext.POSITION_ADJUSTMENT,
                )
                current_position.take_profit_request = None
                if custom_take_profit:
                    current_position.take_profit_request = TakeProfitRequest.from_result(
                        custom_take_profit
                    )

                # A new resting order cannot reuse the range that filled
                # the previous limit. Wait for the next market candle.
                if tp_req.order_type is OrderType.LIMIT:
                    break

        return executed_any

    async def _handle_position_adjustment(
        self,
        current_time: datetime,
        current_position: Trade,
        target_price: float,
        strategy_id: str | None = None,
        bounds: tuple[float, float] | None = None,
    ) -> bool:
        """Answer whether the strategy adjusted the position."""
        strategy_id = self._resolve_strategy_id(current_position.pair, strategy_id)
        strategy = self._get_strategy(current_position.pair, strategy_id)
        if strategy.max_position_adjustments is not None and (
            current_position.nr_of_successful_entries + current_position.nr_of_successful_exits - 1
            >= strategy.max_position_adjustments
        ):
            return False

        current_profit = current_position.calculate_unrealized_pnl_pct(target_price)

        adjustment_result = await strategy.adjust_trade_position(
            current_time=current_time,
            trade=current_position,
            current_rate=target_price,
            current_profit=current_profit,
            min_stake=None,
            max_stake=self.executor.get_capital(strategy_id),
        )

        if adjustment_result is None:
            return False

        if isinstance(adjustment_result, tuple):
            stake_amount, tag = adjustment_result
        else:
            stake_amount = adjustment_result
            tag = None

        if stake_amount is None or stake_amount == 0:
            return False

        adjust_price = await self._spec_fill_price(
            strategy,
            await strategy.get_adjust_order(
                current_time=current_time,
                trade=current_position,
                price=target_price,
                side=current_position.side,
                retry_count=0,
                tag=tag,
            ),
            # An adjustment that adds to a position trades the position's own
            # side; one that reduces it trades against.
            buying=(current_position.side is PositionSide.LONG) == (stake_amount > 0),
            open_price=target_price,
            bounds=bounds,
            label=f"{current_position.pair} adjust order",
        )
        if adjust_price is None:
            return False

        order = await self.executor.adjust_position(
            pair=current_position.pair,
            stake_amount=stake_amount,
            price=adjust_price,
            timestamp=current_time,
            tag=tag,
            strategy_id=strategy_id,
        )
        if current_position.is_open and order is not None:
            custom_stop_loss = await strategy.custom_stop_loss(
                current_time=current_time,
                trade=current_position,
                current_rate=target_price,
                side=current_position.side,
                context=StopLossTakeProfitContext.POSITION_ADJUSTMENT,
            )
            if custom_stop_loss:
                current_position.stop_loss = custom_stop_loss
            custom_take_profit = await strategy.custom_take_profit(
                current_time=current_time,
                trade=current_position,
                current_rate=target_price,
                side=current_position.side,
                context=StopLossTakeProfitContext.POSITION_ADJUSTMENT,
            )
            if custom_take_profit:
                current_position.take_profit_request = TakeProfitRequest.from_result(
                    custom_take_profit
                )
        return order is not None

    async def check_liquidation(
        self,
        current_time: datetime,
        prices: dict[str, float],
        low_prices: dict[str, float],
        high_prices: dict[str, float],
    ) -> set[tuple[str, str]]:
        liquidated: set[tuple[str, str]] = set()
        if self.margin_mode is MarginPolicy.CASH:
            # A cash account has paid for what it holds and owes no margin on
            # it, so no venue forces it out of a position: nothing to resolve.
            return liquidated
        tradable_pairs = (
            set(prices) if self._active_market_pairs is None else self._active_market_pairs
        )
        actual_capital = self.executor.current_capital
        if actual_capital <= 0 and not self.executor.get_all_positions():
            return liquidated

        if self.margin_mode == MarginPolicy.CROSS:
            worst_case_prices = prices.copy()
            if self.portfolio_margin:
                # Under portfolio margin every pair on one underlying is shocked
                # in that underlying's net direction, so a long spot and short
                # perpetual on the same coin cancel instead of both being marked
                # against themselves.
                # The same marking the equity curve uses, asked for once rather
                # than restated here: a run that nets a hedge for its equity and
                # not for its liquidation is reporting one book as two.
                marks = self.executor.net_worst_best_marks(prices, low_prices, high_prices)
                for pair, (worst_price, _best_price) in marks.items():
                    worst_case_prices[pair] = worst_price
            else:
                # Separate accounts: each position is shocked against itself,
                # so a hedge across two pairs is counted twice. A delta-neutral
                # strategy has to opt into portfolio margin.
                for pair, _sid, position in self.executor.get_all_positions():
                    if position.side == PositionSide.LONG:
                        worst_case_prices[pair] = min(
                            worst_case_prices.get(pair, float("inf")),
                            low_prices.get(pair, prices.get(pair, 0.0)),
                        )
                    elif position.side == PositionSide.SHORT:
                        worst_case_prices[pair] = max(
                            worst_case_prices.get(pair, 0.0),
                            high_prices.get(pair, prices.get(pair, 0.0)),
                        )

            total_equity = self.executor.get_total_equity(worst_case_prices)
            total_maintenance_margin = self.executor.get_total_maintenance_margin(
                worst_case_prices, self.maintenance_margin_rate
            )

            if total_equity <= total_maintenance_margin:
                self._cross_liquidation_pending = True
            if self._cross_liquidation_pending:
                logger.warning(
                    "%s: Cross Liquidation Triggered! Equity: %.2f, Maintenance Margin: %.2f",
                    current_time,
                    total_equity,
                    total_maintenance_margin,
                )
                for pair, sid, _position in self.executor.get_all_positions():
                    if pair in tradable_pairs and pair in prices:
                        close_price = worst_case_prices.get(pair, prices.get(pair, 0.0))
                        await self.close_position(
                            pair=pair,
                            price=close_price,
                            current_time=current_time,
                            strategy_id=sid,
                            tag="liquidation",
                        )
                        liquidated.add((pair, sid))
                if not self.executor.get_all_positions():
                    self.executor.current_capital = 0.0
                    self._cross_liquidation_pending = False

        elif self.margin_mode == MarginPolicy.ISOLATED:
            for pair, sid, position in self.executor.get_all_positions():
                price = prices.get(pair)
                if price is None or pair not in tradable_pairs:
                    continue
                mmr = self.maintenance_margin_rate
                lev = position.leverage
                entry_price = position.entry_price

                low_price = low_prices.get(pair, price)
                high_price = high_prices.get(pair, price)

                if position.side == PositionSide.LONG:
                    liq_price = resolve_isolated_liquidation_price(
                        side=PositionSide.LONG,
                        entry_price=exact_number(entry_price),
                        leverage=exact_number(lev),
                        maintenance_margin_rate=exact_number(mmr),
                    )

                    if low_price <= liq_price:
                        logger.info(
                            "%s: %s Isolated Liquidation (Long). Low Price: %s, Liq Price: %s",
                            current_time,
                            pair,
                            low_price,
                            liq_price,
                        )
                        await self.close_position(
                            pair=pair,
                            price=liq_price,
                            current_time=current_time,
                            strategy_id=sid,
                            tag="liquidation",
                        )
                        liquidated.add((pair, sid))
                elif position.side == PositionSide.SHORT:
                    liq_price = resolve_isolated_liquidation_price(
                        side=PositionSide.SHORT,
                        entry_price=exact_number(entry_price),
                        leverage=exact_number(lev),
                        maintenance_margin_rate=exact_number(mmr),
                    )

                    if high_price >= liq_price:
                        logger.info(
                            "%s: %s Isolated Liquidation (Short). High Price: %s, Liq Price: %s",
                            current_time,
                            pair,
                            high_price,
                            liq_price,
                        )
                        await self.close_position(
                            pair=pair,
                            price=liq_price,
                            current_time=current_time,
                            strategy_id=sid,
                            tag="liquidation",
                        )
                        liquidated.add((pair, sid))

        return liquidated

    def run_checkpointed(self, **kwargs):
        """Run with an optional versioned checkpoint; see CheckpointRunResult."""
        from ohlryn.backtest.engine.checkpoint import run_checkpointed_async

        return asyncio.run(run_checkpointed_async(self, **kwargs))

    async def run_checkpointed_async(self, **kwargs):
        from ohlryn.backtest.engine.checkpoint import run_checkpointed_async

        return await run_checkpointed_async(self, **kwargs)

    def history_start(self) -> datetime:
        """The earliest candle this run loads, before its start, for warm-up.

        One source serves every strategy, so the deepest history any
        strategy's ``required_history_bars`` setting asks for -- on any
        timeframe it reads, in any calendar it trades -- decides how far back.
        """

        history_start = _as_utc(self.start_date)
        for index, run in enumerate(self.strategy_runs):
            sid = run.strategy_id or f"strategy_{index}"
            history_start = min(
                history_start,
                strategy_history_start(
                    self.start_date,
                    run.timeframe,
                    run.informative_timeframes,
                    run.required_history_bars,
                    {self.strategy_session_map[(pair, sid)] for pair in run.pairs},
                ),
            )
        return history_start

    def check_setup(self) -> None:
        """Refuse what a run would refuse before its first candle, without walking one."""

        asyncio.run(self._check_setup())

    async def _check_setup(self) -> None:
        self._has_run = True
        for strategy in self.strategies:
            await strategy.bot_start()
        self.data_provider.start_date = self.history_start()
        self._require_declared_candles()
        for (_pair, strategy_id), strategy in self.strategy_map.items():
            if strategy.portfolio_rebalance_enable:
                portfolio_execution(strategy)
            if strategy.param_schedule:
                _parameter_schedule(strategy, strategy_id)

    def _require_declared_candles(self) -> None:
        """Load every declared input, so one an indicator never asks for is still observed."""

        for index, run in enumerate(self.strategy_runs):
            sid = run.strategy_id or f"strategy_{index}"
            for pair in run.pairs:
                strategy = self.strategy_map[(pair, sid)]
                if strategy.dp.load_ohlcv_data(pair, run.timeframe).empty:
                    continue
                for timeframe in run.informative_timeframes:
                    if strategy.dp.load_ohlcv_data(pair, timeframe).empty:
                        raise ValueError(f"missing informative candles for {pair} {timeframe}")

    @elapsed_time
    def run(self, progress_callback=None, status_callback=None) -> tuple[list[Trade], pd.DataFrame]:
        return asyncio.run(self.run_async(progress_callback, status_callback))

    async def run_async(
        self,
        progress_callback=None,
        status_callback=None,
        *,
        _checkpoint_session=None,
        _flat_points=None,
    ) -> tuple[list[Trade], pd.DataFrame]:
        self._has_run = True
        self._signal_market_time = None
        session = _checkpoint_session
        # A resume starts the strategies as the full run did: bot_start() is
        # where a strategy turns its parameters into the settings it trades by.
        for strategy in self.strategies:
            await strategy.bot_start()

        self.data_provider.start_date = self.history_start()

        if session:
            from ohlryn.backtest.engine.checkpoint import CheckpointDataError, CheckpointError

            try:
                session.started()
                session.prepare_frames()
            except (CheckpointError, CheckpointDataError) as exc:
                # Resuming needs these frames and state; a fresh run does not.
                # Data or a strategy a checkpoint cannot describe (a hole
                # nobody attested to the venue, an attribute with no data form)
                # still backtests -- it just leaves no checkpoint to resume from.
                if session.saved:
                    raise
                session.decline(str(exc))
                session = None

        self._require_declared_candles()

        if status_callback:
            status_callback("Loading data and calculating indicators...")
        dataframes: dict[tuple[str, str], pd.DataFrame] = {}
        # Analyzed-data variants a parameter schedule switches between.
        _indicator_dfs: dict[tuple[str, str, tuple], pd.DataFrame] = {}
        _schedule_set_keys: dict[tuple[str, str], list[tuple]] = {}
        _schedule_original_set_keys: dict[tuple[str, str], tuple] = {}

        keys = list(self.strategy_map.keys())  # [(pair, strategy_id), ...]
        if progress_callback:
            progress_callback(0, len(keys), "Loading data and calculating indicators...")
        for i, (pair, strategy_id) in enumerate(keys):
            strategy = self.strategy_map[(pair, strategy_id)]
            raw_dataframe = strategy.dp.load_ohlcv_data(pair, strategy.timeframe)
            if raw_dataframe.empty or "date" not in raw_dataframe.columns:
                logger.debug("No data for %s %s, skipping", pair, strategy.timeframe)
                continue

            # A scheduled key is assumed to affect analyzed data. Only keys
            # declared runtime-only are excluded from the variant set.
            if strategy.param_schedule:
                schedule_keys = sorted(
                    {key for entry in strategy.param_schedule for key in entry["params"]}
                )
                runtime_only = runtime_only_schedule_keys(strategy)
                analyzed_keys = [key for key in schedule_keys if key not in runtime_only]
                original_values = {key: getattr(strategy, key) for key in analyzed_keys}
                original_set_key = _variant_key(analyzed_keys, original_values)
                variants: dict[tuple, dict] = {original_set_key: original_values}
                set_key_per_entry: list[tuple] = []
                for entry in strategy.param_schedule:
                    values = {
                        key: entry["params"].get(key, original_values[key]) for key in analyzed_keys
                    }
                    set_key = _variant_key(analyzed_keys, values)
                    set_key_per_entry.append(set_key)
                    variants.setdefault(set_key, values)

                schedule_key = (strategy_id, pair)
                _schedule_set_keys[schedule_key] = set_key_per_entry
                _schedule_original_set_keys[schedule_key] = original_set_key

                for set_key, values in variants.items():
                    if (strategy_id, pair, set_key) in _indicator_dfs:
                        continue
                    for key, value in values.items():
                        setattr(strategy, key, value)
                    analyzed_variant = await (
                        session.analyze(strategy, pair, raw_dataframe)
                        if session
                        else analyze_signals(strategy, pair, raw_dataframe)
                    )
                    _indicator_dfs[(strategy_id, pair, set_key)] = _runtime_candle_frame(
                        analyzed_variant,
                        pair,
                        strategy.timeframe,
                        self.pair_market_map,
                        session_bars=strategy_id in self._session_sources,
                    )
                for key, value in original_values.items():
                    setattr(strategy, key, value)

                dataframe = _indicator_dfs[(strategy_id, pair, original_set_key)]
            else:
                dataframe = await (
                    session.analyze(strategy, pair, raw_dataframe)
                    if session
                    else analyze_signals(strategy, pair, raw_dataframe)
                )

            strategy.dp.dataframes[(pair, strategy.timeframe)] = dataframe
            dataframes[(pair, strategy_id)] = _runtime_candle_frame(
                dataframe,
                pair,
                strategy.timeframe,
                self.pair_market_map,
                session_bars=strategy_id in self._session_sources,
            )
            if progress_callback:
                progress_callback(i + 1, len(keys), "Loading data and calculating indicators...")

        from ohlryn.backtest.report_chart_data import capture_chart_data

        self.report_charts = []
        for (pair, sid), frame in dataframes.items():
            strategy = self.strategy_map[(pair, sid)]
            if not strategy.charts:
                continue
            scheduled = []
            if strategy.param_schedule:
                for window, key in zip(
                    strategy.param_schedule, _schedule_set_keys[(sid, pair)], strict=True
                ):
                    scheduled.append(
                        (window["start"], window["end"], _indicator_dfs[(sid, pair, key)])
                    )
            self.report_charts.append(
                capture_chart_data(sid, pair, strategy.timeframe, strategy.charts, frame, scheduled)
            )

        # Price events follow the market calendar even when a strategy's own
        # calendar skips a candle. Submitted stops and take profits can still
        # trigger on those market events.
        market_dataframes: dict[tuple[str, str], pd.DataFrame] = {}
        market_keys_by_pair: dict[str, list[tuple[str, str]]] = {}
        for pair, strategy_id in keys:
            # Session candles are built from finer ones; those price the instrument.
            timeframe = self._session_sources.get(
                strategy_id, self.strategy_map[(pair, strategy_id)].timeframe
            )
            market_key = (pair, f"__market__:{timeframe}")
            if market_key in market_dataframes:
                continue
            raw_market, _ = load_canonical_ohlcv(self.data_provider, pair, timeframe)
            market_dataframes[market_key] = _runtime_candle_frame(
                raw_market, pair, timeframe, self.pair_market_map
            )
            market_keys_by_pair.setdefault(pair, []).append(market_key)
        for pair_keys in market_keys_by_pair.values():
            pair_keys.sort(key=lambda key: parse_timeframe(key[1].split(":", 1)[1]))

        # A decision on a session's last candle fills after the close for a
        # strategy that asks for it: its candles gain a fill row there.
        for (pair, strategy_id), frame in list(dataframes.items()):
            if strategy_id not in self._fills_after_close:
                continue
            fill = functools.partial(
                _after_close_fills,
                market=market_dataframes[market_keys_by_pair[pair][0]],
                calendar=get_calendar(self.strategy_session_map[(pair, strategy_id)]),
                timeframe=self.strategy_map[(pair, strategy_id)].timeframe,
            )
            dataframes[(pair, strategy_id)] = fill(frame)
            for ind_key, variant in list(_indicator_dfs.items()):
                if ind_key[:2] == (strategy_id, pair):
                    _indicator_dfs[ind_key] = fill(variant)

        # A daily stock row is known at its session close. Publish its close
        # as a valuation event without creating another executable candle.
        daily_close_marks: dict[datetime, dict[str, tuple[float, float, float]]] = {}
        for (pair, timeframe_key), frame in market_dataframes.items():
            if (
                self.pair_market_map[pair][0] is MarketType.STOCK
                and timeframe_key == "__market__:1d"
            ):
                for available_at, close, low, high in zip(
                    frame["available_at"],
                    frame["close"],
                    frame["session_low"],
                    frame["session_high"],
                    strict=True,
                ):
                    instant = _as_utc(available_at)
                    daily_close_marks.setdefault(instant, {})[pair] = (
                        float(close),
                        float(low),
                        float(high),
                    )

        # The run timeline is the union of the instants that actually have data.
        all_timestamps: set[datetime] = set()
        for dataframe in (*dataframes.values(), *market_dataframes.values()):
            all_timestamps.update(dataframe.index)
        all_timestamps.update(daily_close_marks)
        if self._strict_market_orders and self._apply_funding_fee:
            # Put each observed exchange settlement on the UTC clock. The
            # existing interval-rate reader then sees one event at a time and
            # the ledger uses that event's available FX quote, not the next
            # strategy candle's quote.
            for pair in self.pairs:
                if ":" in pair and any(
                    self.funding_enabled_for(sid) for sid in self.pair_strategies.get(pair, [])
                ):
                    funding = self.data_provider.load_funding_rate(pair)
                    all_timestamps.update(_as_utc(at) for at in funding["date"])

        # Warm-up candles feed indicators only; simulation starts at start_date.
        simulation_start = _as_utc(self.start_date)
        if session and session.window_start is not None:
            simulation_start = max(simulation_start, _as_utc(session.window_start))
        frame_timestamps: list[datetime] = sorted(
            t for t in all_timestamps if t >= simulation_start
        )
        common_timestamps: list[datetime]
        if self.start_date.tzinfo is None:
            common_timestamps = [
                pd.Timestamp(timestamp).tz_convert("UTC").tz_localize(None).to_pydatetime()
                for timestamp in frame_timestamps
            ]
        else:
            common_timestamps = frame_timestamps

        if not common_timestamps:
            if session:
                from ohlryn.backtest.engine.checkpoint import CheckpointDataError

                raise CheckpointDataError("no_active_candles")
            return [], pd.DataFrame()

        if session is None or not session.saved:
            self.executor.add_initial_equity(timestamp=common_timestamps[0])

        if status_callback:
            status_callback("Optimizing data structures (Caching)...")
        if progress_callback:
            progress_callback(0, len(dataframes), "Optimizing data structures (Caching)...")

        cache = build_candle_cache(
            {**dataframes, **market_dataframes}, frame_timestamps, indicator_dfs=_indicator_dfs
        )
        # Legacy single-source runs close a delisted pair at its last known
        # mark on the first subsequent step. Mixed runs cannot turn a closed
        # market's stale mark into an executable fill.
        last_valid_idx: dict[tuple[str, str], int] = {}
        for key in dataframes:
            valid = np.nonzero(cache.valid[key])[0]
            last_valid_idx[key] = int(valid[-1]) if valid.size else -1
        if progress_callback:
            progress_callback(
                len(dataframes), len(dataframes), "Optimizing data structures (Caching)..."
            )

        prices: dict[str, float] = {}
        low_prices: dict[str, float] = {}
        high_prices: dict[str, float] = {}
        total_steps = len(common_timestamps) - 1
        # Report progress at most a thousand times to keep the callback cheap.
        update_interval = max(1, total_steps // 1000)

        if progress_callback:
            progress_callback(0, total_steps, "Running backtest simulation...")
        elif status_callback:
            status_callback("Running backtest simulation...")

        _schedule_map: dict[str, ParameterSchedule] = {}
        _schedule_current_idx: dict[str, int] = {}
        _schedule_cursors: dict[str, ParameterScheduleCursor] = {}
        # sid -> [(pair, strategy)], an inverse index to avoid rescanning.
        _sid_instances: dict[str, list[tuple[str, IStrategy]]] = {}

        # (sid, pair) -> the parameters in effect before any schedule applied,
        # preserving a pair's own overrides.
        _schedule_original_params: dict[tuple[str, str], dict] = {}
        # (sid, pair) -> the analyzed variant this run last installed for it. Empty
        # until the first schedule state is selected, so that selection always
        # installs its variant.
        _installed_variants: dict[tuple[str, str], tuple] = {}
        # id(strategy) -> the scheduled parameter values last set on it.
        _installed_params: dict[int, dict] = {}

        for (pair, sid), strat in self.strategy_map.items():
            _sid_instances.setdefault(sid, []).append((pair, strat))
            if strat.portfolio_rebalance_enable:
                # A declaration that cannot be read is a configuration fault:
                # refused here rather than met as a cycle that never trades.
                portfolio_execution(strat)

        for sid, instances in _sid_instances.items():
            strat = instances[0][1]
            if not strat.param_schedule:
                continue
            schedule = _parameter_schedule(strat, sid)
            all_param_keys: set[str] = set(schedule.scheduled_keys)
            _schedule_map[sid] = schedule
            _schedule_cursors[sid] = ParameterScheduleCursor(schedule)
            _schedule_current_idx[sid] = -2  # No lifecycle state selected yet.
            for instance_pair, instance in instances:
                _schedule_original_params[(sid, instance_pair)] = {
                    key: getattr(instance, key) for key in all_param_keys
                }
                _installed_params[id(instance)] = _schedule_original_params[(sid, instance_pair)]

        def _apply_param_schedule(current_time: datetime) -> None:
            """Swap in the parameters the schedule puts in effect at this instant.

            Before the first interval and inside a gap the original parameters
            apply; inside an interval its own do; past the last end the last
            interval holds.
            """
            for sid, schedule in _schedule_map.items():
                prev_idx = _schedule_current_idx[sid]
                # The simulation clock only moves forward, so the cursor answers
                # in O(1) per candle instead of rescanning the schedule.
                new_idx = _schedule_cursors[sid].index_for(current_time)
                if new_idx == prev_idx:
                    continue
                _schedule_current_idx[sid] = new_idx
                for pair, strat in _sid_instances[sid]:
                    original_params = _schedule_original_params[(sid, pair)]
                    params = (
                        {**original_params, **schedule.entries[new_idx].parameters}
                        if new_idx >= 0
                        else original_params
                    )
                    for key, value in params.items():
                        setattr(strat, key, value)
                    _installed_params[id(strat)] = params
                    # Parameters, the callback frame and the signal cache switch
                    # to the same variant atomically.
                    schedule_key = (sid, pair)
                    set_keys = _schedule_set_keys.get(schedule_key)
                    if set_keys is not None:
                        set_key = (
                            set_keys[new_idx]
                            if new_idx >= 0
                            else _schedule_original_set_keys[schedule_key]
                        )
                        ind_key = (sid, pair, set_key)
                        # A new interval whose indicator values match the installed
                        # variant only changes runtime parameters: its analyzed frame
                        # and signals are the ones already in place. Re-publishing
                        # the frame re-validated every row of it for nothing -- a
                        # walk-forward schedule does that once per window per pair.
                        if _installed_variants.get(schedule_key) != ind_key:
                            strat.dp.dataframes[(pair, strat.timeframe)] = _indicator_dfs[ind_key]
                            cache.swap_key((pair, sid), ind_key)
                            _installed_variants[schedule_key] = ind_key

        resume_index = None
        if session and session.saved:
            from ohlryn.backtest.engine.checkpoint import CheckpointError

            try:
                # Selection is pure, and precedes strategy-owned state restoration.
                resume_index = session.restore(
                    common_timestamps, _apply_param_schedule if _schedule_map else None
                )
                prices = dict(self.executor._current_prices)
            except Exception as exc:
                raise CheckpointError(f"restore_failed:{exc}") from exc

        intermediate_index = session.intermediate_index(common_timestamps) if session else None
        calendar_profiles: dict[str, TradingCalendar] = {}
        calendar_eligible: dict[str, bool] = {}

        def order_eligible(calendar_id: str, at: datetime) -> bool:
            # Many pairs and strategies share a calendar at one event instant.
            # Resolve its permission once; the next event clears this cache.
            if calendar_id not in calendar_eligible:
                calendar = calendar_profiles.get(calendar_id)
                if calendar is None:
                    calendar = get_calendar(calendar_id)
                    calendar_profiles[calendar_id] = calendar
                calendar_eligible[calendar_id] = is_order_eligible(calendar, at)
            return calendar_eligible[calendar_id]

        for step, (prev_time, current_time) in enumerate(
            zip(common_timestamps[:-1], common_timestamps[1:], strict=True)
        ):
            if resume_index is not None and step + 1 <= resume_index:
                continue
            if session:
                session.active_events += 1
            if progress_callback and step % update_interval == 0:
                progress_callback(step + 1, total_steps, "Running backtest simulation...")

            if _schedule_map:
                _apply_param_schedule(current_time)

            current_utc = (
                current_time
                if current_time.tzinfo is not None
                else current_time.replace(tzinfo=UTC)
            )
            self._signal_market_time = current_utc
            calendar_eligible.clear()
            ci = step + 1  # Current index into the cache arrays.
            low_prices = {}
            high_prices = {}
            for pair, (close, low, high) in daily_close_marks.get(current_utc, {}).items():
                prices[pair] = close
                low_prices[pair] = low
                high_prices[pair] = high

            # Market prices are independent of strategy trading calendars. An
            # absent market candle leaves the last known mark in ``prices`` but
            # creates no tradable event for that instrument.
            active_market_keys: dict[str, tuple[str, str]] = {}
            active_market_timeframes: set[tuple[str, str]] = set()
            for pair in self.pairs:
                if not order_eligible(self.pair_session_map[pair], current_utc):
                    continue
                for market_key in market_keys_by_pair.get(pair, []):
                    if cache.valid[market_key][ci]:
                        active_market_timeframes.add((pair, market_key[1].split(":", 1)[1]))
                        # The shortest valid frame remains the common mark;
                        # portfolio retries also need their own frame's event.
                        if pair not in active_market_keys:
                            prices[pair] = float(cache.open[market_key][ci])
                            low_prices[pair] = float(cache.low[market_key][ci])
                            high_prices[pair] = float(cache.high[market_key][ci])
                            active_market_keys[pair] = market_key
            self._active_market_pairs = set(active_market_keys)
            self._active_market_timeframes = active_market_timeframes

            # Daily OHLC exposes the session's range only at its close. A
            # resting protection may then be known to have triggered, but the
            # daily input cannot identify an intraday execution time. Queue a
            # market exit for the next executable open instead of inventing a
            # same-day fill at 09:30 or at the closed exchange's 16:00 mark.
            for pair, (_close, session_low, session_high) in daily_close_marks.get(
                current_utc, {}
            ).items():
                for strategy_id in self.pair_strategies.get(pair, []):
                    position = self.executor.get_position(pair, strategy_id=strategy_id)
                    if position is None or position.get_custom_data("_daily_protection_pending"):
                        continue
                    stop = position.stop_loss
                    target = position.take_profit_request
                    stop_hit = stop is not None and (
                        session_low <= stop
                        if position.side is PositionSide.LONG
                        else session_high >= stop
                    )
                    target_hit = target is not None and (
                        session_high >= target.price
                        if position.side is PositionSide.LONG
                        else session_low <= target.price
                    )
                    if stop_hit or target_hit:
                        position.set_custom_data(
                            "_daily_protection_pending",
                            {
                                "kind": "stop_loss" if stop_hit else "take_profit",
                                "observed_at": current_utc.isoformat(),
                            },
                        )

            # Marked before anything below can ask a strategy anything, so
            # get_equity reads this candle's prices rather than last candle's.
            self.executor.mark(prices, current_time)

            # Known funding accrual is part of the account state used for risk
            # resolution, so it settles before anything reads equity.
            if self._apply_funding_fee:
                for pair, sid, funding_position in self.executor.get_all_positions():
                    if not self.funding_enabled_for(sid):
                        continue
                    if ":" not in pair:
                        continue
                    rate = self.data_provider.get_funding_rate(pair, prev_time, current_time)
                    if rate != 0.0:
                        current_price = prices.get(pair, funding_position.entry_price)
                        self.executor.apply_funding_fee(
                            pair=pair,
                            funding_rate=rate,
                            current_price=current_price,
                            timestamp=current_time,
                            strategy_id=sid,
                        )

            # Existing exposure resolves liquidation before stop loss or any
            # other mutation.
            liquidated_this_candle = await self.check_liquidation(
                current_time, prices, low_prices, high_prices
            )
            account_liquidated = self.margin_mode is MarginPolicy.CROSS and (
                bool(liquidated_this_candle) or self._cross_liquidation_pending
            )

            # Stop losses for all existing positions resolve before any pair can
            # create or increase exposure. This keeps the stage order candle-wide,
            # which matters when a later cross-margin recheck affects other pairs.
            for pair in self.pairs:
                for strategy_id in self.pair_strategies.get(pair, []):
                    key = (pair, strategy_id)
                    if key in liquidated_this_candle or account_liquidated:
                        continue
                    market_key = active_market_keys.get(pair)
                    if market_key is None:
                        continue
                    in_session = order_eligible(self.strategy_session_map[key], current_utc)
                    # The stop is asked on the strategy's own candle, once: on
                    # the fill row after a close (``after_close_fill:
                    # immediate``), and not again on the row after it, which
                    # reads the same closed candle.
                    asks = (
                        key in cache.valid
                        and cache.valid[key][ci]
                        and (in_session or cache.after_close[key][ci])
                        and not _managed_after_close(cache, key, ci)
                    )
                    current_position = self.executor.get_position(pair, strategy_id=strategy_id)
                    if self._watched_stop[key] and not in_session:
                        # A stop the strategy watches itself does not act while
                        # its session is closed; one resting at the venue does.
                        if asks and current_position is not None:
                            await self._refresh_stop_loss(
                                current_time,
                                current_position,
                                float(cache.open[market_key][ci]),
                                strategy_id,
                            )
                        continue
                    if current_position is not None:
                        if await self._settle_pending_daily_protection(
                            current_position,
                            current_time,
                            float(cache.open[market_key][ci]),
                            strategy_id,
                        ):
                            continue
                        await self._handle_stop_loss(
                            current_time=current_time,
                            current_position=current_position,
                            low_price=float(cache.low[market_key][ci]),
                            high_price=float(cache.high[market_key][ci]),
                            target_price=float(cache.open[market_key][ci]),
                            strategy_id=strategy_id,
                            refresh=asks,
                        )

            # Candidates collected for ranking strategies this candle.
            from ohlryn.backtest.engine.portfolio import rebalance_portfolios

            portfolio_owned = await rebalance_portfolios(
                self, current_time, prices, low_prices, high_prices, liquidated_this_candle
            )
            account_liquidated = self.margin_mode is MarginPolicy.CROSS and (
                bool(liquidated_this_candle) or self._cross_liquidation_pending
            )
            ranking_candidates: dict[str, list[EntryCandidate]] = {}
            candle_inputs: dict[tuple[str, str], tuple[float, float, float]] = {}
            managed_keys: set[tuple[str, str]] = set()

            for pair in self.pairs:
                for strategy_id in self.pair_strategies.get(pair, []):
                    key = (pair, strategy_id)
                    if key not in cache.valid:
                        continue
                    if not cache.valid[key][ci]:
                        if (
                            self.closes_ended_pairs
                            and ci > 0
                            and cache.valid[key][ci - 1]
                            and ci > last_valid_idx[key]
                        ):
                            position = self.executor.get_position(pair, strategy_id=strategy_id)
                            if position is not None and pair in prices:
                                await self.close_position(
                                    pair=pair,
                                    price=prices[pair],
                                    current_time=current_time,
                                    strategy_id=strategy_id,
                                    tag="pair_inactive",
                                )
                        continue
                    if pair not in active_market_keys:
                        continue
                    if (
                        not order_eligible(self.strategy_session_map[key], current_utc)
                        and not cache.after_close[key][ci]
                    ):
                        continue

                    pi = cache.prev_valid[key][ci]
                    if pi < 0:
                        continue
                    # The candle this row reads was managed on the fill row
                    # after its close: its callbacks are not asked again here.
                    managed = _managed_after_close(cache, key, ci)
                    if managed:
                        managed_keys.add(key)

                    strategy = self.strategy_map[key]
                    if key in liquidated_this_candle or account_liquidated:
                        continue
                    current_position = self.executor.get_position(pair, strategy_id=strategy_id)

                    # Trading happens against this candle's open.
                    candle_open = float(cache.open[key][ci])
                    target_price = candle_open
                    low_price = float(cache.low[key][ci])
                    high_price = float(cache.high[key][ci])
                    candle_inputs[key] = (target_price, low_price, high_price)
                    if strategy_id in portfolio_owned:
                        continue

                    # Signals come from the previous valid candle.
                    prev_enter_long = int(cache.enter_long[key][pi])
                    prev_enter_short = int(cache.enter_short[key][pi])
                    prev_exit_long = int(cache.exit_long[key][pi])
                    prev_exit_short = int(cache.exit_short[key][pi])
                    prev_enter_tag = cache.enter_tag[key][pi]
                    opened_position = False

                    # A ranking strategy only collects here; the ranked entries
                    # execute after every pair has been visited.
                    if self._has_ranking.get(strategy_id, False):
                        # Collected whether or not a position is open, because
                        # exits resolve inside this loop and ranking runs after.
                        candidate = await self._collect_entry_candidate(
                            current_time,
                            pair,
                            strategy_id,
                            strategy,
                            prev_enter_long,
                            prev_enter_short,
                            prev_enter_tag,
                            target_price,
                            candle_open,
                            low_price,
                            high_price,
                        )
                        if candidate is not None:
                            ranking_candidates.setdefault(strategy_id, []).append(candidate)
                    else:
                        # Which sides this row offers, and in which order, is a
                        # rule the live driver has to read the same way. The
                        # position re-read between the two branches stays here:
                        # that is this loop's own sequencing, not the rule.
                        offered = entry_signals(
                            enter_long=prev_enter_long == 1,
                            enter_short=prev_enter_short == 1,
                            can_short=strategy.can_short,
                        )
                        if current_position is None and PositionSide.LONG in offered:
                            enter_tag = prev_enter_tag
                            long_signal_result = await strategy.long_entry_target(
                                self._entry_target_context(
                                    strategy, current_time, pair, target_price, candle_open
                                ),
                                enter_tag,
                            )
                            long_signal = EntryTarget.from_result(
                                long_signal_result, default_tag=enter_tag
                            )
                            if long_signal:
                                signal_price = _resolve_entry_target_fill_price(
                                    long_signal,
                                    PositionSide.LONG,
                                    target_price,
                                    low_price,
                                    high_price,
                                )
                                if signal_price is not None and await strategy.confirm_trade_entry(
                                    current_time=current_time,
                                    pair=pair,
                                    side=PositionSide.LONG,
                                ):
                                    entry_tag = long_signal.tag if long_signal.tag else enter_tag
                                    if signal_price == target_price:
                                        # No level was chosen: this entry happens
                                        # at the price the candle is offering, so
                                        # how it reaches the market is still open.
                                        # A target the candle had to reach is
                                        # already the strategy's order, and asking
                                        # again would be a second answer to one
                                        # question -- which is why the live driver
                                        # asks on exactly the same condition.
                                        signal_price = await self._entry_order_price(
                                            current_time=current_time,
                                            pair=pair,
                                            strategy_id=strategy_id,
                                            side=PositionSide.LONG,
                                            price=signal_price,
                                            tag=entry_tag,
                                            bounds=(low_price, high_price),
                                        )
                                    trade = (
                                        None
                                        if signal_price is None
                                        else await self.open_position(
                                            current_time=current_time,
                                            pair=pair,
                                            side=PositionSide.LONG,
                                            price=signal_price,
                                            strategy_id=strategy_id,
                                            tag=entry_tag,
                                        )
                                    )
                                    if trade:
                                        target_price = signal_price
                                        candle_inputs[key] = (target_price, low_price, high_price)
                                        opened_position = True

                        # Re-read: the long branch above may have opened one.
                        current_position = self.executor.get_position(pair, strategy_id=strategy_id)

                        if current_position is None and PositionSide.SHORT in offered:
                            enter_tag = prev_enter_tag
                            short_signal_result = await strategy.short_entry_target(
                                self._entry_target_context(
                                    strategy, current_time, pair, target_price, candle_open
                                ),
                                enter_tag,
                            )
                            short_signal = EntryTarget.from_result(
                                short_signal_result, default_tag=enter_tag
                            )
                            if short_signal:
                                signal_price = _resolve_entry_target_fill_price(
                                    short_signal,
                                    PositionSide.SHORT,
                                    target_price,
                                    low_price,
                                    high_price,
                                )
                                if signal_price is not None and await strategy.confirm_trade_entry(
                                    current_time=current_time,
                                    pair=pair,
                                    side=PositionSide.SHORT,
                                ):
                                    entry_tag = short_signal.tag if short_signal.tag else enter_tag
                                    if signal_price == target_price:
                                        # No level was chosen: this entry happens
                                        # at the price the candle is offering, so
                                        # how it reaches the market is still open.
                                        # A target the candle had to reach is
                                        # already the strategy's order, and asking
                                        # again would be a second answer to one
                                        # question -- which is why the live driver
                                        # asks on exactly the same condition.
                                        signal_price = await self._entry_order_price(
                                            current_time=current_time,
                                            pair=pair,
                                            strategy_id=strategy_id,
                                            side=PositionSide.SHORT,
                                            price=signal_price,
                                            tag=entry_tag,
                                            bounds=(low_price, high_price),
                                        )
                                    trade = (
                                        None
                                        if signal_price is None
                                        else await self.open_position(
                                            current_time=current_time,
                                            pair=pair,
                                            side=PositionSide.SHORT,
                                            price=signal_price,
                                            strategy_id=strategy_id,
                                            tag=entry_tag,
                                        )
                                    )
                                    if trade:
                                        target_price = signal_price
                                        candle_inputs[key] = (target_price, low_price, high_price)
                                        opened_position = True

                    if opened_position:
                        liquidated_this_candle.update(
                            await self.check_liquidation(
                                current_time, prices, low_prices, high_prices
                            )
                        )
                        account_liquidated = self.margin_mode is MarginPolicy.CROSS and (
                            bool(liquidated_this_candle) or self._cross_liquidation_pending
                        )
                        current_position = self.executor.get_position(pair, strategy_id=strategy_id)
                        if current_position is not None:
                            await self._handle_stop_loss(
                                current_time=current_time,
                                current_position=current_position,
                                low_price=low_price,
                                high_price=high_price,
                                target_price=target_price,
                                strategy_id=strategy_id,
                            )
                        if key in liquidated_this_candle or account_liquidated:
                            continue

                    # Position adjustment resolves before exits.
                    current_position = self.executor.get_position(pair, strategy_id=strategy_id)
                    if (
                        current_position is not None
                        and strategy.position_adjustment_enable
                        and not managed
                    ):
                        adjusted_position = await self._handle_position_adjustment(
                            current_time=current_time,
                            current_position=current_position,
                            target_price=target_price,
                            strategy_id=strategy_id,
                            bounds=(low_price, high_price),
                        )
                        if adjusted_position:
                            liquidated_this_candle.update(
                                await self.check_liquidation(
                                    current_time, prices, low_prices, high_prices
                                )
                            )
                            account_liquidated = self.margin_mode is MarginPolicy.CROSS and (
                                bool(liquidated_this_candle) or self._cross_liquidation_pending
                            )
                            current_position = self.executor.get_position(
                                pair, strategy_id=strategy_id
                            )
                            if current_position is not None:
                                await self._handle_stop_loss(
                                    current_time=current_time,
                                    current_position=current_position,
                                    low_price=low_price,
                                    high_price=high_price,
                                    target_price=target_price,
                                    strategy_id=strategy_id,
                                    refresh=False,
                                )
                            if key in liquidated_this_candle or account_liquidated:
                                continue

                    # Exit signals from the previous candle.
                    current_position = self.executor.get_position(pair, strategy_id=strategy_id)
                    # One position has one side, so the two branches this
                    # replaces could never both fire. The rule -- which flag
                    # applies, and that exit_profit_only withholds a signalled
                    # exit from a losing position -- is the live driver's too.
                    if current_position is not None and wants_signal_exit(
                        exit_long=prev_exit_long == 1,
                        exit_short=prev_exit_short == 1,
                        side=current_position.side,
                        exit_profit_only=strategy.exit_profit_only,
                        unrealized_pnl=current_position.calculate_total_pnl(target_price),
                    ):
                        await self._close_chosen_position(
                            pair=pair,
                            price=target_price,
                            current_time=current_time,
                            strategy_id=strategy_id,
                            tag=None,
                            bounds=(low_price, high_price),
                        )

                    current_position = self.executor.get_position(pair, strategy_id=strategy_id)
                    if current_position is not None and not managed:
                        custom_exit_res = await strategy.custom_exit(
                            current_time=current_time,
                            pair=pair,
                            trade=current_position,
                            current_rate=target_price,
                        )

                        exit_signal = False
                        exit_tag = None
                        if isinstance(custom_exit_res, tuple):
                            exit_signal, exit_tag = custom_exit_res
                        else:
                            exit_signal = custom_exit_res

                        if exit_signal:
                            await self._close_chosen_position(
                                pair=pair,
                                price=target_price,
                                current_time=current_time,
                                strategy_id=strategy_id,
                                tag=exit_tag,
                                bounds=(low_price, high_price),
                            )

                    # Grid levels.
                    if not self._has_grid.get(strategy_id, False):
                        continue
                    entries = await strategy.get_grid_entries_cache(
                        current_time=current_time,
                        pair=pair,
                        has_position=self.executor.has_position(pair, strategy_id=strategy_id),
                    )
                    for grid_entry in entries:
                        current_position = self.executor.get_position(pair, strategy_id=strategy_id)
                        exposure_changed = False
                        # The canonical resolver owns level fill semantics: a
                        # level the candle gapped through fills at the open,
                        # like a resting limit taking price improvement.
                        grid_fill_price = None
                        if not grid_entry.filled and grid_entry.price > 0:
                            grid_fill_price = resolve_grid_entry_fill_price(
                                side=grid_entry.position_side,
                                level_price=exact_number(grid_entry.price),
                                open_price=exact_number(target_price),
                                low_price=exact_number(low_price),
                                high_price=exact_number(high_price),
                            )
                        if grid_fill_price is not None:
                            if current_position is None:
                                trade = await self.open_position(
                                    current_time=current_time,
                                    pair=pair,
                                    side=grid_entry.position_side,
                                    price=grid_fill_price,
                                    strategy_id=strategy_id,
                                )
                                if trade is not None:
                                    grid_entry.filled = True
                                    exposure_changed = True
                                    target_price = grid_fill_price
                            else:
                                order = await self.executor.adjust_position(
                                    pair=pair,
                                    stake_amount=grid_entry.stake_amount,
                                    price=grid_fill_price,
                                    timestamp=current_time,
                                    tag=f"grid_level_{grid_entry.level}",
                                    strategy_id=strategy_id,
                                )
                                if order is not None:
                                    grid_entry.filled = True
                                    exposure_changed = True
                                    target_price = grid_fill_price
                        if exposure_changed:
                            candle_inputs[key] = (target_price, low_price, high_price)
                            liquidated_this_candle.update(
                                await self.check_liquidation(
                                    current_time, prices, low_prices, high_prices
                                )
                            )
                            account_liquidated = self.margin_mode is MarginPolicy.CROSS and (
                                bool(liquidated_this_candle) or self._cross_liquidation_pending
                            )
                            if key in liquidated_this_candle or account_liquidated:
                                break
                            current_position = self.executor.get_position(
                                pair, strategy_id=strategy_id
                            )
                            if current_position is not None:
                                await self._handle_stop_loss(
                                    current_time=current_time,
                                    current_position=current_position,
                                    low_price=low_price,
                                    high_price=high_price,
                                    target_price=target_price,
                                    strategy_id=strategy_id,
                                    refresh=False,
                                )

            # Ranking strategies rank their candidates, then execute the ones
            # that survive the open-position cap.
            for strategy_id, candidates in ranking_candidates.items():
                sample_strategy = self.strategy_map[(candidates[0].pair, strategy_id)]

                ranked = await sample_strategy.rank_candidates(current_time, candidates)

                max_open = sample_strategy.max_open_trades
                open_count = self._count_open_trades(strategy_id) if max_open is not None else 0

                for candidate in ranked:
                    if max_open is not None and open_count >= max_open:
                        break

                    strategy = self.strategy_map[(candidate.pair, strategy_id)]
                    candidate_key = (candidate.pair, strategy_id)
                    if candidate_key in liquidated_this_candle or account_liquidated:
                        continue

                    # Skip a pair whose position survived the exit stage.
                    if (
                        self.executor.get_position(candidate.pair, strategy_id=strategy_id)
                        is not None
                    ):
                        continue

                    if not await strategy.confirm_trade_entry(
                        current_time=current_time,
                        pair=candidate.pair,
                        side=candidate.side,
                    ):
                        continue

                    trade = await self.open_position(
                        current_time=current_time,
                        pair=candidate.pair,
                        side=candidate.side,
                        price=candidate.entry_price,
                        strategy_id=strategy_id,
                        tag=candidate.tag,
                    )
                    if trade:
                        open_count += 1
                        candle_input = candle_inputs.get(candidate_key)
                        if candle_input is not None:
                            _, low_price, high_price = candle_input
                            candle_inputs[candidate_key] = (
                                candidate.entry_price,
                                low_price,
                                high_price,
                            )
                        liquidated_this_candle.update(
                            await self.check_liquidation(
                                current_time, prices, low_prices, high_prices
                            )
                        )
                        account_liquidated = self.margin_mode is MarginPolicy.CROSS and (
                            bool(liquidated_this_candle) or self._cross_liquidation_pending
                        )
                        if candidate_key in liquidated_this_candle or account_liquidated:
                            open_count = (
                                self._count_open_trades(strategy_id) if max_open is not None else 0
                            )
                            continue
                        current_position = self.executor.get_position(
                            candidate.pair, strategy_id=strategy_id
                        )
                        candle_input = candle_inputs.get(candidate_key)
                        if current_position is not None and candle_input is not None:
                            target_price, low_price, high_price = candle_input
                            await self._handle_stop_loss(
                                current_time=current_time,
                                current_position=current_position,
                                low_price=low_price,
                                high_price=high_price,
                                target_price=target_price,
                                strategy_id=strategy_id,
                            )
                        open_count = (
                            self._count_open_trades(strategy_id) if max_open is not None else 0
                        )

            # Take profit is the final price-event stage for every surviving position.
            for (pair, strategy_id), (
                target_price,
                low_price,
                high_price,
            ) in candle_inputs.items():
                if (pair, strategy_id) in liquidated_this_candle or account_liquidated:
                    continue
                current_position = self.executor.get_position(pair, strategy_id=strategy_id)
                if current_position is not None:
                    await self._handle_take_profit(
                        current_time=current_time,
                        current_position=current_position,
                        low_price=low_price,
                        high_price=high_price,
                        target_price=target_price,
                        strategy_id=strategy_id,
                        submitted_only=(pair, strategy_id) in managed_keys,
                    )

            # A submitted target stays live on market candles even when the
            # strategy's signal calendar did not admit this candle.
            for pair, strategy_id, current_position in self.executor.get_all_positions():
                if (pair, strategy_id) in candle_inputs:
                    continue
                market_key = active_market_keys.get(pair)
                if market_key is None or current_position.take_profit_request is None:
                    continue
                if self._watched_target[(pair, strategy_id)] and not order_eligible(
                    self.strategy_session_map[(pair, strategy_id)], current_utc
                ):
                    continue
                await self._handle_take_profit(
                    current_time=current_time,
                    current_position=current_position,
                    low_price=float(cache.low[market_key][ci]),
                    high_price=float(cache.high[market_key][ci]),
                    target_price=float(cache.open[market_key][ci]),
                    strategy_id=strategy_id,
                    submitted_only=True,
                )

            self.executor.update_equity(
                current_time=current_time,
                prices=prices,
                low_prices=low_prices,
                high_prices=high_prices,
                portfolio_margin=self.portfolio_margin,
            )
            if _flat_points is not None:
                _flat_points.observe(self, current_time, ci, cache.valid)
            if ci == intermediate_index:
                session.capture_intermediate(common_timestamps, ci, _installed_params)

        if session:
            session.capture(common_timestamps, _installed_params)

        # Terminal valuation belongs to the returned result, never continuation
        # state. Capturing above detaches all strategy/account/trade state first.
        # Replace the final live mark with the historical terminal valuation.
        if len(common_timestamps) > 1:
            current_time = common_timestamps[-1]
            self.executor.equity_curve.pop()
            ci = len(common_timestamps) - 1
            low_prices = {}
            high_prices = {}
            terminal_market_keys: dict[str, tuple[str, str]] = {}
            for pair in self.pairs:
                if not order_eligible(self.pair_session_map[pair], _as_utc(current_time)):
                    continue
                for market_key in market_keys_by_pair.get(pair, []):
                    if cache.valid[market_key][ci]:
                        low_prices[pair] = float(cache.low[market_key][ci])
                        high_prices[pair] = float(cache.high[market_key][ci])
                        terminal_market_keys[pair] = market_key
                        break
            for pair, sid in self.strategy_map:
                if pair in prices and self.executor.get_position(pair, strategy_id=sid) is not None:
                    if self._strict_market_orders and pair not in terminal_market_keys:
                        continue
                    await self.close_position(
                        pair=pair,
                        price=prices[pair],
                        current_time=current_time,
                        strategy_id=sid,
                        tag=END_OF_DATA_EXIT,
                    )
            if self._strict_market_orders:
                for _pair, _sid, position in self.executor.get_all_positions():
                    await self.repository.save_trade(position)
            self.executor.update_equity(
                current_time=current_time,
                prices=prices,
                low_prices=low_prices,
                high_prices=high_prices,
                portfolio_margin=self.portfolio_margin,
            )

        self.repository.trades.sort(key=lambda x: x.entry_date)

        return self.repository.trades, pd.DataFrame(self.executor.equity_curve).set_index(
            "timestamp"
        )


__all__ = ["END_OF_DATA_EXIT", "Backtester", "StrategyRun"]

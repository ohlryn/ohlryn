"""Driving one canonical ``IStrategy`` live, so nobody writes a second strategy.

A strategy is written once, for research. What differs between backtesting it
and running it against a venue is not the strategy -- it is where the candles
come from, when a row is allowed to be read, what a position is, and how a
decision becomes an order. All four are execution concerns, and this is where
they are absorbed.

What the driver hides from a strategy: candle refresh, the moments it is
asked at, the closed-candle cutoff, order identity, the coordinator,
credentials, the release lock, the runtime directory and the checkpoint. A strategy sees the same
``DataProvider``, ``TradeExecutor`` and ``Repository`` it sees in a backtest,
and answers the same callbacks.

The causal rule it reproduces is the backtest's own: **the decision on the
candle in progress is a function of the row of the candle that closed before
it**, and it transacts at the price the new candle opened at. A backtest reads
that as ``signals[ci - 1]`` filling at ``open[ci]``; this reads it as the last
interval-complete row of a live frame, acted on now.

Two things are deliberately *not* absorbed, because absorbing them would be
inventing behaviour rather than reproducing it:

- A callback the backtest resolves against a candle's own high and low has no
  live counterpart at decision time -- the candle has not happened yet. Such a
  strategy is refused by :func:`undriven_callbacks`, by name, rather than run
  with that part of it silently dropped.
- A simulated fill is instant and a real one is not. So a decision that would
  open and close inside one backtest candle opens here and closes at a later
  candle, once the position it would close exists.

When the driver is asked is the runner's business, and there are four doors:
``on_candle_close`` is the closed candle (the backtest's loop body, in the
backtest's order), ``on_lead`` is the entry decided a few seconds before the
close, ``watch_prices`` is a pushed price checked against the levels already
registered -- no strategy callback is asked there -- and ``on_order_settled``
is what one of this strategy's orders ending asks for.
"""

from __future__ import annotations

import asyncio
import logging
import math
import numbers
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from types import MappingProxyType
from typing import Any

import pandas as pd

from ohlryn.application.live.bot_config import LiveOrderPolicy
from ohlryn.application.live.candle_cache import LiveCandleCache, StrategyCandles
from ohlryn.application.live.decrease_sizing import Shortfall, shortfall, swept_amount
from ohlryn.application.live.driven_capabilities import (
    DRIVER_CAPABILITY,
    preflight_driven_strategy,
)
from ohlryn.application.live.driven_services import (
    DriverRepository,
    DriverTradeExecutor,
    UnboundDataProvider,
)
from ohlryn.application.live.errors import LiveConfigError, LivePluginError
from ohlryn.application.live.grid_state import grid_attempt_record
from ohlryn.application.live.handler import CancelOrder, LiveContext, OrderCommand, SubmitOrder
from ohlryn.application.live.monitoring import StrategyMarketState
from ohlryn.application.live.notify import ALERT_OWNED
from ohlryn.application.live.position_ledger import NET_TOLERANCE
from ohlryn.application.live.selection_state import load_selection, save_selection
from ohlryn.application.live.session_candles import SessionCandles
from ohlryn.application.live.shared_config import (
    PROTECTIVE_PLACEMENTS,
    InstrumentUniverse,
    StrategyDataRequirements,
)
from ohlryn.application.live.stored_candles import LocalCandleStore, StoreAuxiliaryReads
from ohlryn.application.live.trade_notifications import protection_fill_count
from ohlryn.backtest._validation import SpecValidationError
from ohlryn.backtest.engine.numbers import exact_number
from ohlryn.backtest.engine.orders import EntryTarget
from ohlryn.backtest.engine.parameters import (
    StrategyParameterError,
    auto_convert_strategy_params,
    validate_strategy_parameters,
)
from ohlryn.backtest.engine.schedule_params import (
    ScheduleContractError,
    build_parameter_schedule,
)
from ohlryn.backtest.execution import (
    ResolvedOrder,
    resolve_long_entry_target_fill_price,
    resolve_order_spec,
    resolve_short_entry_target_fill_price,
    resolve_stop_loss_fill_price,
    resolve_take_profit_fill_price,
    resolve_take_profit_order,
)
from ohlryn.backtest.schedule import ParameterSchedule, ParameterScheduleCursor
from ohlryn.backtest.spec import InstrumentSpec
from ohlryn.calendar import (
    TradingCalendar,
    get_calendar,
    intervals_overlap_open,
    is_order_eligible,
    next_open,
    order_session,
    session_bounds,
    session_close,
)
from ohlryn.data import parse_timeframe
from ohlryn.data.signal_inputs import SignalCandleReader
from ohlryn.live import (
    CONDITIONAL_ORDER_TYPES,
    EntryCapital,
    ExecutionOrderRole,
    ExecutionOrderSnapshot,
    ExecutionStatus,
    IExchange,
    InstrumentCatalogSnapshot,
    OrderIntent,
    OrderSide,
    StrategyRisk,
)
from ohlryn.live._order_identity import (
    compact_client_order_id,
    compact_grid_order_id,
    is_compact_grid_order_id,
    new_grid_order_id,
    new_position_order_id,
)
from ohlryn.live._quantity import quantity_difference
from ohlryn.live.trace import TraceStage, trace_current, trace_key, traced
from ohlryn.models.trade import (
    EntryCandidate,
    EntryTargetContext,
    GridEntry,
    OrderSpec,
    OrderType,
    PositionEffect,
    PositionSide,
    StopLossTakeProfitContext,
    TakeProfitRequest,
    Trade,
)
from ohlryn.models.trade import (
    Order as TradeOrder,
)
from ohlryn.strategy import (
    IStrategy,
    StrategyDataView,
    analyze_signals,
    entry_signals,
    wants_signal_exit,
)
from ohlryn.strategy.capabilities import preflight_strategy, require_capabilities
from ohlryn.strategy.portfolio import PortfolioTargetError
from ohlryn.strategy.portfolio_execution import (
    LimitLadder,
    PortfolioExecution,
    portfolio_execution,
    require_one_execution,
)
from ohlryn.strategy.schedule_metadata import (
    resolve_parameter_contracts,
    runtime_only_schedule_keys,
)
from ohlryn.strategy_data import IMMEDIATE
from ohlryn.warmup import resolve_warmup_budget

logger = logging.getLogger("ohlryn.live")


#: How a decision is spelled inside a client order id. Short and stable: the id
#: has to be reproducible by a process that restarts, so it is derived from
#: facts a restarted process still has rather than from anything it counted.
@dataclass(frozen=True, slots=True)
class _Attempt:
    """One placement of a decision that may take more than one."""

    identity: str
    at_market: bool
    #: Whether nothing further can be placed for this decision after this one.
    final: bool


@dataclass(frozen=True, slots=True)
class _Placement:
    """Where one attempt stands once the retries owed for its refusals are followed."""

    #: The last order placed for it, or ``None`` when none has been.
    latest: ExecutionOrderSnapshot | None
    #: What the next order is called, when the last one was refused.
    retry: str | None = None
    #: When that order may be placed.
    due: datetime | None = None


@dataclass(frozen=True, slots=True)
class _Working:
    """A decision whose order has been placed and has not been answered yet.

    Held so the next attempt can be placed without asking the strategy again.
    Re-deciding would be the wrong question: what a candle asked for does not
    change while an order for it is being worked, and running the decision
    again once the position has moved would route it to a different stage of
    the same candle -- an entry that filled would be looked at for an exit.

    In memory only. A process that restarts loses this and re-decides the
    closed candle from scratch, which lands in the same place: the attempts are
    counted off the order book, so the first one is not asked for twice.
    """

    closed_at: datetime
    decision: str
    stop_key: str | None
    side: OrderSide
    amount: float
    logical_risk: StrategyRisk
    tag: str | None
    order: ResolvedOrder
    #: The price this decision was made at, for slippage on a market attempt.
    reference_price: float | None = None


#: Where a live strategy's sizing capital comes from: its weighted share of the
#: account's wallet balance (unrealized profit excluded), re-read with the
#: account. ``basis_at`` is when that balance was last applied.
CAPITAL_SOURCE = "account_wallet_times_weight"

#: What ``_schedule_index`` holds before the first interval has been chosen.
#: Below every sentinel the cursor answers with, so the first resolution always
#: counts as a change and the parameters are put in effect rather than assumed.
_NO_INTERVAL_YET = -4

#: How far, as a fraction of its tagged level price, a ledger fill may sit from
#: that level and still be read as it. Above a venue's tick rounding (0.01% on
#: a 0.25 price with a 0.0001 tick), well below the spacing between two levels.
_GRID_FILL_TICK_TOLERANCE = 0.001

_ENTRY_LONG = "el"
_ENTRY_SHORT = "es"
_EXIT = "x"
_STOP_LOSS = "sl"
_VENUE_STOP = "vsl"
_TAKE_PROFIT = "tp"
_ADJUST = "adj"
_GRID = "g"
_VENUE_TAKE_PROFIT = "vtp"
#: The venue target last placed smaller than the position because another owner
#: leaned the other way on the account. Only that one is grown back.
_VENUE_TAKE_PROFIT_CUT_DOWN = "live_venue_take_profit_cut_down"
_ENTRIES = frozenset({_ENTRY_LONG, _ENTRY_SHORT})

#: How long an entry the venue refused waits before it is placed again: the
#: first wait, doubled after every refusal up to the longest. A refusal took
#: nothing -- no order, no position -- so the candle's signal still stands and
#: is owed an order; what the wait buys is not asking a venue that has just
#: said no every five seconds. A refusal that clears on its own (a throttle,
#: margin freed by another fill) or once an operator acts (an agreement signed)
#: is placed again within a minute of the first wait. One that never clears
#: costs at most two requests an hour, well inside every venue's order budget,
#: until the candle it belongs to is replaced.
_REFUSAL_RETRY_FIRST = timedelta(minutes=1)
_REFUSAL_RETRY_LONGEST = timedelta(minutes=30)

#: How long after a candle's close its decision is scheduled. The venue
#: publishes the closed bar and the first bar of the next candle a moment
#: after the boundary, and the management callbacks want that next open.
CANDLE_CLOSE_GRACE = timedelta(seconds=1)

#: How a candle whose decision could not be reached -- the venue has not
#: published the closed bar yet, a read failed -- is asked again: the first
#: wait, doubled, up to the longest. A candle is never left undecided for
#: the clock's sake; it is asked again inside its own span.
_DECISION_RETRY_FIRST = timedelta(seconds=1)
_DECISION_RETRY_LONGEST = timedelta(seconds=30)

#: How many times a decrease a management callback asked for is asked for
#: again in the same candle after the venue refused it or filled it in part.
#: A bound, because a venue that refuses every time is not made to accept by
#: being asked a fourth time, and the next candle asks afresh.
DECREASE_RETRIES = 3


@dataclass(frozen=True, slots=True)
class _EntryWatch:
    """A breakout level the engine watches on the price stream for one candle.

    What ``long_entry_target`` answered when the market had not reached it and
    the venue is not holding the order: the level, the side, the candle it
    belongs to, and the size already decided for it. Reached, it becomes the
    market entry that decision would have placed; the candle ending unreached
    withdraws it, exactly as the venue order's deadline would.
    """

    side: PositionSide
    trigger: float
    closed_at: datetime
    amount: float
    tag: str | None


@dataclass(frozen=True, slots=True)
class _ManagedDecrease:
    """A decrease a management callback asked for, remembered until it settles.

    The venue may refuse it or fill part of it. The callback is then asked
    again in the same candle -- it sees the smaller position and asks for the
    rest -- up to `DECREASE_RETRIES` times. An increase is not: it waits for
    the next candle, as it would have anyway.
    """

    symbol: str
    closed_at: datetime
    #: ``adj`` for `adjust_trade_position`, ``x`` for `custom_exit`.
    kind: str
    attempt: int
    rate: float


class LiveStrategyDriver:
    """One canonical ``IStrategy``, driven as a live decision maker.

    Answers the :class:`~ohlryn.application.live.handler.LiveHandler`
    contract, so the runner, the order gate, the coordinator and the checkpoint
    are the same ones a hand-written live plugin uses. What changes is who
    writes the decision.
    """

    def __init__(
        self,
        *,
        strategy_id: str,
        strategy_type: type[IStrategy],
        params: Mapping[str, Any],
        pair_params: Mapping[str, Mapping[str, Any]] | None = None,
        instrument_ids: Sequence[str],
        instrument_universe: InstrumentUniverse | None = None,
        requirements: StrategyDataRequirements,
        capital_weight: float,
        calendar: TradingCalendar | None = None,
        stop_loss_placement: str = "local",
        take_profit_placement: str = "local",
        entry_target_placement: str = "venue",
        conditional_orders_supported: bool = True,
        entry_lead_seconds: float = 0.0,
        parameter_schedule: Sequence[Mapping[str, Any]] | None = None,
        order_policy: LiveOrderPolicy | None = None,
        candle_store: LocalCandleStore | None = None,
        signal_reader: SignalCandleReader | None = None,
        candle_cache: LiveCandleCache | None = None,
    ) -> None:
        if not isinstance(strategy_type, type) or not issubclass(strategy_type, IStrategy):
            raise LivePluginError(
                f"the live driver drives an IStrategy subclass, not {strategy_type!r}"
            )
        if type(strategy_id) is not str or not strategy_id.strip():
            raise LiveConfigError("a driven strategy needs a non-empty strategy_id")
        if ":" in strategy_id:
            # New venue IDs are opaque, but restart compatibility also checks
            # the exact colon-delimited ID emitted by older releases. A colon
            # here would make that legacy candidate ambiguous.
            raise LiveConfigError(
                f"a driven strategy_id must not contain ':' while legacy order IDs are "
                f"supported: {strategy_id!r}"
            )
        if not instrument_ids and instrument_universe is None:
            raise LiveConfigError(f"strategy {strategy_id!r} drives no instruments")
        require_capabilities([DRIVER_CAPABILITY])
        preflight_driven_strategy(strategy_type)

        self.strategy_id = strategy_id
        self._requirements = requirements
        self._signal_reader = signal_reader
        # The series read from the venue: a strategy's session candles are
        # built from finer ones, which are read in their place.
        self._series_timeframes = tuple(
            requirements.session_bars_from
            if timeframe == requirements.primary_timeframe
            and requirements.session_bars_from is not None
            else timeframe
            for timeframe in requirements.timeframes
        )
        self._timeframe_labels = MappingProxyType(
            {parse_timeframe(timeframe): timeframe for timeframe in self._series_timeframes}
        )
        self._calendar = calendar or get_calendar("always_open")
        # When the strategy's candles open and close: on the UTC grid of its
        # timeframe, or one per session of its calendar.
        self._clock: _GridClock | _SessionClock = (
            _GridClock(parse_timeframe(requirements.primary_timeframe))
            if requirements.session_bars_from is None
            else _SessionClock(self._calendar)
        )
        # A decision on a session's last candle fills after the close, before
        # the next session opens, rather than at that open.
        self._fills_after_close = requirements.after_close_fill == IMMEDIATE
        # Sorted, as the backtest sorts its pairs. A strategy whose callbacks
        # carry state from one instrument to the next would otherwise be walked
        # in one order by the research run and another by the live one, and the
        # two would stop predicting each other for a reason no reader would
        # find in the strategy.
        self._instrument_ids = tuple(sorted(instrument_ids))
        self._instrument_specs: dict[str, InstrumentSpec] = {}
        self._instrument_universe = instrument_universe
        self._universe_snapshot_identity: str | None = None
        self._universe_refresh_at: datetime | None = None
        if stop_loss_placement not in PROTECTIVE_PLACEMENTS:
            raise LiveConfigError(
                f"stop loss placement must be one of {list(PROTECTIVE_PLACEMENTS)}"
            )
        self._stop_loss_placement = stop_loss_placement
        if take_profit_placement not in PROTECTIVE_PLACEMENTS:
            raise LiveConfigError(
                f"take profit placement must be one of {list(PROTECTIVE_PLACEMENTS)}"
            )
        self._take_profit_placement = take_profit_placement
        if entry_target_placement not in PROTECTIVE_PLACEMENTS:
            raise LiveConfigError(
                f"entry target placement must be one of {list(PROTECTIVE_PLACEMENTS)}"
            )
        self._entry_target_placement = entry_target_placement
        # Decided once, from what the venue declares: a ``venue`` placement on
        # a venue that holds no conditional order is carried out by the engine
        # watching the price, which is what ``local`` is.
        self._venue_conditionals = bool(conditional_orders_supported)
        self._candle = parse_timeframe(requirements.primary_timeframe)
        self._candidates: list[EntryCandidate] = []
        self._now = datetime.now(UTC)
        # Resolved when the run starts, from the account it will trade. A
        # weight rather than an amount because an account grows and shrinks: a
        # number written in a config is right on the day it is written and
        # wrong afterwards, and the backtest has always read capital the same
        # way -- a multiple of what the account holds.
        self._capital_weight = max(float(capital_weight), 0.0)
        self._executor = DriverTradeExecutor(0.0, self._capital_weight)
        self._capital_basis_at: datetime | None = None
        self._repository = DriverRepository()
        self._view: StrategyDataView | None = None
        # Two maps, because analysing a candle and deciding on it fail
        # differently. Analysis of a closed candle cannot answer differently
        # however often it is asked, so it is done once -- that is work
        # avoidance, and an hourly strategy on a five-second tick would
        # otherwise walk its whole history twelve times an hour for nothing.
        # A *decision* can be skipped for a reason that passes: an order from
        # the previous candle still working, a price read that timed out. Those
        # have to be retried while the candle is still current, so the decision
        # is gated on its own map and that map is written only once a decision
        # has actually been reached.
        self._analyzed_through: dict[str, datetime] = {}
        self._decided_through: dict[str, datetime] = {}
        # What each instrument's last decided candle asked for and the entry
        # orders it produced, for the operator screen. Not restored: after a
        # restart it is honestly unknown until the next candle is decided.
        self._signals: dict[str, dict[str, Any]] = {}
        # Why the runner held back an entry this driver asked for, by its id.
        self._held: dict[str, str] = {}
        # A resting grid is reconciled once per completed primary candle.
        # Keep this separate from signal decisions, which may be deferred by
        # an outstanding order while the grid can still be reconciled.
        self._grid_checked_through: dict[str, datetime] = {}
        self._grid_replacing: set[str] = set()
        # Decisions whose order is placed and not yet answered, so a later tick
        # can place the next attempt without asking the strategy again. Only a
        # strategy that asked for retries or a market fallback puts anything
        # here; without one, a decision is placed once and this stays empty.
        self._working: dict[str, _Working] = {}
        # The refused entry orders each instrument's candle has been decided
        # again for, so a decision that declined on a try is not re-asked
        # every tick. Emptied when a candle is decided afresh, and in memory
        # only: a restart decides the candle afresh too.
        self._reasked: dict[str, set[str]] = {}
        # How long before a candle closes this run is willing to treat it as
        # closed. Zero, and nothing below it happens: the run waits for the
        # close as it always did.
        self._entry_lead = timedelta(seconds=max(float(entry_lead_seconds), 0.0))
        # True only while `on_lead` runs: the one stretch in which the candle
        # being written is read as the newest closed one.
        self._leading = False
        # The close each instrument's lead decision last placed an order for.
        # That candle's close is not decided again for an entry.
        self._lead_placed_through: dict[str, datetime] = {}
        # The close the last lead window was asked for, so its opening is not
        # named again once it has had its turn.
        self._lead_window_asked: datetime | None = None
        # Breakout levels the engine is watching, per instrument.
        self._entry_watch: dict[str, _EntryWatch] = {}
        # Decreases a management callback asked for, by client order id, and
        # how many times each candle has asked again.
        self._managed_decreases: dict[str, _ManagedDecrease] = {}
        self._decrease_retries: dict[tuple[str, datetime], int] = {}
        # When a candle whose decision was not reached is asked again, per
        # instrument, and how many times it has been.
        self._decision_retry_at: dict[str, datetime] = {}
        self._decision_retries: dict[str, int] = {}
        # When a refused entry's next attempt is due, per instrument, read off
        # the order book as the candle is decided.
        self._refusal_due: dict[str, datetime] = {}
        # A venue's definitive refusal of a protective order, per (instrument,
        # kind): how many in a row, and when it is asked again. The engine
        # holds the level against the price in between.
        self._protective_refusals: dict[tuple[str, str], tuple[int, datetime]] = {}
        # The next bar's open per instrument, read with the closed candle, for
        # the management callbacks that are asked at that price.
        self._next_open: dict[str, tuple[datetime, float]] = {}
        # The moment the management callbacks of the close being decided are
        # asked at: the new candle's open. None outside a close.
        self._callback_time: datetime | None = None
        # Per instrument: the closed candle being managed and which management
        # callbacks have been asked for it. A close asked again inside the same
        # candle -- a retry, a smoke round -- asks each of them once.
        self._asked_at_close: dict[str, tuple[datetime, set[str]]] = {}
        # Per instrument: the candle whose close was cut short -- a decision
        # deferred behind an order this run is working, or a resize placed
        # before the exits were asked -- and what has to have settled before
        # it is asked again inside the same candle. There is no tick to ask
        # again on; the order's own settlement is what asks.
        self._close_deferred: dict[str, tuple[datetime, str]] = {}
        # Whether the last decision was held back for a closed session.
        self._session_closed = False
        # A declared parameter schedule, resolved once the strategy is built.
        self._schedule: ParameterSchedule | None = None
        self._schedule_cursor: ParameterScheduleCursor | None = None
        self._runtime_only_schedule_keys: frozenset[str] = frozenset()
        # No interval chosen yet, which is distinct from every answer the
        # cursor can give -- including its negative ones.
        self._schedule_index = _NO_INTERVAL_YET
        self._base_parameters: dict[str, Any] = {}
        self._base_parameters_by_strategy: dict[int, dict[str, Any]] = {}
        self._declared_parameter_schedule = (
            None
            if parameter_schedule is None
            else tuple(dict(entry) for entry in parameter_schedule)
        )
        self._order_policy = order_policy
        # Series this tick has already read, all at once at its start, so the
        # walk across instruments does not ask for them again even where the
        # answer was short of the candle it waited for.
        self._refreshed: set[tuple[str, timedelta]] = set()
        # The run's candle series, which this strategy reads and other
        # strategies of the same run may read too. Subscribed here rather than
        # at start, so the history every strategy declares is known before any
        # of them reads: the first read of a shared series is then long enough
        # for all of them. A driver built on its own reads a cache of its own.
        candles = (candle_cache or LiveCandleCache()).subscribe(
            calendar=self._calendar,
            labels=self._timeframe_labels,
            history={
                duration: self._history_budget(timeframe)
                for duration, timeframe in self._timeframe_labels.items()
            },
            store=candle_store,
        )
        self._candles: StrategyCandles | SessionCandles = (
            candles
            if requirements.session_bars_from is None
            else SessionCandles(
                candles,
                primary=self._candle,
                source=parse_timeframe(requirements.session_bars_from),
                calendar=self._calendar,
                strategy_id=strategy_id,
            )
        )
        self._candle_store = candle_store
        self._candles.hold(self._instrument_ids)
        overrides = pair_params or {}
        try:
            validate_strategy_parameters(strategy_type, params, label=f"strategy {strategy_id!r}")
            for instrument_id, parameters in overrides.items():
                validate_strategy_parameters(
                    strategy_type,
                    parameters,
                    label=f"strategy {strategy_id!r} overriding {instrument_id}",
                )
        except StrategyParameterError as exc:
            raise LiveConfigError(str(exc)) from exc

        def build(parameters: Mapping[str, Any]) -> IStrategy:
            strategy = strategy_type(
                timeframe=requirements.primary_timeframe,
                trade_executor=self._executor,
                data_provider=UnboundDataProvider(),  # type: ignore[arg-type]
                repository=self._repository,
            )
            converted = auto_convert_strategy_params(strategy, dict(parameters))
            for key, value in converted.items():
                if not hasattr(strategy, key):
                    raise LiveConfigError(
                        f"strategy {strategy_id!r} was given a parameter it does not "
                        f"declare: {key!r}"
                    )
                setattr(strategy, key, value)
            vars(strategy)["_configured_parameter_keys"] = tuple(converted)
            strategy.strategy_id = strategy_id
            preflight_strategy(strategy)
            preflight_driven_strategy(strategy)
            return strategy

        self._default_strategy = build(params)
        self._strategy = self._default_strategy
        unknown_overrides = sorted(set(overrides) - set(self._instrument_ids))
        if self._instrument_universe is None and unknown_overrides:
            raise LiveConfigError(
                f"strategy {strategy_id!r} has pair_params for unselected instrument "
                f"{unknown_overrides[0]!r}"
            )
        override_strategies = {
            instrument_id: build({**dict(params), **dict(parameters)})
            for instrument_id, parameters in overrides.items()
        }
        self._strategy_by_instrument: dict[str, IStrategy] = {}
        for instrument_id in self._instrument_ids:
            self._strategy_by_instrument[instrument_id] = override_strategies.get(
                instrument_id, self._strategy
            )
        self._strategies = tuple(
            {
                id(strategy): strategy
                for strategy in (self._default_strategy, *override_strategies.values())
            }.values()
        )
        self._override_strategies = override_strategies
        # Chosen once, from the built instance, the way the loop decides it:
        # a strategy ranks if it wrote a ranking callback or declared a cap on
        # how many positions it may hold at a time.
        self._ranks = (
            type(self._strategy).rank_candidates is not IStrategy.rank_candidates
            or self._strategy.max_open_trades is not None
        )
        # Every built instance was held to both preflights above, because only
        # the instance carries callbacks bound by its constructor.
        self._selection_at: datetime | None = None
        self._ranked_candidates: list[Any] = []
        self._selected_candidates: list[Any] = []
        self._selection_selected_candidates: list[Any] = []
        self._selection_universe_snapshot_identity: str | None = None
        # The candidate rows the operator document last converted, with the
        # ranking they were converted from. A ranking is replaced, never edited,
        # so the same list is the same rows. See `operator_observation`.
        self._candidate_rows: tuple[list[Any], list[dict[str, Any]]] | None = None
        self._bind_schedule()
        from ohlryn.application.live.portfolio import PortfolioRebalancer

        # Sent as the strategy declares: at market, or quoted on its ladder.
        execution = self.portfolio_execution
        self._portfolio = PortfolioRebalancer(
            self.strategy_id,
            self._capital_weight,
            self.sizing_leverage_for,
            limit_orders=execution if isinstance(execution, LimitLadder) else None,
            capital_executor=self._executor,
            capital_basis=getattr(self._default_strategy, "capital_basis", "account_equity"),
            sessions=lambda at: order_session(self._calendar, at),
            due_at=lambda at: self._default_strategy.portfolio_rebalance_due(at),
        )

    @property
    def stop_at_venue(self) -> bool:
        """Whether this strategy's stop rests at the venue, as the venue allows."""

        return self._stop_loss_placement == "venue" and self._venue_conditionals

    @property
    def target_at_venue(self) -> bool:
        return self._take_profit_placement == "venue" and self._venue_conditionals

    @property
    def entry_target_at_venue(self) -> bool:
        return self._entry_target_placement == "venue" and self._venue_conditionals

    def placement_summary(self) -> dict[str, str]:
        """How each kind of order is actually enforced on this venue, for a report."""

        def effective(stated: str, at_venue: bool) -> str:
            if stated == "venue" and not at_venue:
                return "local (venue holds no conditional order)"
            return stated

        return {
            "stop_loss": effective(self._stop_loss_placement, self.stop_at_venue),
            "take_profit": effective(self._take_profit_placement, self.target_at_venue),
            "entry_target": effective(self._entry_target_placement, self.entry_target_at_venue),
        }

    @property
    def decision_retention(self) -> timedelta:
        """How long one decision's order has to stay recognisable.

        The coordinator forgets a terminal order after its policy's retired
        order TTL, and ``_submit`` recognising its own id is what keeps a
        restarted process from deciding a candle twice. So the id has to
        outlive the candle it belongs to: a decision made just after a candle
        closes stops mattering when the next one closes, one timeframe later.
        Twice that, so a clock that is a little behind does not land in the gap.
        """

        if isinstance(self._clock, _SessionClock) or self._fills_after_close:
            # The next session candle can close days later, over a holiday
            # weekend; and a candle filled after the close is decided anywhere
            # in the shut hours that follow it, a restart included.
            return 2 * _LONGEST_SESSION_GAP
        return 2 * parse_timeframe(self._requirements.primary_timeframe)

    # ---- the handler port ---------------------------------------------------

    async def start(self, context: LiveContext) -> None:
        """Bind this run's venue to the data the strategy reads, then open it."""

        self._now = context.now
        self._candles.bind(context.market)
        self._view = StrategyDataView(
            self._candles,
            clock=self._data_as_of,
            timeframes=self._requirements.timeframes,
            auxiliary=None
            if self._candle_store is None
            else StoreAuxiliaryReads(
                self._candle_store,
                frozenset(self._requirements.dividends),
                frozenset(self._requirements.macro),
                self._requirements.candle_inputs,
            ),
            signal_inputs=self._requirements.signal_inputs,
            signal_reader=self._signal_reader,
            # A session candle is known at its session's close.
            session_calendars=(
                {}
                if self._requirements.session_bars_from is None
                else {self._requirements.primary_timeframe: self._calendar}
            ),
        )
        for strategy in self._strategies:
            strategy.dp = self._view  # type: ignore[assignment]
        # Swapped in the same place and for the same reason as the data view:
        # a strategy is built while the run is still being assembled, and what
        # it will read from does not exist until the run owns its directory.
        for strategy in self._strategies:
            strategy.repository = context.store
        selection_known = await self._restore_selection(context)
        await self._bind_capital(context)
        await self._prefetch()
        await self._report_stray_conditionals(context)
        await self._report_open_positions(context)
        for strategy in self._strategies:
            await strategy.bot_start()
        if self._default_strategy.portfolio_rebalance_enable:
            if self._override_strategies:
                raise LiveConfigError("portfolio targets require one strategy configuration")
            if self._requirements.session_bars_from is not None:
                raise LiveConfigError(
                    "a portfolio target does not run on session candles live; it orders on its "
                    "own schedule"
                )
            if self._fills_after_close:
                # Refused by its backtest too, so neither verifies what the other runs.
                raise LiveConfigError(
                    "a portfolio target does not fill after the close; it orders on its own "
                    "schedule"
                )
            if (
                self._order_policy is not None
                and self._order_policy.order_type is not OrderType.MARKET
            ):
                raise LiveConfigError("portfolio rebalance requires market execution")
            if self._stop_loss_placement != "local" or self._take_profit_placement != "local":
                raise LiveConfigError("portfolio rebalance requires local protective orders")
            await self._portfolio.restore(context)
        elif not selection_known:
            await self._recover_selection(context)

    async def _restore_selection(self, context: LiveContext) -> bool:
        """Restore operator evidence without replaying a strategy decision."""

        if not self._ranks:
            return True
        try:
            snapshot = await load_selection(context.store, strategy_id=self.strategy_id)
        except Exception:
            logger.warning(
                "strategy %s ignored unreadable saved selection state",
                self.strategy_id,
                exc_info=True,
            )
            return True
        if snapshot is None:
            return False
        self._selection_at = snapshot.captured_at
        self._ranked_candidates = list(snapshot.candidates)
        self._selection_selected_candidates = list(snapshot.selected)
        self._selection_universe_snapshot_identity = snapshot.universe_snapshot_identity
        return True

    async def _recover_selection(self, context: LiveContext) -> None:
        """Rebuild the last completed ranking pass for operator observation only.

        A release that predates durable selection snapshots can still have a
        position and a persisted rebalance date while carrying no candidate
        rows.  The analyzed candles retain the decision that produced that
        cycle, so replay only its ranking and save the result.  No confirmation,
        sizing, or order callback is asked here.
        """

        view = self._view
        if view is None:  # pragma: no cover - start binds it before recovery
            return
        try:
            frames: dict[str, pd.DataFrame] = {}
            latest_closed: datetime | None = None
            signal_at: datetime | None = None
            current_strategy = self._strategy
            try:
                for symbol in self._instrument_ids:
                    self._strategy = self._strategy_by_instrument[symbol]
                    raw = view.load_ohlcv_data(symbol, self._requirements.primary_timeframe)
                    if raw.empty:
                        continue
                    closed_at = _as_utc(raw.index[-1])
                    await self._publish_analysis(symbol, view, raw, closed_at)
                    analyzed = self._analyzed_frame(symbol)
                    if analyzed is None or analyzed.empty:
                        continue
                    frames[symbol] = analyzed
                    latest_closed = (
                        closed_at if latest_closed is None else max(latest_closed, closed_at)
                    )
                    signals = analyzed["enter_long"].fillna(0).astype(bool)
                    if self._strategy.can_short:
                        signals |= analyzed["enter_short"].fillna(0).astype(bool)
                    signalled = analyzed.index[signals]
                    if len(signalled):
                        instant = _as_utc(signalled[-1])
                        signal_at = instant if signal_at is None else max(signal_at, instant)
            finally:
                self._strategy = current_strategy

            # A signal on the newest closed candle belongs to the normal live
            # tick.  Let that path rank and place together instead of ranking
            # it once here and again a moment later.
            if signal_at is None or latest_closed is None or signal_at >= latest_closed:
                return

            selected_at = signal_at + self._candle
            candidates: list[EntryCandidate] = []
            current_strategy = self._strategy
            try:
                for symbol in self._instrument_ids:
                    analyzed = frames.get(symbol)
                    if analyzed is None or pd.Timestamp(signal_at) not in analyzed.index:
                        continue
                    self._strategy = self._strategy_by_instrument[symbol]
                    row = analyzed.loc[pd.Timestamp(signal_at)]
                    price = float(row["close"])
                    for side in entry_signals(
                        enter_long=_flag(row, "enter_long"),
                        enter_short=_flag(row, "enter_short"),
                        can_short=self._strategy.can_short,
                    ):
                        target = await self._entry_target(
                            context,
                            symbol,
                            side,
                            price,
                            row,
                            at=selected_at,
                        )
                        if target is not None and target.trigger is None:
                            candidates.append(
                                EntryCandidate(
                                    pair=symbol,
                                    strategy_id=self.strategy_id,
                                    side=side,
                                    entry_price=target.entry_price,
                                    tag=_tag(row),
                                )
                            )
                if not candidates:
                    return
                self._strategy = self._strategy_by_instrument[candidates[0].pair]
                ranked = list(
                    await self._strategy.rank_candidates(
                        current_time=selected_at,
                        candidates=list(candidates),
                    )
                )
            finally:
                self._strategy = current_strategy

            ranked_ids = {id(candidate) for candidate in ranked}
            self._ranked_candidates = [
                *ranked,
                *(
                    candidate
                    for candidate in candidates
                    if id(candidate) not in ranked_ids and candidate.ranking_data is not None
                ),
            ]
            cap = self._default_strategy.max_open_trades
            self._selection_selected_candidates = ranked if cap is None else ranked[:cap]
            self._selection_at = selected_at
            self._selection_universe_snapshot_identity = self._universe_snapshot_identity
            await save_selection(
                context.store,
                strategy_id=self.strategy_id,
                captured_at=selected_at,
                candidates=self._ranked_candidates,
                selected=self._selection_selected_candidates,
                universe_snapshot_identity=self._selection_universe_snapshot_identity,
            )
            logger.info(
                "strategy %s recovered %d candidates from the selection at %s",
                self.strategy_id,
                len(self._ranked_candidates),
                selected_at.isoformat(),
            )
        except Exception:
            logger.warning(
                "strategy %s could not recover its last selection state",
                self.strategy_id,
                exc_info=True,
            )

    async def _bind_capital(self, context: LiveContext) -> None:
        """Give this strategy its share of what the account actually holds.

        The wallet balance, not equity: an open position's unrealized profit is
        not capital yet, and a run restarted beside one would otherwise size
        every entry until the next restart against a profit it never took.
        `get_capital` answers this; `get_equity` adds the unrealized part for
        a strategy that wants it, which counted here as well would count twice.

        Read here once so the first tick has a figure, then followed as the
        run reads the account (`follow_account`) -- the backtest's capital is
        its ledger cash, which every closed trade moves, and a live run held
        to its startup balance would not size the way it was tested.
        """

        try:
            balances = await context.market.get_balance()
        except Exception as exc:
            raise LiveConfigError(
                f"strategy {self.strategy_id!r} could not read the account balance its "
                f"capital weight applies to: {exc}"
            ) from None
        currency = getattr(context.market, "balance_currency", "")
        holding = balances.get(currency)
        wallet = 0.0 if holding is None else float(holding.total)
        self.follow_account(
            wallet,
            at=context.now,
            unrealized_pnl=None if holding is None else float(holding.unrealized_pnl),
        )
        logger.info(
            "strategy %s: %g of the account's %g %s wallet balance",
            self.strategy_id,
            self._executor.get_capital(),
            wallet,
            currency,
        )

    def follow_account(
        self,
        wallet_balance: float,
        *,
        at: datetime,
        unrealized_pnl: float | None = None,
    ) -> None:
        """Size against this share of the account's wallet balance from now on.

        Called with each balance the run reads -- every stream safety-net
        interval -- so realized profit and loss, fees, funding and transfers
        reach the sizing capital without a read of its own. Between readings
        the figure stands still; a trade closed since the last one is counted
        at the next. The account's unrealized profit from the same reading is
        kept beside it, for the record an entry carries.
        """

        self._executor.current_capital = wallet_balance
        self._executor.account_unrealized_pnl = unrealized_pnl
        self._capital_basis_at = at

    def _bind_schedule(self) -> None:
        """Read the parameter schedule this strategy declares, if it declares one.

        Built through the same function the backtest builds it with, so a
        schedule that one mode accepts is one the other accepts, and the
        intervals are read the same way.
        """

        declared = (
            self._strategy.param_schedule
            if self._declared_parameter_schedule is None
            else self._declared_parameter_schedule
        )
        if not declared:
            return
        try:
            for index, entry in enumerate(declared):
                validate_strategy_parameters(
                    type(self._default_strategy),
                    entry["params"],
                    label=f"strategy {self.strategy_id!r} in schedule window {index}",
                    scheduled=True,
                )
            self._schedule = build_parameter_schedule(
                declared,
                strategy_id=self.strategy_id,
                indicator_param_keys=self._strategy.indicator_param_keys,
                parameter_contracts=resolve_parameter_contracts(type(self._strategy)),
            )
        except (KeyError, ScheduleContractError, StrategyParameterError) as exc:
            raise LiveConfigError(
                f"strategy {self.strategy_id!r} has invalid schedule: {exc}"
            ) from exc
        if "custom_leverage" in self._schedule.scheduled_keys:
            # The venue is set to one leverage before the first tick and the
            # account holds it for the whole run. A schedule that moved it
            # would size later orders at a multiple the account was never set
            # to -- and the number that decides a liquidation is the account's.
            # Refused here rather than applied, because a live run cannot
            # honour it and pretending otherwise is what loses money.
            raise LiveConfigError(
                f"strategy {self.strategy_id!r} schedules custom_leverage; a live run sets "
                "the account's leverage once, before its first tick, so a schedule that "
                "moves it would trade at a multiple the account was never set to"
            )
        try:
            require_one_execution(
                self._default_strategy, (entry.parameters for entry in self._schedule.entries)
            )
        except PortfolioTargetError as exc:
            raise LiveConfigError(f"strategy {self.strategy_id!r}: {exc}") from None
        self._schedule_cursor = ParameterScheduleCursor(self._schedule)
        self._runtime_only_schedule_keys = runtime_only_schedule_keys(self._strategy)
        # What applies before any interval has started, captured before
        # anything is put in effect.
        self._base_parameters_by_strategy = {
            id(strategy): {key: getattr(strategy, key) for key in self._schedule.scheduled_keys}
            for strategy in self._strategies
        }
        self._base_parameters = self._base_parameters_by_strategy[id(self._strategy)]

    def _last_started_interval(self, schedule: ParameterSchedule) -> int | None:
        """The latest interval that has already begun, or ``None`` before the first.

        What a live run does where the schedule does not reach. A backtest is
        walked across a whole span and answers this with the policy the
        document declares; a live process is dropped into one instant, and the
        instant it is dropped into is routinely past the end of a schedule that
        was searched months ago. Falling back there to the values the strategy
        was configured with would put an unsearched strategy on a live account
        without anything having decided to, so the values that were in effect
        up to that point are held instead.

        Read off the schedule rather than off what this process has applied, so
        a run that starts after the end holds the same interval a run that
        reached it by ticking does.

        ``None`` only before the first interval starts, where there is no
        earlier one to hold and the strategy's own values are all there is.
        """

        started = [
            index for index, entry in enumerate(schedule.entries) if entry.start <= self._now
        ]
        return started[-1] if started else None

    def _apply_schedule(self) -> None:
        """Put the parameters this instant is under into effect.

        The backtest answers this by precomputing an analyzed frame for every
        interval and swapping between them, which it can do because it holds
        the whole series before it starts. A live run has no later candles to
        precompute from, and needs none: it drops what was analyzed under the
        old parameters, and the next closed candle is analyzed again through
        the same pass a backtest analyzes with.

        The decision cursor is deliberately *not* dropped. A boundary in a live
        run can fall in the middle of a candle, and re-deciding one that has
        already been answered would be two decisions on one candle -- which is
        not what changing a parameter means.
        """

        cursor, schedule = self._schedule_cursor, self._schedule
        if cursor is None or schedule is None:
            return
        index = cursor.index_for(self._now)
        if index == self._schedule_index:
            return
        self._schedule_index = index
        held: int | None = index
        if index < 0:
            held = self._last_started_interval(schedule)
            if held is not None:
                logger.warning(
                    "strategy %s: no schedule interval covers %s; holding the values of the "
                    "one that ran up to it (from %s). A deployed strategy reverting to the "
                    "values it carried before any search chose any is not a smaller decision "
                    "than keeping the last ones chosen -- it is an unvalidated one",
                    self.strategy_id,
                    self._now.isoformat(),
                    schedule.entries[held].start.isoformat(),
                )
        changed: set[str] = set()
        parameters: Mapping[str, Any] = {}
        for strategy in self._strategies:
            base = self._base_parameters_by_strategy[id(strategy)]
            parameters = {**base, **schedule.entries[held].parameters} if held is not None else base
            changed.update(
                key for key, value in parameters.items() if getattr(strategy, key) != value
            )
            for key, value in parameters.items():
                setattr(strategy, key, value)
        if not changed:
            return
        logger.info(
            "strategy %s: parameter schedule put %s in effect at %s",
            self.strategy_id,
            ", ".join(f"{key}={parameters[key]!r}" for key in sorted(changed)),
            self._now.isoformat(),
        )
        # A scheduled key affects analyzed data unless the strategy says it does
        # not, which is the direction the backtest reads it in too. Asking the
        # schedule's own effects instead would invert the default: those carry
        # "runtime-only" for every key nothing declared, so a strategy that
        # declared no indicator keys would change its parameters live and go on
        # deciding from indicators computed under the old ones -- while the same
        # strategy backtested recomputes.
        if changed - self._runtime_only_schedule_keys:
            self._analyzed_through.clear()

    async def _report_stray_conditionals(self, context: LiveContext) -> None:
        """Say what conditional orders are resting that this run did not place.

        A stop this run placed is one it manages: it is in the order book, it
        moves when the strategy moves it, and it is cancelled when the position
        ends. A stop it did *not* place -- left by a process whose checkpoint
        was lost, or put there by hand -- is a second opinion about when this
        position should end, and it will act on that opinion without telling
        anyone.

        Reported and not cancelled, for the reason the ledger does not adopt
        the venue's position: cancelling something this run did not place is
        destroying an instruction somebody else gave, and which of the two is
        right is not a thing a process can work out. What it can do is make
        sure nobody finds out afterwards.
        """

        if not self.stop_at_venue and not self.target_at_venue:
            return
        for symbol in self._instrument_ids:
            try:
                resting = await context.market.get_open_orders(symbol)
            except Exception:
                logger.exception("could not read the open orders on %s", symbol)
                continue
            managed = {order.client_order_id for order in context.order_book.all(symbol)}
            for order in resting:
                if order.type not in CONDITIONAL_ORDER_TYPES:
                    continue
                if order.client_order_id in managed:
                    continue
                logger.warning(
                    "%s: a %s order for %g is resting on %s that this run did not place "
                    "(venue id %s). It will act on its own trigger, and this run will not "
                    "move it or cancel it. Cancel it yourself if it is stale",
                    self.strategy_id,
                    order.type.value,
                    order.orig_qty,
                    symbol,
                    order.order_id,
                )

    def _report_shortfall(
        self,
        symbol: str,
        timeframe: str,
        duration: timedelta,
    ) -> None:
        """Report when the venue has fewer closed bars than the declared depth.

        A venue that publishes the series but has closed fewer candles than the
        strategy declared is not broken -- a young instrument looks exactly
        like this. More history arrives only as new candles close, not because
        the same interval is requested again. Report the shortfall once at
        startup without promising whether a strategy can already decide.
        """

        readable = self._candles.read_candles(symbol, duration, as_of=self._now)
        closed = 0 if readable is None else len(readable)
        declared = self._history_budget(timeframe) - 1
        if closed >= declared:
            return
        logger.warning(
            "%s: this venue has published %d closed %s candle(s) for %s and this strategy "
            "targets %d; indicators requiring more history may remain incomplete",
            self.strategy_id,
            closed,
            timeframe,
            symbol,
            declared,
        )

    async def _report_open_positions(self, context: LiveContext) -> None:
        """Say what this strategy is taking back before it decides anything.

        A position in the ledger is this strategy's own -- it was recorded from
        the fills of orders this strategy asked for -- so finding one is a
        restart working rather than a surprise. It is still said out loud,
        because the first thing an operator wants after a restart is what the
        bot thinks it is holding.
        """

        for symbol in self._instrument_ids:
            position = context.ledger.position(symbol, self.strategy_id)
            if position is None:
                continue
            logger.info(
                "%s resumes holding %s %g of %s, entered at %g",
                self.strategy_id,
                position.side.value,
                position.current_amount,
                symbol,
                position.current_average_price or position.entry_price,
            )

    def _history_budget(self, timeframe: str) -> int:
        """How many candles to fetch and retain to have the declared history.

        One more than is declared, because a venue publishes the candle in
        progress and that row occupies a slot without ever being readable: the
        cutoff excludes it, so a budget of exactly N would leave a strategy
        analyzing N-1 closed candles forever. A strategy declaring exactly its
        own warm-up would then hold an indicator that is empty on every row and
        signal nothing, on a run that reports success.
        """

        source = self._requirements.session_bars_from
        budget = resolve_warmup_budget(
            self._requirements.primary_timeframe,
            self._requirements.informative_timeframes,
            self._requirements.required_history_bars,
        )
        if timeframe == source:
            # Session candles are counted in sessions; each takes as many
            # source candles as the longest session spans, and one more
            # session stands for the one still being written.
            per_session = -(-_LONGEST_SESSION // parse_timeframe(source))
            return (budget[self._requirements.primary_timeframe] + 1) * per_session + 1
        return budget[timeframe] + 1

    async def _prefetch(self) -> None:
        """Fill every declared timeframe once, and refuse one the venue lacks.

        A declared timeframe with nothing behind it is refused here rather than
        handed to the strategy as an empty frame. The two are not the same
        fact, and a strategy that reads an informative frame it was promised
        would otherwise decide with that input silently missing -- and report
        success while doing it.
        """

        for symbol in self._instrument_ids:
            for timeframe in self._series_timeframes:
                duration = parse_timeframe(timeframe)
                # Another strategy of this run may have read it at this same
                # start; its answer is this one's.
                if not self._is_current(symbol, duration):
                    await self._candles.refresh(symbol, duration, now=self._now)
                if self._candles.held(symbol, duration) is None:
                    raise LiveConfigError(
                        f"strategy {self.strategy_id!r} declares {timeframe} candles for "
                        f"{symbol}, and this venue published none; a declared series that "
                        "is absent is not the same as one that is empty"
                    )
            self._candles.pin(symbol)
            for timeframe in self._series_timeframes:
                self._report_shortfall(symbol, timeframe, parse_timeframe(timeframe))

    async def on_candle_close(self, context: LiveContext) -> Sequence[OrderCommand]:
        """Answer for every instrument whose last closed candle is undecided.

        The backtest's loop body for one candle, in the backtest's order per
        instrument: the stop, then what a held position asks for, then the
        signal, then the ladder, then the target. Management callbacks are
        asked once here, at the next bar's open, where a backtest asks them.

        One instrument's failure loses that instrument's turn and nothing
        else, for the reason the runner gives one strategy's failure the same
        treatment: an instrument whose price read timed out must not discard
        a decision another instrument had already reached, and must not mark
        its own candle decided on the way out. It is asked again inside its
        candle; see `next_decision_at`.
        """

        self._now = context.now
        self._leading = False
        self._session_closed = False
        # Cleared here and drained below: a ranking strategy chooses between
        # instruments, so its entries cannot be decided while the instruments
        # are still being walked one at a time.
        self._candidates = []
        # Before any instrument is looked at, so every one of them is decided
        # under the same parameters -- which is the order the backtest applies
        # a schedule in too.
        self._apply_schedule()
        await self._refresh_due()
        # Set when a ranking strategy could not read its whole universe. It
        # then enters nothing, because it cannot choose between instruments it
        # has not all read -- but what it already holds does not depend on the
        # others, so every held position is still stopped, managed and exited.
        entries_blocked = False
        if self._ranks or self._default_strategy.portfolio_rebalance_enable:
            # Cross-sectional lifecycle callbacks consume the same universe as
            # ranking. Never expose a partially published prefix to either.
            for symbol in self._instrument_ids:
                self._strategy = self._strategy_by_instrument[symbol]
                try:
                    await self._prepare_analysis(symbol)
                except SpecValidationError:
                    raise
                except Exception:
                    logger.exception("strategy %s universe analysis incomplete", self.strategy_id)
                    if self._default_strategy.portfolio_rebalance_enable:
                        await self._portfolio.incomplete(context, "universe analysis incomplete")
                        if is_order_eligible(self._calendar, self._now):
                            await self._portfolio.observe_window(
                                context,
                                due=self._default_strategy.portfolio_rebalance_due(self._now),
                                target=None,
                                error="universe analysis incomplete",
                            )
                        await self._mark_open_positions(context)
                        return await self._portfolio_protection(context)
                    entries_blocked = True
                    break
        await self._mark_open_positions(context)
        if self._default_strategy.portfolio_rebalance_enable:
            return await self._portfolio_tick(context)
        commands: list[OrderCommand] = []
        for symbol in self._instrument_ids:
            if entries_blocked and context.ledger.position(symbol, self.strategy_id) is None:
                # Not decided either, so its signal is still asked for once the
                # universe reads whole again.
                self._note_decision_retry(symbol)
                continue
            self._strategy = self._strategy_by_instrument[symbol]
            try:
                commands.extend(await self._instrument_close(context, symbol))
            except SpecValidationError:
                # Not a bad turn to be retried. A strategy answering with
                # something no execution mode can represent will answer the
                # same way on the next candle, and the backtest refuses the
                # whole run for it -- so this run stops rather than quietly
                # never trading while the log fills up.
                raise
            except Exception:
                logger.exception(
                    "strategy %s could not answer for %s at this candle; it will be asked "
                    "again while this candle is current",
                    self.strategy_id,
                    symbol,
                )
                self._note_decision_retry(symbol)
        if self._candidates and not entries_blocked:
            commands.extend(await self._rank_and_enter(context))
        return tuple(commands)

    async def on_lead(self, context: LiveContext) -> Sequence[OrderCommand]:
        """Decide this strategy's entries on the candle about to close.

        Only the entries, and only for instruments this strategy does not
        hold: what a held position asks for -- its stop, its exit, its resize
        -- is the closed candle's business and is asked at the close. The
        candle being written is read as the newest closed one for the length
        of this call and at no other time (`_data_as_of`). A ranking strategy
        walks its whole universe, because its candidates are compared.
        """

        if not self._entry_lead or self._default_strategy.portfolio_rebalance_enable:
            return ()
        self._now = context.now
        self._lead_window_asked = self._clock.forming_close(self._now)
        self._leading = True
        try:
            view = self._view
            if view is None:  # pragma: no cover - start binds it
                raise LiveConfigError("the live driver was asked before it was started")
            self._candidates = []
            self._apply_schedule()
            await self._refresh_due()
            if self._ranks:
                for symbol in self._instrument_ids:
                    self._strategy = self._strategy_by_instrument[symbol]
                    try:
                        await self._prepare_analysis(symbol)
                    except SpecValidationError:
                        raise
                    except Exception:
                        logger.exception(
                            "strategy %s universe analysis incomplete", self.strategy_id
                        )
                        return ()
            await self._mark_open_positions(context)
            commands: list[OrderCommand] = []
            for symbol in self._instrument_ids:
                held = context.ledger.position(symbol, self.strategy_id)
                if held is not None and not self._ranks:
                    continue
                self._strategy = self._strategy_by_instrument[symbol]
                try:
                    await self._receive(symbol)
                    self._executor.observe(symbol, held)
                    commands.extend(await self._candle_decision(context, symbol, view))
                except SpecValidationError:
                    raise
                except Exception:
                    logger.exception(
                        "strategy %s could not decide %s early; the close decides it",
                        self.strategy_id,
                        symbol,
                    )
            if self._candidates:
                commands.extend(await self._rank_and_enter(context))
            placed = {
                command.intent.symbol for command in commands if isinstance(command, SubmitOrder)
            }
            for symbol in placed:
                self._lead_placed_through[symbol] = self._lead_window_asked
                # The close does not decide this candle again for an entry:
                # what it asked for has been placed, and a second look would
                # be a second position on one signal.
                self._decided_through[symbol] = self._clock.opening(self._lead_window_asked)
            return tuple(commands)
        finally:
            self._leading = False

    async def watch_prices(self, context: LiveContext) -> Sequence[OrderCommand]:
        """Hold every registered level against the price the stream just pushed.

        No strategy callback is asked here. The stop, the target and the
        breakout level were registered when the strategy last answered -- at
        a close, at a fill -- and this only asks whether the price has reached
        one of them. That is what keeps it cheap enough to run on every push
        and what keeps a management decision from depending on which push
        happened to arrive.
        """

        self._now = context.now
        commands: list[OrderCommand] = []
        symbols = dict.fromkeys(
            (
                *self._instrument_ids,
                *(trade.pair for trade in context.ledger.positions_of(self.strategy_id)),
            )
        )
        prices: dict[str, float] = {}
        for symbol in symbols:
            held = context.ledger.position(symbol, self.strategy_id)
            watch = self._entry_watch.get(symbol)
            if held is None and watch is None:
                continue
            if not is_order_eligible(self._calendar, self._now):
                continue
            strategy = self._strategy_by_instrument.get(symbol)
            if strategy is None:
                continue
            self._strategy = strategy
            try:
                price = float(await context.market.get_current_price(symbol))
            except Exception:
                logger.debug(
                    "strategy %s could not read %s's price for its watch",
                    self.strategy_id,
                    symbol,
                    exc_info=True,
                )
                continue
            if held is not None:
                prices[symbol] = price
                self._executor.observe(symbol, held)
                stopped = await self._enforce_stop(context, symbol, held, price)
                if stopped:
                    commands.extend(stopped)
                    continue
                # The fill task must refresh a partial target before a price
                # watch can take it again. Due price timers can run before
                # the queued protection event at the same priority.
                if _sl_tp_context(held, "take_profit")[1] is None:
                    commands.extend(await self._enforce_target(context, symbol, held, price))
            elif watch is not None:
                commands.extend(await self._enter_watched(context, symbol, watch, price))
        if prices:
            self._executor.mark(prices)
        return tuple(commands)

    async def on_order_settled(
        self, context: LiveContext, order: ExecutionOrderSnapshot
    ) -> Sequence[OrderCommand]:
        """What one of this strategy's orders reaching its end asks for.

        A grid order ending -- filled, cancelled -- changes the ladder the
        venue holds, so the ladder is reconciled now rather than at the next
        close. A decrease a management callback asked for that the venue
        refused or filled in part asks the callback again, bounded per
        candle. A round trip the fill ended is announced to the strategy.
        """

        if order.strategy_id != self.strategy_id or not order.status.is_terminal:
            return ()
        if context.order_book.has_pending_fill_projection(order.client_order_id):
            return ()
        symbol = order.symbol
        strategy = self._strategy_by_instrument.get(symbol)
        if strategy is None:
            return ()
        self._now = context.now
        self._leading = False
        self._strategy = strategy
        commands: list[OrderCommand] = []
        for closed in context.ledger.take_closed(symbol, self.strategy_id):
            await self._strategy.after_close_position(
                current_time=self._now, pair=symbol, trade=closed
            )
        held = context.ledger.position(symbol, self.strategy_id)
        self._executor.observe(symbol, held)
        if held is None:
            # A position that ended takes its refusal history with it.
            for key in [key for key in self._protective_refusals if key[0] == symbol]:
                self._protective_refusals.pop(key, None)
        if order.role is ExecutionOrderRole.PROTECTIVE and order.tag in (
            _VENUE_STOP,
            _VENUE_TAKE_PROFIT,
        ):
            self._note_protective_outcome(symbol, order)
        if held is None and order.logical_risk is StrategyRisk.DECREASE:
            # The position this order closed is gone; a target or a stop
            # still resting for it would open the other side when reached.
            commands.extend(self._abandoned_protection(context, symbol))
        decrease = self._managed_decreases.pop(order.client_order_id, None)
        if (
            decrease is not None
            and held is not None
            and (
                order.refused_on_submission
                or 0 < order.cumulative_filled_quantity < order.amount
                or (order.cumulative_filled_quantity == 0 and not order.rests)
            )
            and is_order_eligible(self._calendar, self._now)
        ):
            # Refused, filled in part, or a market decrease that ended with
            # nothing filled: the callback is asked again for what the venue
            # did not take. One that rested and expired unfilled is left to
            # the next close, which asks afresh with its own bar.
            commands.extend(await self._retry_decrease(context, decrease, held))
        if _declares_grid(type(self._strategy)) and (
            is_compact_grid_order_id(order.client_order_id)
            or order.client_order_id.startswith(
                f"{self.strategy_id}:{_symbol_key(symbol)}:{_GRID}:"
            )
        ):
            if is_order_eligible(self._calendar, self._now):
                commands.extend(await self._grid(context, symbol, held))
        self._resume_deferred_close(context, symbol)
        return tuple(commands)

    def _defer_close(self, symbol: str, awaiting: str) -> None:
        """This candle's close was cut short; it is asked again once ``awaiting`` has settled."""

        opened = self._closing_candle_open(symbol)
        if opened is None:
            return
        self._close_deferred[symbol] = (opened, awaiting)

    def _resume_deferred_close(self, context: LiveContext, symbol: str) -> None:
        """Ask a close that was cut short again, now, if its candle is still the one closing.

        The runner reads `next_decision_at` after every settlement; naming now
        here is what brings the close back inside the same candle. A candle
        that has since closed is not asked for: the new one is decided from
        scratch and asks everything of its own.
        """

        deferred = self._close_deferred.get(symbol)
        if deferred is None:
            return
        opened, awaiting = deferred
        if self._closing_candle_open(symbol) != opened:
            self._close_deferred.pop(symbol, None)
            return
        still_working = (
            context.order_book.has_pending(symbol, strategy_id=self.strategy_id)
            if awaiting == _AWAIT_ANY
            else self._blocking_pending(context, symbol)
        )
        if still_working:
            return
        self._close_deferred.pop(symbol, None)
        self._decision_retry_at[symbol] = self._now

    def _note_protective_outcome(self, symbol: str, order: ExecutionOrderSnapshot) -> None:
        """Remember a venue's refusal of a stop or target, and forget it once one is taken.

        A refused protective order used to be placed again on the next price,
        every price: a venue that will not take the stop was asked a thousand
        times an hour. It is asked again on the entry's wait instead -- a
        minute, doubling to thirty -- and the engine holds the level against
        the price in between, which is the same cover a stop being moved has.
        """

        key = (symbol, str(order.tag))
        if not order.refused_on_submission:
            self._protective_refusals.pop(key, None)
            return
        refusals = self._protective_refusals.get(key, (0, self._now))[0] + 1
        wait = min(_REFUSAL_RETRY_FIRST * 2 ** (refusals - 1), _REFUSAL_RETRY_LONGEST)
        due = self._now + wait
        self._protective_refusals[key] = (refusals, due)
        if order.tag == _VENUE_STOP:
            logger.warning(
                "strategy %s: the venue refused %s's %s order (%d in a row); the engine holds "
                "the level against the price and asks the venue again at %s",
                self.strategy_id,
                symbol,
                order.tag,
                refusals,
                due.isoformat(),
            )
        else:
            logger.warning(
                "strategy %s: the venue refused %s's %s order (%d in a row); a target has no "
                "engine fallback, so the position has no target until the venue takes one "
                "again, asked at %s",
                self.strategy_id,
                symbol,
                order.tag,
                refusals,
                due.isoformat(),
            )

    def _protective_refusal_holds(self, symbol: str, decision: str) -> bool:
        refused = self._protective_refusals.get((symbol, decision))
        return refused is not None and self._now < refused[1]

    def _acting_at(self, symbol: str, opened: datetime) -> datetime:
        """When a decision on the candle that opened at ``opened`` transacts.

        The open of the next candle, as the backtest asks it -- or, for a
        strategy filling after the close, the close of a session's last candle
        while the run is between that close and the next session.
        """

        if self._shut_after(symbol) is not None:
            return self._clock.close_of(opened)
        return self._clock.following(opened)

    def _shut_after(self, symbol: str) -> datetime | None:
        """The open of a session's last candle, while the hours shut after it last.

        Only for a strategy filling after the close: its backtest fills that
        candle's decision on the first market candle after the close, and
        protects what it filled there, although its calendar takes no orders.
        """

        if not self._fills_after_close:
            return None
        opened = self._closing_candle_open(symbol)
        if opened is None:
            return None
        closed = self._clock.close_of(opened)
        return opened if closed <= self._now < next_open(self._calendar, closed) else None

    def _after_close(self, symbol: str) -> bool:
        """Whether the candle that closed into shut hours is still to be decided in them.

        Once it is decided its backtest does nothing more until the next
        session -- no stop, no target, no exit is held there.
        """

        opened = self._shut_after(symbol)
        return opened is not None and self._decided_through.get(symbol) != opened

    def _manages_now(self, symbol: str) -> bool:
        """Whether a held position's resize and exit may be asked about now.

        Inside the strategy's session; or, filling after the close, in the hours
        after a session's last candle, where its backtest manages the position
        on the fill row it decides that candle on. Its callers ask there only
        on that decision and on the fill it makes.
        """

        return is_order_eligible(self._calendar, self._now) or self._shut_after(symbol) is not None

    def _missed_after_close(self, opened: datetime) -> bool:
        """Whether a session's last candle was left undecided until the next session opened."""

        if not self._fills_after_close:
            return False
        closed = self._clock.close_of(opened)
        if is_order_eligible(self._calendar, closed):
            return False
        return self._now >= next_open(self._calendar, closed)

    def next_decision_at(self, context: LiveContext, now: datetime) -> datetime:
        """When this strategy next wants `on_candle_close`.

        The next close, a moment after it; or sooner -- a candle whose
        decision was not reached is asked again on a short wait, a refused
        entry is placed again when its wait is over, and a decision held for a
        closed session is asked when the session opens.
        """

        due = self._clock.forming_close(now) + CANDLE_CLOSE_GRACE
        for symbol in self._instrument_ids:
            retry = self._decision_retry_at.get(symbol)
            if retry is not None:
                due = min(due, retry)
        for symbol in self._instrument_ids:
            refused = self._refusal_due_for(context, symbol)
            if refused is not None:
                due = min(due, refused)
        if self._session_closed:
            due = min(due, next_open(self._calendar, now))
        return max(due, now)

    def next_lead_at(self, now: datetime) -> datetime | None:
        """When `on_lead` is next due: the opening of the next lead window.

        A window already asked for is not named again; one that has opened
        and not been asked -- the run started inside it -- is due now.
        ``None`` for a strategy without a lead.
        """

        if not self._entry_lead or self._default_strategy.portfolio_rebalance_enable:
            return None
        closes_at = self._clock.forming_close(now)
        if self._lead_window_asked is not None and self._lead_window_asked >= closes_at:
            closes_at = self._clock.forming_close(closes_at)
        return closes_at - self._entry_lead

    def lead_window_closing(self, now: datetime) -> datetime | None:
        """The close a lead window open at ``now`` is deciding ahead of, if one is.

        For the runner, which keeps its routine venue reads out of the way of
        a decision that has seconds to reach the venue.
        """

        if not self._entry_lead:
            return None
        closes_at = self._clock.forming_close(now)
        return closes_at if now >= closes_at - self._entry_lead else None

    def next_universe_refresh_at(self) -> datetime | None:
        """When the instrument universe is next re-read from the venue's catalog."""

        if self._instrument_universe is None:
            return None
        return self._universe_refresh_at

    def _note_decision_retry(self, symbol: str) -> None:
        """Ask this instrument's candle again, waiting a little longer each time."""

        count = self._decision_retries.get(symbol, 0)
        wait = min(_DECISION_RETRY_FIRST * 2**count, _DECISION_RETRY_LONGEST)
        self._decision_retries[symbol] = count + 1
        self._decision_retry_at[symbol] = self._now + wait

    def _refusal_due_for(self, context: LiveContext, symbol: str) -> datetime | None:
        """When a refused entry of this instrument's current candle may be placed again."""

        completed = self._candles.read_candles(symbol, self._candle, as_of=self._now)
        if completed is None or not len(completed):
            return None
        closed_at = completed.open_time_at(-1)
        book = context.order_book
        earliest: datetime | None = None
        for decision in sorted(_ENTRIES):
            if not self._retries_refusals(decision):
                continue
            base = self._identity(symbol, decision, closed_at)
            attempts: list[tuple[str, str | None]] = [
                (base, self._legacy_identity(symbol, decision, closed_at))
            ]
            index = 1
            while (
                book.get(limit := compact_client_order_id("attempt", base, "limit", index))
                is not None
            ):
                attempts.append((limit, None))
                index += 1
            attempts.append((compact_client_order_id("attempt", base, "market"), None))
            for identity, legacy_identity in attempts:
                placement = self._placement(context, identity, legacy_identity, retries=True)
                if (
                    placement.latest is not None
                    and placement.due is not None
                    and placement.latest.client_order_id not in self._reasked.get(symbol, ())
                ):
                    earliest = placement.due if earliest is None else min(earliest, placement.due)
        return earliest

    @property
    def portfolio_execution(self) -> PortfolioExecution | None:
        """How this strategy's rebalance orders are sent, or ``None`` if it holds no target."""

        if not self._default_strategy.portfolio_rebalance_enable:
            return None
        try:
            return portfolio_execution(self._default_strategy)
        except PortfolioTargetError as exc:
            raise LiveConfigError(f"strategy {self.strategy_id!r}: {exc}") from None

    @property
    def decides_from_the_account(self) -> bool:
        """Whether this strategy's decision reads the whole account, not its own part.

        A portfolio target does: it compares the venue's net position with every
        strategy's ledger, and reserves margin against every pending order. The
        runner then lets it decide only between other strategies' submissions.
        """

        return bool(self._default_strategy.portfolio_rebalance_enable)

    def portfolio_split_writes(self, symbol: str, ratio: Fraction) -> dict[str, Any] | None:
        """This strategy's portfolio checkpoint restated across a split of ``symbol``."""

        return self._portfolio.split_writes(symbol, ratio)

    def portfolio_split_refusal(self, symbol: str) -> str | None:
        return self._portfolio.split_refusal(symbol)

    def begin_portfolio_split(self, symbol: str) -> None:
        self._portfolio.begin_split(symbol)

    def end_portfolio_split(self, symbol: str) -> None:
        self._portfolio.end_split(symbol)

    def adopt_portfolio_split(self, symbol: str, ratio: Fraction) -> None:
        self._portfolio.adopt_split(symbol, ratio)

    async def save_portfolio(self, context: LiveContext) -> None:
        await self._portfolio.save(context)

    def portfolio_resume_token(self):
        state = self._portfolio.state or {}
        return (
            state.get("target_id"),
            state.get("phase"),
            state.get("phase_id"),
            state.get("status"),
            state.get("reason"),
            state.get("completed_at"),
            state.get("halted"),
            tuple(
                (e["client_order_id"], e["status"], e["filled_quantity"], e.get("retired"))
                for e in state.get("orders", [])
            ),
        )

    def portfolio_retry_at(self) -> datetime | None:
        state = self._portfolio.state or {}
        if not state.get("target") or state.get("halted") or not state.get("retry_at"):
            return None
        if state.get("carried"):
            # Carried to the next session, whose opening candle takes it up.
            return None
        return datetime.fromisoformat(state["retry_at"])

    async def resume_portfolio(self, context: LiveContext) -> Sequence[OrderCommand]:
        from ohlryn.strategy.portfolio import PortfolioTarget

        state = self._portfolio.state
        if (
            not self._default_strategy.portfolio_rebalance_enable
            or not state
            or not state.get("target")
        ):
            return ()
        self._now = context.now
        if not is_order_eligible(self._calendar, self._now):
            return ()
        target = PortfolioTarget.parse(state["target"])
        await self._mark_open_positions(context)
        protection = await self._portfolio_protection(context, target)
        if protection:
            return (*self._portfolio_halt_cancellations(context), *protection)
        self._portfolio.capital_basis = getattr(
            self._default_strategy, "capital_basis", "account_equity"
        )
        commands = await self._portfolio.tick(context, target, allow_start=False)
        return (*self._portfolio_halt_cancellations(context), *commands)

    async def resume_stopped_portfolio(self, context: LiveContext) -> dict[str, Any]:
        """Resume this strategy's stopped target on the operator's word.

        Raises `PortfolioResumeRefused` with the reason it cannot. Its orders
        go when the run next resumes the portfolio, inside a session.
        """

        from ohlryn.application.live.portfolio import PortfolioResumeRefused

        if not self._default_strategy.portfolio_rebalance_enable:
            raise PortfolioResumeRefused("portfolio_not_configured")
        return await self._portfolio.resume(context)

    async def prepare_portfolio_order(self, context: LiveContext, command) -> bool | None:
        if not isinstance(command, SubmitOrder):
            return None
        return await self._portfolio.prepare_submission(context, command.intent.client_order_id)

    async def portfolio_order_result(self, context: LiveContext, command) -> bool:
        return await self._portfolio.submission_result(context, command.intent.client_order_id)

    async def protect_position(self, context: LiveContext, symbol: str) -> Sequence[OrderCommand]:
        """The stop and target of a changed position, asked for on its fill.

        The same reconciliation a candle close runs on a held position --
        ``_stop_loss`` and ``_take_profit`` and the venue orders they keep -- so
        the close that follows finds both already resting and sends nothing.
        The target used to wait for that close after the stop had stopped
        waiting: on 2026-10-10
        a paper ETH entry filled at 06:51:44 had its stop resting that second
        and its TAKE_PROFIT_MARKET three seconds later. The target is asked
        after the stop, in the tick's own order, and not when the stop has just
        closed the position. A local stop leaves both to the tick, so the
        initial-entry callbacks keep that order too.

        What a tick does first is left out: no candle is fetched, because the
        protection is wanted now and not after the venue has answered for every
        timeframe, and no analysis is published, because without that fetch
        the newest candle held may be one read while it was still being
        written. The analysis the entry was decided on is the one the stop and
        target callbacks read; an instrument this process has not analysed yet
        -- a fill recovered on restart -- is left to its tick, which publishes
        one first.
        """

        if self._default_strategy.portfolio_rebalance_enable:
            return ()
        strategy = self._strategy_by_instrument.get(symbol)
        held = context.ledger.position(symbol, self.strategy_id)
        view = self._view
        if (
            strategy is None
            or held is None
            or view is None
            or not view.has_analyzed(symbol, self._requirements.primary_timeframe)
        ):
            return ()
        self._now = context.now
        self._leading = False
        self._strategy = strategy
        self._executor.observe(symbol, held)
        if not is_order_eligible(self._calendar, self._now) and (
            self._shut_after(symbol) is None
            or _sl_tp_context(held, "stop_loss")[0] is not StopLossTakeProfitContext.INITIAL_ENTRY
        ):
            # An entry filled after the close is protected at once, as its
            # backtest registers the stop on the fill row: one resting at the
            # venue holds over the shut hours, one watched here waits for them.
            # Nothing else filling in those hours is asked about until they end.
            return ()
        price = float(await context.market.get_current_price(symbol))
        # The backtest's order on the candle a fill lands in: the stop and the
        # target asked at the fill's own price, then -- the position now
        # existing -- the management callbacks at that candle's open, as
        # every later candle asks them at its own. Asked here, on the fill,
        # rather than left to the next close: the backtest manages a position
        # on the candle it entered on, and a local stop is registered the
        # moment the position exists so the price watch has a level to hold.
        fill_price = _last_fill_price(held) or price
        # Only the fill that opened the position is followed by its candle's
        # management; a fill that grew it was asked for by that management,
        # and the backtest asks each callback once per candle.
        initial = _sl_tp_context(held, "stop_loss")[0] is StopLossTakeProfitContext.INITIAL_ENTRY
        # A fill the lead window placed, landing before the boundary it was
        # ahead of: the candle still being written is the bar that signalled
        # it, and the backtest manages the entry on that bar.
        ahead_of = self._lead_placed_through.get(symbol)
        ahead = ahead_of is not None and self._now < ahead_of
        self._callback_time = self._management_time(symbol, ahead=ahead)
        try:
            commands: list[OrderCommand] = []
            stopped = await self._stop_loss(context, symbol, held, rate=fill_price, price=price)
            commands.extend(stopped)
            if _leaves_the_position(commands):
                return tuple(commands)
            taken = await self._take_profit(context, symbol, held, rate=fill_price, price=price)
            commands.extend(taken)
            if _leaves_the_position(commands):
                return tuple(commands)
            view = self._view
            if view is None or not initial:
                return tuple(commands)
            # At the fill's price, which is what the backtest's entry candle
            # manages at: a breakout filled at its trigger is managed at the
            # trigger, not at the candle's open. A stop or target just sent
            # to the venue is not asked about again here: the order it would
            # reconcile against is not resting yet, and a second ask would
            # send a second one.
            rate = fill_price
            if _grid_fill(held):
                # A grid level filling asks the target again and nothing else
                # on its candle, as the backtest's ladder does; the stop, the
                # resize and the exit are asked at the next close.
                if not taken:
                    commands.extend(
                        await self._take_profit(context, symbol, held, rate=rate, price=price)
                    )
                return tuple(commands)
            self._mark_asked_this_candle(symbol, ahead=ahead)
            if not stopped:
                commands.extend(
                    await self._stop_loss(context, symbol, held, rate=rate, price=price)
                )
                if _leaves_the_position(commands):
                    return tuple(commands)
            adjusted = await self._adjust_at_close(context, symbol, view, held, rate)
            commands.extend(adjusted)
            if adjusted:
                return tuple(commands)
            exited = await self._custom_exit_at_close(context, symbol, view, held, rate)
            commands.extend(exited)
            if exited:
                return tuple(commands)
            if not taken:
                commands.extend(
                    await self._take_profit(context, symbol, held, rate=rate, price=price)
                )
            return tuple(commands)
        finally:
            self._callback_time = None

    def _mark_asked_this_candle(self, symbol: str, *, ahead: bool = False) -> None:
        """The management callbacks have been asked for the candle now closed.

        A close that comes again inside the same candle -- a retry, a smoke
        round, the close a lead-window fill was ahead of -- then asks none of
        them a second time.
        """

        opened = self._closing_candle_open(symbol, ahead=ahead)
        if opened is None:
            return
        self._asked_at_close[symbol] = (opened, {"sl", "adjust", "exit", "tp"})

    def _unask(self, symbol: str, callback: str) -> None:
        """A management callback that was reached but not asked is still owed this candle."""

        asked = self._asked_at_close.get(symbol)
        if asked is not None:
            asked[1].discard(callback)

    def _closing_candle_open(self, symbol: str, *, ahead: bool = False) -> datetime | None:
        """The open of the candle a decision now is about: the newest closed one.

        ``ahead`` names the one being written instead -- for a fill the lead
        window placed before the boundary, so it is managed on the bar that
        signalled it, as the backtest manages an entry on its own bar, and
        the close a few seconds later finds that done. A close asked inside
        the window for any other reason keeps to the closed candle: a held
        position is the closed candle's business.
        """

        completed = self._candles.read_candles(symbol, self._candle, as_of=self._now)
        if completed is None or not len(completed):
            return None
        opened = completed.open_time_at(-1)
        if ahead:
            opened = self._clock.following(opened)
        return opened

    async def _portfolio_tick(self, context: LiveContext) -> Sequence[OrderCommand]:
        from ohlryn.strategy.portfolio import prepare_portfolio_target
        from ohlryn.strategy.target import holding_inputs

        if not is_order_eligible(self._calendar, self._now):
            # Held for the session rather than answered: the target is decided
            # again when it opens, which is when its orders can go.
            self._session_closed = True
            return ()
        due = self._default_strategy.portfolio_rebalance_due(self._now)
        try:
            target = await prepare_portfolio_target(
                self._default_strategy,
                self._now,
                self._instrument_ids,
                capital_weight=self._capital_weight,
                holdings=holding_inputs(context.ledger.positions_of(self.strategy_id)),
            )
        except PortfolioTargetError as exc:
            await self._portfolio.incomplete(context, str(exc))
            await self._portfolio.observe_window(context, due=due, target=None, error=str(exc))
            return await self._portfolio_protection(context)
        kept = target is None and bool(getattr(self._default_strategy, "_portfolio_kept", False))
        if kept:
            target = self._default_strategy.portfolio_snapshot
        if target is None:
            await self._portfolio.observe_window(context, due=due, target=None)
            return await self._portfolio_protection(context)
        self._selection_at = target.request.data_through
        self._ranked_candidates = [
            EntryCandidate(
                pair=w.instrument_id,
                strategy_id=self.strategy_id,
                side=w.side,
                entry_price=0,
                ranking_data={"weight": w.weight},
            )
            for w in target.weights
        ]
        self._selection_selected_candidates = list(self._ranked_candidates)
        for strategy in self._strategy_by_instrument.values():
            strategy.portfolio_snapshot = target
        protection = await self._portfolio_protection(context, target)
        if protection:
            return (*self._portfolio_halt_cancellations(context), *protection)
        self._portfolio.capital_basis = getattr(
            self._default_strategy, "capital_basis", "account_equity"
        )
        commands = await self._portfolio.tick(context, target, allow_start=not kept and due)
        await self._portfolio.observe_window(context, due=due, target=target)
        return (*self._portfolio_halt_cancellations(context), *commands)

    def _portfolio_halt_cancellations(self, context: LiveContext) -> tuple[CancelOrder, ...]:
        state = self._portfolio.state
        if not context.orders_enabled or not state or not state.get("halted"):
            return ()
        owned = {e["client_order_id"] for e in state.get("orders", [])}
        return tuple(
            CancelOrder(order.client_order_id)
            for order in context.order_book.pending(strategy_id=self.strategy_id)
            if order.client_order_id in owned
            and order.logical_risk is StrategyRisk.INCREASE
            and order.cancel_requested_at is None
        )

    async def _portfolio_protection(
        self, context: LiveContext, target=None
    ) -> Sequence[OrderCommand]:
        # Target admission must never disable protection of existing exposure.
        if target is None and self._portfolio.state and self._portfolio.state.get("target"):
            from ohlryn.strategy.portfolio import PortfolioTarget

            target = PortfolioTarget.parse(self._portfolio.state["target"])
        commands: list[OrderCommand] = []
        for symbol in self._instrument_ids:
            self._strategy = self._strategy_by_instrument[symbol]
            for closed in context.ledger.take_closed(symbol, self.strategy_id):
                await self._strategy.after_close_position(
                    current_time=self._now, pair=symbol, trade=closed
                )
            held = context.ledger.position(symbol, self.strategy_id)
            self._executor.observe(symbol, held)
            if held is not None:
                rate = await self._management_rate(context, symbol)
                price = float(await context.market.get_current_price(symbol))
                stopped = await self._stop_loss(context, symbol, held, rate=rate, price=price)
                # A stop that only moved -- its venue order withdrawn, sized
                # again -- is not a position closing, and does not halt the
                # target. Only what leaves the position interrupts it.
                if _leaves_the_position(stopped):
                    if target is not None:
                        await self._portfolio.halt(
                            context, target, "protective stop interrupted target"
                        )
                    return (*commands, *stopped)
                commands.extend(stopped)
                taken = await self._take_profit(context, symbol, held, rate=rate, price=price)
                if _leaves_the_position(taken):
                    if target is not None:
                        await self._portfolio.halt(
                            context, target, "protective profit interrupted target"
                        )
                    return (*commands, *taken)
                commands.extend(taken)
        return tuple(commands)

    async def _mark_open_positions(self, context: LiveContext) -> None:
        """Snapshot this tick's price for every pair this strategy holds.

        Read once, before any instrument is decided, so ``get_equity`` answers
        from one tick's prices rather than whatever the walk across
        instruments happens to have fetched by the time it is asked. A price
        read that fails leaves that one pair out of this tick's snapshot;
        ``mark`` keeps its previous price rather than dropping it, the same
        degrade a delisted pair gets in the backtest.
        """

        prices: dict[str, float] = {}
        for position in context.ledger.positions_of(self.strategy_id):
            try:
                prices[position.pair] = float(await context.market.get_current_price(position.pair))
            except Exception:
                logger.exception(
                    "strategy %s could not read %s's price to mark equity for this decision",
                    self.strategy_id,
                    position.pair,
                )
        self._executor.mark(prices)

    async def _rank_and_enter(self, context: LiveContext) -> tuple[OrderCommand, ...]:
        """Choose between the instruments that signalled together, then enter.

        A ranking strategy is asked once, with every candidate this tick
        produced, and the order it returns is the order they are taken in --
        until the open-position cap it declared is reached. That cap counts
        what this strategy holds across every instrument, which is why it can
        only be applied here, after the walk rather than during it.
        """

        self._strategy = self._strategy_by_instrument[self._candidates[0].pair]
        ranked = await self._strategy.rank_candidates(
            current_time=self._now, candidates=list(self._candidates)
        )
        ranked = list(ranked)
        self._selection_at = self._now
        # A ranking callback may return only the entries it wants the engine to
        # consider while annotating a wider candidate set for operator review.
        # Preserve its returned order, then retain every other annotated input.
        ranked_ids = {id(candidate) for candidate in ranked}
        self._ranked_candidates = [
            *ranked,
            *(
                candidate
                for candidate in self._candidates
                if id(candidate) not in ranked_ids and candidate.ranking_data is not None
            ),
        ]
        self._selected_candidates = []
        self._selection_selected_candidates = []
        self._selection_universe_snapshot_identity = self._universe_snapshot_identity
        cap = self._strategy.max_open_trades
        open_count = len(context.ledger.positions_of(self.strategy_id))
        commands: list[OrderCommand] = []
        for candidate in ranked:
            if cap is not None and open_count >= cap:
                break
            if context.ledger.position(candidate.pair, self.strategy_id) is not None:
                continue
            self._strategy = self._strategy_by_instrument[candidate.pair]
            if not await self._strategy.confirm_trade_entry(
                current_time=self._now, pair=candidate.pair, side=candidate.side
            ):
                continue
            try:
                entry_price = float(await context.market.get_current_price(candidate.pair))
            except Exception:
                logger.exception(
                    "strategy %s could not read the selected entry price for %s",
                    self.strategy_id,
                    candidate.pair,
                )
                continue
            stake = await self._strategy.custom_stake_amount(
                current_time=self._now,
                pair=candidate.pair,
                current_rate=entry_price,
                side=candidate.side,
            )
            amount = _entry_amount(stake, entry_price, self._sizing_leverage())
            if amount is None:
                continue
            placed = self._submit(
                context,
                symbol=candidate.pair,
                decision=(_ENTRY_LONG if candidate.side is PositionSide.LONG else _ENTRY_SHORT),
                closed_at=self._decided_through.get(candidate.pair, self._now),
                side=(OrderSide.BUY if candidate.side is PositionSide.LONG else OrderSide.SELL),
                amount=amount,
                logical_risk=StrategyRisk.INCREASE,
                tag=candidate.tag,
                reference_price=entry_price,
            )
            if placed:
                self._selected_candidates.append(candidate)
                self._selection_selected_candidates.append(candidate)
                open_count += 1
            commands.extend(placed)
        try:
            await save_selection(
                context.store,
                strategy_id=self.strategy_id,
                captured_at=self._selection_at,
                candidates=self._ranked_candidates,
                selected=self._selection_selected_candidates,
                universe_snapshot_identity=self._selection_universe_snapshot_identity,
            )
        except Exception:
            logger.warning(
                "strategy %s could not save selection state",
                self.strategy_id,
                exc_info=True,
            )
        return tuple(commands)

    async def stop(self) -> None:
        """Release whatever ``bot_start`` acquired, on every shutdown path."""

        for strategy in self._strategies:
            await strategy.bot_end()

    # ---- one instrument, one decision ----------------------------------------

    @property
    def price_instrument_ids(self) -> tuple[str, ...]:
        """Live prices needed before fills; held positions are added by the runner.

        Ranking reads candle prices across its universe and live prices only
        for chosen entries. Ordinary strategies need their trading instruments
        even while flat. A universe refresh drops obsolete selections here.
        """

        if not self._ranks:
            return self._instrument_ids
        return tuple(
            sorted(
                {
                    candidate.pair
                    for candidate in self._selected_candidates
                    if candidate.pair in self._instrument_ids
                }
            )
        )

    @property
    def instrument_ids(self) -> tuple[str, ...]:
        """The instruments this driver trades, sorted as the backtest sorts pairs."""

        return self._instrument_ids

    @property
    def instrument_specs(self) -> Mapping[str, InstrumentSpec]:
        """Canonical specs retained from the latest dynamic catalog snapshot."""

        return MappingProxyType(dict(self._instrument_specs))

    def capital_observation(self) -> dict[str, Any]:
        """The sizing baseline's amount and provenance, independent of analysis rows."""
        return {
            "current_capital": self._executor.get_capital(),
            "capital_weight": self._capital_weight,
            "source": CAPITAL_SOURCE,
            "basis_at": None
            if self._capital_basis_at is None
            else self._capital_basis_at.isoformat(),
        }

    def note_held(self, client_order_id: str, reason: str) -> None:
        """The runner held back this entry; the signal state says why."""

        if len(self._held) > 1000:
            self._held.clear()
        self._held[client_order_id] = reason

    def _record_signal(
        self,
        symbol: str,
        row: Mapping[str, Any],
        position: Trade | None,
        closed_at: datetime,
        commands: Sequence[OrderCommand],
    ) -> None:
        sides = list(
            entry_signals(
                enter_long=_flag(row, "enter_long"),
                enter_short=_flag(row, "enter_short"),
                can_short=self._strategy.can_short,
            )
        )
        entries = [
            command.intent
            for command in commands
            if isinstance(command, SubmitOrder)
            and command.intent.logical_risk is StrategyRisk.INCREASE
        ]
        self._signals[symbol] = {
            "closed_at": closed_at,
            "decision": None if not sides else "long" if sides[0] is PositionSide.LONG else "short",
            "in_position": position is not None,
            "entries": [
                (intent.client_order_id, intent.side, intent.price, intent.order_type)
                for intent in entries
            ],
        }

    def signal_observation(self, context: LiveContext, symbol: str) -> dict[str, Any]:
        """What the last decided candle asked for here, and what came of it."""

        recorded = self._signals.get(symbol)
        if recorded is None:
            return {"state": "unknown", "next_decision_at": None}
        closed_at = recorded["closed_at"]
        result, reason, plan = "none", None, None
        if recorded["decision"] is None:
            result = "none"
        elif recorded["in_position"]:
            result = "already_in_position"
        elif not recorded["entries"]:
            result, reason = "no_order", "the strategy declined or could not size the entry"
        else:
            client_id, side, price, order_type = recorded["entries"][-1]
            order = context.order_book.get(client_id)
            if order is None:
                held = self._held.get(client_id)
                result, reason = ("held", held) if held else ("not_sent", None)
            elif order.cumulative_filled_quantity > 0:
                result = "filled"
            elif order.status is ExecutionStatus.REJECTED:
                result = "rejected"
            elif order.status.is_terminal:
                result = "expired"
            else:
                result = "working"
                if price is not None:
                    plan = {
                        "side": "long" if side is OrderSide.BUY else "short",
                        "price": price,
                        "order_type": order_type.value,
                        "valid_until": self._clock.close_of(closed_at).isoformat(),
                    }
        return {
            "state": "known",
            "closed_at": closed_at.isoformat(),
            "decision": recorded["decision"],
            "result": result,
            "reason": reason,
            "plan": plan,
            "next_decision_at": self._clock.close_of(closed_at).isoformat(),
        }

    def operator_observation(self, context: LiveContext) -> dict[str, Any]:
        """Publish the actual strategy instances and which instruments hold analysis.

        What the analysis *says* is not in here. The document used to carry every
        retained row of every instrument, converted to one dict per row -- and a
        retained frame is ``max(5000, budget + 500)`` candles, which as row dicts
        costs about twelve times what the frame itself does and took 150-200ms
        per instrument to build, on the loop, at every candle close. Nothing in
        this engine reads those rows; the one consumer that does asks for a
        window of one instrument and is answered from the frame by
        :meth:`analyzed_rows` when it asks. Keeping a pre-converted copy of
        everything so that a request for part of one instrument can be served
        without touching pandas is paying, per instrument and per candle, for
        work no request needed done in advance.

        Nor does it say what the analysis is shaped like. It carried each
        instrument's column names, read off a frame cut out of the retained one
        -- and every cut hangs a copy-on-write reference on each block of the
        retained frame, which pandas prunes only hundreds at a time. At one cut
        per instrument per tick that held about 460MB across 527 instruments,
        for a list whose only reader counted whether it was empty. ``analyzed``
        is that count's answer, read from what the data view retains.

        An instrument names its own ``charts`` only when it is traded by an
        override; every other instrument draws with the strategy's.
        """
        from ohlryn.application.live.operator_observation import json_value

        timeframe = self._requirements.primary_timeframe
        view = self._view
        instruments = []
        for instrument_id in self._instrument_ids:
            instrument: dict[str, Any] = {
                "instrument_id": instrument_id,
                "analyzed": view is not None and view.has_analyzed(instrument_id, timeframe),
                "signal": self.signal_observation(context, instrument_id),
            }
            strategy = self._strategy_by_instrument[instrument_id]
            if strategy is not self._default_strategy:
                instrument["charts"] = json_value(getattr(strategy, "charts", {}))
            instruments.append(instrument)
        # Converted once per ranking rather than once per document: a ranking
        # stands until the next one, and its `ranking_data` is what costs.
        ranked = self._ranked_candidates
        converted = self._candidate_rows
        if converted is None or converted[0] is not ranked:
            converted = self._candidate_rows = (
                ranked,
                [
                    {
                        "instrument_id": candidate.pair,
                        "side": "long" if candidate.side is PositionSide.LONG else "short",
                        "ranking_data": json_value(candidate.ranking_data),
                    }
                    for candidate in ranked
                ],
            )
        # What was selected is read every time: entries are added to it while
        # the ranking they came from stands.
        selected = {id(candidate) for candidate in self._selection_selected_candidates}
        candidates = list(converted[1])
        chosen = [
            row
            for candidate, row in zip(ranked, converted[1], strict=True)
            if id(candidate) in selected
        ]
        return {
            "strategy_id": self.strategy_id,
            "charts": json_value(getattr(self._default_strategy, "charts", {})),
            "instruments": instruments,
            "capital": self.capital_observation(),
            "selection": {
                "capability": "cross_sectional" if self._ranks else "candle",
                "instruments": list(self._instrument_ids),
                "universe_snapshot_identity": (
                    self._selection_universe_snapshot_identity
                    if self._selection_at is not None
                    else self._universe_snapshot_identity
                ),
                "captured_at": json_value(self._selection_at),
                "candidates": candidates,
                "selected": chosen,
                "held": [
                    {
                        "instrument_id": position.pair,
                        "side": "long" if position.side is PositionSide.LONG else "short",
                    }
                    for position in context.ledger.positions_of(self.strategy_id)
                ],
                "last_rebalance": self._portfolio.state,
            },
        }

    def _analyzed_frame(self, instrument_id: str) -> pd.DataFrame | None:
        """One instrument's analysis as far as this run is allowed to see it.

        ``None`` only before the run owns a data view, which is the same window
        in which it owns no analysis either.
        """

        if self._view is None:
            return None
        return self._view.get_analyzed_dataframe(
            instrument_id,
            self._requirements.primary_timeframe,
            current_time=self._now,
        )

    def analyzed_rows(
        self,
        instrument_id: str,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 0,
    ) -> list[dict[str, Any]] | None:
        """The analysed candles this run holds for one instrument, as the caller asked.

        Narrowed before it is converted, not after. The window is chosen on the
        frame -- where a row is columns of an array -- and only what survives
        every bound becomes a dict, so conversion is proportional to the answer
        rather than to what is retained. ``until`` is exclusive and applied
        before ``limit``: a period ending in the past is answered from its own
        newest rows, not from the run's, and a period older than everything
        retained converts nothing.

        ``None`` is an instrument this run is not trading, which is a different
        answer from an instrument it is trading and has not analysed yet: that
        one is an empty window.

        Converting rows is CPU-bound and synchronous here, at roughly 4ms per
        hundred bars of a forty-column frame, because how long a caller may hold
        its own thread is the caller's to decide: a hundred bars is cheaper than
        the hop to a worker thread, and the default -- ``limit=0``, the whole
        retained frame at 150-200ms -- is not. A transport serving this from an
        event loop should offload anything but a small window. The frame is
        captured before conversion and a tick replaces its analysis rather than
        editing it, so offloading cannot read a half-updated one.

        ``since`` and ``until`` have to name an instant, but not in UTC: any offset is compared
        as the moment it denotes. A naive one is refused rather than guessed at,
        for the reason the published instants are -- not knowing when something
        happened is different from it not having happened -- and refused here
        rather than left to pandas, whose dtype error says nothing a caller can
        act on.
        """

        from ohlryn.application.live.operator_observation import json_value

        # Argument shape is checked before the lookup: whether a request is
        # well-formed cannot depend on which instrument it happened to name, or
        # a naive `since` reads as "no such instrument" for everything else.
        if since is not None and (since.tzinfo is None or since.utcoffset() is None):
            raise ValueError("analysed rows since must name a timezone")
        if until is not None and (until.tzinfo is None or until.utcoffset() is None):
            raise ValueError("analysed rows until must name a timezone")
        if limit < 0:
            raise ValueError("analysed rows limit cannot be negative")
        if instrument_id not in self._strategy_by_instrument:
            return None
        frame = self._analyzed_frame(instrument_id)
        if frame is None:
            return []
        if since is not None:
            frame = frame.loc[frame.index >= pd.Timestamp(since)]
        if until is not None:
            frame = frame.loc[frame.index < pd.Timestamp(until)]
        if limit:
            frame = frame.iloc[-limit:]
        return [
            {**json_value(row.to_dict()), "date": json_value(opened)}
            for opened, row in frame.iterrows()
        ]

    def monitor_market_state(self) -> StrategyMarketState:
        """Publish only declared metadata and each instrument's last closed candle.

        The last close is all the monitor shows of a candle -- the price of an
        instrument nobody holds. It used to take 500 a tick for every
        instrument and keep a converted copy of each, for a route nothing read.
        """

        timeframe = parse_timeframe(self._requirements.primary_timeframe)
        frames = tuple(
            frame
            for instrument_id in self._instrument_ids
            if (
                frame := self._candles.read_candles(
                    instrument_id,
                    timeframe,
                    as_of=self._now,
                    limit=1,
                )
            )
            is not None
        )
        return StrategyMarketState(
            strategy_id=self.strategy_id,
            primary_timeframe=self._requirements.primary_timeframe,
            capital_weight=self._capital_weight,
            candles=frames,
            universe_snapshot_identity=self._universe_snapshot_identity,
        )

    @property
    def universe_snapshot_identity(self) -> str | None:
        """The exact exchange catalog used by the latest universe resolution."""

        return self._universe_snapshot_identity

    @property
    def configured_instrument_parameter_ids(self) -> tuple[str, ...]:
        """Dynamic instruments whose overrides must remain identity-stable."""

        return tuple(sorted(self._override_strategies))

    def universe_refresh_due(self, now: datetime) -> bool:
        return self._instrument_universe is not None and (
            self._universe_refresh_at is None or now >= self._universe_refresh_at
        )

    def resolve_instrument_universe(
        self,
        snapshot: InstrumentCatalogSnapshot,
        *,
        now: datetime,
        context: LiveContext | None = None,
    ) -> tuple[str, ...]:
        """Refresh selection, retaining only Ohlryn-owned live exposure."""

        universe = self._instrument_universe
        if universe is None:
            return self._instrument_ids
        previous_instrument_ids = self._instrument_ids
        previous_specs = self._instrument_specs
        resolved = universe.resolve(snapshot)
        catalog_specs = dict(zip(resolved.instrument_ids, resolved.instrument_specs, strict=True))
        selected = set(resolved.instrument_ids)
        if context is not None:
            for instrument_id in previous_instrument_ids:
                if context.ledger.position(
                    instrument_id, self.strategy_id
                ) is not None or context.order_book.has_pending(
                    instrument_id, strategy_id=self.strategy_id, include_protective=True
                ):
                    selected.add(instrument_id)
        self._instrument_ids = tuple(sorted(selected))
        self._instrument_specs = {
            instrument_id: spec
            for instrument_id in self._instrument_ids
            if (spec := catalog_specs.get(instrument_id, previous_specs.get(instrument_id)))
            is not None
        }
        self._strategy_by_instrument = {
            instrument_id: self._override_strategies.get(instrument_id, self._default_strategy)
            for instrument_id in self._instrument_ids
        }
        # A dropped instrument stops being refreshed but its cached frame and
        # source cursor were never told to leave. Left alone, a return past
        # one venue page later would merge onto that stale frame and leave the
        # span between them a permanent hole no downstream check looks for.
        # Released rather than dropped outright: another strategy of this run
        # may still read the same series, and keeps it whole.
        for instrument_id in sorted(set(previous_instrument_ids) - selected):
            self._candles.release(instrument_id)
        self._candles.hold(self._instrument_ids)
        self._universe_snapshot_identity = resolved.snapshot_identity
        self._universe_refresh_at = now + timedelta(seconds=universe.refresh_interval_seconds)
        logger.info(
            "strategy %s resolved %d instruments from catalog %s; refresh at %s",
            self.strategy_id,
            len(self._instrument_ids),
            resolved.snapshot_identity,
            self._universe_refresh_at.isoformat(),
        )
        return self._instrument_ids

    async def manual_entry_stake(
        self, context: LiveContext, instrument_id: str, side: PositionSide, current_rate: float
    ) -> float:
        """Resolve an operator entry's omitted stake using the selected strategy."""
        strategy = self._strategy_by_instrument[instrument_id]
        return await strategy.custom_stake_amount(
            current_time=context.now, pair=instrument_id, current_rate=current_rate, side=side
        )

    @property
    def sizing_leverage(self) -> float:
        """What this strategy sizes at, for a runner setting the account up."""

        current, self._strategy = self._strategy, self._default_strategy
        try:
            return self._sizing_leverage()
        finally:
            self._strategy = current

    def sizing_leverage_for(self, instrument_id: str) -> float:
        """The leverage resolved for one instrument's strategy instance."""

        strategy = self._strategy_by_instrument.get(instrument_id)
        if strategy is None:
            # A configured override for a dynamic universe exists before the
            # first venue catalog is resolved. Composition must still be able
            # to inspect that declared instrument without guessing which other
            # instruments the future catalog may contain.
            strategy = self._override_strategies[instrument_id]
        current, self._strategy = self._strategy, strategy
        try:
            return self._sizing_leverage()
        finally:
            self._strategy = current

    def _sizing_leverage(self) -> float:
        """The multiple this strategy's stake is sized at, read where the loop reads it.

        Taken from the strategy rather than from the document, because that is
        what the backtest sizes with (``strategy.custom_leverage``). A separate
        config field would be the same number in a second place, and the two
        would eventually differ -- with the simulation sizing at one multiple
        while the deployment posted another.

        Read per decision rather than once, because a parameter schedule may
        move it part-way through a run, exactly as it may in a backtest.
        """

        stated = getattr(self._strategy, "custom_leverage", 1)
        if type(stated) is bool or not isinstance(stated, (int, float)) or stated <= 0:
            raise LiveConfigError(
                f"strategy {self.strategy_id!r} declares custom_leverage {stated!r}; "
                "an order size needs a multiple above zero"
            )
        return float(stated)

    def _data_as_of(self) -> datetime:
        """The moment this strategy's reads are bounded by, which is usually now.

        While `on_lead` runs it is the close of the candle now forming, so
        that candle reads as the newest closed one. The decision it produces
        is the decision that candle was going to produce anyway -- the rule is
        the backtest's, unchanged -- taken a few seconds early so the order is
        filled before the boundary every other bot fires on. What is bought is
        the spread at that boundary; what is paid is that the last few seconds
        of the candle could still have moved the signal.

        It cannot read data this run does not have. The provider holds what the
        venue published, so moving the bound forward exposes the candle already
        being published and never a candle from the future.
        """

        if not self._in_lead_window(self._candle):
            return self._now
        return self._clock.forming_close(self._now)

    def _in_lead_window(self, step: timedelta) -> bool:
        """Whether this run is inside the stretch it decides a candle early in.

        A moment, not a mode: the candle being written reads as the newest
        closed one from the window's opening to the close, whichever door is
        asking, so a stop registered for an entry placed early reads the bar
        that signalled it -- the backtest's bar -- rather than the one before.
        """

        if not self._entry_lead:
            return False
        # Session candles close when their session does, whichever series is read.
        closes_at = (
            self._clock.forming_close(self._now)
            if isinstance(self._clock, _SessionClock)
            else _candle_start(self._now, step) + step
        )
        return self._now >= closes_at - self._entry_lead

    def _is_current(self, symbol: str, step: timedelta) -> bool:
        """Whether asking this venue for this timeframe again would say anything new.

        The answer is shared: a read another strategy of this run made counts
        as this one's, so a series it read is not read again here.

        A closed candle never changes, so once this candle has been asked about
        *and* the answer contained the candle that closed before it, every later
        tick of the same candle would be paying for the same bytes. Nothing in a
        live decision reads the candle still forming -- a signal is a function
        of closed candles, and what an instrument is worth now is asked of the
        price -- so there is nothing else in that answer to wait for.

        Both halves are needed. Having asked is not having received: a venue
        that had not published the last closed candle yet answers with one bar
        less, and a check that stopped at "asked" would settle for that and let
        the candle go undecided. So the second half is read from what is held
        rather than from what was requested.
        """

        asked = self._candles.refreshed_at(symbol, step)
        if asked is None:
            return False
        if self._in_lead_window(step):
            # A candle this run is about to decide on is a candle still being
            # written. Its high, its low and its close all move until it
            # closes, so here -- and only here -- every tick has something new
            # to fetch: anything read before this tick's moment is old.
            return asked == self._now
        forming = _candle_start(self._now, step)
        if _candle_start(asked, step) != forming:
            return False
        held = self._candles.latest(symbol, step, as_of=self._now)
        if held is None:
            return False
        return held.open_time_at(-1) >= forming - step

    async def _refresh_due(self) -> None:
        """Read every series this tick needs before any instrument is decided.

        Side by side rather than one instrument after another: a decision in
        the lead window has seconds before its candle closes, and twenty-one
        sequential round trips for seven instruments over three timeframes
        were most of them. How many reach the venue at once is bounded for the
        whole run by the candles it shares, not here.

        A read that fails is not recorded as read, so the instrument it belongs
        to asks again on its own turn and its failure is that instrument's
        alone, raised and logged where it always was.

        Ends this strategy's receive step: every instrument's snapshot is fixed
        here, so an instrument decided later in the walk -- or read across from
        another -- reads what this tick received, not what another strategy
        fetched since.
        """

        self._refreshed = set()
        due = [
            (symbol, step)
            for symbol in self._instrument_ids
            for step in map(parse_timeframe, self._series_timeframes)
            if not self._is_current(symbol, step)
        ]

        async def read(symbol: str, step: timedelta) -> None:
            try:
                await self._candles.refresh(symbol, step, now=self._now)
            except Exception:
                logger.debug(
                    "strategy %s: %s %s was not read ahead of its turn",
                    self.strategy_id,
                    symbol,
                    step,
                    exc_info=True,
                )
                return
            self._refreshed.add((symbol, step))

        if len(due) > 1:
            await asyncio.gather(*(read(symbol, step) for symbol, step in due))
        for symbol in self._instrument_ids:
            self._candles.pin(symbol)

    async def _receive(self, symbol: str) -> None:
        """Read what this instrument still lacks, then fix its snapshot again.

        A read that failed ahead of its turn is tried once more here, and its
        failure is this instrument's alone.
        """

        for timeframe in self._series_timeframes:
            step = parse_timeframe(timeframe)
            if (symbol, step) not in self._refreshed and not self._is_current(symbol, step):
                await self._candles.refresh(symbol, step, now=self._now)
        self._candles.pin(symbol)

    async def _prepare_analysis(self, symbol: str) -> None:
        view = self._view
        if view is None:
            raise LiveConfigError("the live driver was ticked before it was started")
        await self._receive(symbol)
        primary = self._requirements.primary_timeframe
        # The cache _publish_analysis would hit, asked before the frame is
        # built rather than after. Every tick of a candle used to project each
        # instrument's whole history into a DataFrame only to find its last row
        # already analysed -- across a 527-instrument universe that was most of
        # a second of CPU per tick, spent on a frame that was thrown away.
        # Not inside the lead window, where _publish_analysis analyses on every
        # tick: the newest candle may be one still being written, or -- before
        # the venue has published it -- the previous one, read again.
        if not self._in_lead_window(self._candle):
            newest = view.latest_open_time(symbol, primary)
            if newest is not None and self._analyzed_through.get(symbol) == _as_utc(newest):
                self._require_fresh_universe(symbol, _as_utc(newest))
                return
        raw = view.load_ohlcv_data(symbol, primary)
        if raw.empty:
            raise LiveConfigError(f"universe analysis missing for {symbol}")
        self._require_fresh_universe(symbol, _as_utc(raw.index[-1]))
        await self._publish_analysis(symbol, view, raw, _as_utc(raw.index[-1]))

    def _require_fresh_universe(self, symbol: str, newest: datetime) -> None:
        if not self._default_strategy.portfolio_rebalance_enable:
            return
        expected = _candle_start(self._now, self._candle) - self._candle
        if newest >= expected:
            return
        # Preserve the data view's interval-complete cutoff. A stock daily bar
        # is labeled by UTC date here; this does not make it visible at the
        # exchange close. Only missing intervals that overlapped a session
        # prove staleness, so weekends and exchange holidays need no new bar.
        missing = pd.date_range(
            start=_candle_start(newest, self._candle) + self._candle,
            end=expected,
            freq=self._candle,
        )
        if intervals_overlap_open(self._calendar, missing, self._candle).any():
            raise LiveConfigError(f"portfolio universe has stale candles for {symbol}")

    async def _instrument_close(
        self,
        context: LiveContext,
        symbol: str,
    ) -> tuple[OrderCommand, ...]:
        """The close below, with the callbacks' clock set to the new candle's open."""

        try:
            return await self.__instrument_close_at_the_next_open(context, symbol)
        finally:
            self._callback_time = None

    async def __instrument_close_at_the_next_open(
        self,
        context: LiveContext,
        symbol: str,
    ) -> tuple[OrderCommand, ...]:
        """One instrument, in the order the backtest resolves a candle in.

        The stop, then the resize, then the signal, then ``custom_exit``,
        then the ladder, then the target -- the loop's own order, so a candle
        on which several of these apply is resolved as the backtest resolves
        it. One order per instrument per close: what is placed is answered
        before the next question is asked, as an instant fill would have been.

        Everything about a held position is asked here, at the close, at the
        next bar's open -- the backtest's moment and price. Between closes
        the registered levels are held against the price stream instead
        (`watch_prices`); no callback is asked there.
        """

        view = self._view
        if view is None:  # pragma: no cover - start binds it
            raise LiveConfigError("the live driver was asked before it was started")
        await self._receive(symbol)
        self._decision_retry_at.pop(symbol, None)
        self._callback_time = self._management_time(symbol)

        # A round trip that ended since the last close is announced before
        # anything is decided about the next one, which is the order a
        # backtest announces it in -- it closes, and only then does the
        # candle go on.
        for closed in context.ledger.take_closed(symbol, self.strategy_id):
            await self._strategy.after_close_position(
                current_time=self._now, pair=symbol, trade=closed
            )

        held = context.ledger.position(symbol, self.strategy_id)
        # Observed before the position is asked anything about itself: a
        # callback this close reads this close's own holding, not the last
        # one's, and that includes get_equity, which sums unrealized profit
        # over exactly what has been observed so far.
        self._executor.observe(symbol, held)
        commands: list[OrderCommand] = list(self._withdraw_stale_entry_targets(context, symbol))
        # Each management callback is asked once per closed candle. A second
        # look inside the same candle asks only what the first did not reach,
        # and otherwise reconciles and enforces what is already registered.
        managing_at = self._closing_candle_open(symbol)
        asked = self._asked_at_close.get(symbol)
        if managing_at is not None and (asked is None or asked[0] != managing_at):
            asked = (managing_at, set())
            self._asked_at_close[symbol] = asked

        @contextmanager
        def asking(callback: str) -> Iterator[bool]:
            should_ask = managing_at is not None and asked is not None and callback not in asked[1]
            if should_ask and asked is not None:
                asked[1].add(callback)
            try:
                yield should_ask
            except Exception:
                # A failed callback is still owed this candle. Successful
                # earlier callbacks keep their once-per-candle records.
                self._unask(symbol, callback)
                raise

        if (
            held is not None
            and not is_order_eligible(self._calendar, self._now)
            and not self._after_close(symbol)
        ):
            # Outside the strategy's session nothing about a held position is
            # decided -- no stop or target it watches, no exit, no resize, no
            # ladder -- which is what a backtest does with the candles it never
            # loads. What rests at the venue fills there regardless.
            self._session_closed = True
            return tuple(commands)
        if held is not None:
            # A driven strategy's lifecycle callbacks have the same analyzed
            # frame available here that they have in a backtest. This matters
            # on restart: a recovered position reaches its stop callback before
            # this run has made a candle decision of its own.
            raw = view.load_ohlcv_data(symbol, self._requirements.primary_timeframe)
            if not raw.empty:
                await self._publish_analysis(symbol, view, raw, _as_utc(raw.index[-1]))
            rate = await self._management_rate(context, symbol)
            price = float(await context.market.get_current_price(symbol))
            with asking("sl") as ask_sl:
                stopped = await self._stop_loss(
                    context, symbol, held, rate=rate, price=price, ask=ask_sl
                )
            if _leaves_the_position(stopped):
                return (*commands, *stopped)
            # A stop that only moved -- its venue order withdrawn, to be sized
            # again -- leaves the position where it is, and the backtest goes
            # on to the resize and the exits of the same candle. Returning on
            # it skipped them, and with no tick there was nothing to ask again.
            commands.extend(stopped)
            with asking("adjust") as ask_adjust:
                if ask_adjust:
                    adjusted = await self._adjust_at_close(context, symbol, view, held, rate)
                    if adjusted:
                        # What is left of this candle -- the exit signal,
                        # `custom_exit`, the target -- is asked once the resize has
                        # settled, of the resized position, as the backtest asks it.
                        self._defer_close(symbol, _AWAIT_BLOCKING)
                        return (*commands, *adjusted)

        decided = await self._candle_decision(context, symbol, view)
        if decided:
            return (*commands, *decided)

        held = context.ledger.position(symbol, self.strategy_id)
        if held is not None:
            with asking("exit") as ask_exit:
                if ask_exit:
                    rate = await self._management_rate(context, symbol)
                    exited = await self._custom_exit_at_close(context, symbol, view, held, rate)
                    if exited:
                        return (*commands, *exited)

        if _declares_grid(type(self._strategy)):
            completed = self._candles.read_candles(symbol, self._candle, as_of=self._now)
            if completed is not None:
                closed_at = completed.open_time_at(-1)
                if (
                    self._grid_checked_through.get(symbol) != closed_at
                    or symbol in self._grid_replacing
                ):
                    laddered = await self._grid(context, symbol, held)
                    self._grid_checked_through[symbol] = closed_at
                    if laddered:
                        return (*commands, *laddered)

        # Last, and only for a position that survived everything above it.
        if held is None:
            return (*commands, *self._abandoned_protection(context, symbol))
        rate = await self._management_rate(context, symbol)
        price = float(await context.market.get_current_price(symbol))
        with asking("tp") as ask_tp:
            return (
                *commands,
                *await self._take_profit(context, symbol, held, rate=rate, price=price, ask=ask_tp),
            )

    def _management_time(self, symbol: str, *, ahead: bool = False) -> datetime:
        """The time a management callback is asked at: the next bar's open.

        The backtest's clock for `custom_stop_loss`, `custom_take_profit`,
        `adjust_trade_position` and `custom_exit` -- the start of the candle
        after the one that closed, however late the close was decided. The
        wall clock stands in only when no closed candle is known.
        """

        opened = self._closing_candle_open(symbol, ahead=ahead)
        if opened is not None:
            if ahead and self._fills_after_close:
                # Entered early on a candle its backtest fills at the close.
                return self._clock.close_of(opened)
            return self._acting_at(symbol, opened)
        return self._now

    def _callback_now(self) -> datetime:
        return self._now if self._callback_time is None else self._callback_time

    async def _management_rate(self, context: LiveContext, symbol: str) -> float:
        """The price a management callback is asked at: the next bar's open.

        The backtest asks `custom_stop_loss`, `custom_exit` and
        `adjust_trade_position` at the open of the candle after the one that
        closed, because that is the price their answer transacts at. The
        venue publishes that bar a moment after the boundary; when it has
        not yet, the current price stands in, and the substitution is said.
        """

        step = self._candle
        opens_at: datetime | None = None
        closed = self._candles.read_candles(symbol, step, as_of=self._now)
        if closed is not None and len(closed):
            opens_at = self._acting_at(symbol, closed.open_time_at(-1))
            # The bar that opens then is a source candle for session candles.
            series = parse_timeframe(self._series_timeframes[0])
            held = self._candles.held(symbol, series)
            if held is not None and len(held) and held.open_time_at(-1) == opens_at:
                rate = float(held.open[-1])
                self._next_open[symbol] = (opens_at, rate)
                return rate
            known = self._next_open.get(symbol)
            if known is not None and known[0] == opens_at:
                return known[1]
        price = float(await context.market.get_current_price(symbol))
        # One price for every callback this close asks, read once and said
        # once; the venue is not asked again by the next callback.
        if opens_at is not None:
            self._next_open[symbol] = (opens_at, price)
        logger.debug(
            "strategy %s: the next %s bar's open is not published yet; management callbacks "
            "are asked at the current price %g",
            self.strategy_id,
            symbol,
            price,
        )
        return price

    def _withdraw_stale_entry_targets(
        self, context: LiveContext, symbol: str
    ) -> tuple[OrderCommand, ...]:
        """Withdraw a breakout entry the candle that asked for it has left behind.

        A venue-held target carries its candle as its deadline and the
        coordinator withdraws it then; this is the same rule read at the
        close, so a target whose deadline slipped past is not left resting
        into the next candle on a signal that candle has replaced. An
        engine-watched one is forgotten the same way.
        """

        completed = self._candles.read_candles(symbol, self._candle, as_of=self._now)
        if completed is None or not len(completed):
            return ()
        closed_at = completed.open_time_at(-1)
        watch = self._entry_watch.get(symbol)
        if watch is not None and watch.closed_at != closed_at:
            del self._entry_watch[symbol]
        return tuple(
            CancelOrder(order.client_order_id)
            for order in context.order_book.pending(symbol, strategy_id=self.strategy_id)
            if order.order_type is OrderType.STOP_MARKET
            and order.role is ExecutionOrderRole.PRIMARY
            and order.logical_risk is StrategyRisk.INCREASE
            and order.status is not ExecutionStatus.CANCEL_PENDING
            and order.created_at < self._clock.following(closed_at)
            and order.created_at < self._clock.opening(self._clock.forming_close(self._now))
        )

    def _abandoned_protection(self, context: LiveContext, symbol: str) -> tuple[OrderCommand, ...]:
        """Withdraw what this run left resting to protect a position it no longer has.

        A protective order is placed for a position and outlives it. Nothing
        above reaches this instrument once the position is gone -- the stop and
        the target are both asked only of a position -- so a stop that was
        placed to close a long stays on the book with nothing to close, and the
        next time price reaches it, it opens a short.

        Only this run's own orders are withdrawn. A conditional order somebody
        else left is a second opinion about this position, and destroying an
        instruction this process did not give is not a thing it may decide;
        that one is reported and left alone.
        """

        return (
            *self._withdraw(context, symbol, _VENUE_STOP),
            *self._withdraw(context, symbol, _VENUE_TAKE_PROFIT),
        )

    async def _grid(
        self,
        context: LiveContext,
        symbol: str,
        held: Trade | None,
    ) -> tuple[OrderCommand, ...]:
        """Keep the venue holding exactly the ladder the strategy is asking for.

        A backtest fills a level when a candle reaches it. A venue does that by
        itself, given a limit order resting there -- so the work here is not
        deciding whether a level was reached but keeping the book equal to the
        ladder: place what is missing, withdraw what has left it.

        The ladder is asked for through the contract's own cache, which rebuilds
        it whenever the instrument is flat and holds it while a position is
        open. That is where a grid strategy expects its levels to come from, so
        it is where they come from here too.
        """

        if not _declares_grid(type(self._strategy)):
            return ()
        ladder = await self._strategy.get_grid_entries_cache(
            current_time=self._now, pair=symbol, has_position=held is not None
        )
        legacy_prefix = f"{self.strategy_id}:{_symbol_key(symbol)}:{_GRID}:"
        resting = {
            order.client_order_id: order
            for order in context.order_book.pending(symbol, strategy_id=self.strategy_id)
            if order.rests
            and order.role is ExecutionOrderRole.PRIMARY
            and order.order_type is OrderType.LIMIT
            and not order.reduce_only
            and (
                is_compact_grid_order_id(order.client_order_id)
                or order.client_order_id.startswith(legacy_prefix)
            )
        }
        known_grid_orders = tuple(
            order
            for order in context.order_book.all(symbol)
            if order.strategy_id == self.strategy_id
            and order.rests
            and order.role is ExecutionOrderRole.PRIMARY
            and order.order_type is OrderType.LIMIT
            and not order.reduce_only
            and (
                is_compact_grid_order_id(order.client_order_id)
                or order.client_order_id.startswith(legacy_prefix)
            )
        )
        if any(
            order.tag is not None and _grid_entry_from_order(order) is None
            for order in known_grid_orders
        ):
            logger.error(
                "strategy %s found a grid order whose price, side, or tag disagrees for %s; "
                "new grid exposure is blocked",
                self.strategy_id,
                symbol,
            )
            return ()
        state_key = f"grid_ladder:{self.strategy_id}:{symbol}"
        state = await context.store.get_kv(state_key)
        if state is not None and (
            not isinstance(state, dict)
            or state.get("version") != 1
            or state.get("strategy_id") != self.strategy_id
            or state.get("symbol") != symbol
            or state.get("phase") not in {"active", "replacing"}
            or not isinstance(state.get("levels"), list)
            or not isinstance(state.get("attempt_ids"), list)
            or not isinstance(state.get("confirmed_terminal_ids", []), list)
        ):
            raise ValueError(f"unrecoverable grid ladder state for {self.strategy_id} {symbol}")
        closed = await context.store.get_trades(
            pair=symbol, is_open=False, strategy_id=self.strategy_id
        )
        grid_cycle = (
            "initial"
            if not closed
            else (
                closed[-1].entry_date.isoformat(),
                None if closed[-1].exit_date is None else closed[-1].exit_date.isoformat(),
                closed[-1].id,
                tuple(order.client_order_id for order in closed[-1].orders),
            )
        )
        latest_closed_cycle = (
            None
            if not closed
            else compact_client_order_id("grid-cycle", self.strategy_id, symbol, grid_cycle)
        )
        closed_order_ids = {order.client_order_id for trade in closed for order in trade.orders}
        if state is not None:
            trade_order_ids = closed_order_ids | {
                order.client_order_id for order in (() if held is None else held.orders)
            }
            confirmed_terminal_ids = set(state.get("confirmed_terminal_ids", []))
            for order in known_grid_orders:
                if (
                    order.client_order_id in state["attempt_ids"]
                    and order.status.is_terminal
                    and not context.order_book.has_pending_fill_projection(order.client_order_id)
                    and (
                        order.cumulative_filled_quantity == 0
                        or order.client_order_id in trade_order_ids
                    )
                ):
                    confirmed_terminal_ids.add(order.client_order_id)
            if confirmed_terminal_ids != set(state.get("confirmed_terminal_ids", [])):
                state = {**state, "confirmed_terminal_ids": sorted(confirmed_terminal_ids)}
                await context.store.set_kv(state_key, state)
            observed_ids = (
                {order.client_order_id for order in known_grid_orders}
                | {
                    order.client_order_id
                    for trade in (*closed, *((held,) if held is not None else ()))
                    for order in trade.orders
                }
                | confirmed_terminal_ids
            )
            missing_ids = set(state["attempt_ids"]) - observed_ids
            if missing_ids:
                logger.error(
                    "strategy %s has %d grid attempt(s) without checkpoint or trade evidence "
                    "for %s; new grid exposure is blocked",
                    self.strategy_id,
                    len(missing_ids),
                    symbol,
                )
                return ()
            if held is None and state.get("last_closed_trade_cycle") != latest_closed_cycle:
                previous = [
                    order
                    for order in known_grid_orders
                    if order.client_order_id in state["attempt_ids"]
                ]
                unfinished = [order for order in previous if not order.status.is_terminal]
                if unfinished:
                    self._grid_replacing.add(symbol)
                    return tuple(
                        CancelOrder(order.client_order_id)
                        for order in unfinished
                        if order.status is not ExecutionStatus.CANCEL_PENDING
                    )
                if any(
                    context.order_book.has_pending_fill_projection(order.client_order_id)
                    or (
                        order.cumulative_filled_quantity > 0
                        and order.client_order_id not in closed_order_ids
                    )
                    for order in previous
                ):
                    logger.error(
                        "strategy %s cannot close the previous grid ladder before its fills "
                        "reach the trade ledger for %s",
                        self.strategy_id,
                        symbol,
                    )
                    return ()
                self._grid_replacing.discard(symbol)
                state = None

        if state is not None:
            original = [GridEntry.from_dict(item) for item in state["levels"]]
            if held is not None:
                # A fill during an outage binds this position to the original
                # ladder even when the current reference candle has changed.
                ladder = original
                self._strategy._grid_cache_entries[symbol] = ladder
                if state["phase"] == "replacing":
                    state = {**state, "phase": "active", "replacement_candidate": None}
                    await context.store.set_kv(state_key, state)
                self._grid_replacing.discard(symbol)
            elif state["phase"] == "replacing":
                # A cancel acknowledgement is not terminal. Keep the candidate
                # durable and ask again until every old order has a final state.
                self._grid_replacing.add(symbol)
                old_ids = set(state["cancel_ids"])
                old_orders = [
                    order for order in known_grid_orders if order.client_order_id in old_ids
                ]
                if any(order.cumulative_filled_quantity > 0 for order in old_orders):
                    return ()
                if old_ids - (
                    {order.client_order_id for order in old_orders} | confirmed_terminal_ids
                ):
                    logger.error(
                        "strategy %s cannot confirm every old grid order for %s",
                        self.strategy_id,
                        symbol,
                    )
                    return ()
                unfinished = [order for order in old_orders if not order.status.is_terminal]
                if unfinished:
                    return tuple(
                        CancelOrder(order.client_order_id)
                        for order in unfinished
                        if order.status is not ExecutionStatus.CANCEL_PENDING
                    )
                ladder = [GridEntry.from_dict(item) for item in state["replacement_candidate"]]
                # A price can recur while canceled orders are still in the
                # checkpoint. Only a resting order can carry over to this ladder.
                kept_ids = [
                    order.client_order_id
                    for order in resting.values()
                    if order.client_order_id not in old_ids
                    and any(_grid_order_matches(order, entry) for entry in ladder)
                ]
                state = {
                    **state,
                    "phase": "active",
                    "levels": list(state["replacement_candidate"]),
                    "reference_candle": self._now.isoformat(),
                    "attempt_ids": kept_ids,
                    "confirmed_terminal_ids": [
                        client_order_id
                        for client_order_id in state.get("confirmed_terminal_ids", [])
                        if client_order_id in kept_ids
                    ],
                    "prepared_attempts": {
                        client_order_id: intent
                        for client_order_id, intent in state.get("prepared_attempts", {}).items()
                        if client_order_id in kept_ids
                    },
                    "cancel_ids": [],
                    "replacement_candidate": None,
                }
                self._grid_replacing.discard(symbol)
            else:
                original_keys = {_grid_key(entry) for entry in original}
                proposed_keys = {_grid_key(entry) for entry in ladder}
                if original_keys != proposed_keys:
                    to_cancel = [
                        order
                        for order in resting.values()
                        if not any(_grid_order_matches(order, entry) for entry in ladder)
                    ]
                    if to_cancel:
                        state = {
                            **state,
                            "phase": "replacing",
                            "replacement_candidate": [
                                _grid_level_plan(entry, self._sizing_leverage()) for entry in ladder
                            ],
                            "cancel_ids": [order.client_order_id for order in to_cancel],
                        }
                        await context.store.set_kv(state_key, state)
                        self._grid_replacing.add(symbol)
                        return tuple(
                            CancelOrder(order.client_order_id)
                            for order in to_cancel
                            if order.status is not ExecutionStatus.CANCEL_PENDING
                        )
                    state = {
                        **state,
                        "levels": [
                            _grid_level_plan(entry, self._sizing_leverage()) for entry in ladder
                        ],
                        "reference_candle": self._now.isoformat(),
                        # With nothing to cancel, every resting level still matches.
                        "attempt_ids": list(resting),
                    }
                    state["prepared_attempts"] = {
                        client_order_id: intent
                        for client_order_id, intent in state.get("prepared_attempts", {}).items()
                        if client_order_id in state["attempt_ids"]
                    }
                    state["confirmed_terminal_ids"] = [
                        client_order_id
                        for client_order_id in state.get("confirmed_terminal_ids", [])
                        if client_order_id in state["attempt_ids"]
                    ]
                else:
                    ladder = original
        elif held is not None:
            # Upgrade an older runtime from its managed orders and the fills
            # attached to this strategy's trade. Price levels from the current
            # candle are deliberately excluded: they did not place this trade.
            recovered: dict[tuple[int, PositionSide], GridEntry] = {}
            owned_ids = {order.client_order_id for order in held.orders}
            current_orders = [
                order
                for order in known_grid_orders
                if order.client_order_id in resting or order.client_order_id in owned_ids
            ]
            current_ids = [order.client_order_id for order in current_orders]
            sources: list[ExecutionOrderSnapshot | TradeOrder] = list(current_orders)
            sources.extend(
                order for order in held.orders if order.client_order_id not in current_ids
            )
            for source in sources:
                entry = _grid_entry_from_order(source)
                if entry is None:
                    continue
                identity = (entry.level, entry.position_side)
                earlier = recovered.get(identity)
                if earlier is not None and earlier.price != entry.price:
                    recovered.clear()
                    break
                recovered[identity] = entry
            # Complete means every level from the first up to the highest one has
            # evidence: a ladder is placed whole, so a gap is an order this
            # runtime cannot account for. The ladder asked for now is not the
            # measure -- a strategy may drop levels the price has since moved
            # past, and the held position stays bound to the ladder it was
            # placed on.
            levels_by_side: dict[PositionSide, set[int]] = {}
            for level, side in recovered:
                levels_by_side.setdefault(side, set()).add(level)
            if (
                not recovered
                or len(recovered) < len(ladder)
                or any(
                    levels != set(range(1, max(levels) + 1)) for levels in levels_by_side.values()
                )
            ):
                logger.error(
                    "strategy %s cannot reconstruct the complete original grid ladder for %s; "
                    "new grid exposure is blocked",
                    self.strategy_id,
                    symbol,
                )
                return ()
            ladder = sorted(
                recovered.values(), key=lambda entry: (entry.level, entry.position_side.name)
            )
            self._strategy._grid_cache_entries[symbol] = ladder
            state = {
                "version": 1,
                "strategy_id": self.strategy_id,
                "symbol": symbol,
                "ladder_id": new_grid_order_id(),
                "reference_candle": None,
                "phase": "active",
                "levels": [entry.to_dict() for entry in ladder],
                "attempt_ids": current_ids,
                "confirmed_terminal_ids": [],
                "prepared_attempts": {},
                "replacement_candidate": None,
                "trade_id": held.id,
                "last_closed_trade_cycle": latest_closed_cycle,
            }
            await context.store.set_kv(state_key, state)
        elif resting:
            reconstructed: dict[tuple[int, PositionSide], GridEntry] = {}
            for order in resting.values():
                entry = _grid_entry_from_order(order)
                if entry is None:
                    matching = next(
                        (
                            candidate
                            for candidate in ladder
                            if _grid_order_matches(order, candidate)
                        ),
                        None,
                    )
                    if matching is not None:
                        entry = GridEntry(
                            level=matching.level,
                            price=matching.price,
                            position_side=matching.position_side,
                            stake_amount=matching.stake_amount,
                        )
                if entry is None:
                    logger.error(
                        "strategy %s cannot attribute an existing grid order for %s",
                        self.strategy_id,
                        symbol,
                    )
                    return ()
                identity = (entry.level, entry.position_side)
                if identity in reconstructed and reconstructed[identity].price != entry.price:
                    logger.error(
                        "strategy %s found conflicting existing grid levels for %s",
                        self.strategy_id,
                        symbol,
                    )
                    return ()
                reconstructed[identity] = entry
            original = sorted(
                reconstructed.values(), key=lambda entry: (entry.level, entry.position_side.name)
            )
            to_cancel = [
                order
                for order in resting.values()
                if not any(_grid_order_matches(order, entry) for entry in ladder)
            ]
            state = {
                "version": 1,
                "strategy_id": self.strategy_id,
                "symbol": symbol,
                "ladder_id": new_grid_order_id(),
                "reference_candle": None,
                "phase": "active",
                "levels": [entry.to_dict() for entry in original],
                "attempt_ids": list(resting),
                "confirmed_terminal_ids": [],
                "prepared_attempts": {},
                "replacement_candidate": None,
                "last_closed_trade_cycle": latest_closed_cycle,
            }
            if to_cancel:
                state["phase"] = "replacing"
                state["cancel_ids"] = [order.client_order_id for order in to_cancel]
                state["replacement_candidate"] = [
                    _grid_level_plan(entry, self._sizing_leverage()) for entry in ladder
                ]
                await context.store.set_kv(state_key, state)
                self._grid_replacing.add(symbol)
                return tuple(
                    CancelOrder(order.client_order_id)
                    for order in to_cancel
                    if order.status is not ExecutionStatus.CANCEL_PENDING
                )
            if {_grid_key(entry) for entry in original} == {_grid_key(entry) for entry in ladder}:
                ladder = original
            else:
                state["levels"] = [entry.to_dict() for entry in ladder]
                state["reference_candle"] = self._now.isoformat()

        wanted: dict[str, GridEntry] = {}
        for entry in ladder:
            if entry.filled or entry.price <= 0 or entry.stake_amount <= 0:
                continue
            wanted[_grid_key(entry)] = entry
        commands: list[OrderCommand] = []
        wanted_client_ids: set[str] = set()
        durable_client_ids = {
            order.client_order_id
            for order in (() if held is None else held.orders)
            if order.is_filled
        }
        filled_grid_tags = {
            order.tag for order in (() if held is None else held.orders) if order.is_filled
        }
        for key, entry in wanted.items():
            base_client_order_id = compact_grid_order_id(self.strategy_id, symbol, grid_cycle, key)
            legacy_client_order_id = f"{self.strategy_id}:{_symbol_key(symbol)}:{_GRID}:{key}"
            level_orders = tuple(
                order
                for order in known_grid_orders
                if order.client_order_id not in closed_order_ids or order.client_order_id in resting
            )
            level_orders = tuple(
                order
                for order in level_orders
                if order.tag == key
                or order.client_order_id in {base_client_order_id, legacy_client_order_id}
            )
            wanted_client_ids.update(
                {
                    base_client_order_id,
                    legacy_client_order_id,
                    *(order.client_order_id for order in level_orders),
                }
            )
            if (
                base_client_order_id in durable_client_ids
                or legacy_client_order_id in durable_client_ids
                or key in filled_grid_tags
                or any(
                    order.client_order_id in durable_client_ids
                    or order.cumulative_filled_quantity > 0
                    for order in level_orders
                )
            ):
                entry.filled = True
                continue
            if any(order.client_order_id in resting for order in level_orders):
                continue
            amount = _entry_amount(entry.stake_amount, entry.price, self._sizing_leverage())
            if amount is None:
                continue
            # Once this attempt reaches the coordinator it is checkpointed before
            # transport. A restored pending attempt is found above by its tag;
            # cancellation/retirement leaves a new attempt free to use a fresh ID.
            client_order_id = new_grid_order_id()
            wanted_client_ids.add(client_order_id)
            commands.extend(
                self._submit(
                    context,
                    symbol=symbol,
                    decision=_GRID,
                    closed_at=self._now,
                    side=(
                        OrderSide.BUY
                        if entry.position_side is PositionSide.LONG
                        else OrderSide.SELL
                    ),
                    amount=amount,
                    logical_risk=StrategyRisk.INCREASE,
                    tag=key,
                    order_type=OrderType.LIMIT,
                    price=entry.price,
                    stop_key=key,
                    rests=True,
                    identity=client_order_id,
                )
            )
        commands.extend(
            CancelOrder(client_order_id)
            for client_order_id, order in resting.items()
            if client_order_id not in wanted_client_ids
            and order.status is not ExecutionStatus.CANCEL_PENDING
        )
        if state is None:
            state = {
                "version": 1,
                "strategy_id": self.strategy_id,
                "symbol": symbol,
                "ladder_id": new_grid_order_id(),
                "reference_candle": self._now.isoformat(),
                "phase": "active",
                "levels": [_grid_level_plan(entry, self._sizing_leverage()) for entry in ladder],
                "attempt_ids": list(resting),
                "confirmed_terminal_ids": [],
                "prepared_attempts": {},
                "replacement_candidate": None,
                "last_closed_trade_cycle": latest_closed_cycle,
            }
        state["attempt_ids"] = list(
            dict.fromkeys(
                [
                    *state["attempt_ids"],
                    *(
                        command.intent.client_order_id
                        for command in commands
                        if isinstance(command, SubmitOrder)
                    ),
                ]
            )
        )
        prepared = dict(state.get("prepared_attempts", {}))
        for command in commands:
            if isinstance(command, SubmitOrder):
                prepared[command.intent.client_order_id] = grid_attempt_record(command.intent)
        state["prepared_attempts"] = prepared
        existing_levels = {_grid_key(GridEntry.from_dict(row)): row for row in state["levels"]}
        allowed_attempts = set(state["attempt_ids"])
        level_records: list[dict[str, Any]] = []
        for entry in ladder:
            key = _grid_key(entry)
            previous = existing_levels.get(key, {})
            saved_attempts = previous.get("attempt_client_ids", [])
            linked = [
                client_order_id
                for client_order_id in saved_attempts
                if client_order_id in allowed_attempts
            ]
            linked.extend(
                order.client_order_id
                for order in known_grid_orders
                if order.client_order_id in allowed_attempts and _grid_order_matches(order, entry)
            )
            linked.extend(
                client_order_id
                for client_order_id, intent in prepared.items()
                if client_order_id in allowed_attempts and intent.get("tag") == key
            )
            linked = list(dict.fromkeys(linked))
            matching_prepared = next(
                (
                    prepared[client_order_id]
                    for client_order_id in linked
                    if client_order_id in prepared
                ),
                None,
            )
            matching_order = next(
                (order for order in known_grid_orders if order.client_order_id in linked),
                None,
            )
            planned_quantity = previous.get("planned_quantity")
            if planned_quantity is None:
                if matching_prepared is not None:
                    planned_quantity = matching_prepared["amount"]
                elif matching_order is not None:
                    planned_quantity = matching_order.amount
            sizing_leverage = previous.get("sizing_leverage")
            if sizing_leverage is None:
                if matching_prepared is not None:
                    sizing_leverage = matching_prepared.get("sizing_leverage")
                elif matching_order is not None:
                    sizing_leverage = matching_order.sizing_leverage
            level_records.append(
                {
                    **entry.to_dict(),
                    "tag": key,
                    "planned_quantity": planned_quantity,
                    "sizing_leverage": sizing_leverage,
                    "attempt_client_ids": linked,
                }
            )
        state["levels"] = level_records
        state["trade_id"] = None if held is None else held.id
        await context.store.set_kv(state_key, state)
        return tuple(commands)

    async def _publish_analysis(
        self,
        symbol: str,
        view: StrategyDataView,
        raw: pd.DataFrame,
        closed_at: datetime,
    ) -> None:
        """Publish one closed-candle analysis once for every lifecycle consumer."""

        forming = self._in_lead_window(self._candle)
        if forming or self._analyzed_through.get(symbol) != closed_at:
            analyzed = await analyze_signals(self._strategy, symbol, raw)
            view.publish_analyzed(symbol, self._requirements.primary_timeframe, analyzed)
            if not forming:
                # Written here, where the name becomes true. An analysis that
                # raised did not reach this line, so the next tick runs it
                # again -- and a candle still being written is never recorded
                # at all. Its timestamp is the one the closed candle carries,
                # so recording it would answer for a last row it does not have
                # yet. The cursor is left on the previous candle instead, which
                # is what makes the closed one a cache miss.
                self._analyzed_through[symbol] = closed_at

    async def _adjust_at_close(
        self,
        context: LiveContext,
        symbol: str,
        view: StrategyDataView,
        position: Trade,
        rate: float,
    ) -> tuple[OrderCommand, ...]:
        """Scale a held position, once per candle, at the next bar's open."""

        if self._working.get(symbol) is not None:
            # This decision's order is being worked. Re-asking would be the
            # wrong question, and ``_candle_decision`` places the next attempt.
            self._unask(symbol, "adjust")
            self._defer_close(symbol, _AWAIT_BLOCKING)
            return ()
        if self._blocking_pending(context, symbol):
            # Reached, not asked: the resize is still owed this candle, and is
            # asked once what is working has settled.
            self._unask(symbol, "adjust")
            self._defer_close(symbol, _AWAIT_BLOCKING)
            return ()
        if not self._manages_now(symbol):
            return ()
        raw = view.load_ohlcv_data(symbol, self._requirements.primary_timeframe)
        if raw.empty:
            return ()
        closed_at = _as_utc(raw.index[-1])
        return self._remember_decrease(
            await self._adjust(context, symbol, position, rate, closed_at),
            symbol,
            closed_at,
            _ADJUST,
            rate,
        )

    async def _custom_exit_at_close(
        self,
        context: LiveContext,
        symbol: str,
        view: StrategyDataView,
        position: Trade,
        rate: float,
    ) -> tuple[OrderCommand, ...]:
        """Ask whether the position should still be held, once per candle."""

        if self._working.get(symbol) is not None:
            self._unask(symbol, "exit")
            self._defer_close(symbol, _AWAIT_BLOCKING)
            return ()
        if self._blocking_pending(context, symbol):
            self._unask(symbol, "exit")
            self._defer_close(symbol, _AWAIT_BLOCKING)
            return ()
        if not self._manages_now(symbol):
            return ()
        raw = view.load_ohlcv_data(symbol, self._requirements.primary_timeframe)
        if raw.empty:
            return ()
        closed_at = _as_utc(raw.index[-1])
        row = view.get_latest_bar(symbol, self._requirements.primary_timeframe, self._data_as_of())
        if row is None:  # pragma: no cover - a published prefix always has a last row
            return ()
        return self._remember_decrease(
            await self._exit(context, symbol, row, position, rate, closed_at, stages=("custom",)),
            symbol,
            closed_at,
            _EXIT,
            rate,
        )

    def _remember_decrease(
        self,
        commands: tuple[OrderCommand, ...],
        symbol: str,
        closed_at: datetime,
        kind: str,
        rate: float,
        *,
        attempt: int = 0,
    ) -> tuple[OrderCommand, ...]:
        """Keep a management callback's decrease in view until it settles."""

        for command in commands:
            if isinstance(command, SubmitOrder) and (
                command.intent.logical_risk is StrategyRisk.DECREASE
            ):
                self._managed_decreases[command.intent.client_order_id] = _ManagedDecrease(
                    symbol, closed_at, kind, attempt, rate
                )
        return commands

    async def _retry_decrease(
        self, context: LiveContext, decrease: _ManagedDecrease, position: Trade
    ) -> tuple[OrderCommand, ...]:
        """Ask the callback again for a decrease the venue refused or cut short.

        Bounded per candle and tied to the candle that asked: once the next
        one closes, that close asks afresh with the new bar and this record
        is stale.
        """

        completed = self._candles.read_candles(decrease.symbol, self._candle, as_of=self._now)
        if (
            completed is None
            or not len(completed)
            or completed.open_time_at(-1) != (decrease.closed_at)
        ):
            return ()
        key = (decrease.symbol, decrease.closed_at)
        asked = self._decrease_retries.get(key, 0)
        if asked >= DECREASE_RETRIES:
            logger.warning(
                "strategy %s: the decrease %s asked for on %s has been asked again %d times this "
                "candle; the next candle asks afresh",
                self.strategy_id,
                decrease.kind,
                decrease.symbol,
                asked,
            )
            return ()
        for stale in [
            other for other in self._decrease_retries if other[0] == key[0] and other != key
        ]:
            del self._decrease_retries[stale]
        self._decrease_retries[key] = asked + 1
        attempt = decrease.attempt + 1
        if self._blocking_pending(context, decrease.symbol):
            return ()
        view = self._view
        if view is None:  # pragma: no cover - start binds it
            return ()
        # Asked again at the clock the first ask had -- the next bar's open of
        # the candle that asked -- and at its price, so the callback sees the
        # same moment it answered before, not the wall clock of the refusal.
        previous_time = self._callback_time
        working_before = self._working.get(decrease.symbol)
        self._callback_time = self._acting_at(decrease.symbol, decrease.closed_at)
        try:
            if decrease.kind == _ADJUST:
                commands = await self._adjust(
                    context,
                    decrease.symbol,
                    position,
                    decrease.rate,
                    decrease.closed_at,
                    attempt=attempt,
                )
            else:
                row = view.get_latest_bar(
                    decrease.symbol, self._requirements.primary_timeframe, self._data_as_of()
                )
                if row is None:  # pragma: no cover - a published prefix always has a last row
                    return ()
                commands = await self._exit(
                    context,
                    decrease.symbol,
                    row,
                    position,
                    decrease.rate,
                    decrease.closed_at,
                    stages=("custom",),
                    attempt=attempt,
                )
        finally:
            self._callback_time = previous_time
        if any(
            isinstance(command, SubmitOrder)
            and command.intent.logical_risk is StrategyRisk.INCREASE
            for command in commands
        ):
            # A retry is for the decrease the venue did not take. An answer
            # that now wants to add waits for the next management candle, as
            # every increase does; it is not sent on a refusal's turn.
            logger.info(
                "strategy %s: %s answered an increase when asked again for its decrease on "
                "%s; an increase waits for the next candle",
                self.strategy_id,
                decrease.kind,
                decrease.symbol,
            )
            commands = tuple(
                command
                for command in commands
                if not (
                    isinstance(command, SubmitOrder)
                    and command.intent.logical_risk is StrategyRisk.INCREASE
                )
            )
            # Nor is it kept as this instrument's working decision, where a
            # later close would place its next attempt.
            if self._working.get(decrease.symbol) is not working_before:
                self._working.pop(decrease.symbol, None)
                if working_before is not None:
                    self._working[decrease.symbol] = working_before
        if commands:
            logger.info(
                "strategy %s: asking %s again for the decrease on %s the venue did not take "
                "(attempt %d of %d this candle)",
                self.strategy_id,
                decrease.kind,
                decrease.symbol,
                asked + 1,
                DECREASE_RETRIES,
            )
        return self._remember_decrease(
            commands,
            decrease.symbol,
            decrease.closed_at,
            decrease.kind,
            decrease.rate,
            attempt=attempt,
        )

    def _blocking_pending(self, context: LiveContext, symbol: str) -> bool:
        """Whether an order this run is working should stop it managing a position.

        One should: an entry, an adjustment or an exit that has been asked for
        and not yet answered. Deciding again while one of those is working
        would ask for a second of the same thing.

        A resting order is not one of those. It was placed to sit on the book
        until the market reaches it -- a grid level is the case here -- so it
        is a standing declaration rather than a question awaiting its answer,
        and it is there for as long as the position is. Counting it means never
        asking whether the position should be closed, which is how a hold limit
        measured in days went unread for four of them. ``rests`` is the order's
        own word for this, and it is said for precisely this reason: a thing
        that waits for the market is not a thing that waits for a reply.
        """

        return any(
            not order.rests
            for order in context.order_book.pending(symbol, strategy_id=self.strategy_id)
        )

    @traced(TraceStage.STRATEGY_SIGNAL)
    async def _candle_decision(
        self,
        context: LiveContext,
        symbol: str,
        view: StrategyDataView,
    ) -> tuple[OrderCommand, ...]:
        """What this instrument's last closed candle asked for, asked once."""

        trace = trace_current(TraceStage.STRATEGY_SIGNAL)
        if trace is not None:
            trace["ohlryn.instrument.key"] = trace_key("instrument", symbol)
        raw = view.load_ohlcv_data(symbol, self._requirements.primary_timeframe)
        if raw.empty:
            if trace is not None:
                trace["ohlryn.strategy.result"] = "no_candle"
            return ()
        closed_at = _as_utc(raw.index[-1])
        working = self._working.get(symbol)
        if working is not None and working.closed_at != closed_at:
            # Its candle is over. What it asked for was asked of a candle that
            # has closed and been replaced, and the new one is decided from
            # scratch -- leaving the record would stop this instrument's cursor
            # from ever advancing again.
            self._working.pop(symbol, None)
            working = None
        if working is not None:
            # This candle already asked for something and is still being
            # answered. What it asked for does not change while that is true,
            # so the next attempt is placed rather than the decision re-taken.
            commands = self._place(context, symbol, working)
            if trace is not None:
                trace["ohlryn.strategy.result"] = "planned" if commands else "waiting"
            if symbol not in self._working:
                self._decided_through[symbol] = closed_at
            return commands
        refused = None
        if self._decided_through.get(symbol) == closed_at:
            # Decided -- unless the entry it decided on was refused and its
            # wait is over. That entry took nothing, so the candle is decided
            # again, as a restarted process would decide it, and the order is
            # placed under the retry's name. Asked once per refusal: a decision
            # that declines this time is not asked again until another one.
            refused = self._refused_entry(context, symbol, closed_at)
            if refused is None:
                if trace is not None:
                    trace["ohlryn.strategy.result"] = "already_decided"
                return ()

        await self._publish_analysis(symbol, view, raw, closed_at)

        row = view.get_latest_bar(symbol, self._requirements.primary_timeframe, self._data_as_of())
        if row is None:  # pragma: no cover - a published prefix always has a last row
            if trace is not None:
                trace["ohlryn.strategy.result"] = "no_candle"
            return ()

        if self._missed_after_close(closed_at):
            if trace is not None:
                trace["ohlryn.strategy.result"] = "missed_close"
            # A strategy filling after the close decides a session's last
            # candle then or not at all: its backtest never acts on it at the
            # next session's open, which is where this run now is.
            logger.warning(
                "strategy %s: the %s candle of %s was not decided before the next session "
                "opened; filling after the close, it is not decided at the open",
                self.strategy_id,
                closed_at.isoformat(),
                symbol,
            )
            self._decided_through[symbol] = closed_at
            return ()
        if not is_order_eligible(self._calendar, self._now) and not self._after_close(symbol):
            if trace is not None:
                trace["ohlryn.strategy.result"] = "session_closed"
            # Outside this strategy's own sessions. A deferral rather than an
            # answer: the candle is left undecided, so the standing signal is
            # acted on when the session opens instead of being walked past.
            self._session_closed = True
            return ()
        if context.order_book.has_pending(symbol, strategy_id=self.strategy_id):
            if trace is not None:
                trace["ohlryn.strategy.result"] = "order_pending"
            # An order this process already asked for is still working, so
            # deciding would be asking for a second position on one signal.
            # This is a deferral and not an answer: the candle is left
            # undecided, so when that order settles the signal -- which is still
            # standing -- is looked at again rather than waiting out the candle.
            self._defer_close(symbol, _AWAIT_ANY)
            return ()

        position = await self._observed_position(context, symbol)
        self._executor.observe(symbol, position)
        if refused is None:
            self._reasked.pop(symbol, None)
        else:
            self._reasked.setdefault(symbol, set()).add(refused)
        commands = await self._decide(context, symbol, row, position, closed_at)
        self._record_signal(symbol, row, position, closed_at, commands)
        if trace is not None:
            if commands:
                trace["ohlryn.strategy.result"] = "planned"
            elif "ohlryn.strategy.result" not in trace:
                trace["ohlryn.strategy.result"] = (
                    "entry_not_planned"
                    if self._signals[symbol]["decision"] and position is None
                    else "no_signal"
                )
        if symbol not in self._working and not self._in_lead_window(self._candle):
            # A candle decided early was decided on a bar still being written.
            # Leaving the cursor where it was is what lets the same candle be
            # decided again once it has actually closed, when the early look
            # placed nothing; one that placed an order marks it on the way out
            # of `on_lead`, so the close does not ask for a second position.
            self._decided_through[symbol] = closed_at
            self._decision_retries.pop(symbol, None)
        return commands

    async def _stop_loss(
        self,
        context: LiveContext,
        symbol: str,
        position: Trade,
        *,
        rate: float,
        price: float,
        ask: bool = True,
    ) -> tuple[OrderCommand, ...]:
        """Refresh this position's stop at ``rate``, then enforce it at ``price``.

        The refresh is the backtest's: ``custom_stop_loss`` is asked with the
        update context at the next bar's open, and what it answers becomes
        the position's stop. What differs is only where the stop is
        *enforced*, which a backtest has no way to vary because it has no
        venue to leave an order at -- see `_enforce_stop`.
        """

        callback_context, lifecycle_token = _sl_tp_context(position, "stop_loss")
        # Ordinary updates are asked once per candle. A new fill must still
        # deliver its lifecycle callback on a second look in that candle,
        # before its token is recorded as handled.
        answered = (
            await self._strategy.custom_stop_loss(
                current_time=self._callback_now(),
                trade=position,
                current_rate=rate,
                side=position.side,
                context=callback_context,
            )
            if ask or lifecycle_token is not None
            else None
        )
        changed = False
        if answered:
            changed = position.stop_loss != answered
            position.stop_loss = answered
            if (
                callback_context is StopLossTakeProfitContext.INITIAL_ENTRY
                and position.initial_stop_loss is None
            ):
                position.initial_stop_loss = answered
                changed = True
        if lifecycle_token is not None:
            position.set_custom_data("stop_loss_fill_lifecycle", lifecycle_token)
            changed = True
        venue_price = (
            float(context.market.round_price(symbol, position.stop_loss))
            if position.stop_loss is not None and position.stop_loss > 0
            else None
        )
        venue_amount = _protected_amount(context.market, symbol, position.current_amount)
        marker = {
            "placement": "venue" if self.stop_at_venue else "local",
            "at": self._now.isoformat(),
            "fill_count": protection_fill_count(position),
            "quantity": position.current_amount,
            "venue_price": venue_price,
            "venue_amount": venue_amount,
        }
        previous = position.get_custom_data("live_notification_stop_loss")
        if (
            previous is None
            or changed
            or any(previous.get(key) != value for key, value in marker.items() if key != "at")
        ):
            position.set_custom_data("live_notification_stop_loss", marker)
            position.set_custom_data("live_notification_name", type(self._strategy).__name__)
            precision = getattr(context.market, "get_price_precision", None)
            if callable(precision):
                position.set_custom_data("live_notification_price_precision", precision(symbol))
            changed = True
        changed |= _drop_stale_shortfall(
            position,
            _VENUE_STOP,
            None if venue_price is None else _shortfall_marker(f"{venue_price:.10g}", venue_amount),
        )
        if changed:
            await context.store.save_trade(position)
        return await self._enforce_stop(context, symbol, position, price)

    async def _enforce_stop(
        self,
        context: LiveContext,
        symbol: str,
        position: Trade,
        price: float,
    ) -> tuple[OrderCommand, ...]:
        """Act on the registered stop at this price, asking the strategy nothing.

        ``local``: the price reached the stop, so the position is closed at
        market -- the backtest's rule over a candle of one price.

        ``venue``: the stop rests at the venue and the venue fires it. The
        engine keeps that order in place, and watches only the quantity no
        venue stop covers -- while the stop is being moved and its old order
        is gone, and after the venue has refused one -- and closes that much
        at market when the price reaches the level. A stop still being
        submitted counts as cover until the venue answers: a refusal that is
        confirmed uncovers the quantity, a submission that is merely pending
        does not. A quantity the venue holds a live stop for is never closed
        from here as well: two paths racing for one quantity is how a
        position is closed twice.
        """

        stop = position.stop_loss
        if stop is None or stop <= 0:
            return self._withdraw(context, symbol, _VENUE_STOP) if self.stop_at_venue else ()
        # The canonical resolver, over a candle of one price. It answers the
        # same question as the backtest's stop.
        reached = (
            resolve_stop_loss_fill_price(
                side=position.side,
                trigger_price=exact_number(stop),
                open_price=exact_number(price),
                low_price=exact_number(price),
                high_price=exact_number(price),
            )
            is not None
        )
        if not self.stop_at_venue:
            if not reached:
                return ()
            amount = position.current_amount
            logger.info(
                "strategy %s: %s reached its stop %g at %g; closing %g at market",
                self.strategy_id,
                symbol,
                stop,
                price,
                amount,
            )
        else:
            if not reached:
                return await self._venue_protective(
                    context,
                    symbol,
                    position,
                    decision=_VENUE_STOP,
                    level=float(stop),
                    order_type=OrderType.STOP_MARKET,
                    amount=position.current_amount,
                )
            resting = self._resting_protective(context, symbol, _VENUE_STOP)
            if any(order.conditional_triggered for order in resting):
                # The venue is closing it; its fill settles the position.
                return ()
            owner_id = position.get_custom_data(f"live_position_order_id:{_VENUE_STOP}")
            if owner_id and context.order_book.has_pending_fill_projection(str(owner_id)):
                # The venue's stop has filled and its fill is on its way to the
                # ledger: the position read here is already closed there.
                return ()
            wanted = f"{float(context.market.round_price(symbol, stop)):.10g}"
            stale = [
                order
                for order in resting
                if order.status is not ExecutionStatus.CANCEL_PENDING
                and order.price is not None
                and f"{float(context.market.round_price(symbol, order.price)):.10g}" != wanted
            ]
            if stale:
                # The stop moved to a level the price has already crossed while
                # the venue still holds it at the old one. The old order is
                # withdrawn first -- it covers the quantity until the venue
                # confirms it gone -- and the next price closes what it left.
                logger.warning(
                    "strategy %s: %s moved its stop to %g, which the price %g has already "
                    "reached, while the venue holds it at %s; withdrawing that first",
                    self.strategy_id,
                    symbol,
                    stop,
                    price,
                    ", ".join(f"{order.price:g}" for order in stale),
                )
                return tuple(CancelOrder(order.client_order_id) for order in stale)
            amount = self._unprotected_quantity(position, resting)
            if amount <= 0:
                return ()
            logger.warning(
                "strategy %s: %s reached its stop %g at %g with %g of %g not confirmed "
                "protected at the venue; closing that much at market",
                self.strategy_id,
                symbol,
                stop,
                price,
                amount,
                position.current_amount,
            )
        identity = await self._position_order_identity(
            context, symbol, position, _STOP_LOSS, float(stop), amount
        )
        if identity is None:
            return ()
        return self._submit(
            context,
            symbol=symbol,
            decision=_STOP_LOSS,
            closed_at=position.entry_date,
            side=(OrderSide.SELL if position.side is PositionSide.LONG else OrderSide.BUY),
            amount=amount,
            logical_risk=StrategyRisk.DECREASE,
            tag="stop_loss",
            stop_key=f"{float(stop):.10g}",
            compact_key=_position_protection_key(position, float(stop), amount),
            identity=identity,
            reference_price=price,
        )

    @staticmethod
    def _unprotected_quantity(
        position: Trade, resting: tuple[ExecutionOrderSnapshot, ...]
    ) -> float:
        """How much of the position no live venue stop covers.

        Every stop still open at the venue counts, whatever level it rests at
        and whether or not its cancellation has been asked for: until the
        venue confirms it gone it can still fire, and a quantity two orders
        can close is a quantity closed twice.
        """

        covered = sum(
            max(0.0, quantity_difference(order.amount, order.cumulative_filled_quantity))
            for order in resting
            if not order.status.is_terminal
        )
        return max(0.0, quantity_difference(position.current_amount, covered))

    async def _position_order_identity(
        self,
        context: LiveContext,
        symbol: str,
        position: Trade,
        decision: str,
        level: float,
        amount: float,
        *,
        replace_resting: bool = False,
    ) -> str | None:
        """Reserve one fresh ID on the position before an order reaches the runner.

        The coordinator checkpoints a submitted intent before transport. If a
        process dies before that registration, a later tick sees no order and
        may safely reserve another ID. A registered pending intent keeps its
        original ID, including after a restart. A definitive terminal outcome
        permits a new ID once any fill has reached the position ledger.
        """

        if amount <= 0:
            return None
        for order in context.order_book.all(symbol):
            if (
                order.strategy_id == self.strategy_id
                and context.order_book.has_pending_fill_projection(order.client_order_id)
            ):
                return None

        state_key = f"live_position_order_id:{decision}"
        previous_id = position.get_custom_data(state_key)
        if isinstance(previous_id, str):
            previous = context.order_book.get(previous_id)
            if previous is not None and not previous.status.is_terminal:
                if not replace_resting or previous.price == level:
                    return None

        # A pre-UUID order restored from an existing checkpoint still owns the
        # same position/level decision until the coordinator retires it.
        stop_key = f"{level:.10g}"
        compact_key = _position_protection_key(position, level, amount)
        for legacy_id in (
            self._identity(symbol, decision, position.entry_date, compact_key),
            self._legacy_identity(symbol, decision, position.entry_date, stop_key),
        ):
            legacy = context.order_book.get(legacy_id)
            if legacy is not None and not legacy.status.is_terminal:
                return None

        identity = new_position_order_id()
        position.set_custom_data(state_key, identity)
        await context.store.save_trade(position)
        return identity

    async def _venue_protective(
        self,
        context: LiveContext,
        symbol: str,
        position: Trade,
        *,
        decision: str,
        level: float,
        order_type: OrderType,
        amount: float,
    ) -> tuple[OrderCommand, ...]:
        """Reconcile the venue's remaining protection with this strategy's ledger.

        A stale full-size conditional order must be terminal before its
        replacement is submitted. Otherwise both orders can trigger and open
        opposite exposure. The coordinator confirms cancellation and projects
        any late fill; this driver then sizes a fresh order from the ledger.
        """

        if decision == _VENUE_TAKE_PROFIT:
            return await self._venue_take_profit_order(
                context,
                symbol,
                position,
                level=level,
                order_type=order_type,
                amount=amount,
            )

        level = float(context.market.round_price(symbol, level))
        amount = _protected_amount(context.market, symbol, amount)
        if decision == _VENUE_STOP and position.get_custom_data("live_venue_stop_level") != level:
            position.set_custom_data("live_venue_stop_level", level)
            await context.store.save_trade(position)
        wanted = f"{level:.10g}"
        resting = self._resting_protective(context, symbol, decision)
        # A triggered conditional has become a child market order. Its eventual
        # fill or cancellation must settle before another stop can be sized.
        if any(order.conditional_triggered for order in resting):
            return ()
        if any(
            context.order_book.has_pending_fill_projection(order.client_order_id)
            for order in resting
        ):
            return ()
        side = OrderSide.SELL if position.side is PositionSide.LONG else OrderSide.BUY
        # Wire reduce-only is account-net semantics. A strategy's closing stop
        # may need to cross zero to leave an opposing strategy's ledger intact.
        reduce_only = decision != _VENUE_STOP
        owner_id = position.get_custom_data(f"live_position_order_id:{decision}")
        matching = [
            order
            for order in resting
            if order.client_order_id == owner_id
            and order.side is side
            and order.reduce_only is reduce_only
            and order.price is not None
            and f"{float(context.market.round_price(symbol, order.price)):.10g}" == wanted
            and _protected_amount(
                context.market,
                symbol,
                max(0.0, quantity_difference(order.amount, order.cumulative_filled_quantity)),
            )
            == amount
        ]
        if len(resting) == 1 and len(matching) == 1:
            return ()
        if resting:
            return tuple(
                CancelOrder(order.client_order_id)
                for order in resting
                if order.status is not ExecutionStatus.CANCEL_PENDING
            )
        if self._protective_refusal_holds(symbol, decision):
            return ()
        if await self._venue_shortfall(
            context,
            symbol,
            position,
            decision,
            wanted,
            amount,
            short=amount <= 0 or _below_exchange_minimum(context.market, symbol, amount, level),
        ):
            return ()
        identity = await self._position_order_identity(
            context, symbol, position, decision, level, amount
        )
        if identity is None:
            return ()
        return self._submit(
            context,
            symbol=symbol,
            decision=decision,
            closed_at=position.entry_date,
            side=side,
            amount=amount,
            logical_risk=StrategyRisk.DECREASE,
            reduce_only=reduce_only,
            order_type=order_type,
            price=level,
            role=ExecutionOrderRole.PROTECTIVE,
            stop_key=wanted,
            compact_key=_position_protection_key(position, level, amount),
            rests=True,
            tag=decision,
            identity=identity,
        )

    async def _venue_shortfall(
        self,
        context: LiveContext,
        symbol: str,
        position: Trade,
        decision: str,
        wanted: str,
        amount: float,
        *,
        short: bool,
    ) -> bool:
        """Record and report, once per level and amount, a protection the venue cannot take."""

        shortfall_key = f"live_venue_protection_shortfall:{decision}"
        if short:
            marker = _shortfall_marker(wanted, amount)
            if position.get_custom_data(shortfall_key) != marker:
                position.set_custom_data(shortfall_key, marker)
                position.set_custom_data(
                    f"live_notification_failure_at:{decision}", self._now.isoformat()
                )
                await context.store.save_trade(position)
                logger.error(
                    "%s %s: venue %s unprotected; quantity %g is below the venue minimum",
                    self.strategy_id,
                    symbol,
                    decision,
                    amount,
                    extra={ALERT_OWNED: True},
                )
            return True
        if position.get_custom_data(shortfall_key) is not None:
            position.set_custom_data(shortfall_key, None)
            await context.store.save_trade(position)
        return False

    async def _venue_take_profit_order(
        self,
        context: LiveContext,
        symbol: str,
        position: Trade,
        *,
        level: float,
        order_type: OrderType,
        amount: float,
    ) -> tuple[OrderCommand, ...]:
        """Reconcile both conditional targets and resting limit exits."""

        requested = f"{level:.10g}"
        if order_type is OrderType.LIMIT:
            level = float(context.market.round_price(symbol, level))
        wanted = f"{level:.10g}"
        resting = self._resting_protective(context, symbol, _VENUE_TAKE_PROFIT)
        # The normalized order book can lead the position ledger during a fill.
        # Keep the working limit until its remaining size can be compared safely.
        if order_type is OrderType.LIMIT and any(
            context.order_book.has_pending_fill_projection(order.client_order_id)
            for order in resting
        ):
            return ()
        # A resting limit can fill during cancellation. Do not overlap it with
        # another target, even when only the execution type has changed.
        if any(
            order.order_type is not order_type
            or (order_type is OrderType.LIMIT and order.price != level)
            for order in resting
        ):
            return self._withdraw(context, symbol, _VENUE_TAKE_PROFIT)
        # Withdrawn first and only then replaced, never with a replacement
        # resting beside it: a target larger than may now be sent -- reduce-only
        # over what the account holds on that side reaches into another owner's
        # quantity or is refused -- and an untouched one at this level that was
        # cut down while another owner leaned the other way, so it grows back
        # when that owner is gone. Untouched limit exits follow size changes.
        # A partially filled limit keeps only its outstanding quantity.
        cut_down = position.get_custom_data(_VENUE_TAKE_PROFIT_CUT_DOWN)
        stale = [
            order
            for order in resting
            if (remaining := quantity_difference(order.amount, order.cumulative_filled_quantity))
            > amount + NET_TOLERANCE
            or (
                (order_type is OrderType.LIMIT or order.client_order_id == cut_down)
                and order.cumulative_filled_quantity <= NET_TOLERANCE
                and order.price is not None
                and f"{order.price:.10g}" == wanted
                and remaining + NET_TOLERANCE < amount
            )
        ]
        if stale:
            return tuple(
                CancelOrder(order.client_order_id)
                for order in stale
                if order.status is not ExecutionStatus.CANCEL_PENDING
            )
        closing = context.ledger.net(symbol) * position.side.value
        if closing <= NET_TOLERANCE:
            # Every unit this strategy holds is offset on the account by an owner
            # leaning the other way: there is nothing a reduce-only order could
            # reduce, which is not a venue minimum to report.
            return ()
        # ``amount`` is already what the venue will be sent
        # (`_venue_take_profit_quantity`). The order is reduce-only, which the
        # venue exempts from its minimum order value, so only a quantity below
        # its minimum keeps it off the book -- reported once, rather than
        # refused and asked again under a new id on every tick.
        if await self._venue_shortfall(
            context,
            symbol,
            position,
            _VENUE_TAKE_PROFIT,
            requested,
            amount,
            short=shortfall(context.market, symbol, amount, level) is Shortfall.QUANTITY,
        ):
            return ()
        at_wanted = [
            order
            for order in resting
            if order.price is not None and f"{order.price:.10g}" == wanted
        ]
        if not at_wanted:
            if self._protective_refusal_holds(symbol, _VENUE_TAKE_PROFIT):
                return ()
            identity = await self._position_order_identity(
                context,
                symbol,
                position,
                _VENUE_TAKE_PROFIT,
                level,
                amount,
                replace_resting=True,
            )
            if identity is None:
                return ()
            if closing + NET_TOLERANCE < position.current_amount:
                position.set_custom_data(_VENUE_TAKE_PROFIT_CUT_DOWN, identity)
                await context.store.save_trade(position)
            return self._submit(
                context,
                symbol=symbol,
                decision=_VENUE_TAKE_PROFIT,
                closed_at=position.entry_date,
                side=OrderSide.SELL if position.side is PositionSide.LONG else OrderSide.BUY,
                amount=amount,
                logical_risk=StrategyRisk.DECREASE,
                reduce_only=True,
                order_type=order_type,
                price=level,
                role=ExecutionOrderRole.PROTECTIVE,
                stop_key=wanted,
                compact_key=_position_protection_key(position, level, amount),
                rests=True,
                tag=_VENUE_TAKE_PROFIT,
                identity=identity,
            )
        return tuple(
            CancelOrder(order.client_order_id)
            for order in resting
            if order not in at_wanted and order.status is not ExecutionStatus.CANCEL_PENDING
        )

    async def _take_profit(
        self,
        context: LiveContext,
        symbol: str,
        position: Trade,
        *,
        rate: float,
        price: float,
        ask: bool = True,
    ) -> tuple[OrderCommand, ...]:
        """Refresh this position's target at ``rate``, keep the venue's copy, and take it.

        One level per close, where a backtest walks a ladder within one
        candle. A backtest can, because its fill is instant and the position
        is smaller by the time it asks again; here the reduction is an order
        that has not filled yet, and asking again would sell the same quantity
        twice. The next close sees the smaller position and asks for the next
        level.
        """

        callback_context, lifecycle_token = _sl_tp_context(position, "take_profit")
        # A fill changes the holding even when this candle already asked for
        # its target. Deliver that change before consuming the fill token.
        answered = (
            await self._strategy.custom_take_profit(
                current_time=self._callback_now(),
                trade=position,
                current_rate=rate,
                side=position.side,
                context=callback_context,
            )
            if ask or lifecycle_token is not None
            else None
        )
        request = position.take_profit_request
        if answered is not None:
            request = TakeProfitRequest.from_result(answered)
        elif (
            lifecycle_token is not None
            and request is not None
            and request.order_type is OrderType.LIMIT
            and position.orders[-1].client_order_id
            == position.get_custom_data(f"live_position_order_id:{_VENUE_TAKE_PROFIT}")
        ):
            # Keep an exchange partial fill's resting remainder. Once this
            # level is spent, only a new strategy answer may arm another.
            previous_order = context.order_book.get(position.orders[-1].client_order_id)
            if previous_order is not None and previous_order.status is ExecutionStatus.FILLED:
                request = None
        if request is not None:
            # Reject invalid callback results before persisting the level.
            resolve_take_profit_order(request.order_type, at_venue=self.target_at_venue)
        changed = request != position.take_profit_request
        if changed:
            position.take_profit_request = request
            position.set_custom_data(
                "live_limit_target_start",
                len(position.orders) if request and request.order_type is OrderType.LIMIT else None,
            )
        if (
            callback_context is StopLossTakeProfitContext.INITIAL_ENTRY
            and position.initial_take_profit_request is None
            and request is not None
        ):
            position.initial_take_profit_request = TakeProfitRequest.from_dict(request.to_dict())
            changed = True
        if lifecycle_token is not None:
            position.set_custom_data("take_profit_fill_lifecycle", lifecycle_token)
            changed = True
        take_profit_amount = (
            _venue_take_profit_quantity(
                context.market, symbol, position, request, context.ledger.net(symbol)
            )
            if request is not None
            else 0.0
        )
        marker = {
            "placement": "venue" if self.target_at_venue else "local",
            "at": self._now.isoformat(),
            "fill_count": protection_fill_count(position),
            "quantity": position.current_amount,
            "venue_price": float(context.market.round_price(symbol, request.price))
            if request is not None and request.price > 0
            else None,
            "venue_amount": take_profit_amount,
        }
        previous = position.get_custom_data("live_notification_take_profit")
        if (
            previous is None
            or changed
            or any(previous.get(key) != value for key, value in marker.items() if key != "at")
        ):
            position.set_custom_data("live_notification_take_profit", marker)
            position.set_custom_data("live_notification_name", type(self._strategy).__name__)
            precision = getattr(context.market, "get_price_precision", None)
            if callable(precision):
                position.set_custom_data("live_notification_price_precision", precision(symbol))
            changed = True
        changed |= _drop_stale_shortfall(
            position,
            _VENUE_TAKE_PROFIT,
            None
            if request is None or request.price <= 0
            # Unrounded, as `_venue_take_profit_order` names the level it records.
            else _shortfall_marker(f"{request.price:.10g}", take_profit_amount),
        )
        if changed:
            await context.store.save_trade(position)
        return await self._enforce_target(context, symbol, position, price)

    async def _enforce_target(
        self,
        context: LiveContext,
        symbol: str,
        position: Trade,
        price: float,
    ) -> tuple[OrderCommand, ...]:
        """Act on the registered target at this price, asking the strategy nothing.

        ``venue``: the target rests at the venue and the venue takes it; the
        engine keeps that order in place and nothing else. ``local`` -- and a
        ``venue`` placement on a venue that holds no such order -- is the
        engine taking the level at market when the price reaches it.
        """

        request = position.take_profit_request
        if request is None or request.price <= 0:
            return (
                self._withdraw(context, symbol, _VENUE_TAKE_PROFIT) if self.target_at_venue else ()
            )
        # Price watches also enforce targets restored directly from the ledger.
        order_type = resolve_take_profit_order(request.order_type, at_venue=self.target_at_venue)
        if self.target_at_venue:
            return await self._venue_protective(
                context,
                symbol,
                position,
                decision=_VENUE_TAKE_PROFIT,
                level=request.price,
                order_type=order_type,
                amount=_venue_take_profit_quantity(
                    context.market, symbol, position, request, context.ledger.net(symbol)
                ),
            )
        fill = resolve_take_profit_fill_price(
            side=position.side,
            trigger_price=exact_number(request.price),
            open_price=exact_number(price),
            low_price=exact_number(price),
            high_price=exact_number(price),
        )
        if fill is None:
            return ()
        amount = _take_profit_amount(request, position.current_amount)
        logger.info(
            "strategy %s: %s reached its target %g at %g; taking %g at market",
            self.strategy_id,
            symbol,
            request.price,
            price,
            amount,
        )
        # A venue target an earlier configuration left resting is withdrawn
        # before the level is taken here, so the two cannot take it twice.
        commands = list(self._withdraw(context, symbol, _VENUE_TAKE_PROFIT))
        identity = await self._position_order_identity(
            context, symbol, position, _TAKE_PROFIT, request.price, amount
        )
        if identity is not None:
            commands.extend(
                self._submit(
                    context,
                    symbol=symbol,
                    decision=_TAKE_PROFIT,
                    closed_at=position.entry_date,
                    side=OrderSide.SELL if position.side is PositionSide.LONG else OrderSide.BUY,
                    amount=amount,
                    logical_risk=StrategyRisk.DECREASE,
                    tag=request.tag or "take_profit",
                    stop_key=f"{request.price:.10g}",
                    compact_key=_position_protection_key(position, request.price, amount),
                    identity=identity,
                    reference_price=price,
                )
            )
        return tuple(commands)

    def _withdraw(
        self, context: LiveContext, symbol: str, decision: str
    ) -> tuple[OrderCommand, ...]:
        """Cancel whatever this run has resting for one kind of protection."""

        return tuple(
            CancelOrder(order.client_order_id)
            for order in self._resting_protective(context, symbol, decision)
            if order.status is not ExecutionStatus.CANCEL_PENDING
        )

    def _resting_protective(
        self, context: LiveContext, symbol: str, decision: str
    ) -> tuple[ExecutionOrderSnapshot, ...]:
        """One kind of protection this strategy has working on this instrument.

        Split by kind rather than kept as one set: a stop and a target rest
        side by side on the same position, and withdrawing one because the
        other moved would leave the position half covered.
        """

        order_types = {
            _VENUE_STOP: (OrderType.STOP_MARKET,),
            _VENUE_TAKE_PROFIT: (OrderType.TAKE_PROFIT_MARKET, OrderType.LIMIT),
        }[decision]
        return tuple(
            order
            for order in context.order_book.pending(
                symbol, strategy_id=self.strategy_id, include_protective=True
            )
            if order.role is ExecutionOrderRole.PROTECTIVE and order.order_type in order_types
        )

    async def _decide(
        self,
        context: LiveContext,
        symbol: str,
        row: Mapping[str, Any],
        position: Trade | None,
        closed_at: datetime,
    ) -> tuple[OrderCommand, ...]:
        """What this instrument's closed candle asked for: an entry, or nothing.

        Entry before exit, as the loop resolves them. A flat instrument that
        signals both ways therefore enters, and the exit waits for the position
        to exist -- which is the honest translation of an instant simulated fill
        into an order that has to be filled first.

        A ranking strategy is asked for entry candidates whether or not this
        instrument is flat: exits resolve inside this same call, and ranking
        happens after every instrument has been walked, so a held pair must
        stay comparable to the flat ones it is ranked against. ``_entry``
        never places an order for a ranking strategy -- it only records a
        candidate -- so calling it while a position is open cannot conflict
        with the exit decided alongside it.

        Scaling and exiting a position this run already holds are not asked
        here. They are asked at the close, beside the stop and the target, at
        the next bar's open -- the backtest's moment and price.
        """

        # Ranking compares all instruments on the closed candle. Only an
        # actual entry or an existing position needs a live quote.
        price = (
            float(row["close"])
            if self._ranks
            else float(await context.market.get_current_price(symbol))
        )
        if position is None or self._ranks:
            entry_commands = await self._entry(context, symbol, row, price, closed_at)
        if position is None:
            return entry_commands
        if self._ranks:
            price = float(await context.market.get_current_price(symbol))
        return await self._exit(
            context, symbol, row, position, price, closed_at, stages=("signal",)
        )

    async def _adjust(
        self,
        context: LiveContext,
        symbol: str,
        position: Trade,
        price: float,
        closed_at: datetime,
        *,
        attempt: int = 0,
    ) -> tuple[OrderCommand, ...]:
        """Scale this position, if the strategy wants it scaled and may.

        A positive stake adds to the position and a negative one trims it. The
        cap counts what the position has already been through -- entries plus
        exits, less the one that opened it -- which is the same arithmetic the
        loop counts.

        The stop and the target are not re-asked here, where a backtest asks
        them with the adjustment context. They are asked on the next tick,
        against the position as it will then be: here the adjustment is an
        order that has not filled, so an answer given now would be about a size
        the position does not have yet.
        """

        if not self._strategy.position_adjustment_enable:
            return ()
        cap = self._strategy.max_position_adjustments
        if cap is not None and (
            position.nr_of_successful_entries + position.nr_of_successful_exits - 1 >= cap
        ):
            return ()
        answered = await self._strategy.adjust_trade_position(
            current_time=self._callback_now(),
            trade=position,
            current_rate=price,
            current_profit=position.calculate_unrealized_pnl_pct(price),
            min_stake=None,
            max_stake=self._executor.get_capital(self.strategy_id),
        )
        stake, tag = answered if isinstance(answered, tuple) else (answered, None)
        if stake is None or not stake:
            return ()
        if stake > 0:
            # The backtest executor already refuses an increase past what the
            # account has free; live had no equivalent, so a strategy's own
            # answer was the only limit an addition ever met here.
            available = (
                self._executor.get_capital(self.strategy_id) - self._executor.get_used_margin()
            )
            if stake > available:
                return ()
        resolved = self._resolved(
            await self._strategy.get_adjust_order(
                current_time=self._callback_now(),
                trade=position,
                price=price,
                side=position.side,
                retry_count=0,
                tag=tag,
            ),
            label=f"{symbol} adjust order",
        )
        adjust_price = price if resolved.limit_price is None else resolved.limit_price
        amount = _entry_amount(abs(stake), adjust_price, position.leverage)
        if amount is None:
            return ()
        if _below_exchange_minimum(context.market, symbol, amount, adjust_price):
            logger.info(
                "strategy %s: %s adjustment of %g stake (%g) is below the venue's minimum "
                "order; not sent",
                self.strategy_id,
                symbol,
                stake,
                amount,
            )
            return ()
        adding = stake > 0
        return self._place(
            context,
            symbol,
            _Working(
                closed_at=closed_at,
                decision=_ADJUST,
                stop_key=tag if attempt == 0 else f"{tag or ''}#retry{attempt}",
                side=(
                    OrderSide.BUY
                    if (position.side is PositionSide.LONG) == adding
                    else OrderSide.SELL
                ),
                amount=amount,
                logical_risk=(StrategyRisk.INCREASE if adding else StrategyRisk.DECREASE),
                tag=tag,
                order=resolved,
                reference_price=price,
            ),
        )

    async def _entry(
        self,
        context: LiveContext,
        symbol: str,
        row: Mapping[str, Any],
        price: float,
        closed_at: datetime,
    ) -> tuple[OrderCommand, ...]:
        trace = trace_current(TraceStage.STRATEGY_SIGNAL)
        for side in entry_signals(
            enter_long=_flag(row, "enter_long"),
            enter_short=_flag(row, "enter_short"),
            can_short=self._strategy.can_short,
        ):
            # A side that is offered and declined does not suppress the one
            # after it. That is the loop's own behaviour, and following it is
            # why this walks a sequence rather than resolving to one side.
            target = await self._entry_target(context, symbol, side, price, row)
            if target is None:
                if trace is not None:
                    trace["ohlryn.strategy.result"] = "no_entry_target"
                continue
            if self._ranks:
                if trace is not None:
                    trace["ohlryn.strategy.result"] = "ranking_candidate"
                # A ranking strategy chooses between instruments, so this one
                # is a candidate rather than a decision. An unreached breakout
                # is not offered at all: a candidate is an entry that would
                # happen now, which is what makes them comparable.
                if target.trigger is None:
                    self._candidates.append(
                        EntryCandidate(
                            pair=symbol,
                            strategy_id=self.strategy_id,
                            side=side,
                            entry_price=target.entry_price,
                            tag=_tag(row),
                        )
                    )
                return ()
            if not await self._strategy.confirm_trade_entry(
                current_time=self._now,
                pair=symbol,
                side=side,
            ):
                if trace is not None:
                    trace["ohlryn.strategy.result"] = "entry_declined"
                continue
            # Asked only where no level has been chosen. A target the price had
            # to reach is already the strategy's answer to how this entry
            # reaches the market, and asking again would be a second answer to
            # one question -- which is the condition the backtest asks on too.
            resolved = (
                None
                if target.trigger is not None
                else self._resolved(
                    await self._strategy.get_entry_order(
                        current_time=self._now,
                        pair=symbol,
                        price=target.entry_price,
                        side=side,
                        retry_count=0,
                        tag=_tag(row),
                    ),
                    label=f"{symbol} entry order",
                )
            )
            limit = None if resolved is None else resolved.limit_price
            entry_price = target.entry_price if limit is None else limit
            stake = await self._strategy.custom_stake_amount(
                current_time=self._now,
                pair=symbol,
                current_rate=entry_price,
                side=side,
            )
            amount = _entry_amount(stake, entry_price, self._sizing_leverage())
            if amount is None:
                if trace is not None:
                    trace["ohlryn.strategy.result"] = "entry_size_unavailable"
                continue
            decision = _ENTRY_LONG if side is PositionSide.LONG else _ENTRY_SHORT
            order_side = OrderSide.BUY if side is PositionSide.LONG else OrderSide.SELL
            if target.trigger is not None and self._after_close(symbol):
                # After the close the backtest judges the level once, at the
                # close's own price: reached, it has entered already above; not
                # reached, nothing rests into the hours its session is shut.
                logger.info(
                    "strategy %s: %s has not reached its %s entry level %g after the close; "
                    "it is not left resting",
                    self.strategy_id,
                    symbol,
                    side.name.lower(),
                    target.trigger,
                )
                continue
            if target.trigger is not None and not self.entry_target_at_venue:
                # The venue is not holding this level, so the engine watches
                # it on the price stream for the length of this candle.
                self._entry_watch[symbol] = _EntryWatch(
                    side=side,
                    trigger=target.trigger,
                    closed_at=closed_at,
                    amount=amount,
                    tag=_tag(row),
                )
                logger.info(
                    "strategy %s: watching %s for a %s entry at %g until its candle ends",
                    self.strategy_id,
                    symbol,
                    side.name.lower(),
                    target.trigger,
                )
                return ()
            if resolved is not None:
                return self._place(
                    context,
                    symbol,
                    _Working(
                        closed_at=closed_at,
                        decision=decision,
                        stop_key=None,
                        side=order_side,
                        amount=amount,
                        logical_risk=StrategyRisk.INCREASE,
                        tag=_tag(row),
                        order=resolved,
                        reference_price=price,
                    ),
                )
            return self._submit(
                context,
                symbol=symbol,
                decision=decision,
                closed_at=closed_at,
                side=order_side,
                amount=amount,
                logical_risk=StrategyRisk.INCREASE,
                tag=_tag(row),
                order_type=target.order_type,
                price=target.trigger,
                reference_price=price,
                # A target is the candle's, and a candle ends. Given the
                # timeframe as its patience, the coordinator withdraws an
                # untriggered one exactly when the candle that asked for it is
                # over -- which is the whole of what a backtest gives it.
                timeout=self._candle,
            )
        return ()

    async def _enter_watched(
        self,
        context: LiveContext,
        symbol: str,
        watch: _EntryWatch,
        price: float,
    ) -> tuple[OrderCommand, ...]:
        """Place the entry a watched level was registered for, once reached."""

        resolve = (
            resolve_long_entry_target_fill_price
            if watch.side is PositionSide.LONG
            else resolve_short_entry_target_fill_price
        )
        reached = resolve(
            trigger_price=exact_number(watch.trigger),
            open_price=exact_number(price),
            low_price=exact_number(price),
            high_price=exact_number(price),
        )
        if reached is None:
            return ()
        if self._now >= self._clock.close_of(self._clock.following(watch.closed_at)):
            # The candle that asked for it (the one after `closed_at`) has
            # ended: the level is withdrawn, as the venue order's deadline
            # would have been. Judged by the clock, not by the candles held --
            # the next close may not have been received yet.
            self._entry_watch.pop(symbol, None)
            return ()
        if context.order_book.has_pending(symbol, strategy_id=self.strategy_id):
            return ()
        del self._entry_watch[symbol]
        decision = _ENTRY_LONG if watch.side is PositionSide.LONG else _ENTRY_SHORT
        logger.info(
            "strategy %s: %s reached the watched %s entry level %g at %g; entering at market",
            self.strategy_id,
            symbol,
            watch.side.name.lower(),
            watch.trigger,
            price,
        )
        return self._submit(
            context,
            symbol=symbol,
            decision=decision,
            closed_at=watch.closed_at,
            side=OrderSide.BUY if watch.side is PositionSide.LONG else OrderSide.SELL,
            amount=watch.amount,
            logical_risk=StrategyRisk.INCREASE,
            tag=watch.tag,
            reference_price=price,
        )

    async def _entry_target(
        self,
        context: LiveContext,
        symbol: str,
        side: PositionSide,
        price: float,
        row: Mapping[str, Any],
        *,
        at: datetime | None = None,
    ) -> _EntryTarget | None:
        """Where this side wants in, and whether the market is already there.

        The callback answers a breakout trigger: a long wants in when the price
        rises to it. A backtest asks whether the candle reached it; here the
        same resolver is asked over a candle of one price, so a market that has
        already passed the trigger enters now and one that has not leaves a
        resting order at it -- at the venue, or watched by the engine.
        """

        answered = await (
            self._strategy.long_entry_target
            if side is PositionSide.LONG
            else self._strategy.short_entry_target
        )(
            EntryTargetContext(
                time=self._now if at is None else at,
                pair=symbol,
                market_price=price,
                candle_open=None,
            ),
            _tag(row),
        )
        target = EntryTarget.from_result(answered, default_tag=_tag(row))
        if target is None:
            return None
        resolve = (
            resolve_long_entry_target_fill_price
            if side is PositionSide.LONG
            else resolve_short_entry_target_fill_price
        )
        reached = resolve(
            trigger_price=exact_number(target.target_price),
            open_price=exact_number(price),
            low_price=exact_number(price),
            high_price=exact_number(price),
        )
        if reached is not None:
            return _EntryTarget(OrderType.MARKET, None, float(reached))
        return _EntryTarget(
            OrderType.STOP_MARKET, float(target.target_price), float(target.target_price)
        )

    async def _exit(
        self,
        context: LiveContext,
        symbol: str,
        row: Mapping[str, Any],
        position: Trade,
        price: float,
        closed_at: datetime,
        *,
        stages: tuple[str, ...],
        attempt: int = 0,
    ) -> tuple[OrderCommand, ...]:
        wanted, tag = await self._wants_out(symbol, row, position, price, stages=stages)
        if not wanted:
            return ()
        resolved = self._resolved(
            await self._strategy.get_exit_order(
                current_time=self._now,
                trade=position,
                price=price,
                side=position.side,
                retry_count=0,
                tag=tag,
            ),
            label=f"{symbol} exit order",
        )
        return self._place(
            context,
            symbol,
            _Working(
                closed_at=closed_at,
                decision=_EXIT,
                stop_key=None if attempt == 0 else f"retry{attempt}",
                side=(OrderSide.SELL if position.side is PositionSide.LONG else OrderSide.BUY),
                amount=position.current_amount,
                logical_risk=StrategyRisk.DECREASE,
                tag=tag,
                order=resolved,
                reference_price=price,
            ),
        )

    async def _wants_out(
        self,
        symbol: str,
        row: Mapping[str, Any],
        position: Trade,
        price: float,
        *,
        stages: tuple[str, ...],
    ) -> tuple[bool, str | None]:
        """The exit stages this driver runs, in the loop's own order, and the exit's tag.

        Which stages are asked depends on when this is being asked. A signal
        belongs to the candle that carried it, so it is read once that candle
        is decided. ``custom_exit`` answers about the position and the price in
        front of it, and is asked once a candle at the next bar's open. The reason it
        gives with ``(True, "reason")`` tags the exit order and is handed to
        ``get_exit_order``, as a backtest does with it; a signal exit has none.
        """

        if "signal" in stages and wants_signal_exit(
            exit_long=_flag(row, "exit_long"),
            exit_short=_flag(row, "exit_short"),
            side=position.side,
            exit_profit_only=self._strategy.exit_profit_only,
            unrealized_pnl=position.calculate_total_pnl(price),
        ):
            return True, None
        if "custom" not in stages:
            return False, None
        custom = await self._strategy.custom_exit(
            current_time=self._callback_now(),
            pair=symbol,
            trade=position,
            current_rate=price,
        )
        if isinstance(custom, tuple):
            wanted, tag = custom
            return bool(wanted), tag if wanted else None
        return bool(custom), None

    def _identity(
        self, symbol: str, decision: str, closed_at: datetime, stop_key: str | None = None
    ) -> str:
        """What one decision's first order is called. Every attempt is named from it."""

        base = decision_id(self.strategy_id, symbol, decision, closed_at)
        return (
            base
            if stop_key is None
            else compact_client_order_id("decision-variant", base, stop_key)
        )

    def _legacy_identity(
        self, symbol: str, decision: str, closed_at: datetime, stop_key: str | None = None
    ) -> str:
        """Reproduce the pre-compact id so a restored checkpoint stays owned."""

        base = _legacy_decision_id(self.strategy_id, symbol, decision, closed_at)
        return base if stop_key is None else f"{base}:{stop_key}"

    def _resolved(self, spec: OrderSpec, *, label: str) -> ResolvedOrder:
        """How this order reaches the market, read from the same rule as the backtest.

        What live adds is the part a candle has no clock for. A level becomes
        an order resting on the book for the patience the strategy asked for;
        when that runs out unfilled the order is placed again, up to the number
        of attempts it asked for; and when those run out the market is taken if
        that is what it said to do. A backtest reads the level and nothing
        else, which is the honest reading at its resolution.
        """

        policy = self._order_policy
        if policy is None:
            return resolve_order_spec(spec, label=label)
        if policy.order_type is OrderType.MARKET:
            return ResolvedOrder(
                limit_price=None,
                patience=timedelta(0),
                attempts=1,
                then_market=True,
            )
        if not math.isfinite(float(spec.price)) or spec.price <= 0:
            raise SpecValidationError(
                f"{label} cannot apply the configured LIMIT policy without a positive price"
            )
        return ResolvedOrder(
            limit_price=float(spec.price),
            patience=timedelta(seconds=policy.timeout_seconds),
            attempts=1,
            then_market=False,
        )

    def _next_attempt(
        self,
        context: LiveContext,
        working: _Working,
        symbol: str,
    ) -> tuple[_Attempt | None, bool]:
        """What this decision is owed next, and whether it is finished with.

        Stateless on purpose. Every attempt's id is derived from the decision's
        own, so the count survives anything that loses memory: a process that
        came back reads the same orders and reaches the same attempt.

        The two ``None`` answers are not the same and must not be conflated. An
        order that is still working is owed nothing *right now* and is not
        finished; one that filled, or that used up its attempts and its
        fallback, is finished and the candle moves on. Answering both with the
        same value once cost this decision its record the moment a withdrawal
        was requested and not yet confirmed.
        """

        order = working.order
        base = self._identity(symbol, working.decision, working.closed_at, working.stop_key)
        legacy_base = self._legacy_identity(
            symbol, working.decision, working.closed_at, working.stop_key
        )
        retries = self._retries_refusals(working.decision)
        if order.limit_price is None:
            placement = self._placement(context, base, legacy_base, retries=retries)
            if placement.latest is None:
                return _Attempt(identity=base, at_market=True, final=True), False
            if placement.retry is not None:
                return self._retried(placement, at_market=True, final=True)
            return None, placement.latest.status.is_terminal
        for index in range(order.attempts):
            identity = (
                base if index == 0 else compact_client_order_id("attempt", base, "limit", index)
            )
            legacy_identity = legacy_base if index == 0 else f"{legacy_base}:try{index}"
            final = index + 1 >= order.attempts and not order.then_market
            placement = self._placement(context, identity, legacy_identity, retries=retries)
            snapshot = placement.latest
            if snapshot is None:
                return _Attempt(identity=identity, at_market=False, final=final), False
            if placement.retry is not None:
                return self._retried(placement, at_market=False, final=final)
            if not snapshot.status.is_terminal:
                return None, False
            if snapshot.cumulative_filled_quantity:
                return None, True
        if not order.then_market:
            return None, True
        identity = compact_client_order_id("attempt", base, "market")
        placement = self._placement(context, identity, f"{legacy_base}:market", retries=retries)
        if placement.latest is None:
            return _Attempt(identity=identity, at_market=True, final=True), False
        if placement.retry is not None:
            return self._retried(placement, at_market=True, final=True)
        return None, placement.latest.status.is_terminal

    def _retries_refusals(self, decision: str) -> bool:
        """Whether a refusal of this decision's order is placed again rather than final.

        An entry's, because a refused entry took nothing and its signal still
        stands. Not an exit's or a stop's: those have their own paths for an
        order that did not go, and the position they protect is still there to
        ask again about. Not a ranking strategy's entries either: those are a
        choice made between instruments once a candle, and placing one again
        on its own would be a choice the ranking never made.
        """

        return decision in _ENTRIES and not self._ranks

    def _placement(
        self,
        context: LiveContext,
        identity: str,
        legacy_identity: str | None,
        *,
        retries: bool,
    ) -> _Placement:
        """Where the attempt named ``identity`` stands, following its refusals.

        A refused order is not this attempt's answer when ``retries``: the
        attempt is placed again, under a name derived from its own and the
        number of refusals so far. Derived rather than remembered, like every
        attempt's, so a restarted process walks the same chain off the order
        book and reaches the same next name -- and a venue that keeps the label
        of a refused order is never sent the same label twice.
        """

        book = context.order_book
        latest = book.get(identity) or (
            None if legacy_identity is None else book.get(legacy_identity)
        )
        refusals = 0
        while retries and latest is not None and latest.refused_on_submission:
            refusals += 1
            retry = compact_client_order_id("attempt", identity, "retry", refusals)
            following = book.get(retry)
            if following is None:
                wait = min(_REFUSAL_RETRY_FIRST * 2 ** (refusals - 1), _REFUSAL_RETRY_LONGEST)
                return _Placement(latest, retry=retry, due=latest.updated_at + wait)
            latest = following
        return _Placement(latest)

    def _retried(
        self, placement: _Placement, *, at_market: bool, final: bool
    ) -> tuple[_Attempt | None, bool]:
        """The retry a refused attempt is owed, once its wait is over.

        Before then the decision is finished *for now*, and is let go rather
        than held: the candle cursor brings it back when the wait is over
        (``_refused_entry``), asking the strategy again as a restarted process
        would. One path for both, so the in-process retry is the restart's.
        """

        assert placement.retry is not None and placement.due is not None
        if self._now < placement.due:
            return None, True
        return _Attempt(identity=placement.retry, at_market=at_market, final=final), False

    def _refused_entry(self, context: LiveContext, symbol: str, closed_at: datetime) -> str | None:
        """The refused entry order this candle is owed another try at now, if any.

        Every attempt an entry of this candle could have been placed under is
        looked at, in the order they are placed, and each one's refusals are
        followed to the last. Only the candle being decided is ever asked
        about: once the next one closes, a refusal belongs to a signal that has
        been replaced, and nothing asks about it again. A refusal the candle
        was already decided again for is passed over rather than answered, so
        it cannot stand in front of one on the other side that has not been.
        """

        book = context.order_book
        for decision in sorted(_ENTRIES):
            if not self._retries_refusals(decision):
                continue
            base = self._identity(symbol, decision, closed_at)
            attempts: list[tuple[str, str | None]] = [
                (base, self._legacy_identity(symbol, decision, closed_at))
            ]
            index = 1
            while (
                book.get(limit := compact_client_order_id("attempt", base, "limit", index))
                is not None
            ):
                attempts.append((limit, None))
                index += 1
            attempts.append((compact_client_order_id("attempt", base, "market"), None))
            for identity, legacy_identity in attempts:
                placement = self._placement(context, identity, legacy_identity, retries=True)
                if (
                    placement.latest is not None
                    and placement.due is not None
                    and placement.due <= self._now
                    and placement.latest.client_order_id not in self._reasked.get(symbol, ())
                ):
                    return placement.latest.client_order_id
        return None

    def _place(
        self,
        context: LiveContext,
        symbol: str,
        working: _Working,
    ) -> tuple[OrderCommand, ...]:
        """Place the attempt this decision is owed, and remember what is left.

        A decision that can only ever be placed once is not remembered: no
        later tick could do anything about it, and the candle cursor moves on
        as it always did. That is every strategy that did not ask for retries
        or a fallback, which is why this changes nothing for one.
        """

        attempt, finished = self._next_attempt(context, working, symbol)
        if attempt is None:
            if finished:
                self._working.pop(symbol, None)
            else:
                self._working[symbol] = working
            return ()
        if attempt.final:
            self._working.pop(symbol, None)
        else:
            self._working[symbol] = working
        return self._submit(
            context,
            symbol=symbol,
            decision=working.decision,
            closed_at=working.closed_at,
            side=working.side,
            amount=working.amount,
            logical_risk=working.logical_risk,
            tag=working.tag,
            order_type=OrderType.MARKET if attempt.at_market else OrderType.LIMIT,
            price=None if attempt.at_market else working.order.limit_price,
            timeout=None if attempt.at_market else working.order.patience,
            identity=attempt.identity,
            reference_price=working.reference_price,
        )

    def _submit(
        self,
        context: LiveContext,
        *,
        symbol: str,
        decision: str,
        closed_at: datetime,
        side: OrderSide,
        amount: float,
        logical_risk: StrategyRisk,
        reduce_only: bool = False,
        tag: str | None = None,
        order_type: OrderType = OrderType.MARKET,
        price: float | None = None,
        role: ExecutionOrderRole = ExecutionOrderRole.PRIMARY,
        stop_key: str | None = None,
        timeout: timedelta | None = None,
        rests: bool = False,
        identity: str | None = None,
        compact_key: str | None = None,
        reference_price: float | None = None,
    ) -> tuple[OrderCommand, ...]:
        """One order, unless this exact decision has already been asked for.

        The id carries the restart: it is derived from the strategy, the
        instrument, which decision this is and the candle that produced it -- so
        a process that comes back and re-reads the same closed candle computes
        the same id and finds it already registered.

        That only works while the coordinator still holds the order. It drops a
        terminal one after its policy's retired order TTL, which by default is
        minutes and would leave most of an hourly candle unprotected, so the run
        raises that TTL to cover this strategy's own timeframe. See
        :attr:`decision_retention`, which is what the runner reads to do it.

        A logical decrease is sized again here, at the venue submission seam.
        An earlier attempt may have waited while another managed fill reduced
        this strategy's position, so the quantity decided for that attempt is
        not authority for what the strategy still owns now.
        """

        if identity is None:
            client_order_id = self._identity(
                symbol,
                decision,
                closed_at,
                stop_key if compact_key is None else compact_key,
            )
            placement = self._placement(
                context,
                client_order_id,
                self._legacy_identity(symbol, decision, closed_at, stop_key),
                retries=self._retries_refusals(decision),
            )
            if placement.retry is not None:
                assert placement.latest is not None and placement.due is not None
                if self._now < placement.due:
                    return ()
                if timeout is not None:
                    # A retry is the order it replaces, placed late, and ends
                    # when that one would have. A breakout's patience is its
                    # candle: given a whole one again, it would rest into the
                    # next candle on a signal that candle has replaced.
                    timeout = placement.latest.deadline - self._now
                    if timeout <= timedelta(0):
                        return ()
                client_order_id = placement.retry
            elif placement.latest is not None:
                return ()
        else:
            # Named by `_next_attempt`, which has already followed its refusals.
            client_order_id = identity
            if context.order_book.get(client_order_id) is not None:
                return ()
        if logical_risk is StrategyRisk.DECREASE:
            position = context.ledger.position(symbol, self.strategy_id)
            if position is None:
                return ()
            # Never more than the strategy owns -- unless the difference is the
            # float residue `_protected_amount` already read as a whole lot.
            if not _is_float_residue_of(amount, position.current_amount):
                amount = min(amount, position.current_amount)
        if amount <= 0:
            return ()
        time_in_force = (
            self._order_policy.time_in_force
            if self._order_policy is not None
            and role is ExecutionOrderRole.PRIMARY
            and order_type is OrderType.LIMIT
            else None
        )
        return (
            SubmitOrder(
                OrderIntent(
                    client_order_id=client_order_id,
                    symbol=symbol,
                    side=side,
                    order_type=order_type,
                    amount=amount,
                    price=price,
                    logical_risk=logical_risk,
                    reduce_only=reduce_only,
                    role=role,
                    rests=rests,
                    timeout=timeout,
                    strategy_id=self.strategy_id,
                    tag=tag,
                    time_in_force=time_in_force,
                    sizing_leverage=int(self._sizing_leverage()),
                    entry_capital=(
                        EntryCapital(
                            account_capital=self._executor.current_capital,
                            account_unrealized_pnl=self._executor.account_unrealized_pnl,
                            weight=self._capital_weight,
                        )
                        if logical_risk is StrategyRisk.INCREASE
                        else None
                    ),
                    # Only an order with no price of its own needs one: a
                    # limit or trigger order is measured against that price.
                    reference_price=reference_price if price is None else None,
                )
            ),
        )

    async def _observed_position(self, context: LiveContext, symbol: str) -> Trade | None:
        """What this strategy holds, which is not what the account holds.

        Asked of the run's ledger rather than of the venue. A venue nets: it
        reports one position per symbol and will not say which strategy asked
        for which part of it, so a strategy reading it directly would read
        every other strategy's position as its own.
        """

        return context.ledger.position(symbol, self.strategy_id)


class _GridClock:
    """Candles on the UTC grid of their timeframe."""

    def __init__(self, step: timedelta) -> None:
        self.step = step

    def forming_close(self, now: datetime) -> datetime:
        """When the candle being written at ``now`` closes."""

        return _candle_start(now, self.step) + self.step

    def opening(self, closes_at: datetime) -> datetime:
        """When the candle closing at ``closes_at`` opened."""

        return closes_at - self.step

    def close_of(self, opened: datetime) -> datetime:
        return opened + self.step

    def following(self, opened: datetime) -> datetime:
        """When the candle after the one that opened at ``opened`` opens."""

        return opened + self.step


class _SessionClock:
    """Candles one per session of an exchange calendar, as session candles are built."""

    def __init__(self, calendar: TradingCalendar) -> None:
        self.calendar = calendar

    def forming_close(self, now: datetime) -> datetime:
        """When the session in progress at ``now`` closes, or the next one if none is."""

        closes_at = order_session(self.calendar, now).closes_at
        assert closes_at is not None  # a session calendar's sessions close
        return closes_at.astimezone(UTC)

    def opening(self, closes_at: datetime) -> datetime:
        local = closes_at.astimezone(self.calendar.timezone).date()
        bounds = session_bounds(self.calendar, local)
        if bounds is None:  # pragma: no cover - only a session's close is asked
            raise LiveConfigError(f"{closes_at.isoformat()} closes no session")
        return bounds.opens_at.astimezone(UTC)

    def close_of(self, opened: datetime) -> datetime:
        return session_close(self.calendar, opened)

    def following(self, opened: datetime) -> datetime:
        return next_open(self.calendar, self.close_of(opened)).astimezone(UTC)


#: The longest a session runs, and the longest from one session's close to the
#: next one's -- a holiday on either side of a weekend.
_LONGEST_SESSION = timedelta(hours=6, minutes=30)
_LONGEST_SESSION_GAP = timedelta(days=5)


def _candle_start(moment: datetime, step: timedelta) -> datetime:
    """When the candle containing this moment opened."""

    seconds = step.total_seconds()
    return datetime.fromtimestamp((moment.timestamp() // seconds) * seconds, tz=UTC)


def decision_id(strategy_id: str, symbol: str, decision: str, closed_at: datetime) -> str:
    """The client order id one logical decision always produces.

    Every part of it is something a restarted process still knows: it counts
    nothing and reads no clock, so the same closed candle yields the same id in
    the run that placed the order and in the one that comes back to find it.
    """

    return compact_client_order_id(
        "decision",
        strategy_id,
        symbol,
        decision,
        _as_utc(closed_at).isoformat(timespec="microseconds"),
    )


def _position_protection_key(position: Trade, level: float, amount: float) -> str:
    """Name one protective level with the durable position that owns it."""

    opening = next(
        (order for order in position.orders if order.position_effect is PositionEffect.OPEN),
        None,
    )
    return compact_client_order_id(
        "position-protection",
        position.id,
        _as_utc(position.entry_date).isoformat(timespec="microseconds"),
        position.side.name,
        None if opening is None else opening.order_id,
        None if opening is None else opening.client_order_id,
        f"{level:.10g}",
        f"{amount:.12g}",
    )


def _legacy_decision_id(strategy_id: str, symbol: str, decision: str, closed_at: datetime) -> str:
    return f"{strategy_id}:{_symbol_key(symbol)}:{decision}:{int(closed_at.timestamp())}"


def _symbol_key(symbol: str) -> str:
    """Spell an instrument for an id: a venue's separators are not id material."""

    return symbol.replace("/", "_").replace(":", "_")


def _flag(row: Mapping[str, Any], column: str) -> bool:
    try:
        value = row[column]
    except KeyError:
        return False
    return bool(value) and not pd.isna(value)


@dataclass(frozen=True, slots=True)
class _EntryTarget:
    """How this entry reaches the market, and at what price it is sized."""

    order_type: OrderType
    #: The level to rest at, or ``None`` when the market is already past it.
    trigger: float | None
    entry_price: float


def _grid_key(entry: GridEntry) -> str:
    """One ladder level's stable name: which level it is, and at what price.

    Both, because a strategy may move a level and a moved level is a different
    order -- and two levels may sit at the same price on opposite sides.
    """

    return f"{entry.level}:{entry.position_side.name[0]}:{entry.price:.10g}"


def _grid_level_plan(entry: GridEntry, leverage: float) -> dict[str, Any]:
    """The original level plan; fills and remaining size live in the order ledger."""

    return {
        **entry.to_dict(),
        "tag": _grid_key(entry),
        "planned_quantity": _entry_amount(entry.stake_amount, entry.price, leverage),
        "sizing_leverage": int(leverage),
        "attempt_client_ids": [],
    }


def _grid_entry_from_order(order: ExecutionOrderSnapshot | TradeOrder) -> GridEntry | None:
    tag = getattr(order, "tag", None)
    if not isinstance(tag, str):
        client_order_id = getattr(order, "client_order_id", "")
        if not isinstance(client_order_id, str) or ":g:" not in client_order_id:
            return None
        tag = client_order_id.rsplit(":g:", 1)[1]
    pieces = tag.split(":")
    if len(pieces) != 3 or pieces[1] not in {"L", "S"}:
        return None
    if order.price is None:
        return None
    try:
        level = int(pieces[0])
        price = float(pieces[2])
        # A resting order keeps the price it was asked for, so it must equal the
        # tag. A ledger fill records the price it filled at, which the venue
        # rounded to its tick; the tag still names the level it was placed for.
        # Accept that rounding, never a fill that landed somewhere else.
        actual = float(order.price)
        if isinstance(order, TradeOrder):
            if abs(actual - price) > price * _GRID_FILL_TICK_TOLERANCE:
                return None
        elif f"{actual:.10g}" != pieces[2]:
            return None
        stake = getattr(order, "stake_amount", None)
        if stake is None:
            leverage = float(getattr(order, "sizing_leverage", None) or 1)
            stake = float(order.amount) * price / leverage
        stake = float(stake)
    except (AttributeError, TypeError, ValueError, ZeroDivisionError):
        return None
    expected_sides = (
        {OrderSide.BUY, PositionSide.LONG}
        if pieces[1] == "L"
        else {OrderSide.SELL, PositionSide.SHORT}
    )
    if (
        level <= 0
        or getattr(order, "side", None) not in expected_sides
        or not all(math.isfinite(value) and value > 0 for value in (price, stake))
    ):
        return None
    return GridEntry(
        level=level,
        price=price,
        position_side=PositionSide.LONG if pieces[1] == "L" else PositionSide.SHORT,
        stake_amount=stake,
    )


def _grid_order_matches(order: ExecutionOrderSnapshot, entry: GridEntry) -> bool:
    side = OrderSide.BUY if entry.position_side is PositionSide.LONG else OrderSide.SELL
    return (
        order.price == entry.price and order.side is side and order.tag in {None, _grid_key(entry)}
    )


def _last_fill_price(position: Trade) -> float | None:
    """The price the position's latest fill took, which its initial callbacks are asked at."""

    for order in reversed(position.orders):
        price = getattr(order, "avg_price", None) or getattr(order, "price", None)
        if price:
            return float(price)
    return None


def _grid_fill(position: Trade) -> bool:
    """Whether the position's latest fill was a grid level."""

    for order in reversed(position.orders):
        client_order_id = str(getattr(order, "client_order_id", "") or "")
        if client_order_id:
            return is_compact_grid_order_id(client_order_id) or ":g:" in client_order_id
    return False


#: What a cut-short close waits on before it is asked again: any order of this
#: strategy on the instrument, or only one that is not resting on the book.
_AWAIT_ANY = "any"
_AWAIT_BLOCKING = "blocking"


def _leaves_the_position(commands: Sequence[OrderCommand]) -> bool:
    """Whether what has been asked for so far closes or resizes the position."""

    return any(
        isinstance(command, SubmitOrder)
        and command.intent.role is not ExecutionOrderRole.PROTECTIVE
        for command in commands
    )


def _declares_grid(strategy_type: type[IStrategy]) -> bool:
    """Whether this strategy has a ladder at all, rather than the empty default."""

    return strategy_type.grid_entries is not IStrategy.grid_entries


def _tag(row: Mapping[str, Any]) -> str | None:
    """The entry tag this row carries, when the strategy wrote one."""

    value = row.get("enter_tag")
    return value if isinstance(value, str) and value else None


#: How far a ledger amount may sit under a whole lot and still be that lot: the
#: residue a float sum leaves, never a quantity anyone decided.
_FLOAT_RESIDUE_ULPS = 4


def _is_float_residue_of(lot: float, held: float) -> bool:
    return (
        math.isfinite(lot)
        and math.isfinite(held)
        and lot >= held
        and lot - held <= _FLOAT_RESIDUE_ULPS * max(math.ulp(lot), math.ulp(held))
    )


def _shortfall_marker(wanted: str, amount: float) -> str:
    """The protection a recorded venue shortfall was found for: its level and quantity."""

    return f"{wanted}:{amount:.12g}"


def _drop_stale_shortfall(position: Trade, decision: str, wanted: str | None) -> bool:
    """Forget a venue shortfall recorded for a protection no longer wanted.

    The record is a finding about one level and one quantity. Once the position
    or the level has moved on, it describes an order nobody intends to place,
    and an alert read from it reports a failure that is not happening -- a
    restart on a newer release, which sizes the same lot differently, did
    exactly that. Dropped here, in the same save that records what is wanted
    now, so nothing reads the two out of step. The venue check records it again
    if the protection now wanted is short too.
    """

    key = f"live_venue_protection_shortfall:{decision}"
    recorded = position.get_custom_data(key)
    if recorded is None or recorded == wanted:
        return False
    position.set_custom_data(key, None)
    return True


def _protected_amount(market: Any, symbol: str, held: float) -> float:
    """How much of ``held`` a venue protective order covers, at the venue's step.

    Floored, because a stop that is not reduce-only must never be larger than
    the position -- its trigger would open the other side. But a ledger a float
    hair under a whole lot is that lot: a live ledger held 0.0009999999999999992,
    floored to no lot at all, and its stop was sized 0. So when flooring loses
    a step that lies within float residue above ``held``, that step is covered.
    A real remainder (0.0069 of a 0.001 step) still floors to 0.006.
    """

    floored = float(market.round_amount_down(symbol, held))
    if floored < held:
        # Probe adjacent floats in order, stopping at the first normal lot.
        # A relative uplift grows with the holding and can skip several lots.
        probe = held
        for _ in range(_FLOAT_RESIDUE_ULPS):
            probe = math.nextafter(probe, math.inf)
            lifted = float(market.round_amount_down(symbol, probe))
            if lifted > floored:
                return lifted if _is_float_residue_of(lifted, held) else floored
    return floored


def _venue_take_profit_quantity(
    market: Any, symbol: str, position: Trade, request: TakeProfitRequest, account_net: float
) -> float:
    """The quantity a venue take-profit is placed for, as the venue will receive it.

    One answer for the order and for its notification marker, so the order the
    coordinator records, what decrease admission reserves against it, and what
    the notice expects are all the quantity actually sent: half of 0.013 is
    0.0065, which the venue's 0.001 step makes 0.006. A remainder too small to
    close on its own is taken too (`decrease_sizing`).

    Never more than the account holds on the side it closes (`account_net`,
    every owner's signed sum). The order is reduce-only, and reduce-only is
    account-net wire semantics: on a one-way account where another owner --
    an opposing strategy, or the operator's own holding -- leans the other way,
    the strategy's full quantity is more than the venue can reduce, and venues
    disagree on what they do with that (Binance may reject it, Bybit trims or
    cancels it). What is left stays the strategy's: its venue stop covers it and
    its exits close it, and neither is reduce-only.
    """

    held = position.current_amount
    amount = _take_profit_amount(request, held)
    if request.order_type is OrderType.LIMIT:
        start = position.get_custom_data("live_limit_target_start", len(position.orders))
        filled = 0.0
        for order in position.orders[start:]:
            if order.order_type is OrderType.LIMIT and order.tag == _VENUE_TAKE_PROFIT:
                filled = quantity_difference(filled, -order.amount)
        # Restore the quantity that this target already closed, then subtract
        # those fills from its share. A cancelled order keeps its filled share.
        target_size = _take_profit_amount(request, quantity_difference(held, -filled))
        amount = max(0.0, quantity_difference(target_size, filled))
    wanted = (
        swept_amount(market, symbol, held=held, amount=amount, price=request.price)
        if amount
        else 0.0
    )
    closing = account_net if position.side is PositionSide.LONG else -account_net
    return _protected_amount(market, symbol, min(wanted, max(0.0, closing)))


def _take_profit_amount(request: TakeProfitRequest, held: float) -> float:
    """How much of the position this target takes, whole or part.

    A percent below one and an amount below what is held are both partial: the
    position survives, smaller, and the next tick asks about the level after
    this one. Anything else takes the position out.
    """

    if request.percent is not None and request.percent < 1.0:
        return held * request.percent
    if request.amount is not None and request.amount < held:
        return request.amount
    return held


def _sl_tp_context(
    position: Trade,
    callback: str,
) -> tuple[StopLossTakeProfitContext, str | None]:
    """Map the latest durable fill to the callback context it created.

    The marker is stored on the trade, so a restart does not turn an already
    handled fill back into an initial entry or adjustment. Quantity is part of
    the token because one venue order may produce multiple cumulative fills
    under the same client id and timestamp.

    The opening fill is the initial entry until a callback has handled it,
    whatever fill came after it. One entry order a venue reports as two fills
    is recorded as OPEN then ADD, and both can land before the first look: on
    2026-11-15 a grid entry filled 10 ms apart that way and, the latest fill
    being the ADD, the strategy was never told of its entry.
    """

    if not position.orders:
        return StopLossTakeProfitContext.UPDATE, None
    latest = position.orders[-1]
    token = "|".join(
        (
            latest.client_order_id,
            latest.timestamp.isoformat(),
            latest.position_effect.value,
            f"{position.current_amount:.17g}",
        )
    )
    handled = position.get_custom_data(f"{callback}_fill_lifecycle")
    if handled == token:
        return StopLossTakeProfitContext.UPDATE, None
    if handled is None and any(
        order.position_effect is PositionEffect.OPEN for order in position.orders
    ):
        return StopLossTakeProfitContext.INITIAL_ENTRY, token
    if latest.position_effect is PositionEffect.OPEN:
        return StopLossTakeProfitContext.INITIAL_ENTRY, token
    if latest.position_effect in {PositionEffect.ADD, PositionEffect.REDUCE}:
        return StopLossTakeProfitContext.POSITION_ADJUSTMENT, token
    return StopLossTakeProfitContext.UPDATE, token


def _entry_amount(stake: object, price: float, leverage: float) -> float | None:
    """The quantity a stake buys, sized the way the backtest's executor sizes it.

    Contract multiplier is one here. A live instrument registry is not part of
    this contract yet, and inventing a multiplier per venue would size every
    order on a guess.
    """

    # ``numbers.Real`` rather than ``(int, float)``: a stake computed off a
    # frame column is a numpy scalar, and only ``float64`` happens to subclass
    # float. Dropping an ``int64`` stake silently is how a strategy that sizes
    # from its own indicators trades nothing and is told nothing.
    if stake is None or type(stake) is bool or not isinstance(stake, numbers.Real):
        return None
    stake = float(stake)
    # ``not (stake > 0)`` rather than ``stake <= 0`` so a NaN declines here
    # instead of reaching the order intent, which would raise mid-tick.
    if not (stake > 0) or not math.isfinite(stake) or price <= 0:
        return None
    amount = (stake / price) * leverage
    return amount if amount > 0 and math.isfinite(amount) else None


def _below_exchange_minimum(market: IExchange, symbol: str, amount: float, price: float) -> bool:
    """Whether an adjustment this small cannot reach the venue as a real order.

    A resize a strategy asks for is a plan, not yet a legal order -- the venue
    still gets the last word on whether an amount is tradable at all. Placing
    it anyway either gets rejected outright or, worse, rounds to a size the
    strategy never asked for. Declared to a nonexistent minimum answers
    ``None`` here, and ``None`` never rules an amount out.
    """

    try:
        amount = float(market.round_amount(symbol, amount))
    except Exception:
        # Keep the existing raw-amount check when the venue cannot quantize.
        pass
    if amount <= 0:
        return True
    min_quantity = market.get_min_order_quantity(symbol)
    if min_quantity is not None and amount < min_quantity:
        return True
    min_notional = market.get_min_notional_value(symbol)
    if min_notional is not None and amount * price < min_notional:
        return True
    return False


def _as_utc(value: Any) -> datetime:
    stamp = pd.Timestamp(value)
    stamp = stamp.tz_localize(UTC) if stamp.tz is None else stamp.tz_convert(UTC)
    return stamp.to_pydatetime()


__all__ = ["CANDLE_CLOSE_GRACE", "DECREASE_RETRIES", "LiveStrategyDriver", "decision_id"]

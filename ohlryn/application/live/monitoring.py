"""Runner-held account and market facts for the read-only monitor."""

from __future__ import annotations

import asyncio
import logging
import math
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, cast

from ohlryn.application.live.observation import Availability, AvailabilityReason, ObservationValue
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.data import Candle, CandleFrame
from ohlryn.live import AccountBalance, AccountCashFlow

logger = logging.getLogger("ohlryn.live")

_CANDLE_LIMIT = 500


@dataclass(frozen=True, slots=True)
class StrategyMarketState:
    strategy_id: str
    primary_timeframe: str
    capital_weight: float
    candles: tuple[CandleFrame, ...]
    universe_snapshot_identity: str | None = None


@dataclass(frozen=True, slots=True)
class MonitorCandle:
    open_time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True, slots=True)
class InstrumentMonitorObservation:
    instrument_id: str
    #: Held pairs use a live quote; flat candidates use their last closed candle.
    current_price: ObservationValue[float]
    candles: tuple[MonitorCandle, ...]
    #: Decimal places this venue's price tick allows for this instrument, or
    #: `None` when the venue has not said. A fact about the instrument rather
    #: than a preference of whoever draws it -- which is why it is observed
    #: beside the price it applies to instead of chosen at the screen. The run
    #: does not guess one: not knowing the tick and knowing it is two places
    #: are different answers, and a consumer that cannot tell them apart will
    #: round a price it was never told how to round.
    price_precision: int | None = None


@dataclass(frozen=True, slots=True)
class StrategyMonitorObservation:
    strategy_id: str
    primary_timeframe: str
    capital_weight: float
    universe_snapshot_identity: str | None
    instruments: tuple[InstrumentMonitorObservation, ...]


@dataclass(frozen=True, slots=True)
class AccountMonitorObservation:
    currency: str
    baseline_at: datetime
    baseline_equity: float
    total_equity: float
    wallet_balance: float
    free: float
    used: float
    unrealized_pnl: float


@dataclass(frozen=True, slots=True)
class AccountCashFlowObservation:
    event_id: str
    kind: str
    amount: float
    asset: str
    event_time: datetime


@dataclass(frozen=True, slots=True)
class AccountCashFlowHistory:
    observed_from: datetime
    observed_to: datetime
    flows: tuple[AccountCashFlowObservation, ...]


@dataclass(frozen=True, slots=True)
class RuntimeMonitorSnapshot:
    captured_at: datetime
    account: ObservationValue[AccountMonitorObservation]
    cash_flows: ObservationValue[AccountCashFlowHistory]
    strategies: ObservationValue[tuple[StrategyMonitorObservation, ...]]


class _MonitorMarket(Protocol):
    balance_currency: str

    async def get_balance(self, *, retry_rate_limit: bool = True) -> dict[str, AccountBalance]: ...

    async def get_current_price(self, symbol: str) -> float: ...

    def get_price_precision(self, symbol: str) -> int | None: ...

    async def get_account_cash_flows(
        self, start_date: datetime, end_date: datetime
    ) -> list[AccountCashFlow]: ...


class MonitorStrategy(Protocol):
    strategy_id: str

    def monitor_market_state(self) -> StrategyMarketState: ...


class RuntimeMonitorSource(Protocol):
    """Whatever can answer for one run's account and market state."""

    async def read(self) -> ObservationValue[RuntimeMonitorSnapshot]: ...


def not_recorded() -> ObservationValue[RuntimeMonitorSnapshot]:
    """The answer before a run has captured anything, stated in one place.

    Every source has to be able to give it: a transport is attached before the
    run acquires a venue, and what it is asked then is a real question with a
    real answer that is not "nothing is there".
    """

    return ObservationValue(Availability.UNKNOWN, None, AvailabilityReason.OBSERVATION_NOT_RECORDED)


class RuntimeMonitorRecorder:
    """Hold the public account and market view one tick observed.

    Held rather than written. This existed to carry values across a process
    boundary that is no longer there -- the run and the transport that answers
    for it are one process now -- and the file in between cost the trading loop
    a serialise, an fsync and a rename every tick, then cost it a parse again
    when the same loop read back what it had just written.

    The account baseline is the one value that has to outlive the process, and
    it lives in the ledger instead. Everything else here is re-observed each
    tick and has no meaning older than the tick that produced it.
    """

    def __init__(
        self,
        store: SqliteTradeStore,
        *,
        account_interval: timedelta = timedelta(minutes=1),
        cash_flow_interval: timedelta = timedelta(hours=1),
        cash_flow_window: timedelta = timedelta(days=30),
    ) -> None:
        if min(account_interval, cash_flow_interval, cash_flow_window) <= timedelta(0):
            raise ValueError("monitor observation intervals must be positive")
        self._store = store
        self._snapshot: RuntimeMonitorSnapshot | None = None
        self._account_interval = account_interval
        self._account_at: datetime | None = None
        self._account_value: ObservationValue[AccountMonitorObservation] | None = None
        self._cash_flow_interval = cash_flow_interval
        self._cash_flow_window = cash_flow_window
        self._cash_flow_at: datetime | None = None
        self._cash_flow_value: ObservationValue[AccountCashFlowHistory] | None = None
        # The last conversion per (strategy, instrument), with the candles it
        # was made from. See _MonitorCandles.
        self._candles = _MonitorCandles()

    def observe_account_every(self, interval: timedelta) -> None:
        """Set how often the balance is read for the screen.

        A healthy order stream is how the run learns its fills, so the balance
        the screen shows need not be asked for every minute beside it; the run
        passes the stream's safety-net cadence then, and the minute otherwise.
        """

        if interval <= timedelta(0):
            raise ValueError("monitor observation intervals must be positive")
        self._account_interval = interval

    async def read(self) -> ObservationValue[RuntimeMonitorSnapshot]:
        """What the last completed capture saw, for a reader beside the run.

        ``None`` until the first one finishes, which is what a transport
        attached before the run has to be able to report rather than assume
        away. The snapshot is replaced whole, so a reader part-way through
        serialising one keeps the answer it started from.
        """

        snapshot = self._snapshot
        if snapshot is None:
            return not_recorded()
        return ObservationValue(Availability.AVAILABLE, snapshot)

    async def capture(
        self,
        *,
        at: datetime,
        market: _MonitorMarket,
        strategies: Sequence[MonitorStrategy],
        live_symbols: Sequence[str] | None = None,
    ) -> None:
        """Quote held pairs; show the last closed candle for flat candidates."""

        states = tuple(strategy.monitor_market_state() for strategy in strategies)
        symbols = tuple(
            sorted({frame.instrument_id for state in states for frame in state.candles})
        )
        held = None if live_symbols is None else set(live_symbols)
        quoted_symbols = symbols if held is None else tuple(s for s in symbols if s in held)
        captured_at = _utc(at)
        account_result, cash_flow_result, *price_results = await asyncio.gather(
            self._observe_account(captured_at, market),
            self._observe_cash_flows(captured_at, market),
            *(market.get_current_price(symbol) for symbol in quoted_symbols),
            return_exceptions=True,
        )
        prices = cast(
            dict[str, float | BaseException],
            dict(zip(quoted_symbols, price_results, strict=True)),
        )
        # Read here, not awaited: the connectors answer this out of the
        # instrument catalogue they already hold, so it costs no venue call.
        # A venue that has not loaded one says `None` rather than raising, and
        # a venue that raises anyway loses its tick size, not its whole market
        # snapshot -- the price is the part of this a screen cannot do without.
        precisions: dict[str, int | None] = {}
        for symbol in symbols:
            try:
                precisions[symbol] = _precision(market.get_price_precision(symbol))
            except Exception:  # noqa: BLE001 - a venue's own failure is "unknown", not a lost tick
                precisions[symbol] = None
        account: ObservationValue[AccountMonitorObservation]
        if isinstance(account_result, BaseException):  # pragma: no cover - method catches
            account = ObservationValue(
                Availability.UNKNOWN,
                None,
                AvailabilityReason.ACCOUNT_OBSERVATION_FAILED,
            )
        else:
            account = cast(ObservationValue[AccountMonitorObservation], account_result)
        cash_flows = cast(ObservationValue[AccountCashFlowHistory], cash_flow_result)
        strategy_values = tuple(
            _strategy(state, prices, precisions, self._candles) for state in states
        )
        self._candles.retain_seen()
        snapshot = RuntimeMonitorSnapshot(
            captured_at=captured_at,
            account=account,
            cash_flows=cash_flows,
            strategies=ObservationValue(Availability.AVAILABLE, strategy_values),
        )
        # Rebound rather than mutated, so a request being answered from the
        # previous snapshot finishes against a whole one.
        self._snapshot = snapshot

    async def _observe_account(
        self,
        at: datetime,
        market: _MonitorMarket,
    ) -> ObservationValue[AccountMonitorObservation]:
        if (
            self._account_at is not None
            and self._account_value is not None
            and at - self._account_at < self._account_interval
        ):
            return self._account_value
        try:
            # Without the transport's rate-limit retry, for the reason the
            # account audit is: this runs on the loop a tick runs on, and a
            # retry there is a sleep the trading loop pays for. A reading this
            # misses is one interval late, never a tick late -- the interval
            # advances below whether the read answered or not.
            balances = await market.get_balance(retry_rate_limit=False)
        except Exception:
            # Said out loud. "Unknown" is a truthful answer for the panel and a
            # silent one for an operator: a venue too busy for one minute and a
            # connector that cannot be called at all both render as a capital
            # figure that never fills in, and only the log tells them apart.
            logger.warning("could not read the account balance for this capture", exc_info=True)
            value: ObservationValue[AccountMonitorObservation] = ObservationValue(
                Availability.UNKNOWN,
                None,
                AvailabilityReason.ACCOUNT_OBSERVATION_FAILED,
            )
        else:
            balance = balances.get(market.balance_currency)
            try:
                basis = await self._account_basis(at, balance, market.balance_currency)
            except (OSError, sqlite3.DatabaseError, ValueError, TypeError, KeyError):
                # A baseline the ledger cannot answer for is not a zero and not
                # today's equity. Saying so keeps a published return curve from
                # restarting itself against a point nobody certified.
                value = ObservationValue(
                    Availability.UNKNOWN,
                    None,
                    AvailabilityReason.ACCOUNT_BASELINE_UNAVAILABLE,
                )
            else:
                value = _account(balances, market.balance_currency, basis=basis)
        self._account_at = at
        self._account_value = value
        return value

    async def _account_basis(
        self, at: datetime, balance: AccountBalance | None, currency: str
    ) -> dict[str, Any] | None:
        """The stored starting point, certifying this balance if there is none.

        Re-read rather than cached for the length of the run. An operator can
        import certified evidence while the run is up, and that replaces this
        same row -- a value held from start-up would leave this surface showing
        the pre-import baseline while the capital projection showed the new one,
        and the two would disagree until the next restart. This runs once per
        account interval, not once per tick, so the read costs nothing worth
        holding a stale answer for.
        """

        basis = await self._store.account_baseline()
        if basis is None and balance is not None:
            basis = await self._store.establish_account_baseline(
                at=at, equity=float(balance.total_equity), currency=currency
            )
        return basis

    async def _observe_cash_flows(
        self,
        at: datetime,
        market: _MonitorMarket,
    ) -> ObservationValue[AccountCashFlowHistory]:
        if (
            self._cash_flow_at is not None
            and self._cash_flow_value is not None
            and at - self._cash_flow_at < self._cash_flow_interval
        ):
            return self._cash_flow_value
        start = at - self._cash_flow_window
        method = getattr(market, "get_account_cash_flows", None)
        if not callable(method):
            value: ObservationValue[AccountCashFlowHistory] = ObservationValue(
                Availability.UNAVAILABLE,
                None,
                AvailabilityReason.ACCOUNT_LEDGER_UNSUPPORTED,
            )
        else:
            try:
                rows = await method(start, at)
            except Exception as exc:
                from ohlryn.live import UnsupportedOperation

                value = ObservationValue(
                    Availability.UNAVAILABLE
                    if isinstance(exc, UnsupportedOperation)
                    else Availability.UNKNOWN,
                    None,
                    AvailabilityReason.ACCOUNT_LEDGER_UNSUPPORTED
                    if isinstance(exc, UnsupportedOperation)
                    else AvailabilityReason.ACCOUNT_OBSERVATION_FAILED,
                )
            else:
                value = ObservationValue(
                    Availability.AVAILABLE,
                    AccountCashFlowHistory(
                        observed_from=start,
                        observed_to=at,
                        flows=tuple(
                            AccountCashFlowObservation(
                                event_id=row.event_id,
                                kind=row.kind.value,
                                amount=_finite(row.amount),
                                asset=row.asset,
                                event_time=_utc(row.event_time),
                            )
                            for row in sorted(rows, key=lambda item: item.event_time, reverse=True)
                        ),
                    ),
                )
        self._cash_flow_at = at
        self._cash_flow_value = value
        return value


def _account(
    result: dict[str, AccountBalance],
    currency: str,
    *,
    basis: dict[str, Any] | None,
) -> ObservationValue[AccountMonitorObservation]:
    balance = result.get(currency)
    if balance is None:
        return ObservationValue(
            Availability.UNAVAILABLE,
            None,
            AvailabilityReason.ARTIFACT_NOT_RECORDED,
        )
    if basis is None:  # pragma: no cover - certified above from this same balance
        raise ValueError("account baseline must exist after a successful balance observation")
    return ObservationValue(
        Availability.AVAILABLE,
        AccountMonitorObservation(
            currency=currency,
            baseline_at=_instant(basis["effective_at"]),
            baseline_equity=_finite(basis["amount"]),
            total_equity=float(balance.total_equity),
            wallet_balance=float(balance.total),
            free=float(balance.free),
            used=float(balance.used),
            unrealized_pnl=float(balance.unrealized_pnl),
        ),
    )


class _MonitorCandles:
    """Convert an instrument's candles again only when they are different candles.

    A daily strategy over a few hundred instruments used to convert 500
    candles each on every capture -- every few seconds, for candles that
    change once a day. The provider hands out new frames over the same
    candle objects, and a candle is immutable, so the same objects are the
    same values. A candle the venue rewrote arrives as a new object, which is
    what makes it a miss even under an unchanged open time.
    """

    def __init__(self) -> None:
        self._held: dict[tuple[str, str], tuple[tuple[Candle, ...], tuple[MonitorCandle, ...]]] = {}
        self._seen: set[tuple[str, str]] = set()

    def convert(
        self, strategy_id: str, instrument_id: str, rows: tuple[Candle, ...]
    ) -> tuple[MonitorCandle, ...]:
        key = (strategy_id, instrument_id)
        self._seen.add(key)
        held = self._held.get(key)
        if (
            held is not None
            and len(held[0]) == len(rows)
            and all(a is b for a, b in zip(held[0], rows, strict=True))
        ):
            return held[1]
        converted = tuple(
            MonitorCandle(
                open_time=candle.open_time,
                open=float(candle.open),
                high=float(candle.high),
                low=float(candle.low),
                close=float(candle.close),
                volume=float(candle.volume),
            )
            for candle in rows
        )
        self._held[key] = (rows, converted)
        return converted

    def retain_seen(self) -> None:
        """Drop instruments the last capture did not show, so a rotated-out one is not kept."""

        self._held = {key: value for key, value in self._held.items() if key in self._seen}
        self._seen = set()


def _strategy(
    state: StrategyMarketState,
    prices: Mapping[str, float | BaseException],
    precisions: Mapping[str, int | None],
    candles: _MonitorCandles,
) -> StrategyMonitorObservation:
    instruments = []
    for frame in state.candles:
        rows = cast(tuple[Candle, ...], frame.candles)[-_CANDLE_LIMIT:]
        if frame.instrument_id not in prices:
            current = (
                ObservationValue(Availability.AVAILABLE, _finite(float(rows[-1].close)))
                if rows
                else ObservationValue(
                    Availability.UNKNOWN,
                    None,
                    AvailabilityReason.OBSERVATION_NOT_RECORDED,
                )
            )
        else:
            price = prices[frame.instrument_id]
            current = (
                ObservationValue(
                    Availability.UNKNOWN,
                    None,
                    AvailabilityReason.MARKET_OBSERVATION_FAILED,
                )
                if isinstance(price, BaseException)
                else ObservationValue(Availability.AVAILABLE, _finite(price))
            )
        instruments.append(
            InstrumentMonitorObservation(
                instrument_id=frame.instrument_id,
                current_price=current,
                price_precision=precisions.get(frame.instrument_id),
                candles=candles.convert(state.strategy_id, frame.instrument_id, rows),
            )
        )
    return StrategyMonitorObservation(
        strategy_id=state.strategy_id,
        primary_timeframe=state.primary_timeframe,
        capital_weight=_finite(state.capital_weight),
        universe_snapshot_identity=state.universe_snapshot_identity,
        instruments=tuple(instruments),
    )


def _text(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("monitor text must be non-empty")
    return value


def _finite(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("monitor number must be numeric")
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError("monitor number must be finite")
    return parsed


def _precision(value: object) -> int | None:
    """A venue's decimal places, or `None` -- never something in between.

    A float, a bool or a negative count is a venue whose answer this cannot
    read, and the honest reading of that is that it did not say.
    """

    if value is None or isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _instant(value: object) -> datetime:
    parsed = datetime.fromisoformat(_text(value).replace("Z", "+00:00"))
    return _utc(parsed)


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("monitor timestamp must be timezone-aware")
    return value.astimezone(UTC)


__all__ = [
    "AccountMonitorObservation",
    "AccountCashFlowHistory",
    "AccountCashFlowObservation",
    "InstrumentMonitorObservation",
    "MonitorStrategy",
    "MonitorCandle",
    "RuntimeMonitorRecorder",
    "RuntimeMonitorSnapshot",
    "RuntimeMonitorSource",
    "StrategyMarketState",
    "StrategyMonitorObservation",
    "not_recorded",
]

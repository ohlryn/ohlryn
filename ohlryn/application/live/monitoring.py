"""Runner-published account and market facts for the read-only monitor."""

from __future__ import annotations

import asyncio
import json
import math
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol, cast
from uuid import uuid4

from ohlryn.application.live.observation import Availability, AvailabilityReason, ObservationValue
from ohlryn.data import Candle, CandleFrame
from ohlryn.live import AccountBalance, AccountCashFlow

MONITOR_FILE = "monitor.json"
MONITOR_VERSION = 1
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
    current_price: ObservationValue[float]
    candles: tuple[MonitorCandle, ...]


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

    async def get_balance(self) -> dict[str, AccountBalance]: ...

    async def get_current_price(self, symbol: str) -> float: ...

    async def get_account_cash_flows(
        self, start_date: datetime, end_date: datetime
    ) -> list[AccountCashFlow]: ...


class MonitorStrategy(Protocol):
    strategy_id: str

    def monitor_market_state(self) -> StrategyMarketState: ...


class RuntimeMonitorRecorder:
    """Select public fields and replace one complete artifact after a tick."""

    def __init__(
        self,
        runtime: Path,
        *,
        account_interval: timedelta = timedelta(minutes=1),
        cash_flow_interval: timedelta = timedelta(hours=1),
        cash_flow_window: timedelta = timedelta(days=30),
    ) -> None:
        if min(account_interval, cash_flow_interval, cash_flow_window) <= timedelta(0):
            raise ValueError("monitor observation intervals must be positive")
        self._path = Path(runtime) / MONITOR_FILE
        self._account_interval = account_interval
        self._account_at: datetime | None = None
        self._account_value: ObservationValue[AccountMonitorObservation] | None = None
        self._baseline_at, self._baseline_equity = _existing_baseline(self._path)
        self._cash_flow_interval = cash_flow_interval
        self._cash_flow_window = cash_flow_window
        self._cash_flow_at: datetime | None = None
        self._cash_flow_value: ObservationValue[AccountCashFlowHistory] | None = None

    async def capture(
        self,
        *,
        at: datetime,
        market: _MonitorMarket,
        strategies: Sequence[MonitorStrategy],
    ) -> None:
        states = tuple(strategy.monitor_market_state() for strategy in strategies)
        symbols = tuple(
            sorted({frame.instrument_id for state in states for frame in state.candles})
        )
        captured_at = _utc(at)
        account_result, cash_flow_result, *price_results = await asyncio.gather(
            self._observe_account(captured_at, market),
            self._observe_cash_flows(captured_at, market),
            *(market.get_current_price(symbol) for symbol in symbols),
            return_exceptions=True,
        )
        prices = cast(
            dict[str, float | BaseException],
            dict(zip(symbols, price_results, strict=True)),
        )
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
        strategy_values = tuple(_strategy(state, prices) for state in states)
        snapshot = RuntimeMonitorSnapshot(
            captured_at=captured_at,
            account=account,
            cash_flows=cash_flows,
            strategies=ObservationValue(Availability.AVAILABLE, strategy_values),
        )
        await asyncio.to_thread(_write, self._path, _encode(snapshot))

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
            balances = await market.get_balance()
        except Exception:
            value: ObservationValue[AccountMonitorObservation] = ObservationValue(
                Availability.UNKNOWN,
                None,
                AvailabilityReason.ACCOUNT_OBSERVATION_FAILED,
            )
        else:
            balance = balances.get(market.balance_currency)
            if balance is not None and self._baseline_at is None:
                self._baseline_at = at
                self._baseline_equity = float(balance.total_equity)
            value = _account(
                balances,
                market.balance_currency,
                baseline_at=self._baseline_at,
                baseline_equity=self._baseline_equity,
            )
        self._account_at = at
        self._account_value = value
        return value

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


class RuntimeMonitorReader:
    def __init__(self, runtime: Path) -> None:
        self._path = Path(runtime) / MONITOR_FILE

    async def read(self) -> ObservationValue[RuntimeMonitorSnapshot]:
        try:
            snapshot = await asyncio.to_thread(_read, self._path)
        except FileNotFoundError:
            return ObservationValue(
                Availability.UNAVAILABLE,
                None,
                AvailabilityReason.ARTIFACT_NOT_RECORDED,
            )
        except _UnsupportedMonitor:
            return ObservationValue(
                Availability.UNKNOWN,
                None,
                AvailabilityReason.ARTIFACT_UNSUPPORTED,
            )
        except (OSError, UnicodeError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            return ObservationValue(
                Availability.UNKNOWN,
                None,
                AvailabilityReason.ARTIFACT_CORRUPT,
            )
        return ObservationValue(Availability.AVAILABLE, snapshot)


class _UnsupportedMonitor(ValueError):
    pass


def _account(
    result: dict[str, AccountBalance],
    currency: str,
    *,
    baseline_at: datetime | None,
    baseline_equity: float | None,
) -> ObservationValue[AccountMonitorObservation]:
    balance = result.get(currency)
    if balance is None:
        return ObservationValue(
            Availability.UNAVAILABLE,
            None,
            AvailabilityReason.ARTIFACT_NOT_RECORDED,
        )
    if baseline_at is None or baseline_equity is None:  # pragma: no cover - set above
        raise ValueError("account baseline must exist after a successful balance observation")
    return ObservationValue(
        Availability.AVAILABLE,
        AccountMonitorObservation(
            currency=currency,
            baseline_at=baseline_at,
            baseline_equity=baseline_equity,
            total_equity=float(balance.total_equity),
            wallet_balance=float(balance.total),
            free=float(balance.free),
            used=float(balance.used),
            unrealized_pnl=float(balance.unrealized_pnl),
        ),
    )


def _strategy(
    state: StrategyMarketState,
    prices: Mapping[str, float | BaseException],
) -> StrategyMonitorObservation:
    instruments = []
    for frame in state.candles:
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
        rows = cast(tuple[Candle, ...], frame.candles)[-_CANDLE_LIMIT:]
        instruments.append(
            InstrumentMonitorObservation(
                instrument_id=frame.instrument_id,
                current_price=current,
                candles=tuple(
                    MonitorCandle(
                        open_time=candle.open_time,
                        open=float(candle.open),
                        high=float(candle.high),
                        low=float(candle.low),
                        close=float(candle.close),
                        volume=float(candle.volume),
                    )
                    for candle in rows
                ),
            )
        )
    return StrategyMonitorObservation(
        strategy_id=state.strategy_id,
        primary_timeframe=state.primary_timeframe,
        capital_weight=_finite(state.capital_weight),
        universe_snapshot_identity=state.universe_snapshot_identity,
        instruments=tuple(instruments),
    )


def _write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True, separators=(",", ":"), allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _encode(snapshot: RuntimeMonitorSnapshot) -> dict[str, Any]:
    return {
        "version": MONITOR_VERSION,
        "captured_at": snapshot.captured_at.isoformat(),
        "account": _encode_observation(snapshot.account, _encode_account),
        "cash_flows": _encode_observation(snapshot.cash_flows, _encode_cash_flows),
        "strategies": _encode_observation(
            snapshot.strategies,
            lambda strategies: [
                {
                    "strategy_id": strategy.strategy_id,
                    "primary_timeframe": strategy.primary_timeframe,
                    "capital_weight": strategy.capital_weight,
                    "universe_snapshot_identity": strategy.universe_snapshot_identity,
                    "instruments": [
                        {
                            "instrument_id": instrument.instrument_id,
                            "current_price": _encode_observation(instrument.current_price, float),
                            "candles": [
                                {
                                    "open_time": candle.open_time.isoformat(),
                                    "open": candle.open,
                                    "high": candle.high,
                                    "low": candle.low,
                                    "close": candle.close,
                                    "volume": candle.volume,
                                }
                                for candle in instrument.candles
                            ],
                        }
                        for instrument in strategy.instruments
                    ],
                }
                for strategy in strategies
            ],
        ),
    }


def _encode_account(value: AccountMonitorObservation) -> dict[str, Any]:
    return {
        "currency": value.currency,
        "baseline_at": value.baseline_at.isoformat(),
        "baseline_equity": value.baseline_equity,
        "total_equity": value.total_equity,
        "wallet_balance": value.wallet_balance,
        "free": value.free,
        "used": value.used,
        "unrealized_pnl": value.unrealized_pnl,
    }


def _encode_cash_flows(value: AccountCashFlowHistory) -> dict[str, Any]:
    return {
        "observed_from": value.observed_from.isoformat(),
        "observed_to": value.observed_to.isoformat(),
        "flows": [
            {
                "event_id": flow.event_id,
                "kind": flow.kind,
                "amount": flow.amount,
                "asset": flow.asset,
                "event_time": flow.event_time.isoformat(),
            }
            for flow in value.flows
        ],
    }


def _encode_observation(value: ObservationValue[Any], encode: Any) -> dict[str, Any]:
    return {
        "availability": value.availability.value,
        "reason": None if value.reason is None else value.reason.value,
        "value": None if value.value is None else encode(value.value),
    }


def _read(path: Path) -> RuntimeMonitorSnapshot:
    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, Mapping):
        raise ValueError("monitor artifact must be an object")
    if document.get("version") != MONITOR_VERSION:
        raise _UnsupportedMonitor("unsupported monitor artifact")
    return RuntimeMonitorSnapshot(
        captured_at=_instant(document["captured_at"]),
        account=_decode_observation(document["account"], _decode_account),
        cash_flows=_decode_observation(document["cash_flows"], _decode_cash_flows),
        strategies=_decode_observation(document["strategies"], _decode_strategies),
    )


def _decode_account(value: object) -> AccountMonitorObservation:
    row = _mapping(value)
    return AccountMonitorObservation(
        currency=_text(row["currency"]),
        baseline_at=_instant(row["baseline_at"]),
        baseline_equity=_finite(row["baseline_equity"]),
        total_equity=_finite(row["total_equity"]),
        wallet_balance=_finite(row["wallet_balance"]),
        free=_finite(row["free"]),
        used=_finite(row["used"]),
        unrealized_pnl=_finite(row["unrealized_pnl"]),
    )


def _decode_cash_flows(value: object) -> AccountCashFlowHistory:
    row = _mapping(value)
    raw_flows = row["flows"]
    if not isinstance(raw_flows, list):
        raise ValueError("monitor cash flows must be an array")
    return AccountCashFlowHistory(
        observed_from=_instant(row["observed_from"]),
        observed_to=_instant(row["observed_to"]),
        flows=tuple(
            AccountCashFlowObservation(
                event_id=_text(flow["event_id"]),
                kind=_text(flow["kind"]),
                amount=_finite(flow["amount"]),
                asset=_text(flow["asset"]),
                event_time=_instant(flow["event_time"]),
            )
            for raw_flow in raw_flows
            for flow in (_mapping(raw_flow),)
        ),
    )


def _decode_strategies(value: object) -> tuple[StrategyMonitorObservation, ...]:
    if not isinstance(value, list):
        raise ValueError("monitor strategies must be an array")
    output = []
    for raw_strategy in value:
        strategy = _mapping(raw_strategy)
        raw_instruments = strategy["instruments"]
        if not isinstance(raw_instruments, list):
            raise ValueError("monitor instruments must be an array")
        instruments = []
        for raw_instrument in raw_instruments:
            instrument = _mapping(raw_instrument)
            raw_candles = instrument["candles"]
            if not isinstance(raw_candles, list):
                raise ValueError("monitor candles must be an array")
            instruments.append(
                InstrumentMonitorObservation(
                    instrument_id=_text(instrument["instrument_id"]),
                    current_price=_decode_observation(instrument["current_price"], _finite),
                    candles=tuple(_decode_candle(row) for row in raw_candles),
                )
            )
        output.append(
            StrategyMonitorObservation(
                strategy_id=_text(strategy["strategy_id"]),
                primary_timeframe=_text(strategy["primary_timeframe"]),
                capital_weight=_finite(strategy["capital_weight"]),
                universe_snapshot_identity=(
                    None
                    if strategy.get("universe_snapshot_identity") is None
                    else _text(strategy["universe_snapshot_identity"])
                ),
                instruments=tuple(instruments),
            )
        )
    return tuple(output)


def _decode_candle(value: object) -> MonitorCandle:
    row = _mapping(value)
    return MonitorCandle(
        open_time=_instant(row["open_time"]),
        open=_finite(row["open"]),
        high=_finite(row["high"]),
        low=_finite(row["low"]),
        close=_finite(row["close"]),
        volume=_finite(row["volume"]),
    )


def _decode_observation(value: object, decode: Any) -> ObservationValue[Any]:
    row = _mapping(value)
    availability = Availability(_text(row["availability"]))
    reason = None if row.get("reason") is None else AvailabilityReason(_text(row["reason"]))
    nested = None if row.get("value") is None else decode(row["value"])
    return ObservationValue(availability, nested, reason)


def _mapping(value: object) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("monitor value must be an object")
    return value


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


def _instant(value: object) -> datetime:
    parsed = datetime.fromisoformat(_text(value).replace("Z", "+00:00"))
    return _utc(parsed)


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("monitor timestamp must be timezone-aware")
    return value.astimezone(UTC)


def _existing_baseline(path: Path) -> tuple[datetime | None, float | None]:
    try:
        document = _mapping(json.loads(path.read_text(encoding="utf-8")))
        account = _mapping(document["account"])
        value = _mapping(account["value"])
        return _instant(value["baseline_at"]), _finite(value["baseline_equity"])
    except (FileNotFoundError, OSError, UnicodeError, ValueError, TypeError, KeyError):
        return None, None


__all__ = [
    "AccountMonitorObservation",
    "AccountCashFlowHistory",
    "AccountCashFlowObservation",
    "InstrumentMonitorObservation",
    "MONITOR_FILE",
    "MonitorStrategy",
    "MonitorCandle",
    "RuntimeMonitorReader",
    "RuntimeMonitorRecorder",
    "RuntimeMonitorSnapshot",
    "StrategyMarketState",
    "StrategyMonitorObservation",
]

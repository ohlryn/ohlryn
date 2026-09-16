"""Application-owned performance projection over the authoritative live ledger."""

from __future__ import annotations

import asyncio
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ohlryn.application.live.observation import Availability, AvailabilityReason, ObservationValue
from ohlryn.application.live.trade_store import (
    TradeCostSnapshot,
    UnsupportedTradeStoreError,
    read_account_basis,
    read_live_trade_snapshot,
)
from ohlryn.models.trade import Trade


@dataclass(frozen=True, slots=True)
class PerformanceBreakdown:
    instrument_id: str | None
    strategy_id: str | None
    trade_count: int
    win_count: int
    loss_count: int
    gross_realized_pnl: float
    commission: ObservationValue[float]
    funding: ObservationValue[float]
    net_realized_pnl: ObservationValue[float]


@dataclass(frozen=True, slots=True)
class CumulativePerformancePoint:
    trade_id: int
    at: datetime
    gross_realized_pnl: float
    net_realized_pnl: ObservationValue[float]


@dataclass(frozen=True, slots=True)
class PeriodPerformance:
    period: str
    trade_count: int
    gross_realized_pnl: float
    net_realized_pnl: ObservationValue[float]


@dataclass(frozen=True, slots=True)
class LivePerformance:
    closed_trade_count: int
    open_trade_count: int
    win_count: int
    loss_count: int
    win_rate: float | None
    profit_factor: float | None
    gross_realized_pnl: float
    commission: ObservationValue[float]
    funding: ObservationValue[float]
    net_realized_pnl: ObservationValue[float]
    return_on_baseline: ObservationValue[float]
    first_trade_at: datetime | None
    last_trade_at: datetime | None
    per_instrument: tuple[PerformanceBreakdown, ...]
    per_strategy: tuple[PerformanceBreakdown, ...]
    cumulative: tuple[CumulativePerformancePoint, ...]
    daily: tuple[PeriodPerformance, ...]


class LivePerformanceReader:
    """Project metrics without changing the runtime or inventing missing costs."""

    __slots__ = ("_runtime",)

    def __init__(self, runtime: Path) -> None:
        self._runtime = Path(runtime)

    async def read(self) -> ObservationValue[LivePerformance]:
        database = self._runtime / "trades.db"
        if not database.is_file():
            return ObservationValue(
                Availability.UNKNOWN, None, AvailabilityReason.ARTIFACT_NOT_RECORDED
            )
        try:
            snapshots = await read_live_trade_snapshot(database)
            funding = await asyncio.to_thread(read_funding_availability, database)
            # The baseline comes out of the same file as the trades measured
            # against it, so this projection opens one thing and not two.
            basis = await read_account_basis(database)
            return ObservationValue(
                Availability.AVAILABLE,
                _performance_of(snapshots, funding, basis),
            )
        except UnsupportedTradeStoreError:
            return ObservationValue(
                Availability.UNAVAILABLE, None, AvailabilityReason.ARTIFACT_UNSUPPORTED
            )
        except (OSError, sqlite3.DatabaseError, KeyError, TypeError, ValueError):
            return ObservationValue(
                Availability.UNAVAILABLE, None, AvailabilityReason.ARTIFACT_CORRUPT
            )


def _performance_of(
    snapshots: tuple[tuple[Trade, TradeCostSnapshot], ...],
    funding_availability: ObservationValue[None],
    basis: dict[str, Any] | None,
) -> LivePerformance:
    open_count = sum(1 for trade, _cost in snapshots if trade.is_open)
    closed = tuple(
        (trade, cost)
        for trade, cost in snapshots
        if not trade.is_open and trade.exit_date is not None
    )
    closed = tuple(sorted(closed, key=lambda item: (item[0].exit_date, item[0].id or 0)))
    wins = sum(1 for trade, _cost in closed if trade.pnl > 0)
    losses = sum(1 for trade, _cost in closed if trade.pnl < 0)
    gross = sum(float(trade.pnl) for trade, _cost in closed)
    commission = _commission_of(closed)
    funding = _funding_of(closed, funding_availability)
    net = _net_of(gross, commission, funding)
    winning = sum(float(trade.pnl) for trade, _cost in closed if trade.pnl > 0)
    losing = abs(sum(float(trade.pnl) for trade, _cost in closed if trade.pnl < 0))
    by_instrument: dict[str, list[tuple[Trade, TradeCostSnapshot]]] = defaultdict(list)
    by_strategy: dict[str, list[tuple[Trade, TradeCostSnapshot]]] = defaultdict(list)
    for item in closed:
        by_instrument[item[0].pair].append(item)
        if item[0].strategy_id is not None:
            by_strategy[item[0].strategy_id].append(item)
    cumulative: list[CumulativePerformancePoint] = []
    gross_running = 0.0
    net_running = 0.0
    for trade, cost in closed:
        exit_at = trade.exit_date
        assert exit_at is not None
        gross_running += float(trade.pnl)
        if net.availability is Availability.AVAILABLE:
            net_running += float(trade.pnl) - float(cost.commission or 0.0) - float(cost.funding)
            point_net = ObservationValue(Availability.AVAILABLE, net_running)
        else:
            point_net = ObservationValue(net.availability, None, net.reason)
        cumulative.append(
            CumulativePerformancePoint(
                trade_id=int(trade.id or 0),
                at=exit_at,
                gross_realized_pnl=gross_running,
                net_realized_pnl=point_net,
            )
        )
    daily_items: dict[str, list[tuple[Trade, TradeCostSnapshot]]] = defaultdict(list)
    for item in closed:
        assert item[0].exit_date is not None
        daily_items[item[0].exit_date.date().isoformat()].append(item)
    daily = tuple(
        PeriodPerformance(
            period=period,
            trade_count=len(items),
            gross_realized_pnl=sum(float(trade.pnl) for trade, _cost in items),
            net_realized_pnl=_net_of(
                sum(float(trade.pnl) for trade, _cost in items),
                _commission_of(tuple(items)),
                _funding_of(tuple(items), funding_availability),
            ),
        )
        for period, items in sorted(daily_items.items())
    )
    return_on_baseline = _return_on_baseline(closed, funding_availability, basis)
    return LivePerformance(
        closed_trade_count=len(closed),
        open_trade_count=open_count,
        win_count=wins,
        loss_count=losses,
        win_rate=None if not closed else wins / len(closed) * 100,
        profit_factor=None if losing == 0 else winning / losing,
        gross_realized_pnl=gross,
        commission=commission,
        funding=funding,
        net_realized_pnl=net,
        return_on_baseline=return_on_baseline,
        first_trade_at=None if not closed else closed[0][0].entry_date,
        last_trade_at=None if not closed else closed[-1][0].exit_date,
        per_instrument=tuple(
            _breakdown(items, funding_availability, instrument_id=instrument_id)
            for instrument_id, items in sorted(by_instrument.items())
        ),
        per_strategy=tuple(
            _breakdown(items, funding_availability, strategy_id=strategy_id)
            for strategy_id, items in sorted(by_strategy.items())
        ),
        cumulative=tuple(cumulative),
        daily=daily,
    )


def _return_on_baseline(
    closed: tuple[tuple[Trade, TradeCostSnapshot], ...],
    funding_availability: ObservationValue[None],
    basis: dict[str, Any] | None,
) -> ObservationValue[float]:
    unknown: ObservationValue[float] = ObservationValue(
        Availability.UNKNOWN,
        None,
        AvailabilityReason.ACCOUNT_BASELINE_UNAVAILABLE,
    )
    if basis is None:
        return unknown
    try:
        baseline_equity = float(basis["amount"])
        baseline_at = datetime.fromisoformat(str(basis["effective_at"]))
    except (KeyError, TypeError, ValueError):
        return unknown
    # `not (x > 0)` rather than `x <= 0`: a non-finite baseline compares false
    # against both, and dividing by it would publish a NaN return as though it
    # were measured. This is the boundary that publishes, so it checks here too
    # even though the writers upstream refuse non-finite values.
    if not baseline_equity > 0 or baseline_at.tzinfo is None:
        return unknown
    since_baseline = tuple(
        item
        for item in closed
        if item[0].exit_date is not None and item[0].exit_date >= baseline_at
    )
    gross = sum(float(trade.pnl) for trade, _cost in since_baseline)
    net = _net_of(
        gross,
        _commission_of(since_baseline),
        _funding_of(since_baseline, funding_availability),
    )
    if net.availability is not Availability.AVAILABLE or net.value is None:
        return ObservationValue(net.availability, None, net.reason)
    return ObservationValue(
        Availability.AVAILABLE,
        net.value / baseline_equity * 100,
    )


def _breakdown(
    items: list[tuple[Trade, TradeCostSnapshot]],
    funding_availability: ObservationValue[None],
    *,
    instrument_id: str | None = None,
    strategy_id: str | None = None,
) -> PerformanceBreakdown:
    gross = sum(float(trade.pnl) for trade, _cost in items)
    commission = _commission_of(tuple(items))
    funding = _funding_of(tuple(items), funding_availability)
    net = _net_of(gross, commission, funding)
    return PerformanceBreakdown(
        instrument_id=instrument_id,
        strategy_id=strategy_id,
        trade_count=len(items),
        win_count=sum(1 for trade, _cost in items if trade.pnl > 0),
        loss_count=sum(1 for trade, _cost in items if trade.pnl < 0),
        gross_realized_pnl=gross,
        commission=commission,
        funding=funding,
        net_realized_pnl=net,
    )


def _commission_of(
    items: tuple[tuple[Trade, TradeCostSnapshot], ...],
) -> ObservationValue[float]:
    if not items:
        return ObservationValue(Availability.AVAILABLE, 0.0)
    statuses = {cost.commission_status for _trade, cost in items}
    if statuses <= {"succeeded"}:
        return ObservationValue(
            Availability.AVAILABLE,
            sum(float(cost.commission or 0.0) for _trade, cost in items),
        )
    if "unavailable" in statuses:
        return ObservationValue(
            Availability.UNAVAILABLE, None, AvailabilityReason.COST_HISTORY_UNAVAILABLE
        )
    if "failed" in statuses:
        return ObservationValue(
            Availability.UNKNOWN, None, AvailabilityReason.COST_RECONCILE_FAILED
        )
    return ObservationValue(Availability.UNKNOWN, None, AvailabilityReason.COST_RECONCILE_PENDING)


def _funding_of(
    items: tuple[tuple[Trade, TradeCostSnapshot], ...],
    availability: ObservationValue[None],
) -> ObservationValue[float]:
    if not items:
        return ObservationValue(Availability.AVAILABLE, 0.0)
    if availability.availability is not Availability.AVAILABLE:
        return ObservationValue(availability.availability, None, availability.reason)
    return ObservationValue(
        Availability.AVAILABLE,
        sum(float(cost.funding) for _trade, cost in items),
    )


def _net_of(
    gross: float,
    commission: ObservationValue[float],
    funding: ObservationValue[float],
) -> ObservationValue[float]:
    for value in (commission, funding):
        if value.availability is not Availability.AVAILABLE or value.value is None:
            return ObservationValue(value.availability, None, value.reason)
    commission_value = commission.value
    funding_value = funding.value
    assert commission_value is not None and funding_value is not None
    return ObservationValue(
        Availability.AVAILABLE,
        gross - commission_value - funding_value,
    )


def read_funding_availability(path: Path) -> ObservationValue[None]:
    """Read canonical funding reconciliation provenance without mutating the store."""
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version < 3:
            return ObservationValue(
                Availability.UNKNOWN, None, AvailabilityReason.ARTIFACT_NOT_RECORDED
            )
        rows = connection.execute(
            "SELECT status FROM cost_reconcile_state WHERE key LIKE 'funding:%'"
        ).fetchall()
        statuses = {str(row[0]) for row in rows}
        if not statuses:
            return ObservationValue(
                Availability.UNKNOWN, None, AvailabilityReason.ARTIFACT_NOT_RECORDED
            )
        if "unavailable" in statuses:
            return ObservationValue(
                Availability.UNAVAILABLE, None, AvailabilityReason.COST_HISTORY_UNAVAILABLE
            )
        if "failed" in statuses:
            return ObservationValue(
                Availability.UNKNOWN, None, AvailabilityReason.COST_RECONCILE_FAILED
            )
        if statuses & {"pending", "retrying", "running"}:
            return ObservationValue(
                Availability.UNKNOWN, None, AvailabilityReason.COST_RECONCILE_PENDING
            )
        return ObservationValue(Availability.AVAILABLE, None)
    finally:
        connection.close()


__all__ = [
    "CumulativePerformancePoint",
    "LivePerformance",
    "LivePerformanceReader",
    "read_funding_availability",
    "PeriodPerformance",
    "PerformanceBreakdown",
]

"""Offline, paced reconstruction of live costs from exchange history windows."""

from __future__ import annotations

import asyncio
import shutil
import sqlite3
from calendar import monthrange
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.live import ExchangeExecution, ObservedCostEvent

_WINDOW = timedelta(days=7) - timedelta(milliseconds=1)
_COMMISSION_RETENTION_MONTHS = {"binance": 3, "bybit": 24}
_FUNDING_RETENTION_MONTHS = {"binance": 3, "bybit": 24}


@dataclass(frozen=True, slots=True)
class BackfillSummary:
    applied: bool
    backup: Path | None
    requests: int
    commission_events: int
    funding_events: int
    unmatched: int
    orphan: int
    unavailable_commission_ranges: tuple[tuple[str, datetime, datetime], ...]
    unavailable_funding_range: tuple[datetime, datetime] | None


async def run_cost_backfill(
    exchange,
    store: SqliteTradeStore,
    *,
    database: Path,
    start: datetime,
    end: datetime,
    symbols: Sequence[str] = (),
    apply: bool = False,
    request_delay: float = 1.5,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    backup: Path | None = None,
) -> BackfillSummary:
    """Read paced windows; mutate only after an apply backup already exists."""

    if end <= start:
        raise ValueError("cost backfill end must be after start")
    if apply and backup is None:
        raise ValueError("cost backfill apply requires a completed SQLite backup")
    trades = await store.get_trades()
    scope = [trade for trade in trades if not symbols or trade.pair in symbols]
    pairs = sorted({trade.pair for trade in scope})
    clean = getattr(exchange, "clean_symbol", lambda symbol: symbol)
    symbol_map = {str(clean(pair)): pair for pair in pairs}
    symbol_map.update({pair: pair for pair in pairs})
    commission_months = _COMMISSION_RETENTION_MONTHS.get(exchange.name)
    funding_months = _FUNDING_RETENTION_MONTHS.get(exchange.name)
    commission_start = (
        start if commission_months is None else max(start, _months_before(end, commission_months))
    )
    funding_start = (
        start if funding_months is None else max(start, _months_before(end, funding_months))
    )
    unavailable_commission = tuple(
        (pair, start, commission_start) for pair in pairs if commission_start > start
    )
    unavailable_funding = (start, funding_start) if funding_start > start else None

    requests = 0
    executions: dict[str, ExchangeExecution] = {}
    for pair in pairs:
        for window_start, window_end in _windows(commission_start, end):
            if request_delay:
                await sleep(request_delay)
            requests += 1
            for execution in await exchange.get_executions_window(pair, window_start, window_end):
                executions.setdefault(execution.execution_id, execution)

    funding: dict[str, ObservedCostEvent] = {}
    for window_start, window_end in _windows(funding_start, end):
        if request_delay:
            await sleep(request_delay)
        requests += 1
        try:
            page = await exchange.get_account_funding_fee_events(window_start, window_end)
        except NotImplementedError:
            page = []
            requests -= 1
            for pair in pairs:
                if request_delay:
                    await sleep(request_delay)
                requests += 1
                page.extend(await exchange.get_funding_fee_events(pair, window_start, window_end))
        for event in page:
            funding.setdefault(event.event_id, event)

    available_order_keys = {
        (order.symbol, order.order_id)
        for trade in scope
        for order in trade.orders
        if order.order_id and commission_start <= order.timestamp <= end
    }
    unavailable_order_keys = {
        (order.symbol, order.order_id)
        for trade in scope
        for order in trade.orders
        if order.order_id and order.timestamp < commission_start
    }
    unmatched = sum(
        1
        for event in executions.values()
        if (symbol_map.get(event.symbol, ""), event.order_id) not in available_order_keys
    )
    # Dry-run cannot prove residual absence without mutating or opening a second
    # trust surface, so every funding fact remains conservatively orphaned.
    orphan = len(funding)
    if apply:
        await store.ingest_backfill_commissions(
            exchange=exchange.name,
            executions=list(executions.values()),
            symbols=symbol_map,
            available_order_keys=available_order_keys,
            unavailable_order_keys=unavailable_order_keys,
            observed_at=end,
        )
        _matched, orphan = await store.ingest_funding_events(
            exchange=exchange.name,
            events=list(funding.values()),
            symbols=symbol_map,
            observed_at=end,
        )
    return BackfillSummary(
        applied=apply,
        backup=backup,
        requests=requests,
        commission_events=len(executions),
        funding_events=len(funding),
        unmatched=unmatched,
        orphan=orphan,
        unavailable_commission_ranges=unavailable_commission,
        unavailable_funding_range=unavailable_funding,
    )


def backup_sqlite(database: Path, *, at: datetime | None = None) -> Path:
    """Make a timestamped SQLite backup before any apply migration or projection."""

    timestamp = (at or datetime.now(UTC)).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    destination = database.with_name(f"{database.name}.{timestamp}.bak")
    if destination.exists():
        raise FileExistsError(destination)
    source = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)
    target = sqlite3.connect(destination)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    shutil.copymode(database, destination)
    return destination


def _windows(start: datetime, end: datetime):
    cursor = start
    while cursor < end:
        edge = min(cursor + _WINDOW, end)
        yield cursor, edge
        cursor = edge + timedelta(milliseconds=1)


def _months_before(value: datetime, months: int) -> datetime:
    absolute_month = value.year * 12 + value.month - 1 - months
    year, zero_based_month = divmod(absolute_month, 12)
    month = zero_based_month + 1
    day = min(value.day, monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


__all__ = ["BackfillSummary", "backup_sqlite", "run_cost_backfill"]

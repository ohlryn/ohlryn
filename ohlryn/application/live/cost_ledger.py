"""Durable, low-priority reconciliation of venue-authoritative live costs."""

from __future__ import annotations

import asyncio
import logging
import math
import random
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Protocol

from ohlryn.application.live.trade_store import CommissionReconcileJob, SqliteTradeStore
from ohlryn.live import ExchangeExecution, ObservedCostEvent
from ohlryn.live.errors import ExchangeAPIError
from ohlryn.live.exchange.rate_limit import LowPriorityRequestDeferred

logger = logging.getLogger("ohlryn.live")

DEFAULT_COMMISSION_DELAY = timedelta(seconds=5)
DEFAULT_RATE_LIMIT_DEFER = timedelta(minutes=15)


class ExecutionLedger(Protocol):
    """The narrow connector surface commission reconciliation consumes."""

    name: str

    async def get_executions(self, symbol: str, order_id: str) -> list[ExchangeExecution]: ...

    async def get_account_funding_fee_events(
        self, start_date: datetime, end_date: datetime
    ) -> list[ObservedCostEvent]: ...

    async def get_funding_fee_events(
        self, symbol: str, start_date: datetime, end_date: datetime
    ) -> list[ObservedCostEvent]: ...


class LiveCostLedger:
    """Own scheduling and projection while the order path remains non-blocking."""

    def __init__(
        self,
        store: SqliteTradeStore,
        exchange: ExecutionLedger,
        *,
        commission_delay: timedelta = DEFAULT_COMMISSION_DELAY,
        timeout: timedelta = timedelta(seconds=30),
        concurrency: int = 2,
        max_attempts: int = 4,
        backoff_base: timedelta = timedelta(seconds=2),
        backoff_max: timedelta = timedelta(minutes=2),
        rate_limit_defer: timedelta = DEFAULT_RATE_LIMIT_DEFER,
        symbols: Sequence[str] = (),
        funding_interval: timedelta = timedelta(hours=8),
        funding_startup_lookback: timedelta = timedelta(days=14),
        funding_overlap: timedelta = timedelta(days=2),
        jitter: Callable[[float], float] | None = None,
        funding: bool = True,
    ) -> None:
        if concurrency <= 0 or max_attempts <= 0:
            raise ValueError("cost reconcile concurrency and max_attempts must be positive")
        self._store = store
        self._exchange = exchange
        self._commission_delay = commission_delay
        self._timeout = timeout
        self._concurrency = concurrency
        self._max_attempts = max_attempts
        self._backoff_base = backoff_base
        self._backoff_max = backoff_max
        self._rate_limit_defer = rate_limit_defer
        self._symbols = tuple(dict.fromkeys(symbols))
        clean = getattr(exchange, "clean_symbol", lambda symbol: symbol)
        self._symbol_by_venue = {str(clean(symbol)): symbol for symbol in self._symbols}
        self._funding_interval = funding_interval
        self._funding_startup_lookback = funding_startup_lookback
        self._funding_overlap = funding_overlap
        self._jitter = jitter or (lambda ceiling: random.uniform(0.0, ceiling))
        self._stopping = asyncio.Event()
        self._worker: asyncio.Task[None] | None = None
        self._funding_single_flight = asyncio.Lock()
        #: Whether the account pays funding at all. A cash account holds no
        #: perpetual and borrows nothing, so its funding ledger is empty by
        #: construction: it is recorded as read, rather than asked of a venue
        #: that has no such ledger and failing for ever -- which left every
        #: trade's net result unknown for want of a cost that cannot exist.
        self._funding = funding

    async def start(self) -> None:
        """Start the low-priority worker after venue recovery has completed."""

        if self._worker is None:
            self._stopping.clear()
            self._worker = asyncio.create_task(self._run(), name="live-cost-ledger")

    def add_symbols(self, symbols: Sequence[str]) -> None:
        """Extend funding reconciliation after a dynamic-universe refresh."""

        self._symbols = tuple(dict.fromkeys((*self._symbols, *symbols)))
        clean = getattr(self._exchange, "clean_symbol", lambda symbol: symbol)
        self._symbol_by_venue.update({str(clean(symbol)): symbol for symbol in symbols})

    async def close(self) -> None:
        """Stop without abandoning durable jobs; a restart leases them again."""

        self._stopping.set()
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def _run(self) -> None:
        while not self._stopping.is_set():
            try:
                await self.reconcile_due_commissions(now=datetime.now(UTC))
                await self.reconcile_funding(now=datetime.now(UTC))
            except Exception:
                logger.exception("live cost commission worker iteration failed")
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=1.0)
            except TimeoutError:
                pass

    async def reconcile_due_commissions(self, *, now: datetime) -> int:
        """Run one deterministic bounded batch and return the number of leased jobs."""

        jobs = await self._store.claim_due_commission_jobs(
            now=now,
            scheduled_before=now - self._commission_delay,
            limit=self._concurrency,
            lease=max(self._timeout * 2, timedelta(seconds=1)),
        )
        if not jobs:
            return 0
        await asyncio.gather(*(self._reconcile_commission(job, now=now) for job in jobs))
        return len(jobs)

    async def _reconcile_commission(
        self,
        job: CommissionReconcileJob,
        *,
        now: datetime,
    ) -> None:
        try:
            executions = await asyncio.wait_for(
                self._exchange.get_executions(job.symbol, job.venue_order_id),
                timeout=self._timeout.total_seconds(),
            )
            expected_quantity = await self._store.commission_expected_quantity(job)
            owned_quantity = sum(
                execution.amount
                for execution in executions
                if execution.order_id == job.venue_order_id
            )
            if expected_quantity <= 0 or not math.isclose(
                owned_quantity, expected_quantity, rel_tol=1e-8, abs_tol=1e-12
            ):
                raise ValueError("venue execution history does not cover the owned fills")
            events = [
                _commission_event(self._exchange.name, execution, job.scheduled_at)
                for execution in executions
            ]
            _inserted, unmatched = await self._store.complete_commission_reconcile(
                job,
                exchange=self._exchange.name,
                events=events,
                observed_at=now,
                covered_quantity=owned_quantity,
            )
            if unmatched:
                logger.warning(
                    "cost reconcile for owned order %s observed %d unmatched execution(s)",
                    job.venue_order_id,
                    unmatched,
                )
        except Exception as exc:
            terminal = job.attempt_count >= self._max_attempts and not _is_rate_limit(exc)
            if _is_rate_limit(exc):
                delay = self._rate_limit_defer
            else:
                exponent = max(job.attempt_count - 1, 0)
                seconds = min(
                    self._backoff_base.total_seconds() * (2**exponent),
                    self._backoff_max.total_seconds(),
                )
                delay = timedelta(seconds=seconds + self._jitter(seconds * 0.25))
            await self._store.defer_commission_reconcile(
                job,
                next_attempt_at=now + delay,
                error=_safe_error(exc),
                terminal=terminal,
            )
            logger.warning(
                "cost reconcile deferred for owned order %s by %.1fs (%s)",
                job.venue_order_id,
                delay.total_seconds(),
                _safe_error(exc),
            )

    async def reconcile_funding(self, *, now: datetime) -> int:
        """Collect one account window at a time and conservatively project its facts."""

        if not self._symbols:
            return 0
        async with self._funding_single_flight:
            key = f"funding:{self._exchange.name}:account"
            state = await self._store.get_reconcile_state(key)
            if state is not None and state.status == "unavailable":
                return 0
            if (
                state is not None
                and state.next_attempt_at is not None
                and state.next_attempt_at > now
            ):
                return 0
            start = (
                now - self._funding_startup_lookback
                if state is None or state.cursor_at is None
                else state.cursor_at - self._funding_overlap
            )
            await self._store.set_reconcile_state(
                key,
                status="running",
                updated_at=now,
                cursor_at=None if state is None else state.cursor_at,
                next_attempt_at=now + self._timeout,
                last_success_at=None if state is None else state.last_success_at,
            )
            requests = 1
            try:
                try:
                    if not self._funding:
                        requests = 0
                        events = []
                    else:
                        events = await asyncio.wait_for(
                            self._exchange.get_account_funding_fee_events(start, now),
                            timeout=self._timeout.total_seconds(),
                        )
                except NotImplementedError:
                    events = []
                    requests += len(self._symbols)
                    for symbol in self._symbols:
                        events.extend(
                            await asyncio.wait_for(
                                self._exchange.get_funding_fee_events(symbol, start, now),
                                timeout=self._timeout.total_seconds(),
                            )
                        )
                await self._store.ingest_funding_events(
                    exchange=self._exchange.name,
                    events=events,
                    symbols=self._symbol_by_venue,
                    observed_at=now,
                )
            except Exception as exc:
                unavailable = isinstance(exc, NotImplementedError)
                retrying = _is_rate_limit(exc)
                await self._store.set_reconcile_state(
                    key,
                    status=("unavailable" if unavailable else "retrying" if retrying else "failed"),
                    updated_at=now,
                    cursor_at=None if state is None else state.cursor_at,
                    next_attempt_at=None if unavailable else now + self._rate_limit_defer,
                    last_success_at=None if state is None else state.last_success_at,
                    last_error=_safe_error(exc),
                )
                logger.warning(
                    "low-priority funding reconcile %s (%s)",
                    (
                        "is unavailable"
                        if unavailable
                        else f"deferred for {self._rate_limit_defer.total_seconds():.0f}s"
                    ),
                    _safe_error(exc),
                )
                return requests
            await self._store.set_reconcile_state(
                key,
                status="succeeded",
                updated_at=now,
                cursor_at=now,
                next_attempt_at=now + self._funding_interval,
                last_success_at=now,
            )
            return requests


def _commission_event(
    exchange: str,
    execution: ExchangeExecution,
    observed_at: datetime,
) -> ObservedCostEvent:
    return ObservedCostEvent(
        exchange=exchange,
        symbol=execution.symbol,
        event_type="commission",
        event_id=execution.execution_id,
        amount=execution.commission,
        asset=execution.commission_asset,
        event_time=observed_at,
        order_id=execution.order_id,
    )


def _is_rate_limit(error: BaseException) -> bool:
    if isinstance(error, LowPriorityRequestDeferred):
        return True
    if not isinstance(error, ExchangeAPIError):
        return False
    return error.code in {-1003, 10006, 429, 418} or error.status in {403, 418, 429}


def _safe_error(error: BaseException) -> str:
    if isinstance(error, ExchangeAPIError):
        return f"{type(error).__name__}(code={error.code},status={error.status})"
    return type(error).__name__


__all__ = ["LiveCostLedger"]

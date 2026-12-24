"""Durable, bounded background reads; no order permissions or accounting here.

Successful responses are replayed locally until the caller journals the entire
bounded collection. Limits are our background-work policy, not Binance limits.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any, Protocol

from ohlryn.live.errors import HistoryBudgetDeferred
from ohlryn.live.exchange.rate_limit import UsedWeightAdmission


class HistoryStore(Protocol):
    async def get_kv(self, key: str) -> Any: ...
    async def set_kv(self, key: str, value: Any) -> None: ...
    async def delete_kv(self, key: str) -> None: ...
    async def delete_kv_prefix(self, prefix: str) -> None: ...


class HistoryBudget:
    """One shared batch across symbols, with a durable minute reservation.

    A failed attempt still spends its reservation. This deliberately overcounts
    requests that yield before reaching the wire. IP observations additionally
    leave 40% of the advertised limit for other work on the same IP.
    """

    def __init__(self, admission: UsedWeightAdmission, venue_limit: int) -> None:
        self.admission = admission
        self.cycle_weight = 200
        self.cycle_requests = 40
        self.network_seconds = 2.0
        self.minute_weight = max(1, venue_limit // 10)
        self.context: ContextVar[HistorySession | None] = ContextVar(
            "binance_history_session", default=None
        )
        self.begin()

    def begin(self) -> None:
        self.used_weight = 0
        self.requests = 0
        self.network_used = 0.0

    @property
    def remaining_seconds(self) -> float:
        return max(0.0, self.network_seconds - self.network_used)

    @asynccontextmanager
    async def request_time(self, *, enabled: bool) -> AsyncIterator[None]:
        started = time.monotonic()
        try:
            async with asyncio.timeout(self.remaining_seconds if enabled else None):
                yield
        finally:
            if enabled:
                self.network_used += time.monotonic() - started

    async def reserve(self, store: HistoryStore, weight: int = 5) -> None:
        if (
            self.used_weight + weight > self.cycle_weight
            or self.requests >= self.cycle_requests
            or self.remaining_seconds <= 0
        ):
            raise HistoryBudgetDeferred("batch_budget")
        minute = int(self.admission.now() // 60)
        key = "binance_history_budget_v1"
        saved = await store.get_kv(key) or {}
        used = int(saved.get("weight", 0)) if saved.get("minute") == minute else 0
        if used + weight > self.minute_weight:
            raise HistoryBudgetDeferred("minute_budget")
        if not self.admission.try_acquire(weight):
            raise HistoryBudgetDeferred("ip_weight")
        await store.set_kv(key, {"minute": minute, "weight": used + weight})
        self.used_weight += weight
        self.requests += 1


class HistorySession:
    def __init__(self, store: HistoryStore, prefix: str) -> None:
        self.store, self.prefix = store, prefix
        self._reads: dict[str, tuple[str, dict[str, Any]]] = {}
        self.pages_saved = 0

    def page_key(self, endpoint: str, params: dict[str, Any]) -> str:
        identity = json.dumps([endpoint, params], sort_keys=True, separators=(",", ":"))
        return self.prefix + "page:" + hashlib.sha256(identity.encode()).hexdigest()

    async def cached(self, endpoint: str, params: dict[str, Any]) -> Any:
        key = self.page_key(endpoint, params)
        self._reads[key] = (endpoint, params)
        saved = await self.store.get_kv(key)
        if saved is None:
            return None
        if saved.get("saturated"):
            return [{} for _ in range(1000)]
        return saved["data"]

    async def save(self, endpoint: str, params: dict[str, Any], data: Any) -> None:
        saturated = endpoint in {"/fapi/v1/allOrders", "/fapi/v1/allAlgoOrders"} and (
            isinstance(data, list) and len(data) >= 1000
        )
        await self.store.set_kv(
            self.page_key(endpoint, params),
            {"saturated": True} if saturated else {"data": data},
        )
        self.pages_saved += 1

    async def invalidate(self, endpoint: str, **params: Any) -> None:
        """Re-read failed evidence without discarding unrelated completed pages."""

        for key, (read_endpoint, read_params) in self._reads.items():
            if read_endpoint == endpoint and all(
                read_params.get(k) == v for k, v in params.items()
            ):
                await self.store.delete_kv(key)

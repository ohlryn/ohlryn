"""Serialize strategy-owned decreases without adopting the account net."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any, Protocol

from ohlryn.application.live.position_ledger import NET_TOLERANCE, LivePositionLedger
from ohlryn.live import (
    ExecutionOrderRole,
    ExecutionOrderSnapshot,
    InstrumentSymbols,
    LiveExecutionCoordinator,
    OrderIntent,
    OrderSide,
    StrategyRisk,
)
from ohlryn.models.trade import OrderType, PositionSide

_STATE_KEY = "live.strategy-decrease-admission.v1"
logger = logging.getLogger("ohlryn.live")


class _StateStore(Protocol):
    async def get_kv(self, key: str) -> Any | None: ...

    async def set_kv(self, key: str, value: Any) -> None: ...

    async def delete_kv(self, key: str) -> None: ...

    async def fill_projection_applied(
        self,
        *,
        event_id: str,
        client_order_id: str,
        cumulative_quantity: float,
    ) -> bool: ...


@dataclass(frozen=True, slots=True)
class _DeferredDecrease:
    intent: OrderIntent
    dependency_ids: tuple[str, ...]


class StrategyDecreaseAdmission:
    """Reserve only the latest quantity one strategy owns on one instrument.

    The venue account net is deliberately absent from this object. External
    residual and other strategies are evidence, not quantity this strategy may
    close. Pending managed decreases are the only reservations subtracted from
    the strategy ledger.
    """

    def __init__(
        self,
        coordinator: LiveExecutionCoordinator,
        ledger: LivePositionLedger,
        instrument_symbols: InstrumentSymbols,
        *,
        state_store: _StateStore | None = None,
    ) -> None:
        self._coordinator = coordinator
        self._ledger = ledger
        self._instrument_symbols = instrument_symbols
        self._state_store = state_store
        self._locks: dict[str, asyncio.Lock] = {}
        self._state_lock = asyncio.Lock()
        self._deferred: dict[tuple[str, str], _DeferredDecrease] = {}

    def deferred_request_id(self, symbol: str, strategy_id: str) -> str | None:
        """Identity of the durable decrease waiting behind this strategy's protectors."""

        pending = self._deferred.get((self._instrument_symbols.canonical(symbol), strategy_id))
        return None if pending is None else pending.intent.client_order_id

    async def submit(self, intent: OrderIntent) -> bool:
        """Submit one admitted primary decrease, or defer behind protectors."""

        if not self._is_strategy_decrease(intent):
            await self._coordinator.submit(intent)
            return True
        canonical = self._instrument_symbols.canonical(intent.symbol)
        key = (canonical, intent.strategy_id or "")
        lock = self._locks.setdefault(
            self._instrument_symbols.correlation_key(canonical), asyncio.Lock()
        )
        async with lock:
            dependencies = await self._blocking_dependencies(canonical, intent.strategy_id or "")
            if dependencies:
                async with self._state_lock:
                    self._deferred.setdefault(
                        key,
                        _DeferredDecrease(
                            intent=replace(intent, symbol=canonical),
                            dependency_ids=tuple(order.client_order_id for order in dependencies),
                        ),
                    )
                    await self._persist_unlocked()
                await self._cancel_protectors(dependencies)
                logger.info(
                    "%s %s: deferred signed decrease %s behind %d managed decrease(s)",
                    canonical,
                    intent.strategy_id,
                    intent.client_order_id,
                    len(dependencies),
                )
                return False

            amount = self._available_amount(intent, canonical)
            if amount <= NET_TOLERANCE:
                return False
            await self._coordinator.submit(replace(intent, symbol=canonical, amount=amount))
            return True

    async def restore(self) -> None:
        """Restore deferred closes; a runtime with no state stays compatible."""

        if self._state_store is None:
            return
        document = await self._state_store.get_kv(_STATE_KEY)
        if document is None:
            return
        if not isinstance(document, dict) or document.get("version") != 1:
            raise ValueError("unsupported strategy decrease admission state")
        rows = document.get("deferred", [])
        if not isinstance(rows, list):
            raise ValueError("strategy decrease admission deferred state must be a list")
        restored: dict[tuple[str, str], _DeferredDecrease] = {}
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("strategy decrease admission entry must be an object")
            intent = _intent_from_dict(row.get("intent"))
            if not self._is_strategy_decrease(intent) or intent.reduce_only:
                raise ValueError("deferred intent must be a signed primary strategy decrease")
            strategy_id = intent.strategy_id
            if strategy_id is None:  # narrowed by the contract check above
                raise ValueError("deferred strategy decrease must name a strategy")
            dependencies = row.get("dependency_ids")
            if (
                not isinstance(dependencies, list)
                or not dependencies
                or not all(isinstance(value, str) and value for value in dependencies)
            ):
                raise ValueError("deferred strategy decrease dependencies must be non-empty ids")
            canonical = self._instrument_symbols.canonical(intent.symbol)
            restored[(canonical, strategy_id)] = _DeferredDecrease(
                replace(intent, symbol=canonical), tuple(dependencies)
            )
        self._deferred = restored

    async def recover(self, exchange: object) -> int:
        """Use bounded order queries only for deferred cancels after restart."""

        query = getattr(exchange, "get_order", None)
        if not callable(query):
            return 0
        resumed = 0
        async with self._state_lock:
            deferred_items = tuple(self._deferred.items())
        for key, deferred in deferred_items:
            if self._coordinator.get_order(deferred.intent.client_order_id) is not None:
                resumed += await self.on_projection(key[0])
                continue
            for client_order_id in deferred.dependency_ids:
                dependency = self._coordinator.get_order(client_order_id)
                if dependency is None:
                    logger.warning(
                        "%s %s: deferred signed decrease %s is missing managed dependency %s",
                        key[0],
                        key[1],
                        deferred.intent.client_order_id,
                        client_order_id,
                    )
                    continue
                if dependency.status.is_terminal:
                    continue
                if (
                    dependency.role is ExecutionOrderRole.PROTECTIVE
                    and dependency.cancel_requested_at is None
                ):
                    await self._coordinator.cancel(client_order_id)
                    dependency = self._coordinator.get_order(client_order_id)
                    if dependency is None:
                        continue
                observation = await query(
                    symbol=key[0],
                    order_id=dependency.order_id,
                    client_order_id=client_order_id,
                )
                if observation is not None:
                    await self._coordinator.on_exchange_update(observation)
            resumed += await self.on_projection(key[0])
        return resumed

    async def on_projection(self, symbol: str) -> int:
        """Resume deferred closes after this symbol's fill/status projection."""

        canonical = self._instrument_symbols.canonical(symbol)
        lock = self._locks.setdefault(
            self._instrument_symbols.correlation_key(canonical), asyncio.Lock()
        )
        async with lock:
            resumed = 0
            async with self._state_lock:
                deferred_items = tuple(self._deferred.items())
            for key, deferred in deferred_items:
                if key[0] != canonical:
                    continue
                blockers = await self._blocking_dependencies(canonical, key[1])
                known_ids = set(deferred.dependency_ids)
                additions = tuple(
                    dependency
                    for dependency in blockers
                    if dependency.client_order_id not in known_ids
                )
                if additions:
                    deferred = _DeferredDecrease(
                        intent=deferred.intent,
                        dependency_ids=(
                            *deferred.dependency_ids,
                            *(dependency.client_order_id for dependency in additions),
                        ),
                    )
                    async with self._state_lock:
                        self._deferred[key] = deferred
                        await self._persist_unlocked()
                    await self._cancel_protectors(additions)
                    continue
                dependencies = tuple(
                    self._coordinator.get_order(client_order_id)
                    for client_order_id in deferred.dependency_ids
                )
                if any(
                    order is None
                    or (
                        order.role is ExecutionOrderRole.PROTECTIVE and not order.status.is_terminal
                    )
                    for order in dependencies
                ):
                    continue
                if not await self._projections_ready(dependencies):
                    continue
                existing = self._coordinator.get_order(deferred.intent.client_order_id)
                if existing is not None:
                    await self._forget(key)
                    continue
                amount = self._available_amount(deferred.intent, canonical)
                if amount > NET_TOLERANCE:
                    await self._coordinator.submit(
                        replace(deferred.intent, symbol=canonical, amount=amount)
                    )
                    resumed += 1
                    logger.info(
                        "%s %s: resumed deferred signed decrease %s at latest ownership %g",
                        canonical,
                        deferred.intent.strategy_id,
                        deferred.intent.client_order_id,
                        amount,
                    )
                else:
                    logger.info(
                        "%s %s: released deferred signed decrease %s with no owned remainder",
                        canonical,
                        deferred.intent.strategy_id,
                        deferred.intent.client_order_id,
                    )
                await self._forget(key)
            return resumed

    async def _blocking_dependencies(
        self, canonical: str, strategy_id: str
    ) -> tuple[ExecutionOrderSnapshot, ...]:
        blockers = []
        for order in self._coordinator.orders(canonical):
            if order.logical_risk is not StrategyRisk.DECREASE or order.strategy_id != strategy_id:
                continue
            projection_ready = await self._projections_ready((order,))
            if not projection_ready or (
                order.role is ExecutionOrderRole.PROTECTIVE and not order.status.is_terminal
            ):
                blockers.append(order)
        return tuple(blockers)

    async def _cancel_protectors(self, dependencies: tuple[ExecutionOrderSnapshot, ...]) -> None:
        for dependency in dependencies:
            if (
                dependency.role is ExecutionOrderRole.PROTECTIVE
                and not dependency.status.is_terminal
                and dependency.cancel_requested_at is None
            ):
                await self._coordinator.cancel(dependency.client_order_id)

    async def _projections_ready(
        self, dependencies: tuple[ExecutionOrderSnapshot | None, ...]
    ) -> bool:
        for dependency in dependencies:
            if dependency is None:
                return False
            cumulative = dependency.cumulative_filled_quantity
            if cumulative <= NET_TOLERANCE:
                continue
            if not self._coordinator.has_pending_fill_projection(dependency.client_order_id):
                continue
            if self._state_store is None:
                return False
            if not await self._state_store.fill_projection_applied(
                event_id="",
                client_order_id=dependency.client_order_id,
                cumulative_quantity=cumulative,
            ):
                return False
        return True

    async def _forget(self, key: tuple[str, str]) -> None:
        async with self._state_lock:
            self._deferred.pop(key, None)
            await self._persist_unlocked()

    async def _persist_unlocked(self) -> None:
        if self._state_store is None:
            return
        if not self._deferred:
            await self._state_store.delete_kv(_STATE_KEY)
            return
        await self._state_store.set_kv(
            _STATE_KEY,
            {
                "version": 1,
                "deferred": [
                    {
                        "intent": _intent_to_dict(deferred.intent),
                        "dependency_ids": list(deferred.dependency_ids),
                    }
                    for _key, deferred in sorted(self._deferred.items())
                ],
            },
        )

    @staticmethod
    def _is_strategy_decrease(intent: OrderIntent) -> bool:
        return (
            intent.logical_risk is StrategyRisk.DECREASE
            and intent.role is ExecutionOrderRole.PRIMARY
            and intent.strategy_id is not None
        )

    def _available_amount(self, intent: OrderIntent, canonical: str) -> float:
        strategy_id = intent.strategy_id
        if strategy_id is None:
            return intent.amount
        position = self._ledger.position(canonical, strategy_id)
        if position is None:
            return 0.0
        closing_side = OrderSide.SELL if position.side is PositionSide.LONG else OrderSide.BUY
        if intent.side is not closing_side:
            return 0.0
        reserved = sum(
            max(0.0, order.amount - order.cumulative_filled_quantity)
            for order in self._coordinator.pending_orders(
                canonical,
                strategy_id=strategy_id,
                include_protective=True,
            )
            if order.logical_risk is StrategyRisk.DECREASE and order.side is closing_side
        )
        return min(intent.amount, max(0.0, position.current_amount - reserved))


def _intent_to_dict(intent: OrderIntent) -> dict[str, Any]:
    return {
        "client_order_id": intent.client_order_id,
        "symbol": intent.symbol,
        "side": intent.side.value,
        "order_type": intent.order_type.value,
        "amount": intent.amount,
        "price": intent.price,
        "reduce_only": intent.reduce_only,
        "timeout_seconds": None if intent.timeout is None else intent.timeout.total_seconds(),
        "role": intent.role.value,
        "rests": intent.rests,
        "strategy_id": intent.strategy_id,
        "logical_risk": None if intent.logical_risk is None else intent.logical_risk.value,
        "tag": intent.tag,
    }


def _intent_from_dict(value: object) -> OrderIntent:
    if not isinstance(value, dict):
        raise ValueError("deferred strategy decrease intent must be an object")
    timeout = value.get("timeout_seconds")
    risk = value.get("logical_risk")
    return OrderIntent(
        client_order_id=str(value["client_order_id"]),
        symbol=str(value["symbol"]),
        side=OrderSide(str(value["side"])),
        order_type=OrderType(str(value["order_type"])),
        amount=float(value["amount"]),
        price=None if value.get("price") is None else float(value["price"]),
        reduce_only=bool(value.get("reduce_only", False)),
        timeout=None if timeout is None else timedelta(seconds=float(timeout)),
        role=ExecutionOrderRole(str(value.get("role", ExecutionOrderRole.PRIMARY.value))),
        rests=bool(value.get("rests", False)),
        strategy_id=(None if value.get("strategy_id") is None else str(value.get("strategy_id"))),
        logical_risk=None if risk is None else StrategyRisk(str(risk)),
        tag=None if value.get("tag") is None else str(value.get("tag")),
    )


__all__ = ["StrategyDecreaseAdmission"]

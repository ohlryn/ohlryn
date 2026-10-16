"""Serialize strategy-owned decreases without adopting the account net."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any, Protocol

from ohlryn.application.live.decrease_sizing import (
    Shortfall,
    needs_notional_price,
    shortfall,
    swept_amount,
    tradable_amount,
)
from ohlryn.application.live.position_ledger import NET_TOLERANCE, LivePositionLedger
from ohlryn.live import (
    ExchangePositionDirection,
    ExecutionOrderRole,
    ExecutionOrderSnapshot,
    InstrumentSymbols,
    LiveExecutionCoordinator,
    OrderIntent,
    OrderSide,
    StrategyRisk,
)
from ohlryn.live._quantity import quantity_difference, quantity_total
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

    The venue account net is deliberately absent from how much is closed.
    External residual and other strategies are evidence, not quantity this
    strategy may close. Pending managed decreases are the only reservations
    subtracted from the strategy ledger.

    Given the venue, it also holds a decrease to the venue's minimums (see
    `decrease_sizing`): one that would leave a remainder too small to close on
    its own takes the remainder too, and one the venue would refuse is not sent
    but reported once -- sent anyway it is refused, and the driver asks again
    under a new id on every decision. The account net is read for one decision
    only: whether an order below the minimum order value may go reduce-only,
    which the venue exempts from that minimum.
    """

    def __init__(
        self,
        coordinator: LiveExecutionCoordinator,
        ledger: LivePositionLedger,
        instrument_symbols: InstrumentSymbols,
        *,
        state_store: _StateStore | None = None,
        venue: Any | None = None,
        submit_order: Callable[[OrderIntent], Awaitable[bool]] | None = None,
    ) -> None:
        self._coordinator = coordinator
        self._venue = venue
        self._submit_order = submit_order
        # The last shortfall reported per (instrument, strategy), so one that
        # stays the same is logged once rather than every decision.
        self._reported: dict[tuple[str, str], str] = {}
        # The latest refused decrease per (instrument, strategy). Only the one
        # just asked for is ever looked up, and the driver asks under a new id
        # every decision, so older ones are not kept.
        self._shortfalls: dict[tuple[str, str], tuple[str, Shortfall]] = {}
        self._ledger = ledger
        self._instrument_symbols = instrument_symbols
        self._state_store = state_store
        self._locks: dict[str, asyncio.Lock] = {}
        self._state_lock = asyncio.Lock()
        self._deferred: dict[tuple[str, str], _DeferredDecrease] = {}

    def shortfall(self, client_order_id: str) -> Shortfall | None:
        """Why this decrease was not sent, when it missed a venue minimum."""

        for refused, missed in self._shortfalls.values():
            if refused == client_order_id:
                return missed
        return None

    def deferred_request_id(self, symbol: str, strategy_id: str) -> str | None:
        """Identity of the durable decrease waiting behind this strategy's protectors."""

        pending = self._deferred.get((self._instrument_symbols.canonical(symbol), strategy_id))
        return None if pending is None else pending.intent.client_order_id

    async def submit(self, intent: OrderIntent) -> bool:
        """Submit one admitted primary decrease, or defer behind protectors."""

        if not self._is_strategy_decrease(intent):
            return await self._send(intent)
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

            sized = await self._sized(intent, canonical)
            if sized is None:
                return False
            return await self._send(sized)

    async def _send(self, intent: OrderIntent) -> bool:
        if self._submit_order is not None:
            return await self._submit_order(intent)
        await self._coordinator.submit(intent)
        return True

    async def restore(self) -> None:
        """Restore deferred closes; a runtime with no state stays compatible."""

        if self._state_store is None:
            return
        document = await self._state_store.get_kv(_STATE_KEY)
        if document is None:
            return
        if not isinstance(document, dict):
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
                sized = await self._sized(deferred.intent, canonical)
                if sized is not None:
                    amount = sized.amount
                    if not await self._send(sized):
                        continue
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
                        "%s %s: released deferred signed decrease %s with nothing to send "
                        "(no owned remainder, or below the venue's minimum)",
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

    async def _sized(self, intent: OrderIntent, canonical: str) -> OrderIntent | None:
        """The order to send for ``intent`` now, or ``None`` when there is none to send."""

        capacity = self._capacity(intent, canonical)
        amount = min(intent.amount, capacity)
        if amount <= NET_TOLERANCE:
            return None
        intent = replace(intent, symbol=canonical, amount=amount)
        venue = self._venue
        if venue is None:
            return intent
        price = intent.price
        if price is None and needs_notional_price(venue, canonical):
            try:
                price = float(await venue.get_current_price(canonical))
            except Exception:
                logger.warning("%s: no price to size a decrease against", canonical, exc_info=True)
                price = None
        amount = swept_amount(venue, canonical, held=capacity, amount=amount, price=price)
        intent = replace(intent, amount=amount)
        missed = shortfall(venue, canonical, amount, price)
        if missed is not Shortfall.QUANTITY:
            # As the venue will receive it, so the order the coordinator records
            # and every reservation made against it match what was sent: half of
            # 0.013 goes out as 0.006, not 0.0065.
            intent = replace(intent, amount=tradable_amount(venue, canonical, amount))
            amount = intent.amount
        if missed is Shortfall.NOTIONAL and not intent.reduce_only:
            if await self._account_absorbs(canonical, intent.side, amount):
                logger.info(
                    "%s %s: decrease %s of %g is below the venue's minimum order value; "
                    "sending it reduce-only, which the venue exempts",
                    canonical,
                    intent.strategy_id,
                    intent.client_order_id,
                    amount,
                )
                intent = replace(intent, reduce_only=True)
                missed = None
        elif missed is Shortfall.NOTIONAL:
            missed = None
        if missed is not None:
            self._report(intent, canonical, missed)
            return None
        self._reported.pop((canonical, intent.strategy_id or ""), None)
        return intent

    async def _account_absorbs(self, canonical: str, side: OrderSide, amount: float) -> bool:
        """Whether a reduce-only order of ``amount`` on ``side`` only shrinks the account.

        Reduce-only is account-net semantics, so it is only honest when the
        account holds at least this much on the side the order closes.
        """

        try:
            observed = await self._venue.get_position(canonical)  # type: ignore[union-attr]
        except Exception:
            logger.warning("%s: could not read the account position", canonical, exc_info=True)
            return False
        if observed is None:
            return False
        closes = (
            ExchangePositionDirection.LONG
            if side is OrderSide.SELL
            else ExchangePositionDirection.SHORT
        )
        return observed.direction is closes and observed.position_amount >= tradable_amount(
            self._venue, canonical, amount
        )

    def _report(self, intent: OrderIntent, canonical: str, missed: Shortfall) -> None:
        key = (canonical, intent.strategy_id or "")
        self._shortfalls[key] = (intent.client_order_id, missed)
        note = f"{missed.value}:{intent.amount:.12g}"
        if self._reported.get(key) == note:
            return
        self._reported[key] = note
        logger.error(
            "%s %s: not sending decrease %s of %g; %s. Close it by hand.",
            canonical,
            intent.strategy_id,
            intent.client_order_id,
            intent.amount,
            "it is below the venue's minimum order quantity"
            if missed is Shortfall.QUANTITY
            else "it is below the venue's minimum order value, and the account does not "
            "hold enough on that side to send it reduce-only",
        )

    def _capacity(self, intent: OrderIntent, canonical: str) -> float:
        """What this strategy still owns on the closing side, less what is on its way out."""

        strategy_id = intent.strategy_id
        if strategy_id is None:
            return intent.amount
        position = self._ledger.position(canonical, strategy_id)
        if position is None:
            return 0.0
        closing_side = OrderSide.SELL if position.side is PositionSide.LONG else OrderSide.BUY
        if intent.side is not closing_side:
            return 0.0
        reserved = quantity_total(
            max(0.0, quantity_difference(order.amount, order.cumulative_filled_quantity))
            for order in self._coordinator.pending_orders(
                canonical,
                strategy_id=strategy_id,
                include_protective=True,
            )
            if order.logical_risk is StrategyRisk.DECREASE and order.side is closing_side
        )
        return max(0.0, quantity_difference(position.current_amount, reserved))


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

"""Durable risk-close intent, executed only through canonical runner admission."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from copy import deepcopy
from datetime import datetime
from typing import Any

from ohlryn.application.live.decrease_admission import StrategyDecreaseAdmission
from ohlryn.application.live.risk import LiveRiskDecision
from ohlryn.application.live.safety import LedgerSafetyRepository
from ohlryn.application.live.tick import CancelOrder, LiveContext, OrderCommand, SubmitOrder
from ohlryn.live import LiveExecutionCoordinator, OrderIntent, OrderSide, StrategyRisk
from ohlryn.live._order_identity import compact_client_order_id
from ohlryn.models.trade import OrderType, PositionSide

_KEY = "ohlryn:live:risk-closures:v1"
Route = Callable[
    [LiveExecutionCoordinator, LedgerSafetyRepository, OrderCommand, datetime], Awaitable[bool]
]


class RiskClosures:
    def __init__(self) -> None:
        self.events: dict[str, dict[str, Any]] = {}
        self.loaded = False
        self.unavailable = False

    async def restore(self, context: LiveContext) -> None:
        if self.loaded:
            return
        self.unavailable = True
        stored = await context.store.get_kv(_KEY)
        if stored is not None:
            if not isinstance(stored, dict):
                raise ValueError("invalid risk closure state")
            for key, event in stored.items():
                if not isinstance(key, str) or not isinstance(event, dict):
                    raise ValueError("invalid risk closure event")
                if not isinstance(event.get("strategy_id"), str) or event.get("status") not in {
                    "queued",
                    "waiting_for_cancellation",
                    "executing",
                    "completed",
                }:
                    raise ValueError("invalid risk closure state")
                datetime.fromisoformat(event["trigger_at"])
                targets = event.get("targets")
                if targets is not None:
                    if not isinstance(targets, list):
                        raise ValueError("invalid risk closure targets")
                    for target in targets:
                        if not isinstance(target, dict) or any(
                            not isinstance(target.get(field), str)
                            for field in ("instrument_id", "entry_at", "client_order_id", "status")
                        ):
                            raise ValueError("invalid risk closure target")
        self.events = stored or {}
        self.loaded = True
        self.unavailable = False

    async def observe(self, decisions: Sequence[LiveRiskDecision], context: LiveContext) -> None:
        await self.restore(context)
        updated = deepcopy(self.events)
        changed = False
        for decision in decisions:
            if not decision.enabled or not decision.should_close:
                continue
            event_id = compact_client_order_id(
                "risk", decision.strategy_id, decision.reference_as_of or decision.as_of
            )
            if event_id not in updated:
                updated[event_id] = {
                    "strategy_id": decision.strategy_id,
                    "trigger_at": decision.as_of.isoformat(),
                    "targets": None,
                    "status": "queued",
                }
                changed = True
        if changed:
            await context.store.set_kv(_KEY, updated)
            self.events = updated

    def blocks_increase(self, strategy_id: str) -> bool:
        return self.unavailable or any(
            event["strategy_id"] == strategy_id and event["status"] != "completed"
            for event in self.events.values()
        )

    async def advance(
        self,
        context: LiveContext,
        coordinator: LiveExecutionCoordinator,
        safety: LedgerSafetyRepository,
        admission: StrategyDecreaseAdmission | None,
        route: Route,
    ) -> None:
        if not context.orders_enabled:
            return
        for event_id, event in self.events.items():
            if event["status"] == "completed":
                continue
            strategy_id = event["strategy_id"]
            increases = [
                order
                for order in coordinator.orders()
                if order.strategy_id == strategy_id
                and order.logical_risk is StrategyRisk.INCREASE
                and (
                    not order.status.is_terminal
                    or coordinator.has_pending_fill_projection(order.client_order_id)
                )
            ]
            for order in increases:
                if not order.status.is_terminal and order.cancel_requested_at is None:
                    await route(
                        coordinator, safety, CancelOrder(order.client_order_id), context.now
                    )
            if increases:
                event["status"] = "waiting_for_cancellation"
                await context.store.set_kv(_KEY, self.events)
                continue
            if event["targets"] is None:
                event["targets"] = [
                    {
                        "instrument_id": trade.pair,
                        "entry_at": trade.entry_date.isoformat(),
                        "client_order_id": compact_client_order_id(
                            event_id, trade.pair, trade.entry_date
                        ),
                        "status": "queued",
                    }
                    for trade in context.ledger.positions_of(strategy_id)
                ]
                # Every target identity is durable before any close transport.
                await context.store.set_kv(_KEY, self.events)
            for target in event["targets"]:
                position = context.ledger.position(target["instrument_id"], strategy_id)
                if position is None or position.entry_date.isoformat() != target["entry_at"]:
                    target["status"] = "completed"
                    continue
                client_id = target["client_order_id"]
                known = coordinator.get_order(client_id)
                if known is not None:
                    target["status"] = (
                        "terminal_with_residual" if known.status.is_terminal else "submitted"
                    )
                    continue
                deferred = (
                    None
                    if admission is None
                    else admission.deferred_request_id(position.pair, strategy_id)
                )
                if deferred == client_id:
                    target["status"] = "deferred"
                    continue
                if target["status"] in {"submitted", "deferred"}:
                    target["status"] = "uncertain"
                if target["status"] in {"uncertain", "rejected", "terminal_with_residual"}:
                    continue
                if deferred is not None:
                    target["status"] = "waiting_for_decrease"
                    continue
                other_decreases = [
                    order
                    for order in coordinator.pending_orders(position.pair, strategy_id=strategy_id)
                    if order.logical_risk is StrategyRisk.DECREASE
                ]
                if other_decreases:
                    target["status"] = "waiting_for_decrease"
                    continue
                intent = OrderIntent(
                    client_id,
                    position.pair,
                    OrderSide.SELL if position.side is PositionSide.LONG else OrderSide.BUY,
                    OrderType.MARKET,
                    position.current_amount,
                    strategy_id=strategy_id,
                    logical_risk=StrategyRisk.DECREASE,
                    tag="cb_close",
                    sizing_leverage=position.leverage,
                )
                # An interruption after this receipt is ambiguous until coordinator
                # or decrease admission proves ownership; it is never re-submitted.
                target["status"] = "uncertain"
                await context.store.set_kv(_KEY, self.events)
                try:
                    routed = await route(coordinator, safety, SubmitOrder(intent), context.now)
                except Exception:
                    pass
                else:
                    target["status"] = (
                        "submitted"
                        if routed
                        else (
                            "deferred"
                            if admission is not None
                            and admission.deferred_request_id(position.pair, strategy_id)
                            == client_id
                            else "rejected"
                        )
                    )
                await context.store.set_kv(_KEY, self.events)
            event["status"] = (
                "completed"
                if all(target["status"] == "completed" for target in event["targets"])
                else "executing"
            )
            await context.store.set_kv(_KEY, self.events)

"""Checkpointed close-first execution of an immutable portfolio target.

This handler only returns commands. The runner's order gate and coordinator
remain the sole transport owner. A phase advances on fills and fresh account
observations, never on the order in which commands were returned.
"""

from __future__ import annotations

import copy
import hashlib
import logging
import math
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from ohlryn.application.live.tick import LiveContext, SubmitOrder
from ohlryn.live import ExecutionStatus, OrderIntent, OrderSide, OrderStatus, StrategyRisk
from ohlryn.live.errors import LiveError
from ohlryn.models.trade import OrderType, PositionSide
from ohlryn.strategy.portfolio import PortfolioTarget, PortfolioTargetError

logger = logging.getLogger("ohlryn.live")


class PortfolioRebalancer:
    def __init__(
        self, strategy_id: str, capital_weight: float, leverage_for: Callable[[str], float]
    ) -> None:
        self.strategy_id = strategy_id
        self.capital_weight = capital_weight
        self.leverage_for = leverage_for
        self.state: dict[str, Any] | None = None
        self._loaded = False
        self._verified_at: datetime | None = None

    async def restore(self, context: LiveContext) -> None:
        if self._loaded:
            return
        state = await context.store.get_kv(self._key)
        if state is not None:
            try:
                if not isinstance(state, dict) or state.get("version") != 1:
                    raise ValueError("unknown checkpoint version")
                if state["phase"] not in {
                    "PREFLIGHT",
                    "PROTECTION",
                    "CLOSE",
                    "REDUCE",
                    "SYNC",
                    "OPEN",
                    "INCREASE",
                    "RECONCILE",
                }:
                    raise ValueError("unknown phase")
                if state["status"] not in {"RUNNING", "INCOMPLETE", "COMPLETE"}:
                    raise ValueError("unknown status")
                if type(state["attempt"]) is not int or state["attempt"] < 0:
                    raise ValueError("invalid attempt")
                if state.get("target_id"):
                    target = PortfolioTarget.parse(state["target"])
                    if (
                        target.strategy_id != self.strategy_id
                        or target.identity != state["target_id"]
                    ):
                        raise ValueError("target identity mismatch")
                    if state["phase"] != "PROTECTION":
                        amounts = state["amounts"]
                        if set(amounts) != {w.instrument_id for w in target.weights} or any(
                            not math.isfinite(v) or v <= 0 for v in amounts.values()
                        ):
                            raise ValueError("invalid target quantities")
                for key in ("retry_at", "prepared_at", "completed_at"):
                    if state.get(key) and datetime.fromisoformat(state[key]).utcoffset() is None:
                        raise ValueError("checkpoint time must be timezone aware")
                if state.get("pending"):
                    pending = self._intent(state["pending"])
                    if (
                        pending.strategy_id != self.strategy_id
                        or not math.isfinite(pending.amount)
                        or pending.amount <= 0
                    ):
                        raise ValueError("invalid pending command")
                    datetime.fromisoformat(state["prepared_at"])
            except (KeyError, TypeError, ValueError) as exc:
                raise PortfolioTargetError(
                    f"unreadable portfolio transaction checkpoint: {exc}"
                ) from exc
            self.state = copy.deepcopy(state)
        self._loaded = True

    @property
    def _key(self) -> str:
        return f"portfolio.execution.v1:{self.strategy_id}"

    async def _save(self, context: LiveContext) -> None:
        await context.store.set_kv(self._key, copy.deepcopy(self.state))

    async def incomplete(self, context: LiveContext, reason: str) -> tuple:
        if self.state is None:
            self.state = {
                "version": 1,
                "target_id": None,
                "phase": "PREFLIGHT",
                "pending": None,
                "attempt": 0,
            }
        self.state.update(
            status="INCOMPLETE",
            reason=reason,
            retry_at=(context.now + timedelta(seconds=60)).isoformat(),
        )
        await self._save(context)
        logger.warning("portfolio %s INCOMPLETE: %s", self.strategy_id, reason)
        return ()

    async def _account(self, context: LiveContext, symbols: set[str]):
        # Compare venue net to *all* ledger owners, not only this strategy on a
        # shared account. A ledger fill alone does not prove venue convergence.
        positions = {p.symbol: p for p in await context.market.get_positions()}
        for symbol in symbols:
            if abs(context.ledger.disagreement(symbol, positions.get(symbol))) > 1e-8:
                raise PortfolioTargetError(f"venue/ledger position mismatch for {symbol}")
        balances = await context.market.get_balance()
        balance = balances.get(context.market.balance_currency)
        if balance is None or not all(
            math.isfinite(v) for v in (balance.total_equity, balance.free, balance.used)
        ):
            raise PortfolioTargetError("fresh account equity and margin are required")
        return balance

    async def halt(self, context: LiveContext, target: PortfolioTarget, reason: str) -> None:
        if self.state is None or self.state.get("target_id") != target.identity:
            self.state = {
                "version": 1,
                "target_id": target.identity,
                "target": target.document(),
                "phase": "PROTECTION",
                "pending": None,
                "attempt": 0,
            }
        self.state["halted"] = True
        await self.incomplete(context, reason)

    def _quantity(self, context: LiveContext, symbol: str, amount: float, price: float) -> float:
        rounded = float(context.market.round_amount(symbol, amount))
        minimum = context.market.get_min_order_quantity(symbol)
        notional = context.market.get_min_notional_value(symbol)
        if (
            not math.isfinite(rounded)
            or rounded <= 0
            or rounded > amount * (1 + 1e-9)
            or (minimum is not None and rounded < minimum)
            or (notional is not None and rounded * price < notional)
        ):
            raise PortfolioTargetError(f"target/order below exchange minimum for {symbol}")
        return rounded

    async def tick(self, context: LiveContext, target: PortfolioTarget) -> tuple[SubmitOrder, ...]:
        try:
            return await self._tick(context, target)
        except (PortfolioTargetError, LiveError, OSError, TimeoutError) as exc:
            return await self.incomplete(context, str(exc))

    async def _tick(self, context: LiveContext, target: PortfolioTarget) -> tuple[SubmitOrder, ...]:
        await self.restore(context)
        state = self.state
        risk_scale = (
            1.0 if context.entry_scales is None else context.entry_scales.get(self.strategy_id, 0.0)
        )
        if (
            state
            and state.get("target_id") == target.identity
            and risk_scale < state.get("risk_scale", 1.0)
        ):
            await self.halt(context, target, "risk scale changed during target")
            return ()
        if not math.isfinite(risk_scale) or not 0 < risk_scale <= 1:
            if state and state.get("target_id") == target.identity:
                await self.halt(context, target, "risk gate interrupted target")
                return ()
            return await self.incomplete(context, "risk gate blocks full target")
        if (
            state
            and state.get("retry_at")
            and context.now < datetime.fromisoformat(state["retry_at"])
        ):
            return ()
        symbols = {w.instrument_id for w in target.weights}
        symbols.update(p.pair for p in context.ledger.positions_of(self.strategy_id))
        if state and state.get("pending"):
            pending = state["pending"]
            order = context.order_book.get(pending["client_order_id"])
            if order is None:
                # The coordinator retires terminal orders. Missing there is
                # not proof that a command has never been sent.
                projection = getattr(context.store, "fill_projection_applied", None)
                full = projection is not None and await projection(
                    event_id="",
                    client_order_id=pending["client_order_id"],
                    cumulative_quantity=pending["amount"],
                )
                trades = await context.store.get_trades(
                    pair=pending["symbol"], strategy_id=self.strategy_id
                )
                unique = {t.id if t.id is not None else id(t): t for t in trades}
                filled = sum(
                    o.amount
                    for t in unique.values()
                    for o in t.orders
                    if o.client_order_id == pending["client_order_id"] and o.is_filled
                )
                full = full or filled >= pending["amount"] - 1e-10
                if not full:
                    observed = await context.market.get_order(
                        pending["symbol"], client_order_id=pending["client_order_id"]
                    )
                    if (
                        observed is None
                        and filled == 0
                        and (
                            context.now - datetime.fromisoformat(state["prepared_at"])
                            < timedelta(seconds=60)
                        )
                    ):
                        return (SubmitOrder(self._intent(pending)),)
                    if (
                        observed is not None
                        and observed.status
                        in (OrderStatus.CANCELED, OrderStatus.EXPIRED, OrderStatus.REJECTED)
                        and math.isclose(filled, observed.exec_qty, abs_tol=1e-10)
                    ):
                        state["pending"] = None
                    return await self.incomplete(
                        context, "missing order identity requires reconciliation"
                    )
            elif not order.status.is_terminal:
                if order.status is ExecutionStatus.PARTIALLY_FILLED:
                    return await self.incomplete(
                        context, "partial fill awaiting terminal confirmation"
                    )
                # Market partials may deliberately be held inside the
                # coordinator until terminal evidence. Pending cannot mean
                # portfolio completion even when no fill quantity is exposed.
                if state.get("reason") != "awaiting terminal fill":
                    state.update(status="INCOMPLETE", reason="awaiting terminal fill")
                    await self._save(context)
                return ()
            if order is not None and context.order_book.has_pending_fill_projection(
                order.client_order_id
            ):
                return ()
            if order is not None and order.status is not ExecutionStatus.FILLED:
                state["pending"] = None
                return await self.incomplete(context, f"order {order.status.value}")
            try:
                await self._account(context, symbols | {pending["symbol"]})
            except PortfolioTargetError as exc:
                return await self.incomplete(context, str(exc))
            state["pending"] = None
            await self._save(context)
        if context.order_book.pending(strategy_id=self.strategy_id):
            return ()
        try:
            if state is None or state.get("target_id") != target.identity:
                balance = await self._account(context, symbols)
                budget = balance.total_equity * self.capital_weight
                # Every owned slot can release its margin. Other strategies'
                # commitments stay unavailable. One scale applies to all slots.
                released = sum(
                    p.current_stake_amount for p in context.ledger.positions_of(self.strategy_id)
                )
                spendable = min(budget * risk_scale, max(0.0, balance.free + released))
                if not math.isfinite(budget) or budget <= 0 or spendable <= 0:
                    raise PortfolioTargetError("no portfolio budget available")
                amounts = {}
                for w in target.weights:
                    price = float(await context.market.get_current_price(w.instrument_id))
                    leverage = self.leverage_for(w.instrument_id)
                    if not math.isfinite(price) or price <= 0 or leverage < 1:
                        raise PortfolioTargetError("invalid portfolio price/leverage")
                    amounts[w.instrument_id] = self._quantity(
                        context, w.instrument_id, spendable * w.weight * leverage / price, price
                    )
                weights = {w.instrument_id: w for w in target.weights}
                for p in context.ledger.positions_of(self.strategy_id):
                    price = float(await context.market.get_current_price(p.pair))
                    if p.pair not in weights or p.side != weights[p.pair].side:
                        self._quantity(context, p.pair, p.current_amount, price)
                    else:
                        delta = abs(p.current_amount - amounts[p.pair])
                        if delta > amounts[p.pair] * target.request.deadband:
                            self._quantity(context, p.pair, delta, price)
                state = {
                    "version": 1,
                    "target_id": target.identity,
                    "target": target.document(),
                    "budget": budget,
                    "scale": spendable / budget,
                    "risk_scale": risk_scale,
                    "amounts": amounts,
                    "phase": "CLOSE",
                    "status": "RUNNING",
                    "pending": None,
                    "attempt": 0,
                    "reason": None,
                    "retry_at": None,
                }
                self.state = state
                await self._save(context)
            if state.get("halted"):
                return ()
            if state.get("completed_at"):
                if not self._matches(context, target):
                    state["halted"] = True
                    return await self.incomplete(
                        context,
                        "completed portfolio changed; a new cycle or operator action is required",
                    )
                if self._verified_at is None or context.now - self._verified_at >= timedelta(
                    seconds=60
                ):
                    await self._account(context, symbols)
                    self._verified_at = context.now
                if state["status"] != "COMPLETE":
                    state.update(status="COMPLETE", reason=None, retry_at=None)
                    await self._save(context)
                return ()
            state.update(status="RUNNING", retry_at=None, reason=None)
            weights = {w.instrument_id: w for w in target.weights}
            amounts = state["amounts"]
            held = {p.pair: p for p in context.ledger.positions_of(self.strategy_id)}
            phase = state["phase"]
            if phase == "CLOSE":
                for pair, p in sorted(held.items()):
                    if pair not in weights or p.side != weights[pair].side:
                        return await self._order(context, pair, p.side, p.current_amount, False)
                state["phase"] = "REDUCE"
                phase = "REDUCE"
            if phase == "REDUCE":
                for pair, p in sorted(held.items()):
                    target_amount = amounts[pair]
                    if p.current_amount > target_amount * (1 + target.request.deadband):
                        return await self._order(
                            context, pair, p.side, p.current_amount - target_amount, False
                        )
                state["phase"] = "SYNC"
                await self._save(context)
                return ()
            # Each subsequent tick reads venue positions and balance again.
            balance = await self._account(context, symbols)
            if phase == "SYNC":
                state["phase"] = "OPEN"
                phase = "OPEN"
            if phase == "OPEN":
                for pair, w in weights.items():
                    if pair not in held:
                        return await self._order(
                            context, pair, w.side, amounts[pair], True, free=balance.free
                        )
                state["phase"] = "INCREASE"
                phase = "INCREASE"
            if phase == "INCREASE":
                for pair, w in weights.items():
                    underweight = held.get(pair)
                    if underweight is not None and underweight.current_amount < amounts[pair] * (
                        1 - target.request.deadband
                    ):
                        return await self._order(
                            context,
                            pair,
                            w.side,
                            amounts[pair] - underweight.current_amount,
                            True,
                            free=balance.free,
                        )
                state["phase"] = "RECONCILE"
            if not self._matches(context, target):
                state["phase"] = "CLOSE"
                return await self.incomplete(context, "final slot/side/size reconciliation failed")
            state.update(status="COMPLETE", completed_at=context.now.isoformat())
            self._verified_at = context.now
            await self._save(context)
            logger.info("portfolio %s COMPLETE: %d slots", self.strategy_id, len(weights))
            return ()
        except (PortfolioTargetError, OSError, TimeoutError) as exc:
            return await self.incomplete(context, str(exc))

    async def _order(
        self,
        context: LiveContext,
        pair: str,
        side: PositionSide,
        amount: float,
        adding: bool,
        *,
        free: float | None = None,
    ):
        assert self.state is not None
        if not context.orders_enabled:
            return ()
        price = float(await context.market.get_current_price(pair))
        amount = self._quantity(context, pair, amount, price)
        leverage = self.leverage_for(pair)
        if free is not None and amount * price / leverage > free + 1e-9:
            return await self.incomplete(context, "margin changed after preflight")
        self.state["attempt"] += 1
        identity = hashlib.sha256(
            f"{self.strategy_id}:{self.state['target_id']}:{self.state['attempt']}".encode()
        ).hexdigest()[:28]
        pending = {
            "client_order_id": f"ohp_{identity}",
            "symbol": pair,
            "side": (
                OrderSide.BUY if (side is PositionSide.LONG) == adding else OrderSide.SELL
            ).value,
            "amount": amount,
            "strategy_id": self.strategy_id,
            "logical_risk": (StrategyRisk.INCREASE if adding else StrategyRisk.DECREASE).value,
            "sizing_leverage": int(leverage),
        }
        self.state["pending"] = pending
        self.state["prepared_at"] = context.now.isoformat()
        await self._save(context)
        return (SubmitOrder(self._intent(pending)),)

    def _matches(self, context: LiveContext, target: PortfolioTarget) -> bool:
        assert self.state is not None
        held = {p.pair: p for p in context.ledger.positions_of(self.strategy_id)}
        amounts = self.state["amounts"]
        return set(held) == set(amounts) and all(
            held[w.instrument_id].side == w.side
            and abs(held[w.instrument_id].current_amount - amounts[w.instrument_id])
            <= amounts[w.instrument_id] * target.request.deadband + 1e-10
            for w in target.weights
        )

    @staticmethod
    def _intent(pending: dict[str, Any]) -> OrderIntent:
        return OrderIntent(
            **{
                **pending,
                "side": OrderSide(pending["side"]),
                "logical_risk": StrategyRisk(pending["logical_risk"]),
            },
            order_type=OrderType.MARKET,
            tag="portfolio_rebalance",
        )

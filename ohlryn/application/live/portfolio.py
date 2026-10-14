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
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Any

from ohlryn.application.live.bot_config import PortfolioLimitOrders
from ohlryn.application.live.handler import LiveContext, SubmitOrder
from ohlryn.live import ExecutionStatus, OrderIntent, OrderSide, StrategyRisk
from ohlryn.live.errors import LiveError
from ohlryn.models.trade import OrderType, PositionEffect, PositionSide, Trade
from ohlryn.strategy.portfolio import PortfolioTarget, PortfolioTargetError
from ohlryn.strategy.quantity import admit_quantity, dust_record, quantity_delta, slot_quantity

logger = logging.getLogger("ohlryn.live")


class PortfolioRebalancer:
    def __init__(
        self,
        strategy_id: str,
        capital_weight: float,
        leverage_for: Callable[[str], float],
        *,
        limit_orders: PortfolioLimitOrders | None = None,
    ) -> None:
        self.strategy_id = strategy_id
        self.capital_weight = capital_weight
        self.leverage_for = leverage_for
        #: How orders are quoted on a venue that takes no market order, or
        #: ``None`` where they go at market.
        self.limit_orders = limit_orders
        self.state: dict[str, Any] | None = None
        self._loaded = False
        self._verified_at: datetime | None = None
        self._reservation_basis: dict[str, Any] | None = None

    async def restore(self, context: LiveContext) -> None:
        if self._loaded:
            return
        state = await context.store.get_kv(self._key)
        legacy = False
        if state is None:
            state = await context.store.get_kv(f"portfolio.execution.v1:{self.strategy_id}")
            legacy = state is not None
        if state is not None:
            try:
                if not isinstance(state, dict):
                    raise ValueError("portfolio checkpoint must be an object")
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
                entries = (
                    [state["pending"]]
                    if legacy and state.get("pending")
                    else state.get("orders", [])
                )
                for entry in entries:
                    pending = self._intent(entry)
                    if (
                        pending.strategy_id != self.strategy_id
                        or not math.isfinite(pending.amount)
                        or pending.amount <= 0
                    ):
                        raise ValueError("invalid planned command")
                    if not legacy and entry["status"] not in {
                        "planned",
                        "submitting",
                        "accepted",
                        "ambiguous",
                        "blocked",
                        "filled",
                        "rejected",
                        "canceled",
                        "expired",
                    }:
                        raise ValueError("invalid planned command status")
                if len({e["client_order_id"] for e in entries}) != len(entries):
                    raise ValueError("duplicate planned identity")
            except (KeyError, TypeError, ValueError) as exc:
                raise PortfolioTargetError(
                    f"unreadable portfolio transaction checkpoint: {exc}"
                ) from exc
            self.state = copy.deepcopy({k: v for k, v in state.items() if k != "version"})
            if legacy:
                self.state["notifications_enabled"] = False
                pending = self.state.pop("pending", None)
                self.state["orders"] = []
                if pending:
                    # A v1 pending identity might already have crossed transport.
                    # Absence from the recovered coordinator is never proof of unsent.
                    phase_id = f"legacy:{self.state['attempt']}"
                    self.state["phase_id"] = phase_id
                    self.state["orders"].append(
                        {
                            **pending,
                            "phase": self.state["phase"],
                            "phase_id": phase_id,
                            "status": "ambiguous",
                            "reserved_margin": 0.0,
                            "filled_quantity": 0.0,
                        }
                    )
                await self._save(context)
        self._loaded = True

    @property
    def _key(self) -> str:
        return f"portfolio.execution.v2:{self.strategy_id}"

    async def _save(self, context: LiveContext) -> None:
        if self.state is not None:
            self.state["strategy_id"] = self.strategy_id
            entries = self.state.get("orders", [])
            self.state["progress"] = {
                "planned": len(entries),
                "unsent": sum(
                    e["status"] in ("planned", "blocked") and not e.get("retired") for e in entries
                ),
                "accepted": sum(e["status"] == "accepted" for e in entries),
                "filled": sum(e["status"] == "filled" for e in entries),
                "failed": sum(
                    e["status"] in ("rejected", "canceled", "expired", "ambiguous", "blocked")
                    and not e.get("requoted")
                    for e in entries
                ),
                "unfinished_symbols": sorted(
                    {
                        e["symbol"]
                        for e in entries
                        if e["status"] != "filled" and not e.get("retired")
                    }
                ),
            }
        values = {
            self._key: copy.deepcopy(self.state),
            # Old engines reject unknown phases before any order can be returned.
            f"portfolio.execution.v1:{self.strategy_id}": {
                "phase": "MIGRATED_V2",
                "status": "INCOMPLETE",
                "attempt": 0,
            },
        }
        if self.state:
            values[
                f"portfolio.result:{self.strategy_id}:{self.state.get('target_id') or 'preflight'}"
            ] = copy.deepcopy(self.state)
            for entry in self.state.get("orders", []):
                values[f"portfolio.order:{entry['client_order_id']}"] = {
                    "strategy_id": self.strategy_id,
                    "target_id": self.state["target_id"],
                    "phase": entry["phase"],
                    "phase_id": entry["phase_id"],
                    "summary": bool(self.state.get("notifications_enabled")),
                }
        save = getattr(context.store, "set_kv_many", None)
        if not callable(save):
            raise PortfolioTargetError("portfolio execution requires atomic checkpoint storage")
        await save(values)

    async def incomplete(self, context: LiveContext, reason: str) -> tuple:
        if self.state is None:
            self.state = {
                "target_id": None,
                "phase": "PREFLIGHT",
                "orders": [],
                "attempt": 0,
                "notifications_enabled": True,
            }
        self.state.update(
            status="INCOMPLETE",
            reason=reason,
            retry_at=(context.now + timedelta(seconds=60)).isoformat(),
        )
        await self._result_snapshot(context)
        await self._save(context)
        logger.warning("portfolio %s INCOMPLETE: %s", self.strategy_id, reason)
        return ()

    async def _account(self, context: LiveContext, symbols: set[str]):
        # Compare venue net to *all* ledger owners, not only this strategy on a
        # shared account. A ledger fill alone does not prove venue convergence.
        observed = {p.symbol: p for p in await context.market.get_positions()}
        positions = {
            symbol: observed.get(symbol) or observed.get(context.market.clean_symbol(symbol))
            for symbol in symbols
        }
        for symbol in symbols:
            if abs(context.ledger.external_residual(symbol, positions.get(symbol))) > 1e-8:
                raise PortfolioTargetError(f"venue/ledger position mismatch for {symbol}")
        balances = await context.market.get_balance()
        balance = balances.get(context.market.balance_currency)
        if balance is None or not all(
            math.isfinite(v) for v in (balance.total_equity, balance.free, balance.used)
        ):
            raise PortfolioTargetError("fresh account equity and margin are required")
        pending_margin = Decimal(0)
        margins = {}
        other_margin = Decimal(0)
        other_orders = {}
        for order in context.order_book.pending():
            if order.logical_risk is StrategyRisk.DECREASE:
                continue
            price = float(await context.market.get_current_price(order.symbol))
            leverage = order.sizing_leverage or 1
            if not math.isfinite(price) or price <= 0 or leverage < 1:
                raise PortfolioTargetError("invalid pending margin reservation")
            outstanding = max(0.0, self._delta(order.amount, order.cumulative_filled_quantity))
            margin = Decimal(str(outstanding)) * Decimal(str(price)) / Decimal(str(leverage))
            pending_margin += margin
            if order.strategy_id == self.strategy_id and order.cancel_requested_at is None:
                margins[order.client_order_id] = margin
            else:
                other_margin += margin
                other_orders[order.client_order_id] = float(margin)
        # Attribute venue-used margin to positions first. The remainder already
        # reserves pending orders across ALL owners, so subtract only the part
        # not reflected in free. Independent owner reservations cannot be credit.
        # Entry-cost initial_margin is not the current requirement. Only the
        # connector's explicit linear current-margin evidence can establish
        # which part of used already reserves pending orders. Unknown position
        # margin keeps reservations rather than manufacturing buying power.
        known = all(
            p.releasable_margin is not None
            and math.isfinite(p.releasable_margin)
            and p.releasable_margin >= 0
            for p in observed.values()
        )
        position_margin = sum(
            (
                Decimal(str(p.releasable_margin))
                for p in observed.values()
                if p.releasable_margin is not None
            ),
            Decimal(0),
        )
        fingerprint = {
            symbol: [
                p.position_amount,
                p.direction.value,
                p.mark_price,
                p.leverage,
                p.initial_margin,
                p.unrealized_pnl,
                p.releasable_margin,
            ]
            for symbol, p in observed.items()
        }
        reflected = (
            max(Decimal(0), Decimal(str(balance.used)) - position_margin) if known else Decimal(0)
        )
        if self.state and self.state.get("phase_id"):
            previous = self.state.get("reservation_observation") or self.state.get(
                "reservation_basis"
            )
            credits = {
                identity: min(Decimal(str(value)), margins[identity])
                for identity, value in self.state.get("reservation_reflected", {}).items()
                if identity in margins
            }
            other_unknown = other_margin
            if known:
                # Only full aggregate coverage proves EVERY identity reserved.
                # Partial coverage may all belong to other owners; never carry
                # an arbitrary slice of it as confirmed own-order credit.
                if reflected >= pending_margin:
                    credits = dict(margins)
                other_unknown = max(
                    Decimal(0),
                    other_margin - max(Decimal(0), reflected - sum(margins.values(), Decimal(0))),
                )
            elif previous and previous["positions"] == fingerprint:
                change = Decimal(str(balance.used)) - Decimal(str(previous["used"]))
                prior_other = previous.get("other_orders", {})
                added_other = sum(
                    (
                        max(
                            Decimal(0),
                            Decimal(str(value)) - Decimal(str(prior_other.get(identity, 0))),
                        )
                        for identity, value in other_orders.items()
                    ),
                    Decimal(0),
                )
                potential_other = min(
                    other_margin,
                    Decimal(str(previous.get("other_unreflected", other_margin))) + added_other,
                )
                other_unknown = potential_other
                if change > 0:
                    # Delayed reflection of another owner's ACK gets first
                    # claim on new used margin. Only the excess can prove ours.
                    competing = min(change, potential_other)
                    change -= competing
                    other_unknown = max(Decimal(0), potential_other - competing)
                if change > 0:
                    for identity, margin in margins.items():
                        grant = min(change, margin - credits.get(identity, Decimal(0)))
                        credits[identity] = credits.get(identity, Decimal(0)) + grant
                        change -= grant
                elif change < 0:
                    # A reservation release cannot keep spending its old credit.
                    for identity in reversed(credits):
                        reduction = min(-change, credits[identity])
                        credits[identity] -= reduction
                        change += reduction
                reflected = sum(credits.values(), Decimal(0))
            else:
                # Normal fills may change positions. Keep earlier confirmed ACK
                # credit, but never turn that position change into new credit.
                reflected = sum(credits.values(), Decimal(0))
            self.state["reservation_reflected"] = {k: float(v) for k, v in credits.items()}
            self.state["reservation_observation"] = {
                "used": balance.used,
                "positions": fingerprint,
                "other_unreflected": float(other_unknown),
                "other_orders": other_orders,
            }
        other_unknown_basis = (
            max(
                Decimal(0),
                other_margin - max(Decimal(0), reflected - sum(margins.values(), Decimal(0))),
            )
            if known
            else other_margin
        )
        self._reservation_basis = {
            "used": balance.used,
            "positions": fingerprint,
            "other_unreflected": float(other_unknown_basis),
            "other_orders": other_orders,
        }
        unreflected = max(Decimal(0), pending_margin - reflected)
        return replace(
            balance, free=max(0.0, float(Decimal(str(balance.free)) - unreflected))
        ), positions

    async def halt(self, context: LiveContext, target: PortfolioTarget, reason: str) -> None:
        if self.state is None or self.state.get("target_id") != target.identity:
            self.state = {
                "target_id": target.identity,
                "target": target.document(),
                "phase": "PROTECTION",
                "notifications_enabled": True,
                "orders": [],
                "attempt": 0,
            }
        self.state["halted"] = True
        await self.incomplete(context, reason)

    def _quantity(
        self,
        context: LiveContext,
        symbol: str,
        amount: float,
        price: float,
        *,
        allow_dust: bool = False,
    ) -> float:
        rounded = float(context.market.round_amount_down(symbol, amount))
        minimum = context.market.get_min_order_quantity(symbol)
        notional = context.market.get_min_notional_value(symbol)
        try:
            return admit_quantity(amount, rounded, price, minimum, notional, allow_dust=allow_dust)
        except PortfolioTargetError as exc:
            raise PortfolioTargetError(f"{exc} for {symbol}") from exc

    async def tick(
        self, context: LiveContext, target: PortfolioTarget, *, allow_start: bool = True
    ) -> tuple[SubmitOrder, ...]:
        try:
            return await self._tick(context, target, allow_start=allow_start)
        except (PortfolioTargetError, LiveError, OSError, TimeoutError) as exc:
            return await self.incomplete(context, str(exc))

    async def _tick(
        self, context: LiveContext, target: PortfolioTarget, *, allow_start: bool
    ) -> tuple[SubmitOrder, ...]:
        await self.restore(context)
        state = self.state
        if not allow_start and (state is None or state.get("target_id") != target.identity):
            return ()
        same_target = state is not None and state.get("target_id") == target.identity
        if (
            state
            and same_target
            and state.get("retry_at")
            and context.now < datetime.fromisoformat(state["retry_at"])
        ):
            return ()
        if state and same_target and state.get("halted"):
            return ()
        symbols = {w.instrument_id for w in target.weights}
        symbols.update(p.pair for p in context.ledger.positions_of(self.strategy_id))
        if state and state.get("phase_id") and not state.get("halted"):
            commands = await self._settle(context)
            if commands is not None:
                return commands
        if context.order_book.pending(strategy_id=self.strategy_id):
            return ()
        try:
            if state is None or state.get("target_id") != target.identity:
                balance, positions = await self._account(context, symbols)
                budget = balance.total_equity * self.capital_weight
                # Every owned slot can release its margin. Other strategies'
                # commitments stay unavailable. One scale applies to all slots.
                released = 0.0
                for owned_position in context.ledger.positions_of(self.strategy_id):
                    if any(
                        p.side != owned_position.side
                        for p in context.ledger.positions(owned_position.pair)
                    ):
                        raise PortfolioTargetError(
                            "opposing owners cannot share portfolio margin credit"
                        )
                    observed = positions[owned_position.pair]
                    if observed is None or observed.releasable_margin is None:
                        released += owned_position.current_stake_amount
                        continue
                    credit = observed.releasable_margin
                    if not math.isfinite(credit) or credit < 0 or observed.position_amount <= 0:
                        raise PortfolioTargetError("invalid releasable position margin")
                    released += credit * min(
                        1.0, self._held_amount(owned_position) / observed.position_amount
                    )
                investment = sum(w.weight for w in target.weights)
                spendable = min(
                    budget,
                    max(0.0, balance.free + released) / investment if investment else budget,
                )
                if not math.isfinite(budget) or budget <= 0 or (target.weights and spendable <= 0):
                    raise PortfolioTargetError("no portfolio budget available")
                amounts = {}
                allocated = Decimal(0)
                for w in target.weights:
                    price = float(await context.market.get_current_price(w.instrument_id))
                    leverage = self.leverage_for(w.instrument_id)
                    if not math.isfinite(price) or price <= 0 or leverage < 1:
                        raise PortfolioTargetError("invalid portfolio price/leverage")
                    price = self._cost_price(context, w.instrument_id, w.side, price)
                    slot_budget = Decimal(str(spendable)) * Decimal(str(w.weight))
                    amount = slot_quantity(spendable, w.weight, leverage, price)
                    quantity = self._quantity(context, w.instrument_id, amount, price)
                    cost = Decimal(str(quantity)) * Decimal(str(price)) / Decimal(str(leverage))
                    if cost > slot_budget:
                        raise PortfolioTargetError("normalized quantity exceeds slot budget")
                    allocated += cost
                    amounts[w.instrument_id] = quantity
                if allocated > Decimal(str(spendable)):
                    raise PortfolioTargetError("normalized quantities exceed portfolio budget")
                weights = {w.instrument_id: w for w in target.weights}
                for p in context.ledger.positions_of(self.strategy_id):
                    price = float(await context.market.get_current_price(p.pair))
                    if p.pair not in weights or p.side != weights[p.pair].side:
                        self._quantity(context, p.pair, self._held_amount(p), price)
                    else:
                        delta = abs(self._delta(self._held_amount(p), amounts[p.pair]))
                        if delta:
                            self._quantity(context, p.pair, delta, price, allow_dust=True)
                state = {
                    "target_id": target.identity,
                    "target": target.document(),
                    "budget": budget,
                    "equity": balance.total_equity,
                    "dust": {},
                    "scale": spendable / budget,
                    "amounts": amounts,
                    "phase": "CLOSE",
                    "status": "RUNNING",
                    "orders": [],
                    "attempt": 0,
                    "reason": None,
                    "retry_at": None,
                    "started_at": context.now.isoformat(),
                    "notifications_enabled": True,
                }
                self.state = state
                await self._save(context)
            if state.get("halted"):
                return ()
            if state.get("completed_at"):
                if not await self._matches(context, target):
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
                specs = [
                    (pair, p.side, self._held_amount(p), False)
                    for pair, p in sorted(held.items())
                    if pair not in weights or p.side != weights[pair].side
                ]
                if specs:
                    return await self._plan(context, specs)
                state["phase"] = "REDUCE"
                phase = "REDUCE"
            if phase == "REDUCE":
                specs = []
                for pair, p in sorted(held.items()):
                    target_amount = amounts[pair]
                    delta = self._delta(self._held_amount(p), target_amount)
                    if delta > 0:
                        price = float(await context.market.get_current_price(pair))
                        quantity = self._quantity(context, pair, delta, price, allow_dust=True)
                        if quantity:
                            specs.append((pair, p.side, quantity, False))
                if specs:
                    return await self._plan(context, specs)
                state["phase"] = "SYNC"
                await self._save(context)
                return ()
            # Each subsequent tick reads venue positions and balance again.
            balance, positions = await self._account(context, symbols)
            if phase == "SYNC":
                required = Decimal(0)
                for pair in amounts:
                    missing = self._delta(
                        amounts[pair], self._held_amount(held[pair]) if pair in held else 0.0
                    )
                    if missing > 0:
                        price = self._cost_price(
                            context,
                            pair,
                            weights[pair].side,
                            float(await context.market.get_current_price(pair)),
                        )
                        quantity = self._quantity(
                            context, pair, missing, price, allow_dust=pair in held
                        )
                        required += (
                            Decimal(str(quantity))
                            * Decimal(str(price))
                            / Decimal(str(self.leverage_for(pair)))
                        )
                if required > Decimal(str(balance.free)):
                    return await self.incomplete(
                        context, "fresh margin cannot fund remaining target"
                    )
                state["phase"] = "OPEN"
                phase = "OPEN"
            if phase == "OPEN":
                specs = [
                    (pair, w.side, amounts[pair], True)
                    for pair, w in weights.items()
                    if pair not in held
                ]
                if specs:
                    return await self._plan(context, specs, balance=balance)
                state["phase"] = "INCREASE"
                phase = "INCREASE"
            if phase == "INCREASE":
                specs = []
                for pair, w in weights.items():
                    underweight = held.get(pair)
                    if underweight is not None:
                        delta = self._delta(amounts[pair], self._held_amount(underweight))
                        if delta > 0:
                            price = float(await context.market.get_current_price(pair))
                            quantity = self._quantity(context, pair, delta, price, allow_dust=True)
                            if quantity:
                                specs.append((pair, w.side, quantity, True))
                if specs:
                    return await self._plan(context, specs, balance=balance)
                state["phase"] = "RECONCILE"
            if not await self._matches(context, target):
                state["phase"] = "CLOSE"
                return await self.incomplete(context, "final slot/side/size reconciliation failed")
            state.update(status="COMPLETE", completed_at=context.now.isoformat())
            self._verified_at = context.now
            await self._result_snapshot(context)
            await self._save(context)
            logger.info("portfolio %s COMPLETE: %d slots", self.strategy_id, len(weights))
            return ()
        except (PortfolioTargetError, OSError, TimeoutError) as exc:
            return await self.incomplete(context, str(exc))

    @staticmethod
    def _delta(left: float, right: float) -> float:
        # Lot-aligned decimal quantities must not lose one lot when a binary
        # subtraction such as 1.2 - 1.0 is subsequently rounded down.
        return quantity_delta(left, right)

    @staticmethod
    def _held_amount(position: Trade) -> float:
        # Reconstruct the lot quantity from fills, not repeated binary arithmetic
        # (e.g. 0.8 - 0.7). Rows written before Trade summed fills in decimal
        # still hold the binary result, so either total confirms the history.
        if not any(
            o.is_filled and o.position_effect is PositionEffect.OPEN for o in position.orders
        ):
            return position.current_amount
        amount = Decimal(str(position.amount))
        recorded = position.amount
        for order in position.orders:
            if not order.is_filled:
                continue
            if order.position_effect is PositionEffect.ADD:
                amount += Decimal(str(order.amount))
                recorded += order.amount
            elif order.position_effect in (PositionEffect.REDUCE, PositionEffect.CLOSE):
                amount -= Decimal(str(order.amount))
                recorded -= order.amount
        decimal_amount = float(amount)
        current = position.current_amount
        if current in (recorded, decimal_amount):
            return decimal_amount
        # Legacy fills can differ from the lot-aligned current quantity by a
        # few float steps. Preserve current in that case: flooring a noisy
        # history total just below it could otherwise leave an entire lot.
        if math.isfinite(current) and any(
            math.isfinite(total)
            and abs(current - total) <= 4 * max(math.ulp(current), math.ulp(total))
            for total in (recorded, decimal_amount)
        ):
            return current
        raise PortfolioTargetError(f"incomplete fill history for {position.pair}")

    async def _result_snapshot(self, context: LiveContext) -> None:
        assert self.state is not None
        await self._settle_for_admission(context)
        held = []
        unrealized = 0.0
        marks_known = True
        for trade in context.ledger.positions_of(self.strategy_id):
            try:
                price = float(await context.market.get_current_price(trade.pair))
                if not math.isfinite(price) or price <= 0:
                    raise ValueError("invalid mark")
                unrealized += trade.calculate_unrealized_pnl(price)
            except Exception:
                marks_known = False
            held.append(
                {
                    "trade_id": trade.id,
                    "symbol": trade.pair,
                    "side": trade.side.value,
                    "amount": trade.current_amount,
                }
            )
        self.state["result_snapshot"] = {
            "captured_at": context.now.isoformat(),
            "held": held,
            "unrealized_pnl": unrealized if marks_known else None,
        }

    async def _marked_margin(self, context: LiveContext) -> Decimal:
        marked = Decimal(0)
        for p in context.ledger.positions_of(self.strategy_id):
            price = float(await context.market.get_current_price(p.pair))
            if not math.isfinite(price) or price <= 0:
                raise PortfolioTargetError("invalid portfolio mark")
            marked += (
                Decimal(str(self._held_amount(p)))
                * Decimal(str(price))
                / Decimal(str(self.leverage_for(p.pair)))
            )
        return marked

    async def _plan(self, context: LiveContext, specs, *, balance=None):
        assert self.state is not None
        if not context.orders_enabled:
            return ()
        entries = []
        reserve = Decimal(0)
        marked = await self._marked_margin(context)
        headroom = max(Decimal(0), Decimal(str(self.state["budget"])) - marked)
        phase_id = f"{self.state['phase']}:{self.state['attempt'] + 1}"
        if self.limit_orders is not None:
            # A held order is let go and planned again (`_settle`), and what
            # holds it is the refusal in front of it. Planned in the same order,
            # an instrument the venue keeps refusing -- a halted ticker -- would
            # hold the rest of its phase for ever, a close included. So what
            # was refused or blocked most recently goes last: two that are both
            # refused take turns in front, rather than the one refused for good
            # holding back one that was refused only once.
            stuck = {
                e["symbol"]: index
                for index, e in enumerate(self.state.get("orders", []))
                if e["status"] in ("rejected", "blocked")
            }
            specs = sorted(specs, key=lambda spec: stuck.get(spec[0], -1))
        for pair, side, amount, adding in specs:
            price = float(await context.market.get_current_price(pair))
            leverage = self.leverage_for(pair)
            order_side = OrderSide.BUY if (side is PositionSide.LONG) == adding else OrderSide.SELL
            limit = self._limit_price(context, pair, order_side, price)
            if adding:
                price = self._cost_price(context, pair, side, price)
                amount = min(
                    amount,
                    slot_quantity(float(max(Decimal(0), headroom - reserve)), 1, leverage, price),
                )
            amount = self._quantity(context, pair, amount, price)
            margin = (
                Decimal(str(amount)) * Decimal(str(price)) / Decimal(str(leverage))
                if adding
                else Decimal(0)
            )
            reserve += margin
            self.state["attempt"] += 1
            identity = hashlib.sha256(
                f"{self.strategy_id}:{self.state['target_id']}:{self.state['attempt']}".encode()
            ).hexdigest()[:28]
            quoting: dict[str, Any] = {}
            if limit is not None:
                assert self.limit_orders is not None
                quoting = {
                    "order_type": OrderType.LIMIT.value,
                    "price": limit,
                    "timeout_seconds": self.limit_orders.requote_seconds,
                    # Which quote of this instrument's side this is. Counted off
                    # the checkpoint, so a restart resumes the count.
                    "quote": 1
                    + sum(
                        1
                        for e in self.state.get("orders", [])
                        if e["symbol"] == pair
                        and e["side"] == order_side.value
                        and e.get("requoted")
                    ),
                }
            entries.append(
                {
                    "client_order_id": f"ohp_{identity}",
                    "symbol": pair,
                    "side": order_side.value,
                    "amount": amount,
                    "strategy_id": self.strategy_id,
                    "logical_risk": (
                        StrategyRisk.INCREASE if adding else StrategyRisk.DECREASE
                    ).value,
                    "sizing_leverage": int(leverage),
                    "phase": self.state["phase"],
                    "phase_id": phase_id,
                    "status": "planned",
                    "reserved_margin": float(margin),
                    "filled_quantity": 0.0,
                    **quoting,
                }
            )
        marked = await self._marked_margin(context)
        if reserve and (
            balance is None
            or reserve > Decimal(str(balance.free))
            or marked + reserve > Decimal(str(self.state["budget"]))
        ):
            return await self.incomplete(context, "margin changed after preflight")
        self.state.update(
            phase_id=phase_id,
            prepared_at=context.now.isoformat(),
            reservation_used=0.0 if balance is None else balance.used,
            reservation_held=float(marked),
            phase_funding=None if balance is None else balance.free,
            reservation_basis=copy.deepcopy(self._reservation_basis),
        )
        self.state.setdefault("orders", []).extend(entries)
        await self._save(context)
        return tuple(SubmitOrder(self._intent(e)) for e in entries)

    def _active_orders(self):
        assert self.state is not None
        return [
            e
            for e in self.state.get("orders", [])
            if e["phase_id"] == self.state.get("phase_id") and not e.get("retired")
        ]

    async def _settle(self, context: LiveContext):
        """Observe authoritative fill evidence; return None only at the barrier."""
        assert self.state is not None
        waiting = False
        failed = None
        exhausted: list[dict[str, Any]] = []
        for entry in self._active_orders():
            order = context.order_book.get(entry["client_order_id"])
            if order is not None:
                entry["filled_quantity"] = order.cumulative_filled_quantity
                if context.order_book.has_pending_fill_projection(order.client_order_id):
                    waiting = True
                    continue
                if not order.status.is_terminal:
                    entry["status"] = (
                        "ambiguous" if order.status is ExecutionStatus.SUBMITTING else "accepted"
                    )
                    waiting = True
                    continue
                entry["status"] = order.status.value
                if self._unfilled_quote(entry, order.status):
                    # Withdrawn at its deadline with the book not reached: what
                    # it did not fill is planned again, from the price then, once
                    # this phase's other orders have settled.
                    assert self.limit_orders is not None
                    if entry["quote"] >= self.limit_orders.max_quotes:
                        exhausted.append(entry)
                    else:
                        entry.update(retired=True, requoted=True, reserved_margin=0.0)
                elif order.status is not ExecutionStatus.FILLED:
                    failed = f"order {order.status.value}"
                continue
            if entry["status"] in ("planned", "blocked"):
                continue
            trades = await context.store.get_trades(
                pair=entry["symbol"], strategy_id=self.strategy_id
            )
            unique = {t.id if t.id is not None else id(t): t for t in trades}
            filled = sum(
                o.amount
                for t in unique.values()
                for o in t.orders
                if o.client_order_id == entry["client_order_id"] and o.is_filled
            )
            projection = getattr(context.store, "fill_projection_applied", None)
            full = projection is not None and await projection(
                event_id="",
                client_order_id=entry["client_order_id"],
                cumulative_quantity=entry["amount"],
            )
            if full or filled >= entry["amount"] - 1e-10:
                entry.update(status="filled", filled_quantity=entry["amount"])
            else:
                # A transport attempt must be recovered by the coordinator.
                # Never replace or resend an ambiguous identity from the plan.
                failed = "missing order identity requires reconciliation"
        await self._save(context)
        if exhausted:
            # A price that keeps leaving is not chased further. Stopped rather
            # than retried at the next candle: what is held is now part-way to
            # the target, and an operator decides what comes next.
            self.state["halted"] = True
            return await self.incomplete(
                context,
                f"limit orders unfilled after {exhausted[0]['quote']} quotes: "
                + ", ".join(sorted(e["symbol"] for e in exhausted)),
            )
        if failed:
            failures = [
                e
                for e in self._active_orders()
                if e["status"] in ("rejected", "canceled", "expired")
            ]
            known = set(self.state.get("reported_failures", []))
            if not failures or any(e["client_order_id"] not in known for e in failures):
                self.state["reported_failures"] = sorted(
                    known | {e["client_order_id"] for e in failures}
                )
                return await self.incomplete(context, failed)
            if waiting:
                return ()
            # Confirmed failures release only their own unfilled reservations.
            # Saved unsent identities survive; a later diff retries failed slots.
            for entry in failures:
                entry.update(retired=True, reserved_margin=0.0)
        if any(e["status"] in ("ambiguous", "submitting") for e in self._active_orders()):
            return ()
        unsent = [e for e in self._active_orders() if e["status"] in ("planned", "blocked")]
        if unsent and self.limit_orders is not None:
            # Held while an earlier order of the phase was answered, which can
            # be minutes: its price and the size funded at that price are both
            # stale. Never sent, so it is let go and the phase planned again
            # from the account and the price then, once the rest has settled.
            for entry in unsent:
                entry["retired"] = True
            await self._save(context)
            unsent = []
        if unsent:
            return tuple(SubmitOrder(self._intent(e)) for e in unsent)
        if waiting:
            return ()
        await self._account(
            context, {e["symbol"] for e in self._active_orders()} | set(self.state["amounts"])
        )
        self.state.pop("phase_id", None)
        await self._save(context)
        return None

    async def prepare_submission(self, context: LiveContext, identity: str) -> bool | None:
        if self.state is None:
            return None
        entry = next((e for e in self._active_orders() if e["client_order_id"] == identity), None)
        if entry is None:
            return None
        if self.state.get("halted") or entry["status"] not in ("planned", "blocked"):
            return False
        try:
            # Re-observe ACK/fill effects before every sequential submission.
            await self._settle_for_admission(context)
            if entry["logical_risk"] == StrategyRisk.INCREASE.value:
                symbols = set(self.state["amounts"]) | {
                    p.pair for p in context.ledger.positions_of(self.strategy_id)
                }
                balance, _ = await self._account(context, symbols)
                marked = await self._marked_margin(context)
                sent = Decimal(0)
                unsent = Decimal(0)
                for other in self._active_orders():
                    if other["status"] in ("filled", "rejected", "canceled", "expired"):
                        continue
                    price = float(await context.market.get_current_price(other["symbol"]))
                    missing = max(0.0, self._delta(other["amount"], other["filled_quantity"]))
                    margin = (
                        Decimal(str(missing))
                        * Decimal(str(price))
                        / Decimal(str(other["sizing_leverage"]))
                    )
                    other["reserved_margin"] = float(margin)
                    if other["status"] in ("planned", "blocked"):
                        unsent += margin
                    else:
                        sent += margin
                phase_cost = Decimal(0)
                for planned in self._active_orders():
                    if planned["logical_risk"] != StrategyRisk.INCREASE.value or planned.get(
                        "retired"
                    ):
                        continue
                    price = float(await context.market.get_current_price(planned["symbol"]))
                    phase_cost += (
                        Decimal(str(planned["amount"]))
                        * Decimal(str(price))
                        / Decimal(str(planned["sizing_leverage"]))
                    )
                if self.state.get("phase_funding") is not None and phase_cost > Decimal(
                    str(self.state["phase_funding"])
                ):
                    raise PortfolioTargetError("phase margin changed after preflight")
                if unsent > Decimal(str(balance.free)) or marked + unsent + sent > Decimal(
                    str(self.state["budget"])
                ):
                    raise PortfolioTargetError("margin changed after preflight")
            entry["status"] = "submitting"
            await self._save(context)
            return True
        except (PortfolioTargetError, LiveError, OSError, TimeoutError) as exc:
            entry["status"] = "blocked"
            await self.incomplete(context, str(exc))
            return False

    async def _settle_for_admission(self, context: LiveContext) -> None:
        for entry in self._active_orders():
            order = context.order_book.get(entry["client_order_id"])
            if order is not None:
                entry["filled_quantity"] = order.cumulative_filled_quantity
                if order.status.is_terminal:
                    entry["status"] = order.status.value
                elif order.status is not ExecutionStatus.SUBMITTING:
                    entry["status"] = "accepted"

    async def submission_result(self, context: LiveContext, identity: str) -> bool:
        assert self.state is not None
        entry = next(e for e in self._active_orders() if e["client_order_id"] == identity)
        order = context.order_book.get(identity)
        if order is None:
            entry["status"] = "blocked"
            reason = "order admission blocked before transport"
        elif order.status is ExecutionStatus.SUBMITTING:
            entry["status"] = "ambiguous"
            reason = "order submission ambiguous; reconciliation required"
        elif order.status.is_terminal and order.status is not ExecutionStatus.FILLED:
            entry["status"] = order.status.value
            reason = f"order {order.status.value}"
        else:
            entry.update(
                status="filled" if order.status is ExecutionStatus.FILLED else "accepted",
                filled_quantity=order.cumulative_filled_quantity,
            )
            await self._save(context)
            return True
        if entry["status"] in ("rejected", "canceled", "expired"):
            self.state.setdefault("reported_failures", []).append(identity)
        await self.incomplete(context, reason)
        return False

    async def _matches(self, context: LiveContext, target: PortfolioTarget) -> bool:
        assert self.state is not None
        held = {p.pair: p for p in context.ledger.positions_of(self.strategy_id)}
        amounts = self.state["amounts"]
        if set(held) != set(amounts):
            return False
        if not self.state.get("completed_at"):
            marked = Decimal(0)
            for p in held.values():
                mark = await context.market.get_current_price(p.pair)
                marked += (
                    Decimal(str(self._held_amount(p)))
                    * Decimal(str(mark))
                    / Decimal(str(self.leverage_for(p.pair)))
                )
            if marked > Decimal(str(self.state["budget"])):
                return False
        dust = {}
        equity = self.state.get("equity", self.state["budget"] / self.capital_weight)
        for w in target.weights:
            p = held[w.instrument_id]
            if p.side != w.side:
                return False
            delta = self._delta(amounts[p.pair], self._held_amount(p))
            if delta == 0:
                continue
            price = float(await context.market.get_current_price(p.pair))
            if self._quantity(context, p.pair, abs(delta), price, allow_dust=True):
                return False
            dust[p.pair] = dust_record(delta, price, equity)
        if self.state.get("dust") != dust:
            self.state["dust"] = dust
            await self._save(context)
        return True

    def _limit_price(
        self, context: LiveContext, symbol: str, side: OrderSide, price: float
    ) -> float | None:
        """The limit that takes the book at this price, or ``None`` where it goes at market.

        Rounded to the venue's tick inward -- down to buy, up to sell -- so the
        tick never carries a fill past the offset it was quoted at. Except where
        the offset is less than a tick, as on a low price: rounded inward it
        would vanish and the order would rest at the price instead of taking
        the book, so it is one tick through the price instead.
        """

        if self.limit_orders is None:
            return None
        offset = Decimal(str(self.limit_orders.offset_bps)) / Decimal(10_000)
        buying = side is OrderSide.BUY
        current = Decimal(str(price))
        quoted = current * (1 + offset if buying else 1 - offset)
        decimals = context.market.get_price_precision(symbol)
        if decimals is not None:
            tick = Decimal(1).scaleb(-decimals)
            quoted = quoted.quantize(tick, rounding=ROUND_DOWN if buying else ROUND_UP)
            if buying and quoted <= current:
                quoted = current.quantize(tick, rounding=ROUND_DOWN) + tick
            elif not buying and quoted >= current:
                quoted = current.quantize(tick, rounding=ROUND_UP) - tick
        limit = float(quoted)
        if not math.isfinite(limit) or limit <= 0:
            raise PortfolioTargetError(f"no valid limit price for {symbol} at {price}")
        return limit

    def _cost_price(
        self, context: LiveContext, symbol: str, side: PositionSide, price: float
    ) -> float:
        """What one unit of an increase on this side can cost: its limit where it has one.

        Sized at the limit rather than the price, because a cash account is
        asked for the limit: sized at the price, a full allocation would be
        refused for the offset it is short.
        """

        limit = self._limit_price(
            context, symbol, OrderSide.BUY if side is PositionSide.LONG else OrderSide.SELL, price
        )
        return price if limit is None else max(price, limit)

    def _unfilled_quote(self, entry: dict[str, Any], status: ExecutionStatus) -> bool:
        """Whether this order is a quote that ended without filling all it asked for."""

        return (
            self.limit_orders is not None
            and "quote" in entry
            and status in (ExecutionStatus.CANCELED, ExecutionStatus.EXPIRED)
        )

    @staticmethod
    def _intent(pending: dict[str, Any]) -> OrderIntent:
        limit = pending.get("order_type") == OrderType.LIMIT.value
        return OrderIntent(
            **{
                **{
                    k: pending[k]
                    for k in (
                        "client_order_id",
                        "symbol",
                        "amount",
                        "strategy_id",
                        "sizing_leverage",
                    )
                },
                "side": OrderSide(pending["side"]),
                "logical_risk": StrategyRisk(pending["logical_risk"]),
            },
            order_type=OrderType.LIMIT if limit else OrderType.MARKET,
            price=pending["price"] if limit else None,
            timeout=timedelta(seconds=pending["timeout_seconds"]) if limit else None,
            tag="portfolio_rebalance",
        )

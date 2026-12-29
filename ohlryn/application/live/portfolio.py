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
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from fractions import Fraction
from typing import Any

from ohlryn.application.live.decrease_sizing import tradable_amount
from ohlryn.application.live.driven_services import DriverTradeExecutor
from ohlryn.application.live.handler import LiveContext, SubmitOrder
from ohlryn.application.live.portfolio_margin import NetMargin, opposing_owners
from ohlryn.calendar import OrderSession, get_calendar, order_session
from ohlryn.live import (
    ExchangePosition,
    ExchangePositionDirection,
    ExecutionStatus,
    OrderIntent,
    OrderSide,
    StrategyRisk,
)
from ohlryn.live.errors import LiveError
from ohlryn.models.trade import OrderType, PositionEffect, PositionSide, Trade
from ohlryn.strategy.portfolio import PortfolioTarget, PortfolioTargetError, _include_unrealized
from ohlryn.strategy.portfolio_execution import LimitLadder
from ohlryn.strategy.quantity import (
    admit_quantity,
    dust_record,
    executable_sides,
    quantity_delta,
)
from ohlryn.strategy.rebalance import (
    Funding,
    Holding,
    TargetSlot,
    size_target,
)

logger = logging.getLogger("ohlryn.live")

#: How many skipped targets a strategy remembers having announced. Enough for
#: a run that restarts across a few missed windows; a target older than that
#: is never offered again, because a newer one has replaced it.
_SKIPS_REMEMBERED = 12

FUNDING_SHORTFALL = "available balance cannot fund the remaining orders"

_BY_HAND = "enter by hand and adopt it to the strategy, or resume the rebalance"

#: How long a target under way waits for the venue to report a position the
#: ledger already holds, and how often it looks again. A venue's position read
#: can trail its own fill report: Binance answered the position from before a
#: fill a tenth of a second after it, and agreed within half a minute. A
#: difference outlasting the wait is reported as before.
_CONVERGENCE_WAIT = timedelta(seconds=60)
_CONVERGENCE_POLL = timedelta(seconds=5)


@dataclass(frozen=True, slots=True)
class _VenueLots:
    """The venue's lot step and minimums for one instrument, as the sizing reads them."""

    rebalancer: PortfolioRebalancer
    context: LiveContext
    symbol: str
    #: A full close that can go reduce-only, which venues exempt from the
    #: minimum order value.
    reduce_only: bool = False

    def normalize(self, amount: float, price: float, *, allow_dust: bool = False) -> float:
        return self.rebalancer._quantity(
            self.context,
            self.symbol,
            amount,
            price,
            allow_dust=allow_dust,
            reduce_only=self.reduce_only,
        )


def _account_absorbs(
    context: LiveContext, position: Trade, amount: float, observed: ExchangePosition | None
) -> bool:
    """Whether closing ``amount`` of ``position`` only shrinks the account's net.

    What decrease admission asks before it sends an order under the minimum
    order value reduce-only (`StrategyDecreaseAdmission`).
    """

    held = (
        ExchangePositionDirection.LONG
        if position.side is PositionSide.LONG
        else ExchangePositionDirection.SHORT
    )
    return (
        observed is not None
        and observed.direction is held
        and observed.position_amount >= tradable_amount(context.market, position.pair, amount)
    )


def _unresolved_exits(state: dict[str, Any]) -> list[str]:
    """Holdings the target dropped or flipped that are kept because they could not close."""

    wanted = {w["instrument_id"]: w["side"] for w in state.get("target", {}).get("weights", [])}
    return sorted(
        pair
        for pair, side in state.get("skipped_minimum", {}).items()
        if side is not None and wanted.get(pair) != side
    )


def _outcome(state: dict[str, Any]) -> tuple[str, str | None]:
    """The status and reason of a round with nothing left to send."""

    unresolved = _unresolved_exits(state)
    if not unresolved:
        return "COMPLETE", None
    return "INCOMPLETE", (
        f"holdings outside the target could not be closed ({', '.join(unresolved)}): below the "
        "exchange minimum quantity, or below its minimum order value with no reduce-only close "
        "possible; the next target tries again"
    )


def _funding_shortfall(context: LiveContext, required: Decimal, available: Decimal) -> str:
    cent = Decimal("0.01")
    currency = context.market.balance_currency
    return (
        f"{FUNDING_SHORTFALL}: {required.quantize(cent, rounding=ROUND_UP)} {currency} needed, "
        f"{max(Decimal(0), available).quantize(cent, rounding=ROUND_DOWN)} {currency} available"
    )


class _VenueBehind(PortfolioTargetError):
    """The venue's position for an instrument differs from the ledger's."""


def _always_open_session(at: datetime) -> OrderSession:
    return order_session(get_calendar("always_open"), at)


async def _store_many(context: LiveContext, values: dict[str, Any]) -> None:
    save = getattr(context.store, "set_kv_many", None)
    if not callable(save):
        raise PortfolioTargetError("portfolio execution requires atomic checkpoint storage")
    await save(values)


class PortfolioResumeRefused(Exception):
    """The operator asked to resume a rebalance that is not stopped; ``code`` says why."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


#: Order statuses a portfolio entry ends in.
_FINISHED_ORDER_STATUSES = frozenset({"filled", "rejected", "canceled", "expired"})
#: Statuses of an entry that never left this run: planned, or held back.
_NEVER_SENT_ORDER_STATUSES = frozenset({"planned", "blocked"})


class PortfolioRebalancer:
    def __init__(
        self,
        strategy_id: str,
        capital_weight: float,
        leverage_for: Callable[[str], float],
        *,
        limit_orders: LimitLadder | None = None,
        capital_executor: DriverTradeExecutor | None = None,
        capital_basis: str = "account_equity",
        sessions: Callable[[datetime], OrderSession] | None = None,
        due_at: Callable[[datetime], bool] | None = None,
    ) -> None:
        self.strategy_id = strategy_id
        self.capital_weight = capital_weight
        self.capital_basis = capital_basis
        self._capital_executor = capital_executor or DriverTradeExecutor(0.0, capital_weight)
        self.leverage_for = leverage_for
        #: The strategy's declared ladder, or ``None`` where it sends at market.
        self.limit_orders = limit_orders
        #: The trading session an instant belongs to, which is what a quote
        #: ladder counts in and what an unfinished target is carried across.
        self.sessions = sessions or _always_open_session
        #: Whether the strategy would start a cycle at an instant
        #: (``portfolio_rebalance_due``): how long an unfinished target is
        #: carried from session to session. ``None`` carries it for as long as
        #: it takes.
        self.due_at = due_at
        self.state: dict[str, Any] | None = None
        self._loaded = False
        self._verified_at: datetime | None = None
        # Instruments whose holding is being restated across a split: from
        # before the restatement is planned until it is taken in or given up,
        # no order of them is sent -- one sent in between would be sized in
        # the old units and dropped from the restated target.
        self._restating: set[str] = set()
        # The target each restatement was planned against, by instrument. A
        # different target by the time it is taken in was planned on the
        # restated account already and is left as it is.
        self._split_targets: dict[str, Any] = {}
        self._reservation_basis: dict[str, Any] | None = None
        self._net_margin_mode = False
        self._net_margin: NetMargin | None = None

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
                        skipped = state.get("skipped_minimum", {})
                        if not isinstance(skipped, dict):
                            raise ValueError("invalid skipped slots")
                        if set(amounts) != set(executable_sides(target, skipped)) or any(
                            not math.isfinite(v) or v <= 0 for v in amounts.values()
                        ):
                            raise ValueError("invalid target quantities")
                for key in ("retry_at", "prepared_at", "completed_at", "converging_since"):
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

    def split_writes(self, symbol: str, ratio: Fraction) -> dict[str, Any] | None:
        """The checkpoint rows that restate ``symbol``'s target across a split, or ``None``.

        Written by the caller in the same transaction as the restated holding,
        so a crash leaves the two agreeing. What this process holds is restated
        by :meth:`adopt_split` once that transaction is stored.
        """

        from ohlryn.application.live.splits import restated_portfolio_state

        self._split_targets[symbol] = (self.state or {}).get("target_id")
        restated = restated_portfolio_state(self.state, symbol, ratio)
        if restated is None:
            return None
        writes = {self._key: restated}
        if restated.get("target_id"):
            writes[f"portfolio.result:{self.strategy_id}:{restated['target_id']}"] = restated
        return writes

    def split_refusal(self, symbol: str) -> str | None:
        """Why ``symbol`` cannot be restated across a split now, or ``None``.

        An order of this target that may have reached the venue -- being sent,
        resting, or of unknown outcome -- was sized and priced in the old units
        and is waited for. One that never left this run is not a reason: the
        restatement releases it (``restated_portfolio_state``), as a limit
        ladder releases an unsent order, and the phase is planned again from
        the restated account. Refusing on those instead would refuse for good,
        since the split's own disagreement keeps them held back. A status this
        engine does not know is treated as possibly sent.
        """

        for entry in (self.state or {}).get("orders", ()):
            if (
                entry.get("symbol") == symbol
                and not entry.get("retired")
                and entry.get("status") not in _FINISHED_ORDER_STATUSES | _NEVER_SENT_ORDER_STATUSES
            ):
                return "portfolio_rebalance_in_progress"
        return None

    def begin_split(self, symbol: str) -> None:
        """Hold back every order of ``symbol`` until :meth:`adopt_split` or :meth:`end_split`."""

        self._restating.add(symbol)

    def end_split(self, symbol: str) -> None:
        """Give up a restatement that was not stored: ``symbol`` trades as before."""

        self._restating.discard(symbol)
        self._split_targets.pop(symbol, None)

    def adopt_split(self, symbol: str, ratio: Fraction) -> None:
        """Restate the checkpoint this process holds, once the store holds it restated.

        The same transformation, applied to the state as it is now rather than
        the copy written: a decision made while the store was writing -- on
        another instrument, or an order released -- is kept, not reverted.
        Only orders still unsent are released. A target planned since the
        restatement was -- its quantities already in the new shares -- is
        left as it is. The caller saves it after.

        The instrument trades again whatever happens here: a hold that outlived
        a failed transform would last until the process restarted.
        """

        from ohlryn.application.live.splits import restated_portfolio_state

        planned_against = self._split_targets.pop(symbol, None)
        try:
            if (self.state or {}).get("target_id") != planned_against:
                return
            restated = restated_portfolio_state(self.state, symbol, ratio)
            if restated is not None:
                self.state = restated
        finally:
            self._restating.discard(symbol)

    async def save(self, context: LiveContext) -> None:
        """Store the checkpoint as this process holds it."""

        if self.state is not None:
            await self._save(context)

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
                    | set(_unresolved_exits(self.state))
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
        await _store_many(context, values)

    async def incomplete(
        self, context: LiveContext, reason: str, *, retry_at: datetime | None = None
    ) -> tuple:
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
            retry_at=(retry_at or context.now + timedelta(seconds=60)).isoformat(),
        )
        await self._result_snapshot(context)
        await self._save(context)
        logger.warning("portfolio %s INCOMPLETE: %s", self.strategy_id, reason)
        return ()

    async def _stopped_short(
        self, context: LiveContext, exc: BaseException, *, under_way: bool
    ) -> tuple:
        """Wait a little for a venue behind its own fill; report anything else."""

        state = self.state
        if isinstance(exc, _VenueBehind) and under_way and state and not state.get("halted"):
            since = datetime.fromisoformat(
                state.setdefault("converging_since", context.now.isoformat())
            )
            if context.now - since < _CONVERGENCE_WAIT:
                state["retry_at"] = (context.now + _CONVERGENCE_POLL).isoformat()
                await self._save(context)
                logger.info("portfolio %s waits for the venue: %s", self.strategy_id, exc)
                return ()
        return await self.incomplete(context, str(exc))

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
                raise _VenueBehind(f"venue/ledger position mismatch for {symbol}")
        if self.state is not None:
            self.state.pop("converging_since", None)
        balances = await context.market.get_balance()
        balance = balances.get(context.market.balance_currency)
        if balance is None or not all(
            math.isfinite(v) for v in (balance.total_equity, balance.free, balance.used)
        ):
            raise PortfolioTargetError("fresh account equity and margin are required")
        if not all(math.isfinite(v) for v in (balance.total, balance.unrealized_pnl)):
            raise PortfolioTargetError("fresh account wallet and PnL are required")
        self._capital_executor.current_capital = balance.total
        self._capital_executor.account_unrealized_pnl = balance.unrealized_pnl
        if self._net_margin_mode:
            self._net_margin = await NetMargin.read(
                context, symbols, self.leverage_for, observed=observed, balance=balance
            )
            return replace(balance, free=float(self._net_margin.available)), positions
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
        reduce_only: bool = False,
    ) -> float:
        rounded = float(context.market.round_amount_down(symbol, amount))
        minimum = context.market.get_min_order_quantity(symbol)
        notional = None if reduce_only else context.market.get_min_notional_value(symbol)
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
            return await self._stopped_short(context, exc, under_way=self._under_way(target))

    def _under_way(self, target: PortfolioTarget) -> bool:
        # A target not yet started has nothing of its own the venue could
        # still be catching up with, and one complete has sent nothing since:
        # a difference found then -- a split, a hand on the account -- is news.
        return (
            self.state is not None
            and self.state.get("target_id") == target.identity
            and not self.state.get("completed_at")
        )

    async def _tick(
        self, context: LiveContext, target: PortfolioTarget, *, allow_start: bool
    ) -> tuple[SubmitOrder, ...]:
        await self.restore(context)
        state = self.state
        if not allow_start and (state is None or state.get("target_id") != target.identity):
            return ()
        same_target = state is not None and state.get("target_id") == target.identity
        include_unrealized = _include_unrealized(self.capital_basis)
        if (
            state is not None
            and same_target
            and state.get("capital_basis", "account_equity") != self.capital_basis
        ):
            raise PortfolioTargetError("capital_basis changed for a frozen portfolio target")
        unfinished = self._past_its_window(context) if state and same_target else []
        if unfinished is None:
            # Judged once what the venue answered has reached the ledger --
            # and nothing is quoted meanwhile, which would start a new ladder.
            return ()
        if state and unfinished:
            # Not tried again unasked: what is held is part-way to the target,
            # and the operator decides -- by hand, or by resuming.
            state["halted"] = True
            state.pop("carried", None)
            return await self.incomplete(
                context,
                f"start window ended with the target unfinished ({', '.join(unfinished)}); "
                + _BY_HAND,
            )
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
        # The mode remains checkpointed even once a fill removes the last
        # opposing owner. A restart must use the same admission semantics.
        self._net_margin_mode = bool(state and state.get("net_margin")) or opposing_owners(
            context, targets=target.weights, strategy_id=self.strategy_id
        )
        if state and state.get("phase_id") and not state.get("halted"):
            commands = await self._settle(context)
            if commands is not None:
                return commands
        if context.order_book.pending(strategy_id=self.strategy_id):
            return ()
        try:
            if state is None or state.get("target_id") != target.identity:
                balance, positions = await self._account(context, symbols)
                budget = self._capital_executor.get_capital(
                    self.strategy_id, include_unrealized=include_unrealized
                )
                # Only tradeable holdings can release margin. A smaller scale
                # can put a further same-side target below its minimum.
                weights = {w.instrument_id: w for w in target.weights}
                owned = {p.pair: p for p in context.ledger.positions_of(self.strategy_id)}
                prices = {}
                for pair in sorted(symbols):
                    price = float(await context.market.get_current_price(pair))
                    if not math.isfinite(price) or price <= 0 or self.leverage_for(pair) < 1:
                        raise PortfolioTargetError("invalid portfolio price/leverage")
                    prices[pair] = price
                if not math.isfinite(budget) or budget <= 0:
                    raise PortfolioTargetError("no portfolio budget available")
                holdings = []
                for pair, position in owned.items():
                    current = self._held_amount(position)
                    observed = positions[pair]
                    if self._net_margin_mode:
                        credit = 0.0
                    elif observed is None or observed.releasable_margin is None:
                        credit = position.current_stake_amount
                    else:
                        credit = observed.releasable_margin
                        if not math.isfinite(credit) or credit < 0 or observed.position_amount <= 0:
                            raise PortfolioTargetError("invalid releasable position margin")
                        credit *= min(1.0, current / observed.position_amount)
                    # Unrealized PnL is already in free funds: a close adds none.
                    holdings.append(
                        Holding(
                            pair,
                            position.side,
                            current,
                            prices[pair],
                            1.0,
                            self.leverage_for(pair),
                            credit,
                            0.0,
                            _VenueLots(
                                self,
                                context,
                                pair,
                                reduce_only=_account_absorbs(context, position, current, observed),
                            ),
                        )
                    )
                slots = []
                for pair, w in weights.items():
                    price = self._cost_price(context, pair, w.side, prices[pair])
                    slots.append(
                        TargetSlot(
                            pair,
                            w.side,
                            w.weight,
                            self.leverage_for(pair),
                            price,
                            price,
                            _VenueLots(self, context, pair),
                        )
                    )
                # Opposing owners prove funding by net margin preflight instead.
                # Fees are not modelled here (rate 0); slippage only through the
                # limit a ladder is sized at.
                sized = size_target(
                    budget,
                    slots,
                    holdings,
                    None if self._net_margin_mode else Funding(balance.free, 0.0, 0.0),
                )
                if sized is None:
                    raise PortfolioTargetError("no portfolio budget available")
                spendable, amounts, skipped = sized.spendable, sized.amounts, sized.skipped
                allocated = Decimal(0)
                for slot in slots:
                    if slot.instrument not in amounts or slot.instrument in skipped:
                        continue
                    cost = (
                        Decimal(str(amounts[slot.instrument]))
                        * Decimal(str(slot.sizing_price))
                        / Decimal(str(slot.leverage))
                    )
                    if cost > Decimal(str(spendable)) * Decimal(str(slot.weight)):
                        raise PortfolioTargetError("normalized quantity exceeds slot budget")
                    allocated += cost
                if allocated > Decimal(str(spendable)):
                    raise PortfolioTargetError("normalized quantities exceed portfolio budget")
                for pair, position in owned.items():
                    current = self._held_amount(position)
                    if (
                        pair not in skipped
                        and pair in amounts
                        and weights[pair].side == position.side
                    ):
                        delta = abs(self._delta(current, amounts[pair]))
                        if delta:
                            self._quantity(context, pair, delta, prices[pair], allow_dust=True)
                if self._net_margin_mode:
                    assert self._net_margin is not None
                    self._net_margin.preflight(
                        self.strategy_id,
                        {
                            pair: Decimal(str(amounts[pair])) * side.value
                            for pair, side in executable_sides(target, skipped).items()
                        },
                    )
                # The round's start, kept with its result: each instrument's
                # signed holding, sizing price, leverage and first sized quantity.
                sizing = {slot.instrument: slot.sizing_price for slot in slots}
                basis = {
                    pair: {
                        "held": (
                            owned[pair].side.value * self._held_amount(owned[pair])
                            if pair in owned
                            else 0.0
                        ),
                        "price": sizing.get(pair, prices[pair]),
                        "leverage": self.leverage_for(pair),
                        "sized": amounts.get(pair, 0.0),
                    }
                    for pair in sorted(symbols)
                }
                state = {
                    "slots": basis,
                    "adjustments": {
                        pair: "below_minimum" if side is None else "kept_below_minimum"
                        for pair, side in skipped.items()
                    },
                    "capital_basis": self.capital_basis,
                    "net_margin": self._net_margin_mode,
                    "target_id": target.identity,
                    "target": target.document(),
                    "budget": budget,
                    "equity": balance.total_equity,
                    "dust": {},
                    "scale": spendable / budget,
                    "amounts": amounts,
                    "skipped_minimum": skipped,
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
                if self.limit_orders is not None:
                    self._begin_ladder(self.sessions(context.now))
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
                status, reason = _outcome(state)
                if (state["status"], state.get("reason")) != (status, reason):
                    state.update(status=status, reason=reason, retry_at=None)
                    await self._save(context)
                return ()
            state.update(status="RUNNING", retry_at=None, reason=None)
            state.pop("carried", None)
            skipped = state.setdefault("skipped_minimum", {})
            sides = executable_sides(target, skipped)
            amounts = state["amounts"]
            held = {p.pair: p for p in context.ledger.positions_of(self.strategy_id)}
            phase = state["phase"]
            if phase == "CLOSE":
                specs = [
                    (pair, p.side, self._held_amount(p), False)
                    for pair, p in sorted(held.items())
                    if sides.get(pair) != p.side
                ]
                if specs:
                    return await self._plan(context, specs)
                state["phase"] = "REDUCE"
                phase = "REDUCE"
            if phase == "REDUCE":
                specs = []
                for pair, p in sorted(held.items()):
                    if pair in skipped:
                        continue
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
            if phase == "SYNC" or (self.limit_orders is not None and phase in {"OPEN", "INCREASE"}):
                required = Decimal(0)
                remaining = {}
                for pair in list(amounts):
                    if pair in skipped:
                        continue
                    missing = self._delta(
                        amounts[pair], self._held_amount(held[pair]) if pair in held else 0.0
                    )
                    if missing > 0:
                        price = self._cost_price(
                            context,
                            pair,
                            sides[pair],
                            float(await context.market.get_current_price(pair)),
                        )
                        quantity = self._quantity(context, pair, missing, price, allow_dust=True)
                        if not quantity and pair not in held:
                            # A price move since preflight can put an empty slot under its minimum.
                            skipped[pair] = None
                            del amounts[pair]
                            state.setdefault("adjustments", {})[pair] = "below_minimum_at_open"
                            continue
                        required += (
                            Decimal(str(quantity))
                            * Decimal(str(price))
                            / Decimal(str(self.leverage_for(pair)))
                        )
                        remaining[pair] = (quantity, price)
                if not self._net_margin_mode and required > Decimal(str(balance.free)):
                    if self.limit_orders is None:
                        return await self.incomplete(
                            context,
                            _funding_shortfall(context, required, Decimal(str(balance.free))),
                        )
                    await self._shrink_remaining(context, held, remaining, required, balance.free)
                    amounts = state["amounts"]
                    skipped = state["skipped_minimum"]
                if phase == "SYNC":
                    state["phase"] = "OPEN"
                    phase = "OPEN"
            if phase == "OPEN":
                specs = [
                    (pair, side, amounts[pair], True)
                    for pair, side in sides.items()
                    if pair not in held and pair not in skipped
                ]
                if specs:
                    return await self._plan(context, specs, balance=balance)
                state["phase"] = "INCREASE"
                phase = "INCREASE"
            if phase == "INCREASE":
                specs = []
                for pair, side in sides.items():
                    if pair in skipped:
                        continue
                    underweight = held.get(pair)
                    if underweight is not None:
                        delta = self._delta(amounts[pair], self._held_amount(underweight))
                        if delta > 0:
                            price = float(await context.market.get_current_price(pair))
                            quantity = self._quantity(context, pair, delta, price, allow_dust=True)
                            if quantity:
                                specs.append((pair, side, quantity, True))
                if specs:
                    return await self._plan(context, specs, balance=balance)
                state["phase"] = "RECONCILE"
            if not await self._matches(context, target):
                state["phase"] = "CLOSE"
                return await self.incomplete(context, "final slot/side/size reconciliation failed")
            status, reason = _outcome(state)
            state.update(status=status, reason=reason, completed_at=context.now.isoformat())
            self._verified_at = context.now
            await self._result_snapshot(context)
            await self._save(context)
            logger.log(
                logging.INFO if reason is None else logging.WARNING,
                "portfolio %s %s: %d held, %d skipped%s",
                self.strategy_id,
                status,
                len(amounts),
                len(skipped),
                "" if reason is None else f"; {reason}",
            )
            return ()
        except (PortfolioTargetError, OSError, TimeoutError) as exc:
            return await self._stopped_short(context, exc, under_way=self._under_way(target))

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

    async def _shrink_remaining(
        self,
        context: LiveContext,
        held: dict[str, Trade],
        remaining: dict[str, tuple[float, float]],
        required: Decimal,
        free: float,
    ) -> None:
        """Fit unsent limit increases to the free balance, preserving fills.

        Called only after pending orders settle, before limit increases. One scale
        applies to the remaining notional, then each venue lot is rounded down.
        No holding is sold to meet the smaller target and no target grows again
        when funds recover. Keep the original plan retryable if fresh funds
        cannot cover even one of the remaining orders.
        """

        assert self.state is not None
        available = Decimal(str(free))
        scale = available / required
        amounts = dict(self.state["amounts"])
        skipped = dict(self.state.get("skipped_minimum", {}))
        cost = Decimal(0)
        for pair, (missing, price) in remaining.items():
            raw = Decimal(str(missing)) * scale
            value = float(raw)
            if Decimal(str(value)) > raw:
                value = math.nextafter(value, 0)
            quantity = self._quantity(context, pair, value, price, allow_dust=True)
            if not quantity and pair not in held:
                del amounts[pair]
                skipped[pair] = None
                continue
            current = self._held_amount(held[pair]) if pair in held else 0.0
            amounts[pair] = float(Decimal(str(current)) + Decimal(str(quantity)))
            cost += (
                Decimal(str(quantity)) * Decimal(str(price)) / Decimal(str(self.leverage_for(pair)))
            )
        if not cost and len(amounts) < len(self.state["amounts"]):
            raise PortfolioTargetError("all remaining openings below exchange minimum")
        if cost > available:
            raise PortfolioTargetError("resized target exceeds fresh funding")
        self.state["funding_adjustment"] = {
            "at": context.now.isoformat(),
            "free": free,
            "required": float(required),
            "before": self.state["amounts"],
            "after": amounts,
        }
        adjustments = self.state.setdefault("adjustments", {})
        for pair in remaining:
            if amounts.get(pair) != self.state["amounts"].get(pair):
                adjustments[pair] = "funding_shortfall"
        self.state["amounts"] = amounts
        self.state["skipped_minimum"] = skipped
        await self._save(context)

    async def _plan(self, context: LiveContext, specs, *, balance=None):
        assert self.state is not None
        if not context.orders_enabled:
            return ()
        if self._net_margin_mode:
            balance, _ = await self._account(context, {spec[0] for spec in specs})
        entries = []
        reserve = Decimal(0)
        phase_id = f"{self.state['phase']}:{self.state['attempt'] + 1}"
        session = self.sessions(context.now) if self.limit_orders is not None else None
        if session is not None and self.state.get("session") != session.key:
            # A new session starts its ladder again from the first step.
            self._begin_ladder(session)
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
            if session is not None:
                order_terms = self._quote(context, pair, order_side, session)
                order_terms["price"] = self._limit_price(
                    context, pair, order_side, price, order_terms["offset_bps"]
                )
            else:
                order_terms = {"reference_price": price}
            if adding:
                price = self._cost_price(context, pair, side, price)
            amount = self._quantity(
                context,
                pair,
                amount,
                price,
                allow_dust=True,
                reduce_only=self.state["phase"] == "CLOSE",
            )
            if not amount:
                continue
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
                    **order_terms,
                }
            )
        if not entries:
            return await self.incomplete(context, "remaining orders below exchange minimum")
        marked = await self._marked_margin(context)
        if self._net_margin_mode:
            assert self._net_margin is not None and balance is not None
            reserve = self._net_margin.additional(
                tuple((e["symbol"], OrderSide(e["side"]), e["amount"]) for e in entries)
            )
            if reserve > Decimal(str(balance.free)):
                return await self.incomplete(context, "net position margin changed after preflight")
        elif reserve:
            assert balance is not None
            free = Decimal(str(balance.free))
            if reserve > free:
                return await self.incomplete(context, _funding_shortfall(context, reserve, free))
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

    def _quote(
        self, context: LiveContext, pair: str, side: OrderSide, session: OrderSession
    ) -> dict[str, Any]:
        """Where on its ladder this instrument's next quote is, and how long it rests.

        Counted off the checkpoint, so a restart resumes the ladder: the
        quotes of this instrument and side that were withdrawn unfilled on the
        current ladder, which a new session and an operator's resume begin
        again. A quote that would still be resting at the session's close goes
        at the ceiling at once, and rests only until the close.
        """

        assert self.limit_orders is not None and self.state is not None
        steps = self.limit_orders.offset_steps_bps
        ladder = self.state.get("ladder")
        withdrawn = sum(
            1
            for e in self.state.get("orders", [])
            if e["symbol"] == pair
            and e["side"] == side.value
            and e.get("requoted")
            and e.get("ladder") == ladder
        )
        offset = steps[min(withdrawn, len(steps) - 1)]
        seconds = self.limit_orders.requote_seconds
        if session.closes_at is not None:
            left = math.floor((session.closes_at - context.now).total_seconds())
            if left <= seconds:
                offset, seconds = steps[-1], max(1, left)
        return {
            "order_type": OrderType.LIMIT.value,
            "timeout_seconds": seconds,
            "offset_bps": offset,
            "quote": withdrawn + 1,
            "ladder": ladder,
            "session": session.key,
        }

    def _begin_ladder(self, session: OrderSession, epoch: int = 0) -> None:
        """Start a ladder of quotes in ``session``; ``epoch`` marks one an operator restarted."""

        assert self.state is not None
        self.state.update(session=session.key, ladder=f"{session.key}:{epoch}")

    def _on_this_ladder(self, entry: dict[str, Any], context: LiveContext) -> bool:
        """Whether a quote belongs to the ladder being climbed now.

        One withdrawn at a close and first seen at the next open, or left over
        from before an operator's resume, does not: it ends nothing.
        """

        assert self.state is not None
        return (
            entry.get("ladder") == self.state.get("ladder")
            and entry.get("session") == self.sessions(context.now).key
        )

    def _past_its_window(self, context: LiveContext) -> list[str] | None:
        """What is unfinished of a target carried into a session that would not start it.

        Empty while it may still be carried: on a venue quoted at market, for
        a strategy that states no window, inside the session it was last
        quoted in, inside its window, once an operator has resumed it, or with
        nothing left to do -- a last fill booked after the close completes it.
        ``None`` while it cannot be judged yet: an order of it is still to be
        answered, or its fill is still on its way to the ledger. What it filled
        at the close may not be booked yet.
        """

        state = self.state
        if (
            state is None
            or self.limit_orders is None
            or self.due_at is None
            or state.get("halted")
            or state.get("completed_at")
            or state.get("resumes")
            or state.get("session") in (None, self.sessions(context.now).key)
            or self.due_at(context.now)
        ):
            return []
        if context.order_book.pending(strategy_id=self.strategy_id) or any(
            context.order_book.has_pending_fill_projection(e["client_order_id"])
            for e in state.get("orders", [])
        ):
            return None
        return self._unfinished(context)

    def _unfinished(self, context: LiveContext) -> list[str]:
        """The instruments whose holding is not yet the target's, by the ledger."""

        assert self.state is not None
        amounts = self.state.get("amounts", {})
        sides = executable_sides(
            PortfolioTarget.parse(self.state["target"]), self.state.get("skipped_minimum", {})
        )
        held = {p.pair: p for p in context.ledger.positions_of(self.strategy_id)}
        return sorted(
            pair
            for pair in set(amounts) | set(held)
            if pair not in amounts
            or pair not in held
            or held[pair].side != sides[pair]
            or self._delta(amounts[pair], self._held_amount(held[pair])) != 0
        )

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
        at_ceiling: list[dict[str, Any]] = []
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
                    # it did not fill is planned again, from the price then and
                    # one step wider, once this phase's other orders have settled.
                    # One at the ceiling of the ladder being climbed ends this
                    # session's attempt.
                    assert self.limit_orders is not None
                    if (
                        self._on_this_ladder(entry, context)
                        and entry["offset_bps"] >= self.limit_orders.ceiling_bps
                    ):
                        at_ceiling.append(entry)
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
        if at_ceiling:
            if waiting or any(
                e["status"] in ("ambiguous", "submitting") for e in self._active_orders()
            ):
                # The phase's other orders are still working; the session's
                # attempt ends once they have answered.
                return ()
            return await self._carry(context)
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
            if self.state["status"] == "INCOMPLETE":
                await self._retry_phase(context)
            return tuple(SubmitOrder(self._intent(e)) for e in unsent)
        if waiting:
            return ()
        await self._account(
            context, {e["symbol"] for e in self._active_orders()} | set(self.state["amounts"])
        )
        self.state.pop("phase_id", None)
        await self._save(context)
        return None

    async def _retry_phase(self, context: LiveContext) -> None:
        """Measure what a stopped phase has left to send against the balance as it is now."""

        assert self.state is not None
        if self.state.get("phase_funding") is not None and not self._net_margin_mode:
            balance, _ = await self._account(context, self._phase_symbols(context))
            sent, _ = await self._phase_costs(context)
            self.state["phase_funding"] = float(Decimal(str(balance.free)) + sent)
        self.state.update(status="RUNNING", reason=None, retry_at=None)
        await self._save(context)

    async def observe_window(
        self,
        context: LiveContext,
        *,
        due: bool,
        target: PortfolioTarget | None,
        error: str | None = None,
    ) -> None:
        """Say once when a start window passed without its cycle starting.

        A window is the stretch in which the strategy would start a cycle
        (``due``). One that closes with no cycle of its target started --
        the target could not be prepared, the start failed, the run stopped
        partway -- is announced with the last reason seen. A target first met
        outside its window, never started -- the run was down for all of it,
        or was deployed after it -- is announced too. Each once: what was
        announced is remembered, so a restart does not say it again.
        """

        key = f"portfolio.window.v1:{self.strategy_id}"
        window = dict(await context.store.get_kv(key) or {})
        before = copy.deepcopy(window)
        identity = None if target is None else target.identity
        started = (
            identity is not None
            and self.state is not None
            and self.state.get("target_id") == identity
        )
        announce: tuple[str, str] | None = None
        if due:
            if not window.get("open"):
                window.update(
                    open=True, since=context.now.isoformat(), target=None, started=False, error=None
                )
            if identity is not None:
                window["target"] = identity
            if started:
                window["started"] = True
            elif error is not None or (self.state and self.state.get("status") == "INCOMPLETE"):
                window["error"] = error or (self.state or {}).get("reason")
        elif window.get("open"):
            window["open"] = False
            if not window.get("started"):
                announce = (
                    window.get("target") or window["since"],
                    window.get("error") or "no cycle started inside the start window",
                )
        elif identity is not None and not started:
            assert target is not None
            if (
                not window.get("target")
                and window.get("since")
                and (target.request.signal_at <= datetime.fromisoformat(window["since"]))
            ):
                # The target of a window already announced for having none,
                # prepared only once the window had closed: the same skip.
                window["skipped"] = [*window.get("skipped", []), identity][-_SKIPS_REMEMBERED:]
            else:
                announce = (identity, "the run was not trading while this target could start")
        values: dict[str, Any] = {}
        if announce is not None and announce[0] not in window.get("skipped", []):
            skipped, reason = announce
            logger.warning("portfolio %s skipped %s: %s", self.strategy_id, skipped, reason)
            window["skipped"] = [*window.get("skipped", []), skipped][-_SKIPS_REMEMBERED:]
            # Announced from where every result is: once, by its own key.
            values[f"portfolio.result:{self.strategy_id}:skipped:{skipped}"] = {
                "strategy_id": self.strategy_id,
                "status": "INCOMPLETE",
                "skipped": True,
                "notifications_enabled": True,
                "target_id": window.get("target"),
                "reason": reason,
                "captured_at": context.now.isoformat(),
                "orders": [],
            }
        if values or window != before:
            await _store_many(context, {key: window, **values})

    async def _carry(self, context: LiveContext) -> tuple:
        """End this session's attempt: a quote at the ceiling went unfilled.

        A price that keeps leaving is not chased past the ceiling. What the
        phase did not fill is let go with the price it was last quoted at, and
        the same target is quoted again from the first step at the next
        session's open -- if the strategy would still start it then. If it
        would not, this is the last attempt, and the target stops here.
        """

        assert self.state is not None and self.limit_orders is not None
        session = self.sessions(context.now)
        left = []
        for entry in self._active_orders():
            remaining = self._delta(entry["amount"], entry["filled_quantity"])
            if entry["status"] == "filled" or remaining <= 0:
                continue
            left.append(f"{entry['symbol']} {entry['side']} {remaining:g} @ {entry['price']:g}")
            entry.update(retired=True, requoted=True, reserved_margin=0.0)
        steps = self.limit_orders.offset_steps_bps
        unfilled = (
            f"limit orders unfilled at the {steps[-1]:g} bps ceiling in the {session.key} "
            f"session: {', '.join(left)}"
        )
        if (
            self.due_at is not None
            and not self.state.get("resumes")
            and not self.due_at(session.next_opens_at)
        ):
            self.state["halted"] = True
            return await self.incomplete(
                context, f"{unfilled}; the start window ends with this session; {_BY_HAND}"
            )
        self.state["carried"] = {"session": session.key, "orders": left}
        return await self.incomplete(
            context,
            f"{unfilled}; quoted again from {steps[0]:g} bps at the next session",
            retry_at=session.next_opens_at,
        )

    async def resume(self, context: LiveContext) -> dict[str, Any]:
        """Resume a stopped target on the operator's word, its ladder from the first step.

        Planned again from what the strategy holds, so what was entered by hand
        and adopted to the strategy is not bought twice. A stopped target is
        one carried to the next session, or one halted (see the portfolio
        rebalance guide). Once resumed it is carried from session to session
        until it completes, past its start window: the operator asked for it.
        """

        await self.restore(context)
        state = self.state
        if not state or not state.get("target_id"):
            raise PortfolioResumeRefused("portfolio_not_started")
        if state.get("completed_at"):
            raise PortfolioResumeRefused("portfolio_complete")
        if not state.get("halted") and not state.get("carried"):
            raise PortfolioResumeRefused("portfolio_not_stopped")
        if context.order_book.pending(strategy_id=self.strategy_id):
            raise PortfolioResumeRefused("portfolio_orders_pending")
        resumes = int(state.get("resumes", 0)) + 1
        state.pop("halted", None)
        state.pop("carried", None)
        state.update(
            status="RUNNING",
            reason=None,
            retry_at=None,
            resumes=resumes,
            resumed_at=context.now.isoformat(),
        )
        if self.limit_orders is not None:
            self._begin_ladder(self.sessions(context.now), resumes)
        await self._save(context)
        logger.warning("portfolio %s resumed by the operator", self.strategy_id)
        return {
            "target_id": state["target_id"],
            "phase": state["phase"],
            "unfinished": self._unfinished(context),
        }

    async def prepare_submission(self, context: LiveContext, identity: str) -> bool | None:
        if self.state is None:
            return None
        entry = next((e for e in self._active_orders() if e["client_order_id"] == identity), None)
        if entry is None:
            return None
        if self.state.get("halted") or entry["status"] not in ("planned", "blocked"):
            return False
        if entry["symbol"] in self._restating:
            return False
        try:
            _include_unrealized(self.capital_basis)
            if self.state.get("capital_basis", "account_equity") != self.capital_basis:
                raise PortfolioTargetError("capital_basis changed for a frozen portfolio target")
            await self._settle_for_admission(context)
            adding = entry["logical_risk"] == StrategyRisk.INCREASE.value
            if self._net_margin_mode or adding:
                balance, _ = await self._account(context, self._phase_symbols(context))
                self._release_excess(context)
                if entry.get("retired"):
                    await self._save(context)
                    return False
                if self._net_margin_mode:
                    assert self._net_margin is not None
                    unsent_specs = tuple(
                        (
                            e["symbol"],
                            OrderSide(e["side"]),
                            max(0.0, self._delta(e["amount"], e["filled_quantity"])),
                        )
                        for e in self._active_orders()
                        if e["status"] in _NEVER_SENT_ORDER_STATUSES
                    )
                    if self._net_margin.additional(unsent_specs) > Decimal(str(balance.free)):
                        raise PortfolioTargetError("net position margin changed after preflight")
                else:
                    await self._require_funding(context, Decimal(str(balance.free)))
            if entry["symbol"] in self._restating:
                return False
            entry["status"] = "submitting"
            await self._save(context)
            return True
        except (PortfolioTargetError, LiveError, OSError, TimeoutError) as exc:
            entry["status"] = "blocked"
            await self._stopped_short(context, exc, under_way=True)
            return False

    def _phase_symbols(self, context: LiveContext) -> set[str]:
        assert self.state is not None
        return (
            set(self.state["amounts"])
            | {p.pair for p in context.ledger.positions_of(self.strategy_id)}
            | {e["symbol"] for e in self._active_orders()}
        )

    def _release_excess(self, context: LiveContext) -> None:
        for entry in self._active_orders():
            if (
                entry["status"] in _NEVER_SENT_ORDER_STATUSES
                and entry["logical_risk"] == StrategyRisk.INCREASE.value
                and self._exceeds_target(context, entry)
            ):
                entry.update(status="planned", retired=True, reserved_margin=0.0)

    def _exceeds_target(self, context: LiveContext, entry: dict[str, Any]) -> bool:
        """Whether sending this increase could carry its holding past the sized quantity."""

        assert self.state is not None
        pair = entry["symbol"]
        side = PositionSide.LONG if entry["side"] == OrderSide.BUY.value else PositionSide.SHORT
        committed = Decimal(str(entry["amount"]))
        for position in context.ledger.positions_of(self.strategy_id):
            if position.pair != pair:
                continue
            if position.side is not side:
                return True
            committed += Decimal(str(self._held_amount(position)))
        for order in context.order_book.all():
            if (
                order.strategy_id != self.strategy_id
                or order.symbol != pair
                or order.logical_risk is not StrategyRisk.INCREASE
                or order.client_order_id == entry["client_order_id"]
            ):
                continue
            if context.order_book.has_pending_fill_projection(order.client_order_id):
                committed += Decimal(str(order.amount))
            elif not order.status.is_terminal:
                committed += Decimal(
                    str(max(0.0, self._delta(order.amount, order.cumulative_filled_quantity)))
                )
        return committed > Decimal(str(self.state["amounts"].get(pair, 0.0))) + Decimal("1e-10")

    async def _require_funding(self, context: LiveContext, free: Decimal) -> None:
        """Refuse what the free balance cannot pay for, one trailing its own fills included."""

        assert self.state is not None
        sent, unsent = await self._phase_costs(context)
        funding = self.state.get("phase_funding")
        available = free if funding is None else min(free, Decimal(str(funding)) - sent)
        if unsent > available:
            raise PortfolioTargetError(_funding_shortfall(context, unsent, available))

    async def _phase_costs(self, context: LiveContext) -> tuple[Decimal, Decimal]:
        """Margin of this phase's increases already sent, and of those still unsent."""

        sent = unsent = Decimal(0)
        for entry in self._active_orders():
            if entry["logical_risk"] != StrategyRisk.INCREASE.value:
                continue
            leverage = Decimal(str(entry["sizing_leverage"]))
            price = await self._order_price(context, entry)
            missing = Decimal(str(max(0.0, self._delta(entry["amount"], entry["filled_quantity"]))))
            outstanding = missing * price / leverage
            if entry["status"] in _FINISHED_ORDER_STATUSES:
                outstanding = Decimal(0)
            entry["reserved_margin"] = float(outstanding)
            if entry["status"] in _NEVER_SENT_ORDER_STATUSES:
                unsent += outstanding
                continue
            filled = Decimal(str(entry["filled_quantity"]))
            sent += outstanding + filled * self._settled_price(context, entry, price) / leverage
        return sent, unsent

    async def _order_price(self, context: LiveContext, entry: dict[str, Any]) -> Decimal:
        price = float(await context.market.get_current_price(entry["symbol"]))
        if not math.isfinite(price) or price <= 0:
            raise PortfolioTargetError("invalid portfolio mark")
        if entry.get("order_type") != OrderType.LIMIT.value:
            return Decimal(str(price))
        if entry["side"] == OrderSide.BUY.value:
            return Decimal(str(entry["price"]))
        return Decimal(str(max(price, entry["price"])))

    @staticmethod
    def _settled_price(context: LiveContext, entry: dict[str, Any], current: Decimal) -> Decimal:
        """The least a unit filled can have taken from the free balance, whichever way it moved."""

        order = context.order_book.get(entry["client_order_id"])
        if order is not None and order.average_fill_price:
            return min(current, Decimal(str(order.average_fill_price)))
        planned = entry.get("price") or entry.get("reference_price")
        return current if planned is None else min(current, Decimal(str(planned)))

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
        dust = {}
        equity = self.state.get("equity", self.state["budget"] / self.capital_weight)
        for pair, side in executable_sides(target, self.state.get("skipped_minimum", {})).items():
            p = held[pair]
            if p.side != side:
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
        self, context: LiveContext, symbol: str, side: OrderSide, price: float, offset_bps: float
    ) -> float:
        """The limit that takes the book at this price, ``offset_bps`` through it.

        Rounded to the venue's tick inward -- down to buy, up to sell -- so the
        tick never carries a fill past the offset it was quoted at. Except where
        the offset is less than a tick, as on a low price: rounded inward it
        would vanish and the order would rest at the price instead of taking
        the book, so it is one tick through the price instead.
        """

        offset = Decimal(str(offset_bps)) / Decimal(10_000)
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

        Sized at the ceiling's limit rather than the price, because a cash
        account is asked for the limit and a later quote may be the widest:
        sized at the price, or at a narrower step, a full allocation would be
        refused for the offset it is short.
        """

        if self.limit_orders is None:
            return price
        limit = self._limit_price(
            context,
            symbol,
            OrderSide.BUY if side is PositionSide.LONG else OrderSide.SELL,
            price,
            self.limit_orders.ceiling_bps,
        )
        return max(price, limit)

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
            reference_price=pending.get("reference_price"),
            timeout=timedelta(seconds=pending["timeout_seconds"]) if limit else None,
            tag="portfolio_rebalance",
        )

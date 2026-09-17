"""Submitting the orders a plan asked for, against a live account.

**The account is the ledger.** Nothing here writes a record of what was sent,
and that is a decision rather than an omission. A rebalance is one operator-run
event; the next run reads the account fresh, and `build_dry_run_plan` refuses
outright when anything is resting or unmanaged. So an order that landed shows
up as a holding and an order that rests shows up as a block -- both visible,
both from the venue rather than from a file that could disagree with it.

A durable order ledger exists in `ohlryn.live.execution`, and it is not usable
here: it identifies every order by a client order id, which KIS does not carry.
Inventing a second, weaker one to sit beside the account would add a thing that
can be wrong without adding an answer the account does not already give.

**What the operator confirms is not the kernel's `intent_hash`.** That one
digests the market prices and the marks too, and both move on every tick, so it
differs between any two runs while a session is open -- it is review evidence
for identical inputs, which is what the kernel says it is, and it was never a
confirmation token.

`confirmation_token` digests what must *not* have changed for a reviewed plan to
still be the right thing to do: the account it is for, the cash and shares in
it, anything resting on it, the weights being aimed at, and the policy. Prices
are deliberately out. A rebalance is a decision to hold certain weights, and the
share counts that decision implies are recomputed at submission -- bounded by
`limit_offset_pct`, which is what says how far the market may have moved and
still be acceptable.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from decimal import Decimal

from ohlryn.allocation import DryRunPlan, IAllocationStrategy, PlanStatus
from ohlryn.allocation.models import AccountSnapshot, PlannedOrder, PlannedOrderSide
from ohlryn.application.allocation.document import AllocationRunRequest, build_venue
from ohlryn.application.allocation.kis import KisAllocationTrader
from ohlryn.application.allocation.session import AllocationSessionError, plan_account
from ohlryn.live.errors import AmbiguousOrderSubmission, DefinitiveOrderRejection

logger = logging.getLogger(__name__)


#: How far an order may reach past the plan's reference price. Well under any
#: number a rebalance would want -- a limit that has to cross five percent of
#: the market is not reaching for a fill, it is paying for one -- and the point
#: is to refuse a typo rather than to tune execution.
_MAX_LIMIT_OFFSET_PCT = Decimal("5")


class AllocationSubmitError(ValueError):
    """The run will not submit, and nothing was sent."""


class AllocationSubmitStopped(RuntimeError):
    """Submission stopped partway. Some orders are live; the plan is not done."""

    def __init__(self, message: str, sent: tuple[SentOrder, ...], unsent: int) -> None:
        super().__init__(message)
        self.sent = sent
        self.unsent = unsent


@dataclass(frozen=True, slots=True)
class SentOrder:
    """One order this run put on the venue, as the venue named it."""

    symbol: str
    side: str
    quantity: int
    limit_price: Decimal
    venue_order_id: str


def confirmation_token(plan: DryRunPlan, snapshot: AccountSnapshot) -> str:
    """What an operator passes back to say "that plan, not whatever you compute now".

    Deliberately not the kernel's `intent_hash`. That digests `market_prices`
    and each holding's `mark_price`, so during a session it differs between the
    dry-run and the submission essentially always -- the command would refuse
    every time, and its message would blame an account change that never
    happened.

    What is in here is the account and the intent. What is out is the market.
    """

    payload = {
        "version": 1,
        "account": snapshot.account_fingerprint,
        "cash_usd": str(snapshot.cash_usd),
        "holdings": sorted((holding.symbol, holding.quantity) for holding in snapshot.holdings),
        "open_orders": sorted(
            (order.symbol, order.side.value, order.quantity) for order in snapshot.open_orders
        ),
        "orders": sorted((order.symbol, order.side.value, order.quantity) for order in plan.orders),
        "status": plan.status.value,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _outcome(exc: BaseException) -> str:
    """What the operator has to go and check, in three words.

    The difference that matters is whether *this* order might be resting. A
    definitive rejection says it is not; an ambiguous submission says it may
    be; anything else never reached the venue at all, because the connector
    refused it first.
    """

    if isinstance(exc, AmbiguousOrderSubmission):
        return "this order may be live"
    if isinstance(exc, DefinitiveOrderRejection):
        return "the venue refused this order"
    return "this order never reached the venue"


def _limit_price(order: PlannedOrder, offset_pct: Decimal) -> Decimal:
    """The price to submit at: the plan's reference, moved to be fillable.

    A limit at exactly the reference price is the price the plan was *marked*
    at, and submitting there leaves a rebalance resting more often than it
    fills. The offset is stated in the document rather than chosen here --
    how far to reach for a fill is a policy about execution cost, and a
    connector picking it silently would be choosing that cost for whoever
    runs it.

    Buys reach up and sells reach down, which is the direction that fills.

    **Not rounded here.** The venue publishes each instrument's own price
    precision and the connector quantizes to it; rounding to some width first
    and letting it round again moves the price by a tick on the values that sit
    on a boundary -- a $2.99 reference at 0.5% is 3.00 rounded once and 3.01
    rounded twice. One rounding, by whoever knows the instrument.
    """

    reach = Decimal("1") + offset_pct / Decimal("100")
    if order.side is PlannedOrderSide.SELL:
        reach = Decimal("1") - offset_pct / Decimal("100")
    return order.reference_price * reach


def build_trader(request: AllocationRunRequest) -> KisAllocationTrader:
    """Narrows `build_venue` the other way.

    `document.build_connector` hands back the type a dry-run may name; this
    hands back the type a submission needs. Both narrow from the concrete
    connector rather than one casting the other, so the type checker verifies
    each narrowing instead of being told to trust a cast.
    """

    return build_venue(request)


async def execute(
    request: AllocationRunRequest,
    strategy: IAllocationStrategy,
    *,
    confirm: str,
    connector: KisAllocationTrader | None = None,
) -> tuple[DryRunPlan, str, tuple[SentOrder, ...]]:
    """Plan, check the confirmation against it, and submit what it asked for."""

    if request.limit_offset_pct is None:
        raise AllocationSubmitError(
            "submitting requires plan.limit_offset_pct; it decides how far an order "
            "reaches for a fill, and this run will not choose that for you"
        )
    offset = request.limit_offset_pct
    # Ranged like the two percents the planner already validates. Saying the
    # document must state it is not saying it may state anything: this one sets
    # the price of a real order, and nothing downstream would refuse the values
    # it can take. `5` typed for `0.5` fills a whole rebalance five percent
    # through the market; a negative one places every order away from it so
    # nothing fills and the account sticks; at `100` a sell prices at zero and
    # past it, negative.
    if not 0 <= offset < _MAX_LIMIT_OFFSET_PCT:
        raise AllocationSubmitError(
            f"plan.limit_offset_pct must be at least 0 and under "
            f"{_MAX_LIMIT_OFFSET_PCT}; {offset} would price an order "
            "somewhere the plan never meant"
        )

    trader = build_trader(request) if connector is None else connector

    async def send(plan: DryRunPlan, snapshot: AccountSnapshot) -> tuple[SentOrder, ...]:
        token = confirmation_token(plan, snapshot)
        if token != confirm:
            raise AllocationSubmitError(
                "this is not the plan you confirmed: the account, what is resting "
                f"on it, or the orders it implies have changed. Confirmed {confirm}, "
                f"this run is {token}. Read the dry-run again."
            )
        if plan.status is PlanStatus.NO_TRADE:
            return ()
        if plan.status is not PlanStatus.READY:
            raise AllocationSubmitError(
                f"plan is {plan.status.value} and will not be submitted: "
                + "; ".join(plan.block_reasons)
            )
        await _require_cash_for_the_buys(plan, trader, offset)
        return await _send_each(plan, trader, offset)

    try:
        session = await plan_account(request, strategy, trader, act=send)
    except AllocationSessionError as exc:
        raise AllocationSubmitError(str(exc)) from None
    # `None` only when no action ran, and one always does on this path.
    return session.plan, session.masked_account, session.result or ()


async def _require_cash_for_the_buys(
    plan: DryRunPlan, venue: KisAllocationTrader, offset: Decimal
) -> None:
    """Refuse a plan whose buys need money the account does not have yet.

    **The planner sizes against net asset value; the venue charges against
    cash.** `deployable_nav` is cash plus every holding marked to market, which
    is the right basis for "what should this portfolio hold". It is not the
    basis KIS checks a buy against -- that is `ord_psbl_frcr_amt`, the cash leg
    alone, which `get_balance` reports as `free`.

    Those agree on an account that is already mostly cash and disagree on one
    that is fully invested. A rotation out of A and into B plans a sell and a
    buy; the sell is submitted first and is a *limit* order, so at the moment
    the buy goes in the sell has not filled and the cash is not there. The
    venue refuses the buy, and the account is left with a live sell and no buy
    -- half-rebalanced, which is the outcome stopping at the first failure
    exists to avoid, arrived at anyway.

    So this asks before anything is sent. Refusing is the whole of it: waiting
    for the sells, or sizing the buys down, would both be this layer quietly
    executing something other than the plan the operator confirmed.
    """

    needed = sum(
        (
            _limit_price(order, offset) * order.quantity
            for order in plan.orders
            if order.side is PlannedOrderSide.BUY
        ),
        start=Decimal("0"),
    )
    if needed <= 0:
        return
    balances = await venue.get_balance()
    usd = balances.get("USD")
    free = Decimal(str(usd.free)) if usd is not None else Decimal("0")
    if needed <= free:
        return
    raise AllocationSubmitError(
        f"the buys in this plan need {needed:.2f} USD and the account has "
        f"{free:.2f} to order with. The planner sizes against net asset value "
        "and the venue charges against cash, so a rebalance that rotates out of "
        "one holding into another cannot go in one run: submit once the sells "
        "have filled and the cash is there"
    )


async def _send_each(
    plan: DryRunPlan, venue: KisAllocationTrader, offset: Decimal
) -> tuple[SentOrder, ...]:
    """Submit the plan's orders in order, stopping at the first that does not land.

    Stopping rather than continuing is the module docstring's argument: these
    orders are not independent the way cancels are.

    What was already sent is carried out on the exception, because that is the
    only place it exists.
    """

    sent: list[SentOrder] = []
    for index, order in enumerate(plan.orders):
        price = _limit_price(order, offset)
        try:
            acknowledgement = await venue.create_order(
                order.symbol,
                order.side.value,
                "LIMIT",
                float(order.quantity),
                price=float(price),
            )
        except Exception as exc:
            # **Every** failure, not only the two submission outcomes. The
            # connector refuses an order before it reaches the venue too --
            # an instrument whose master row carried no price precision or no
            # order-size unit raises `ValueError` out of `round_price` and
            # `round_amount`, and a quantity that rounds to nothing raises
            # `UnsupportedOperation`. Letting any of those past this point
            # loses `sent`, which lives only here: orders would be resting on
            # a funded account with nothing naming them.
            #
            # The two submission outcomes still differ in what the operator
            # does next -- a definitive rejection means that order is not
            # there, an ambiguous one means it may be -- and the message
            # carries whichever it was.
            raise AllocationSubmitStopped(
                f"stopped at order {index + 1} of {len(plan.orders)} "
                f"({order.side.value} {order.quantity} {order.symbol}): "
                f"{_outcome(exc)}: {exc}",
                tuple(sent),
                len(plan.orders) - index,
            ) from exc
        sent.append(
            SentOrder(
                symbol=order.symbol,
                side=order.side.value,
                quantity=order.quantity,
                limit_price=price,
                venue_order_id=acknowledgement.order_id,
            )
        )
        logger.info(
            "allocation submitted %s %d %s at %s (venue order %s)",
            order.side.value,
            order.quantity,
            order.symbol,
            price,
            acknowledgement.order_id,
        )
    return tuple(sent)


def render(plan: DryRunPlan, masked_account: str, sent: tuple[SentOrder, ...]) -> str:
    """What went in, as an operator reads it. No account number."""

    lines = [
        f"account: {masked_account}",
        f"intent: {plan.intent_hash}",
        f"status: {plan.status.value}",
    ]
    if not sent:
        lines.append("nothing was submitted: the plan asked for no orders")
        return "\n".join(lines)
    lines.append(f"submitted {len(sent)} of {len(plan.orders)}:")
    lines.extend(
        f"  {order.side:<4} {order.quantity:>6} {order.symbol} @ {order.limit_price} "
        f"-> venue order {order.venue_order_id}"
        for order in sent
    )
    # Said every time. These are limit orders and an unfilled one rests until
    # the session ends; the next run reads it and refuses to plan over it.
    lines.append(
        "these are limit orders. What does not fill rests until the close, and the "
        "next run will report it rather than plan around it"
    )
    return "\n".join(lines)


__all__ = [
    "AllocationSubmitError",
    "AllocationSubmitStopped",
    "SentOrder",
    "execute",
    "render",
]

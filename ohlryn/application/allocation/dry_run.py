"""One allocation dry-run, from a document to a plan nobody can submit.

**A live read, not a backtest.** It prices the account as it is now and plans
one rebalance from it. A backtest walks a price history and rebalances many
times; that is `ohlryn.backtest.allocation`, and it takes the same strategy
class this does.

A dry-run is something an operator starts, reads and acts on by hand. It opens
no order path, and that is enforced by what can be *named* rather than by what
refuses at runtime: it holds a `KisAllocationClient`, which declares the four
venue calls a plan needs, and `KisAllocationReader` holds the narrower
`KisAccountReadClient`. `create_order` is not in scope in either. The kernel it
feeds cannot submit either, and those are independent.

Naming is what makes the claim survive. `KisUsStockClient.create_order` places
an order, and a guarantee resting on a runtime refusal would expire the day
that method changed.

**The strategy is the one the backtest walks.** `AllocationBacktester` takes an
`IAllocationStrategy` and walks a price history; this takes the same class,
from the same workspace, and plans one rebalance against a live account. Only
the engine around it changes — which is the whole claim this framework makes
about research and live being the same strategy.

The document, the parser and the connector builders live in `document`; the
read-account-and-plan sequence lives in `session`. What is here is the dry-run
itself: it passes no action, and the plan is where it stops.
"""

from __future__ import annotations

from ohlryn.allocation import DryRunPlan, IAllocationStrategy
from ohlryn.allocation.models import AccountSnapshot
from ohlryn.application.allocation.document import (
    AllocationDocumentError,
    AllocationRunRequest,
    build_connector,
)
from ohlryn.application.allocation.kis import KisAllocationClient
from ohlryn.application.allocation.session import (
    AllocationSessionError,
    PlannedSession,
    plan_account,
)
from ohlryn.application.allocation.submit import confirmation_token


async def execute(
    request: AllocationRunRequest,
    strategy: IAllocationStrategy,
    *,
    connector: KisAllocationClient | None = None,
) -> tuple[DryRunPlan, AccountSnapshot, str]:
    """Read the account, price the universe, and plan. Submits nothing.

    The sequence lives in `ohlryn.application.allocation.session`, which a
    submission shares. What makes this a dry-run is that it passes no action:
    the plan is where it stops.
    """

    venue = build_connector(request) if connector is None else connector
    try:
        session: PlannedSession[None] = await plan_account(request, strategy, venue)
    except AllocationSessionError as exc:
        raise AllocationDocumentError(str(exc)) from None
    return session.plan, session.snapshot, session.masked_account


def render(plan: DryRunPlan, snapshot: AccountSnapshot, masked_account: str) -> str:
    """The plan as an operator reads it, with no account number in it."""

    lines = [
        f"account: {masked_account}",
        f"status: {plan.status.value}",
        f"intent: {plan.intent_hash}",
        # What `allocation-submit --confirm` takes. Not the intent hash:
        # that one moves with every price tick, so it would never match.
        f"confirm: {confirmation_token(plan, snapshot)}",
    ]
    lines.append(f"account nav: {plan.account_nav}  deployable: {plan.deployable_nav}")
    if plan.block_reasons:
        lines.append("blocked because:")
        lines.extend(f"  {reason}" for reason in plan.block_reasons)
    if plan.orders:
        lines.append("orders this plan would ask for:")
        lines.extend(
            f"  {order.side.value:<4} {order.quantity:>6} {order.symbol}" for order in plan.orders
        )
    else:
        lines.append("orders this plan would ask for: none")
    # Said every time rather than only when something would trade: a run that
    # printed orders and said nothing else reads like one that placed them.
    lines.append("nothing was submitted; this run has no order path")
    return "\n".join(lines)


__all__ = ["execute", "render"]

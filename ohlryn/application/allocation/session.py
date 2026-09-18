"""Reading one account and planning against it, with the lock held throughout.

Shared by the two things that do it: a dry-run, which stops at the plan, and a
submission, which acts on it. The sequence is the same and the lock has to span
all of it -- planning against a snapshot and then acting outside the lock would
let another run read the account in between and plan against the same cash.

`dry_run` does not host this. That module says it opens no order path, and a
parameter that lets it write would make the sentence untrue while leaving it on
the page. The document and the connector builders are in `document`, so this
module's input type belongs to neither of its two callers.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from ohlryn.allocation import (
    AllocationValidationError,
    DryRunPlan,
    IAllocationStrategy,
    build_dry_run_plan,
    compute_allocation_signal,
)
from ohlryn.allocation.models import AccountSnapshot
from ohlryn.application.allocation.document import AllocationRunRequest
from ohlryn.application.allocation.kis import (
    KisAllocationClient,
    KisAllocationReader,
    require_expected_account,
)
from ohlryn.application.allocation.runtime import AllocationAccountLock

logger = logging.getLogger(__name__)

#: What a caller does with the plan while the lock is still held.
#:
#: Generic in what it *answers*, not in the venue it acts on. A caller needing
#: a wider contract than `KisAllocationClient` -- a submission needs
#: `create_order` -- already holds that object: it built it and handed it in,
#: so a closure has it without this passing it back. What genuinely crosses
#: this boundary is the result, and erasing that to `Any` in a module whose
#: whole argument is that the type is the check would leave the one new type
#: unchecked.
type PlanAction[ResultT] = Callable[[DryRunPlan, AccountSnapshot], Awaitable[ResultT]]


class AllocationSessionError(ValueError):
    """The account or the market will not support a run."""


@dataclass(frozen=True, slots=True)
class PlannedSession[ResultT]:
    """One account, read and planned against, and whatever was done with it.

    The snapshot is here because both callers need it and neither can read it
    again: the lock is released by the time they have this, and a second read
    would answer about a different moment than the plan was built from.
    """

    plan: DryRunPlan
    snapshot: AccountSnapshot
    masked_account: str
    result: ResultT | None


async def plan_account[ResultT](
    request: AllocationRunRequest,
    strategy: IAllocationStrategy,
    connector: KisAllocationClient,
    *,
    act: PlanAction[ResultT] | None = None,
) -> PlannedSession[ResultT]:
    """Read the account, price the universe, plan, and optionally act on it.

    Returns the plan, the snapshot it was built from, the masked account, and
    whatever `act` answered -- `None` when there was none. The masked account
    lets a caller say which account it is showing without ever holding the
    number.

    The connector is built by the caller, not here, which is what keeps the
    narrow contract narrow: a dry-run hands in a `KisAllocationClient` and
    cannot name `create_order` anywhere in its own code, while a submission
    builds the wider type it needs. Building one here would have to pick one
    type for both.

    Every guarantee here is an *ordering*, and an ordering that nothing
    executes is an ordering nothing checks.
    """

    # Confirmed before the venue is contacted at all. The fingerprint is a pure
    # digest of the account number this run was constructed with, so it costs
    # nothing -- while `initialize()` mints an OAuth token, mints an approval
    # key and persists the token to disk. Checking afterwards means a run
    # pointed at the wrong account mints and stores a live bearer token for it
    # and only then refuses.
    require_expected_account(connector.account_fingerprint, request.expected_fingerprint)
    try:
        # Taken before the connection is opened, not merely before the account
        # is read: two runs of one account otherwise both mint a token and both
        # write the same cache file before either discovers the other.
        #
        # The lock is deliberately *not* under any directory this document
        # names. Two documents disagreeing about that directory is the accident
        # it exists to prevent -- see `ohlryn.application.accounts`.
        with AllocationAccountLock(connector.account_fingerprint):
            await connector.initialize()
            reader = KisAllocationReader(
                client=connector,
                account_fingerprint=connector.account_fingerprint,
                expected_account_fingerprint=request.expected_fingerprint,
            )
            snapshot = await reader.read_snapshot()
            # Daily candles, which KIS serves for years -- the minute window is
            # about 34 days and a monthly signal reaches far past it.
            since = datetime.now(UTC) - timedelta(days=request.lookback_days)
            price_data = {
                symbol: await connector.fetch_ohlcv(symbol, "1d", limit=100_000, since=since)
                for symbol in request.universe
            }
            try:
                signal = compute_allocation_signal(
                    strategy=strategy,
                    price_data=price_data,
                    as_of=datetime.now(UTC),
                    params=request.strategy_params,
                )
            except AllocationValidationError as exc:
                raise AllocationSessionError(str(exc)) from None
            prices = {
                symbol: Decimal(str(await connector.get_current_price(symbol)))
                for symbol in request.universe
            }
            plan = build_dry_run_plan(
                snapshot=snapshot,
                target_weights=signal.target_weights,
                market_prices=prices,
                allowed_universe=set(request.universe),
                capital_utilization_pct=request.capital_utilization_pct,
                rebalance_tolerance_pct=request.rebalance_tolerance_pct,
            )
            # Inside the lock. Acting on a plan after releasing it would let
            # another run read the account against the cash this one is about
            # to spend.
            acted = None if act is None else await act(plan, snapshot)
        return PlannedSession(plan, snapshot, connector.masked_account, acted)
    finally:
        # Closing is teardown, and teardown failing is not a reason to lose
        # what the run did. A socket that will not close after orders went in
        # would otherwise replace the result with an `OSError` -- and the
        # result is the only record those orders have.
        try:
            await connector.close()
        except Exception:
            logger.warning("kis connector did not close cleanly", exc_info=True)


__all__ = ["AllocationSessionError", "PlanAction", "PlannedSession", "plan_account"]

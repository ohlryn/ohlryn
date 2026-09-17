"""One allocation dry-run, from a document to a plan nobody can submit.

**A live read, not a backtest.** It prices the account as it is now and plans
one rebalance from it. A backtest walks a price history and rebalances many
times; that is `ohlryn.backtest.allocation`, and it takes the same strategy
class this does.

A dry-run is something an operator starts, reads and acts on by hand. It opens
no order path, and that is enforced by what can be *named* rather than by what
refuses at runtime: this holds a `KisAllocationClient`, which declares the four
venue calls a plan needs, and `KisAllocationReader` holds the narrower
`KisAccountReadClient`. `create_order` is not in scope in either. The kernel it
feeds cannot submit either, and those are independent.

Naming is what makes the claim survive. `KisUsStockClient.create_order` raises
`UnsupportedOperation` today, but that refusal is exactly what wiring order
submission removes -- a guarantee resting on it would expire silently.

**The strategy is the one the backtest walks.** `AllocationBacktester` takes an
`IAllocationStrategy` and walks a price history; this takes the same class,
from the same workspace, and plans one rebalance against a live account. Only
the engine around it changes — which is the whole claim this framework makes
about research and live being the same strategy.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from ohlryn.allocation import (
    AllocationValidationError,
    DryRunPlan,
    IAllocationStrategy,
    build_dry_run_plan,
    compute_allocation_signal,
)
from ohlryn.application.allocation.kis import (
    KisAllocationClient,
    KisAllocationReader,
    require_expected_account,
)
from ohlryn.application.allocation.runtime import AllocationAccountLock
from ohlryn.application.live.account import resolve_credentials
from ohlryn.config import parse_jsonc

logger = logging.getLogger(__name__)


class AllocationDryRunError(ValueError):
    """The document, the account or the environment will not support a run."""


@dataclass(frozen=True, slots=True)
class DryRunRequest:
    """One document, read and checked before anything reaches the venue."""

    credential_envs: dict[str, str]
    expected_fingerprint: str
    state_directory: Path
    testnet: bool
    workspace: Path
    strategy_name: str
    strategy_params: dict[str, object]
    universe: tuple[str, ...]
    lookback_days: int
    capital_utilization_pct: Decimal
    rebalance_tolerance_pct: Decimal


def _decimal(value: object, label: str) -> Decimal:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise AllocationDryRunError(f"allocation dry-run {label} must be a number") from exc
    if not parsed.is_finite():
        raise AllocationDryRunError(f"allocation dry-run {label} must be a finite number")
    return parsed


def _mapping(document: Any, label: str) -> dict[str, Any]:
    if not isinstance(document, dict):
        raise AllocationDryRunError(f"allocation dry-run {label} must be an object")
    return document


def read_request(path: Path) -> DryRunRequest:
    """Parse and check a dry-run document without touching the account."""

    # JSONC, like every other document this repository asks an operator to
    # write. A live document is the one most likely to carry a comment saying
    # which account it points at.
    try:
        document = parse_jsonc(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise AllocationDryRunError(f"cannot read {path}") from exc
    except ValueError as exc:
        raise AllocationDryRunError(f"{path} is not valid JSONC: {exc}") from exc

    root = _mapping(document, "document")
    account = _mapping(root.get("account"), "account")
    plan = _mapping(root.get("plan"), "plan")
    credentials = _mapping(account.get("credentials"), "account credentials")
    for required in ("app_key_env", "app_secret_env", "account_no_env"):
        if required not in credentials:
            raise AllocationDryRunError(f"allocation dry-run credentials requires {required}")

    fingerprint = account.get("expected_account_fingerprint")
    if not isinstance(fingerprint, str) or not fingerprint.strip():
        raise AllocationDryRunError(
            "allocation dry-run requires account.expected_account_fingerprint; "
            "without it a run cannot tell which account it reached"
        )

    directory = account.get("state_directory")
    if not isinstance(directory, str) or not directory.strip():
        raise AllocationDryRunError("allocation dry-run requires account.state_directory")

    strategy = _mapping(root.get("strategy"), "strategy")
    workspace = strategy.get("workspace")
    name = strategy.get("name")
    if not isinstance(workspace, str) or not workspace.strip():
        raise AllocationDryRunError("allocation dry-run requires strategy.workspace")
    if not isinstance(name, str) or not name.strip():
        raise AllocationDryRunError("allocation dry-run requires strategy.name")
    universe = strategy.get("universe")
    if (
        not isinstance(universe, list)
        or not universe
        or not all(isinstance(symbol, str) and symbol.strip() for symbol in universe)
    ):
        raise AllocationDryRunError("allocation dry-run requires a non-empty strategy.universe")
    lookback = strategy.get("lookback_days", 730)
    if not isinstance(lookback, int) or lookback < 1:
        raise AllocationDryRunError("allocation dry-run strategy.lookback_days must be a day count")

    # Spelled the way every other live path spells it (`venue.testnet` in a bot
    # config), because a run that cannot be rehearsed against the paper gateway
    # has its first execution against a funded account.
    testnet = account.get("testnet", False)
    if type(testnet) is not bool:
        raise AllocationDryRunError("allocation dry-run account testnet must be true or false")

    return DryRunRequest(
        credential_envs={str(key): str(value) for key, value in credentials.items()},
        expected_fingerprint=fingerprint.strip(),
        state_directory=Path(directory).expanduser(),
        testnet=testnet,
        workspace=Path(workspace).expanduser(),
        strategy_name=name.strip(),
        strategy_params=dict(_mapping(strategy.get("params", {}), "strategy params")),
        universe=tuple(sorted({symbol.strip().upper() for symbol in universe})),
        lookback_days=lookback,
        capital_utilization_pct=_decimal(
            plan.get("capital_utilization_pct"), "capital_utilization_pct"
        ),
        rebalance_tolerance_pct=_decimal(
            plan.get("rebalance_tolerance_pct"), "rebalance_tolerance_pct"
        ),
    )


def load_strategy(request: DryRunRequest) -> IAllocationStrategy:
    """The strategy class this document names, from its workspace.

    The same call the backtest makes, so the object that plans here is the one
    that was walked there.
    """

    from ohlryn.strategy.loader import StrategyNotFoundError, load_allocation_strategy

    try:
        return load_allocation_strategy(request.workspace, request.strategy_name)
    except StrategyNotFoundError as exc:
        raise AllocationDryRunError(str(exc)) from None


def build_connector(request: DryRunRequest) -> KisAllocationClient:
    """The venue connection this document asks for, narrowed on the way out.

    The return type is the reason this is a function rather than two lines
    inside `execute`. `KisUsStockClient` is wider than a dry-run may use; it is
    built here and handed back as `KisAllocationClient`, so the caller never
    holds a name it must not call.
    """

    from ohlryn.live import KisUsStockClient

    credentials = resolve_credentials(request.credential_envs)
    return KisUsStockClient(
        app_key=credentials["app_key"],
        app_secret=credentials["app_secret"],
        account_no=credentials["account_no"],
        testnet=request.testnet,
        # Under the account, where the lock already lives. A flat
        # `state_directory/venue-token.json` is shared by every account that
        # names the same state root, while the lock is per account and so does
        # not serialize them -- two accounts then overwrite each other's token
        # and each re-mints what the cache exists to avoid.
        #
        # The expected fingerprint rather than the connector's own, because the
        # connector does not exist yet; `execute` refuses the run if the two
        # disagree, so the cache a run reads is always the account it verified.
        token_cache_path=(
            request.state_directory / request.expected_fingerprint / "venue-token.json"
        ),
    )


async def execute(
    request: DryRunRequest,
    strategy: IAllocationStrategy,
    *,
    connector: KisAllocationClient | None = None,
) -> tuple[DryRunPlan, str]:
    """Read the account, price the universe, and plan. Submits nothing.

    Returns the plan and the masked account it was built for, so a caller can
    say which account it is showing without ever holding the number.

    The connector is an argument so that this composition can be driven by a
    fake. Every guarantee here is an *ordering* -- the account is confirmed
    before anything is spent, the lock is held before anything is read -- and
    an ordering that nothing executes is an ordering nothing checks.
    """

    connector = build_connector(request) if connector is None else connector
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
        with AllocationAccountLock(request.state_directory, connector.account_fingerprint):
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
                raise AllocationDryRunError(str(exc)) from None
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
        return plan, connector.masked_account
    finally:
        await connector.close()


def render(plan: DryRunPlan, masked_account: str) -> str:
    """The plan as an operator reads it, with no account number in it."""

    lines = [
        f"account: {masked_account}",
        f"status: {plan.status.value}",
        f"intent: {plan.intent_hash}",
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


__all__ = [
    "AllocationDryRunError",
    "DryRunRequest",
    "build_connector",
    "execute",
    "load_strategy",
    "read_request",
    "render",
]

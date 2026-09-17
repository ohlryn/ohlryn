"""The document both live allocation commands read, and what it resolves to.

One document, two commands. A dry-run stops at the plan and a submission acts
on it, but they are told the same things -- which account, which strategy, which
universe, what policy -- so they read the same file through the same parser.

This is its own module rather than living in either command because
`session.py` takes the parsed request as its input, and a shared module whose
input type lives inside one of its callers can only import it under
`TYPE_CHECKING`. That import was the tell.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ohlryn.allocation import IAllocationStrategy
from ohlryn.application.allocation.kis import KisAllocationClient
from ohlryn.application.live.account import resolve_credentials
from ohlryn.config import parse_jsonc

if TYPE_CHECKING:
    from ohlryn.live import KisUsStockClient

logger = logging.getLogger(__name__)


class AllocationDocumentError(ValueError):
    """The document, the account or the environment will not support a run."""


@dataclass(frozen=True, slots=True)
class AllocationRunRequest:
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
    #: How far a submitted order reaches for a fill, as a percent of the
    #: planned reference price. `None` when the document does not say, which
    #: a dry-run does not need and a submission refuses.
    limit_offset_pct: Decimal | None


def _decimal(value: object, label: str) -> Decimal:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise AllocationDocumentError(f"allocation document {label} must be a number") from exc
    if not parsed.is_finite():
        raise AllocationDocumentError(f"allocation document {label} must be a finite number")
    return parsed


def _mapping(document: Any, label: str) -> dict[str, Any]:
    if not isinstance(document, dict):
        raise AllocationDocumentError(f"allocation document {label} must be an object")
    return document


def read_request(path: Path) -> AllocationRunRequest:
    """Parse and check a dry-run document without touching the account."""

    # JSONC, like every other document this repository asks an operator to
    # write. A live document is the one most likely to carry a comment saying
    # which account it points at.
    try:
        document = parse_jsonc(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise AllocationDocumentError(f"cannot read {path}") from exc
    except ValueError as exc:
        raise AllocationDocumentError(f"{path} is not valid JSONC: {exc}") from exc

    root = _mapping(document, "document")
    account = _mapping(root.get("account"), "account")
    plan = _mapping(root.get("plan"), "plan")
    credentials = _mapping(account.get("credentials"), "account credentials")
    for required in ("app_key_env", "app_secret_env", "account_no_env"):
        if required not in credentials:
            raise AllocationDocumentError(f"allocation document credentials requires {required}")

    fingerprint = account.get("expected_account_fingerprint")
    if not isinstance(fingerprint, str) or not fingerprint.strip():
        raise AllocationDocumentError(
            "allocation document requires account.expected_account_fingerprint; "
            "without it a run cannot tell which account it reached"
        )

    directory = account.get("state_directory")
    if not isinstance(directory, str) or not directory.strip():
        raise AllocationDocumentError("allocation document requires account.state_directory")

    strategy = _mapping(root.get("strategy"), "strategy")
    workspace = strategy.get("workspace")
    name = strategy.get("name")
    if not isinstance(workspace, str) or not workspace.strip():
        raise AllocationDocumentError("allocation document requires strategy.workspace")
    if not isinstance(name, str) or not name.strip():
        raise AllocationDocumentError("allocation document requires strategy.name")
    universe = strategy.get("universe")
    if (
        not isinstance(universe, list)
        or not universe
        or not all(isinstance(symbol, str) and symbol.strip() for symbol in universe)
    ):
        raise AllocationDocumentError("allocation document requires a non-empty strategy.universe")
    lookback = strategy.get("lookback_days", 730)
    if not isinstance(lookback, int) or lookback < 1:
        raise AllocationDocumentError(
            "allocation document strategy.lookback_days must be a day count"
        )

    # Spelled the way every other live path spells it (`venue.testnet` in a bot
    # config), because a run that cannot be rehearsed against the paper gateway
    # has its first execution against a funded account.
    testnet = account.get("testnet", False)
    if type(testnet) is not bool:
        raise AllocationDocumentError("allocation document account testnet must be true or false")

    return AllocationRunRequest(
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
        limit_offset_pct=(
            None
            if plan.get("limit_offset_pct") is None
            else _decimal(plan.get("limit_offset_pct"), "limit_offset_pct")
        ),
    )


def load_strategy(request: AllocationRunRequest) -> IAllocationStrategy:
    """The strategy class this document names, from its workspace.

    The same call the backtest makes, so the object that plans here is the one
    that was walked there.
    """

    from ohlryn.strategy.loader import StrategyNotFoundError, load_allocation_strategy

    try:
        return load_allocation_strategy(request.workspace, request.strategy_name)
    except StrategyNotFoundError as exc:
        raise AllocationDocumentError(str(exc)) from None


def build_connector(request: AllocationRunRequest) -> KisAllocationClient:
    """The venue connection this document asks for, narrowed on the way out.

    The return type is the reason this is a function rather than two lines
    inside `execute`. `KisUsStockClient` is wider than a dry-run may use; it is
    built here and handed back as `KisAllocationClient`, so the caller never
    holds a name it must not call.

    A submission needs a wider view of the same object and asks for it by name
    with `submit.build_trader`. Both narrow from the concrete connector, which
    is what lets the type checker verify each narrowing instead of being told
    to trust one.
    """

    return build_venue(request)


def build_venue(request: AllocationRunRequest) -> KisUsStockClient:
    """The concrete connector, before anyone narrows it.

    Typed concretely on purpose. Answering `Any` here would make every
    narrowing below vacuous -- `Any` satisfies each Protocol without the type
    checker looking -- and the point of the two narrowing functions is that it
    does look.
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


__all__ = [
    "AllocationDocumentError",
    "AllocationRunRequest",
    "build_connector",
    "build_venue",
    "load_strategy",
    "read_request",
]

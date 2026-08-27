"""Focused safety and policy tests for the pure allocation planner."""

from decimal import Decimal

import pytest

from ohlryn.allocation import (
    AccountSnapshot,
    HoldingSnapshot,
    OpenOrderSnapshot,
    PlannedOrderSide,
    PlanStatus,
    build_dry_run_plan,
)


def _plan(
    snapshot: AccountSnapshot,
    *,
    target_weights: dict[str, Decimal] | None = None,
    market_prices: dict[str, Decimal] | None = None,
    allowed_universe: set[str] | None = None,
    capital_utilization_pct: Decimal = Decimal("99"),
    rebalance_tolerance_pct: Decimal = Decimal("2"),
):
    return build_dry_run_plan(
        snapshot=snapshot,
        target_weights={"ALPHA": Decimal("1")} if target_weights is None else target_weights,
        market_prices={"ALPHA": Decimal("100")} if market_prices is None else market_prices,
        allowed_universe={"ALPHA"} if allowed_universe is None else allowed_universe,
        capital_utilization_pct=capital_utilization_pct,
        rebalance_tolerance_pct=rebalance_tolerance_pct,
    )


@pytest.mark.parametrize("quantity", [-1, Decimal("1.5")], ids=["short", "fractional"])
def test_blocks_unsupported_holding_quantities(quantity) -> None:
    snapshot = AccountSnapshot(
        account_fingerprint="fixture:account",
        cash_usd=Decimal("10000"),
        holdings=(HoldingSnapshot("ALPHA", quantity, Decimal("100")),),
    )

    plan = _plan(snapshot)

    assert plan.status is PlanStatus.BLOCKED
    assert plan.orders == ()
    assert plan.block_reasons == (f"invalid_holding_quantity:ALPHA:{quantity}",)


def test_planner_rejects_an_invalid_target_symbol_even_when_callers_bypass_signal_validation() -> (
    None
):
    snapshot = AccountSnapshot(account_fingerprint="fixture:account", cash_usd=Decimal("10000"))

    plan = _plan(
        snapshot,
        target_weights={"BAD SYMBOL": Decimal("1")},
        market_prices={"BAD SYMBOL": Decimal("100")},
        allowed_universe={"BAD SYMBOL"},
    )

    assert plan.status is PlanStatus.BLOCKED
    assert plan.orders == ()
    assert plan.block_reasons == ("invalid_target_symbol:'BAD SYMBOL'",)


def test_rebalance_tolerance_is_an_absolute_percentage_point_band() -> None:
    inside = _plan(
        AccountSnapshot(
            account_fingerprint="fixture:account",
            cash_usd=Decimal("100"),
            holdings=(HoldingSnapshot("ALPHA", 99, Decimal("100")),),
        )
    )
    outside = _plan(
        AccountSnapshot(
            account_fingerprint="fixture:account",
            cash_usd=Decimal("400"),
            holdings=(HoldingSnapshot("ALPHA", 96, Decimal("100")),),
        )
    )

    assert inside.status is PlanStatus.NO_TRADE
    assert inside.orders == ()
    assert outside.status is PlanStatus.READY
    assert [(order.side.value, order.symbol, order.quantity) for order in outside.orders] == [
        ("BUY", "ALPHA", 3)
    ]
    assert outside.estimated_residual_cash_usd == Decimal("100")


@pytest.mark.parametrize(
    ("snapshot", "changes", "reason"),
    [
        (
            AccountSnapshot(account_fingerprint="fixture:account", cash_usd=Decimal("0")),
            {},
            "invalid_account_nav:0",
        ),
        (
            AccountSnapshot(
                account_fingerprint="fixture:account",
                cash_usd=Decimal("100"),
                holdings=(HoldingSnapshot("BETA", 1, Decimal("100")),),
            ),
            {},
            "unmanaged_holding:BETA",
        ),
        (
            AccountSnapshot(
                account_fingerprint="fixture:account",
                cash_usd=Decimal("10000"),
                open_orders=(OpenOrderSnapshot("ALPHA", PlannedOrderSide.BUY, 1),),
            ),
            {},
            "open_order:BUY:ALPHA:1",
        ),
        (
            AccountSnapshot(account_fingerprint="fixture:account", cash_usd=Decimal("10000")),
            {"market_prices": {}},
            "missing_price:ALPHA",
        ),
        (
            AccountSnapshot(account_fingerprint="fixture:account", cash_usd=Decimal("10000")),
            {"capital_utilization_pct": Decimal("101")},
            "invalid_capital_utilization_pct:101",
        ),
        (
            AccountSnapshot(account_fingerprint="fixture:account", cash_usd=Decimal("10000")),
            {"rebalance_tolerance_pct": Decimal("101")},
            "invalid_rebalance_tolerance_pct:101",
        ),
    ],
    ids=["bad-nav", "unmanaged", "open-order", "missing-price", "utilization", "tolerance"],
)
def test_unsafe_account_or_policy_input_returns_a_blocked_plan(snapshot, changes, reason) -> None:
    plan = _plan(snapshot, **changes)

    assert plan.status is PlanStatus.BLOCKED
    assert plan.orders == ()
    assert plan.target_quantities == {}
    assert plan.block_reasons == (reason,)


def test_non_finite_weight_and_price_are_reported_without_decimal_arithmetic_failure() -> None:
    plan = _plan(
        AccountSnapshot(account_fingerprint="fixture:account", cash_usd=Decimal("10000")),
        target_weights={"ALPHA": Decimal("NaN")},
        market_prices={"ALPHA": Decimal("NaN")},
    )

    assert plan.status is PlanStatus.BLOCKED
    assert plan.block_reasons == ("invalid_target_weight:ALPHA:NaN", "missing_price:ALPHA")


@pytest.mark.parametrize(
    ("snapshot", "reason"),
    [
        (
            AccountSnapshot(
                account_fingerprint="fixture:account",
                cash_usd=Decimal("100"),
                holdings=(
                    HoldingSnapshot("ALPHA", 1, Decimal("100")),
                    HoldingSnapshot("ALPHA", 2, Decimal("100")),
                ),
            ),
            "duplicate_holding:ALPHA",
        ),
        (
            AccountSnapshot(
                account_fingerprint="fixture:account",
                cash_usd=Decimal("-100"),
                holdings=(HoldingSnapshot("ALPHA", 2, Decimal("100")),),
            ),
            "invalid_cash_usd:-100",
        ),
        (
            AccountSnapshot(
                account_fingerprint="fixture:account",
                cash_usd=Decimal("10000"),
                holdings=(HoldingSnapshot("ALPHA", 1, Decimal("-100")),),
            ),
            "invalid_holding_mark_price:ALPHA:-100",
        ),
    ],
    ids=["duplicate-holding", "negative-cash", "negative-mark"],
)
def test_internally_inconsistent_account_snapshot_is_blocked(snapshot, reason) -> None:
    plan = _plan(snapshot)

    assert plan.status is PlanStatus.BLOCKED
    assert plan.orders == ()
    assert plan.block_reasons == (reason,)

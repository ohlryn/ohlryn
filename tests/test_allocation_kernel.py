"""Generic behavior oracle for the read-only allocation kernel."""

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

from ohlryn.allocation import (
    AccountSnapshot,
    AllocationContext,
    AllocationValidationError,
    HoldingSnapshot,
    PlanStatus,
    build_dry_run_plan,
    compute_allocation_signal,
    validate_target_weights,
)


class RotationStrategy:
    """An ordinary Python strategy; no scorer, recipe, or base-class DSL."""

    def compute_weights(self, context: AllocationContext) -> dict[str, float]:
        assert context.as_of == datetime(2026, 6, 30, tzinfo=UTC)
        assert all(
            frame["date"].max() <= pd.Timestamp(context.as_of)
            for frame in context.price_data.values()
        )
        return {"ALPHA": 0.6, "BETA": 0.4}


def _prices() -> dict[str, pd.DataFrame]:
    dates = pd.to_datetime(["2026-05-29", "2026-06-30", "2026-07-01", "2026-07-20"], utc=True)
    return {
        symbol: pd.DataFrame({"date": dates, "close": closes})
        for symbol, closes in {
            "ALPHA": [250, 300, 301, 310],
            "BETA": [95, 100, 101, 102],
        }.items()
    }


def test_generic_strategy_to_deterministic_read_only_plan() -> None:
    golden = json.loads(
        (Path(__file__).parent / "fixtures" / "allocation-kernel-v1.json").read_text()
    )["expected"]
    signal = compute_allocation_signal(
        strategy=RotationStrategy(),
        price_data=_prices(),
        as_of=datetime(2026, 7, 21, tzinfo=UTC),
    )
    snapshot = AccountSnapshot(
        account_fingerprint="fixture:account",
        cash_usd=Decimal("400"),
        holdings=(HoldingSnapshot(symbol="ALPHA", quantity=2, mark_price=Decimal("300")),),
    )

    first = build_dry_run_plan(
        snapshot=snapshot,
        target_weights=signal.target_weights,
        market_prices={"BETA": Decimal("100"), "ALPHA": Decimal("300")},
        allowed_universe={"BETA", "ALPHA"},
        capital_utilization_pct=Decimal("99"),
        rebalance_tolerance_pct=Decimal("2"),
    )
    second = build_dry_run_plan(
        snapshot=snapshot,
        target_weights={"BETA": Decimal("0.4"), "ALPHA": Decimal("0.6")},
        market_prices={"ALPHA": Decimal("300"), "BETA": Decimal("100")},
        allowed_universe={"ALPHA", "BETA"},
        capital_utilization_pct=Decimal("99"),
        rebalance_tolerance_pct=Decimal("2"),
    )

    assert signal.signal_date.isoformat() == golden["signal_date"]
    assert signal.data_cutoff.isoformat() == golden["data_cutoff"]
    assert {symbol: str(weight) for symbol, weight in signal.target_weights.items()} == golden[
        "target_weights"
    ]
    assert first.status is PlanStatus.READY
    assert first.target_quantities == golden["target_quantities"]
    assert [[order.side.value, order.symbol, order.quantity] for order in first.orders] == golden[
        "orders"
    ]
    assert str(first.estimated_residual_cash_usd) == golden["estimated_residual_cash_usd"]
    assert first == second
    assert first.intent_hash == golden["intent_hash"]
    with pytest.raises(TypeError):
        signal.target_weights["ALPHA"] = Decimal("1")  # type: ignore[index]
    with pytest.raises(TypeError):
        first.target_quantities["ALPHA"] = 999  # type: ignore[index]


def test_signal_rejects_an_incomplete_final_month() -> None:
    prices = {
        "ALPHA": pd.DataFrame(
            {"date": pd.to_datetime(["2026-07-01", "2026-07-20"], utc=True), "close": [100, 101]}
        )
    }

    with pytest.raises(AllocationValidationError, match="no completed month-end"):
        compute_allocation_signal(
            strategy=RotationStrategy(),
            price_data=prices,
            as_of=datetime(2026, 7, 21, tzinfo=UTC),
        )


def test_signal_fails_closed_when_one_symbol_lacks_the_expected_completed_month() -> None:
    prices = _prices()
    prices["BETA"] = prices["BETA"].loc[prices["BETA"]["date"] < "2026-06-30"]

    with pytest.raises(AllocationValidationError, match=r"stale.*BETA.*2026-06-30"):
        compute_allocation_signal(
            strategy=RotationStrategy(),
            price_data=prices,
            as_of=datetime(2026, 7, 21, tzinfo=UTC),
        )


@pytest.mark.parametrize(
    ("weights", "message"),
    [
        ({}, "total"),
        ({"": 1}, "symbol"),
        ({"BAD SYMBOL": 1}, "symbol"),
        ({"ALPHA": Decimal("NaN")}, "weight"),
        ({"ALPHA": Decimal("-0.1"), "BETA": Decimal("1.1")}, "weight"),
        ({"ALPHA": Decimal("0.9")}, "total"),
    ],
)
def test_target_validation_rejects_unsafe_strategy_output(weights, message: str) -> None:
    with pytest.raises(AllocationValidationError, match=message):
        validate_target_weights(weights)

"""``report_projection``'s drawdown/equity numbers, and its refusal to guess
a missing safety column as "no drawdown" instead of "could not compute"."""

from __future__ import annotations

import pandas as pd
import pytest

from ohlryn.application.reference.report_projection import calculate_trade_mdd


def _frame(**columns: list[float]) -> pd.DataFrame:
    index = pd.to_datetime(
        [f"2026-01-0{i + 1}T00:00:00Z" for i in range(len(next(iter(columns.values()))))]
    )
    return pd.DataFrame(columns, index=index).rename_axis("timestamp")


def test_no_curve_at_all_returns_none_not_zero() -> None:
    assert calculate_trade_mdd(None) is None
    assert calculate_trade_mdd(pd.DataFrame()) is None


def test_a_real_drawdown_is_computed() -> None:
    frame = _frame(
        equity=[100.0, 80.0, 90.0],
        capital=[100.0, 90.0, 90.0],
        min_equity=[100.0, 80.0, 90.0],
    )

    mdd = calculate_trade_mdd(frame)

    assert mdd is not None
    assert mdd != 0.0


def test_a_missing_min_equity_column_raises_instead_of_reporting_zero() -> None:
    frame = _frame(equity=[100.0, 90.0], capital=[100.0, 100.0])

    with pytest.raises(ValueError, match="min_equity"):
        calculate_trade_mdd(frame)


def test_a_missing_capital_column_raises_instead_of_reporting_zero() -> None:
    frame = _frame(equity=[100.0, 90.0], min_equity=[100.0, 90.0])

    with pytest.raises(ValueError, match="capital"):
        calculate_trade_mdd(frame)


def test_a_gap_in_a_safety_column_raises_instead_of_reporting_zero() -> None:
    frame = _frame(equity=[100.0, 90.0], capital=[100.0, 100.0], min_equity=[100.0, float("nan")])

    with pytest.raises(ValueError, match="min_equity"):
        calculate_trade_mdd(frame)

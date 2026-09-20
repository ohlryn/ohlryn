"""Strategy helpers keep the historical frame and timeframe behavior."""

from __future__ import annotations

import pandas as pd
import pytest

from ohlryn.strategy import merge_informative_pair, timeframe_to_minutes


@pytest.mark.parametrize(
    ("timeframe", "minutes"),
    [("30s", 0), ("1m", 1), ("1h", 60), ("1d", 1440), ("1w", 10080), ("1M", 43200), ("1y", 525600)],
)
def test_timeframe_to_minutes_preserves_strategy_units(timeframe: str, minutes: int) -> None:
    assert timeframe_to_minutes(timeframe) == minutes


def test_merge_informative_pair_uses_only_closed_candles() -> None:
    base = pd.DataFrame(
        {
            "date": pd.to_datetime(["2026-01-01 14:45", "2026-01-01 15:00", "2026-01-01 15:45"]),
            "close": [10, 11, 12],
        }
    )
    informative = pd.DataFrame(
        {
            "date": pd.to_datetime(["2026-01-01 14:00", "2026-01-01 15:00"]),
            "signal": [2, 3],
        }
    )

    result = merge_informative_pair(base, informative, "15m", "1h")

    assert result["signal_1h"].tolist() == [2, 2, 3]
    assert "date_merge_1h" not in result
    pd.testing.assert_frame_equal(base, pd.DataFrame({"date": base["date"], "close": [10, 11, 12]}))


def test_merge_informative_pair_rejects_faster_informative_frame() -> None:
    base = pd.DataFrame({"date": pd.to_datetime(["2026-01-01"])})

    with pytest.raises(ValueError, match="faster timeframe"):
        merge_informative_pair(base, base.copy(), "1h", "15m")

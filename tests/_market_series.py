"""Shared non-price market series for the suites that read one."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)


def open_interest_series(
    instrument_id: str = "BTC-USDT",
    count: int = 3,
    timeframe: timedelta = timedelta(hours=4),
    start: datetime = _EPOCH,
):
    """One validated open-interest series for the market-series suites."""

    import pandas as pd

    from ohlryn.data import MarketSeriesFrame

    return MarketSeriesFrame(
        instrument_id,
        "open_interest",
        timeframe,
        pd.DataFrame(
            {
                "date": [start + timeframe * step for step in range(count)],
                "open_interest": [1000.0 + step for step in range(count)],
            }
        ),
    )

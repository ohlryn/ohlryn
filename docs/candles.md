---
title: "Candle inputs"
section: "Configuration and data"
purpose: "Check the price and time fields for each candle."
---

# Candle inputs

The immutable candle and frame contracts shared by all data sources.

`ohlryn.data.candles` owns the immutable, storage-agnostic `CandleFrame`
contract. A candle is one row of a frame: an aware UTC `open_time` and finite
OHLCV numbers. Volume cannot be negative, and high/low must enclose open and
close.

Its interval is half-open: `[open_time, open_time + timeframe)`. There is
no object per candle: a frame holds its candles as read-only columns --
`open_time` as `datetime64[us]` (UTC instants, naive by NumPy's convention) and
`open`, `high`, `low`, `close` and `volume` as float64 -- all of one length.
`len(frame)` is the candle count and `frame.open_time_at(i)` is one open time as
an aware UTC `datetime`.

Build from mapping rows or `CandleFrame.from_columns(instrument_id, timeframe, open_times, columns)`. Both report the first violation in the earliest invalid row.

| Field | Validation |
| --- | --- |
| Instrument and interval | One nonempty ID and one positive `timedelta` |
| Order | Unique ascending half-open intervals without overlap. Adjacent intervals may touch. Gaps remain. No sorting, filling, session filtering or merging. |
| Time | Both endpoints must fit Python `datetime`. Check `utcoffset()` once. Naive and nonzero-offset times are rejected. Failures raise `SpecValidationError`. |
| Numbers | OHLCV uses float64. Reject integers that cannot be represented exactly. |

UTC normalization preserves calendar fields and `fold` with `datetime.UTC` without calling `astimezone()`.

`CandleFrame.fingerprint()` and `candle_columns_fingerprint` return the same SHA-256. Hash `ohlryn.candle-frame.columns.v1`, instrument ID, timeframe, row count, open times in microseconds and OHLCV in order. Times and float64 values are little-endian, with zeros encoded as positive zero.

```python
from datetime import UTC, datetime, timedelta

from ohlryn.data import CandleFrame

frame = CandleFrame(
    instrument_id="BTC-USDT",
    timeframe=timedelta(minutes=5),
    candles=[
        {
            "open_time": datetime(2026, 1, 1, tzinfo=UTC),
            "open": 100,
            "high": 110,
            "low": 90,
            "close": 105,
            "volume": 12,
        }
    ],
)
```

Source adapters, point-in-time reads, strategy DataFrame projection,
reaggregation, and historical/live lifecycle are specified by the
[market data contract](market-data.md). Calendar-aware interval filtering is
also described in the [trading calendar runtime contract](trading-calendar.md).
Execution arrays, signals, and parameter-schedule projections remain outside
the data core.

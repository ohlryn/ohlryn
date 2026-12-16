---
title: "Candle inputs"
section: "Configuration and data"
purpose: "Check the price and time fields for each candle."
---

# Candle inputs

The immutable candle and frame contracts every data source normalises into.

`ohlryn.data.candles` owns the immutable, storage-agnostic `CandleFrame`
contract. A candle is one row of a frame: an aware UTC `open_time` and finite
OHLCV numbers. Volume cannot be negative, and high/low must enclose open and
close. Its interval is half-open: `[open_time, open_time + timeframe)`. There is
no object per candle: a frame holds its candles as read-only columns --
`open_time` as `datetime64[us]` (UTC instants, naive by NumPy's convention) and
`open`, `high`, `low`, `close` and `volume` as float64 -- all of one length.
`len(frame)` is the candle count and `frame.open_time_at(i)` is one open time as
an aware UTC `datetime`.

A frame belongs to one non-empty instrument ID and one positive `timedelta`.
Rows must already be strictly ascending, unique, and non-overlapping by their
half-open intervals. The next candle may begin exactly at the previous endpoint;
later starts preserve gaps. Construction does not sort, fill gaps, filter
sessions, or aggregate bars. Every interval endpoint must fit Python's
`datetime` range. A frame is built from mapping rows, each validated against
the exact OHLCV shape and copied into the frame's columns, or from columns
already laid out, through `CandleFrame.from_columns(instrument_id, timeframe,
open_times, columns)`. Both are held to the same rules, and a frame that breaks
several is refused with its earliest row's first fault either way. Integers are
held as the float64 they equal, so an integer column projects to float64 in the
strategy view. Zero-offset timestamps normalize to
`datetime.UTC`, while naive and non-zero offset timestamps are rejected.
UTC validation reads `utcoffset()` exactly once; failures are reported as
`SpecValidationError`. After that zero-offset check, normalization detaches the
original calendar fields and `fold` into a base `datetime` with `datetime.UTC`.
It does not invoke an overridable `astimezone()` implementation or repeat a
stateful offset lookup. `CandleFrame.fingerprint()` is deterministic and treats
integral integers and floats as the same numeric value. It is the SHA-256 of the
frame's columns: the domain `ohlryn.candle-frame.columns.v1`, the instrument id,
the timeframe and candle count, the open times as little-endian microseconds, and
open, high, low, close and volume as little-endian float64 (zero written as positive
zero). An integer that float64 cannot hold exactly is refused rather than rounded.
`candle_columns_fingerprint` gives the same digest for the same rows stated as
columns, holding them to the same candle contract, so a table is attested without
a frame being kept.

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

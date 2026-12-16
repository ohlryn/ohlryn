---
title: "Market data formats"
section: "Configuration and data"
purpose: "Compare requested market series with the data supplied."
---

# Market Data Contract

`ohlryn.data` owns the public Python candle mechanism shared by bounded
historical runs and incremental live consumers. It does not own exchange
credentials, private data endpoints, strategy configuration, server DTOs, or
execution projections.

## Canonical candle values

`CandleFrame` is an immutable, source-neutral domain value. It holds one
instrument's candles at one positive `timedelta` as read-only columns -- UTC
open times, stable ascending unique rows, valid OHLC envelopes, and
non-negative volume -- rather than an object per candle. Existing
`ohlryn.backtest` imports re-export the same class; there is no second candle
identity.

The strategy callback projection is different by design:

- `date`, `open`, `high`, `low`, `close`, and `volume` are required columns.
- `date` is aware UTC and equals the stable ascending unique UTC
  `DatetimeIndex`.
- Strategies may add analyzed columns, but publishing an analyzed frame
  requires unique exact-string column names and the exact canonical date and
  OHLCV portion of the retained raw candles, and stores a defensive copy.
  Candle structure is validated once, where candles enter the view through
  `CandleReader` or `publish_raw`; because `CandleFrame` keeps those values
  immutable afterwards, a published analyzed frame that still matches them
  inherits that validation instead of repeating it per publish. Anything that
  does not match is revalidated in full and rejected, so the accepted set is
  the same either way.
  Point-in-time analyzed reads return pandas Copy-on-Write snapshots: buffers
  remain shared while read-only and detach on pandas-managed writes. Mutable
  Python objects nested inside object-dtype extension columns are not
  recursively copied and remain strategy-owned. Callers must not force-write
  low-level NumPy buffers shared by Copy-on-Write snapshots.

Adapters that already hold a canonical strategy DataFrame may call
`StrategyDataView.publish_raw` instead of converting the table through
`CandleFrame` and back. The method enforces the same strategy-frame and
non-overlapping interval invariants, stores a Copy-on-Write raw snapshot, and
returns an interval-complete caller-owned Copy-on-Write view using the
`StrategyDataView` clock. Source adapters that do not already have the
canonical pandas shape continue to use `CandleReader`.

## Point-in-time reads

`get_latest_bar` returns the latest interval-complete analyzed row as a
self-contained immutable mapping. It returns `None` when no analyzed row is
visible.

`CandleReader.read_candles(instrument_id, timeframe, *, as_of, limit)` is the
minimal source-independent read contract. `as_of` is required; full-snapshot
acquisition and point-in-time reads are not selected through an implicit
optional argument. A candle is visible only when:

```text
candle.open_time + timeframe <= as_of
```

This interval-end rule excludes a newly opened or still-forming candle. No data
is represented by `None` at the domain boundary and by the canonical empty
strategy DataFrame at the callback boundary. Explicit reads and analyzed reads
use the same cutoff. Open interest, taker volume, and funding rates remain
optional strategy capabilities rather than methods on the minimal candle
provider.

## Non-price market series

`MarketSeriesFrame` is the canonical value for a timed observation that is not
a price: interval-based open interest and taker volume, plus event-based
funding. It carries one instrument, one kind, one positive timeframe label, and
validated observations.

Taker volume is the one series here that records who crossed the spread, which
makes it the primitive any order flow reading would be built from; what that
does and does not reach is set out under order flow in the
[indicator reference](indicators.md).

Its value contract is its own, not the candle one. There is no OHLC envelope to
satisfy, so the price-envelope rule does not apply. Every kind requires an aware
UTC `date` equal to a strictly ascending unique index and finite values in its
named column. Open interest and taker volume additionally require rows spaced
by whole multiples of the series timeframe and non-negative `open_interest` or
`taker_buy_volume`. Zero is a value rather than an error: an interval whose
snapshot went missing is published as zero, and a quiet interval genuinely has
no taker buys. Funding requires signed `funding_rate` values and does not impose
spacing: each row is a settlement event, and exchanges may vary its cadence.
Companion columns a source also ships are preserved rather than dropped.

Gaps are left alone, exactly as `CandleFrame` leaves a missing candle alone. A
source that has no observation for an interval is reporting an absence, and
interpolating or carrying the previous value forward would hand a strategy a
number no exchange published.

`MarketSeriesReader.read_series(instrument_id, kind, timeframe, *, as_of)`
applies the same visibility rule the candle reader applies:

```text
observation.date + timeframe <= as_of
```

The timeframe is the *series'* own, not the timeframe of whatever strategy
reads it, because both sources label a row with its interval's open time while
the value covers the whole interval. A strategy trading 15m candles that reads
4h open interest is therefore bounded by 4h. `None` reports that the reader has
no such series at all, which is a different answer from an empty frame: the
series exists and no interval of it has ended yet.

Funding uses event visibility instead:

```text
settlement.date <= as_of
```

The historical `8h` reader label remains part of source identity and the
fingerprint key, but it is not a cadence promise. A settlement becomes knowable
at its own timestamp.

`load_local_tabular_market_series` reads one local feather or parquet file into
that contract. Like its candle sibling, a tabular file stores rows only, so its
instrument, kind, and timeframe come from the caller that declared it.
`MarketSeriesFrame.fingerprint()` attests the identity and the contract-required
values, which is what a run's provenance records.

## Source and lifecycle adapters

- `LocalJsonCandleSource` is the strict v1 local fixture/storage adapter.
- `DataFrameCandleSource` projects an explicit time column plus OHLCV, converts
  aware timestamps to UTC, sorts stably, and rejects duplicates.
- `load_local_tabular_candle_frame` reads one local feather or parquet file
  through that adapter. A tabular file stores rows only, so its instrument and
  timeframe come from the caller that declared the file rather than from the
  file itself.
- `HistoricalCandleProvider` is the explicit lifecycle adapter for immutable,
  run-bounded snapshots.
- `LiveCandleProvider` owns incremental replacement by `open_time`, bounded
  retention, and per-key single-flight refresh. Common point-in-time reads
  require `as_of`; `read_current_candles` is the separate live convenience
  that uses the injected clock. One provider can serve several readers: it
  dates each successful refresh (`refreshed_at`), can bound the reads in flight
  across all of them, and forgets or re-reads a single series. A live run's
  strategies share one and each reads it through a `LiveCandleSnapshot` it
  pins when its reads end (see [Live execution](live-execution.md)).

The live source protocol returns validated `CandleFrame` snapshots. Concrete
exchange clients, authentication, stream health, mark price, and pre-close
evaluation policies belong to downstream adapters.

## Shared transformations and application boundary

`reaggregate_candles` accepts only an integer-multiple target timeframe. It
emits complete epoch-aligned windows, uses first/max/min/last/sum OHLCV
aggregation, preserves gaps, and does not synthesize partial windows.
Calendar-overlap filtering is also owned by the source-neutral data pipeline.
So is `session_candles`, which builds one candle per NYSE session from finer
ones and leaves out a session missing any of them; see
[Session candles](trading-calendar.md#session-candles-and-fills-after-the-close).

`CandleQueryService` is the transport-neutral application seam. A future server
may project its result into a versioned API DTO, while a monitor remains an API
client. `CandleQuery` requires an explicit `as_of`. Strategy composition
supplies its runtime clock to `StrategyDataView`; the view captures the raw
snapshot delivered to a strategy and reuses it when publishing analyzed data,
even if the clock crosses a candle boundary. `ohlryn.data` has no dependency
on server or monitor code.

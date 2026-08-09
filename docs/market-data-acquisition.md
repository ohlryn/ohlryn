# Market Data Acquisition Contract

`ohlryn.acquisition` obtains candles from public exchange sources — Binance,
Bybit, OKX and Hyperliquid — and writes them into the layout the backtest
loader already reads. It owns transport,
source formats, and the decision of what is safe to store. It does not own the
candle value contract, the storage layout, or any credential: everything it
writes goes through the canonical validation in
[the market data contract](market-data.md), and where it writes is answered by
`resolve_data_file` rather than restated here.

This is the only part of Ohlryn that opens a network connection. The client it
needs is an optional extra:

```bash
pip install 'ohlryn[download]'
ohlryn download --pair BTC/USDT:USDT --timeframe 1h --start 2024-01-01 --data ./data
ohlryn download --source okx --pair BTC/USDT:USDT --timeframe 1d --start 2024-01-01
```

`--source` names the exchange to read from and, unless `--venue` says otherwise,
the directory a run will declare as its exchange.

Importing `ohlryn.acquisition` does not require that extra — planning URLs,
decoding archives and validating frames are pure — and the modules that reach
the network raise `AcquisitionDependencyError` naming what to install. `doctor`
does not check for it, because a run that only reads local candles never needs
it.

Only public, unauthenticated endpoints are used. No API key is read, required,
or accepted.

## The pair states the market

`BTC/USDT` is spot and `BTC/USDT:USDT` is a USD-margined future. There is no
second `market_type` argument that can disagree with the pair, which is a
divergence from the migrated implementation, where the two were supplied
separately. COIN-M settlement is refused rather than read as USD-margined.

Timeframes are the canonical Ohlryn spellings, translated to the intervals
Binance publishes: `60m` and `1h` are one duration and both request `1h`, and
`7d` requests `1w`. A duration Binance does not publish is refused with the
list that is available.

## Two sources, one series

`data.binance.vision` publishes zipped CSV per month and per day and carries
the whole history cheaply; monthly files are used wherever a whole month fits
and daily files cover the edges. The klines REST endpoints
(`api.binance.com/api/v3/klines`, `fapi.binance.com/fapi/v1/klines`) carry the
recent days the archive has not published yet, and are asked again for any
interval missing between two stored candles.

The REST phase resumes from **the last open time the archive actually
delivered**, not from the boundary the plan guessed at, so it does not re-fetch
what the bulk files already carried. The archive's publication lag therefore
decides only where the bulk plan stops asking: guessing it wrong costs requests
rather than candles, because an archive that delivered less than the plan asked
for only moves the REST start earlier, and a hole inside what it did deliver is
closed by the gap pass.

A repeated download resumes from the last stored candle. A request that reaches
further back than anything stored is honoured from its own start instead, so a
backfill actually backfills; the overlap is fetched again and merged away.

## What the sources do not declare

Two properties of the archive are undeclared and have both changed. Measured
2026-08-09:

| file | header row | open-time unit |
| --- | --- | --- |
| `futures/um` 2021 | absent | milliseconds |
| `futures/um` 2023 onwards | present | milliseconds |
| `spot` through 2024-12 | absent | milliseconds |
| `spot` 2025-01 onwards | absent | **microseconds** |

Neither is a function of the market; both are a function of when the file was
published. The published documentation states only the second
("The timestamp for SPOT Data from January 1st 2025 onwards will be in
microseconds") and says nothing about header rows at all.

So both are decided per file. The header is read from the first field of the
first line. The epoch unit is decided by **checking rather than
thresholding**: an archive names the span it covers, and a candidate unit is
accepted only when parsing under it puts every row inside that span. The
candidates differ by a factor of a thousand, which lands a mis-parse in 1970 or
in the year 57,000 and never inside the span, so the choice is unique when it
exists and a hard failure when it does not. A future unit change is one entry
in the candidate list.

The REST endpoints report milliseconds on **both** markets, including the spot
market whose archive moved to microseconds. Each source therefore normalises on
its own, before anything is merged. A pipeline that decided the unit once at
the end would join two spot series that are a thousand times apart.

## What each venue does differently

The four sources agree on almost nothing except that a candle has an open time
and four prices. Every difference below was measured on 2026-08-09 and every
one of them fails quietly rather than loudly.

| | Binance | Bybit | OKX | Hyperliquid |
| --- | --- | --- | --- | --- |
| bulk archive | yes | no | no | no |
| row order | oldest first | **newest first** | **newest first** | oldest first |
| errors arrive as | HTTP status | **HTTP 200 + `retCode`** | **HTTP 200 + `code`** | HTTP status |
| row shape | array of 12 | array of 7 | array of 9 | **object** |
| says a candle is closed | no | no | **`confirm`** | no |
| base-asset volume column | only one | only one | **depends on instrument** | only one |
| rate limit arrives as | HTTP 429/418 | **200 + `retCode`** | **200 + `code`** | HTTP status |
| over-large window truncates | **oldest kept** | **newest kept** | n/a (bracketed) | not truncated |
| page ceiling | 1000 / 1500 | 1000 | 300 | none observed |
| history depth | full | full | full | **~5000 candles** |

Four of those need saying in full.

**An over-large window is truncated from opposite ends.** Binance honours
`startTime` and returns the oldest candles it can; Bybit returns the newest and
drops the rest. Measured: a window of exactly 1000 hourly candles comes back
from Bybit whole, with its oldest row exactly the one that was asked for, while
a window one candle wider comes back the same size with **that oldest row
gone**. A cursor that advances past what it received is correct for Binance and
catastrophic for Bybit — the page already ends at "now", so the loop finishes
having skipped the requested history. Rather than encode which venue does
which, every caller declares the largest window its endpoint answers completely
and nothing ever asks for more.

**OKX aligns bars to Hong Kong midnight unless asked otherwise.** `bar=1D`
opens at 16:00 UTC and `bar=12H` at 04:00/16:00. A bar of length L lands on the
UTC grid only when 16 hours is a whole multiple of L, which holds for 1H, 2H
and 4H and fails for 6H, 12H and everything daily or longer. OKX publishes
`utc`-suffixed variants for exactly those, and this package requests them: a
file whose name says `1d` has to cover the same day every other venue calls
that day, or a run holding an OKX instrument beside a Binance one compares bars
sixteen hours apart while spacing, ordering and every other invariant still
passes.

**OKX's `after` and `before` are the reverse of the words.** `after=T` returns
candles *older* than `T`; `before=T` returns *newer* ones. A window is asked for
by bracketing it from both sides, and swapping them asks for an inverted range
which answers with an empty list and no error.

**Only OKX states completeness.** Its `confirm` field is `"1"` for a finished
candle and `"0"` for one still forming. It is used in addition to the
visibility cut rather than instead of it: the cut compares an open time against
our clock and `confirm` reflects theirs, and either may be the stricter one.
The other three publish a forming candle indistinguishable from a finished one,
so there the cut is the only thing deciding.

**OKX puts the base-asset volume in a different column depending on the
instrument.** A swap quotes `vol` in *contracts* and holds the base asset in
`volCcy`; spot does the reverse, with `volCcy` holding the quote. Measured on
BTC-USDT-SWAP, `vol` is exactly 100× `volCcy` — one contract is 0.01 BTC — and
the same day on Bybit reports 66,059 BTC, which matches `volCcy` and not `vol`.
Reading one column for both would store swap volume inflated by the contract
multiplier: finite, non-negative, a valid candle, and disagreeing with every
other venue by two orders of magnitude. This is the only difference in the table
that changes a *value* rather than a shape, so it is the only one a backtest
would feel directly.

**A rate limit does not always arrive as a status.** Bybit and OKX report one
inside a 200 body, through `retCode` and `code`. The retry policy is told which
envelope codes mean "later" so that back-off runs for them too; every other
envelope code is a refusal retrying cannot fix and is raised at once. Without
that split the policy is dead code on both venues, and one transient limit part
way through a long backfill discards everything already fetched.

Two smaller traps: Bybit answers an interval it does not publish with
`retCode: 0`, `retMsg: "OK"` and no rows, so the timeframe vocabulary is checked
before asking rather than after. And Hyperliquid's candle objects are keyed
`t, T, s, i, o, c, h, l, v, n` — close before high — so they are read by name.

**Hyperliquid keeps only its most recent 5000 candles or so per interval.**
That is about three and a half days of one-minute candles, 208 days of hourly
ones and the whole history for daily ones. This is a retention floor rather
than a page ceiling, and the two are worth keeping apart: a request inside
retention comes back whole however large it is — 5001 hourly candles arrived in
one response — while requests for 5500, 6000, 8000 and 20000 all answered with
the same rows starting at the same instant. So `startTime` is clamped to where
the data begins rather than ignored, and a request entirely before that answers
with an empty list rather than an error, which is the same shape as a genuinely
quiet market.

## Archives are verified against their published digest

Every archive zip is published with a `.CHECKSUM` file holding its SHA256, and
the publisher states that "Archived files may be updated at a later date as a
result of recently discovered issues." A run's `data_fingerprints` attest that
some bytes were the input without attesting that those bytes were the right
ones, so this is the last place a corrupted or since-corrected file can be
caught.

Verification is therefore fail-closed: an archive whose digest cannot be read
is refused exactly as one whose digest does not match. Declining verification
is possible and explicit (`verify_checksums=False`, `--no-verify-checksums`);
it is not a fallback the download takes on its own.

## Absence, failure, and gaps are three different answers

A 404 from the archive is an ordinary answer: the symbol was not listed yet, or
that day was never published. An exhausted retry budget or a failed digest is
not — it means we do not know what is there. A gap between two stored candles
is a third thing again.

`CandleAcquisitionResult` carries all three. One unreadable segment does not
invalidate a long download, so the candles that did arrive are still written,
and `unavailable_segments` and `remaining_gaps` say what is missing.
`complete` is true only when every source answered and no gap is left inside
the asked-for window. The `download` command turns that into an exit code: 0
complete, 1 written but incomplete, 2 nothing usable.

Gaps are never invented. A missing candle is reported, never interpolated or
carried forward, exactly as the candle contract requires.

Gap filling is scoped to the window that was asked for. A file may also hold
candles from an unrelated earlier window, and the distance between those and
this one is a gap by arithmetic but not by intent — filling it would turn a
request for an hour of one-minute candles into more than a year of them, which
is exactly the fan-out that earns an IP ban. Those outside gaps are neither
filled nor counted against `complete`.

Three consequences worth stating plainly:

- **A genuine absence keeps reporting incomplete.** An interval the exchange
  never published — a halt, a maintenance window — is a legal gap under the
  candle contract, and it does not close. Every run over that symbol therefore
  exits 1 and spends one request re-asking. There is no way to mark a gap as
  known-absent yet.
- **A rejected archive segment stays reported even after the gap closes.** If
  its digest did not match and REST later supplied the same interval, the rows
  are there but they came from a different source than the archive, which is
  worth knowing given that archives are republished.
- **An interval already stored is not re-verified.** A repeated request over a
  range the file already covers issues no request for it, so a corrected
  archive cannot be pulled in over candles already held. Only genuine holes and
  the tail are re-asked.

## Only closed candles are stored

A candle is written once `open_time + timeframe <= as_of` — the same visibility
rule the readers apply, applied one step earlier so a still-forming candle is
never stored at all. The migrated implementation dropped the last row
unconditionally instead, which also discards a complete candle whenever the
source ends on one.

Writes are atomic: the frame is validated, written beside the destination, and
renamed, so a reader sees either the previous file or the complete new one.
A stored file that is not canonical is an error rather than something to
replace, because overwriting it would destroy the evidence of what produced it.

Each writer uses its own temporary name, so two downloads of the same series
running at once cannot interleave into one buffer. What they can still do is
overwrite each other: the later rename discards whatever the earlier one
merged. A series wants one writer at a time.

The visibility cut applies to everything this run fetched — the bulk phase, the
tail, and the gap pass alike — and to nothing that was already stored. A run
does not re-judge whether a stored candle has closed; it is not asking about
that instant. Acquiring an earlier window therefore leaves later candles alone
instead of reading them as still forming and truncating the file back to that
window. What it does re-fetch is the last stored candle, which is how one
written before it closed gets corrected.

## Rate limits and retries belong to this package

`TransferPolicy` carries retry count, backoff, timeout and concurrency with
defaults. These are transport parameters, not research policy: changing them
does not change *which* candles a caller ends up with, only how quickly and how
reliably they arrive. That is what separates them from the validation gate
thresholds, which are promoted to required arguments precisely because their
values change the answer.

Rate limiting in particular is a fact the exchange publishes rather than a
choice this package makes. A 429 or 418 carries a `Retry-After` in seconds and
it is honoured.

Pagination stops when the cursor stops advancing, never when a page comes back
shorter than the limit it asked for. The spot endpoint silently clamps `limit`
to 1000 — measured: 1001, 1500 and 5000 all return exactly 1000 rows with no
error — while the futures endpoint rejects anything over 1500 with `-1130`. A
loop that read a short page as the end would stop after one page.

## Sources

Checked 2026-08-09 against the live endpoints and the published documentation:

- <https://github.com/binance/binance-public-data> — archive layout, `.CHECKSUM`
  verification, the microsecond effective date, and the corrections notice.
- <https://developers.binance.com/docs/binance-spot-api-docs/rest-api/market-data-endpoints>
  — `/api/v3/klines` parameters, response order, and weight.
- <https://developers.binance.com/docs/binance-spot-api-docs/rest-api/general-api-information>
  — 429/418 handling and the `Retry-After` header.
- <https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Kline-Candlestick-Data>
  — `/fapi/v1/klines`.

Where the live endpoints disagreed with the documentation, the measurement is
recorded above and pinned by a captured response in
`tests/fixtures/binance_archive` and `tests/fixtures/binance_rest`. Those
fixtures are the substitute oracle for this package: a download has no golden
output, so a captured response is the only thing that can tell a format change
from a parser change.

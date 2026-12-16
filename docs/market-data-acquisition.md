---
title: "Download rules"
section: "Configuration and data"
purpose: "Check source coverage and how gaps are handled."
---

# Market Data Acquisition Contract

`ohlryn.acquisition` obtains candles and derivative series from public exchange
sources — Binance, Bybit, OKX and Hyperliquid — and writes them into the layout
the backtest loader already reads. It owns transport,
source formats, and the decision of what is safe to store. It does not own the
candle or series value contracts, the storage layout, or any credential:
everything it writes goes through the canonical validation in
[the market data contract](market-data.md), and where it writes is answered by
`resolve_data_file` or `resolve_series_file` rather than restated here.

The public HTTP client is included in a normal Ohlryn install:

```bash
uv sync
ohlryn download --pair BTC/USDT:USDT --timeframe 1h --start 2024-01-01 --data ./data
ohlryn download --source okx --pair BTC/USDT:USDT --timeframe 1d --start 2024-01-01
```

`--source` names the exchange to read from and, unless `--venue` says otherwise,
the directory a run will declare as its exchange.

Importing `ohlryn.acquisition` does not load the HTTP client — planning URLs,
decoding archives and validating frames are pure — and the modules that reach
the network raise `AcquisitionDependencyError` with repair guidance for an
incomplete installation. `doctor`
does not check for it, because a run that only reads local candles never needs
it.

Every exchange source uses public, unauthenticated endpoints and reads no API
key. The US equity vendors ([below](#us-equities-come-from-keyed-vendors)) and
FRED, a source of published macro series rather than of market data
([below](#published-macro-series-come-from-outside-every-venue)), are the
exceptions.

## US equities come from keyed vendors

A US equity's history is written to its source's own layer of the
[storage contract](guide/data.md#storage-by-source-and-the-one-view-a-run-reads):
`eodhd/us/1d/SPY.parquet` for the raw daily bars, `eodhd/us/splits/` and
`eodhd/us/dividends/` for the corporate actions. Nothing a vendor writes touches
another source's files. Getting a key, plan limits and a walkthrough per source are in the
[Data sources](guide/data-sources.md) guide.

```bash
ohlryn download --source eodhd --pair SPY AAPL --data ./data
ohlryn download --source eodhd --pair SPY --full --data ./data
```

**The key has a fixed name.** Each keyed source reads one variable --
`EODHD_API_KEY`, `MASSIVE_API_KEY`, `FRED_API_KEY` -- the same name a bot's
environment file uses on a server, so no config has to say what a secret is
called. The value is taken from the environment, else from
`$XDG_CONFIG_HOME/ohlryn/.env` (by default `~/.config/ohlryn/.env`, `KEY=VALUE`
lines), which is refused unless only its owner can read it (`chmod 600`). The key
travels as a query parameter, never in a URL the transfer layer could name, and
an error says the variable and the file looked in, never the value.

**Bars continue, actions are versioned.** A refresh asks again for the last five
stored sessions and everything after them; the vendor's answer for those sessions
replaces what was stored, and every restated session is reported. `--full` asks for
the whole history and takes it as the history. Splits and dividends are asked for
whole on every refresh -- one request each, and the only way a correction to an old
event is seen. An event the vendor states differently from its latest stored
version becomes a new version with the moment it was observed; nothing is removed.

**The adjustment is rebuilt and checked.** `adjusted_close` is written as the value
rebuilt from the splits and dividends, and compared with EODHD's own adjusted close
on every bar the vendor answered: beyond its four-decimal rounding the two may
differ by at most 0.05%, and rows the vendor clipped at 999999.9999 are left out. A
larger gap means a split or a dividend is missing or wrong, and that symbol writes
nothing. Each symbol's three files are staged first and renamed into place only
when all three are built.

**What is kept as stated.** Prices are as traded; EODHD states volume already
restated for later splits, and it is kept that way. A dividend's `unadjustedValue`
-- the amount paid per share then -- is the amount kept; a dividend with no amount
is left out and reported. Bars with one price and no volume are reported, not
repaired.

The command exits `0` when every symbol was written, `1` when some were and `2`
when none was. A failed symbol's stored layer is left exactly as it was.

**Massive states corporate actions, and bars on request.** `--source massive` writes
`massive/us/dividends/` and `massive/us/splits/`, read whole through `next_url` on every
refresh. `cash_amount` is the amount paid per share then, before later splits;
`distribution_type` is kept as the kind, `recurring` filed as `regular` (`special`,
`supplemental`, `irregular` and `unknown` -- also when the type is missing -- as stated).
Massive does restate a payment's type; the old one is then withdrawn and the new one
stands, and one answer stating the same amount on one date under two types is refused.
Splits include reverse splits and stock dividends. A symbol for which both endpoints
answer nothing is checked against the ticker reference, so a symbol Massive does not know
is refused rather than written as one that never paid.

With `--timeframe` it also writes raw bars, `massive/us/{timeframe}/SYM.parquet`, for any
minute, hour or day timeframe (`1d`, `1h`, `15m`, `1m`, ...):

- A day is stamped at its session's UTC midnight; Massive stamps it at New York midnight.
  Daily bars carry `adjusted_close` rebuilt from the ledger, and the rebuild is checked
  against Massive's own adjusted close -- which adjusts for splits only, so it is the
  split part of the factor that is compared. A gap writes nothing for the symbol.
- A shorter bar is stamped at the UTC instant it opened and includes pre- and post-market
  trading; a stock run reads it through its exchange calendar, which leaves the regular
  session. It is adjusted by its date's daily factor, so a run reading minute bars needs
  daily bars too -- `download --config` plans them.
- Only closed bars are kept: nothing past the last closed session for a day, no forming
  interval for a shorter bar. A refresh asks again from the last five stored sessions;
  minute history is asked for in windows one request can hold.
- A plan holds limited history (two years on the free plan). Asking further back is
  refused by Massive and reported with the way out: a later `--start`.

Requests keep to the free plan's five a minute, so a long minute history takes a while.

```bash
ohlryn download --source massive --pair SPY --data ./data
ohlryn download --source massive --pair SPY --timeframe 1d 1m --start 2024-10-16 --data ./data
```

## Published macro series come from outside every venue

A yield spread has no pair and no exchange, so it is not written where market
series are. A refresh writes it to its source's own directory,
`data/<source>/macro/<CODE>-<cadence>.parquet` (`fred/macro/UNRATE-1mo.parquet`), and
readers look there first; the older `data/macro/<SOURCE>_<CODE>-<cadence>.feather`
that `resolve_macro_series_file` names is still read when the source directory holds
nothing, and a refresh continues it into the new file. Both are siblings of
`resolve_series_file` rather than modes of it: no resolver has to ask what sort of
series it was handed, and the market layout is reached by exactly the code that
reached it before.

```bash
ohlryn download --source fred --pair unemployment T10Y2Y ECBASSETSW \
  --start 2000-01-01 --data ./data
```

**The cadence is a label.** It names the file and says how the source describes
itself. Nothing computes with it, which is what lets `1mo` exist at all — a
month is not a fixed duration, and the spacing rule that market series are held
to would reject a published calendar for skipping a weekend.

**A series is one value, not two.** `MacroSeries` binds the code to that
cadence for the reason a pair states its own market: they are not independent
facts, and a monthly series filed under a daily label reads back as a different
series that nothing downstream can question.

Nobody normally types one. `FRED_SERIES` answers for the handful this engine
names — `T10Y2Y`, `T10Y3M`, `UNRATE`, each also under the readable name its
callers used — an explicit `CODE:CADENCE` answers for a caller who has a reason
to pin it, and for everything else FRED is asked, because it already states the
answer. The seven frequencies it labels a series with map to cadences `1d`,
`1w`, `2w`, `1mo`, `1q`, `6mo` and `1y`; all seven were confirmed against real
series on 2026-09-20 rather than read off documentation that does not enumerate
them. The variant text — "Weekly, Ending Thursday", "Monthly, End of Period" —
stays out of the label, which identifies a file and promises nothing about
which day a row lands on.

So the registry is neither a gate nor the source of cadences. It is a naming
convenience for series whose readable names FRED does not know, and a cadence
nobody types is one that cannot disagree with the code beside it.

**A row carries the day it became public.** Market series answer "when could
this be known?" from the timestamp: an interval row once its interval closes, a
funding event at its own timestamp. Neither works for a figure stamped January
and released in February with a lag that is not constant — `UNRATE`'s median
lag is 34 days and its longest is 80. So `released_date` is a required column,
`visible_through` reads it rather than the index, and `fingerprint` covers it:
a run whose inputs differ only in when a number became public read different
inputs.

**A row becomes public when its release day ends, not when it starts.** The
source dates a release; it does not time one. The BLS prints at 08:30 New York,
so a row stamped 2 February is not public until roughly 13:30 UTC that day, and
admitting it at 00:00 would hand thirteen and a half hours of an unpublished
number to any run whose clock is intraday. Waiting for the day to close costs
at most a day of freshness on a same-day series and is never early.

**The realtime window is ALFRED's, not the calendar's.** Release dates come
from `output_type=4` (Initial Release Only), which reports each observation's
first vintage *within the realtime period asked for*. Two refusals shape how
that period is chosen, both measured 2026-09-19:

- A period outside ALFRED's coverage is rejected outright. `T10Y2Y` has
  observations from 1976 and vintages only from 2014-01-27, so asking about
  1976 answers "the series does not exist in ALFRED".
- A period spanning more than 2000 vintage dates is rejected as too wide, and
  `T10Y2Y` has 3124.

So `fred/series/vintagedates` is read first and the period is cut from that
list, in chunks well under the cap. The chunks partition the history rather
than overlapping it: asked over a period beginning after an observation's first
release, FRED omits that observation rather than reporting a later vintage as
its first, so each observation surfaces in exactly one chunk carrying its true
release date. A series ALFRED never versioned is read entirely
unattested rather than refused.

**Most rows only state a floor.** ALFRED versions less than FRED publishes, and
not by a little: of the thirteen series this engine has been pointed at, twelve
have observations older than their first vintage — `MMMFFAQ027S` by 68 years,
`ECBASSETSW` by 21, `T10Y2Y` by 38. Keeping only what a release date is
attested for would throw away most of every history, so the values are kept and
the difference is recorded. An attested row carries the day the figure was
published. An unattested one carries its own observation date, which is a
genuine lower bound rather than a measurement, and `release_attested` is false
against it.

That row is weaker twice over: its release date is a floor, and its value is
whatever vintage is current rather than the one first published. So
`visible_through` withholds unattested rows unless the caller asks for them, and
`fingerprint` covers the flag — a run that leaned on them says so in its
receipt. A consumer that does not judge by publication, such as a feed building
long z-scores, asks; the floor still applies to what it gets.

Acquiring a series therefore takes two reads. `output_type=4` over ALFRED's
windows gives the attested rows, and a plain read gives the whole history at
the current vintage. The plain read stamps every row with the day it was
fetched, which is discarded: read as a release date it would say the entire
history became public this morning, which passes every shape check and makes
any earlier as-of read return nothing.

**The key is a credential.** It is read under its fixed name, `FRED_API_KEY`, the
way every keyed source reads its key ([above](#us-equities-come-from-keyed-vendors)),
so a series named on the command line, one a strategy declares and one a bot's
reference refresh keeps all find the same key. There is no flag that takes the key
itself: a secret in `argv` is in every process listing on the machine. It travels
as a request parameter rather than in the URL, so it stays out of the error the
transfer layer raises.

**Named by hand or declared, one refresh.** `--source fred` refreshes the series
`--pair` names by the same path `download --config` takes for the series a strategy
declares: every series is fetched and merged before any is written, and one that
fails writes none of them. A refresh resumes at the newest stored observation;
`--full` honours a `--start` earlier than the stored history, and without `--start`
the whole history is asked for.

**Revisions win, gaps are not inferred.** A restated observation arrives with
the same date and a later release date and replaces the stored row, both
columns together. Nothing reports a shortfall from spacing: weekends, holidays
and irregular revision schedules make a published calendar irregular by nature,
and an observation the source spells `.` is left out rather than filled.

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
decides only where the bulk plan stops asking, relative to the acquisition time
rather than the end of a historical subrange: guessing it wrong costs requests
rather than candles, because an archive that delivered less than the plan asked
for only moves the REST start earlier, and a hole inside what it did deliver is
closed by the gap pass.

A repeated download resumes from the last stored candle. A request that reaches
further back than anything stored is honoured from its own start instead, so a
backfill actually backfills; the overlap is fetched again and merged away.

## Source-evidenced availability

An instrument can be younger than the requested window. Ohlryn excludes that
pre-listing prefix only when the venue's public instrument endpoint states a
launch boundary. The venue adapter converts its field into the venue-neutral
`AvailabilityBoundary`; the common pipeline never sees the venue payload.
`CandleAcquisitionResult.availability` and `SeriesAcquisitionResult.availability`
carry that evidence back to the caller.

| venue / market | public evidence | missing-evidence behaviour |
| --- | --- | --- |
| Binance USDⓈ-M | [`exchangeInfo.onboardDate`](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Exchange-Information) | fail-closed |
| Binance spot | no listing timestamp in `exchangeInfo` | fail-closed |
| Bybit linear | [`instruments-info.launchTime`](https://bybit-exchange.github.io/docs/v5/market/instrument) | fail-closed |
| Bybit spot | no `launchTime` in the published spot response | fail-closed |
| OKX spot / swap | [`public/instruments.listTime`](https://www.okx.com/docs-v5/en/#public-data-rest-api-get-instruments) | fail-closed |
| Hyperliquid | no listing timestamp in the public `meta` contract | fail-closed |

With evidence, candle and funding request/resume start at
`max(requested_start, available_from)`, and candle completeness is evaluated
over that same source-available window. The prefix before the boundary is
excused. If the source answers that window and provides at least one closed
candle later than the boundary, the observed empty prefix is preserved as
`CandleAcquisitionResult.leading_shortfall`. It is warning evidence and does
not make an otherwise complete candle acquisition incomplete. The first
provided candle becomes the observed data start; callers do not infer that
decision from the position of a tuple in `remaining_gaps`.

That observation still fails closed. A REST-only source must successfully
answer the requested window. A bulk-backed source needs a later archive
anchor and a successful leading-range requery, or a REST query from the
published listing time that returns its first candle on the same UTC day.
An empty candle response has no first provided candle and remains incomplete.
A retention floor without that
evidence, HTTP or metadata failure, unavailable source segment, or gap after
the first candle also remains incomplete. Missing, malformed or unreachable
evidence supplies no boundary and preserves the original leading
gap in `remaining_gaps`; it never becomes an empty-market success.

The first received candle is never listing evidence: `availability` continues
to carry the source-published launch boundary separately. Funding keeps its
existing event contract as well: the boundary prevents pre-listing fetches,
but the `8h` filename still does not invent a fixed settlement cadence or gaps
between observed events.

Binance USDⓈ-M has one source-specific refinement when its archive starts after
the boundary. Once a later successfully decoded archive frame anchors the
series, Ohlryn asks the documented
[`/fapi/v1/klines`](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Kline-Candlestick-Data)
endpoint for the whole leading range. Returned candles are merged; only the
prefix that remains absent inside that successful response is accepted as a
source-confirmed `leading_shortfall`. The first stored candle alone never
closes it.
An unpublished listing-day archive is skipped when REST supplies that day's
first candle. If REST first returns a candle on a later day without an archive
anchor, the leading shortfall remains incomplete because a retention floor
cannot be ruled out. Interior gaps and failed archive segments are unaffected.
Once the leading range is confirmed, an observation beside the candle file
records its source boundary and first candle. Later coverage checks reuse it
without repeating the historical REST query while that first candle remains
unchanged; adding an earlier candle invalidates the observation.

## Derivative series are first-class files

The acquisition library also closes the read/write asymmetry for funding, open
interest and taker volume. These are the public entry points and sources:

| series | Binance | Bybit | OKX | Hyperliquid |
| --- | --- | --- | --- | --- |
| funding | monthly `fundingRate` archive + `/fapi/v1/fundingRate` | `/v5/market/funding/history` | `/api/v5/public/funding-rate-history` | not published here |
| open interest | daily `metrics` archive + the recent `/futures/data/openInterestHist` tail | — | — | — |
| taker volume | kline archive + `/fapi/v1/klines`, retaining base and quote taker-buy totals | — | — | — |

`download_binance_open_interest` and `download_binance_taker_volume` accept the
series timeframe. `download_binance_funding_rate`,
`download_bybit_funding_rate` and `download_okx_funding_rate` write the observed
funding events. These are library entry points; the `ohlryn download` series
CLI surface is a separate change and is not claimed here.

All five writers follow the path the reader already resolves under
`{venue}/futures/`: `{instrument}-{timeframe}-oi`,
`{instrument}-{timeframe}-taker_volume`, and
`{instrument}-8h-funding_rate`. The file is feather, timestamps are aware UTC,
and companion values the source actually publishes — open-interest value,
total base volume, and taker-buy quote volume — stay in the file. This change
does not make the manifest attest those files; it leaves a stable path and
canonical content for the later fingerprint contract to identify.
When a legacy file lacks a companion column, newly acquired companion values
do not invent history: old rows remain null for that optional field.

`SeriesAcquisitionResult` carries the same evidence split as the candle result:
source ranges that failed are in `unavailable_segments`, actual missing closed
slots in fixed-interval observations are in `remaining_gaps`, and neither is rendered
as a number. A zero-row feather file is deliberately published when the source
answered with no observations. That means “the series exists and this window
has no settlement or completed observation” remains different from “the file
does not exist.” A failed source or a missing closed interval never creates a
new zero-row file, because those bytes would falsely attest the empty answer.

Open interest and taker volume are interval series. Their row is stored only
when `date + timeframe <= as_of`, and a missing interior interval is reported
rather than interpolated or carried forward. Funding is a settlement-event
series: a row is final at `fundingTime <= as_of`. Bybit states that every symbol
can have a different funding interval, and OKX states that volatile contracts
can move from eight hours to six, four, two or one. The existing reader path
still spells the file `8h`, but acquisition never turns that spelling into a
gap rule. Two settlements sixteen hours apart are two published events, not an
invented missing event between them.

Binance labels REST open-interest statistics with the **period end**, while the
canonical reader labels interval rows with their open time. Acquisition
subtracts the requested period before validation and storage; otherwise the
same observation would become visible one full interval late. Any pagination
cursor that stops advancing is a source failure, never a successful partial
page. The undocumented archive uses the opposite label: its `create_time` is
the interval open. A simultaneous 2026-08-08 capture pinned that archive
`00:00` value to the identical REST `00:05` value, so the two sources normalize
to and deduplicate at the same canonical slot.

One migrated field was not carried over. The current OKX contract calls
`fundingRate` the predicted rate and `realizedRate` the actual rate. The writer
stores `realizedRate` and fails closed if it is absent; storing the prediction
would make a backtest charge a number that was never settled. The endpoint can
return data up to three months, so a requested prefix older than that is named
as source unavailability instead of being returned as an empty market. A
pre-existing row-only file has no source-coverage provenance yet, so its old
rows are preserved but do not silently clear that conservative incomplete
result; the later manifest-attestation change owns that evidence boundary.

The Binance public-data README documents kline columns and checksums but does
not document the `fundingRate` or `metrics` CSV tables. Their live headers and
rows were therefore captured on 2026-08-10, alongside the three REST response
shapes. They are fixtures rather than assumptions, and every archive still goes
through its published checksum before a row is used.

## Execution metadata snapshots are observations, not rules with start dates

This section is separate from the source-published launch fields above. An
exchange publishes the price and quantity increments an order has to respect.
Those are facts about the venue rather than choices a user should copy into a
config, so `ohlryn download` records them beside the candles it already writes:
one file per pair, because an increment belongs to the instrument and not to a
timeframe.

```text
{venue}/{instrument}-instrument.jsonl
{venue}/futures/{instrument}-instrument.jsonl
```

The file is line-delimited JSON rather than a frame. What each venue publishes
differs by venue, the venue's own entry is kept verbatim beside the reading, and
this file is meant to be read by a person checking what was claimed.

Each line records the identified instrument, when it was observed, and six
values: the price increment, the quantity increment, the minimum quantity, the
minimum order value, the settlement currency and the contract multiplier.
**Values are stored as the exact decimal strings the exchange published.**
`0.00001` has no exact float, and no consumer needs a number yet, so rounding
here would only bake an error into the record that a later quantization change
has to trust. Parse them with `Decimal`, never with `float`.

**A value the venue does not publish stays absent.** Filling in `1` for a
contract multiplier or `0` for a minimum would be indistinguishable from the
exchange having declared it. Each absent field names why it is absent in
`unavailable_fields`, so "this venue does not publish it" stays different from
"nobody looked".

**This change collects and attests; it applies nothing.** Nothing in the
backtest reads these files, no order is quantized against them, and no existing
candle, funding, open-interest or taker file changes path or bytes. Applying an
increment to sizing or fills is a separate contract with a separate question to
answer first, which is the next one.

### `observed_at` is not `effective_from`

A snapshot says when *we* first saw this content. That bounds the rule's start
from one side and says nothing at all about the other, so a snapshot taken today
cannot be applied to a candle from last year. The storage is shaped so that this
stays true rather than merely stated:

- **The file is a function of the content, not of the request.** Re-observing an
  unchanged instrument writes nothing at all — same bytes, same modification
  time. The re-observation is still a fact the run knows, and it is carried by
  `InstrumentAcquisitionResult` instead of by rewriting a file to say the same
  thing with a newer timestamp.
- **The file is append-only.** A rule that changes appends a line and leaves the
  earlier observation in place, because overwriting it would erase the only
  evidence that the rule was ever different. A rule that changes and later
  changes back is recorded three times: those are three observations, and
  collapsing them would claim it never moved.

Two digests keep those roles apart. `fingerprint` covers the identified
instrument and the six values, and is the **only** thing that decides whether a
line is appended — the reasons absent fields are absent are our prose rather
than the exchange's statement, and an exchange field this snapshot does not
model is not part of what it claims. `payload_fingerprint` covers the venue's
entry verbatim and is the **evidence**: it says which response a recorded value
was read out of. So Bybit moving a risk ceiling changes the second and not the
first, and the recorded line keeps pointing at the response its values came
from.

Both are recomputed when a file is read back, and a line that no longer matches
either one is refused rather than read as something the exchange said. Be
precise about what that covers: the identified instrument, the six values, and
the venue's entry. It does **not** cover `observed_at` or the absence reasons —
those are deliberately outside `fingerprint` so that a run happening, or our
rewording a sentence, does not append an observation, and the consequence is
that neither is attested. These digests catch a damaged or hand-edited line;
they are not tamper-evidence against someone who can edit the file, who can
recompute them as easily as we can.

### The four markets disagree about every field

Measured against the live endpoints on 2026-08-13. Every difference here fails
by producing `None` rather than by raising.

| | Binance spot | Binance USDⓈ-M | Bybit spot | Bybit linear |
| --- | --- | --- | --- | --- |
| endpoint | `/api/v3/exchangeInfo` | `/fapi/v1/exchangeInfo` | `/v5/market/instruments-info` | same, `category=linear` |
| honours `symbol` | yes | **no — answers with all 865 symbols, 1.07 MB** | yes | yes |
| price increment | `PRICE_FILTER.tickSize` | `PRICE_FILTER.tickSize` | `priceFilter.tickSize` | `priceFilter.tickSize` |
| quantity increment | `LOT_SIZE.stepSize` | `LOT_SIZE.stepSize` | **`lotSizeFilter.basePrecision`** | `lotSizeFilter.qtyStep` |
| minimum quantity | `LOT_SIZE.minQty` | `LOT_SIZE.minQty` | `lotSizeFilter.minOrderQty` | `lotSizeFilter.minOrderQty` |
| minimum order value | **`NOTIONAL.minNotional`** | **`MIN_NOTIONAL.notional`** | `lotSizeFilter.minOrderAmt` | `lotSizeFilter.minNotionalValue` |
| settlement currency | not published | `marginAsset` | not published | `settleCoin` |
| contract multiplier | not published | not published | not published | not published |

Three of those need saying in full.

**Binance spells the minimum order value differently on each of its own
markets.** Spot publishes a `NOTIONAL` filter carrying `minNotional`; USDⓈ-M
publishes a `MIN_NOTIONAL` filter carrying `notional`. Reading one spelling for
both loses the value on the other, and the result is indistinguishable from a
venue that publishes no minimum at all. The older spot `MIN_NOTIONAL` filter is
still documented and still read.

**Precision is not increment.** The published USDⓈ-M documentation says of
`pricePrecision`: "please do not use it as tickSize". The capture shows why —
two declared decimals against a `0.10` tick. Only the filters are read.

**Bybit spot publishes no step at all.** Its quantity increment is
`basePrecision` and its minimum order value is `minOrderAmt`, where linear
publishes `qtyStep` and `minNotionalValue`. Neither spot market publishes a
settlement currency, and none of the four publishes a contract multiplier, so
that field is carried and named absent rather than filled in. It is also where a
market that does have one — an option, an equity with banded ticks — would put
it without a second envelope.

### What is asked, and what happens when it fails

The USDⓈ-M response is fetched **once per run** and shared by every futures pair,
because asking again per pair costs a megabyte for nothing. Spot and Bybit are
asked for by name, so one unlisted symbol cannot refuse the whole batch — a
`symbols=[...]` batch containing one invalid symbol answers HTTP 400 for all of
them.

A failed observation never becomes a file. An unreachable endpoint, a refusal
delivered inside a 200 body, a symbol the response does not list, a delisted
symbol answering `retCode: 0` with an empty list, a missing `PRICE_FILTER`, an
increment that is not a positive number — each is reported through
`InstrumentAcquisitionResult.unavailable_reason` with nothing written, because a
zero-length or half-filled file would later be read as the venue's answer.

The two acquisitions fail independently and are reported that way.
`CandleAcquisitionResult.complete` continues to answer about candles alone:
translating a metadata failure into candle incompleteness would make a candle
consumer doubt candles that are correct. The command prints each on its own line
and its exit code is the conjunction, so a metadata failure exits 1 with the
candles written. `--no-instrument-metadata` declines the pass entirely, and a
source whose instrument information this package does not read yet says so
rather than passing over it in silence.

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

`CandleAcquisitionResult` and `SeriesAcquisitionResult` carry all three. One unreadable segment does not
invalidate a long download, so the candles that did arrive are still written.
`unavailable_segments` names failed source ranges and `remaining_gaps` names
gaps that still make the result incomplete. An `UnavailableSegment` has
`unlisted=True` only when the source itself stated the instrument does not
exist (Binance klines HTTP 400 `-1121 Invalid symbol`, which no longer raises);
a failed request never sets it, and every other HTTP error still propagates.
`CandleAcquisitionResult.source_answered_gaps` is true only when every
`remaining_gaps` span was individually requested and the source answered it
with no candles (a hole no later run can fill). A span past the 50 the gap pass
or `ensure_candle_coverage` request, a rejected row, or a leading hole before
every candle leaves it false. Candle results additionally expose
the non-fatal observed prefix as `leading_shortfall`; it is never mixed into
`remaining_gaps`. A candle result is `complete` only when its frame is non-empty,
every source answered, and no interior gap remains. `SeriesAcquisitionResult`
keeps its existing empty-observation and event-series meaning unchanged.

The `download` command reports `leading_shortfall` as a warning and turns
completeness into an exit code: 0 complete, 1 written but incomplete, 2 nothing
usable. A pair the source refuses -- one delisted since, for instance -- is
reported and skipped, and the rest are still acquired; the run then exits 1, or
2 if every pair was refused.

CLI job execution is bounded by `--jobs` (default 4), separately from
`--concurrency` (archive files per Binance job, default 8). One plan covers all
config batches, merges exact duplicates and serializes the actual candle,
funding and metadata destinations. Each pair's funding and metadata are not
repeated per timeframe. Parallel Binance jobs and their metadata share one
single-flight exchangeInfo response per futures market, including a remembered outage;
spot retains its existing per-symbol queries and failure isolation. The
existing venue request budgets remain shared. Acquisition outside this CLI's
control scope retains its library behavior. See [parallel jobs and progress](guide/data.md#parallel-jobs-and-progress)
for rendering, cancellation and transport-timeout behavior.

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

## Only closed candles and observations are stored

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

The derivative writers apply the analogous rule only to rows fetched in this
run. Fixed-interval OI and taker rows wait for their interval end; funding waits
only for its settlement timestamp. An earlier acquisition never cuts later
rows already on disk.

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

Checked the candle sources on 2026-08-09 and the derivative sources and
changelogs on 2026-08-10 against live endpoints and official documentation:

- <https://github.com/binance/binance-public-data> — archive layout, `.CHECKSUM`
  verification, the microsecond effective date, and the corrections notice.
- <https://developers.binance.com/docs/binance-spot-api-docs/rest-api/market-data-endpoints>
  — `/api/v3/klines` parameters, response order, and weight.
- <https://developers.binance.com/docs/binance-spot-api-docs/rest-api/general-api-information>
  — 429/418 handling and the `Retry-After` header.
- <https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Kline-Candlestick-Data>
  — `/fapi/v1/klines`.
- <https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Get-Funding-Rate-History>,
  <https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Open-Interest-Statistics>,
  and <https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Taker-BuySell-Volume>
  — USD-M funding and statistics parameters, page ceilings, and the documented
  latest-one-month statistics retention. The official connector changelog was also
  checked; it records no newer replacement for these endpoints.
- <https://bybit-exchange.github.io/docs/v5/market/history-fund-rate> and the
  <https://bybit-exchange.github.io/docs/changelog/v5> official changelog —
  newest-first history, 200-row pages, and symbol-specific funding intervals.

Checked the instrument-metadata sources on 2026-08-13 against live endpoints and
official documentation:

- <https://developers.binance.com/docs/binance-spot-api-docs/rest-api/general-endpoints>
  — `/api/v3/exchangeInfo` parameters, the `NOTIONAL` and `MIN_NOTIONAL` filter
  types, and the `symbol`/`symbols` filtering it honours.
- <https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Exchange-Information>
  — `/fapi/v1/exchangeInfo`, its `MIN_NOTIONAL.notional` spelling, `marginAsset`,
  and the "please do not use it as tickSize" note on `pricePrecision`.
- <https://bybit-exchange.github.io/docs/v5/market/instrument> — the
  `category`-specific `lotSizeFilter` shape, `settleCoin`, and the `Trading`
  default that makes a delisted symbol answer with an empty list.

The four captured responses behind those rows are in
`tests/fixtures/instrument_metadata`.
- <https://www.okx.com/docs-v5/en/#public-data-rest-api-get-funding-rate-history>
  and the <https://www.okx.com/docs-v5/log_en/> official changelog — actual
  `realizedRate`, three-month history, reverse `after` pagination, the 400-row
  limit effective 2025-06-19, and variable funding frequency.

Checked the US equity vendor on 2026-10-15 against live endpoints and official
documentation:

- <https://eodhd.com/financial-apis/api-for-historical-data-and-volumes> -- raw
  `close` beside `adjusted_close`, split-restated volume, `from`/`to` bounds and the
  per-request cost.
- <https://eodhd.com/financial-apis/api-splits-dividends> -- the `new/old` split
  string, `unadjustedValue` against `value`, the nullable declaration/record/payment
  dates and the `period` values.

- <https://massive.com/docs/rest/stocks/corporate-actions/dividends> and
  <https://massive.com/docs/rest/stocks/corporate-actions/splits> -- `/stocks/v1/dividends`
  and `/stocks/v1/splits`: `cash_amount` against `split_adjusted_cash_amount`,
  `distribution_type`, `adjustment_type`, the 5000-row limit and `next_url`; measured 2026-10-15 that `cash_amount` is the
  amount paid then (AAPL 2020-08-07: 0.82, before the 4:1 split) and that daily bars
  older than two years are refused (403) on the free plan.

Where the live endpoints disagreed with the documentation, the measurement is
recorded above and pinned by a captured response in
`tests/fixtures/binance_archive` and `tests/fixtures/binance_rest`. Those
fixtures are the substitute oracle for this package: a download has no golden
output, so a captured response is the only thing that can tell a format change
from a parser change.

---
title: "Report calculation"
section: "Analysis and validation"
purpose: "Reports are calculated on demand from the saved records."
---

# Run Artifact Reporting

Ohlryn reports are query-time projections from immutable raw run artifacts.
They are not canonical run state. A caller can discard and rebuild a report
whenever the same artifact bytes and report-definition version are available.

Artifact schema version `1` is the canonical pre-release raw contract. The
writer, reader, CLI fixture, and query projection all use that one layout; no
compatibility reader remains for the earlier draft layout.

## Public query path

```python
from ohlryn.backtest import ArtifactReader, build_generic_summary

model = ArtifactReader().read("/artifacts/public-toy-run")
report = build_generic_summary(model)
payload = report.canonical_json_bytes()
```

Reporting extends along the metric-set axis. `REPORT_DEFINITIONS` is the
registry of named definitions; `build_generic_summary` is a thin alias for
building the `generic-summary` one.

```python
from ohlryn.backtest import REPORT_DEFINITIONS, ArtifactReader

model = ArtifactReader().read("/artifacts/public-toy-run")
quality = REPORT_DEFINITIONS.build("trade-quality", model)
every = REPORT_DEFINITIONS.build_all(model)
```

`definition_ids()` and `build_all()` order by definition ID, not registration
order, so serializing several reports from one model is deterministic. A caller
adds a new way to report by registering another `ReportDefinition`; the
envelope, the availability vocabulary, and existing definitions are untouched.
Registering a duplicate ID or requesting an unknown one fails closed.

`ohlryn.backtest.report_definitions` holds every registered definition.
`ohlryn.backtest.reporting` holds the reader, the envelope, and the registry
type — the machinery a new definition uses but never changes.

## Metric values

A `ReportMetric.value` is a scalar or a structured value: an ordered series of
period observations, or a mapping keyed by instrument or strategy. A time
series and a grouped breakdown cannot be stated at all under a scalar-only
contract, and packing them into a string would push parsing into every
consumer.

Availability stays per metric. A grouped value carries one state for the whole
group rather than a state per entry, so the three-state vocabulary is never
nested and re-interpreted. Where a single entry inside a group has no defined
value — a group with no losing trade has no profit factor — that entry is JSON
`null`: the one value that is not a number pretending to be an answer.

Construction freezes the value with the same strict-JSON walk the artifact
writer uses, so a structured value is detached from the caller's dict, and a
cycle, a non-finite number, an integer beyond the writer's digit bound, or a
non-string key fails closed at construction rather than at serialization.
Canonical values are not rounded for presentation; they carry ten decimal
places, and a renderer rounds at the point of display.

`ArtifactReader` validates the closed content index, canonical paths, dataset
availability, hashes, row counts, ordering keys, strict JSON resource bounds,
the embedded spec and its fingerprint, then constructs an immutable
`CanonicalReportModel`. The earlier flat draft layout fails closed. Artifacts
written before the format versions were dropped carry `schema_version` in the
manifest and `record_schema_version` on each present dataset; both are accepted
and not read, and the content fingerprint still covers them as written.

The canonical directory contains only `manifest.json` and `data/`. A derived
`report.json`, unindexed file, symlink, hash mismatch, or ordering mismatch
invalidates the artifact. Metrics come only from indexed raw datasets.

### Equity as columns

A producer that already holds its equity stream as arrays can hand it to a
model without building one `EquityPoint` per observation:

```python
columns = EquityColumns(
    timestamps=curve.index.values,  # datetime64, UTC instants
    equity=curve["equity"].to_numpy(),
    min_equity=curve["min_equity"].to_numpy(),
    realized_equity=curve["capital"].to_numpy(),
)
model = CanonicalReportModel(source=source, equity=columns, ...)
```

`ArtifactReader` produces the model's equity this way, through
`EquityColumns.from_artifact`, and `build_report_model(source, trades=...,
equity=columns)` takes it in place of equity records for a run that is compared
rather than published. That path re-checks nothing beyond what `EquityColumns`
checks: ordering and signs stay the producer's to guarantee, as they are for
records passed the same way.

`EquityColumns` states the same observations as a tuple of points. Timestamps
are UTC `datetime64` values and must be whole microseconds; every mark must be
finite; an optional mark is a whole column or absent, because every metric that
reads one declines when a single observation lacks it. Construction copies and
freezes each column. Indexing or iterating the columns still yields
`EquityPoint` values, so code written against points keeps working.

Every definition reads the stream through `model.equity_columns()`, which lays
a tuple of points out as columns once per model, so the choice of input changes
how fast a report is built, never what it says.

## Source identity

For v1, `artifact_content_fingerprint` is a domain-separated SHA-256 over the
canonical manifest descriptor with the fingerprint field itself omitted. Each
present dataset descriptor binds its canonical path, media type, record schema
version, SHA-256, row count, and ordering key, so the resulting identity binds
all canonical raw bytes without a recursive manifest hash.

Native manifests may additionally carry `price_inputs`, an optional, content-hashed
read declaration per strategy/instrument: the resolved run/history window, internal
resampled timeframes and auxiliary series column names. The viewer uses it to
reconstruct `ohlryn.native.inputs.v1` from the original stored values, without
loading strategy code. It leaves historical manifests and candle digest domains
unchanged; old artifacts are never rewritten.


Optional `chart_frames` descriptors bind producer-analyzed chart snapshots to the
same content fingerprint. Each strategy/pair/timeframe descriptor records the
runtime main/subplot declarations, numeric fields, unavailable reasons, row count,
canonical `data/chart-<identity-sha256>.parquet` path and SHA-256. Files contain UTC
microsecond timestamps and nullable Float64 columns. Values come from the actual
analyzed frames, including parameter windows and the final held window; the viewer
aligns exact timestamps with independently verified OHLCV. Historical manifests
without this additive field remain valid. Snapshots do not alter execution ledgers.

`manifest_fingerprint` separately hashes the final `manifest.json` bytes.
`artifact_content_fingerprint` is the raw source key for a rebuilt report;
`generic-summary` version `1` is the separate report-definition key.
Canonical trade records persist a stable `trade_id`; no surrogate identity is
created.

## Canonical v1 layout

```text
<run-id>/
  manifest.json
  data/
    trades.parquet
    equity.parquet
    orders.parquet         # only when availability is present
    costs.parquet          # only when availability is present
    liquidations.parquet   # only when availability is present
```

Every present dataset is one zstd-compressed Parquet file with media type
`application/vnd.apache.parquet`. The equity stream has a fixed schema (see
[Equity record fields](#equity-record-fields)). Every other dataset is laid out
from its records, one column per key, sorted by key, so each record reads back
exactly as written:

- a key every record carries, whose non-null values are all `bool`, all
  integers inside int64, all floats, or all strings, is a column of that type,
  and a null in it is a JSON `null`; a key that is `null` in every record is a
  null column;
- any other key -- missing from some record, mixing types such as `1` and
  `1.5`, an integer past int64, or a nested object or array -- is a text column
  of each value's canonical JSON, marked `ohlryn.encoding: json` in the field
  metadata; there a null is a missing key and the text `null` a JSON `null`.

`present` with zero records is still a Parquet file, holding an empty ordering
key column, and remains distinct from `unavailable` or `not_applicable`, which
have a stable reason in the manifest and no placeholder file. Artifacts written
with JSONL record datasets are not read. Reports are never authoritative artifact members.

`RunArtifact` carries every dataset but equity as an `ArtifactDataset` value, so
that distinction is uniform: a run that traded nothing declares a present empty
trade dataset, which is not the same claim as a producer that never emitted one.
`trades` must be present because the canonical layout requires it. Equity is
always present and never empty, so it is carried as the stream itself, an
`ArtifactEquityColumns`. The in-memory run summary lives
on `BacktestRunResult.report`, not on the artifact — it was never a persisted
member, and keeping it on the artifact implied otherwise.

### The index may be narrower than the vocabulary

A dataset name the reader does not know is refused, for the reason the equity
record keys are closed: a misspelling must not read as a stream nobody wrote.

A name the reader *does* know may be missing from the index entirely, and reads
as `unavailable` with the reason `dataset-not-indexed`. Published artifacts are
immutable, so one written before a stream existed cannot be rewritten to declare
it — and refusing to read it would make every earlier run unreadable each time
the vocabulary grows. That absence is distinct from a producer declaring a
stream unavailable, which is a statement about the run rather than about the
vocabulary the artifact was written against. A producer writing today declares
every stream it knows, so `dataset-not-indexed` only ever describes an artifact
older than the name.

### `orders`

The trade dataset states a round trip. The order dataset states the fills it was
made of, which is what a report needs to ask anything about how a position was
entered or unwound rather than only how it ended — a strategy that scales in or
unwinds in pieces has its whole behavior inside a trade.

| Field | Meaning |
|---|---|
| `event_id` | ordering key, unique within the run |
| `trade_id` | the trade this fill belongs to, joining to the trade dataset |
| `timestamp` | when the fill executed |
| `effect` | `open` · `add` · `reduce` · `close` |
| `requested_price` | what the order asked for |
| `fill_price` | what it got |
| `quantity` | how much filled |
| `realized_pnl` | what this fill banked |
| `quantity_rule` | only on a portfolio order whose instrument has a `rule_history`: the lot rule it was sized by (see the portfolio rebalance guide) |

`requested_price` and `fill_price` are both kept: they differ by whatever the
run charged in slippage on that fill, and either alone loses it.

`realized_pnl` is priced against the average the position held **at that
moment**. Summed over a trade's fills it is exactly that trade's `gross_pnl`, so
a report can attribute a result to when it was taken rather than to when the
position happened to close. Re-pricing a fill against an average the position
only reached later is a different number and does not reconcile.

Only filled orders are published — an order that never filled moved no position
and banked nothing, and admitting it would put rows in the stream that no other
dataset joins against.

The trade dataset gains `entry_execution_price` alongside it: the average cost
the position was carrying when it closed, which is the basis its results were
priced against. A scale-in moves it and a partial exit leaves it alone, so it is
**not** the entry notional divided by `quantity` once a trade did both — a
report wanting that has to sum the entry fills itself, which is what the order
stream is for. The name is the one the sibling producer already publishes for
the same quantity.

## Generic summary version 1

The report envelope is deterministic, newline-terminated strict JSON:

```json
{
  "metrics": {
    "cost_total": {
      "reason": "v1-cost-ledger-unavailable",
      "state": "unavailable"
    },
    "liquidation_count": {
      "reason": "v1-liquidation-events-unavailable",
      "state": "unavailable"
    },
    "mtm_mdd": {
      "state": "present",
      "unit": "percent",
      "value": 0.0
    }
  },
  "report_definition": {
    "id": "generic-summary",
    "version": 1
  },
  "source": {
    "artifact_content_fingerprint": "<sha256>",
    "engine_version": "<engine>",
    "manifest_fingerprint": "<sha256>",
    "reporting_currency": "USDT",
    "run_id": "<run-id>"
  }
}
```

The complete metric set is:

| Metric | Input | Unit |
|---|---|---|
| `period_start` | first MTM equity timestamp | `utc_timestamp` |
| `period_end` | last MTM equity timestamp | `utc_timestamp` |
| `roi` | first and last MTM equity | `percent` |
| `mtm_mdd` | ordered MTM equity path; signed running-peak drawdown, at most `0` | `percent` |
| `trade_count` | trade records | `count` |
| `cost_total` | cost ledger records, summed | `amount` |
| `liquidation_count` | liquidation event records | `count` |

Availability is explicit. A present empty trade dataset produces
`trade_count = 0`; it is not the same as an unavailable dataset. The same holds
for the cost ledger and the liquidation stream: `cost_total` and
`liquidation_count` carry whatever availability their dataset declared,
including its reason, and are computed only from indexed records. The generic
report never infers either value from commission fields embedded in trade
records, from in-memory summaries, or from configuration declarations. The
committed example fixture declares both datasets unavailable, so its report still
reports them that way.

Because a metric now inherits its dataset's state verbatim, `cost_total` and
`liquidation_count` can serialize `not_applicable`, not only `present` or
`unavailable`. A consumer must branch on all three states. A metric may also be
`unavailable` because its value is undefined rather than because a dataset was
missing — `profit_factor` with no losing trade, `win_rate` with no scored
trade. The `reason` string, not the state alone, says which.

The current event-driven runner publishes both costs and liquidations as
`present` datasets, including when they are empty. The unavailable datasets in
the historical reporting fixture describe that fixture's producer, not the
current runner. See [Run artifacts](run-artifacts.md).

### Cost and liquidation record fields

The ordering key for both datasets is `event_id`, and the writer enforces that
it is stable and strictly increasing. A cost record is the canonical
serialization of one `accounting.CostEvent`, whose `application_id` is written
as `event_id`:

| Field | Requirement |
|---|---|
| `event_id` | non-empty string, strictly increasing across the dataset |
| `timestamp` | canonical UTC timestamp ending in `Z` |
| `component` | exactly one of `commission`, `slippage`, `funding` |
| `amount` | finite number; non-negative when the component is `slippage` |

A liquidation record is one forced close the engine recorded:

| Field | Requirement |
|---|---|
| `event_id` | non-empty string, strictly increasing across the dataset |
| `timestamp` | canonical UTC timestamp ending in `Z` |
| `position_id` | optional non-empty string |
| `instrument_id` | optional non-empty string |

Both readers ignore fields beyond these, exactly as the trade projection does,
so a producer may persist richer records without invalidating a report.

### Equity record fields

The equity stream is stored as columns, because every field on it is a number a
report reasons about arithmetically and a long run has hundreds of thousands of
observations. A producer hands it to `RunArtifact` as `ArtifactEquityColumns`,
which checks the whole stream once at construction; `data/equity.parquet` has
exactly these four columns and no others:

| Column | Requirement |
|---|---|
| `timestamp` | required; UTC, whole microseconds, strictly increasing, years 1–9999 |
| `equity` | required; finite `float64`, non-negative — the close-marked account |
| `min_equity` | optional; finite `float64`, at most `equity` — the account at the worst mark supplied for the observation |
| `realized_equity` | optional; finite `float64` — the account with every open mark removed |

An optional column covers every observation or none: a producer either tracks
the mark or it does not, and a column that is null on some rows is refused.
Numbers are `float64` and nothing else; a producer converts its own values, so
the artifact never chooses a rounding for it. Timestamps may be handed over as
`datetime64` in any unit from days to nanoseconds that lands on whole
microseconds.

The file is written with Zstd level 3, row groups of 65,536, no dictionary,
`DELTA_BINARY_PACKED` timestamps, `BYTE_STREAM_SPLIT` doubles and no column
statistics, and its descriptor names `media_type`
`application/vnd.apache.parquet`. The same stream encodes to the same bytes
under one pyarrow version; the footer names that version. The reader bounds
the file before it reads it -- its size, then the decompressed size its footer
declares, may not exceed 1 MiB plus 48 bytes per declared row -- then checks the
SHA-256, row count, exact schema and compression, and finally rebuilds
`ArtifactEquityColumns`, which re-checks every observation.

`min_equity` is deliberately not held to the non-negative floor `equity` has: the
worst price inside a candle can put an account below zero before the liquidation
that resolves it, and refusing that would force a producer to round its own
breach away. It must not exceed the close mark, because "worst" is the whole
claim the field makes; a producer that supplies no separate worst mark records it
equal to `equity`, which is the account's worst value under close-only marking
rather than a claim about prices between closes. `realized_equity` carries no sign
constraint at all — banked capital can go negative once losses exceed what was
funded.

Absent is not zero. A producer that does not track an optional mark leaves the
column null, it projects as `None`, and the definitions that read it report
`unavailable` with a reason rather than a total drawdown out of thin air. `AccountLedger` settles `realized_equity` against the
margin policy it already used to value the account rather than subtracting the
mark from the equity, so a realized path that did not move stays exactly flat
instead of wobbling in the last bits.

The trade projection reads three more optional fields, which together describe
what one position risked when it opened: `initial_quantity`,
`initial_entry_price`, and `initial_stop_loss`.

These are deliberately separate from `quantity` and `entry_execution_price`.
Each of those describes the round trip rather than the opening, but they are not
a matched pair and their product is not a cost basis: `entry_execution_price` is
the cost the position was still carrying at close, while what `quantity` counts
is producer-dependent — the engine reports everything that entered, the ledger
reports what remained. A report that wants entry notional sums the entry fills
in the order stream. A position that scales in ends larger and at a different
carried cost than it opened with; one that partly closes ends smaller while its
`gross_pnl` still covers the whole exposure. Pricing an opening
stop against either aggregate measures a risk the position never took — nearly
double it after an add, and half of it after a partial close, which would then
double the reported result per unit of risk.

`initial_entry_price` is the price the entry actually filled at, not the signal
reference the fill was requested against.

A trade opened without a stop records `initial_stop_loss: null` rather than
omitting the key — "this position had no stated risk" is an answer, and an omitted
key would be indistinguishable from a producer that never recorded stops.

## Trade quality version 1

`trade-quality` projects realized trade statistics from the trade dataset and
the equity period. Every metric carries the trade dataset's availability, so an
absent dataset yields absent metrics rather than zeros.

| Metric | Input | Unit |
|---|---|---|
| `trade_count` | trade records | `count` |
| `scored_trade_count` | trade records carrying `net_pnl` | `count` |
| `win_rate` | scored trades with positive `net_pnl` | `percent` |
| `net_pnl_total` | scored `net_pnl` | `amount` |
| `winning_pnl_total` | positive scored `net_pnl` | `amount` |
| `losing_pnl_total` | negative scored `net_pnl`, as a magnitude | `amount` |
| `profit_factor` | `winning_pnl_total / losing_pnl_total` | `ratio` |
| `trade_cost_total` | `gross_pnl - net_pnl` per trade | `amount` |
| `long_trade_count` / `short_trade_count` | trade side | `count` |
| `market_in_time` | merged open-trade intervals over the equity period | `percent` |

Ratios are unavailable rather than zero when their denominator is empty:
`profit_factor` with reason `no-losing-trades`, `win_rate` with reason
`no-scored-trades`. Counts and sums stay present at zero, because zero trades
is a fact rather than a missing measurement.

`market_in_time` merges overlapping trades so concurrent positions are not
double counted, and clips every interval to the observed equity window so a
trade opening before or closing after the marks cannot push the share past
`100`. It is unavailable when the equity period has no duration.

Any optional report cache is outside the run directory and is disposable. Its
identity is `artifact_content_fingerprint + report definition ID/version +
normalized options fingerprint`; a missing, corrupt, or mismatched entry is
ignored and rebuilt from raw datasets. The canonical dataset files remain
authoritative.

## Accounting basis

Two bases coexist deliberately. `trade-quality` scores a trade by `net_pnl`,
after the cost ledger has been applied. Every `gross-` definition scores it by
`gross_pnl`, before commission and funding. A fee that turns a small winner
into a small loser makes the two disagree on the same run, which is why the
basis is part of the definition ID rather than a footnote: picking the wrong
definition reports different numbers without reporting an error.

Neither basis is a correction of the other. "The position made money" and "the
position made money after costs" are different questions, and a reporting
engine that answered only one of them would be making a house decision that
belongs to the caller.

## Growth profile version 1

`growth-profile` reads the mark-to-market equity path only. It ignores trades
entirely, so a run with no trade dataset still reports its growth.

| Metric | Input | Unit |
|---|---|---|
| `cagr` | first and last equity marks, annualized over the observed span | `percent` |
| `max_underwater_days` | longest stretch that never recovered the running high | `days` |
| `monthly_returns` | per calendar month, the compounded mark-to-mark returns | `percent` |
| `yearly_returns` | per calendar year, the compounded monthly returns | `percent` |

The observed span is measured to the second; sub-second remainder is dropped.
A year is compounded from the months this same report states, not recomputed
from the raw marks, so a year always reconciles with the months it is made of.
Growth between the last mark of one month and the first mark of the next is
attributed to the later month, which is where the observation was taken.

A month with no observation is a flat month, not a missing one, and reports
`0`. That keeps the series contiguous, so compounding it into a year needs no
gap handling.

`max_underwater_days` recognizes a new running high within a relative
tolerance of `1e-9`. Floating point accumulation can leave a recovery a few
ulps short of its own prior peak, and counting that instant as underwater
would stretch the reported recovery period for a run that did recover. A run
that ends below its peak counts the unrecovered tail, because the recovery
that would have closed the stretch never happened.

The whole definition declines, with one reason across every metric, when the
opening mark is not positive (`non-positive-first-equity`), when equity leaves
zero (`equity-recovers-from-zero`), or when the equity dataset is absent.
`cagr` alone declines with `growth-exceeds-representable-range` when
annualizing over a very short window exceeds what a double can hold — the
canonical envelope carries finite numbers, so the metric says why the value is
missing instead of serializing an infinity. An account wiped out to zero is
reported as `-100`, and equity that stays at zero contributes flat months
rather than undefined ones.

## Gross trade quality version 1

`gross-trade-quality` scores each trade's `gross_pnl` against the equity it
opened against, so it reads both the trade and the equity datasets.

| Metric | Input | Unit |
|---|---|---|
| `entry_scored_trade_count` | trades with a gross result and non-zero entry equity | `count` |
| `win_rate` | share of those trades with a positive gross result | `percent` |
| `avg_trade_return` | mean gross result as a share of entry capital | `percent` |

Entry capital is the mark at or before the trade opened. A trade that predates
the first mark is scored against the opening capital rather than dropped. A
trade opened against zero equity is dropped, because its return is undefined
and admitting it as a zero would move both the average and the win rate toward
a trade nobody could have taken.

## Gross attribution version 1

`gross-attribution` breaks gross trade results down by instrument and by
strategy. Each breakdown is one metric whose value is keyed by group.

| Metric | Input |
|---|---|
| `instrument_stats` | trades grouped by `instrument_id` |
| `strategy_stats` | trades grouped by `strategy_id` |

Each group carries `trade_count`, `win_rate`, `gross_pnl_total`,
`winning_pnl_total`, `losing_pnl_total`, `profit_factor`, `long_trade_count`,
`short_trade_count`, `long_pnl_total`, and `short_pnl_total`. Trades with no
attribution key, or with no gross result, are left out of that breakdown.

A breakdown of fewer than two groups is declined rather than emitted
(`fewer-than-two-instruments`, `fewer-than-two-strategies`): a one-group
breakdown restates the whole-run figures under a different heading, and a
reader who sees a breakdown is entitled to assume there was something to break
down.

## Statistical validation version 1

`statistical-validation` reports `cagr_ci`: a bootstrap confidence interval for
the growth rate, whose value carries `ci_lower`, `ci_upper`, and
`point_estimate` in percent.

Trade returns are resampled rather than absolute PnL, which asks whether the
run's growth survives a different ordering of the same trades independent of
how much capital happened to be behind them. Each trade's return is its gross
result against the capital standing before it, ordered by close.

Version `1` fixes the seed, the resample count (`1000`), and the confidence
level (`0.95`). Those are properties of the definition, not caller options:
changing any of them changes every reported interval, so it is a version bump.
Given the same model the interval is always the same.

It declines when the observed window spans no whole day, when no trade could be
scored against positive capital, or when a resampled path compounds past what a
double can hold (`bootstrap-growth-exceeds-representable-range`).

## Cost breakdown version 1

`cost-breakdown` splits the cost ledger into `commission_cost_total`,
`slippage_cost_total`, and `funding_cost_total`, each in `amount`. Every metric
carries the ledger's own availability, so a run without a ledger reports absent
components rather than zero cost — which would otherwise read as a run that
traded for free. Like `cost_total`, these come only from indexed cost records,
never from commission fields embedded in trade records.

## Drawdown profile version 1

`drawdown-profile` measures the worst decline of the same run against two marks
other than the close. `generic-summary` already reports the close-marked
`mtm_mdd`; these ask the question against marks that answer different worries.

| Metric | Input | Unit |
|---|---|---|
| `intrabar_mdd` | `min_equity` against the running peak of the close marks | `percent` |
| `realized_mdd` | `realized_equity` against its own running peak | `percent` |

`intrabar_mdd` is what a stop or a margin call would have seen: the account at
the worst price inside each observation. Its running peak is taken over the close
marks, because a high the account only passed through is not a level it reached.
`realized_mdd` is what the account actually lost rather than what it was briefly
worth, which is the reading a caller wants when unrealized marks are noise.

Each metric answers for its own input, so a producer that records intrabar bounds
but not realized capital still gets the one it can support. One missing
observation anywhere in the series declines that whole metric
(`intrabar-equity-not-recorded`, `realized-equity-not-recorded`) rather than
skipping the gap, which would splice two marking bases into one series and report
the deepest point of a curve that was never observed. A non-positive opening
level declines too (`non-positive-first-equity`,
`non-positive-first-realized-equity`), because the running peak never falls below
it and the ratio would have no denominator.

The current event-driven runner passes candle lows/highs to the position
manager's equity update and publishes its `min_equity` and realized capital.
Consequently `intrabar_mdd` need not equal `mtm_mdd`. These are marks of the
positions remaining at the observation after the candle's events, not a
reconstruction of every intra-candle account value. Underlying netting uses the
account's shared worst-mark policy. The historical close-only reporting fixture
still has equal intrabar and close drawdowns; it is not the current runtime
contract. Artifacts without the field decline with `intrabar-equity-not-recorded`.

## Gross r multiple version 2

`gross-r-multiple` annualizes the average trade result expressed in units of its
own risk. One R is what a trade stood to lose: its size times the distance from
entry to the stop it was opened with. Scoring in R makes a small careful trade
and a large reckless one comparable, and annualizing by the observed trade
frequency turns per-trade edge into a yearly figure.

| Metric | Input | Unit |
|---|---|---|
| `scored_trade_count` | trades carrying a gross result and an entry time | `count` |
| `trade_r_multiples` | each scored trade's R, keyed by `trade_id` | `r_multiple` |
| `mean_r_multiple` | the centre of that distribution | `r_multiple` |
| `r_multiple_std_dev` | its sample spread, one degree of freedom spent on the mean | `r_multiple` |
| `r_multiple_signal_to_noise` | mean over spread | `ratio` |
| `annual_trade_frequency` | scored trades per observed year | `trades_per_year` |
| `annualized_r_multiple` | mean R per trade times trades per observed year | `r_multiple_per_year` |


Version 2 added everything above except the last two rows' inputs, which version
1 already computed on its way to the annual figure without reporting them. A
single annual number cannot say whether it came from a steady edge or from one
outlier, and a caller re-deriving the spread would be reimplementing the
scoring. Every version 1 metric keeps its arithmetic and its value.

Each metric declines for its own reason rather than sharing one. An observation
window under a day stops the annualizing but not the scoring; a run whose
reconstructed capital reaches zero stops the scoring but not the frequency. A
single scored trade has a mean but no spread, so `r_multiple_std_dev` and
`r_multiple_signal_to_noise` decline with `fewer-than-two-scored-trades`. Trades
that all scored the same R have a spread of exactly zero, which leaves the ratio
without a denominator — `r-multiples-do-not-vary`, not `0`, because zero would
report an absence of signal that an unvarying distribution does not show.

Every term of the declared risk is anchored at entry — `initial_quantity` times
the distance from `initial_entry_price` to `initial_stop_loss` — never the round
trip's aggregates, for the reason the equity and trade record sections give.

Two risk bases exist, and which one applies is a property of the run rather than
a caller option. A run where any trade declared a stop is scored against that
declared risk; a trade in it without a stop of its own is scored against what the
others typically risked, since treating it as zero-R would credit or blame it for
a risk nobody took. A trade that declared a stop but persisted no size or price
to price it scores no R at all rather than borrowing another trade's risk,
because the risk it stated is unknown here. A run with no stop anywhere has no
risk stated in advance, so the only unit left is the loss the run actually
averaged — each trade's return against the capital standing before it, divided by
the mean losing return. That basis measures consistency after the fact rather
than intent, and a run that never lost scores every trade at zero R rather than
dividing by nothing.

Losing trades are selected by their result, not by their return: against negative
capital a loss produces a positive return, and calling that a win would flip the
sign of the unit of risk. Trade frequency annualizes over plain calendar years
(`365`) while `cagr` uses `365.25`; the discrepancy is deliberate, because it is
the arithmetic this figure's consumer already reports.

It declines when no trade could be scored (`no-scored-trades`), when the observed
window spans no whole day (`observation-window-spans-no-whole-day`) — annualizing
a shorter window would multiply the observed edge by an arbitrarily large
frequency — and when the running capital it reconstructs reaches exactly
zero (`running-capital-reaches-zero`), where every later trade would be scored
against no capital at all.

Trades that opened at the same instant are ordered by identity, so the capital
each one faced is a property of the run rather than of how the projection sorted.
The consumer this basis matches orders by entry time alone and leaves ties
unspecified, so a run with simultaneous entries is where the two can disagree.

## Gross running capital quality version 1

`gross-running-capital-quality` scores trades against the capital the run had
built when each one opened. `gross-trade-quality` measures a trade against the
equity *observed* at its entry, which includes whatever open positions were
worth at that moment; this one reconstructs capital from realized results alone
and asks what share of it each trade returned. The two answer different
questions — what the account was worth, and what the run had actually banked —
and they give different numbers on the same trades, so the denominator is part
of the ID.

| Metric | Input | Unit |
|---|---|---|
| `win_rate` | share of scored trades that returned something | `percent` |
| `avg_trade_return` | mean return over running capital | `percent` |
| `avg_winning_return` | mean over the trades that returned something | `percent` |
| `avg_losing_return` | mean over the trades that cost something, as a magnitude | `percent` |
| `reward_to_risk_ratio` | average win over average loss | `ratio` |
| `profit_factor` | winning returns over losing returns | `ratio` |
| `max_consecutive_losses` | longest unbroken run of non-winners | `count` |

Trades are walked in the order they opened, which is what makes the denominator
the capital that sized the trade. `statistical-validation` walks the same
capital in closing order, because a bootstrap asks what the run realized rather
than what it committed.

**Simultaneous entries are ordered by `trade_id`.** A strategy that enters a
whole cross-section on one bar gives many trades the same entry timestamp, and
which of them faces the smaller capital changes every metric here. Sorting on
the timestamp alone leaves that to the sort's stability, so the tie-break is
part of the definition.

Once the reconstructed capital reaches zero the whole set declines with
`running-capital-reaches-zero`: every later trade would be scored against
nothing. A run with no losing trade has no denominator for either ratio
(`no-losing-trades`), and one with no winning trade has no `avg_winning_return`
(`no-winning-trades`). A run that neither won nor lost divides nothing by
nothing, which the arithmetic states as a `profit_factor` of `0`.


## Annual drawdown profile version 1

`annual-drawdown-profile` breaks the run's declines down by the calendar year
they happened in. `generic-summary` and `drawdown-profile` answer for the whole
observation, so a run that lost a third of itself once and then compounded
quietly for two years reports the same worst decline as one that loses a third
every year.

| Metric | Input | Unit |
|---|---|---|
| `annual_mtm_drawdown` | close marks, compounded within each year | `percent` |
| `annual_intrabar_drawdown` | worst intrabar mark against the year's running peak of closes | `percent` |
| `annual_realized_drawdown` | banked capital, compounded within each year | `percent` |

Each is an ordered series of `{"period": "<year>", "drawdown": <percent>}` and
each declines for its own input, as in `drawdown-profile`.

Every year is measured on its own, and a decline straddling the boundary lands
in neither. Measuring it would mean seeding each year's peak from the year
before, which is the different question the whole-run `drawdown-profile`
already answers — how far below an older high the account sat.

The two compounded marks do carry the change into a year's first observation
from the last observation of the year before, but that carry is almost always
inert: the year's path is rebased to 1 and a drawdown is a ratio, so scaling the
whole year by a constant cannot move it. It buys exactly one case — a year that
opens by losing everything has no peak to fall from and is reported as
unanswerable rather than as a year that declined by nothing.

A year that cannot be answered carries `null` rather than a state of its own —
availability stays per metric, so the vocabulary is never nested. That happens
when a year has no peak to fall from, and when a year's own path compounds off
a negative base: the sign inverts there, so a fall would register as a gain.
`realized_equity` is the mark that can go negative. Reporting `0` in either
case would say the year lost nothing.

The whole-run `drawdown-profile` draws that line differently — stricter in one
way and looser in another. It declines the whole metric when the *first* mark
is non-positive, and otherwise answers a series that turns negative later. Here
only the year that turns is lost, and a negative mark carried in from the year
before costs nothing: the carry is dropped and the year is measured on its own
path.

## Gross annual attribution version 1

`gross-annual-attribution` breaks gross trade results down by the year the
position was **opened**, which puts a trade where the risk was taken. A position
held across a boundary counts once rather than being split by when it closed.

The single `annual_stats` metric is a mapping keyed by year, in the shape
`gross-attribution` uses for instruments and strategies. It carries no unit,
for the same reason that one does not — the entries mix counts and percentages:

| Entry | Meaning |
|---|---|
| `trade_count` | trades opened that year |
| `long_trade_count` / `short_trade_count` | split by the side taken |
| `win_rate` | share of that year's trades with a positive gross result |
| `long_win_rate` / `short_win_rate` | the same, per side |

A side nobody traded that year has a `null` win rate, not a zero: "there were
none" and "every one of them lost" are different claims. The metric declines
with `no-scored-trades` when no trade carries both a gross result and an entry
time.

`trade_count` counts the trades this metric could score, which is narrower than
`generic-summary.trade_count`: a record without a gross result or without an
entry time is in the run but cannot be attributed to a year. The two agree
whenever every record carries both.


## Scope boundary

This slice does not define a v2 artifact layout, persistent report cache, Config
fingerprint binding, accounting economic-result binding, WFA fitness,
selection/promotion/deploy policy, private metrics, Rust execution, or
live/server/monitor behavior.

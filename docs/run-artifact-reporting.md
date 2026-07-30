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

`ArtifactReader` dispatches on the exact integer
`manifest.json.schema_version`. Unknown versions and the earlier flat draft
layout fail closed. The reader validates the closed content index, canonical
paths, dataset availability, record schema versions, hashes, row counts,
ordering keys, strict JSON resource bounds, the embedded spec and its
fingerprint, then constructs an immutable `CanonicalReportModel`.

The canonical directory contains only `manifest.json` and `data/`. A derived
`report.json`, unindexed file, symlink, hash mismatch, or ordering mismatch
invalidates the artifact. Metrics come only from indexed raw datasets.

## Source identity

For v1, `artifact_content_fingerprint` is a domain-separated SHA-256 over the
canonical manifest descriptor with the fingerprint field itself omitted. Each
present dataset descriptor binds its canonical path, media type, record schema
version, SHA-256, row count, and ordering key, so the resulting identity binds
all canonical raw bytes without a recursive manifest hash.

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
    trades.jsonl
    equity.jsonl
    costs.jsonl          # only when availability is present
    liquidations.jsonl   # only when availability is present
```

Every present dataset is newline-terminated strict JSONL. `present` with zero
records is an empty file and remains distinct from `unavailable` or
`not_applicable`, which have a stable reason in the manifest and no placeholder
file. Reports are never authoritative artifact members.

`RunArtifact` carries all four datasets as `ArtifactDataset` values, so that
distinction is uniform: a run that traded nothing declares a present empty trade
dataset, which is not the same claim as a producer that never emitted one.
`trades` and `equity` must still be present because the canonical layout
requires them, and `equity` must be non-empty. The in-memory run summary lives
on `BacktestRunResult.report`, not on the artifact — it was never a persisted
member, and keeping it on the artifact implied otherwise.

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
  "report_schema_version": 1,
  "source": {
    "artifact_content_fingerprint": "<sha256>",
    "artifact_schema_version": 1,
    "build_version": "<build>",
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
committed toy fixture declares both datasets unavailable, so its report still
reports them that way.

Because a metric now inherits its dataset's state verbatim, `cost_total` and
`liquidation_count` can serialize `not_applicable`, not only `present` or
`unavailable`. A consumer must branch on all three states. A metric may also be
`unavailable` because its value is undefined rather than because a dataset was
missing — `profit_factor` with no losing trade, `win_rate` with no scored
trade. The `reason` string, not the state alone, says which.

This repo's own runner does not yet write either dataset, so every artifact it
produces still reports both as unavailable. The reader support above is what a
producer needs in order to start writing them.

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

A liquidation record is the canonical serialization of one
`risk.LiquidationEvent`:

| Field | Requirement |
|---|---|
| `event_id` | non-empty string, strictly increasing across the dataset |
| `timestamp` | canonical UTC timestamp ending in `Z` |
| `position_id` | optional non-empty string |
| `instrument_id` | optional non-empty string |

Both readers ignore fields beyond these, exactly as the trade projection does,
so a producer may persist richer records without invalidating a report.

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
ignored and rebuilt from raw datasets. Canonical JSONL remains authoritative;
Parquet may only be introduced later as a rebuildable read cache or export.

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

## Scope boundary

This slice does not define a v2 artifact layout, persistent report cache, Config
fingerprint binding, accounting economic-result binding, WFA fitness,
selection/promotion/deploy policy, private vector metrics, Rust execution, or
live/server/monitor behavior.

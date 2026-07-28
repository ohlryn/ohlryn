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

## Scope boundary

This slice does not define a v2 artifact layout, persistent report cache, Config
fingerprint binding, accounting economic-result binding, WFA fitness,
selection/promotion/deploy policy, private vector metrics, Rust execution, or
live/server/monitor behavior.

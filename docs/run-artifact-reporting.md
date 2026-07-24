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
| `cost_total` | unavailable in v1 | — |
| `liquidation_count` | unavailable in v1 | — |

Availability is explicit. A present empty trade dataset produces
`trade_count = 0`; it is not the same as an unavailable dataset. V1 embeds
commission fields in trade records but has no canonical cost ledger, and it has
no canonical liquidation event stream. The generic report therefore does not
infer either value from in-memory summaries or configuration declarations.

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

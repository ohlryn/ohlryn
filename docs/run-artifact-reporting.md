# Run Artifact Reporting

Ohlryn reports are query-time projections from immutable raw run artifacts.
They are not canonical run state. A caller can discard and rebuild a report
whenever the same artifact bytes and report-definition version are available.

The first reporting slice reads existing artifact schema version `1`. It does
not change the writer, directory layout, CLI output, or the legacy
`report.json` contract.

## Public query path

```python
from ohlryn.backtest import ArtifactReader, build_generic_summary

model = ArtifactReader().read("/artifacts/public-toy-run")
report = build_generic_summary(model)
payload = report.canonical_json_bytes()
```

`ArtifactReader` strictly parses the four v1 files and dispatches on the exact
integer `manifest.json.schema_version`. Unknown versions fail closed. The
reader validates the embedded spec and its fingerprint, requires ordered,
non-empty equity observations, and constructs an immutable
`CanonicalReportModel`.

The legacy `report.json` must remain valid strict JSON because it is part of a
valid v1 artifact, but none of its values are report calculation inputs.
Metrics come only from the manifest, trades, and equity records. V1 has no
content index or stored per-file checksums, so the reader cannot prove those
files match an earlier publication receipt.

## Source identity

For v1, `artifact_content_fingerprint` is a domain-separated SHA-256 over the
exact bytes and filenames of:

- `manifest.json`
- `trades.json`
- `equity.json`

`report.json` is deliberately excluded because a derived report must not
identify the raw source. The fingerprint changes with any byte-level change to
the three inputs, including equivalent JSON formatting. It is the source key
for a rebuilt report or future cache; `generic-summary` version `1` is the
separate report-definition key.

Because v1 trades have no durable trade ID, the reader assigns a deterministic
legacy surrogate from the artifact content fingerprint and record ordinal.
This is a query identity, not a new persisted artifact field.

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
infer either value from legacy summaries or configuration declarations.

## Scope boundary

This slice does not define a v2 artifact layout, report cache, Config
fingerprint binding, accounting economic-result binding, WFA fitness,
selection/promotion/deploy policy, private vector metrics, Rust execution, or
live/server/monitor behavior.

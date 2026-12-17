---
title: "Walk-forward commands"
section: "Analysis and validation"
purpose: "Run a windowed search from the command line and inspect the results."
---

# Research WFA CLI

`ohlryn wfa` runs a single strategy against existing candles, compares the
candidate runs, and updates an adjacent JSON parameter schedule. The existing
Python [`search()`](wfa-search.md) API and its per-candidate `FitnessFunction`
remain available.

```bash
ohlryn wfa --config strategy_configs/example.json --engine rust --data data
```

Place `<stem>.research.json` beside the canonical config. The command writes
`experiments/<stem>_grid_wfa.json` by default (`--results` overrides it) and
`<stem>.schedule.json` beside the config. `--force` reruns every window. It
requires existing candles and, for `--engine rust`, an installed native batch
provider. It neither downloads data nor publishes an artifact per candidate.

```json
{
  "wfa": {
    "train_days": 180,
    "test_days": 30,
    "data_start": "2020-01-01",
    "grid": {"fast": [5, 10], "slow": {"start": 40, "end": 80, "step": 20}},
    "fitness": "sqn"
  }
}
```

`fitness` accepts `sqn`, `sortino`, `cagr`, or `calmar` and defaults to `sqn`.
The CLI builds a canonical in-memory report from each candidate's trade and
equity columns and calls the same fitness functions as `search()`. A candidate
with an undefined score cannot win that window.

## Window policy extension

A policy that compares candidates with each other selects `window_policy`
instead of `fitness`. The two fields cannot appear together. An installed
package can register a callable under `ohlryn.wfa.window_policies.v1` and use
its entry point name:

```json
{"wfa": {"train_days": 180, "test_days": 30, "grid": {"fast": [5, 10]}, "window_policy": "sample.rank"}}
```

| Policy contract | Value |
| --- | --- |
| Input | Ordered `Sequence[WindowCandidate]` and `WindowContext(start, end, data_dir, workspace_path, document, options)` |
| Candidate | `params` and unpublished `CandidateRun` (trades, equity, times, optional minimum equity) |
| Options | Research sidecar’s `wfa` object passed through unchanged |
| Return | One `WindowAssessment(run_id, score, eligible, rejection_reason)` per candidate in input order |

Winners require `eligible=True` and a finite `FitnessScore`. Return `eligible=False` with a reason for rejections. Ohlryn checks count, order, IDs, scores and eligibility. Installed entry points provide a SHA-256 `implementation_digest` to prevent reuse after code changes.

A trusted strategy workspace without package entry points can name a Python
file below `--workspace` explicitly:

```json
{"wfa": {"train_days": 180, "test_days": 30, "grid": {"fast": [5, 10]}, "window_policy": "research/fitness.py:score_window"}}
```

```python
# <workspace>/research/fitness.py
from ohlryn.wfa import WindowAssessment, scored

def score_window(candidates, context):
    return tuple(
        WindowAssessment(candidate.run.run_id, scored(float(candidate.run.equity[-1])))
        for candidate in candidates
    )
```

The file must be a relative `.py` path inside the effective workspace;
absolute paths, `..`, and symlinks escaping the workspace are rejected. The
file is trusted Python code, like workspace strategies. Its bytes are hashed
for result reuse. If it imports policy helpers that can change independently,
set `score_window.implementation_digest` to a SHA-256 digest of those helpers
to include them in the reuse hash.

## Execution and schedule

A research candidate merges the config's base `strategy_params`, grid values,
and optional derived values. It removes any live `parameter_schedule` and
`pair_params` and sets `capital_weight` to `1.0`. Ohlryn validates scheduled
keys against both Python and Rust strategy contracts before a native batch.

The winner in each training window is measured in the next test window. When
no candidate receives an eligible score, the previous decision carries
forward. Before the first winner, an empty `params` override retains the
config's base strategy parameters. If every window is undecided, the command
fails and preserves the existing live schedule. It stages files before
replacing an existing schedule.

Fit and test windows never share a boundary candle. The data range extends
from the last stored candle's open by one timeframe so the final stored candle
is in the last out-of-sample run. The reuse hash includes the full config,
strategy source, engine and provider implementation identity, WFA policy
source, and effective data and workspace roots. Historical candle edits at
the same data root require `--force` because candle contents are not hashed.

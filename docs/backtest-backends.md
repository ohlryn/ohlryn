# Backtest execution providers

The Rust research WFA provider additionally implements optional
`run_batch(base_request, variants)` and `schedulable_keys(class_name,
fixed_params)`. The host resolves one canonical base spec per window and
sends ordered complete `strategy_params` mappings for each candidate. Each
`CandidateRun` echoes the base spec fingerprint and the ID from
`candidate_run_id(base_fingerprint, base_run_id, index, variant)`. The host
checks result count, order, backend identity, and finite trades and equity.
Standard WFA fitness also reads each candidate's `equity_timestamps` as a
`datetime64` NumPy array and optional `min_equity` column. These unpublished
research results are not `RunArtifact` values. A provider
must refuse unsupported shared-input batches explicitly.

`ohlryn backtest --config config.jsonc` uses the built-in Python backend.
`--engine python` is equivalent. `--engine rust` selects an installed provider
named `rust`. Ohlryn ships no Rust provider or strategy catalog; it ships the
[Rust candle-loop core](#rust-candle-loop-core) such a provider can link.
Unknown, duplicate or broken providers fail without falling back to Python.
Allocation documents still use the built-in Python allocation runner; selecting
an external backend for one is refused.

## Decision: an in-process Python provider (Q0)

| Boundary | Caller and migration | Complexity and failure modes | Test surface |
| --- | --- | --- | --- |
| **Selected: Python provider** | One CLI, resolved Python specification, existing native extensions can adapt without a second config parser | Native wheel packaging remains the provider's responsibility; native crashes terminate this process | Factory loading, canonical request/result, structured refusal, existing store/report tests |
| Subprocess executable | Separate installation and JSON transport for the same run | Requires another wire schema, cancellation protocol, stderr mapping and partial-output ownership; isolates native crashes | All provider tests plus transport, process lifecycle and recovery |

The existing Python assembly and publication paths already share a resolved
`BacktestSpec`. Keeping that boundary avoids a second execution protocol. Native
crash isolation or incompatible native package dependencies are reasons to
revisit this decision when the actual Rust adapter is integrated (Q2). No Rust
crate ABI is exposed as a plugin boundary. Providers are trusted installed code,
just as workspace strategies are trusted code; this is not a sandbox.

## Provider contract, version 1

Register a zero-argument factory using standard Python packaging entry points:

```toml
[project.entry-points."ohlryn.backtest.backends.v1"]
rust = "your_package.backend:Backend"
```

The factory returns an object implementing `ohlryn.backtest.backends.BacktestBackend`:

```python
from ohlryn.backtest.backends import BackendError, BackendIdentity, BacktestRequest
from ohlryn.backtest.artifacts import RunArtifact

from your_package import _native  # the extension module that links ohlryn-engine

class Backend:
    identity = BackendIdentity("your_package.rust", "1.0.0")
    engine_contract = _native.ENGINE_CONTRACT

    def run(self, request: BacktestRequest) -> RunArtifact:
        # Execute your catalog against request.spec and return canonical data.
        raise BackendError("unsupported_spec", "this strategy is not implemented")
```

- `engine_contract` is the engine contract of the `ohlryn-engine` the provider
  was compiled against. Export the crate's own constant from the extension
  rather than typing the number, so a rebuild against another crate carries
  that crate's number:

  ```rust
  m.add("ENGINE_CONTRACT", ohlryn_engine::ENGINE_CONTRACT)?;
  ```

  `load_backend` admits the provider only when this integer equals
  `ohlryn.backtest.backends.ENGINE_CONTRACT`, the contract of the installed
  Ohlryn. A missing, different or non-integer value is refused as `load_failed`
  before the provider runs, and never falls back to Python. Only the exact
  contract is admitted. The number changes only when the candle-loop rules do,
  not with either package version, so an Ohlryn release that leaves the engine
  alone keeps the providers built for it loadable. A provider that links no
  crate declares the contract of the rules it implements. See
  [releases](releasing.md) for when the number rises.
- `request.spec` is the detached, resolved `BacktestSpec`, not JSON or a foreign
  config dialect. The host owns config/profile resolution. The provider owns its
  strategy catalog and must reject any simulation feature it cannot honor.
- `data_dir` and `workspace_path` are absolute effective input locations. Config
  paths resolve relative to the config directory; CLI overrides resolve relative
  to the invocation directory, as on the existing Python path. Location overrides
  do not rewrite the reproducible spec or its fingerprint.
- `run_id` and UTC `created_at` are chosen once by the host. Return them unchanged
  in `RunManifest`, along with the request specification.
- Leave `build_attestation` unset. Inside a materialized capsule the host
  stamps its own; a provider that sets one must state the host's, or the run
  is refused as `invalid_result`.
- Return a canonical `RunArtifact` in memory. The host is the artifact sink: it
  checks run/spec/backend identity, then writes through `LocalRunArtifactStore`.
  The provider must not write outputs itself. The existing store gives exclusive,
  atomic publication and refuses an existing run ID. Failures before publication
  leave no final artifact. Cancellation is propagated, not retried.
- Return the equity curve as `ArtifactEquityColumns` -- the arrays the run
  already holds, not one record per bar. See
  [run artifact reporting](run-artifact-reporting.md#equity-record-fields).
- Populate actual strategy/source, data, schedule and auxiliary-series
  fingerprints using the existing manifest contract. A native implementation
  must fingerprint the strategy sources/build it executed, never a Python class
  it did not run. The host checks coverage and SHA-256 shape, but cannot prove a
  trusted provider computed truthful results or source digests. Q2 must establish
  this with actual Rust integration and bar-by-bar trade/equity parity.
- No provider owns config parsing, report definitions or report rendering.
  Consumers use the same `ArtifactReader` and CLI `report` path.

Factories are discovered with Python 3.12's selectable
[`importlib.metadata.entry_points`](https://docs.python.org/3.12/library/importlib.metadata.html#entry-points)
under a [versioned packaging group](https://packaging.python.org/en/latest/specifications/entry-points/).
Only the selected factory is loaded; `python` is reserved and never scans plugins.

## Provenance compatibility

The v1 manifest has an optional, content-hashed `backend` object with exactly
`name` and `version`. An external provider must put its `BackendIdentity` there;
the host rejects a missing or different identity. `engine_version` continues to
mean the Ohlryn package version, not the native implementation version.

An absent `backend` retains the existing built-in Python meaning, at the stored
`engine_version`. This preserves existing default Python artifact bytes, dataset
values, config fingerprints and CLI output. The built-in provider identity is
`ohlryn.python`; external providers cannot claim that reserved identity. Old
Ohlryn readers with a closed manifest vocabulary cannot read the new optional
field, so a provider requires an Ohlryn release that reads it and declares the
same `engine_contract`. No config schema field is added.

## Errors and limits

`BackendError.code` is stable; its message explains the refusal. The CLI retains
exit code 2 and the `backtest error:` prefix. Host codes are `unavailable`,
`ambiguous`, `load_failed`, `invalid_result` and `publication_failed`. Providers
use `unsupported_spec` and `execution_failed`; unexpected provider exceptions
become `execution_failed` with the original exception chained. Existing Python
refusals retain their diagnostics, and Python programming defects still raise.
`KeyboardInterrupt` and `SystemExit` propagate. A native abort cannot be caught.
A provider built under another engine contract stops at load:

```text
backtest error: load_failed: cannot load engine 'rust': provider was built with ohlryn-engine contract 2 and this Ohlryn loads only contract 1; rebuild the provider against an ohlryn-engine with ENGINE_CONTRACT = 1
```

An external backend artifact verifies a Python live strategy only as a sealed
candidate's run, with that candidate's evidence beside it; a bare research
artifact is refused.
`ohlryn build-candidate --engine` names the verifying backtest's backend with
the same `python|rust` choice. `--engine rust` uses the provider installed
beside that CLI: a capsule admits only exact index or Git pins, so the
provider's installed distribution is copied next to the capsule runtime for
that one run. An editable install's source tree, named by its `.pth` as
`maturin develop` writes it, is put on the path as well. A missing provider, or
an editable install that runs an import hook instead, is refused before any
build step, never replaced by Python. The candidate is sealed with the provider identity in
its run manifest and summary, is never reused for another backend, and deploys
like a Python-verified candidate. The live order gate still requires the Python
strategy sources the provider attested and the capsule the candidate binds;
what it trusts in addition is the provider's port of those strategies. The engine
revision a candidate carries is chosen separately with `--engine-source`.
Live Rust execution and native wheel build/release validation are not provided.
No private strategies are shipped.

## Rust candle-loop core

`crates/ohlryn-engine` is a pure-Rust port of the Python candle loop: event
order, fills, costs, margin, funding, parameter schedules, grid levels,
ranking and portfolio rebalancing. It has
no Python bindings, strategy catalog, config parser or file reader. A provider
links it, loads the resolved run's candles and funding series itself, supplies
its own `IStrategy` implementations and projects the result into a canonical
`RunArtifact`. The crate's README lists what the caller supplies.
`ohlryn_engine::ENGINE_CONTRACT` names the rules the crate implements, and a
provider declares it as its `engine_contract`.

- A Rust strategy and its Python counterpart are separate code. The crate
  guarantees only that the loop around them matches.
- The loop never reads a missing funding series as a zero rate; the run fails.
- `RiskManager` carries the two questions the loop asks of a risk service. The
  service behind the answers is the provider's.
- A Rust strategy holds a portfolio target the way a Python `PortfolioStrategy`
  with an `IntervalSchedule` does: it enables `portfolio_rebalance_enable`,
  declares `portfolio_schedule` and `portfolio_data`, and answers
  `compute_portfolio_target` once per cycle. The loop runs the canonical
  portfolio stage before any position's own lifecycle, and the strategy's pairs
  skip their entry and exit signals. Lot steps and minimums come from
  `Backtester::with_quantity_rules` and declared auxiliary series from
  `with_auxiliary_frames`; a missing series fails the run. Targets live for the
  run only, and state a strategy carries between cycles is its own. The
  candle-strategy form (`portfolio_request` with `portfolio_weights`) is not
  ported.

A parity fixture keeps the two loops in step. The Python suite reruns its
scenarios and requires `crates/ohlryn-engine/tests/fixtures/python_parity.json`
to match the current Python engine; `cargo test` requires the Rust loop to
reproduce the recorded trade fields, exit reasons and every equity bar in the
same file. Its scenarios cover signalled entries and exits, initial and trailing
stops, full take profits, additions, commission, slippage, funding, isolated
liquidation of longs and shorts, ranked entries under an open-trade budget,
several strategies on mixed timeframes (prices, stops and resting targets read
from each pair's finest candle), partial take profits, a cross liquidation left
pending until a pair without a candle of its own gets one, per-strategy
commission, slippage and funding, and portfolio targets: new slots sized from a
budget the account can only partly fund, slots resized up and down, dropped and
flipped slots closed, lot steps and minimums leaving dust, cycles skipped for
too little history, undecidable, kept or in cash, transactions retried within
their fixed budget, a cycle lost to a liquidation, stops that halt a
transaction, and a portfolio sharing the account with a signal strategy.
Parameter schedules, informative timeframes,
grid levels and a risk service are ported but not yet in the fixture; some have
unit tests in the crate, and grid levels have none. An intended
change to Python results rewrites the fixture, and `cargo test` then fails until
the Rust loop agrees. A rewritten fixture is also a new engine contract: the
suite fails until the next number is recorded beside it, as
[releases](releasing.md#engine-contract) describes:

```bash
uv run python -m tests._rust_engine_parity
cargo test
```

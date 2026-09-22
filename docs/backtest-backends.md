# Backtest execution providers

`ohlryn backtest --config config.jsonc` uses the built-in Python backend.
`--engine python` is equivalent. `--engine rust` selects an installed provider
named `rust`; Ohlryn ships no Rust runtime or private strategy catalog yet.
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

class Backend:
    identity = BackendIdentity("your_package.rust", "1.0.0")

    def run(self, request: BacktestRequest) -> RunArtifact:
        # Execute your catalog against request.spec and return canonical data.
        raise BackendError("unsupported_spec", "this strategy is not implemented")
```

- `request.spec` is the detached, resolved `BacktestSpec`, not JSON or a foreign
  config dialect. The host owns config/profile resolution. The provider owns its
  strategy catalog and must reject any simulation feature it cannot honor.
- `data_dir` and `workspace_path` are absolute effective input locations. Config
  paths resolve relative to the config directory; CLI overrides resolve relative
  to the invocation directory, as on the existing Python path. Location overrides
  do not rewrite the reproducible spec or its fingerprint.
- `run_id` and UTC `created_at` are chosen once by the host. Return them unchanged
  in `RunManifest`, along with the request specification.
- Return a canonical `RunArtifact` in memory. The host is the artifact sink: it
  checks run/spec/backend identity, then writes through `LocalRunArtifactStore`.
  The provider must not write outputs itself. The existing store gives exclusive,
  atomic publication and refuses an existing run ID. Failures before publication
  leave no final artifact. Cancellation is propagated, not retried.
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
field: a provider must require the Ohlryn revision that introduces this contract.
No config schema field is added.

## Errors and limits

`BackendError.code` is stable; its message explains the refusal. The CLI retains
exit code 2 and the `backtest error:` prefix. Host codes are `unavailable`,
`ambiguous`, `load_failed`, `invalid_result` and `publication_failed`. Providers
use `unsupported_spec` and `execution_failed`; unexpected provider exceptions
become `execution_failed` with the original exception chained. Existing Python
refusals retain their diagnostics, and Python programming defects still raise.
`KeyboardInterrupt` and `SystemExit` propagate. A native abort cannot be caught.

External backend artifacts are refused as verification for a Python live strategy.
Live Rust execution, generic Rust crate ownership and native wheel build/release
validation are outside Q0–Q1. No Vector imports or private strategies are shipped.

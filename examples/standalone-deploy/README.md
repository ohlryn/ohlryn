# Standalone deployment boundary experiment (Q0)

This disposable experiment probes a clean Linux Python host, builds a capsule on
the operator, materializes it with uv 0.10.3 on Linux and imports an external sample
strategy from the exact installed Ohlryn wheel. It does not deploy or backtest.
See the [artifact contract](../../spec/standalone-deployment-contract.md).

Requirements: Docker with a locally available `python:3.12-slim` image, operator
uv **0.10.3**, the repo's installed test environment and a clean, committed checkout.
The image tag is resolved once to its local immutable image ID for both probe and
installation. The host fixture downloads pinned uv and locked binary dependencies.

From the repository root (choose a new output path):

```sh
uv run --locked --group test python examples/standalone-deploy/prototype.py \
  /tmp/ohlryn-q0-example
```

The output directory contains the external Git project, capsule manifest and
payload, archived engine source, host venv and `evidence.json`. It must not already
exist, and nothing is automatically removed. The temporary Docker container is
removed on exit. Only `input/` and `host-output/` are mounted, with input read-only.
The fixture's launcher refers to those fixed container paths; it is not a portable
production launcher. Expected output names `StandaloneSample`, an engine origin
under `/output/venv`, a source origin under `/input/payload/workspace`, and
`vector_importable: false` together with the sealed receipt.

Focused checks (no Docker or Vector checkout required):

```sh
uv run --locked --group test pytest \
  tests/test_deployment_contract.py tests/test_deployment_prototype.py -q
```

The prototype is deliberately separate from `ohlryn deploy`. The Q1 implementation
below adds publication, recovery and layer reuse through the public materializer API.

## Q1 public builder and materializer smoke

After committing the Q1 implementation, run the production modules against a
clean disposable Linux container:

```sh
uv run --locked --group test python examples/standalone-deploy/materialize.py \
  /tmp/ohlryn-q1-example
```

The command builds the exact current Git revision, creates an external sample
Git project, calls `build_capsule`, and runs the shipped stdlib bootstrap with
system Python. It provisions only pinned uv before materialization. The second
install must reuse the same dependency directory/inode, and the isolated launcher
must import the exact wheel and sample strategy without Vector. Full receipts and
import origins are saved to `evidence.json`. Only the capsule and empty managed
runtime directory are mounted; no repository or operator environment is present
on the host. The runtime tree is disposable and is not activated in systemd.

See [Q1 API and limitations](../../spec/standalone-materializer.md).

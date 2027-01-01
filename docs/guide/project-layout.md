---
title: "Project layout"
section: "Research"
purpose: "Locate your strategy code, configuration, inputs and run outputs."
---

# Strategy project layout

`ohlryn init PATH` creates the strategy project and records its absolute path in `ohlryn.toml` under `[paths].root`. This sets the default location for local data and runtime state.

```text
my-project/
  ohlryn.toml              # project paths and optional Python dependencies
  deploy.toml              # bots and their placement
  strategies/              # authored Python classes and helpers
  configs/                 # authored strategy run documents
  pyproject.toml           # installs crates/strategies; pins Ohlryn
  Cargo.toml, Cargo.lock   # the Rust workspace and its lock
  crates/strategies/       # Rust ports of the Python strategies (src/)
    pyproject.toml         # generated provider build settings, left as is
  env/
    demo.env.example       # tracked names and fixture values
    demo.env               # private values, ignored by Git
  data/                    # local market data
  runs/                    # backtest artifacts, ignored by Git
  target/                  # Rust build output, ignored by Git
  .ohlryn/                 # generated local state, ignored by Git
    bots/demo/             # starter bot document and live runtime state
    candidates/            # local candidate store
    deploy-records/        # local deployment receipts
    reference/             # local reference results
```

The initializer commits the small synthetic data files. After cloning or moving
the project, update `[paths].root` in `ohlryn.toml` to the new project's absolute
path before running the demo; the committed value still points at the original
directory. Newly downloaded market data is ignored by Git. `env/*.env` and generated
state directories are also ignored. A real environment file must have mode `0600`.
`deploy.toml` names each bot's config documents and environment file explicitly.

## Where each setting lives

Each setting is stated once, in the file that owns it; `ohlryn doctor` checks
the places another tool has to repeat it.

| Setting | Stated in | Repeated, and checked by `ohlryn doctor` |
| --- | --- | --- |
| Project folders: storage root, strategies, data, Rust crate | `ohlryn.toml` `[paths]` | the Rust crate in `pyproject.toml` `[tool.uv.workspace] members` and `Cargo.toml` `[workspace] members` |
| Package versions a candidate carries | `uv.lock` | -- |
| Python packages strategies import | `ohlryn.toml` `[runtime] dependencies` | installed in the environment `pyproject.toml` sets up |
| Bots and servers | `deploy.toml` beside `ohlryn.toml` | -- |
| The Ohlryn the project runs | `pyproject.toml` `[tool.uv.sources] ohlryn` | the Rust crate's `ohlryn-provider` dependency |
| Rust provider build settings | the crate's generated `pyproject.toml` | -- |

Every relative path in `ohlryn.toml` is relative to the folder holding it.

## Project paths

The generated `ohlryn.toml` contains:

```toml
[paths]
root = "/absolute/path/to/my-project"
strategies = "strategies"
# The Rust strategy crate, which is also the `rust` provider's package.
rust = "crates/strategies"

[runtime]
dependencies = []
```

`ohlryn init` fills in `root` with the absolute path of the newly created
project; the example above shows its shape. The value can later point to a
stable directory outside a disposable worktree. It must be an absolute path
below the filesystem root.

Local data defaults to `<root>/data` and generated
state goes under `<root>/.ohlryn/`: bot documents and live runtime state in
`bots/<runtime-id>/`, candidates in `candidates/`, deployment receipts in
`deploy-records/`, and local references in `reference/`. Candle backtest
artifacts default to `<root>/runs`;
`--output` overrides that directory.

Without `root`, local generated state
defaults to the project's `.ohlryn/`, data to its `data/`, and candle backtest
artifacts to `./runs` relative to the command's working directory. An older
`ohlryn.toml` may still contain `schema_version`; its value is ignored.

Local bot state uses `<root>/.ohlryn/bots/<runtime-id>/` (`_` in the bot name
becomes `-`). The starter `.gitignore` excludes the whole generated `.ohlryn/`
directory, including state for newly added local bots.

`strategies` and `rust` must remain inside the project; relative paths are
resolved from the project directory. `rust` defaults to `crates/strategies`. The starter's bundled synthetic candles are at
`<root>/data`. A separately declared `data` path overrides the root default
and may be an absolute shared market-data path. Local
backtests, downloads and local candidate verification use that data path.
Remote verification and live bots use the target server's data store.

Each strategy document uses the project strategy directory when it omits
`workspace.path`. It may override the directory with `workspace.path`, resolved
relative to that document. In an `ohlryn.toml` project the directory itself is
scanned for Python strategy files; set `workspace.layout = "nested"` explicitly
only when an override points at a legacy workspace containing `strategies/`.

All documents combined into one bot must resolve to the same directory and
layout. For candidate building, that directory must remain inside the Git
strategy project so its source can be snapshotted. Projects without
`ohlryn.toml` retain the older workspace behavior.

Declare any third-party Python packages imported by the strategies under
`[runtime] dependencies`. The installed Ohlryn CLI supplies the engine for a
new candidate, and the project's `uv.lock` supplies every other package
version. `build-candidate` seals the exact Git commit, wheel hash and
dependency lock into that candidate.

### Package versions in a candidate

With a `uv.lock` in the project, the local check and the server both use only
the versions it names. The same `uv.lock` gives the same versions whenever you
build. A deployed bot also needs the exchange connectors and the operator
server, so list `ohlryn[deploy]` in `pyproject.toml`. Projects made by
`ohlryn init` already do. In an older project that lists plain `ohlryn`, run
this, test the project, then commit both files.

```bash
uv add "ohlryn[deploy]"
git add pyproject.toml uv.lock
```

`uv add` keeps the Ohlryn pin in `[tool.uv.sources]`.

| Project state | What `build-candidate` does |
| --- | --- |
| `uv.lock` matches `pyproject.toml` | Builds with the locked versions. |
| `uv.lock` lacks a package the candidate needs | Stops, listing every missing package and the commands that add them. |
| `uv.lock` does not match `pyproject.toml` | Stops. Run `uv lock` and test again. |
| A locked version is outside the engine's supported range | Stops. Pin the project's Ohlryn to the CLI's commit and run `uv lock`. |
| A package comes from Git or a local path | Stops if the candidate needs it. Use a published version. |
| The server's or local Python is outside `requires-python` | Stops. Use a Python version supported by both the project and Ohlryn, then run `uv lock`. |
| No `uv.lock` | Chooses versions afresh on every build and says `package versions newly chosen` in stage 1. |

The environment you backtest in installs
from `pyproject.toml`, so list the same packages there too; `ohlryn doctor`
warns about one that environment lacks.
`deploy apply --candidate DIGEST` deploys an already verified candidate; it
never resolves a new runtime. Updating the installed CLI affects only
subsequently built candidates.

## Rust strategies

`ohlryn init` creates this Rust layout when the CLI was installed from Git or
an editable checkout. The PyPI wheel initializes the Python demo and skips
Rust setup.

The folder `[paths] rust` names, `crates/strategies`, is the project's `rust`
backtest engine: its generated `pyproject.toml` builds the Rust ports in `src/`
into a provider package, and the project's `pyproject.toml` installs that
package as a uv workspace member with the Ohlryn commit the initializer pinned.
To keep the crate elsewhere, change `rust` and the two workspace member lists
together; `ohlryn doctor` names a list that still points at the old folder.

`uv sync` compiles the ports and
`uv run` recompiles them after an edit. Python strategies, configs and deployment do not
depend on these files, and without a Rust toolchain the project still installs;
only `--engine rust` is then unavailable. See
[running a Rust port](backtesting.md#run-faster-with-a-rust-port).

`OHLRYN_ROOT` overrides the project `root` for local state and derived data.
A separately declared project `data` path stays the data source. Strategy
source always remains in the current project checkout. Server state is
configured separately by the deployment manifest.

The current server layout
uses `<server-root>/<runtime-id>/` for live bot state,
`<server-root>/runtime/` for managed releases and receipts, and
`<server-root>/reference/` for reference results; it is not changed by the
local `[paths].root` setting.

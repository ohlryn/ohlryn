# Strategy project layout

`ohlryn init PATH` creates a strategy project. The directory holding
`ohlryn.toml` owns its strategy code. The generated `[paths].root` is the
absolute path to that same directory; it selects local data and generated state.

```text
my-project/
  ohlryn.toml              # project paths and optional Python dependencies
  deploy.toml              # bots and their placement
  strategies/              # authored Python classes and helpers
  configs/                 # authored strategy run documents
  env/
    demo.env.example       # tracked names and fixture values
    demo.env               # private values, ignored by Git
  data/                    # local market data
  runs/                    # backtest artifacts, ignored by Git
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

## Project paths

The generated `ohlryn.toml` contains:

```toml
[paths]
root = "/absolute/path/to/my-project"
strategies = "strategies"

[runtime]
dependencies = []
```

`ohlryn init` fills in `root` with the absolute path of the newly created
project; the example above shows its shape. The value can later point to a
stable directory outside a disposable worktree. It must be an absolute path
below the filesystem root. Local data defaults to `<root>/data` and generated
state goes under `<root>/.ohlryn/`: bot documents and live runtime state in
`bots/<runtime-id>/`, candidates in `candidates/`, deployment receipts in
`deploy-records/`, and local references in `reference/`. Candle backtest
artifacts default to `<root>/runs`;
`--output` overrides that directory. Without `root`, local generated state
defaults to the project's `.ohlryn/`, data to its `data/`, and candle backtest
artifacts to `./runs` relative to the command's working directory. An older
`ohlryn.toml` may still contain `schema_version`; its value is ignored.

Local bot state uses `<root>/.ohlryn/bots/<runtime-id>/` (`_` in the bot name
becomes `-`). The starter `.gitignore` excludes the whole generated `.ohlryn/`
directory, including state for newly added local bots.

`strategies` must remain inside the project; relative paths are resolved from
the project directory. The starter's bundled synthetic candles are at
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
new candidate. `build-candidate` resolves the engine and package dependencies,
then seals the exact Git commit, wheel hash and dependency lock into that
candidate. A project does not need a `pyproject.toml` or `uv.lock` for this.
`deploy apply --candidate DIGEST` deploys an already verified candidate; it
never resolves a new runtime. Updating the installed CLI affects only
subsequently built candidates.

`OHLRYN_ROOT` overrides the project `root` for local state and derived data.
A separately declared project `data` path stays the data source. Strategy
source always remains in the current project checkout. Server state is
configured separately by the deployment manifest. The current server layout
uses `<server-root>/<runtime-id>/` for live bot state,
`<server-root>/runtime/` for managed releases and receipts, and
`<server-root>/reference/` for reference results; it is not changed by the
local `[paths].root` setting.

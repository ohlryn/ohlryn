# Strategy project layout

`ohlryn init PATH` creates a strategy project. Its root is the directory holding
`ohlryn.toml`; `.ohlryn/` is generated local state inside that project.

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
  .ohlryn/                 # candidates, receipts and other generated state
```

The initializer commits the small synthetic data files so a clone can run the
demo. Newly downloaded market data is ignored by Git. `env/*.env`, `.ohlryn/`
and `runs/` are also ignored. A real environment file must have mode `0600`.
`deploy.toml` names each bot's config documents and environment file explicitly.

## Project paths

The generated `ohlryn.toml` contains:

```toml
[paths]
strategies = "strategies"
data = "data"

[runtime]
dependencies = []
```

Both paths default to the values above when omitted. Relative paths are
resolved from the project root. An older `ohlryn.toml` may still contain
`schema_version`; its value is ignored.
`strategies` must remain inside the project;
`data` may also be an absolute path to a shared market-data store. Local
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

Set `OHLRYN_ROOT` to override the location of local generated state. The
project `data` path remains the data source. Server state is configured
separately by the deployment manifest.

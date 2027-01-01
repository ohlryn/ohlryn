---
title: "Rust providers"
section: "Engine behavior"
purpose: "Connect a ported strategy to the shared Rust candle loop."
---

# Rust providers

A strategy project can port its Python strategies to Rust and run them with
`ohlryn backtest`, `ohlryn wfa` and `ohlryn build-candidate` under
`--engine rust`. The project writes only the Rust strategy code. Ohlryn ships
everything between a resolved run and the candle loop in
`crates/ohlryn-provider`, and builds the project's crate with it into the
installed `rust` [backtest provider](backtest-backends.md).

The Python strategy stays the reference. A Rust port runs on the same Rust
candle loop the parity fixture holds to the Python engine, so the two runs
agree when the port computes the same signals.

## The provider crate

The Rust strategies live in one crate folder, which is also the provider's
Python package. `ohlryn.toml` names it, `[paths] rust`, defaulting to
`crates/strategies`; nothing else states where it is, and `ohlryn doctor`
checks that the uv and Cargo workspace member lists include it. A repository
without `ohlryn.toml` is read from its uv workspace members instead, and
`--crate` names the folder for `ohlryn provider init`.

With Ohlryn installed from Git or an editable checkout, `ohlryn init` writes
the Rust build settings for a new project. The PyPI wheel initializes the
Python demo and skips Rust setup. `ohlryn provider init` adds the settings to an existing
repository -- to a crate it already has, or with starter strategies -- and
prints what the repository's own `pyproject.toml` and Cargo workspace still
need; it never edits those.

A strategy author writes Rust in `src/` and leaves
the settings alone. The
project's own `pyproject.toml` keeps whatever it already is -- a package with
its own build backend, or none -- and installs the crate as a uv workspace
member:

```toml
# pyproject.toml -- the project's own; any build backend, or none
[project]
name = "my-strategies"
version = "0.1.0"
dependencies = ["ohlryn[deploy]", "my-strategies-strategies"]

[tool.uv.workspace]
members = ["crates/strategies"]

[tool.uv.sources]
ohlryn = { git = "ssh://git@github.com/ohlryn/ohlryn.git", rev = "<commit>" }
my-strategies-strategies = { workspace = true }
```

```toml
# crates/strategies/pyproject.toml -- written by `ohlryn init`, left as is
[project]
name = "my-strategies-strategies"
version = "0.1.0"
dependencies = ["ohlryn"]

[build-system]
requires = ["ohlryn[provider]"]
build-backend = "ohlryn.provider_backend"

[tool.ohlryn.provider]
name = "my-strategies"

[tool.uv]
cache-keys = [
  { file = "pyproject.toml" },
  { file = "../../Cargo.toml" },
  { file = "../../Cargo.lock" },
  { file = "../../uv.lock" },
  { file = "../../.cargo/config.toml" },
  { file = "../../crates/**/Cargo.toml" },
  { file = "../../crates/**/build.rs" },
  { file = "../../crates/**/src/**" },
]
```

```toml
# crates/strategies/Cargo.toml
[dependencies]
ohlryn-provider = { git = "ssh://git@github.com/ohlryn/ohlryn.git", rev = "<commit>" }
serde_json = "1"
```

```rust
// crates/strategies/src/lib.rs
use ohlryn_provider::ohlryn_engine::strategy::IStrategy;
use ohlryn_provider::{Param, Strategy};

pub const STRATEGIES: &[Strategy] = &[
    Strategy::new("CrossoverStrategy", crossover)
        .parameters(&[Param::positive_int("fast"), Param::positive_int("slow")]),
];

fn crossover(params: &serde_json::Value) -> Box<dyn IStrategy> {
    Box::new(Crossover::from_params(params))
}
```

**Install with uv and keep the crate a workspace member.** This applies `[tool.uv.sources] ohlryn` to the `ohlryn[provider]` build requirement. Plain path dependencies and pip installs do not share this pin.

- `ohlryn init` also pins `ohlryn-provider` in `Cargo.toml` to the CLI commit or editable checkout path. Run `ohlryn doctor` to compare both pins and the CLI.
- `name` in `[tool.ohlryn.provider]` determines `<name>.rust`. Implement `IStrategy` using `ohlryn_engine` re-exported by `ohlryn-provider`.

## Use a PyPI release

Starting with `0.1.0a2`, `ohlryn doctor` prints the full source commit of the
installed release. Install Rust and [install Ohlryn from PyPI](guide/installation.md),
then use that CLI to create the Python demo and add the Rust provider scaffold.

```bash
ohlryn init demo
cd demo
ohlryn provider init
```

Keep the exact `ohlryn[deploy]` version generated in the project's dependencies and add
`demo-strategies`. List `crates/strategies` under `[tool.uv.workspace]` and
set `demo-strategies = { workspace = true }` under `[tool.uv.sources]`.
In `ohlryn.toml`, set `rust = "crates/strategies"` under `[paths]`. Add
this `Cargo.toml` at the project root.

```toml
[workspace]
members = ["crates/strategies"]
resolver = "3"
```

The scaffold pins `ohlryn-provider` to the source commit and the Python
build requirement `ohlryn[provider]` to the same release version. When updating an existing
project, use the new release version in both Python requirements, remove any
Git or path override for `ohlryn` in `[tool.uv.sources]`, and set `rev` for
`ohlryn-provider` and any direct `ohlryn-engine` dependency to the full
commit printed by the new release's `ohlryn doctor`.

```bash
cargo generate-lockfile
uv sync
uv run --locked ohlryn doctor
```

Commit the project settings, strategy sources, `uv.lock` and `Cargo.lock`.
`uv run --locked ohlryn build-candidate --bot demo --engine rust` uses the
locked Python wheel and the installed Rust provider for its verification
backtest. Doctor and the loader report both builds when the commits differ.

## Build and run

```bash
uv sync
uv run ohlryn backtest --engine rust --config configs/crossover-spot.json
```

Installing the project builds the provider: `uv sync` compiles the crate and
records it in `uv.lock` like any other package, and `uv run` compiles it
again whenever one of its cache keys -- the Rust sources, its `Cargo.toml`,
the workspace's `Cargo.lock` or its `pyproject.toml` -- has changed. The build needs a Rust
toolchain (`cargo`); maturin comes with `ohlryn[provider]`.

- **A provider that missed a rebuild refuses to load.** It carries the digest
  of what Cargo compiled it from -- every local crate's manifest, build script
  and `src/` tree, and the workspace's `Cargo.toml`, `Cargo.lock` and
  `.cargo/config.toml` -- and the Ohlryn it was compiled against, and stops at
  load once either no longer matches, so an edited strategy never runs as the
  old one and an old engine never runs as the new one. Where the workspace is
  not on the host -- a candidate capsule materialized elsewhere, or a checkout
  since moved or removed -- the sources cannot be compared and only the Ohlryn
  check applies. The cache keys above cover crates under `crates/`; a crate
  kept elsewhere needs its own keys for uv to rebuild on its edits, though the
  load check still catches them.
- **Without Rust the project still installs.** Its `rust` provider then only
  refuses, naming what to install; after installing Rust, run
  `uv sync --reinstall-package <crate package>`.
- **One `rust` provider per environment.** Another installed provider that
  registers `rust` makes the selection ambiguous, and the run is refused.

`ohlryn provider build` builds the same package for an environment that does
not install the project, such as a global `uv tool` CLI: it writes the wheel to
`target/ohlryn-provider/<name>/dist` and installs it without its dependencies
(`--no-install` only builds, `--out` chooses the directory). Each build
generates its extension crate in a directory of its own under the crate's
Cargo target directory and removes it afterwards.

## Declaring a strategy

`Strategy::new` takes the Python class name the configuration states and a
function that builds the port from the resolved parameters. Ohlryn checks
every configured parameter against the declaration before calling it, after
the Python strategy has narrowed it. A parameter the port did not declare, or
a value of another shape, is refused as `unsupported_spec` rather than left to
the port's defaults.

| Declaration | Accepts |
| --- | --- |
| `Param::positive_int` / `non_negative_int` | An integer from 1 (or 0) to `i64::MAX` |
| `Param::int32` | An integer in `i32` |
| `Param::number` / `optional_number` | A finite number / a finite number or null |
| `Param::number_list` | A list of finite numbers |
| `Param::execution_map` | String keys mapped to null or `{instrument, exposure}` with a nonempty instrument and finite nonzero exposure |
| `Param::boolean` / `Param::text` | A boolean / a string |
| `Param::choice` / `choice_ignoring_case` | One of the listed strings (after lower-casing) |
| `Param::timeframe` | A fixed `m`/`h`/`d`/`w` timeframe |
| `Param::int_list` | Comma-separated positive integers, such as `"10,20,50"` |
| `Param::text_list` | A list of strings |
| `Param::indexed_numbers` / `named_numbers` | A mapping of integer keys below 2**32 / of strings to finite numbers |

`.auxiliary_series(&["open_interest"])` declares a non-price series the port
reads; Ohlryn loads it at the strategy's timeframe and joins it onto the
candles as a column of that name, NaN where the series has none.
`.timeframes(&["15m"])` limits the candle timeframes a port runs on.

## What Ohlryn does for the port

The provider resolves the run with the canonical assembly, so the port sees the
same instruments, window, history start, costs, schedule windows and funding
series as the Python engine.

Informative timeframes are joined as Python's
`merge_informative_pair` joins them, a parameter schedule rebuilds the analyzed
frames for every window that changes them, and WFA research candidates share
one input and the analyzed frames of candidates that agree on the parameters
reaching them. Results come back as a canonical `RunArtifact`.

What the Rust loop cannot honour is refused before the port runs:

- **Account and market limits.** Venue order policies, a mark policy
  other than `position_worst`, non-unit contracts or contracts settled in another
  currency, and storage other than crypto or daily stocks. `max_leverage` is
  enforced as the canonical per-position ceiling.
- **A calendar that keeps none of a strategy's candles.** The loop gates each
  strategy by the order-eligible instants and kept candles Python sends, so it
  runs every calendar the Python loop does -- several on one instrument, venue
  protections, candles that open before their session -- except where a
  strategy's calendar keeps none of an instrument's candles in the run window.
  Daily stock source timestamps are resolved to session opens for
  execution and closes for valuation. Close-only protection triggers execute at
  the next open; a closed terminal session retains open positions.
- **Inputs it would have to invent.** Missing stored candles, an
  a series Ohlryn cannot load, or timestamps finer than
  a millisecond.

Cash accounts run with the same shared cash budget, fills and costs as Python:
leverage defaults to one, actual short entries are refused, funding must be off
for every strategy, and paid holdings never liquidate. A strategy that can
signal shorts may still run when it only requests longs; `short_enabled` gates
actual fills under cross and isolated margin too. Each strategy's funding model
overrides the run-wide default, including when every strategy disables it.

## Portfolio inputs and execution

Portfolio execution retains the Python candle simulator's market/`LimitLadder`
semantics, including its global slippage ceiling, and `capital_basis` chooses
realized capital or account equity. This is a candle fill model, not a live
quote/requote simulation. Schedules cannot change the execution or capital basis.

A Python portfolio strategy may expose
`native_portfolio_inputs(start, end, instrument_ids)`. It resolves raw external
records and exchange-calendar windows; it must not calculate targets or invoke
Python policy as a fallback. The JSON envelope contains `data` and ordered,
nonoverlapping `cycles`.

Each cycle declares `start_ms`, `end_ms`, `signal_at`
(nullable), `data_through`, `entry_until_ms`, and strategy-specific `inputs`.
Rust receives `PortfolioContext.resolved_data` and `cycle_inputs`, computes the
target, and may start execution only before the cycle's entry deadline.

The adapter fingerprints the complete envelope in `series_fingerprints` under
`<strategy_id>:native_portfolio_inputs`. Such inputs require separate resolution
for each research candidate: batch variants and parameter schedules are refused.
Stock parameter schedules and stock timeframes other than `1d` are also refused.

## Compatibility

The extension records the Ohlryn its crates were compiled from -- a Git commit,
or the crate sources of a checkout -- and refuses to load beside any other
Ohlryn, since another Ohlryn is another engine (see
[releases](releasing.md#rust-providers-and-ohlryn-changes)).

Pinning `ohlryn`
and `ohlryn-provider` to one commit keeps them equal, and the project's lock
among the provider's cache keys makes uv rebuild it when that pin moves. While
working on Ohlryn itself from an editable checkout, an engine edit is a new
build too: the provider refuses until `uv sync --reinstall-package` rebuilds it.

`ohlryn build-candidate --engine rust` copies the installed provider beside the
candidate's own Ohlryn (from `uv.lock` or a Git `--engine-source`), so that must be the Ohlryn the
provider was compiled against -- the same Git commit; otherwise the provider
refuses to load there and the build stops.

## Example

`examples/rust-provider` ports the guide's crossover strategies. From an Ohlryn
checkout, build it into the current environment and run the guide's data on
both engines:

```bash
uv run ohlryn provider build --project examples/rust-provider
uv run ohlryn backtest --engine rust --config examples/rust-provider/config.jsonc --data examples/guide-walkthrough/data --output /tmp/ohlryn-rust
uv run ohlryn backtest --engine python --config examples/rust-provider/config.jsonc --data examples/guide-walkthrough/data --output /tmp/ohlryn-python
```

The integration suite builds the same example and requires every trade, fill,
cost and equity bar to match the Python engine.

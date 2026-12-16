# Ohlryn

Write a Python strategy, backtest it on historical candles and run the same
strategy code against a supported live venue. Ohlryn records orders, trades,
costs and equity so you can trace a result back to individual fills.

[User guide](https://github.com/ohlryn/ohlryn/blob/main/docs/guide/index.md) · [한국어 시작 안내](https://github.com/ohlryn/ohlryn/blob/main/docs/guide/installation.ko.md) · [Supported markets and limits](https://github.com/ohlryn/ohlryn/blob/main/docs/index.md)

## First backtest

Start with Git and Python 3.12 or newer. This example uses two strategies and
synthetic prices in the repository. It needs no API keys or trading account.
Run these commands in a new directory on macOS or Linux. For Windows, see
[installation](https://github.com/ohlryn/ohlryn/blob/main/docs/guide/installation.md).

```bash
git clone https://github.com/ohlryn/ohlryn.git
cd ohlryn
python -m venv .venv
source .venv/bin/activate
python -m pip install -e .
ohlryn doctor --config examples/guide-walkthrough/config.jsonc \
  --data examples/guide-walkthrough/data
ohlryn backtest --config examples/guide-walkthrough/config.jsonc \
  --data examples/guide-walkthrough/data --run-id walkthrough --output runs
```

`doctor` checks the strategy code and candle files without placing orders.
Look for `status: ok`. The backtest then prints a summary starting with:

```text
run_id: walkthrough
trades: 5
artifact: runs/walkthrough
```

The five trades are a check that the example ran as expected. Inspect the
saved run without running the strategies again:

```bash
ohlryn report runs/walkthrough --definition generic-summary
```

Under `runs/walkthrough/data/`, compare `orders.parquet` for fill prices,
`trades.parquet` for gross and net profit, and `costs.parquet` for the charges.
See [reading results](https://github.com/ohlryn/ohlryn/blob/main/docs/guide/reading-results.md) for a worked example.
Use a different `--run-id` for a new run and pass its printed `artifact` path to `ohlryn report`.

## Build your own project

`ohlryn init my-project` creates a separate Git repository with sample
strategies, configurations and synthetic data. Run it outside the checkout
with the virtual environment active. Once a release is available on PyPI,
`python -m pip install ohlryn` is an alternative to the source install for
this workflow. The walkthrough above requires the checkout.

| Question | Where to look |
| --- | --- |
| How do I supply my own candles? | [Data preparation](https://github.com/ohlryn/ohlryn/blob/main/docs/guide/data.md) and [configuration](https://github.com/ohlryn/ohlryn/blob/main/docs/guide/configuration.md) |
| How does a strategy produce signals? | [Write a strategy](https://github.com/ohlryn/ohlryn/blob/main/docs/guide/writing-a-strategy.md) |
| Which event wins if a stop and a target fall in the same candle? | [Execution order](https://github.com/ohlryn/ohlryn/blob/main/docs/execution-policy.md) |
| How are orders tracked after a restart? | [Live order recovery](https://github.com/ohlryn/ohlryn/blob/main/docs/live-execution.md#order-identity-and-state) |

Ohlryn is software for research and execution. It does not provide investment
advice. Use it at your own risk. The software is provided without warranty under
the [license](https://github.com/ohlryn/ohlryn/blob/main/LICENSE).

## Run your strategy on your account

Follow these chapters with `examples/trading-workflow/bot.jsonc`:

1. [Get market data](https://github.com/ohlryn/ohlryn/blob/main/docs/guide/market-data.md).
2. [Backtest the strategy](https://github.com/ohlryn/ohlryn/blob/main/docs/guide/backtesting.md).
3. [Connect your account and run](https://github.com/ohlryn/ohlryn/blob/main/docs/guide/account-and-trading.md).
4. [Monitor and receive notifications](https://github.com/ohlryn/ohlryn/blob/main/docs/guide/monitoring-and-notifications.md).

For parameter search, holdout evaluation and testnet rehearsal, use the optional
[further validation guide](https://github.com/ohlryn/ohlryn/blob/main/docs/guide/research-to-live.md). Its offline example
remains available:

```bash
python examples/research-to-live/research.py --output /tmp/ohlryn-research
```

This optional example uses synthetic prices and keeps orders disabled.

## Scope

- Python core package and CLI
- A pure-Rust candle-loop core, [`crates/ohlryn-engine`](https://github.com/ohlryn/ohlryn/blob/main/crates/ohlryn-engine/README.md),
  held to the Python engine by a shared parity fixture
- [`crates/ohlryn-provider`](https://github.com/ohlryn/ohlryn/blob/main/crates/ohlryn-provider/README.md) and `ohlryn provider build`,
  which run a strategy project's Rust strategies as the `rust` backtest provider
  ([Rust providers](https://github.com/ohlryn/ohlryn/blob/main/docs/rust-providers.md))
- Python strategy interface shared by research and live execution
- Read-only allocation strategy and integer dry-run planning contracts
- Backtesting, validation, dry-run/live execution
- Personal monitoring client
- English canonical docs with Korean translations

## Not Included

- Real strategy code or parameters
- Private research reports and results
- Production deployment scripts
- Allocation, refresh, or rejudge decision rules
- Private risk thresholds or live operations runbooks
- Rust strategies; a strategy project keeps its own, and the project `ohlryn init`
  creates builds them into the `rust` backtest engine

## Development Status

Pre-alpha. `ohlryn backtest` runs the event-driven engine over one or more
external strategies, instruments and timeframes with same-currency cash, cross
or isolated margin; a cash account runs at leverage 1 with no short and no
liquidation. Strategy parameters and per-instrument overrides are injected from the
config; inline parameter schedules can change declared parameters during a run.

Candles come from venue-partitioned local files: feather for crypto and parquet
for equities. Strategy callbacks may read stored open-interest, taker-volume and
funding series; enabled funding requires observed settlement data. All five
public calendar profiles filter candles at load time. Signal analysis prepares
causal columns over the executed frame, and the loop reads them in time order.

The loop resolves funding, liquidation, stops, entries, adjustments, exits,
grid levels, ranking and take profits through the canonical execution and
accounting kernels. It publishes trades, orders, equity, costs and liquidation
datasets in a local RunArtifact. There is one executable backtest path; see the
[engine contract](https://github.com/ohlryn/ohlryn/blob/main/docs/backtest-engine.md) for its support and limits.

## Acquiring candles

`ohlryn download` obtains public Binance candles into the same layout a run
reads, so nothing converts in between:

```bash
ohlryn download --pair BTC/USDT:USDT --timeframe 1h 4h --start 2024-01-01 --data ./data
```

The pair states its market — `BTC/USDT` is spot, `BTC/USDT:USDT` is a
USD-margined future. Only public endpoints are used and no API key is read or
accepted. Bulk archives are verified against their published checksum, only
closed candles are stored, and a source that did not answer is reported rather
than left to look like a quiet market: the command exits 1 when it wrote a file
that is incomplete. See the
[market data acquisition contract](https://github.com/ohlryn/ohlryn/blob/main/docs/market-data-acquisition.md).

Public download dependencies are included in a normal install. Authenticated
live connectors and the server use their own optional extras.

## Live exchange access

`ohlryn.live` reads and writes a real exchange account — balances, positions,
orders, fills, funding, and the websocket streams that report them. Binance
USDⓈ-M and Bybit V5 futures connectors are implemented.

```bash
python -m pip install 'ohlryn[live]'
```

Use `--pre` for this install while only pre-releases are available.

Connectors receive credential values and do not resolve environment variables
or account profiles. The Ohlryn live application resolves an account profile
and injects its secrets at this boundary; credentials are excluded from public
run and observation artifacts.

What an exchange charged is kept apart from what a backtest modeled:
`ObservedCostEvent` is a venue's ledger fact, signed so that positive means
paid, and it carries no account identifier and no raw payload.

The connector owns transport; the canonical `LiveExecutionCoordinator` owns
order identity, cumulative fills, fail-closed cancellation and restart recovery.
Both are library seams: a host that composes its own process injects them
itself. See the [live exchange contract](https://github.com/ohlryn/ohlryn/blob/main/docs/live-exchange.md) and
[live execution lifecycle](https://github.com/ohlryn/ohlryn/blob/main/docs/live-execution.md).

## Trading live

`ohlryn live` is the process around those seams, so nothing else has to be
written to run one. It reads a config, binds an account profile's environment
references to secret values, loads external strategies and adapters, owns
startup, decisions, shutdown and restart recovery. Its runtime directory holds
checkpoints, event logs and SQLite strategy trade/state and cost ledgers.
Install the live extra as shown above before running these commands.

```bash
ohlryn live doctor --config live.jsonc
ohlryn live run --config live.jsonc
```

What it runs is the strategy you backtested. There is one authoring contract,
`ohlryn.strategy.IStrategy` — a live config names where a strategy is declared
and there is nothing else it could name — and an Ohlryn-owned live driver absorbs what
differs between the modes: refreshing the candles the strategy declared, cutting
at the ones that have closed, running the same signal pass a backtest runs, and
turning the last closed candle's signal into an order under an id a restart can
reproduce. A callback this release cannot drive live is refused by name before
the run, never dropped during it.

The default run **cannot** place an order. Enabling orders requires
`runtime.orders: "enabled"` and a matching `verified_run` for every strategy.
There is no extra order-enabling command flag or generated release lock.
A venue that states `paper` in place of `credentials` passes the same check and
fills every order in a book the run keeps, against the venue's live market and
without keys
([Paper trading](https://github.com/ohlryn/ohlryn/blob/main/docs/guide/live-trading.md#paper-trading)). Durable
safety-control further restricts exposure: missing or invalid safety state
effectively halts entries. Start at
[Trading live](https://github.com/ohlryn/ohlryn/blob/main/docs/guide/live-trading.md).

## Monitoring live bots

A bot serves its own operator console from inside the live run. There is no second
process and no file in between: the run holds the HTTP transport for exactly as
long as it holds its runtime directory, so the surface can never answer for a
run this process does not own. One console can observe several isolated bots,
each at its own URL with its own token; exchange credentials never enter the
browser.

That surface carries three kinds of route, and the difference matters if you
build against it:

| | Path | Stability |
|---|---|---|
| Observation API | `/api/v1/snapshot`, `/performance` | **Public.** Versioned DTOs. Build against these. |
| Operator commands | `POST /api/v1/commands` | **Public.** Basic credentials are the operator's identity. |
| The bundled console's own views | `/api/v1/console/*` | **Not public.** One screen's vocabulary; these move when the screen moves. |

The third row is deliberate. `is_running`, `position_side` and
`unrealized_pnl_pct` state what that console needs to draw, not what the run is,
and nothing serving them is exported from `ohlryn.server` — whose public surface
is `create_app`, `SnapshotDTO`, `ServedRuntime` and `require_operator`.
Read the run itself through the observation API.

The console is **not** read-only, which is why it is not called a dashboard: a
server that declares Basic credentials accepts operator commands, and one that
declares only a monitor Bearer token stays read-only. See
[Operator commands](https://github.com/ohlryn/ohlryn/blob/main/docs/guide/operator-controls.md).

For remote access, including explicit browser-origin allowlists and an SSH
tunnel that does not expose bot ports, see the
[operator console runbook](https://github.com/ohlryn/ohlryn/blob/main/apps/console/README.md#reaching-bots-that-are-not-on-this-machine).

## Trading calendar runtime

The public runtime resolves five canonical, versioned profiles:
`always_open`, `us_rth`, `nyse_rth`, `cme_globex`, and `off_us_rth`. It evaluates
order-eligible instants, finds DST-aware next openings, and filters candle
intervals by half-open session overlap. See the
[trading calendar contract](https://github.com/ohlryn/ohlryn/blob/main/docs/trading-calendar.md) for exact metadata,
imports, boundaries, and library-backed NYSE holiday behavior.

## External strategy discovery

Ohlryn can build an immutable startup catalog from trusted local Python files
under an explicit `workspace/strategies` directory. Discovery is recursive,
does not follow nested directory symlinks, and requires the caller to select a
strategy class explicitly:

```python
from pathlib import Path

from ohlryn.strategy import IStrategy, StrategyLoader, WorkspaceStrategySource

source = WorkspaceStrategySource(Path("/absolute/path/to/workspace"))
catalog = StrategyLoader(IStrategy).load(source)
strategy_type = catalog.select("MomentumStrategy")
```

Import failures, files without strategies, invalid classes, and duplicate
class names remain visible through `catalog.diagnostics` or selection errors.
Strategy files are trusted code and execute during import. Loader discovery is
still a separate startup boundary and retains trusted namespace and symlink
helper compatibility; the narrow runner composes a stricter attested execution
profile explicitly. See the [strategy loader contract](https://github.com/ohlryn/ohlryn/blob/main/docs/strategy-loader.md).

## Configuring a backtest

A config states the whole run -- account, costs, instruments, calendar,
strategies -- and where its own inputs live, so nothing has to be restated on
the command line. The optional CLI arguments only move locations and name the
run:

```bash
ohlryn backtest \
  --config path/to/config.jsonc \
  --data path/to/candles \
  --workspace path/to/strategies \
  --output path/to/output \
  --run-id my-run \
  --created-at 2026-01-02T00:00:00Z
```

`--data` and `--workspace` override the locations the config declares; the rest
of the run cannot be overridden, because changing it would make the config
describe something other than what ran. A config that declares a field this
runtime does not read is refused rather than run, so a setting that would have
been silently ignored fails instead.

The configuration guide starts with a runnable defaults-first shape and explains
what omitted options become. When those defaults stop being enough, use
[advanced settings](https://github.com/ohlryn/ohlryn/blob/main/docs/guide/advanced.md) to find the control you need and the
[field reference](https://github.com/ohlryn/ohlryn/blob/main/docs/backtest-config-reference.md) for its exact accepted
values. Neither is a checklist for the first run.

A finished run prints its terminal summary. `--no-report` suppresses that summary;
bare `--report` opens the local interactive browser viewer. Several candle documents
after one `--config` (or repeated `--config`) run as one shared account.
Reopen with `ohlryn report <artifact> --open --data <original-data-root>`.
Named metric sets remain available through `ohlryn report <artifact> --definition <name>`;
the old backtest `--report <name>` syntax has been removed.

The published artifact is the canonical v1 layout: `manifest.json` plus indexed
raw Parquet datasets under `data/`. `ohlryn report` queries a published artifact
for any registered metric set later:

```bash
ohlryn report --list
ohlryn report runs/<run-id> --definition generic-summary
```

Each metric answers with its own availability, so a number a run cannot support
is named rather than reported as zero. See
[report metric meanings](https://github.com/ohlryn/ohlryn/blob/main/docs/report-metrics.md) for the summary grid,
drawdowns, Calmar, costs, compounding, and the registered metric sets.

Candles live in local tabular files under `data.dir` -- feather for a crypto
venue, parquet for an equity one -- one instrument and one timeframe per file.
The run's own values decide the path, and an instrument id is spelled for a
filesystem with `/` and `:` each becoming `_`:

```
<data.dir>/<exchange>/EXAMPLE_USDT-1h.feather                    # spot
<data.dir>/<exchange>/futures/EXAMPLE_USDT_USDT-1h-futures.feather  # perpetual
<data.dir>/stocks/<exchange>/1d/AAPL.parquet                     # equity
```

See the [backtest engine contract](https://github.com/ohlryn/ohlryn/blob/main/docs/backtest-engine.md) for the non-price
series a strategy may read beside them, and for what an absent file means.

The three strategy callbacks receive and return pandas DataFrames, so a strategy
can use vectorized `rolling`, `shift`, and column operations while adding boolean
`enter_long` / `exit_long` signal columns. For each analyzed parameter set, the
engine owns one shallow Copy-on-Write working frame and passes it through
indicators, entry, and exit in order. A callback may mutate and return that frame;
a defensive `dataframe.copy()` is unnecessary. Each callback receives the
instrument's whole executed timeline, so a signal must be a function of its own
row rather than of how many rows the callback was handed, and a signal can fill
only at the next candle open. See
[writing a strategy](https://github.com/ohlryn/ohlryn/blob/main/docs/guide/writing-a-strategy.md) for the complete callback
contract.

Strategy sources are loaded from a canonical non-symlink `strategies` tree of
ordinary source modules and regular packages; namespace packages, symlinked
sources, and non-source local loaders fail before callbacks or artifacts.

## Project policies

- [Contributing](https://github.com/ohlryn/ohlryn/blob/main/CONTRIBUTING.md) and [contributor agreement](https://github.com/ohlryn/ohlryn/blob/main/CLA.md)
- [Reporting security issues](https://github.com/ohlryn/ohlryn/blob/main/SECURITY.md) and [code of conduct](https://github.com/ohlryn/ohlryn/blob/main/CODE_OF_CONDUCT.md)
- [Third-party notices](https://github.com/ohlryn/ohlryn/blob/main/NOTICE), [changelog](https://github.com/ohlryn/ohlryn/blob/main/CHANGELOG.md), and [release policy](https://github.com/ohlryn/ohlryn/blob/main/docs/releasing.md)

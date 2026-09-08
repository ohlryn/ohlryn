# Ohlryn

Research-to-live trading framework for external strategies.

Ohlryn is the clean extraction target for the trading engine currently being
separated from `vector-backtester`. This repository starts private while the
engine boundary, examples, documentation, and monitoring client are scrubbed for
public release.

## Install

Ohlryn requires Python 3.12 or newer.

Ohlryn is not on a package index yet, so it installs from a checkout.

```bash
pip install .               # from a clone of this repository
ohlryn doctor               # names every input a run reads, and what is missing
```

`doctor` opens what a run opens rather than only importing the package, so an
installation it calls `ok` is one the next command can actually run on. Given a
config it also answers for the run:

```bash
ohlryn doctor --config examples/guide-walkthrough/config.jsonc
```

It resolves the config, loads every strategy, holds each to the capability
manifest, and names the candle file each instrument resolves to -- then stops
without executing anything. Nearly everything a run refuses, it refuses before
the first candle, so there is no reason to walk six months of them to find out.

## First backtest

Run the committed example as-is:

```bash
ohlryn backtest --config examples/engine-backtest/config.jsonc
```

No path overrides or strategy parameters are needed. The config points to its
own candles and strategy workspace, and the run prints its summary and publishes
an artifact. Start with the [configuration guide](docs/guide/configuration.md)
when creating your own run and [reading results](docs/guide/reading-results.md)
when the first one finishes.

## Scope

- Python core package and CLI
- External strategy interface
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
- Rust strategy acceleration remains in `vector-backtester` as a private extension

## Development Status

Pre-alpha. The executable backtest runs one or more external strategies over one
or more instruments and timeframes, with same-currency cross or isolated margin;
long or short entries; strategy parameters injected from the
configuration, per instrument where declared, and swapped mid-run where a
referenced walk-forward parameter schedule declares intervals for them; and a
local OHLCV input in JSON, feather, or parquet, alongside optional point-in-time
open-interest and taker-volume series where the configuration declares them. It
executes every public trading-calendar profile by filtering candles into the
declared session at load time. The public config can represent cash margin, but
the current event-driven engine refuses it before execution. The published
artifact carries the cost ledger and the forced closes the run produced,
alongside its trades and equity.

An event-driven engine runs alongside that path. It walks the union timeline of
every instrument's candles and resolves, per candle in a fixed order, funding
accrual, liquidation, stop losses, entries, position adjustments, exit signals,
grid levels and take profits, so an account-wide effect is decided before any
instrument creates or increases exposure. It places repeated entry-to-exit
cycles, ranks candidates across instruments, and settles a shared account across
several strategies at once. Fill and liquidation prices come from the published
resolvers, and capital and positions from the account ledger.

`ohlryn backtest` runs the event-driven engine. The older path is still present
and still reachable as a library call, but nothing ships pointing at it: it
completes exactly one entry-to-exit cycle per strategy and instrument, which the
engine does not, and it is on its way out. `## Scope` above states the intended
range, and neither path should be read as having reached it.

## Acquiring candles

`ohlryn download` obtains public Binance candles into the same layout a run
reads, so nothing converts in between:

```bash
pip install 'ohlryn[download]'
ohlryn download --pair BTC/USDT:USDT --timeframe 1h 4h --start 2024-01-01 --data ./data
```

The pair states its market — `BTC/USDT` is spot, `BTC/USDT:USDT` is a
USD-margined future. Only public endpoints are used and no API key is read or
accepted. Bulk archives are verified against their published checksum, only
closed candles are stored, and a source that did not answer is reported rather
than left to look like a quiet market: the command exits 1 when it wrote a file
that is incomplete. See the
[market data acquisition contract](docs/market-data-acquisition.md).

The network client is an optional extra, so a default install still has no
dependency that can open a socket.

## Live exchange access

`ohlryn.live` reads and writes a real exchange account — balances, positions,
orders, fills, funding, and the websocket streams that report them. Binance
USDⓈ-M futures is implemented.

```bash
pip install 'ohlryn[live]'
```

Credentials are passed in as values. This package never reads an environment
variable, never resolves an account profile, and never learns which account it
is trading; a deployment resolves its own secrets and injects the results. That
is also why nothing here can leak a credential into a run artifact.

What an exchange charged is kept apart from what a backtest modeled:
`ObservedCostEvent` is a venue's ledger fact, signed so that positive means
paid, and it carries no account identifier and no raw payload.

The connector owns transport; the canonical `LiveExecutionCoordinator` owns
order identity, cumulative fills, fail-closed cancellation and restart recovery.
Both are library seams: a host that composes its own process injects them
itself. See the [live exchange contract](docs/live-exchange.md) and
[live execution lifecycle](docs/live-execution.md).

## Trading live

`ohlryn live` is the process around those seams, so nothing else has to be
written to run one. It reads a config, binds an account profile's environment
references to secret values, loads external strategies and adapters, owns
startup, the tick, shutdown and restart recovery, and keeps durable state
without bringing a database.

```bash
uv sync --extra live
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

The default run **cannot** place an order: without an order-enabling config, an
order-enabling command and an accepted release lock, the venue capability it
holds has no order-writing method at all. Start at
[Trading live](docs/guide/live-trading.md).

## Monitoring live bots

The read-only React monitor can observe several isolated live bot runtimes from
one dashboard. Each bot keeps its own observation server URL and monitor-only
access token; exchange credentials never enter the browser. For the Vector-like
local `web_ui` flow, including explicit browser-origin access and an SSH tunnel
that does not expose bot ports, see the
[monitor runbook](apps/monitor/README.md#monitor-remote-bots-like-vector-web-ui).

## Trading calendar runtime

The public runtime resolves five canonical, versioned profiles:
`always_open`, `us_rth`, `nyse_rth`, `cme_globex`, and `off_us_rth`. It evaluates
order-eligible instants, finds DST-aware next openings, and filters candle
intervals by half-open session overlap. See the
[trading calendar contract](docs/trading-calendar.md) for exact metadata,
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
profile explicitly. See the [strategy loader contract](docs/strategy-loader.md).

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
[advanced settings](docs/guide/advanced.md) to find the control you need and the
[field reference](docs/backtest-config-reference.md) for its exact accepted
values. Neither is a checklist for the first run.

A finished run prints a metric set — `generic-summary` by default, another with
`--report <name>`, none with `--no-report`.

The published artifact is the canonical v1 layout: `manifest.json` plus indexed
raw JSONL datasets under `data/`. `ohlryn report` queries a published artifact
for any registered metric set later:

```bash
ohlryn report --list
ohlryn report runs/<run-id> --definition generic-summary
```

Each metric answers with its own availability, so a number a run cannot support
is named rather than reported as zero. See
[report metric meanings](docs/report-metrics.md) for the summary grid,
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

See the [backtest engine contract](docs/backtest-engine.md) for the non-price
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
[writing a strategy](docs/guide/writing-a-strategy.md) for the complete callback
contract.

Strategy sources are loaded from a canonical non-symlink `strategies` tree of
ordinary source modules and regular packages; namespace packages, symlinked
sources, and non-source local loaders fail before callbacks or artifacts.

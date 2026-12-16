---
title: "Test on market data"
section: "Research"
open_sections: 2
---

# 2. Backtest the strategy

Use the prices from [Get market data](market-data.md) to run a strategy and
inspect its trades and results.

## Choose the strategy and settings

Open `examples/trading-workflow/bot.jsonc`. It uses the supplied
`MomentumStrategy`: buy when the close is above its moving average, and exit
when it is no longer above it. The example uses a 20-bar average, initial
simulation capital of 10,000 USDT, and a stake of 100 USDT per entry.
These values demonstrate the configuration; choose your own capital and sizing.

The strategy code is in
`examples/live-walkthrough/workspace/strategies/momentum.py`.
To use your own strategy, change its workspace and class in the same bot file.
See [Writing a strategy](writing-a-strategy.md) and
[Configuration](configuration.md) as needed. Review commission, slippage and
funding assumptions before interpreting a result; the starter models commission
and leaves slippage and funding disabled.

## Run and read the result

```bash
ohlryn doctor --config examples/trading-workflow/bot.jsonc
ohlryn backtest --config examples/trading-workflow/bot.jsonc --output reports/runs --run-id first-backtest
ohlryn report reports/runs/first-backtest
```

`doctor` checks the config, strategy and data paths. The backtest then saves its
manifest and records under `reports/runs/first-backtest`. Read profit/loss,
drawdown, trade count, costs and individual trades. [Reading results](reading-results.md)
explains each measure and why some values may be unavailable.

To run only part of an ensemble, pass its strategy IDs after `--strategy`:

```bash
ohlryn backtest --config configs/ensemble.json --strategy demo-trend grid
```

Without `--strategy`, all strategies in the config run. Selected strategies
keep their declared order, capital weights, risk settings and schedules; the
command does not rescale a strategy to 100% of the account. Unknown IDs fail
before a run artifact is written.

In an interactive terminal, the CLI shows a progress bar with elapsed and
remaining time while the backtest runs. The built-in Python engine reports
data preparation and simulation progress. External backends show run and
publication stages without a simulation percentage. Redirected output has no
progress display.

For an `ohlryn.toml` project with `[paths].root`, omit `--output` to publish
candle backtest artifacts under `<root>/runs`. An explicit `--output` still
wins. Without a project storage root, the default remains `./runs` in the
current working directory. The [project path layout](project-layout.md#project-paths)
describes the separate strategy source and market-data paths.

## Run faster with a Rust port

A strategy can also run as a Rust port of the same Python class, usually several
times faster, which matters most for parameter searches and walk-forward
analysis. The Python strategy stays the reference: the port must produce the
same trades as the Python strategy on the same data. A project created by
`ohlryn init` already holds Rust ports of its demo strategies in
`crates/strategies` and builds them into the `rust` engine when it is installed:

```bash
uv sync
uv run ohlryn backtest --engine rust --config configs/crossover-spot.json --no-report
```

This needs a Rust toolchain. After you edit a Rust strategy, or move the
project's Ohlryn pin, `uv run` rebuilds the port before the run; a provider
that was not rebuilt refuses to run rather than run the old code or an old
engine. A run the port cannot honour, such as an account leverage
limit, is refused instead of approximated. [Rust providers](../rust-providers.md)
describe how to port a strategy and what the `rust` engine supports.

Keep the result you reviewed. If you change the strategy or settings, run another
backtest with a new `--run-id`; do not overwrite the earlier result.
Parameter search and [further validation](research-to-live.md) are optional tools
to investigate a strategy more deeply.

**Next:** [Connect your account and run](account-and-trading.md) with the same strategy.

## Several configs and a local browser report

```bash
ohlryn backtest --config configs/breakout.json configs/pullback.json --engine python --report
ohlryn backtest --config configs/breakout.json --config configs/pullback.json --report
ohlryn report /absolute/path/to/runs/run-id --open --data /original/candle/root
ohlryn report /absolute/path/to/runs/run-id --open --no-browser
```

Several **complete candle documents** compose one shared account and one artifact.
Their strategy entries keep file/entry order, IDs, weights, parameters and calendars.
Weights are not normalized: two `capital_weight: 1.0` entries remain `1.0`.
Different file defaults for costs or data exchange become strategy overrides;
explicit strategy overrides take precedence. Account, data window, execution,
mark/liquidation policy and resolved workspace must agree. Duplicate IDs, invalid
inputs and conflicts identify the source file/field before publication. Allocation
backtests still accept exactly one config.

Each document resolves its project workspace and relative schedule references,
including adjacent `.schedule.json`, before composition. Schedule receipts remain
in the manifest. `--strategy` selects across the complete merged ID set without
reordering or rescaling. `--data`, `--workspace` and `--output` remain global
location overrides; conflicting project data/output roots require an explicit
override. Data location comes from the machine/project root, not `data.dir` in JSON.

Bare `--report` starts a token-scoped `127.0.0.1` viewer **after publication**.
The full default `backtest-report` still prints its summary, statistical checks,
annual/instrument/strategy tables and monthly grid. `--renderer` and `--plain`
keep their existing meaning; `--no-report` suppresses only that terminal result,
including when combined with `--report`. The server stays alive until Ctrl-C.
Headless Linux skips the browser opener and prints the local URL. Opener/server
failure preserves the completed artifact and prints an absolute reopen command.
For allocation, `--report` also publishes to `./runs` if no `--output` was supplied.
The old backtest `--report DEFINITION` syntax is removed; use
`ohlryn report <artifact> --definition <name>` for metric JSON.

The viewer ships with Ohlryn and reads the canonical equity, trades, orders and
costs. It offers asset/strategy selection, equity/drawdown, monthly/yearly and
other period returns, trade inspection, linked price charts and JSON export.
Selected trade PnL is **net**. Filters show a **closed-trade net PnL contribution**
curve: account initial cash plus selected completed trade results, booked at each
final exit. Partial exits and costs remain in the final net result; their original
cash timing and intratrade MTM marks are not reconstructed. ROI, CAGR and MDD refer
to this contribution path, not an independently sized strategy backtest. Open
trades or missing net results/exit times make the contribution unavailable with a
reason. Selecting all pairs/strategies returns the original account report.

Annual R maps to canonical gross `annualized_r_multiple`; trade R retains the
original whole-account risk score even under filters. Average trade return is
gross PnL / original entry account equity; trade PnL % is net on that same equity.
Yearly drawdowns come from calendar equity marks, while counts/wins use the final
exit year and net results. They do not borrow the entry-year gross annual table.
Selected total costs are gross minus net trade PnL; commission/funding breakdowns
remain unavailable when the ledger has no per-trade attribution.
Price charts read only declared run inputs under the supplied data root, including
warm-up and informative frames, and require the canonical input fingerprint to
match using that producer's contract. Native runs record optional `price_inputs`
for resampled and auxiliary inputs. If an older artifact lacks the
declaration needed to reproduce its fingerprint, rerun the backtest to produce
a verifiable chart.
Reopening without `--data` retains result analysis and reports why price
charts are unavailable. Missing or changed inputs also state the reason.
New Python/native runs save the strategy's actual analyzed chart columns and
runtime `charts` declarations, including scheduled parameters. Main/subplot line
and scatter series have independent toggles; missing values remain gaps. Reopening
these snapshots needs no strategy workspace.

For historical native runs without snapshots, opt in with
`ohlryn report <artifact> --open --data <root> --workspace <original-strategies>`.
This requires the original provider archive in the uv cache, matching strategy
sources, Git SDK history, and the Rust/maturin build tools. The viewer verifies the
original implementation/source and all input receipts before calculating analysis
columns in an isolated temporary bridge. It never replays trades. Changed or
unverifiable sources/inputs show an unavailable reason; legacy Python runs lacking
helper-version receipts also remain unavailable. The original artifact/data are
read-only. Per-trade cost attribution and missing account marks remain unavailable
where not persisted. A blank cell means the value is unavailable.


Chart paging retains at most two candle pages. The report verifies original inputs
and connects analyzed indicators once per cached chart, then selects each page
through its timestamp index. The viewer reuses chart/series/marker objects across
pages and caches UTC/KST formatters, including during continuous panning while
requests are pending. Empty subplot panes retain their declared indexes when
indicators are toggled. No price or indicator values are resampled for this
optimization.

Automatic drawdown charts keep at most 2,000 points, preserving endpoints, asset
extremes and the worst five episodes' exact peaks/troughs/recoveries with their
original high-water marks. Default markers show the worst three episodes; **View**
focuses one and **Full range** restores the complete period. Raw resolution keeps
every observation. Timezone changes affect display only.

The UI source is in `apps/report`. To rebuild the packaged assets, run `npm ci --prefix apps/report` and `npm run build --prefix apps/report`.

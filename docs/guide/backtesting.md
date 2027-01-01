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

Only interactive terminals show progress, elapsed time and ETA. Python reports data preparation and simulation progress. External backends show only execution and saving.

For an `ohlryn.toml` project with `[paths].root`, omit `--output` to publish
candle backtest artifacts under `<root>/runs`. An explicit `--output` still
wins. Without a project storage root, the default remains `./runs` in the
current working directory. The [project path layout](project-layout.md#project-paths)
describes the separate strategy source and market-data paths.

## Run faster with a Rust port

For this step, install Ohlryn from a Git revision or an editable checkout before running `ohlryn init`. The PyPI wheel initializes the Python demo and skips Rust setup. With the source install, the generated project builds the demo strategy in `crates/strategies` for the `rust` engine. On identical data its trades must match the Python strategy.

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
final exit.

Partial exits and costs remain in the final net result; their original
cash timing and intratrade MTM marks are not reconstructed. ROI, CAGR and MDD refer
to this contribution path, not an independently sized strategy backtest. Open
trades or missing net results/exit times make the contribution unavailable with a
reason. Selecting all pairs/strategies returns the original account report.

| Report | Basis |
| --- | --- |
| Annual R | Gross `annualized_r_multiple`. Filtered trades retain the original account risk basis |
| Average trade return / trade PnL % | Gross / net PnL respectively, divided by original account equity at entry |
| Annual drawdown | Calendar-year account equity |
| Trade count and win rate | Final exit year and net outcome |
| Selected costs | Gross minus net. Missing trade attribution leaves fee and funding splits unavailable with a reason |

**Price chart unavailable** — Check `--data` and original files. Input fingerprints include warmup and informative bars. Rerun older native artifacts missing required `price_inputs` declarations.

New Python and native runs save indicators with scheduled parameters and `charts` settings. Reopen without the strategy workspace and toggle lines and scatter plots individually. Missing values leave gaps.

For historical native runs without snapshots, opt in with
`ohlryn report <artifact> --open --data <root> --workspace <original-strategies>`.
This requires the original provider archive in the uv cache, matching strategy
sources, Git SDK history, and the Rust/maturin build tools. The viewer verifies the
original implementation/source and all input receipts before calculating analysis
columns in an isolated temporary bridge.

It never replays trades. Changed or
unverifiable sources/inputs show an unavailable reason; legacy Python runs lacking
helper-version receipts also remain unavailable. The original artifact/data are
read-only. Per-trade cost attribution and missing account marks remain unavailable
where not persisted. A blank cell means the value is unavailable.


Charts keep up to two pages of candles at the original price and indicator resolution. Toggling indicators preserves panel order.

Automatic drawdown charts keep at most 2,000 points, preserving endpoints, asset
extremes and the worst five episodes' exact peaks/troughs/recoveries with their
original high-water marks. Default markers show the worst three episodes; **View**
focuses one and **Full range** restores the complete period. Raw resolution keeps
every observation. Timezone changes affect display only.

The UI source is in `apps/report`. To rebuild the packaged assets, run `npm ci --prefix apps/report` and `npm run build --prefix apps/report`.

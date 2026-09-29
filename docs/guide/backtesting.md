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
ohlryn backtest --config configs/ensemble.json --strategy redacted_cc879578b623a5ff sample-ladder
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

Keep the result you reviewed. If you change the strategy or settings, run another
backtest with a new `--run-id`; do not overwrite the earlier result.
Parameter search and [further validation](research-to-live.md) are optional tools
to investigate a strategy more deeply.

**Next:** [Connect your account and run](account-and-trading.md) with the same strategy.

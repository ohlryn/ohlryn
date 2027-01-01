# Ohlryn strategy project

- `strategies/my_strategy.py` contains a short Python strategy you can edit.
- `configs/my-strategy.jsonc` selects the strategy and market and sets the trading costs.
- `ohlryn.toml` sets the project paths.
- `data/`, the crossover strategy and configs, `deploy.toml`, and `env/` contain the
  synthetic deployment example for local verification. The legacy filename
  `configs/crossover-spot.json` runs a long-only strategy on synthetic USDT-settled
  perpetual futures.

## Run on real market data

From this directory, download three months of public candles and run the strategy.
No exchange account or API key is required.

```sh
ohlryn download --config configs/my-strategy.jsonc --start 2024-01-01 --end 2024-04-01 --data ./data
ohlryn backtest --config configs/my-strategy.jsonc --data ./data --report
```

`--report` opens the results in your browser. If the browser doesn't open, visit
the printed report URL while the command is running. Press Ctrl+C to close the
report server. The run is saved under `runs/`. To view it again, copy the
`Reopen report` command printed by the backtest.

## Try your own strategy

Edit the entry and exit rules in `strategies/my_strategy.py`. Start with these
three lines in `configs/my-strategy.jsonc`.

- `class_name` is the Python class to run.
- `instruments` is the list of markets to test.
- `timeframe` sets the candle length, such as `1h` for one hour.

Run the download command again if you change the market or candle length.

Use the [strategy guide](https://docs.ohlryn.dev/guide/writing-a-strategy/) to
save a revised backtest and carry it into paper trading.

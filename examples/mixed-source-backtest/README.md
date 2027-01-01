# Mixed-source backtest example

These files are **synthetic fixtures**, not Binance, Bybit, or US market history.
They demonstrate one shared USDT account with a daily US stock IBS strategy and
an hourly crypto perpetual strategy. The stock strategy reads `stocks/us/1d`;
the crypto strategy inherits the run's `binance` or `bybit` source. Both configs
declare USD→USDT at a constant `1.0` explicitly. No exchange order or currency
wallet is created.

From the repository root:

```sh
uv run ohlryn doctor --config examples/mixed-source-backtest/binance-us.jsonc --data examples/mixed-source-backtest/data
uv run ohlryn backtest --config examples/mixed-source-backtest/binance-us.jsonc --data examples/mixed-source-backtest/data --output runs --run-id binance-us
uv run ohlryn doctor --config examples/mixed-source-backtest/bybit-us.jsonc --data examples/mixed-source-backtest/data
uv run ohlryn backtest --config examples/mixed-source-backtest/bybit-us.jsonc --data examples/mixed-source-backtest/data --output runs --run-id bybit-us
```

Both runs close two winning trades. In the `By pair, after costs` and
`By strategy, after costs` tables, `Total` shows net PnL of `+2.6` and PF shows
`no loss`. Run the printed `Open report` command to inspect either saved run.

```sh
uv run ohlryn report runs/binance-us --open --data examples/mixed-source-backtest/data
```

The daily stock source labels each NYSE session with its UTC date. The engine
uses the actual session open for executable candles and publishes its close at
the actual session close, including early closes and daylight saving changes.
An IBS signal computed from a day's close is eligible at the next session open.
The crypto strategy keeps advancing on weekends. A closed stock market retains
its last known mark and cannot fill a new stock order.
When a daily range reveals that a resting stop or target fired, its market exit
is booked at the next eligible open. The daily series cannot locate an
intraday execution time or price.

To use time-varying FX, replace the account's `fx_conversion` with:

```json
{"model":"external_series","rates":[{"from_currency":"USD","to_currency":"USDT","series":"fx/usd-usdt","max_age_seconds":86400}]}
```

Place `fx/usd-usdt.csv` under the selected `--data` directory with exactly
`observed_at,available_at,rate` columns. `available_at` is the first instant
the rate may be used; a missing or stale rate stops the run. Rates are directed
and no inverse route is inferred. The detailed artifact keeps original and
account amounts, applied rates, and publication times. Overall return and
Trade MDD come from the account-currency equity path.

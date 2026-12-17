---
title: "Connect an account"
section: "Live operations"
purpose: "Live orders can lose money. Check the reviewed configuration and order permissions before connecting."
---

# 3. Connect your account and run

Continue with the same `examples/trading-workflow/bot.jsonc` used in
[Backtest the strategy](backtesting.md). Keep the strategy and data requirements
that produced the result you reviewed.

## Connect the account

[Supported venues](../live-exchange.md) include Binance USDⓈ-M (default), Bybit V5 futures and KIS US stocks (limit orders only).

For Bybit, set `venue.exchange` to `bybit` and name the key environment variables in `venue.credentials`. `data.exchange` only selects the data source.

To continue with the Binance example, set
`BINANCE_API_KEY` and `BINANCE_SECRET_KEY` in the environment where the bot will
run. They must belong to the account you intend to use. The config stores their
variable names, not the secret values.

Review the account margin, leverage ceiling, strategy `stake_amount` and
`capital_weight`. Live uses the actual account balance; `initial_cash` only
sets the simulation's starting capital. The starter leaves orders disabled.

Add the reviewed backtest path to the strategy entry in `strategies`:

```json
{"live": {"verified_run": "../../reports/runs/first-backtest"}}
```

Enter the reviewed run’s path relative to the bot file.

## Check the account and start trading

With `runtime.orders` still set to `disabled`, run:

```bash
ohlryn live doctor --config examples/trading-workflow/bot.jsonc
ohlryn live run --config examples/trading-workflow/bot.jsonc --rounds 1
```

`doctor` checks configuration without opening a connection. The short run
connects to the account without placing orders. Check its output and errors.

When ready to trade, change `runtime.orders` to `enabled`. To receive Telegram
or other notifications from startup, add the [notification settings](monitoring-and-notifications.md)
to this same bot file before starting. Repeat the check and initialize safety
for this new runtime:

```bash
ohlryn live doctor --config examples/trading-workflow/bot.jsonc
ohlryn live safety re-arm --config examples/trading-workflow/bot.jsonc --incident-id uninitialized
ohlryn live run --config examples/trading-workflow/bot.jsonc
```

The last command can place real orders. The checked strategy settings must
match `verified_run`; a change requires another backtest. For an existing safety
incident, inspect its status and use that incident's ID instead of `uninitialized`.
Use Ctrl+C to stop the process and confirm it exited before restarting with
the same runtime folder. Stopping the process does not automatically close positions.

See [Live execution](live-trading.md) for margin, sizing, safety controls, recovery and testnet rehearsal.

**Next:** [Monitor and receive notifications](monitoring-and-notifications.md).

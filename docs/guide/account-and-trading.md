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

Built-in live trading supports **Binance USDⓈ-M and Bybit V5 futures**, and
**KIS for US stocks** (limit orders only; see the
[live exchange contract](../live-exchange.md) for what that connector does
and does not carry). The starter selects Binance. For a Bybit account, set
`venue.exchange` to `bybit` and point `venue.credentials` at environment
variables holding your Bybit keys. Changing only `data.exchange` does not
change the live exchange.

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

Paths are relative to the bot file. This path therefore points at the result
from the previous chapter. A different run ID needs the corresponding path.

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

[Live execution details](live-trading.md) cover safety controls, recovery,
supported exchanges and optional testnet rehearsal. They also explain the
settings that require separate review, including account margin and capital.

**Next:** [Monitor and receive notifications](monitoring-and-notifications.md).

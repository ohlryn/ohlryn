---
hide:
  - footer
---

# 4. Monitor and receive notifications

Watch the bot from [Connect your account and run](account-and-trading.md) on the
monitor, and receive events through Telegram or another notification provider.
Both use the same bot and runtime records.

## Open the monitor

In another terminal at the repository root, start the read-only observation
server. Its runtime path must match the bot's `runtime.directory`:

```bash
export OHLRYN_MONITOR_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
python -m ohlryn.server --runtime momentum-btc=examples/trading-workflow/runtime --host 127.0.0.1 --port 8010 --auth-token-env OHLRYN_MONITOR_TOKEN --allow-origin http://127.0.0.1:5173
```

In a third terminal, start the monitor UI. This requires Node.js and npm:

```bash
cd apps/monitor
npm install
npm run dev -- --host 127.0.0.1 --port 5173
```

Open `http://127.0.0.1:5173` and add a connection using server URL
`http://127.0.0.1:8010` and the value of `OHLRYN_MONITOR_TOKEN`. Use a monitor
token here, not exchange keys. To inspect the generated value in the server
terminal, run `printenv OHLRYN_MONITOR_TOKEN` before starting the server.

Check process/connection status, orders and fills, open positions, profit/loss
and errors. Missing or stale records should be investigated before trusting a
number. The monitor is read-only. For a remote bot, use the SSH tunnel setup in
the [monitor runbook](https://github.com/ohlryn/ohlryn/blob/main/apps/monitor/README.md).

## Connect Telegram

In the same bot file, add this `notifier` inside the existing `runtime` object:

```json
{
  "notifier": {
    "type": "telegram",
    "token_env": "TELEGRAM_TOKEN",
    "chat_id_env": "TELEGRAM_CHAT_ID",
    "server_name_env": "SERVER_NAME"
  }
}
```

Set `TELEGRAM_TOKEN` to your bot token, `TELEGRAM_CHAT_ID` to the destination
chat and `SERVER_NAME` to a recognizable bot/server label in the bot process's
environment. Then start the bot. If it is already running, stop it cleanly and
restart with the same runtime directory to load the settings.

Telegram reports startup/shutdown, errors, accepted limit orders, entries,
additional fills, partial reductions and final exits. Confirm an actual message
arrives. `live doctor` only reports the provider; it does not test delivery.
If token/chat values are missing, the provider only logs. Delivery can be lost
or duplicated, so keep the monitor and saved records available as well.

An error alert carries the logged line and, when an exception caused it, one
`Cause: <ExceptionType>: <message>` line; the traceback stays in the log. A
refused order names the strategy, instrument, side, quantity, tag, logical risk
and the venue's own refusal code and message, for example `SubmitOrder
PUMP/USDT:USDT BUY 1234 MARKET tag=stop_loss risk=decrease (…) was refused:
DefinitiveOrderRejection (binance code -2019): Margin is insufficient.` When the
same refusal (strategy, instrument, side, tag and code) repeats, only the first
is sent, then a count every 15 minutes while it continues; every refusal is
still logged.

Two account states are sent when they appear and when they change, not on
every audit:

- **Venue orders this run does not own.** At startup, when there are any, and
  whenever a later read lists a different set: each order's instrument, type
  (conditional or plain), side, quantity and price. The run never touches
  them, so a stop left by an earlier engine can fire on the venue and close a
  position the ledger still holds. Exposure-increasing orders on those
  instruments are held for the rest of the run.
- **Ledger and venue disagree.** When an instrument's (ledger, venue) quantity
  pair first disagrees or changes, and once more when they agree again. A gap
  explained by a fill seconds earlier is not sent. Neither side is corrected;
  exposure-increasing orders on that instrument wait, while orders that reduce
  what the ledger holds are still sent.

A fill message's costs: the fee is the venue's own figure, read from its fill
history a few seconds after the fill; a message sent before it arrives says so
and a follow-up carries the fee once confirmed. Slippage compares the fill with
the order's own price, or, for a market order, with the price the order was
decided at -- the quote or closed candle the strategy was looking at. No extra
venue call is made for it.

## Use another notification channel

Supply a notifier plugin for the channel you use. Set
`runtime.plugins.notifier` to its `module:factory`, and remove `runtime.notifier`
when selecting that plugin. The factory is called with one keyword,
`runtime_directory`, and must accept it. The plugin supplies
`notify(level, message)` and `drain(timeout)`; event-specific notifications can also use the event integration.
`level` is `"info"`, `"warning"` (the account-state alerts above) or `"error"`,
and `message` is plain text.
[Live execution details](live-trading.md) describe provider selection and delivery.
Telegram is built in; other channels need a provider implementation.

For deeper operational checks, see [canary observation](mainnet-canary.md).
When you want to change the strategy, return to [backtesting](backtesting.md).
Ready to run this bot unattended on a server? See [Deploying a bot](deploying.md).

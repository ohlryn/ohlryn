---
title: "Prepare for live trading"
section: "Live operations"
purpose: "Run the example without keys or orders, then choose a market and a trading mode."
---

# Prepare for live trading

Ohlryn does not provide investment advice. Live orders can cause real financial
losses. Use Ohlryn at your own risk. The software is provided without warranty
under the [license](https://github.com/ohlryn/ohlryn/blob/main/LICENSE).

1. Run the [offline example](#run-the-offline-example) without an account.
2. [Check your connection](account-and-trading.md) with orders disabled.
3. Try [paper trading](paper-trading.md) before reviewing [live order permissions](live-safety.md).

## Find a task

- [Bot and exchange settings](live-configuration.md) — Choose the account, settlement currency, credentials and source of historical candles.
- [Strategy and order settings](live-orders.md) — Check which order policy applies, how entries are sized and which callbacks run live.
- [Stops, targets and shared accounts](live-protection.md) — Choose where to place protective orders and check which positions the bot manages.
- [Paper trading](paper-trading.md){#paper-trading} — Follow exchange prices and inspect simulated fills, fees and funding in a separate ledger.
- [Order permissions and safety controls](live-safety.md){#runtime-safety-control} — Check permissions before enabling orders. Learn when entries stop and how to resume safely.
- [Restart, recovery and logs](live-recovery.md){#state-shutdown-and-restart} — Locate the trade ledger, recover a stopped bot and follow its logs and alerts.
- [Trading costs and verification](live-costs.md) — Compare fees and funding against the exchange ledger and check what a verified run covers.

When orders are disabled or verification fails, the bot cannot write orders.

## Engine and strategy responsibilities

Reuse the `IStrategy` you backtested. If a [callback is unsupported live](live-orders.md#supported-callbacks), preflight names it and refuses to start.

| Stage | What Ohlryn does |
| --- | --- |
| Startup | Check config, credentials, strategy and order permissions, connect to the venue and restore the checkpoint |
| Signals | Refresh candles and run indicators and signals through the last closed candle |
| Orders | Read each strategy’s position from its fill ledger and submit the last closed candle’s signal with a reproducible order ID |
| Shutdown | Release resources in reverse order |

## Install Ohlryn

Use the same PyPI installation as [Install Ohlryn and create a project](installation.md).
The `live` extra includes the exchange connectors. If you followed that guide,
you already have them.

```bash
uv tool install --python 3.13 'ohlryn[live]'
```

The offline example below needs the repository's `examples/live-walkthrough/` files.
Run it from the checkout with `ohlryn` available on your PATH.

## Run the offline example

The example runs a demo exchange and an `IStrategy` in the same process, entirely offline.
Use the placeholder values below. The demo connector reads the variables but never signs
a request.

### Check the configuration

```bash
export OHLRYN_DEMO_API_KEY=demo-key
export OHLRYN_DEMO_SECRET_KEY=demo-secret

ohlryn live doctor --config examples/live-walkthrough/bot.jsonc
```

```
Ohlryn <version>
config: examples/live-walkthrough/bot.jsonc
venue: demo futures one-way
  credential api_key_env: $OHLRYN_DEMO_API_KEY resolved
  credential secret_key_env: $OHLRYN_DEMO_SECRET_KEY resolved
  connector demo_venue:make_connector -> demo
  no testnet requested: this run reaches the venue's own default endpoint
  no order stream: fills are polled for, one read per open order on the coordinator's timer
  no price stream: every price a strategy asks for is fetched
account: cross margin, at most 1x
runtime: examples/live-walkthrough/runtime
  no periodic tick: candle closes, lead windows, order deadlines and retries are timers
  account audit every 1s (observation only)
  checkpoint portable file repository
  events portable JSONL event log
  news the log only; this config names no notifier
strategy 'demo-momentum' -> MomentumStrategy
  driven from examples/live-walkthrough/bot.jsonc
  instruments BTC/USDT:USDT
  candles 1h, 200 bars of history, closed-candle-only
  sizes at 1x, which the strategy declares as custom_leverage and the venue is set to when orders are enabled
  capital weight 1x of the account
  calendar always_open
  decides on closed candles only
  stop loss local, take profit local, entry target venue
  effective primary orders follow the strategy OrderSpec (existing driver default)
  driver runs calculate_indicators, calculate_entry_trend, calculate_exit_trend, bot_start, bot_end, confirm_trade_entry, custom_stake_amount, custom_exit, custom_stop_loss, custom_take_profit, after_close_position, adjust_trade_position, long_entry_target, short_entry_target, grid_entries, rank_candidates, portfolio_request, portfolio_weights, portfolio_rebalance_due, get_entry_order, get_exit_order, get_adjust_order
  driver refuses nothing it is asked
strategy 'demo-momentum': no verified run named; cannot open orders
orders: disabled
  closed because config states runtime.orders 'disabled'
  closed because no strategy was held against the run that verified it
status: ok
```

`live doctor` assembles the bot and stops before trading. Check the report for
unknown fields, missing environment variables, plugins that fail to load, unsupported
strategy callbacks and verification results from an incompatible engine.

### Run one round

With `--rounds 1`, the bot evaluates the latest closed candle, completes other tasks due
at that time and stops without waiting for another close.

```bash
ohlryn live run --config examples/live-walkthrough/bot.jsonc --rounds 1
```

### Read the result

Check the last line of the report.

```
stopped after 3 tasks: 0 submitted, 0 cancelled, 1 suppressed, 0 refused, 0 over a stated limit
```

**0 submitted, 1 suppressed** means the strategy requested one order and the bot sent none.
The three tasks were the candle decision, the initial order book check and the account read
for monitoring. The diagnostic output shows the order the bot would have sent.

```
orders are disabled: not sending primary BUY BTC/USDT:USDT 1 @ market (client id oh1_
```

The example shows only the `oh1_` prefix. The rest of the ID depends on the strategy,
instrument, decision and closed candle. After a restart, the bot can recognize an order
for the same decision and avoid submitting it twice.

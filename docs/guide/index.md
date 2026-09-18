# Guide

**Get market data → backtest your strategy → run it on your account → monitor
and receive notifications.** Follow these four chapters in order. They use the
same `examples/trading-workflow/bot.jsonc` throughout.

| Chapter | What you do |
|---|---|
| [1. Get market data](market-data.md) | Choose a market and download the prices to test |
| [2. Backtest the strategy](backtesting.md) | Run a strategy on those prices and inspect trades, profit/loss and costs |
| [3. Connect your account and run](account-and-trading.md) | Link the same strategy to your account, set capital and enable trading |
| [4. Monitor and receive notifications](monitoring-and-notifications.md) | Watch status and results, and connect Telegram or another provider |

New installation? Follow [Install and first run](installation.md) first.
The main example uses Binance BTC futures and hourly candles. The first chapter
gets market data; the following chapters carry the config, reviewed result and
runtime forward. You can configure notifications before starting the live bot.

## Look up details when needed

- [Configuration](configuration.md), [Writing a strategy](writing-a-strategy.md),
  [Data preparation](data.md) and [Reading results](reading-results.md) explain
  the fields and calculations in more detail.
- [Live execution details](live-trading.md) cover account settings, safety and
  restart recovery. The [operator console runbook](https://github.com/ohlryn/ohlryn/blob/main/apps/console/README.md)
  also covers remote connections. [Deploying a bot](deploying.md) puts one on a server.
- [Parameter schedules](parameter-schedule.md), [search and further validation](research-to-live.md)
  and [canary observation](mainnet-canary.md) are optional extensions.
- [Troubleshooting](troubleshooting.md) and [advanced settings](advanced.md)
  help when you need to investigate an error or change the defaults.

The detailed backtest chapters also include an offline teaching example in
`examples/guide-walkthrough`: 180 daily candles, two instruments and two
strategies. Use it to inspect calculations without downloading market data.
Exact field rules and supported behavior are in the [reference documents](../index.md).

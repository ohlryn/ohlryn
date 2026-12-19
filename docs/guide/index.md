---
title: "User guide"
section: "Get started"
---

# User guide {#guide}

Run the **bundled example** without downloading prices or connecting an account.

## Try the example

1. [Install and run](installation.md) · Run two strategies on synthetic data.
2. [Read the results](reading-results.md) · Check the costs of the first of five trades.
3. [Find the example data file](data.md) · Locate the daily candles used in the first trade.

[Explore the design](../design.md) · How strategies share one account

## Research on market data

[Download prices](market-data.md) → [Run a backtest](backtesting.md) → [Write a strategy](writing-a-strategy.md)

The market example uses `examples/trading-workflow/bot.jsonc`. Its settings differ from the synthetic example.

## Prepare for live operation

Live orders can cause financial loss. Review [supported behavior](live-trading.md) and [account checks](account-and-trading.md) first. See [monitoring and alerts](monitoring-and-notifications.md) for an operating bot.

- [Bot and exchange settings](live-configuration.md) · [Strategy and order settings](live-orders.md) · [Stops, targets and shared accounts](live-protection.md)
- [Paper trading](paper-trading.md) · [Order permissions and safety controls](live-safety.md) · [Restart, recovery and logs](live-recovery.md)
- [Trading costs and verification](live-costs.md)

[Configuration fields](../backtest-config-reference.md) · [Troubleshooting](troubleshooting.md)

## Look up details when needed

- [Run configuration](configuration.md) · [Prepare data](data.md) · [Advanced settings](advanced.md)
- [Operator console runbook](https://github.com/ohlryn/ohlryn/blob/main/apps/console/README.md) · [Deploy a bot](deploying.md) · [Observe a mainnet canary](mainnet-canary.md)
- [Parameter schedules](parameter-schedule.md) · [Search and further validation](research-to-live.md) · [Reference documents](../index.md)

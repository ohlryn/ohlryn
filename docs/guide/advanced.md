---
title: "Advanced settings"
section: "Research"
purpose: "Look up a specific account limit or strategy override."
---

# Advanced settings — when defaults are not enough

Use this chapter when you need an account limit, a different strategy setting,
or a different calculation policy. The defaults are enough for the first
example. Choose the control below that matches your need, then check its exact
type, range, and support in the [field reference](../backtest-config-reference.md).

## Add only the control you need

| What you need | Setting | Read next |
|---|---|---|
| Cap strategy leverage for the whole account | `account.margin.max_leverage` | [Account and margin fields](../backtest-config-reference.md) |
| Refuse short fills for the whole account | `account.margin.short_enabled: false` | [Account and margin fields](../backtest-config-reference.md) |
| Count quantities in the venue's contract units | `instruments[].multiplier` | [Instrument fields](../backtest-config-reference.md) |
| Change a strategy class's default | `strategies[].strategy_params` | [Writing a strategy](writing-a-strategy.md) |
| Change a parameter for one instrument | `strategies[].pair_params` | [Strategy payload fields](../backtest-config-reference.md) |
| Give strategies different shares of capital | `strategies[].capital_weight` | [Strategy payload fields](../backtest-config-reference.md) |
| Change parameters on specified dates | `strategies[].parameter_schedule` | [Parameter schedules](parameter-schedule.md) |
| Limit dates or change input folders | `data.start`, `data.end`, `--data`, `workspace.path` | [Data and workspace fields](../backtest-config-reference.md) |

If none applies, keep the defaults in [Set up a backtest](configuration.md).

## `mark_policy` — what price an open position is valued at

This setting affects both the equity curve and liquidation checks.
Equity includes the value of open positions. If it falls below the required
maintenance margin, liquidation follows.

| Value | Price used |
|---|---|
| `position_worst` | The candle's **low** for longs and **high** for shorts |
| `underlying_netting` | Offset positions in the same underlying asset, then value the net direction. Cross only |

A candle does not reveal the order of price movements inside it.
`position_worst` assumes the worst point was reached. This reduces the risk of
making a strategy look safer than it was when reviewing it for deployment.

`underlying_netting` changes the calculation for **hedges**. For example, a
spot long and perpetual short in the same asset offset one another. Valuing
both separately at their worst can invent a loss and liquidate a delta-neutral
position. Netting avoids that.

For a **single instrument**, both policies give the same result.
For exact rules, read [Mark and liquidation policy](../risk-kernel.md).

## `execution_policy` — what comes first inside a candle

The current public value is `candle_event_order_v1`. It uses this order:

```
funding → liquidation → stop_loss → entry → position_adjustment → exit → grid → ranking_entry → take_profit
```

If one candle hits both prices, `candle_event_order_v1` checks **liquidation first**. The candle cannot tell you which price came first, and a stop may fill late in a fast market.

## `liquidation_policy` — the maintenance margin rate

Write the maintenance margin rate as a bare decimal fraction in `[0, 1)`,
for example `"liquidation_policy": 0.005`:

- `cash` requires `0`, since a cash account does not liquidate.
- `cross` and `isolated` require a value strictly greater than `0` and less than `1`.

Check what a breach means for your account. **Cross** shares collateral across
positions: a breach closes every position, sets equity to zero, and stops the
run. **Isolated** checks positions separately: only the breached position
closes, and the rest of the account continues.

## Accounting basis — gross and net

Fees can turn a profit into a loss. Check the metric ID before comparing reports.

| Metric ID | Profit and loss |
| --- | --- |
| `trade-quality` | After costs, `net_pnl` |
| Starts with `gross-` | Before costs, `gross_pnl` |

## Slippage is not paid twice

Slippage is already included in the execution price used to calculate position
PnL. The `costs` dataset records it so you can report it. **Do not deduct that
amount from cash again.** Commission and funding are the costs that move cash.

---

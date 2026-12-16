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

Liquidation is checked before the stop loss. A long's stop usually sits above
its liquidation price, but a candle may cross both. Ohlryn uses the more
conservative order for three reasons:

- **The path inside the candle is unknown.** Assuming the stop filled first
  would choose the most favorable path through a bad candle.
- **A stop does not guarantee a fill.** In a fast move, it may fill beyond its
  trigger or lose the race to the exchange's liquidation engine.
- **The default should not overstate performance.** Treating a candle that
  reaches the liquidation price as liquidated helps avoid an optimistic
  deployment decision.

Another valid model could fill the stop first when the candle opens above it,
and use liquidation first only when the opening price gaps through it.
That model is not part of `candle_event_order_v1`. Adding it would require a
new versioned identifier so old runs keep their original meaning.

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

Choose a report by the question you want to answer. `trade-quality` uses
`net_pnl`, profit after costs. Definitions with a `gross-` prefix use `gross_pnl`,
profit before costs.

Fees can turn a profitable trade into a loss. Both views are useful, but they
answer different questions. Check the definition ID: choosing the wrong basis
can produce different numbers without an error.

## Slippage is not paid twice

Slippage is already included in the execution price used to calculate position
PnL. The `costs` dataset records it so you can report it. **Do not deduct that
amount from cash again.** Commission and funding are the costs that move cash.

---

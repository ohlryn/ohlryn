# Advanced settings — when defaults are not enough

You do not need this chapter to follow the guide and run something. The example
defaults are enough. Come here when the run needs a constraint, an override, or
a different policy.

The permitted values and numeric rules themselves are owned by the contracts.
This chapter tells you **which control answers which need** and why policy
choices change the result. Use the
[field reference](../backtest-config-reference.md) for exact types, ranges, and
runtime support.

## Add only the control you need

| When the default is not enough | Add | Read next |
|---|---|---|
| Cap strategy leverage at the account boundary | `account.margin.max_leverage` | [Account and margin fields](../backtest-config-reference.md) |
| Refuse short fills at the account boundary | `account.margin.short_enabled: false` | [Account and margin fields](../backtest-config-reference.md) |
| Count quantity in venue contract units instead of base units | `instruments[].multiplier` | [Instrument fields](../backtest-config-reference.md) |
| Change a strategy class default | `strategies[].strategy_params` | [Writing a strategy](writing-a-strategy.md) |
| Override a parameter for one instrument | `strategies[].pair_params` | [Strategy payload fields](../backtest-config-reference.md) |
| Give strategies different shares of account capital | `strategies[].capital_weight` | [Strategy payload fields](../backtest-config-reference.md) |
| Change parameters during the run | `strategies[].parameter_schedule` | [Parameter schedules](parameter-schedule.md) |
| Restrict the data window or move input locations | `data.start`, `data.end`, `data.dir`, `workspace.path` | [Data and workspace fields](../backtest-config-reference.md) |

If none of these needs applies, leave the fields out and keep the defaults from
[What a config states](configuration.md).

## `mark_policy` — what price an open position is valued at

It moves the equity curve and the liquidation judgement **at the same time**,
because what an open position is worth is the account's equity, and equity
falling under the maintenance margin is a liquidation.

| Value | How it marks |
|---|---|
| `position_worst` | Longs at the candle **low**, shorts at the **high** |
| `underlying_netting` | Nets positions in the same underlying, then marks by that direction (cross only) |

`position_worst` is conservative because **the path inside a candle is
unknown**. A candle does not say in what order price moved between open and
close, so the assumption is that it passed through the worst point. Biasing the
error against the strategy is the correct default for a result that gates a
deployment.

`underlying_netting` relaxes that **for hedges only**. A spot long and a
perpetual short on the same underlying offset each other, so marking both at
their worst invents a loss that does not exist and liquidates a delta-neutral
position. Netting prevents that.

**With a single instrument the two values give identical results**, because
netting a position against itself is the conservative mark. So on a
single-instrument run nothing moves whichever you pick.

The exact rules are in "Mark and Liquidation Risk Kernel" in
[docs/index.md](../index.md).

## `execution_policy` — what comes first inside a candle

The only public identifier today is `candle_event_order_v1`. Its order is

```
funding → liquidation → stop_loss → entry → position_adjustment → exit → grid → ranking_entry → take_profit
```

**Liquidation before the stop** looks wrong at first. A long's stop usually sits
above its liquidation price, so on a real path the stop would trigger first.
Three reasons it is still resolved first.

- **The path inside a candle is unknown.** When one candle's low breaches both,
  assuming the stop filled first is the most optimistic reconstruction of the
  worst candle.
- **Stops have no fill guarantee; liquidation engines do not wait.** In a crash
  or a wick a stop market order fills far through its trigger, or loses the race
  entirely. An exchange liquidation engine acts unconditionally on the mark.
- **Bias the error against the strategy.** Treating any candle that touched the
  liquidation price as liquidated understates rather than overstates
  performance, which is the right default for a result that gates real
  deployment.

A path-aware variant — fill the stop first when the candle opens above it, and
keep liquidation-first only for gap-through opens — is a recognised sound model.
It is deliberately not part of `candle_event_order_v1`. If adopted it ships as a
**new versioned identifier** rather than as a change to this one: if the same
name came to mean a different order, every past run's attestation would become a
lie.

## `liquidation_policy` — the maintenance margin rate

`maintenance_margin_rate` is a decimal fraction in `[0, 1)`, and each margin
policy permits a different range.

- `cash` requires `0` — a cash account does not liquidate. This execution path
  refuses cash accounts anyway.
- `cross` and `isolated` require strictly greater than `0` and less than `1`.

**A breach means different things under cross and isolated.** Cross shares
collateral, so one position's equity supports another; on a breach **every
position closes, equity goes to zero and the run stops.** Isolated evaluates
each position on its own, so only the breached one closes and the rest of the
account carries on.

## Accounting basis — gross and net

A report definition's name states what it scores on. `trade-quality` uses net of
costs (`net_pnl`); the `gross-` prefixed definitions use `gross_pnl`.

**Neither is a correction of the other.** "Did the position make money" and "did
it make money after costs" are different questions, and they diverge on any
trade where fees flip the outcome. An engine that answered only one would be
making a call that belongs to the caller, so both exist.

If the basis were not in the name, **picking the wrong one would produce
different numbers with no error**. That is why it is in the definition ID.

## Slippage is not paid twice

The `costs` dataset carries slippage entries, but **that amount must not be
deducted from cash again.** Slippage is already in the execution price, and
position PnL is computed from that price. The slippage in `costs` is there to
report how much was paid.

What actually moves cash is commission and funding.

---

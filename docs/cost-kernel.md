---
title: "Cost accounting"
section: "Engine behavior"
purpose: "Trace the fees and funding charges applied to a position."
---

# Cost accounting kernel

The cost ledger records proportional commission, slippage and funding once per execution.

`ohlryn.backtest.calculate_fill_cost` resolves proportional commission and
slippage without depending on an engine or storage adapter. Long open/add and
short close/reduce actions buy; long close/reduce and short open/add actions
sell.

With `impact = abs(reference_price) * slippage_rate`, buys execute at
`reference_price + impact` and sells at `reference_price - impact`. Execution
notional is always `abs(execution_price) * quantity * multiplier`. Commission
is that absolute notional times the signed commission rate, so a negative rate
remains a rebate. Slippage is recorded separately as the non-negative absolute
price difference times quantity and multiplier. Disabled components contribute
zero, and no result is rounded. The adverse `execution_price` is the sole
economic owner of slippage: position PnL uses that price, while a slippage
`CostEvent` reports the same impact and must never be debited a second time.

`ohlryn.backtest.calculate_funding_cost` accepts positive absolute notional.
For a positive funding rate, a long receives a positive cost (pays) and a short
receives a negative cost (is credited); a negative rate reverses those signs.
The caller supplies the observed settlement rate explicitly; zero means no
settlement in that interval. Whether funding is enabled is an engine policy and
is not represented as a fallback rate inside this pure calculation.

`CostLedger.record` accepts a `CostEvent` with a timezone-aware UTC timestamp, unique nonempty application ID, finite amount and exactly one component.

| Component | Amount | Cash effect |
| --- | --- | --- |
| `commission`, `funding` | Signed | `cash_delta = -(commission_total + funding_total)` |
| `slippage` | Nonnegative | Already reflected in the fill price |

Recording validates type, component and uniqueness before storing a detached copy in constant time. Snapshots revalidate copies, sort by ID and compute component totals and `total_cost`. Nonfinite sums can raise `SpecValidationError` without changing the ledger.

The engine applies proportional costs (`cost.model`) to market entries and exits. Funding follows observed settlements.

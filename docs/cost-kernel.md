---
title: "Cost accounting"
section: "Engine behavior"
purpose: "Trace the fees and funding charges applied to a position."
---

# Cost accounting kernel

Proportional commission and slippage, funding, and the ledger that records them without double-charging execution.

`ohlryn.backtest.calculate_fill_cost` resolves proportional commission and
slippage without depending on an engine or storage adapter. Long open/add and
short close/reduce actions buy; long close/reduce and short open/add actions
sell. With `impact = abs(reference_price) * slippage_rate`, buys execute at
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

Each `CostEvent` has an aware UTC timestamp, a non-empty application ID, one of
the exact `commission`, `slippage`, or `funding` components, and a finite amount.
Commission and funding remain signed; slippage must be non-negative.
`CostLedger.record` validates and detaches an exact `CostEvent`, accepts an
application ID only once, and performs no sorting or aggregate calculation, so
recording is constant-time. Type, component, and duplicate failures occur before
mutation. The result-only immutable snapshot revalidates fresh event copies,
orders them by application ID, keeps component totals separate, and exposes
their sum as `total_cost` for economic reporting. Mutating an event from an old
snapshot cannot affect the ledger or a later snapshot. Its `cash_delta` is
`-(commission_total + funding_total)`;
slippage is deliberately excluded because execution prices already realize it.
Snapshot aggregation is deterministic and may raise `SpecValidationError` if a
mixed numeric sum is not finite; such a failure does not alter recorded events.
The pure kernel remains engine-agnostic. The event-driven engine now owns
market entry/exit application timing and therefore supports `cost.model` only
for its narrow proportional-fill path. Funding settlement is driven separately
by the observed series.

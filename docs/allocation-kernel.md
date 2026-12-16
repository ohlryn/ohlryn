---
title: "Weights to quantities"
section: "Engine behavior"
purpose: "Convert an account snapshot and target weights to integer order quantities."
---

# Read-only allocation kernel

`ohlryn.allocation` separates portfolio allocation from the candle-oriented
`ohlryn.strategy.IStrategy` contract. It accepts target weights from arbitrary
strategy code, validates them, and turns a read-only account snapshot into
integer order intents. The kernel cannot submit an order.

## Strategy and completed-period context

The complete strategy contract is
`IAllocationStrategy.compute_weights(context)`. It is structural: an ordinary
Python class can implement the method without inheriting a framework base class
or declaring a scorer, recipe, or DSL.

```python
from decimal import Decimal

from ohlryn.allocation import AllocationContext, compute_allocation_signal


class BalancedRotation:
    def compute_weights(self, context: AllocationContext):
        return {"ALPHA": Decimal("0.6"), "BETA": Decimal("0.4")}


signal = compute_allocation_signal(
    strategy=BalancedRotation(),
    price_data=price_frames,
    as_of=request_time,
)
```

The signal boundary converts `as_of` to UTC and requires every price frame to
contain the latest completed business month-end. A partial current month may be
present and is reported as `data_cutoff`, but the context given to the strategy
never exposes later rows than the completed `signal_date`. Missing, incomplete,
or stale completed-period data raises `AllocationValidationError`; it does not
fall back to an older decision.

Target symbols must have a stable non-whitespace form. Target weights are
converted to `Decimal`, must be finite and non-negative, and must sum to one
within `0.000001`. Validation happens before account planning.

## Pure planning policy

`build_dry_run_plan` consumes only values: validated target weights, an
`AccountSnapshot`, current prices, an allowed universe, and two percentages.

- `capital_utilization_pct` is the percentage of account NAV used to compute
  target notionals. `99` means 99% of NAV, with each quantity rounded down to a
  whole share.
- `rebalance_tolerance_pct` is an absolute percentage-point band around each
  target's utilized weight. `2` means 2%p, not a 2% relative error. The no-trade
  result applies only when the current and target symbol sets are also equal.
- A rebalance emits all sell intents before buy intents, then sorts symbols, so
  the same inputs always return the same target quantities, order tuple, and
  residual USD estimate.

The planner returns `BLOCKED` with ordered reasons and no intents for a bad NAV,
an invalid policy or target, a missing price, an unmanaged holding, an existing
open order, or a short/fractional holding quantity. It supports long-only,
unlevered, whole-share planning.

## Deterministic evidence, not execution

Every result carries a SHA-256 `intent_hash` over a versioned canonical payload:
the account fingerprint and snapshot, policy, universe, targets, prices, and
target quantities. Mapping and set insertion order do not affect it. The hash is
review evidence for identical inputs; it is not an execution idempotency key and
does not authorize a write.

Walking time is not this kernel's job either. A backtest that rebalances a
portfolio across sessions carries state, pays costs and can end a run, so it
lives in [the allocation backtest loop](allocation-backtest.md) and consumes the
same `compute_weights(context)` contract from outside.

KIS transport, credentials, account reads, live runner wiring, order submission,
order state machines, reconciliation, and partial fills are outside this kernel.
An application may adapt those concerns later, but they do not belong in the
public allocation strategy or planner contract.

## Running one against a live account

`ohlryn live allocation-dry-run --config <document>` is the application that
fills the outside of this kernel: it reads a KIS account, runs the strategy the
document names over daily candles, and prints the whole-share orders a rebalance
would ask for. **It submits nothing**, and the order path is closed by what can
be *named* rather than by what refuses at runtime — the run holds a
`KisAllocationClient`, which declares the four venue calls a plan needs, and the
reader it builds holds the narrower `KisAccountReadClient`. `create_order` is
not in scope in either, so adding a submission is a type error rather than a
review question.

```jsonc
{
  "account": {
    "credentials": {
      "app_key_env": "KIS_APP_KEY",
      "app_secret_env": "KIS_APP_SECRET",
      "account_no_env": "KIS_ACCOUNT_NO"
    },
    // Recorded once from a run you trust, and compared before anything is read.
    "expected_account_fingerprint": "…64 hex characters…",
    "state_directory": "~/.ohlryn/allocation",
    "testnet": false
  },
  "strategy": {
    "workspace": "./workspace",
    "name": "BalancedRotation",
    "universe": ["SPY", "QQQ", "IEF"],
    "lookback_days": 730
  },
  "plan": {
    "capital_utilization_pct": 95,
    "rebalance_tolerance_pct": 1
  }
}
```

Credentials are named, never written: the document states environment variable
*names* and the run resolves them. `testnet` picks KIS's paper gateway, and it
is how a document is rehearsed before it is pointed at a funded account.

`expected_account_fingerprint` is required. Without it a run cannot tell which
account it reached, and a plan built against the wrong one looks entirely
reasonable — right shapes, plausible numbers. It is compared in constant time
**before the venue is contacted at all**: the fingerprint is a digest of the
account number the run was constructed with, so checking it costs nothing, while
opening the connection mints an OAuth token and persists it.

`state_directory` holds two things, both under the account's own fingerprint: a
non-blocking `flock` that refuses a second run for that account, and the venue
token cache. The lock is taken before the connection is opened rather than
before the account is read — otherwise two runs each mint a token and write the
same cache file before either discovers the other.

### Submitting one

`ohlryn live allocation-submit --config <document> --confirm <intent hash>`
plans exactly as the dry-run does and then places the orders that plan asked
for. Two things make it safe to be a separate command rather than a flag.

**The confirmation is the plan's own hash.** `intent_hash` digests the account
fingerprint, the cash, the holdings and the policy the plan was built from, so a
hash that still matches is the account not having moved since you read it. A
mismatch refuses before anything is sent, and tells you both hashes. That is how
a human says "that plan, not whatever this run computes now".

**`plan.limit_offset_pct` is required, and only here.** It says how far an order
reaches past the planned reference price for a fill — buys up, sells down. A
limit at exactly the reference is the price the plan was *marked* at, and
submitting there leaves a rebalance resting more often than it fills. How much
execution cost to accept is a policy, so the document states it rather than the
connector choosing it.

It is ranged, like the two percents the planner already validates: at least `0`
and under `5`. Saying the document must state it is not saying it may state
anything — this one sets the price of a real order. `5` typed for `0.5` fills a
whole rebalance five percent through the market, a negative one places every
order away from it so nothing fills, and at `100` a sell prices at zero.

Submission **stops at the first order that does not land**, which is the
opposite of what cancelling everything does. Cancels are independent; these are
not. Each order spends cash or frees it, and the plan's later orders were sized
against the account the earlier ones were supposed to produce, so continuing
past a failure executes part of one plan against the assumptions of another.
What already went in is named in the refusal.

**Nothing writes a record of what was sent.** The account is the ledger: the
next run reads it fresh, and the planner refuses outright when anything is
resting or unmanaged. An order that landed shows up as a holding and one that
rests shows up as a block — both from the venue rather than from a file that
could disagree with it. `ohlryn.live.execution` does keep a durable order
ledger, and it cannot be used here because it identifies every order by a client
order id, which KIS does not carry.

A plan that comes back `BLOCKED` is the kernel working. An unmanaged holding or
a resting order means the account is not in a state this planner can reason
about, and that refusal is the point rather than an obstacle to route around.

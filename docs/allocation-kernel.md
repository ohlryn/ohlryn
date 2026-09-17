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

A plan that comes back `BLOCKED` is the kernel working. An unmanaged holding or
a resting order means the account is not in a state this planner can reason
about, and that refusal is the point rather than an obstacle to route around.

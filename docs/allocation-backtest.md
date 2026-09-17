# Allocation backtest loop

`ohlryn.backtest.allocation` backtests a portfolio that rebalances on a calendar.
It is the stateful half of [the read-only allocation kernel](allocation-kernel.md):
the kernel validates one target and plans one account, while this loop walks a
price history, asks a strategy for a target on the sessions the frequency names,
fills the whole portfolio into it, and charges what that costs.

Both halves ask the same question of the same object. A strategy is an ordinary
Python class implementing `compute_weights(context)` over an
`AllocationContext`, so research and live run the same decision code; what
differs is who answers it with money.

```python
from ohlryn.backtest.allocation import (
    AllocationBacktester,
    ExecutionMode,
    RebalanceFrequency,
)

run = AllocationBacktester(
    strategy=BalancedRotation(),
    price_data=price_frames,
    initial_capital=10_000.0,
    commission_rate=0.003,
    slippage_rate=0.001,
    frequency=RebalanceFrequency.MONTHLY,
    execution_mode=ExecutionMode.NEXT_OPEN,
    portfolio_stop_loss=0.15,
).run()

for record in run.rebalances:
    print(record.signal_as_of, record.execution_at, dict(record.target_weights))
```

`price_data` maps a symbol to a frame with a `date` column, a `close` column, and
optionally `open` and `low`. A frame without `open` or `low` is read as if both
equalled its close. The run walks every session any symbol was observed on, and
a session instant comes from the [trading calendar](trading-calendar.md) --
NYSE by default, and `calendar_id` selects another.

## Which sessions a run rebalances on

The first session is always a rebalance: initial capital has to be put to work
before any period has completed. After that:

- **`RebalanceFrequency.MONTHLY`** — the last session of each month, and only if
  that session is also the last session the calendar has for the month. A month
  whose tail is missing from the data produces no decision rather than a
  decision made on a partial month.
- **`RebalanceFrequency.WEEKLY` and `BIWEEKLY`** — the last session of each ISO
  week, or of each pair of ISO weeks, within the calendar year. The turn of a
  year always starts a new group.
- **`RebalanceFrequency.DAILY`** — every session.
- **`rebalance_dates`** — an explicit list that replaces the frequency entirely.
  A date that is not a session snaps forward to the next one, because a
  portfolio asking to rebalance on the first of a month means the start of that
  month; only a date past the end of the data falls back to the last session.
- **`start_date`** — filters the sessions the run walks without shortening the
  history a target is computed from, so a momentum signal keeps its lead-in data
  on the very first session it decides.

## When a decision becomes a fill

A target is computed from rows up to and including its own session, and never
from a later one. Each rebalance records both instants: `signal_as_of` is the
close of the session that decided it, and `execution_at` is when it was filled.

`ExecutionMode.CLOSE` fills at the close of the deciding session, which assumes
the decision is made near the bell. `ExecutionMode.NEXT_OPEN` fills at the
following session's open, so the overnight gap is paid for rather than assumed
away, and the decision is always made with less information than the fill. A
pending fill is carried across exactly one session; it is not re-decided at the
open.

## A stop loss is declared, not smuggled

`portfolio_stop_loss` is a drawdown fraction measured from the run's equity high
water mark: at least `0`, which disables it, and below `1`. A threshold outside
that band is refused at construction rather than accepted and never reached --
`nan` and a negative threshold never compare true, and one at or above `1` asks
for a drawdown the bankruptcy check would already have ended the run on. Each
reads as protection at the call site and behaves as no stop loss at all. When the mark-to-close drawdown reaches it, the
loop rebalances immediately -- through the same execution mode as any other
rebalance -- and tells the strategy why, by setting `forced_defense` on the
context to `ForcedDefense.PORTFOLIO_STOP_LOSS`. The strategy does not search
`params` for a private key, and the rebalance record carries the same value, so
a defensive trade is distinguishable from a scheduled one after the fact.

The threshold is an argument of the loop rather than a strategy parameter
because the loop is what acts on it. A strategy with no defensive target may
ignore the field; it is not asked to discover the threshold that set it.

The state latches: once defense is forced it is not forced again until the next
scheduled rebalance clears it. Without that, every session of a drawdown would
be a full turnover.

A session that both stops out and is a scheduled rebalancing session does both,
in that order. Under `CLOSE` that books two fills. Under `NEXT_OPEN` neither is
filled that session, so the scheduled target replaces the defensive one that is
still waiting, and that decision leaves no trace in the history. The same
scheduled branch clears the latch, so the stop loss fires again on the next
session and is filled on the one after: what is lost is roughly two sessions of
exposure rather than the stop loss itself. This is inherited behaviour, stated
here because it is not what the two rules separately suggest.

`_force_defense` and the stop-loss threshold both moved out of `params`, and a
caller that has half moved is
refused rather than run: `_force_defense` present in `params` at all, or a
`portfolio_stop_loss` there that disagrees with the argument, raises at
construction. A threshold in two places stays equal only until one side is
edited. What is compared is the number, so a configuration that stores its
threshold as text and passes that same text both ways is stating one value, not
two.

## What a rebalance costs

A rebalance sells the whole book and buys the target, so a period's turnover is
charged on both sides.

- **Commission** — `commission_rate` is charged proportionally on the sale of
  the existing book and again on the purchase of the new one.
- **Slippage** — `slippage_rate` moves the fill against the run in both
  directions: buys fill above the quoted price and sells below it, so a full
  turnover pays the spread twice.
- **An unpriceable target** — a symbol a target names that has no usable price
  on the fill session is dropped rather than filled at an invented price. Its
  weight stays in cash for the period.

## What stops a run

- **A missing or non-positive price** — the run raises `AllocationPriceError`
  rather than carrying a stale price forward or marking a position it cannot
  price. This covers the closes the book is marked at, the opens or closes a
  rebalance fills and values at, and the lows a survivable session is checked
  against.
- **A symbol that has not listed yet** — a session before a symbol's first
  valid close is an absence rather than a defect, so it is skipped. A symbol
  that traded and then stopped being quoted is not covered by this and stops the
  run.
- **A book worth nothing at the session low** — if cash plus the book marked at
  the session's lows is at or below zero, the run records an equity of zero and
  ends there. It does not continue on a negative account.

## What comes out

`run()` returns an `AllocationRun`:

- **`equity_curve`** — a `date`/`equity` frame with one row per session walked,
  always marked at the close.
- **`rebalances`** — every `RebalanceRecord` in order: both instants, the target
  weights as decided, the portfolio value it was decided against, the commission
  paid, and the `forced_defense` reason when there was one.
- **`final_weights`** — what fraction of the book each holding was on the last
  session walked, empty when nothing was held.

## Outside this loop

Loading price history, building a universe, reconstructing or extending price
series, macro data providers, configuration dialects and report metrics are the
caller's. So is the strategy's policy: which assets a target names, and why,
belongs to the strategy, and this package never edits a target it is given
beyond converting it to the account's float arithmetic.

Live order submission is outside it too. A backtest fills at a price it read
from a frame; placing an order against an account is the allocation kernel's
planning contract and the live runtime beyond it.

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
  weights as decided, the portfolio value it was decided against, and the
  commission paid.
- **`final_weights`** — what fraction of the book each holding was on the last
  session walked, empty when nothing was held.

## Running one from a document

`ohlryn backtest` runs this loop too. Which engine a config reaches is read off
the document rather than asked for with a flag: a document holding an
`allocation` object runs here, and every candle config that already exists keeps
working untouched. A document holding both is refused rather than ranked.

```json
{
  "allocation": {
    "workspace": "./workspace",
    "strategy": "BalancedRotation",
    "universe": ["SPY", "QQQ", "IEF"],
    "data": {"directory": "./data/stocks"},
    "initial_capital": 10000.0,
    "commission_rate": 0.003,
    "slippage_rate": 0.001,
    "frequency": "monthly",
    "execution_mode": "close",
    "currency": "USD"
  }
}
```

`strategy` names a class in `workspace`, found by the same loader a candle
strategy comes through and measured against `IAllocationStrategy`. `universe`
must be fillable from `data.directory` (`--data` overrides it): a symbol with no
stored frame is named rather than dropped, because a run that quietly planned
over four of five instruments would report a return for a portfolio nobody asked
for. `currency` only labels the report — nothing converts.

### What it prints

The run identifies itself, and then it is drawn with **the same summary a candle
run is drawn with** — the same `CanonicalReportModel`, the same metric
definitions, the same renderer, and the same `--renderer`, `--report` and
`--no-report` options. Two runs of one strategy through two engines have to be
comparable, and they cannot be if each engine computes its own ROI.

```
strategy: BalancedRotation
universe: IEF, QQQ, SPY
rebalances: 23 (monthly, close)
equity: 9,990.00 -> 11,698.17 USD
last rebalance: 2024-05-31 -> QQQ 50.0%, SPY 50.0%
current: QQQ 50.4%, SPY 49.6%

Time Range: 2022-01-01T00:00:00.000000Z ~ 2024-06-18T00:00:00.000000Z
  ROI                  17.1% │   MDD                 -4.32%
  CAGR                 6.62% │   Underwater             27d
  Commission: -483.3 │ P&L Impact: -483.3
...
```

What an allocation run never opened, it declines rather than reporting as zero.
Trades are not applicable — a rebalance moves weights and closes no round trip,
so there is no win rate to measure; so are liquidations, for a cash portfolio
with nothing to force-close, and orders, for a loop that fills a target weight at
a session price. Commissions are present, because the engine charges them per
rebalance and comparing two frequencies is comparing exactly that.

### What it does not write

**No run artifact yet.** `--output` is answered rather than ignored: the command
says nothing is published and writes nothing. A report model is built from result
ledgers, but an artifact additionally attests them, and `RunManifest.spec` is
typed to the candle `BacktestSpec`. Widening it is a change to the artifact
contract and to every reader of it. Until then `ohlryn report` has no allocation
artifact to read, and no second format is invented in the meantime.

## Outside this loop

Loading price history, building a universe, reconstructing or extending price
series, macro data providers, configuration dialects and report metrics are the
caller's. So is every risk decision a target can express: holding cash, rotating
into a defensive universe, or refusing to be invested at all are target weights,
and the strategy decides them. The loop has no risk rule of its own beyond
refusing to trade what it cannot price. So is the strategy's policy: which assets a target names, and why,
belongs to the strategy, and this package never edits a target it is given
beyond converting it to the account's float arithmetic.

Live order submission is outside it too. A backtest fills at a price it read
from a frame; placing an order against an account is the allocation kernel's
planning contract and the live runtime beyond it.

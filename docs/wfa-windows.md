# Walk-forward windows

A walk-forward search fits parameters on one stretch of history and measures
them on the stretch that follows, then slides forward and repeats. Which
stretches those are is this contract. It names windows; it does not search,
score or select.

`WalkForwardWindowSpec` states the inputs, `generate_windows` returns the
windows, and
[`schemas/shared/v1/walk-forward-windows.schema.json`](https://ohlryn.github.io/ohlryn/schemas/shared/v1/walk-forward-windows.schema.json)
is the published document shape. The runtime carries no JSON Schema dependency,
so the same rules are enforced in code and the two must agree.

```jsonc
{
  "data_start": "2024-01-01T07:00:00Z",
  "data_end": "2026-01-01T00:00:00Z",
  "timeframe": "15m",
  "warmup_bars": 200,
  "train_days": 180,
  "test_days": 30
}
```

The observed data range is part of the document rather than something read at
planning time. A planner that consulted a clock or a candle store would name
different windows on different days from the same inputs.

## What a window is

Each window carries five moments and one derived answer.

| Field | Meaning |
| --- | --- |
| `train_start`, `train_end` | The interval parameters are fitted on |
| `test_start`, `test_end` | The interval they are measured on |
| `planned_test_end` | Where the measurement was meant to reach |
| `oos_complete` | Whether it got there |

Intervals are start-inclusive and end-exclusive, and `train_end` and
`test_start` are the same moment: the candle that closed the fit is not in the
measurement.

Windows **roll** rather than anchor — each fit sees a fixed span of recent
history, not everything since the beginning — and they step by exactly
`test_days`. That step is fixed rather than declared: it is what makes the test
intervals tile the range end to end, without overlapping and without leaving a
stretch nothing measured.

## The first window opens past the warm-up

The engine reads a strategy's `required_history_bars` setting and pulls candles
from before a run's start, so indicators are warm when the run opens. A window whose training
interval begins at the first candle has nothing to pull. That window alone would
be fitted on NaN indicators, under conditions no other window faces — and the
tool this biases is the one deciding which parameters win.

So the budget is an input, and the first window begins that far in.

The budget is counted **in bars of the run's timeframe**, the same two numbers
the engine multiplies. Stating it in days instead would let the plan reserve one
duration while the engine pulled another, and the gap would show up only as
indicators that were not ready. The count is the strategy's own: a
[search](wfa-search.md) refuses a plan whose `warmup_bars` is not the strategy's
`required_history_bars` for its timeframe, so the plan cannot reserve less than
the strategy says it needs or spend data on a number nothing else reads.

A grid searching several lookbacks at once needs the deepest of them as its
budget -- stated as the strategy's `required_history_bars`, which every candidate
shares; otherwise the long-lookback combinations start in their own NaN stretch
and lose to the short ones for a reason that is not about the market.

## Boundaries land on midnight

Data does not. An instrument's first 15-minute candle can sit at 07:00, and
boundaries measured from it are 07:00 boundaries; a parameter schedule built on
them carries a sub-day interval at every step.

The window origin is therefore rounded **up** to the next midnight — up rather
than down, because rounding down would spend part of the warm-up budget — and
whole-day train and test lengths keep every later boundary there.

## What it refuses, and what it labels

A range too short to hold the warm-up plus one whole train and test window is
refused when the spec is built.

```
walk-forward data range is too short for warmup plus one train and test window
```

Refusing is the point. A planner that dropped the warm-up to fit, or returned no
windows at all, would be answering.

A tail window cut short by the end of the data is **not** refused — it is
labelled. It carries the end it reached and the end the plan asked for, so a
short measurement never reads as a full one, and a later stage can extend to the
planned end rather than inferring a window length from a truncated one. Its
training interval is always whole; only the measurement is cut.

## What happens next

Naming windows is the first half of producing a parameter schedule. Searching a
parameter space inside each window, comparing what comes back and turning the
answer into a [parameter schedule](guide/parameter-schedule.md) is the other
half: see [Walk-forward search](wfa-search.md).

# Walk-forward search

For a CLI that writes adjacent JSON schedules and accepts installed window policies, use the
separate [`ohlryn wfa` CLI](wfa-cli-research.md).

For a runnable script that saves candidates, holdout results and a linked bot,
follow [Research to live](guide/research-to-live.md). A shared bot states the
search cadence once in the strategy's `timeframe` field.

[Windows](wfa-windows.md) say when to fit and when to measure. This says what to
try, how to compare what came back, and how the answer becomes a
[parameter schedule](guide/parameter-schedule.md) the engine consumes.

Windows run in order; the candidates inside a window run at once. A window's
result is a measurement of its own interval and depends on no other window,
while the candidates inside one are the same run repeated with different values
— and there are thousands of them.

## What may be tried

A search space names two kinds of value: `grid` is searched, `fixed` is held.

```python
ParameterSpaceSpec(grid={"fast": [5, 10, 20], "slow": [40, 80]}, fixed={"stake_amount": 4000.0})
```

A boolean parameter is a grid whose values are the two booleans. Nothing derives
one parameter from another: a value computed from another value is the
strategy's rule, and a search that computed it too would be a second place that
rule lives.

`combination_count` answers how large a space is without building it, which is
the number that says whether a search is a coffee break or an afternoon.

## What a candidate runs as

A candidate's values are written into the run's own configuration document, and
that document is read back. It is not a patched object.

This matters because the loader refuses a parameter a strategy did not declare,
or declared as not configurable. A candidate that skipped those checks would run
under a value the strategy never agreed to take, and the search would report a
winner nobody could reproduce by hand.

Four configurations are **refused** rather than searched, each because it would
produce a plausible-looking result from a comparison that does not mean what it
appears to.

**More than one strategy.** A run settles every strategy through one account,
and a finished run is read whole: the trades are every strategy's and the equity
path is the account's. Scoring a candidate against that measures what the
account did, not what the candidate did, so a second strategy's good month can
hand a window to the wrong values. Search one strategy at a time.

**A strategy that already declares a `parameter_schedule`.** A schedule resolves
per candle and wins over the values a run was configured with, so the search
would be measuring the schedule instead of the candidate.

**A window plan on a different timeframe than the strategy runs on.** The
warm-up budget is a count of bars, so a plan counting hours against a strategy
running on days reserves a twenty-fourth of what it says it does.

**A window plan whose warm-up is not the strategy's.** How much history a
strategy needs is its `required_history_bars` setting, and nowhere else. A plan
whose `warmup_bars` differs from it for the strategy's timeframe would open the
first window on less history than the strategy says it needs, or spend data on
a number nothing else reads; the refusal names the number to state.

Within a window, the training interval and the measurement never read the same
candle. The engine's data window keeps the candle at its end and a walk-forward
interval does not, so the boundary is backed off before it is handed over —
otherwise the first out-of-sample candle would be fitted on and then scored
again, which leaks in the direction that flatters the result.

## How a winner is chosen

The declared fitness, and nothing else. No candidate is excluded: where a
comparison is worth making at all is the fitness function's whole job, and what
counts as too risky to consider is a judgement about a particular strategy that
this package does not make.

A tie is settled by the candidate's own canonical form. Nothing about a tie
distinguishes the candidates holding it, so something outside the comparison
has to — and the order the search happened to reach them in depends on how the
work was scheduled.

A candidate whose score has no value is not ranked last; it is not ranked. A
standard deviation needs two observations and a ratio needs a non-zero
denominator, and having no answer is different from a bad one.

## The four comparisons

**Larger is better** in all of them. An objective expressed as a loss has to be
negated by every implementation, and one that forgets does not fail — it selects
the worst candidate in every window and the schedule that comes out looks
ordinary.

| | Reads | Asks |
| --- | --- | --- |
| `sqn` | each trade's result | how repeatable the edge per trade was |
| `sortino` | the same, counting only the dispersion that hurt | the same, forgiving upside spread |
| `cagr` | the equity path | what the account did per unit of time |
| `calmar` | the equity path and its deepest decline | the same, per unit of pain |

The two pairs measure different things and **are not comparable with each
other**. `sqn` and `sortino` never look at a calendar: a run that took its
returns over a week and one that took them over a year score the same. `cagr`
and `calmar` do not look at trades: one large winner and a hundred small ones
score the same if the path ends in the same place.

Three properties are worth stating because the numbers do not carry them.

**Trade returns are priced after costs.** Commission and slippage are inside the
result each trade is scored on. Selecting on the pre-cost figure would leave
those out of the comparison entirely — and the candidates paying the most of
both are the ones that trade most often, so the search would lean toward
frequency for a reason that is not about the market.

The denominator is the capital standing when the trade opened, walked in opening
order — the same basis the engine's `gross-running-capital-quality` metrics
report on. Where positions overlap, that capital already contains an earlier
trade's eventual result, so a strategy holding several positions at once is
scored on a slightly different question than one that trades sequentially.

**The sample scaling stops at 100 trades.** `sqn` and `sortino` scale by the
square root of the trade count, capped. Uncapped, a candidate with four times
the trades scores twice as well at an identical edge per trade. The cap is a
choice: it says a sample beyond a hundred trades does not buy more confidence.

**`calmar` divides by a single event.** The deepest drawdown in a training
interval of a few months is set by one bad stretch, so it varies widely between
intervals that were otherwise alike. Selecting on it tends to pick whichever
candidate happened not to meet one.

### Bringing your own

Pass a callable. It receives the finished run as a `FitnessObservation` and
returns a score.

Only the four names above resolve from a document, so no document can name code
the process reading it had not already imported.

Tell the witness. A search that ran with its own comparison did not use the name
its spec carries, and a record saying it did would be a false one — fingerprinted
exactly, which makes it worse rather than better.

### Running candidates in parallel

`workers` decides how many processes evaluate candidates at once; one runs them
here, which is what a small search or a debugging session wants.

Where the interpreter **spawns** workers rather than forking them — macOS and
Windows by default — each worker re-imports the module the run started from. A
session with no module to re-import cannot satisfy that, so a search started
from a REPL, a notebook, or a script piped in on stdin is refused before the
first candidate rather than left to die as a vanished process. Start it from a
script with the usual guard:

```python
if __name__ == "__main__":
    result = search(spec, config_text=..., config_root=..., workers=8)
```

A search given its own `evaluate` runs in this process whatever `workers` says.

## What comes out

A `ParameterScheduleSpec` covering every moment of the plan, and a witness
recording every candidate's score in every window.

Coverage is total on purpose. A hole in a schedule is not empty: the run falls
back to the values it was configured with, so a schedule carrying a defensive
setting would silently stop carrying it exactly where the search had least to
say. Each interval states how it got its values:

| `origin` | Meaning |
| --- | --- |
| `searched` | the window decided on these values |
| `carried` | the window decided nothing, so the previous decision continues |
| `initial` | before the first decision, carrying the first values chosen |

`carried` never reads forward. A window with no decision takes what came before
it, never what comes after.

The tail is extended to where the last window's measurement was **planned** to
reach, before anything is carried. Doing it the other way round would leave a
carried interval looking like the last window, and a reader inferring the window
length from it would infer the wrong one.

The witness is what the schedule's `provenance` fingerprints. A schedule says
which values each window chose; only the witness says what it chose them over —
whether the winner won by a margin or by a hair, and which candidates could not
be scored at all. Without it a schedule cannot be re-examined for overfitting,
because the evidence the decision rested on is gone.

## What the search says about itself

Diagnostics report the coefficient of variation of each searched parameter
across the windows that decided, the mean out-of-sample score, and how many
windows scored below zero.

A walk-forward run's output is not only a parameter table; it is also an answer
to whether the strategy is worth trusting. Values that jump from window to
window are that answer arriving in the negative.

**No verdict is attached.** Where a coefficient of variation stops being
acceptable, and how many losing windows are too many, are judgements about a
particular strategy. This package measures and you decide.

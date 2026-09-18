# Parameter schedules

Use a parameter schedule when a strategy should use different settings during
different date ranges. A walk-forward analysis produces those ranges and their
values. Ohlryn can both create and run the schedule: see
[Walk-forward windows](../wfa-windows.md) for the ranges and
[Walk-forward search](../wfa-search.md) for choosing values.

Put the intervals inside the strategy entry:

```jsonc
{
  "id": "crossover-spot",
  "class_name": "CrossoverStrategy",
  "instruments": ["DEMO/USDT"],
  "timeframe": "1d",
  "strategy_params": {"fast": 10, "slow": 40, "stake_amount": 4000.0},
  "parameter_schedule": [
    {"start": "2026-01-01T00:00:00Z", "end": "2026-04-01T00:00:00Z",
     "params": {"fast": 10, "slow": 40}},
    {"start": "2026-04-01T00:00:00Z", "end": "2026-07-01T00:00:00Z",
     "params": {"fast": 5, "slow": 20}}
  ]
}
```

Check the dates before running:

- The start is included; the end is excluded.
- Intervals must be ordered and must not overlap. Otherwise the run is refused.
- Before the first interval and in gaps, the original parameters injected for
  the run apply again.
- After the last interval ends, its values stay in use.

## The strategy decides what a schedule may do

Check the strategy's `parameter_contracts`, introduced in
[Writing a strategy](writing-a-strategy.md), before adding a scheduled key.

- A parameter marked `schedulable: false` cannot be scheduled.
- If the class declares contracts, a name missing from those contracts cannot
  be scheduled either. Both cases stop the run.

```
backtest error: strategy 'crossover-spot' in schedule window 1 schedules can_short,
which CrossoverStrategy does not declare a scheduling contract for
```

`effect` tells Ohlryn how to apply the change. `recompute-indicators` rebuilds
indicators at the interval boundary. `runtime-only` uses the new value from the
next evaluation onward.

A class without `parameter_contracts` has no such scheduling restrictions.
For that older form, `indicator_param_keys` determines the effect.

## Provenance

After running, check `schedule_fingerprints` in the manifest:

```json
"schedule_fingerprints": {"crossover-spot": "..."}
```

These fingerprints record which schedule was used. Without them, two runs
could use the same config, strategy source, and candles but different schedules,
yet appear to have the same recorded inputs.

---

# Parameter schedules

What a walk-forward analysis produces is a list of intervals — "these parameters
over this window". Ohlryn **consumes** that list, and now produces it too: see
[Walk-forward windows](../wfa-windows.md) for where the intervals come from and
[Walk-forward search](../wfa-search.md) for how their values are chosen.

The intervals are stated inline in the strategy payload.

```jsonc
{
  "id": "crossover-spot",
  "class_name": "CrossoverStrategy",
  "instrument_ids": ["DEMO/USDT"],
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

Intervals are **start-inclusive and end-exclusive**, ordered, and
non-overlapping. Overlapping or out-of-order intervals are refused. Outside any
interval — before the first one, and in a gap between two — the parameters the
run injected apply again; past the last interval's end, the last values hold.

## The strategy decides what a schedule may do

`parameter_contracts` from [Writing a strategy](writing-a-strategy.md) is what
gets used here. A schedule cannot exceed that contract.

- Scheduling a parameter declared `schedulable: false` is refused.
- **So is scheduling a name the contract does not mention at all**, on a class
  that declares contracts. A class that wrote down what a schedule may move did
  not leave the rest open.

```
backtest error: strategy 'crossover-spot' in schedule window 1 schedules can_short,
which CrossoverStrategy does not declare a scheduling contract for
```

- `effect` decides what the change costs. `recompute-indicators` rebuilds
  indicator state at the interval boundary; `runtime-only` applies the new value
  from the next evaluation onward.

A class that declares no `parameter_contracts` is not constrained here, and the
legacy `indicator_param_keys` list answers for the effect instead.

## Provenance

A run with a schedule leaves `schedule_fingerprints` in its manifest.

```json
"schedule_fingerprints": {"crossover-spot": "..."}
```

Without it, two runs with identical config, strategy source and candles could
**produce different results and be attested identically**.

---

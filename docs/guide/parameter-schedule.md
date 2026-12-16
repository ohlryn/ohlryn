---
title: "Schedule parameters"
section: "Research"
purpose: "Apply different strategy parameters to successive periods."
---

# Parameter schedules

Use a parameter schedule when a strategy should use different settings during
different date ranges. A walk-forward analysis produces those ranges and their
values. Ohlryn can both create and run the schedule: see
[Walk-forward windows](../wfa-windows.md) for the ranges and
[Walk-forward search](../wfa-search.md) for choosing values.

For a single-strategy document, put the windows in a JSON array beside it as
`<document-stem>.schedule.json` and omit `parameter_schedule` from the entry.
See the [source document](https://github.com/ohlryn/ohlryn/blob/main/examples/schedule-file-reference/source.json)
and its [adjacent schedule](https://github.com/ohlryn/ohlryn/blob/main/examples/schedule-file-reference/source.schedule.json). A replay document can name that file:

```json
{"parameter_schedule": {"file": "source.schedule.json"}}
```

The path is relative to the document directory. A document with multiple
strategies must use explicit references; an adjacent default file is refused.
An inline array cannot coexist with an adjacent default file. Missing files,
invalid JSON, invalid windows, and other object shapes stop assembly.

Inline windows remain supported:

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
- A window may include `source` (`wfa`, `prefix`, `bridge`, or
  `carry_forward`). This metadata does not affect the run or schedule
  fingerprint. Nested parameter objects and arrays keep their JSON types.

## The strategy decides what a schedule may do

Check the strategy's `Annotated` parameter declarations, introduced in
[Writing a strategy](writing-a-strategy.md), before adding a scheduled key.
`ScheduleEffect.RECOMPUTE_INDICATORS` rebuilds analyzed signals;
`ScheduleEffect.RUNTIME_ONLY` changes callback values without rebuilding them.
An ordinary unannotated attribute is configurable but cannot be scheduled when
the class declares annotated schedule parameters.

- A legacy `parameter_contracts` entry marked `schedulable: false` cannot be scheduled.
- If the class declares schedule metadata, a name missing from it cannot
  be scheduled either. Both cases stop the run.

```
backtest error: strategy 'crossover-spot' in schedule window 1 schedules can_short,
which CrossoverStrategy does not declare a scheduling contract for
```

The effect tells Ohlryn how to apply the change at an interval boundary.

A class without schedule metadata has no such scheduling restrictions.
For that older form, `indicator_param_keys` determines the effect.

## Provenance

After running, check `schedule_fingerprints` and `schedule_sources` in the manifest:

```json
{
  "schedule_fingerprints": {"crossover-spot": "..."},
  "schedule_sources": {
    "crossover-spot": {
      "source": "default_file",
      "path": "/resolved/path/source.schedule.json",
      "content_hash": "<sha256 of the resolved JSON array>"
    }
  }
}
```

These fingerprints record which schedule was used. Without them, two runs
could use the same config, strategy source, and candles but different schedules,
yet appear to have the same recorded inputs.

`source` is `inline`, `default_file`, or `file`; inline has a null path.
Identical resolved windows have the same schedule fingerprint and run result.
Python callers can use `ohlryn.config.resolve_backtest_document(path)` for
the resolved document and receipts, or `load_backtest_spec_file(path)` for a
resolved specification. A walk-forward search given `config_path=path` uses
the same resolver in preflight and refuses a schedule that would override its
candidates.

---

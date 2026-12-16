---
title: "Troubleshooting"
section: "Get started"
purpose: "Start with the step that failed and the error printed by the command."
---

# When a run is refused

Start with the error message, then find it below. Ohlryn stops when it cannot
apply a requested setting. It does not silently ignore the setting or replace
it with a default. The output blocks below are real examples.

## First: ask without running

Use `doctor --config` before a full backtest. It catches most of these problems
without processing months of candles:

```bash
ohlryn doctor --config examples/guide-walkthrough/config.jsonc
```

```
config: examples/guide-walkthrough/config.jsonc
  strategy 'crossover-spot' -> CrossoverStrategy @ 1d
    ok      DEMO/USDT  .../data/demo-venue/DEMO_USDT-1d.feather
  strategy 'crossover-perp' -> OpenInterestCrossoverStrategy @ 1d
    ok      DEMOPERP/USDT:USDT  .../data/demo-venue/futures/DEMOPERP_USDT_USDT-1d-futures.feather
  window: 2026-01-01T00:00:00+00:00 .. 2026-06-29T00:00:00+00:00
  every strategy loaded and passed the capability preflight
status: ok
```

It reads the config, loads the strategies, checks supported capabilities, and
checks that the candle files exist. It does not run the backtest or write an
artifact. Strategy imports still execute Python code, so use trusted files.

For example, a mistyped `timeframe` of `4h` gives:

```
  strategy 'crossover-spot' -> CrossoverStrategy @ 1d
    MISSING DEMO/USDT  .../data/demo-venue/DEMO_USDT-4h.feather
  refused: no candle file was found for this run, so its window cannot be read
  from the data; state data start and end, or point data dir elsewhere
status: error
```

Compare the attempted path with [Preparing data](data.md). Check the exchange
folder, instrument spelling, and timeframe.

`doctor` cannot check a series that a strategy requests inside a callback,
such as OI, taker volume, or observed funding. That request is known only when
the callback runs. See “A series file is missing” below.

## What each refusal means

### The config left something out

```
backtest error: invalid backtest config: profile requires cost_model
```

Add the missing field. `account`, `instruments`, `cost_model`,
`execution_policy`, `mark_policy`, and `liquidation_policy` are required.

### The calendar was stated for the run

```
backtest error: invalid backtest config: calendar is stated by each strategy, not by the run
```

Move `calendar` into the relevant `strategies[]` entry. If omitted there,
it defaults to `always_open`.

### Asking for something this runtime cannot do

```
backtest error: cash margin rejects max_leverage greater than 1
```

Check the named setting's supported values. A value can pass the schema and
still be unsupported by this execution path.

### Stating a field nothing reads

```
backtest error: unknown top-level field: max_open_trades
backtest error: this runtime does not read data field 'format'; remove it rather than leave it unread
```

Remove or correct the named field. An accepted but unused setting would make
you think the run applied something it did not.

### The capability preflight refused

```
backtest error: Capability 'strategy.filters' is unsupported; execution cannot continue
```

Check the callback named in the message. Ohlryn infers required features from
the callbacks you override. If a feature is not marked `supported`, it stops
before executing a callback. See [Writing a strategy](writing-a-strategy.md).

### A parameter the strategy does not declare

```
backtest error: strategy 'crossover-spot' sets fast_ma, which CrossoverStrategy does not declare
```

Check the parameter spelling and the strategy's class attributes. Unknown
names and values of the wrong type are refused, so a typo cannot silently
create an unused attribute.

### No candle file was found

```
backtest error: no candle file was found for this run, so its window cannot be read
from the data; state data start and end, or point data dir elsewhere
```

Read the attempted paths on stderr. Compare them with [Preparing data](data.md).
Usually `data.exchange`, the instrument ID spelling, or the strategy's
`timeframe` differs from the file path.

### The session filtered every candle away

```
backtest error: cannot attest instrument EXAMPLE/USDT: the run read no candles for it
```

Check whether the data dates and times overlap the configured trading session.
The selected calendar excluded every candle for this instrument.

### A series file is missing

```
backtest error: oi series for DEMOPERP/USDT:USDT 1d was asked for and this run has
no file for it: .../data/demo-venue/futures/DEMOPERP_USDT_USDT-1d-oi.feather
```

The strategy requested this file inside a callback. `doctor` cannot catch that
request in advance. Check the series paths in [Preparing data](data.md).

## Not enough capital — this is not a failure

```
2026-01-01 03:00:00+00:00: EXAMPLE/USDT [example] stake reduced to the strategy's
capital. Requested: 500.00, Placed: 10.00
```

The run continues. The order fills with a smaller size that fits the available
capital. Check `trades.initial_quantity` for the actual entry quantity rather
than assuming the requested size was filled.

The message goes to stderr and is not stored in the artifact. In a
multi-strategy run with `capital_weight`, strategy and account limits apply
separately. The message tells you which limit reduced the size.

---

# When a run is refused

If the engine cannot honour what a config states, it **refuses before running**
rather than ignoring the statement or filling in a default. Everything below is
real output.

## First: ask without running

Almost every refusal here is **decided before execution**, so there is no reason
to walk six months of candles to find out.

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

It resolves the config, loads every strategy, runs the capability preflight and
checks that each candle file is there — then **stops without executing
anything.** No artifact is written.

With the `timeframe` mistyped as `4h`:

```
  strategy 'crossover-spot' -> CrossoverStrategy @ 1d
    MISSING DEMO/USDT  .../data/demo-venue/DEMO_USDT-4h.feather
  refused: no candle file was found for this run, so its window cannot be read
  from the data; state data start and end, or point data dir elsewhere
status: error
```

**It shows the path the engine tried to open**, so you can compare it against
the assembly rules in [Preparing data](data.md) and see immediately which of the
venue, the instrument id spelling or the timeframe is off.

There is one thing `doctor` **cannot** answer for: a series a strategy reads
inside a callback (OI, taker volume, observed funding) is only known when that
callback runs. See "A series file is missing" below.

## What each refusal means

## The config left something out

```
backtest error: invalid backtest config: profile requires cost_model
```

`account`, `instruments`, `cost_model`, `execution_policy`, `mark_policy` and
`liquidation_policy` are all required.

## The calendar was stated for the run

```
backtest error: invalid backtest config: calendar is stated by each strategy, not by the run
```

`calendar` belongs on a `strategies[]` entry. Left out, it is `always_open`.

## Asking for something this runtime cannot do

```
backtest error: cash margin rejects max_leverage greater than 1
backtest error: this runtime resolves no cash-account liquidation; state cross or isolated margin
```

## Stating a field nothing reads

```
backtest error: unknown top-level field: max_open_trades
backtest error: this runtime does not read data field 'format'; remove it rather than leave it unread
```

**A refusal beats stating something and having nothing happen.** Writing a
setting that is never applied, and believing it was, is what this contract
exists to prevent.

## The capability preflight refused

```
backtest error: Capability 'strategy.filters' is unsupported; execution cannot continue
```

The capabilities a strategy needs are inferred from the callbacks it overrides,
and if the manifest does not mark one `supported` the run is refused **before a
single callback executes**. See [Writing a strategy](writing-a-strategy.md).

## A parameter the strategy does not declare

```
backtest error: strategy 'crossover-spot' sets fast_ma, which CrossoverStrategy does not declare
```

This stops a typo from quietly attaching an attribute nothing reads. A value of
the wrong type is refused the same way.

## No candle file was found

```
backtest error: no candle file was found for this run, so its window cannot be read
from the data; state data start and end, or point data dir elsewhere
```

stderr also carries the paths it tried. Compare them against the assembly rules
in [Preparing data](data.md) — usually one of `data.exchange`, the instrument id
spelling, or the strategy's `timeframe` disagrees with the directory.

## The session filtered every candle away

```
backtest error: cannot attest instrument EXAMPLE/USDT: the run read no candles for it
```

The calendar excluded all of this instrument's candles, which happens when the
data lies outside the declared session.

## A series file is missing

```
backtest error: oi series for DEMOPERP/USDT:USDT 1d was asked for and this run has
no file for it: .../data/demo-venue/futures/DEMOPERP_USDT_USDT-1d-oi.feather
```

This is decided when the strategy asks inside a callback, which makes it the one
class of refusal `doctor` cannot catch ahead of time. See the series path rules
in [Preparing data](data.md).

## Not enough capital — this is not a failure

```
2026-01-01 03:00:00+00:00: EXAMPLE/USDT [example] stake reduced to the strategy's
capital. Requested: 500.00, Placed: 10.00
```

**The run continues, and the order fills at a size cut down to the capital
available.** It is not a refusal. The message goes to stderr and leaves no trace
in the artifact, so do not assume the sizing a strategy asked for is the sizing
it got — `initial_quantity` in `trades` is what actually went in.

In a multi-strategy run using `capital_weight`, the per-strategy ceiling and the
account-wide ceiling apply separately, and the message says which one was hit.

---

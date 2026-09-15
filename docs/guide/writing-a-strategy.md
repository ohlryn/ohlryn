# Writing a strategy

A strategy is an ordinary Python file under `workspace/strategies/`. The file is
treated as trusted code and executes on import, and the class is **selected
explicitly by name** (`class_name` in the config). Nothing is inferred from a
filename or from "the first class in the file". See the
[strategy loader contract](../strategy-loader.md).

From `examples/guide-walkthrough/workspace/strategies/crossover.py`:

```python
from types import MappingProxyType

from ohlryn.strategy import IStrategy


class CrossoverStrategy(IStrategy):
    can_short = False
    custom_leverage = 1
    fast: int = 10
    slow: int = 40
    stake_amount: float = 2_000.0

    parameter_contracts = MappingProxyType({
        "fast": {"kind": "number", "schedulable": True, "effect": "recompute-indicators"},
        "slow": {"kind": "number", "schedulable": True, "effect": "recompute-indicators"},
        "stake_amount": {"kind": "number", "schedulable": True, "effect": "runtime-only"},
    })

    async def calculate_indicators(self, pair, dataframe):
        dataframe["fast_ma"] = dataframe["close"].rolling(self.fast).mean()
        dataframe["slow_ma"] = dataframe["close"].rolling(self.slow).mean()
        dataframe["above"] = dataframe["fast_ma"] > dataframe["slow_ma"]
        return dataframe

    async def calculate_entry_trend(self, pair, dataframe):
        dataframe["enter_long"] = (
            dataframe["above"] & ~dataframe["above"].shift(1, fill_value=False)
        ).astype(int)
        return dataframe

    async def calculate_exit_trend(self, pair, dataframe):
        dataframe["exit_long"] = (
            ~dataframe["above"] & dataframe["above"].shift(1, fill_value=False)
        ).astype(int)
        return dataframe

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return self.stake_amount
```

## What a callback receives, and when

The three signal callbacks run **once per analyzed parameter set** and receive
the instrument's **entire** executed timeline — not once per candle. Without a
parameter schedule that means once per run. That is what lets you use vectorised
`rolling` and `shift` directly.

The engine owns one pandas Copy-on-Write working frame for that analysis pass
and sends it through `indicators → entry → exit` in order. Add or update derived
and signal columns in place and return the same frame; a defensive
`dataframe.copy()` is unnecessary. Returning a new DataFrame remains supported.
Parameter-schedule variants get separate shallow working frames that share raw
OHLCV buffers until pandas-managed writes detach them.

The design has one cost. **A signal has to be a function of its own row, not of
how many rows the callback was handed.** Reading `dataframe.iloc[-1]` or
`len(dataframe)` is reading your own future. Causality is not enforced by hiding
rows from the callback; it is held by the comparison in
`tests/test_indicator_pipeline_causality.py`.

And **a signal on candle N fills at candle N+1's open.** A signal on the last
candle has no next open to fill at, so it does not fill.

The frame you return must **exactly preserve** the index, row count, row order,
`date` and OHLCV values. Adding columns is free.

## Using the indicator library

The crossover above computes its own averages, and for two rolling means that is
the right amount of machinery. Once a strategy wants a Wilder-smoothed ATR or a
Supertrend, writing it inline means owning the warm-up, the smoothing family and
the degenerate-bar handling yourself.

`ohlryn.indicators` owns fifty-five of them. Import the module rather than the
names, because the package root does not re-export them:

```python
import ohlryn.indicators as indicators


async def calculate_indicators(self, pair, dataframe):
    dataframe["atr"] = indicators.atr(dataframe, length=14)
    dataframe["rsi"] = indicators.rsi(dataframe, length=self.rsi_length)
    bands = indicators.bollinger_bands(dataframe, length=20, multiplier=2.0)
    dataframe["bb_upper"] = bands["upper"]
    dataframe["bb_lower"] = bands["lower"]
    return dataframe
```

Three things are worth knowing before the first call.

- **Every function takes the whole frame, not a column.** Even `sma`, which only
  reads `close`, is called as `indicators.sma(dataframe, length=20)`. The frame
  is never mutated and its index is preserved, so the result aligns on
  assignment. The [indicator reference](../indicators.md) lists which columns
  each one needs.
- **Warm-up rows are `NaN`, and that is load-bearing.** A reading is absent until
  the indicator has enough history, and it is never filled backward from a later
  row. Compare against it directly — `dataframe["rsi"] < 30` is `False` while the
  value is missing, which is what you want. Reaching for `fillna` puts a
  fabricated reading where the engine guaranteed there was none.
- **Some return a frame, not a series.** `bollinger_bands`, `macd`, `stochastic`,
  `adx`, `supertrend` and the other multi-line indicators return a
  `pandas.DataFrame` whose columns are documented per callable. Pull the columns
  you want out by name rather than concatenating the whole frame.

A returned series is named after the callable it came from, so
`dataframe.assign(rsi=indicators.rsi(dataframe))` and a plain column assignment
both work without the result colliding with `close`.

Indicators are computed once over the instrument's whole timeline, like every
other derived column, so the causality rule above applies unchanged: the library
never reads past the row it writes, and
`tests/test_indicator_pipeline_causality.py` holds that for the callbacks you
write around it.

If an indicator you need is not there, compute it inline. The library is a
convenience, not a gate — nothing in the engine requires a derived column to
have come from it.

## Parameters

A config can only set **attributes the class declares**, and the class default
is where the required type comes from. A name it does not declare, or a value of
another type, is refused — see [When a run is refused](troubleshooting.md).

## Capabilities — inferred, not declared

This is the part that surprises people first. Ohlryn works out which
capabilities a strategy needs **by looking at which callbacks it overrides**,
then holds that against the package's capability manifest. You can add to it
with `required_capabilities`, but inference is the main path.

Defining `apply_filters` — a name the contract has since dropped — for
instance requires `strategy.filters`, which is currently `unsupported`:

```
backtest error: Capability 'strategy.filters' is unsupported; execution cannot continue
```

**Defining the callback is enough, even if nothing calls it.** The definition is
the declaration. The manifest is `ohlryn/strategy/capabilities.json`, and what
each state means is owned by the [strategy contract](../strategy-contract.md).

---

# Writing a strategy

A strategy is Python code that calculates when to enter and exit a trade.
Start with `examples/guide-walkthrough/workspace/strategies/crossover.py` below.
Keep strategy files under `workspace/strategies/` and put the class name in the
config's `class_name` field.

Ohlryn selects that exact class. It does not select by filename or choose the
first class it finds. Only load code you trust: importing a Python file runs
its top-level code. See the [strategy loader contract](../strategy-loader.md).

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

A **callback** is a function Ohlryn calls on your strategy. For signal analysis,
it calls `calculate_indicators`, `calculate_entry_trend`, and
`calculate_exit_trend` in that order.

Each receives the instrument's **whole executed timeline**. The three calls
happen once per analyzed parameter set, not once per candle. Without a parameter
schedule, that is once per run. You can use pandas `rolling` and `shift` to
calculate a value for each row.

Add indicator and signal columns to the frame and return it. Ohlryn uses one
pandas Copy-on-Write working frame through indicators, entry, and exit. You do
not need a defensive `dataframe.copy()`, though returning a new DataFrame is
supported. Each parameter-schedule variant gets a separate shallow working
frame. Raw OHLCV data is shared until a pandas-managed write separates it.

Before running, check these two rules:

1. **Use only information available at that row's time.** Do not build a signal
   from `dataframe.iloc[-1]` or `len(dataframe)` to look at the full run. That
   would use future information. Ohlryn does not hide future rows from these
   callbacks; `tests/test_indicator_pipeline_causality.py` checks causality by
   comparison.
2. **Keep the input rows unchanged.** Preserve the index, row count, row order,
   `date`, and all OHLCV values exactly. You may add columns.

A signal on candle N fills at the **open of candle N+1**. A signal on the final
candle cannot fill because there is no next open. Use that timing when checking
the example's signals against its trades.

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

## What you want to do → which callback

Signal analysis covers most strategies. The rest of the surface below is
optional: every callback in this table already has a working default, and you
override only the ones your strategy needs.

| You want to | Override | You also need |
|---|---|---|
| Enter or exit a position in steps | `adjust_trade_position` | `position_adjustment_enable = True`; cap the count with `max_position_adjustments` |
| Place a limit order instead of a market order | `get_entry_order`, `get_exit_order`, `get_adjust_order` | Backtest reads only `order_type`, `price`, and `fallback_to_market` (for when the candle never reaches your level). `time_in_force_seconds` and `max_retries` matter only to the live driver, which actually waits and re-places |
| Enter on a breakout above or below the current price, not at it | `long_entry_target`, `short_entry_target` | Read `EntryTargetContext` (`time`, `pair`, `market_price`, `candle_open`); return `None` to decline the entry |
| Move a stop-loss or take-profit off its default | `custom_stop_loss`, `custom_take_profit` | Return `None` to keep the default. The passed `StopLossTakeProfitContext` says why the callback is running: `initial_entry`, `position_adjustment`, or `update` |
| Exit for a reason the signal columns do not cover | `custom_exit` | Return `False` to stay in, or `(True, "reason")` to leave with a tagged reason |
| Trade fixed price levels ("grid") | `grid_entries` | Cached per instrument through `get_grid_entries_cache`; override that too only if the cache should invalidate on a different condition |
| Rank or filter which instrument enters when several qualify at once | `rank_candidates` | Runs across every strategy's `EntryCandidate` for that tick, not just yours |
| Size an entry, or refuse it outright | `custom_stake_amount`, `confirm_trade_entry` | Default stake is the strategy's whole allotted capital; default confirmation is always `True` |

Everything in this table already runs, whether or not you override it — a
strategy that overrides none of them places market orders sized to its full
capital, with no stop, no grid, and no position adjustment. `get_exit_order`
and `get_adjust_order` show `0` overrides in the
[strategy contract](../strategy-contract.md)'s migration ledger because
nothing needed to migrate one from Vector, not because they are unsupported —
both run in backtest and live exactly like `get_entry_order`.

For each callback's exact signature, return type, and error conditions, see
the [strategy contract](../strategy-contract.md). That document specifies
migration compatibility; this page is where you decide what to override.

## Parameters

Declare a parameter as a class attribute before setting it in a config.
The attribute's default determines its required type. An unknown name or a
value of the wrong type stops the run; see [When a run is refused](troubleshooting.md).

## Capabilities — inferred, not declared

Ohlryn checks which features your strategy needs by looking at the callbacks
you override. It compares them with the package's capability manifest, a list
of supported features. You can add requirements with `required_capabilities`.

For example, the old `apply_filters` callback requires `strategy.filters`.
That capability is currently `unsupported`, so defining the callback produces:

```
backtest error: Capability 'strategy.filters' is unsupported; execution cannot continue
```

The check happens even if nothing calls that function. Inspect
`ohlryn/strategy/capabilities.json` for the feature states and the
[strategy contract](../strategy-contract.md) for their meanings.

---

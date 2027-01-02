---
title: "Write a Python strategy"
section: "Research"
purpose: "Define entry and exit rules, then select the class in your configuration."
---

# Writing a strategy

## Edit the new project’s strategy

Open `strategies/my_strategy.py` in `my-project`. The starter enters when its
relative strength index (RSI) is below 30 and exits when it is above 60.
Try changing the entry threshold from 30 to 35. Save the file and run:

```bash
ohlryn backtest configs/my-strategy.jsonc --run-id revised-strategy
```

With 0.1.0a3 or earlier, put `--config` before the path. The new result is saved to `runs/revised-strategy`. If you change the market or
candle length in `configs/my-strategy.jsonc`, [download the matching data](market-data.md)
before backtesting.

**Next** · [Run the revised strategy in paper mode](paper-trading.md).

## A moving-average example

A strategy is Python code that calculates when to enter and exit a trade.
Start with `examples/guide-walkthrough/workspace/strategies/crossover.py` below.
Keep strategy files under `workspace/strategies/` and put the class name in the
config's `class_name` field.

Ohlryn selects that exact class. It does not select by filename or choose the
first class it finds. Only load code you trust: importing a Python file runs
its top-level code. See the [strategy loader contract](../strategy-loader.md).

```python
from typing import Annotated

from ohlryn.strategy import IStrategy, ScheduleEffect


class CrossoverStrategy(IStrategy):
    can_short = False
    custom_leverage = 1
    fast: Annotated[int, ScheduleEffect.RECOMPUTE_INDICATORS] = 10
    slow: Annotated[int, ScheduleEffect.RECOMPUTE_INDICATORS] = 40
    stake_amount: Annotated[float, ScheduleEffect.RUNTIME_ONLY] = 2_000.0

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

Import `ohlryn.indicators` directly to use the 55 built-in indicators, including ATR and Supertrend.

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

Compute any missing indicators in your strategy.

## Choose a callback

See the examples for [limit entries](#limit-entry-orders) and [limit exits at a profit](#take-profit-with-a-resting-limit). Override a callback only to change its default.

<div class="field-list" markdown="1">

| Task | Callback | Details |
|---|---|---|
| Enter or exit a position in steps | `adjust_trade_position` | `position_adjustment_enable = True`; cap the count with `max_position_adjustments` |
| Place a limit order instead of a market order | `get_entry_order`, `get_exit_order`, `get_adjust_order` | Backtest reads only `order_type`, `price`, and `fallback_to_market` (for when the candle never reaches your level). `time_in_force_seconds` and `max_retries` matter only to the live driver, which actually waits and re-places |
| Enter during the candle, the moment the price reaches a level, instead of at the close | `long_entry_target`, `short_entry_target` | Return the level; see [Entering the moment a price is reached](#entering-the-moment-a-price-is-reached) |
| Move a stop-loss or take-profit off its default | `custom_stop_loss`, `custom_take_profit` | Return `None` to keep the default. The passed `StopLossTakeProfitContext` says why the callback is running: `initial_entry`, `position_adjustment`, or `update` |
| Exit for a reason the signal columns do not cover | `custom_exit` | Return `False` to stay in, or `(True, "reason")` to leave with a tagged reason |
| Trade fixed price levels ("grid") | `grid_entries` | Cached per instrument through `get_grid_entries_cache`; override that too only if the cache should invalidate on a different condition |
| Rank or filter which instrument enters when several qualify at once | `rank_candidates` | Runs once per candle close over every `EntryCandidate` your strategy produced across its instruments; other strategies' candidates are ranked separately |
| Size an entry, or refuse it outright | `custom_stake_amount`, `confirm_trade_entry` | Default stake is the strategy's whole allotted capital; default confirmation is always `True` |

</div>

Everything in this table already runs, whether or not you override it — a
strategy that overrides none of them places market orders sized to its full
capital, with no stop, no grid, and no position adjustment. `get_exit_order`
and `get_adjust_order` show `0` overrides in the
[strategy contract](../strategy-contract.md)'s migration ledger because
the surveyed strategies used their defaults. Both run in backtest and live
exactly like `get_entry_order`.

A portfolio strategy (`portfolio_rebalance_enable`) does not send its orders
through these callbacks: its rebalance follows its `execution` declaration, at
market or on a ladder of limits ([Order execution](../portfolio-rebalance.md)).

[Callback arguments, return types and errors](../strategy-contract.md)

## Limit entry orders

To buy a pullback, add `get_entry_order` to your strategy. At a reference price
of 100, this example requests a buy at 99 for a long or a sell at 101 for a
short. For a breakout, use [entry targets](#entering-the-moment-a-price-is-reached).

```python
from ohlryn.models.trade import OrderSpec

async def get_entry_order(
    self, current_time, pair, price,
    side, retry_count, tag,
):
    limit = price * (1 - 0.01 * side.value)
    return OrderSpec.limit(
        price=limit,
        time_in_force_seconds=60,
    )
```

**If nothing fills**, the bot requests cancellation after 60 seconds. This example
ends there. To allow one more limit attempt, use the following version instead.

```python
from ohlryn.models.trade import OrderSpec, OrderType

async def get_entry_order(
    self, current_time, pair, price,
    side, retry_count, tag,
):
    return OrderSpec(
        order_type=OrderType.LIMIT,
        price=price * (1 - 0.01 * side.value),
        time_in_force_seconds=60,
        max_retries=1,
        fallback_to_market=False,
    )
```

The bot confirms cancellation before retrying. Set `fallback_to_market=True` only if you
want a market order after all limit attempts expire unfilled.

**If part fills.** A fill ends this retry sequence once the order settles.
The engine does not resubmit the original quantity. A working order can defer
a new decision for the same strategy and instrument, including an ordinary exit.

**Check the [live order policy](live-orders.md#order-policy-precedence).**
It can override the callback. Candle backtests use the limit price and market
fallback, without replaying the timeout or retries in seconds.

## Take profit with a resting limit

Set the strategy's `live.take_profit` to `"venue"`. Return an `OrderType.LIMIT`
request from `custom_take_profit`. This example places a limit for half the
position at entry, 5% in the profitable direction. Omit `percent` to close in full.

```python
from ohlryn.models.trade import (
    OrderType, StopLossTakeProfitContext,
    TakeProfitRequest,
)

async def custom_take_profit(
    self, current_time, trade,
    current_rate, side, context,
):
    initial = StopLossTakeProfitContext.INITIAL_ENTRY
    if context is initial:
        factor = 1 + 0.05 * side.value
        return TakeProfitRequest(
            price=trade.entry_price * factor,
            percent=0.5,
            order_type=OrderType.LIMIT,
        )
    return None
```

| Strategy response | `local` | `venue` |
|---|---|---|
| Price or default `MARKET` request | Market exit when the engine sees the target | Conditional market take profit |
| `LIMIT` request | Unsupported | Resting limit exit |

A limit request fails if the effective placement is local. Use `get_exit_order` for
orders placed after an ordinary exit signal. For manual holdings, see
[operator controls](operator-controls.md).

The Python backtest fills a touched limit at its price or at a better candle open,
without slippage. Resting take-profit limits use the optional
`cost_model.maker_commission` (e.g. `0.0002` for 0.02%). If omitted, or if a new
limit crosses immediately, the fill uses `commission`. Candles cannot reproduce
exchange queue position or partial fills. The Rust backtest does not support
this fee option.

## Entering the moment a price is reached

A signal row is read when its candle closes, and by default the entry follows
at once at the market. `long_entry_target` and `short_entry_target` let the
entry wait for a price instead: the strategy names a level, and the position
opens during the next candle at the moment the market reaches it.

```python
async def long_entry_target(self, context, tag):
    return context.market_price * 1.0003  # in once the price is 0.03% higher

async def short_entry_target(self, context, tag):
    return context.market_price * 0.9997  # in once the price is 0.03% lower
```

Each is asked only when its side's signal is set and the strategy holds no
position on that instrument.

**What it receives.** `EntryTargetContext` carries `time`, `pair` and
`market_price`, the price an entry would get now: the next candle's open in a
backtest, the current price in a live run. `candle_open` is that open in a
backtest and `None` live. Nothing else about the current candle is exposed,
so a level cannot be chosen by peeking at the candle's high or low.

**What it returns.**

| Return | Meaning |
|---|---|
| `context.market_price` (the default) | Enter now, as if the callback were not there |
| a price | Wait for that price |
| `(price, tag)` | Wait for that price and tag the entry |
| `None` | Decline this entry |
| `EntryCandidate` | Only for a strategy that overrides `rank_candidates`; anywhere else it declines the entry |

**Which way the level works.** A long level waits for the price to rise to it
and a short level for the price to fall to it. A level the market is already
past — a long level at or below the price — enters at once at the market, so
a long below the market is not a cheaper fill. To buy a dip, place a limit
order through `get_entry_order` instead.

**How it fills.**

| | Backtest | Live |
|---|---|---|
| Market already past the level | fills at the candle's open | enters with a market order |
| Level not yet reached | fills at the level if the candle's high (long) or low (short) reaches it | a stop-market order rests at the venue and fills when the price gets there |
| Not reached by the end of the candle | no entry | the resting order is withdrawn |

A live fill is a market fill from the moment of the trigger, so it can land
past the level, where a backtest fills at the level itself. A
level is the strategy's answer to how the entry reaches the market, so
`get_entry_order` is not asked about it; it is asked only when the callback
answers the market price.

Stop-loss and take-profit follow from the filled
price as they do for any entry. For a strategy that ranks, the two modes differ:
a backtest offers a level the candle reaches as a candidate at that level, while
a live run offers only a level the market is already past, because a live
candidate has to be an entry that happens now.

## Parameters

Declare a parameter as a class attribute before setting it in a config.
The attribute's default determines its required type. An unknown name or a
value of the wrong type stops the run; see [When a run is refused](troubleshooting.md).

## How Ohlryn detects supported features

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

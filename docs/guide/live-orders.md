---
title: "Strategy and order settings"
section: "Live operations"
purpose: "Check which order policy applies, how entries are sized and which callbacks run live."
---

# Strategy and order settings

## Order policy precedence

For entry, exit and adjustment orders, use the first rule that applies.

1. **Strategy override** — `strategies[].live.execution_policy.orders` applies to this strategy only.
2. **Bot default** — `execution_policy.orders` applies to other strategies that omit their own policy.
3. **Python callback** — with neither policy set, the engine uses the returned `OrderSpec`. See [limit entry orders](writing-a-strategy.md#limit-entry-orders).

A configured `MARKET` policy uses a market order even when the callback requests a limit.
A configured `LIMIT` policy uses the callback's positive price and the policy's `time_in_force`
and `timeout_seconds`. It makes a single limit attempt with no automatic market fallback.
Set [stop and target placement](live-protection.md) separately.

## Order size and position limits

At a price of 100, an order for 6 units has a notional value of 600.
With `max_notional: 1000`, two such orders each pass this check even though their
combined value is 1,200. Closing or reducing a position is exempt from both limits.

<div class="field-list" markdown="1">

| Setting | What the engine checks |
|---|---|
| `max_notional` | Quantity × price of each order that increases exposure. For a market order, the engine needs a current price. |
| `max_open_positions` | Distinct instruments held by this strategy. Portfolio rebalancing also counts instruments with pending increases. |

</div>

## Strategy settings shared with backtests

Each item in `strategies[]` describes one strategy. This fragment belongs inside the bot configuration.

```jsonc
{
  "id": "momentum-btc",
  "class_name": "MomentumStrategy",
  "strategy_params": {"lookback": 20, "stake_amount": 100.0},
  "instruments": ["BTC/USDT:USDT"],
  "calendar": "always_open",
  "timeframe": "1h",
  "required_history_bars": 200,
  "informative_timeframes": [],
  "live": {
    "stop_loss": "venue"
  },
  "capital_weight": 1.0
}
```

<div class="field-list" markdown="1">

| Field | What it states |
|---|---|
| `id` | The stable identity of this strategy, used in order ids and reports |
| `class_name` | The `IStrategy` **class name**, selected from `workspace/strategies` |
| `strategy_params` | Values assigned onto the class attributes it declares. A name it does not declare is refused |
| `instruments` | What it trades. A bare id in canonical `BASE/QUOTE`/`BASE/QUOTE:QUOTE` form or a full instrument object |
| `calendar` | Which sessions it may trade in. Defaults to `always_open` |
| `timeframe` | The candles both backtest and live execution decide on |
| `required_history_bars` | Closed candles the strategy reads before it decides. Live execution fetches this many at startup; a backtest that starts after its data begins loads at least this many first (the deepest start any of its timeframes asks for). Taken as stated, 0 included; absent, every timeframe gets the default 1000. A scalar applies to every declared timeframe; a map states the primary and each informative timeframe exactly once |
| `informative_timeframes` | Informative candles shared by live, Python/Rust backtests, candidate verification and Reference. Each is refreshed at its declared history budget |
| `dividends` | Symbols whose cash dividends the strategy reads (it need not trade them), with `self.dp.load_dividends(symbol)`, bounded to the decision's moment. Kept under `stocks/us/dividends/` by the reference refresh of a venue whose history is read with the bot's key (KIS) ([US equity history a KIS bot keeps](data.md#us-equity-history-a-kis-bot-keeps)), or in the source layers `data.sources` names ([Storage by source](data.md#storage-by-source-and-the-one-view-a-run-reads)) |
| `macro` | Published macro series the strategy reads, as `SOURCE:CODE:CADENCE` (`FRED:UNRATE:1mo`), with `self.dp.load_macro_series(...)`. `ohlryn download --config` and a bot's reference refresh keep them current; a deploy needs the source's key (`FRED_API_KEY`) in the bot's environment file |
| `signal_inputs` | Data the strategy decides on from another market's store, such as a fund's daily closes for a future that tracks it. Read from the data directory, aligned to the declared calendar's sessions and never traded; a decision waits while the expected session is missing ([Signal inputs](data.md#signal-inputs-deciding-on-data-the-venue-does-not-quote)) |
| `capital_weight` | Fraction of the account's wallet balance (unrealized profit excluded) this strategy sizes against, as a cap at the moment a quantity is sized ([what the rest is for](configuration.md)); re-read with the account every `stream_safety_net_seconds` (5 minutes by default) |
| `live.safety_limits.max_notional` | Maximum value per exposure-increasing order |
| `live.safety_limits.max_open_positions` | Maximum number of instruments held per strategy |
| `live.stop_loss` | [Stop placement](live-protection.md) defaults to `local`. Use `venue` for exchange stops. The loader rejects `both`. |
| `live.take_profit` | Defaults to `local`. [Resting limit targets](writing-a-strategy.md#take-profit-with-a-resting-limit) require `venue`. Market targets support either placement. |
| `live.entry_target` | Where a breakout entry (`long_entry_target`, `short_entry_target`) rests while the market has not reached it: `venue` (the default) as a stop-market order at the exchange, or `local`, watched by the engine on the price stream and entered at market when reached. Either is withdrawn when the candle that asked for it ends |

</div>

Declare `timeframe`, `informative_timeframes` and `required_history_bars` beside each
other. Candle requests for undeclared timeframes fail before any read, even if a file or
sibling cache holds them. Resampling supplied candles is allowed. Legacy
`data_requirements` and `live.informative_timeframes` fail migration even with identical
duplicates.

Move `primary_timeframe` to `timeframe`. Optional `event_timing` accepts only
`"closed-candle-only"`. Count history bars after calendar filtering. An explicit
zero stays zero. Omitting `required_history_bars` defaults every declared
timeframe to 1000 bars. Startup warns when the venue supplies fewer closed candles
than the target.

Update the engine and configs together, rebuild the Rust provider against the new engine, and produce new backtest/candidate verification runs with every informative series before deployment. Old Reference identities and checkpoint/flat-resume reuse are invalidated for a full refresh. A fresh 15m series with missing or stale 1h/4h candles is unavailable or stale. Local checks do not complete operational data acquisition, deployment or live/backtest reconciliation.

## Order policy and instrument selection

Here the bot uses market orders by default. The momentum strategy overrides that default with a 60-second limit order.

```jsonc
{
  "execution_policy": {
    "event_order": "candle_event_order_v1",
    "orders": {
      "order_type": "MARKET",
      "timeout_seconds": 60
    }
  },
  "strategies": [{
    "id": "momentum",
    "class_name": "MomentumStrategy",
    "instruments": ["BTC/USDT:USDT", "ETH/USDT:USDT"],
    "timeframe": "1h",
    "strategy_params": {"lookback": 20, "threshold": 1.5},
    "pair_params": {"ETH/USDT:USDT": {"threshold": 2.5}},
    "parameter_schedule": [{
      "start": "2026-09-01T00:00:00Z",
      "end": "2026-09-02T00:00:00Z",
      "params": {"lookback": 30}
    }],
    "required_history_bars": {"1h": 200, "4h": 100, "1d": 80},
    "informative_timeframes": ["4h", "1d"],
    "live": {
      "instrument_universe": {
        "source": "exchange", "quote": "USDT", "contract": "perpetual",
        "status": "trading", "refresh_interval_seconds": 300
      },
      "execution_policy": {
        "orders": {"order_type": "LIMIT", "time_in_force": "GTC", "timeout_seconds": 60}
      }
    }
  }]
}
```

`strategy_params` is applied first and an instrument's `pair_params` overlays
it. The document's `parameter_schedule` is then applied to every resolved
instrument instance with the same interval semantics as backtest.

These values,
including per-instrument overrides, participate in backtest identity. Live order and safety settings are absent from the backtest spec.
`instrument_universe` is retained as a historical selector when instruments
are omitted, and its policy participates in that resolved run identity.

The same effective policy applies to `live doctor`, venue checks, order execution and release identity.

A strategy states fixed `instruments` as its reproducible historical snapshot,
`live.instrument_universe` alone (selector-only), or both; stating neither is a
config error. A `live.instrument_universe` is resolved from the catalog the
initialized exchange connector publishes, refreshed at the declared cadence,
and logged with a deterministic `sha256:` snapshot identity.

Instruments that
leave the selector are retained only while this strategy still owns a position
or pending order. External/manual positions and orders are observed but never
adopted, cancelled, flattened, or used to halt all trading.

With explicit instruments, backtest runs the fixed strategy snapshot. A
selector-only backtest resolves the same universe policy from local candles and
preserved product metadata. A live run resolves current trading members from
the venue catalog; it does not rewrite the verified historical run. Until the
first catalog read, a selector-only strategy shows no instruments in the console.

`live.instrument_universe.asset_classes` is optional and defaults to `["crypto"]`.
Allowed values are `crypto`, `equity`, and `commodity`; any non-empty combination,
including equity-only or commodity-only, is supported. Arrays must contain unique
exact strings. Empty arrays, null, strings, booleans, duplicates, and unknown
values are config errors. Order does not affect selection. There are no separate
asset-class CLI flags. For example, the selector value can be:

```json
{
  "source": "exchange", "quote": "USDT", "contract": "perpetual",
  "status": "trading", "refresh_interval_seconds": 300,
  "asset_classes": ["crypto", "equity", "commodity"]
}
```

On Binance, `contract: perpetual` selects the perpetual family. `PERPETUAL`
COIN/INDEX products are crypto; `TRADIFI_PERPETUAL` EQUITY, HK_EQUITY, KR_EQUITY,
CN_EQUITY, and PREMARKET products (including ETFs/pre-IPO) are equity, and
COMMODITY products are commodity. FX, unsupported TradFi subtypes, and dated
contracts are excluded for every supported combination.

Unclear crypto metadata
remains unclassified. PAXG/XAUT-type tokens keep their venue crypto classification;
commodity opt-in does not reclassify those tokens. Historical selection uses
preserved product evidence without a current TRADING intersection; live selection
still requires TRADING. Explicit historical instruments remain a fixed cohort.

Selecting TradFi products uses the same canonical perpetual instrument specs,
but account permission is a separate venue requirement. Binance documents a
signed [TradFi agreement endpoint](https://developers.binance.info/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/trade).

The operator must arrange the venue agreement and account/product eligibility
before enabling orders. This selector does not sign that agreement or activate
an account. Price/quantity increments and trading status still come from the venue.

### Order duration at the exchange

A configured `LIMIT` policy requires `time_in_force`. The engine preserves this value in
the order request, the saved checkpoint and the message sent to the exchange.
`live doctor` rejects unsupported combinations before the connector starts.
When `timeout_seconds` elapses, the engine requests cancellation without a retry or market
fallback. Omit `time_in_force` for `MARKET`.

## Use a backtested strategy

Use the same `IStrategy` class as in your [backtest](writing-a-strategy.md).

```python
from ohlryn.strategy import IStrategy


class MomentumStrategy(IStrategy):
    can_short = False
    lookback: int = 20
    stake_amount: float = 100.0

    async def calculate_indicators(self, pair, dataframe):
        dataframe["average"] = dataframe["close"].rolling(self.lookback).mean()
        dataframe["above"] = dataframe["close"] > dataframe["average"]
        return dataframe

    async def calculate_entry_trend(self, pair, dataframe):
        dataframe["enter_long"] = dataframe["above"].astype(int)
        return dataframe

    async def calculate_exit_trend(self, pair, dataframe):
        dataframe["exit_long"] = (~dataframe["above"]).astype(int)
        return dataframe

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return self.stake_amount
```

What the driver does with it at each candle close, per instrument:

1. **Refresh** the declared timeframes off the venue this run already opened.
2. **Cut** at the candles that have closed. The one in progress is never a
   decision input, in either mode.
3. **Analyze**, if that prefix ends on a candle it has not analyzed yet — the
   same single pass a backtest makes: `calculate_indicators`, then the four
   signal columns seeded to zero, then `calculate_entry_trend` and
   `calculate_exit_trend`.
4. **Read the last closed row.** That row is the decision, exactly as a
   backtest reads the previous candle's signals to act on this one.
5. **Read this strategy's position** from the attribution ledger built only
   from fills of orders Ohlryn owns.
6. **Decide**, in the order a backtest resolves a candle in. Holding: refresh
   the stop with `custom_stop_loss`, offer `adjust_trade_position` the chance
   to scale — a positive stake adds, a negative one trims — then ask whether
   the row wants out, then `custom_exit`. Flat and the row says enter: ask
   where it wants in. A `long_entry_target` above the market is a breakout,
   and the order waits at that level rather than entering now — the same
   trigger a backtest asks a candle about. One the market has already passed
   enters at market. Then ask `confirm_trade_entry` and size with
   `custom_stake_amount`. The management callbacks are asked once per candle,
   at the open of the candle that just started — the price their answer
   transacts at, and the backtest's moment and price.
7. **Take profit**, last, for a position that survived all of it. A round trip
   that ended is announced to `after_close_position` before the next close
   decides anything.

Between closes nothing is asked of the strategy. The stop, the target and a
`local` breakout level it registered are held against every price the venue
pushes (or, on a venue that pushes none, against a price fetched every five
seconds), and reached, they become the market order the backtest would have
filled.

A strategy with `entry_lead_seconds` is asked for its entries once
more, exactly that many seconds before the close, on the candle still being
written; the close then decides everything else and skips an entry the lead
already placed.

The order carries a client order id derived from the strategy, the instrument,
which decision it is and the candle that produced it. Nothing about it is
counted or clock-read, so a restarted process computes the same id and finds
its own order rather than placing a second one.

An entry the venue refused is
the exception: it took nothing, so the same candle places it again under a new
id, after waits that double from one minute up to thirty, until the venue
takes it or the next candle closes. A restart keeps the same waits.

## Ranking, grids and breakouts

Ohlryn ranks candidates once per candle. It considers the strategy's holdings across all
instruments, then follows the returned order until the position cap is reached.
Breakouts that haven't triggered yet do not qualify as immediate entries.

For a grid, the engine adds missing levels and cancels removed levels. Moving a level
cancels one order and places another. Backtests simulate a fill when the candle reaches
the level. Live fills depend on the resting order at the exchange.

**Breakout entries expire with their candle.** A backtest checks that candle's high or low.
In live trading the engine withdraws an untriggered breakout when the candle ends.
[Limit entry orders](writing-a-strategy.md#limit-entry-orders) have their own timeout.

## Supported callbacks

Before startup, `live doctor` names unsupported callbacks and blocks the run.
If all requested features are supported, it reports `refuses nothing it is asked`.

| Task | Callbacks and settings |
|---|---|
| Signals | `calculate_indicators`, `calculate_entry_trend`, `calculate_exit_trend` |
| Lifecycle and grids | `bot_start`, `bot_end`, `grid_entries` |
| Protection | `custom_stop_loss`, `custom_take_profit` |
| Position sizing | `adjust_trade_position`, `position_adjustment_enable` |
| Entry | `confirm_trade_entry`, `long_entry_target`, `short_entry_target` |
| Selection | `rank_candidates`, `max_open_trades` |
| Capital and parameters | `custom_stake_amount`, `param_schedule` |
| Order type | `get_entry_order`, `get_exit_order`, `get_adjust_order` |
| Exit | `custom_exit`, `after_close_position` |
| Trading rules | `can_short`, `exit_profit_only`, declared leverage |

**Backtest invokes `bot_start` but not `bot_end`; live invokes both.** Both
execute the trading callback groups, including order selection, while their
fill timing differs. An empty live refusal column does not mean the two modes
have identical clocks or resource-cleanup behavior. General capability preflight
still refuses unsupported requests such as legacy filters.

A parameter schedule is resolved by the same schedule builder as a backtest.
At each candle close the live driver applies the interval covering that instant; after
the declared range ends it holds the last interval that started instead of
falling back to base parameters.

Scheduled keys re-run analysis unless the
strategy declares them runtime-only. `custom_leverage` cannot be scheduled:
an order-enabled live run applies account leverage once before its first decision,
so changing the sizing leverage later would make account state and strategy
arithmetic disagree.

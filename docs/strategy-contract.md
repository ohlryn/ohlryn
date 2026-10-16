# Strategy Source Contract

This document is the canonical inventory for migrating strategy source
from `vector-backtester` to Ohlryn. It describes public mechanics only. It does
not contain strategy implementations, parameters, data, results, operational
thresholds, or selection methodology.

The inventory baseline is `vector-backtester` `origin/main` at `4327cba`. The
survey covered the base interface, backtest and live call sites, and the shape of
58 tracked strategy subclasses. Counts below are compatibility evidence, not an
endorsement of any strategy or parameter.

Every direct and transitive source-dependency surface in that survey belongs to
public Ohlryn, the private vector extension, an external workspace, or an
explicitly deferred package decision. This page states those boundaries. It does
not restate the underlying call counts: they were measured against a private
baseline and drift with it, while the boundary they illustrate does not.

## Import and identity contract

New strategy source imports callback contracts from the `ohlryn.strategy`
facade and the canonical callback-visible domain values from
`ohlryn.models.trade`. Migration of an existing strategy is an import-only rewrite:

| Existing import | Canonical Ohlryn import |
|---|---|
| `vector_backtester.simulator.interface.IStrategy` | `ohlryn.strategy.IStrategy` |
| callback types from `vector_backtester.models.trade` | the same names from `ohlryn.models.trade` |
| `vector_backtester.simulator.data.DataProvider` | `ohlryn.strategy.DataProvider` |
| `vector_backtester.interfaces.IRepository` | `ohlryn.strategy.Repository` |
| `vector_backtester.simulator.position_manager.PositionManager` | `ohlryn.strategy.TradeExecutor` |

`ohlryn.strategy.interface` is an Ohlryn compatibility module. It re-exports the
contract objects and never creates wrapper subclasses. Therefore
`ohlryn.strategy.interface.IStrategy is ohlryn.strategy.IStrategy`. Callback
domain values are canonicalized in `ohlryn.models.trade`; neither
`ohlryn.strategy` nor `ohlryn.strategy.interface` exports those names. When the
vector consumer imports are updated later, they should point directly at
`ohlryn.models.trade` and not introduce any compatibility type module. That
consumer change remains outside Ohlryn and must not be implemented in its
strategy contract package.

Concrete vector-only types, live exchange objects, strategy catalogs, and
builder/filter implementations do not become Ohlryn dependencies. A strategy
that imports or type-checks against those concrete objects requires a private
adapter or a deliberate later public contract; import identity must not be
simulated with a wrapper subclass.

## Class attributes

The source-compatible base class exposes these class attributes:

| Attribute | Default | Meaning |
|---|---:|---|
| `custom_leverage` | `1` | Requested strategy leverage |
| `can_short` | `True` | Whether short entries may be emitted |
| `position_adjustment_enable` | `False` | Enable position adjustment callbacks |
| `max_position_adjustments` | `None` | Optional adjustment limit |
| `exit_profit_only` | `False` | Restrict ordinary exit signals to profitable positions |
| `max_open_trades` | `None` | Optional cross-instrument open-position limit |
| `param_schedule` | `[]` | Legacy parameter schedule input; interpretation is not public yet |
| `parameter_contracts` | `{}` | Legacy class-level scheduling metadata, still accepted |
| `indicator_param_keys` | `[]` | Legacy source-compatibility attribute; not canonical scheduling authority |
| `charts` | `{}` | Presentation metadata, not an execution input |
| `required_capabilities` | `frozenset()` | Additional manifest capability IDs required before execution |

The history a strategy needs before the requested range is not a class
attribute. It is the strategy's `required_history_bars` setting, stated beside
`timeframe` in its config, and the engine loads at least
`required_history_bars[timeframe]` bars of every timeframe the strategy reads
-- exactly that many live and on resume; a full backtest reads one shared
source from the deepest start any timeframe or strategy asks for.
Only a strategy with no setting gets the default 1000; a stated 0 asks for no
history before the start. A small declaration is taken at its word: an exponential average seeded
on 80 bars is not the one seeded on a thousand, so declare the history the
indicators actually need. The class attribute `warmup_bars` is retired: it used to be
read beside the setting, so the same budget was written twice, once in code
that did not change when the parameters it followed from did. A strategy that
still declares it -- on the class, a base, or the instance -- is refused by
`preflight_strategy` with a `RetiredDeclarationError` naming the value to move
into `required_history_bars` for the primary timeframe.

The backtest checkpoint hooks `checkpoint_state_version`,
`export_backtest_state()` and `restore_backtest_state()` are retired the same
way. The engine now judges a strategy's state itself: a run whose strategy
changed none of its own attributes after `bot_start()` leaves a checkpoint, one
that changed any runs in full (see the backtest engine's checkpoint section).
A strategy still declaring a hook is refused, since nothing would call it.

### Parameter metadata ownership

An `Annotated` class attribute states its type, default, schedule permission,
and analysis effect in one place. Supported types are `int`, `float`, and
`bool`. An unannotated attribute remains configurable but cannot be scheduled
when the class has annotated schedule parameters:
```python
from typing import Annotated

from ohlryn.strategy import IStrategy, ScheduleEffect


class MomentumStrategy(IStrategy):
    lookback: Annotated[int, ScheduleEffect.RECOMPUTE_INDICATORS] = 20
    risk_percent: Annotated[float, ScheduleEffect.RUNTIME_ONLY] = 0.01
```

For postponed annotations, import `Annotated` and `ScheduleEffect` under those
names; aliases are not supported by the source resolver. A `float` annotation
requires a `float` default.

`resolve_parameter_contracts(MomentumStrategy)` turns the annotations into the
existing `ParameterContract` mapping (`kind`, `schedulable`, `effect`). The
resolver reads inherited annotations and the selected subclass's current
defaults without instantiating a strategy. Walk-forward schedule producers pass
that resolved mapping as `parameter_contracts`. The same mapping controls
backtest and live validation, indicator reuse, and release fingerprints.
The event-driven engine consumes the declaration. A configuration that
schedules a parameter the class declares not schedulable is refused before the
run, as is a scheduled value whose type is not the declared `kind`, and the
declared effect decides whether a window's change rebuilds indicator state.

Existing `parameter_contracts` mappings remain valid. A class may use either
that mapping or `Annotated` declarations; mixing them is refused. An invalid
annotation or a default of the wrong type is refused before execution. The
legacy mapping can still mark a parameter `schedulable: False`.

`indicator_param_keys` and the older `runtime_only_param_keys` remain fallback
effect hints for strategies with no schedule metadata. They do not override an
`Annotated` effect. Strategy source owns these declarations; JSONC and
schedule files cannot redefine them.

Rust strategies declare a static list through `IStrategy::scheduled_params`:

```rust
use ohlryn_engine::strategy::{ScheduleEffect, ScheduledParam};

fn scheduled_params(&self) -> &'static [ScheduledParam] {
    const PARAMS: &[ScheduledParam] = &[
        ScheduledParam::new("lookback", ScheduleEffect::RecomputeIndicators),
        ScheduledParam::new("risk", ScheduleEffect::RuntimeOnly),
        ScheduledParam::unscheduled("cache_hint", ScheduleEffect::RuntimeOnly),
    ];
    PARAMS
}
```

`unscheduled` retains a runtime-only WFA/grid optimization without allowing a
dated `param_schedule` to change it. A nonempty new list takes precedence over
the legacy `schedulable_keys` and `runtime_only_param_keys` overrides. A strategy
that supplies only those older methods keeps its behavior. Metadata is read
while building schedule variants, not per candle; `apply_schedule_params` still
applies each interval's values.

The baseline survey found overrides of `custom_leverage` in 45 subclasses,
`can_short` in 17, `position_adjustment_enable` in 23,
`max_position_adjustments` in 1, `exit_profit_only` in 2,
`max_open_trades` in 2, `warmup_bars` in 3, and `charts` in 31. These
counts make the historical attributes part of the source migration surface;
`warmup_bars` has since been retired, and its overrides move to the
`required_history_bars` setting.
Canonical parameter metadata ownership and its resolver are defined above.

## Callback inventory

All callbacks are asynchronous. The three signal methods are abstract. Other
methods have neutral source-compatible defaults. The engine executes the
signal and lifecycle groups only; presence of any other callback does not claim
general engine execution.

The three signal callbacks retain the vector-backtester Python strategy
surface as an explicit `pandas.DataFrame → pandas.DataFrame` contract. An
existing strategy can keep its three signal callback shapes while changing the
canonical base-class import to Ohlryn. Entry target callbacks instead receive
an explicit `EntryTargetContext(time, pair, market_price, candle_open)` plus
their existing `tag`: `market_price` preserves the runtime's executable price,
while `candle_open` is the only current-candle value exposed. Strategies may
add derived indicator and boolean signal columns with vectorized pandas
operations. During one analysis pass, the engine owns one shallow Copy-on-Write
working frame and passes it through the three signal callbacks in order. A
callback may update it in place and return it, or return a new DataFrame; it
does not need a defensive deep copy. Parameter-schedule variants receive
separate working frames that share untouched raw buffers. The strategy view
uses an aware UTC `date` column and an identical stable ascending unique UTC
`DatetimeIndex`; the domain `CandleFrame` retains `open_time`. Engine-owned
index, row order, `date`, OHLCV values, and canonical dtypes are immutable at
the callback boundary. `DataProvider` exposes raw and analyzed frames as
mutation-isolated pandas Copy-on-Write snapshots. Read-only snapshots share
physical buffers and detach on pandas-managed writes; callers must not
force-write low-level NumPy buffers. Mutable Python objects nested inside
object-dtype extension columns are not recursively copied and remain
strategy-owned.
Analyzed column names must be unique exact strings. An explicit point-in-time
read includes only bars whose interval end is less than or equal to the cutoff;
the lifecycle that consumes it is defined in `backtest-engine.md`.
`EntryTargetContext` is engine-owned: the backtest loop creates it from its
current raw candle and a live engine creates it from its own raw current-candle
source. `DataProvider` intentionally exposes no current-candle raw field, so a
strategy cannot bypass the context to read high, low, or close. The former
positional `current_rate` target callback signature has no compatibility adapter
because its live and backtest-open meanings differ.

Python source adapters that already hold the canonical strategy DataFrame may
publish that raw frame directly through `StrategyDataView.publish_raw`. This is
the validated fast path for avoiding a DataFrame-to-`CandleFrame`-to-DataFrame
round trip. It applies the composed clock's interval-complete cutoff and does
not weaken the canonical columns, UTC index, interval, or Copy-on-Write
isolation contract.

Interface compatibility does not imply capability parity. What the executable
runtime does with each optional group is stated in its capability manifest;
a group it does not execute is refused rather than silently ignored.

| Group | Callback | Baseline overrides | Contract/default |
|---|---|---:|---|
| lifecycle | `bot_start()` | 15 | no-op |
| lifecycle | `bot_end()` | 4 | compatibility no-op; see discrepancy below |
| signals | `calculate_indicators(pair, dataframe)` | 51 | abstract |
| signals | `calculate_entry_trend(pair, dataframe)` | 49 | abstract |
| signals | `calculate_exit_trend(pair, dataframe)` | 47 | abstract |
| entry | `confirm_trade_entry(current_time, pair, side)` | 6 | `True` |
| entry | `custom_stake_amount(current_time, pair, current_rate, side)` | 45 | injected capital |
| entry | `long_entry_target(context, tag)` | 2 | `context.market_price` (enter now); a price waits until the market rises to it within the next candle: a market already past it fills at the open in a backtest and at market live, otherwise at the level, live as a resting stop-market order withdrawn when the candle ends; `None` declines; ranking may return `EntryCandidate`. See [the guide](guide/writing-a-strategy.md#entering-the-moment-a-price-is-reached) |
| entry | `short_entry_target(context, tag)` | 2 | `context.market_price` (enter now); a price waits until the market falls to it within the next candle: a market already past it fills at the open in a backtest and at market live, otherwise at the level, live as a resting stop-market order withdrawn when the candle ends; `None` declines; ranking may return `EntryCandidate`. See [the guide](guide/writing-a-strategy.md#entering-the-moment-a-price-is-reached) |
| order | `get_entry_order(...)` | 1 | market order at supplied price; a limit level is honoured by both modes, its time in force and retries by the live driver alone, and a market fallback makes it a market order at candle resolution |
| order | `get_exit_order(...)` | 0 | as above, asked on a strategy-chosen exit only |
| order | `get_adjust_order(...)` | 0 | as above, asked on a strategy-chosen adjustment only |
| exit/risk | `custom_exit(current_time, pair, trade, current_rate)` | 20 | `False` |
| exit/risk | `custom_stop_loss(current_time, trade, current_rate, side, context)` | 41 | `None` |
| exit/risk | `custom_take_profit(current_time, trade, current_rate, side, context)` | 16 | `None` |
| exit/risk | `after_close_position(current_time, pair, trade)` | 11 | no-op |
| adjustment | `adjust_trade_position(...)` | 16 | `None` |
| grid | `grid_entries(current_time, pair)` | 8 | empty list |
| ranking | `rank_candidates(current_time, candidates)` | 3 | input order unchanged |

`get_grid_entries_cache` is an inherited helper in the baseline rather than a
user override, and Ohlryn keeps that cache helper contract. The baseline's
filter callback is not kept: the builder/filter coupling behind it is
deliberately not copied. A non-empty legacy filter request is unsupported and
fails instead of being ignored, and so does a strategy that still defines that
callback -- nothing calls it, so defining it would otherwise leave that code
unreachable rather than wrong. A strategy that filters does so inside the signal
callbacks it already owns.

The baseline contains four Python `bot_end` overrides, but its Python
`IStrategy` did not declare the method and no audited baseline Python call site
invoked it. Ohlryn declares a Python no-op for source compatibility. The public
engine invokes `bot_start` exactly once and does not invoke `bot_end`, so
`strategy.callback.lifecycle` is `supported` with that qualification. Private Rust behavior and broader runtimes are
not implied by this narrow lifecycle contract.

## Callback domain values

The canonical `ohlryn.models.trade` module exports the exact objects used in
callback annotations and returns:

- `PositionSide`: `LONG=1`, `SHORT=-1`.
- `StopLossTakeProfitContext`: `initial_entry`, `position_adjustment`, `update`.
- `OrderType`, `PositionEffect`, `OrderSpec`, and `Order`: strategy order intent
  and callback-visible execution records. Execution is deferred. These live in
  `ohlryn.models.trade`. Live fill records also retain nullable
  `Order.reference_price`; see [recorded live slippage](live-execution.md#recorded-live-slippage)
  for amount units, signed reporting percentages and legacy measurement availability.
- `TakeProfitRequest`: price plus optional `percent`, `amount`, and `tag`.
  `amount` is a quantity, counted in contracts like every other quantity,
  so on an instrument declaring a multiplier it is contracts and not base units.
- `EntryCandidate`: pair, strategy ID, side, entry price, tag, ranking data.
- `GridEntry`: level, price, side, stake amount, and filled state.
- `Trade`: callback-visible mutable position view, including entry/exit fields,
  current amount/stake/average price, stop/take-profit state, realized metrics,
  order counts, strategy ID, and custom data.

The contract defines construction and observation needed by strategy source.
The engine additionally owns market entry and exit,
proportional fill accounting, and artifact serialization. General trade
execution and liquidation application still belong to later engine
capabilities.

## Injected services and actual use surface

`IStrategy(timeframe, trade_executor, data_provider, repository, filters=None)`
preserves the positional constructor shape. The engine sets `strategy_id`
after construction.

The surfaces below are described rather than counted, for the reason given at the
top of this page.

- A strategy asks for capital with `self.get_capital()`: its share of the
  account's realized capital (ledger cash in a backtest, the wallet balance
  live) times its `capital_weight`, the same in both engines.
  `self.get_capital(include_unrealized=True)` returns **whole-account equity
  times that weight**: wallet plus every strategy's and manual holding's
  unrealized profit or loss, then weighted once. This is an allocation basis,
  not available margin. Live uses the latest wallet/account-PnL observation;
  backtests value every open holding at the current marked prices. Missing
  account PnL or a required mark fails explicitly.

  **Compatibility change:** previously the True option added only this
  strategy's unrealized PnL, unweighted. Existing opt-in sizing/resize callers
  now respond to other owners' profit and loss too; default/False remains
  realized capital. No additional public asset API is needed.
- Native portfolio strategies select the existing bool option with
  `strategy_params: {"capital_basis": "realized"}` or
  `strategy_params: {"capital_basis": "account_equity"}`. `PortfolioStrategy`
  defaults to `account_equity`; a subclass's declared `realized` default is
  preserved. Legacy portfolio classes must declare `capital_basis` to accept
  it in configuration. Other callbacks keep choosing the bool explicitly;
  the setting does not change `get_capital()`'s realized default. Unsupported
  values fail validation. The chosen basis is saved with the frozen portfolio
  budget; changing it requires a new target/cycle, not refilling the old one.
- `TradeExecutor.get_capital` accepts the same optional `include_unrealized`
  flag; `IStrategy` passes its strategy id. The executor's existing
  `get_equity` diagnostic retains its own-position valuation. `has_position`
  and `current_capital` remain available; the latter is the whole realized
  account before weighting. Strategy source should use `get_capital` rather
  than reading `current_capital` or calling `executor.get_trades`.
- `DataProvider` exposes defensive OHLCV and analyzed DataFrames plus
  self-contained immutable point-in-time latest-bar mappings.
  `OpenInterestProvider`, `TakerVolumeProvider`, and `FundingRateProvider` are
  separate optional capabilities. The first two are served where a run declares
  them, bounded by each series' own timeframe rather than by the reading
  strategy's; see the [market data contract](market-data.md). Public mutable
  `dataframes` storage and `start_date`/`end_date` lifecycle fields are not part
  of the minimal protocol. In the engine, market reads are empty during
  `bot_start`; each candle event advances them only to the current prefix.
- `Repository` exposes key/value state and trade history. It is the executable
  trade-history dependency; it is not interchangeable with the concrete
  executor.

These protocols describe what strategy source can ask for. The engine
injects market reads, an in-memory repository and an account-backed executor
for multi-strategy, multi-instrument cross/isolated runs. These backtest services
are simulation-scoped, not live transports or durable deployment stores.
Risk policy is not among them. The engine neither scales nor closes a
strategy's exposure on an account-level risk state; a process that manages that
risk runs outside the engine and acts through the operator command API.

## Capability preflight

`ohlryn/strategy/capabilities.json`, shipped inside the installed package, is
the machine-readable source for current delivery and ownership state. Every
capability has exactly one state:

- `supported`: available from the current public package.
- `unsupported`: part of the public target but not implemented yet.
- `private-extension`: intentionally owned outside public Ohlryn.

The bundled manifest is validated when loaded. Unknown fields,
states, and capability IDs are errors. `capabilities_for_strategy_type` detects
the mandatory signal group, optional callback overrides, adjustment/ranking
attributes, explicit `required_capabilities`, and any name the contract has
retired -- `apply_filters` is reserved for that reason, whether the strategy
declares it or inherits it. A retired *declaration* is refused by name rather
than by capability: `warmup_bars` and the checkpoint hooks raise
`RetiredDeclarationError` (an `UnavailableCapabilityError`) saying where the
value now lives. `preflight_strategy` then
accepts either a class or an initialized instance and rejects any unavailable
group before execution. Engines must run instance preflight after constructor
injection and before the first callback, because only the instance exposes
non-empty legacy `filters`. The event-driven engine does so for every strategy
it builds, so a strategy needing a capability the manifest does not mark
supported is refused before the run walks a candle rather than executed with
that part of its behaviour dropped. That engine executes the mandatory signal
group, `bot_start`, and the
optional entry-control, risk-exit, adjustment, grid, ranking and order
callbacks. The filter group remains unsupported.

The live strategy driver (`live.strategy_driver`) runs the same contract on the
candles that have closed -- or, when the strategy states
`live.entry_lead_seconds`, also on the forming candle within that many seconds
of its close, read as if it had closed: every callback in the table above, together with
`can_short`, `exit_profit_only`, `max_open_trades`, `position_adjustment_enable`
and the declared leverage. It applies the same instance preflight. Both an
inline `parameter_schedule` and the strategy's `param_schedule` are supported;
live applies the current interval and holds the last one after its range ends.
Scheduled keys must satisfy the strategy's parameter contracts, and live refuses
scheduled `custom_leverage` because venue leverage is bound before the first decision.
The manifest entry states the same callback inventory. Both runtimes compose
signals through `ohlryn.strategy.analyze_signals`; backtest prepares causal
columns over the full executed frame, while live analyzes the closed prefix,
extended to the forming candle inside an entry lead window.
Backtest invokes `bot_start` but not `bot_end`; live invokes both.

Current public support includes the source contract, callback values and service
protocols, capability preflight, trusted workspace loading from a
canonical non-symlink strategy tree of ordinary modules and regular packages,
multi-strategy and
multi-instrument backtests with cash/cross/isolated margin, all five public calendar
profiles, local RunArtifact publication, and public WFA windows/search with
`sqn`, `sortino`, `cagr` and `calmar` fitness. The event-driven backtest consumes
no randomness and records no seed.
Neighbor selection, legacy migration adapters, production strategy catalogs
and Rust strategy acceleration remain private extensions. See
[Backtest engine](backtest-engine.md), [Walk-forward search](wfa-search.md) and
[Trading live](guide/live-trading.md) for mode-specific limits.

Portfolio-wide strategies can opt into [durable portfolio targets](portfolio-rebalance.md).

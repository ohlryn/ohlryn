# Causal Bar-Event Toy Backtest

This is a narrow vertical path kept alongside the engine. It proves the public
composition from an external workspace through callbacks, canonical candles,
existing accounting/risk/provenance kernels, and atomic artifacts, and it does
not claim a generalized engine. Here, `bar-event` means that each OHLCV candle
advances one causal execution step; it does not imply an event bus, arbitrary
event types, or a production order-event architecture.

**`ohlryn backtest` no longer runs this path.** The shipped command runs the
event-driven engine; see the repository README. What follows describes the
library entry point `ohlryn.backtest.run_backtest`, which is how this tracer is
reached and the only way it is still exercised.

## Explicit inputs

`run_backtest` takes a `BacktestRunInputs` naming absolute config, workspace,
local data, and output paths, an explicit strategy class, a run ID, and a UTC
creation time. It never searches the current directory, chooses a class,
generates a run ID or time, or chooses an output location.

The complete JSONC config may contain one strategy or several, each referencing
one instrument or several. Every declared instrument must be referenced by some
strategy, so the candle data a run demands is exactly its instrument list, and
all strategies must share one timeframe because candle storage holds one
document per instrument. Strategy-instrument pairs sharing a timestamp are
resolved in sorted instrument-then-strategy order, which keeps a run
reproducible no matter how the configuration listed either. The explicit
`strategy_class_name` must name one of the declared classes; the run result
reports that attested class.

Each strategy payload has the exact required fields `id`, `class_name`,
`instrument_ids`, `timeframe`, `direction` (`"long_only"` or
`"short_only"`), and positive `stake_amount`, plus an optional `capital_weight`
(a positive fraction of at most 1) and two optional risk-exit
declarations: `stop_loss_rate` (a positive fraction below 1) and
`take_profit_rate` (a positive fraction; below 1 under `short_only`).
`capital_weight` is the share of the one shared cash pool a strategy sizes
against: it scales what `get_capital` reports and caps that strategy's added
exposure. It applies to the current balance rather than to a slice of the
opening balance, so several strategies compound together on one account, and it
is not applied to the entry stake, which whoever declared it already sized.

A payload may also carry `strategy_params`, and `pair_params` keyed by an
instrument the same strategy trades. Both are injected onto the strategy
instance, `pair_params` merging over `strategy_params` for that one instrument.
Every strategy-instrument pair gets its own instance, so instrument isolation
never depends on whether an override happens to exist. A
parameter is injectable only where the strategy class declares it as a class
attribute, and that declaration is also the type the value must arrive as: an
undeclared key, a callable, a private name, or a value of another type fails
the run rather than attaching an attribute nothing reads. A class default of
`None` carries no type and so constrains nothing.

A payload may also carry `parameter_schedule`, declaring exactly a `source`
resolved against the config that referenced it. The document it names is a
`ParameterScheduleSpec` (`schemas/shared/v1/parameter-schedule.schema.json`):
chronological, non-overlapping, start-inclusive and end-exclusive UTC intervals,
each carrying numeric or boolean parameter values and the effect of changing
them, plus the WFA provenance that produced them and explicit `gap_policy` and
`after_end_policy`. A moment before the first interval is a gap like a moment
between two; a gap or an after-end moment either falls back to the parameters
this run injected — per instrument, so a `pair_params` override survives a
schedule that does not mention it — holds the last interval, or fails the run,
as the document declares. The runtime carries no JSON Schema dependency, so the
runner enforces the same shape in code.

The strategy class, not the schedule, is the authority on scheduling: a
scheduled key must have a `parameter_contracts` entry that marks it
`schedulable`, agrees on its `number`/`boolean` kind, and declares the same
`effect` the schedule records. `runtime-only` swaps the value and leaves the
published columns alone, because its declared cost is that existing indicator
state stays valid. A parameter the strategy reads while computing indicator or
signal columns therefore has to be declared `recompute-indicators`: declaring it
`runtime-only` leaves those columns on the value they were computed with until
something else rebuilds them, and this slice exposes no per-candle runtime
callback that would read the new value in the meantime.
`recompute-indicators` reruns the callback pass for that instrument at the
boundary, so the interval's value feeds the columns the loop reads from there on,
for every instrument that strategy trades. Resolution is constant time per
candle, and the swap costs the run once per boundary rather than once per candle. The legacy class-level
`param_schedule` and `indicator_param_keys` attributes stay rejected: a schedule
arrives as a referenced document, and what rebuilds indicator state is a
contract's `effect` rather than a second list of names.

A cross-margin run over instruments that share an underlying may declare
`mark_policy` `underlying_netting`, which is the account model an exchange calls
portfolio margin: a long and a short on one underlying offset each other when
the account is marked, instead of each being marked at its own worst intrabar
price. The mark resolution itself is the risk kernel's; what a single-instrument
run could not do was hold the two sides that make it differ.

A class may declare `parameter_contracts` describing those same parameters.
Nothing consumes them yet — `effect` becomes load-bearing only once scheduled
parameters can swap recomputed indicators — but a declaration must be
well-formed and must name a parameter the class declares.
At entry these resolve against the entry reference price (the fill candle's
open) into absolute stop and target prices, mirrored by side: a short's stop
sits above its entry and its target below, and every declared ladder
(adjustment trigger, grid levels) mirrors the same way. `short_only` reads
`enter_short`/`exit_short` signal columns, requires isolated or cross margin
with `naked_short_enabled`, and keeps the strategy's `can_short` metadata
neutral — the config, not the strategy class, declares the direction. Short
stop/target/grid fills use the side-mirrored trigger rules (a short stop
fires when the high reaches it and gaps fill at the open). Opaque profile declarations are
fixed to:

```json
{
  "data": {"format": "ohlryn-candle-frame-json-v1"},
  "workspace": {"source": "external"},
  "report": {"format": "run-artifact-v1"}
}
```

`data.format` selects the candle storage format and is the only one of the
three with alternatives: `ohlryn-candle-frame-json-v1`,
`ohlryn-candle-frame-feather-v1`, and `ohlryn-candle-frame-parquet-v1`. The
declaration, not the file suffix, selects the loader.

`data` also accepts the optional booleans `open_interest` and `taker_volume`,
which open the non-price series axes described in the
[market data contract](market-data.md). Both default to absent, and a run that
does not declare one behaves exactly as it did before the axis existed — the
capability is not merely empty, it is not there. Neither declares a timeframe:
which timeframe a strategy wants is the strategy's business, so the declaration
opens the axis and the filenames supply the timeframes. Declaring either
against `ohlryn-candle-frame-json-v1` is rejected, because the v1 JSON document
is a candle schema with nowhere to put a series.

The account declares cash margin with leverage exactly `1`, or isolated or
cross margin with an account-level leverage limit. The
instrument must settle directly in the account currency. External FX
declarations are rejected because this tracer does not receive or apply FX
rate values.

Operational numeric inputs used by this tracer must have absolute value at
most `1e50`; positive price, multiplier, tick, quantity-step, and stake inputs
must be at least `1e-50`. Proportional commission and slippage rates have
absolute value at most `1`. These toy bounds make parser-valid values fail with
an actionable public error before float arithmetic can overflow.

## Local data and signal shape

The JSON data adapter accepts strict JSON (no comments, duplicate keys, extra
keys, or non-finite numbers) with schema version 1, one instrument ID, one
`Nm`/`Nh`/`Nd` timeframe no longer than seven days, and exact UTC-Z OHLCV rows.
It constructs `CandleFrame`; it does not sort, fill, filter, or reaggregate.

Each storage format carries at most one instrument per document, so a run over
several instruments points its data path at a directory instead of a file. A
JSON document declares its own instrument and needs no filename convention; a
tabular file carries rows only, so its stem is that declaration. Every declared
instrument needs exactly one document there.

A feather or parquet file stores rows only, so it declares neither instrument
nor timeframe: the configured instrument and the strategy timeframe are its
declaration, and the file must carry an aware `date` column plus `open`,
`high`, `low`, `close`, and `volume`. Extra columns are ignored, rows are
sorted stably by time, and duplicate times are rejected. Every format
normalizes into the same source-neutral `CandleFrame`, so the same candles
carry the same `CandleFrame.fingerprint()` and the same manifest data
fingerprint whichever format stored them. The declared format is part of the
run spec, so the spec and artifact fingerprints still differ between them.

A declared series axis is read from the same directory, from files named
`{instrument}-{timeframe}-oi` and `{instrument}-{timeframe}-taker_volume` in
the declared tabular format. Those are the conventional names for this data, so
a workspace already storing it that way is read as-is. They are
excluded from candle document discovery whether or not the axis was declared,
so a directory that merely holds them still loads its candles unchanged. Every
matching file is loaded and validated at startup, which keeps a malformed file
a startup failure and keeps file I/O out of the run.

Declaring an axis therefore requires the directory form: a single-instrument
run that points its data path at one candle document has no directory for the
series to sit in, and is rejected rather than run without them.

Instrument ids contain hyphens, so a filename is attributed to the longest
declared instrument id that prefixes it, and what remains must be a single
timeframe segment. That is what stops `TOY-USDT` from claiming
`TOY-USDT-PERP-4h-oi`. A file no declared instrument owns is skipped, since it
is not this run's data.

A strategy that asks for a series the run has no file for fails rather than
receiving an empty frame. An empty frame is a legitimate answer -- the series
exists and no interval of it has ended yet -- so a strategy that handles
emptiness by proceeding without the data cannot distinguish the two, and a run
whose source was never there would report success with that input silently
absent.

The manifest records one `series_fingerprints` entry per loaded series, keyed
`{instrument}:{kind}:{timeframe}`. The field is omitted entirely when a run
loaded none, so a run that never opened the axis stays byte-identical to the
same run before the axis existed.

The configured calendar narrows those candles once, at load time: a bar
survives when its half-open `[open_time, open_time + timeframe)` interval
overlaps an order-eligible instant, which is what the migrated historical path
does with the same profiles. All four public profiles run. `always_open` admits
every candle and skips the filter outright, so the existing path is untouched.
Session judgement never enters the execution loop, so an excluded candle is
absent from the run entirely — no callback prefix, no equity mark, no fill, and
no liquidation evaluation. A signal on the last candle before a session break
fills at the first candle of the next session, however long that gap is. Data
that lies entirely outside the configured session fails closed.
`is_order_eligible` remains a live-trading judgement and is not used here.

The numeric input bounds are checked before that narrowing, so they still cover
every supplied row. The manifest data fingerprint, however, is taken from the
candles that actually ran: under a non-`always_open` calendar it identifies the
executed frame rather than the whole input file.

Signal callbacks retain the vector-backtester Python callback shape and receive
a mutable `pandas.DataFrame` copy of the engine-owned canonical frame for the
instrument's whole executed timeline. The pass runs once per run — and again
only where a scheduled parameter change makes the published columns stale —
rather than once per candle, so a signal must be a function of its own row
rather than of how many rows the callback was handed.
`calculate_indicators`, `calculate_entry_trend`, and `calculate_exit_trend`
must each return a `pandas.DataFrame`; `list[dict]` and other compatibility
shapes are rejected. The canonical comparison snapshot is never passed to
strategy code, so in-place callback mutation cannot corrupt the validation
source. The latest row may contain boolean `enter_long` and `exit_long`
columns.
A signal on candle N becomes a market fill at candle N+1 open, never on N. A
final-candle signal fails because no next-open fill exists.

The engine injects minimal in-memory implementations of the existing
`TradeExecutor`, `DataProvider`, and `Repository` protocols. `bot_start` and
`bot_end` each run once; `bot_end` runs after callback failure before the public
error returns. Custom entry/order/risk-exit callbacks, filters, adjustment,
grid, ranking, and extra required capabilities fail preflight.
`DataProvider` has no market timestamps or data during `bot_start`; its raw and
analyzed methods return empty DataFrames. For the duration of a callback pass it
exposes the whole executed timeline — of every instrument, not only the one the
pass is about, since one clock bounds them all — and the analyzed frame starts
as the raw frame so the first callback of a pass reads a published frame. Outside a pass
every read is bounded by the candle the loop has reached, and an explicit
`current_time` bounds a read anywhere. Each strategy instance owns its analyzed
state, so two strategies on one instrument and timeframe cannot publish over
each other; they share the one simulation clock. Provider DataFrames are
defensive copies keyed by the exact pair and timeframe.
`bot_end` sees the timeline the run had reached, which after a failed pre-loop
pass is nothing at all. The toy lifecycle does not invoke a `bot_loop_start`
extension.
Every callback may use vectorized pandas operations to add or update derived
and signal columns, but its returned index, row count/order, `date`, OHLCV
values, and canonical dtypes must exactly preserve the engine-owned
`CandleFrame` it was passed. A mutation fails before artifact publication;
`bot_end` still runs once.

Indicator and signal columns are calculated over the full DataFrame once and
projected into immutable column buffers, and the event loop reads only the
current position for fills, accounting, and risk. That is an O(n) run: the cost
of a thousand candles is a thousand row reads plus one pass, not a thousand
recalculations of a growing prefix. Keeping future rows out of a callback's
argument is no longer what enforces causality, because the callback now receives
them. Two things do. The loop's own read, and every provider read outside a
pass, is bounded by the candle the simulation has reached; and
`tests/test_indicator_pipeline_causality.py` pins each published row against
what a recomputation bounded at that candle produces, including a non-causal
strategy that must fail that comparison. A strategy that reduces over its whole
argument therefore reports itself instead of silently trading on its own future.
The runtime dependency is
`pandas>=3,<4,!=3.0.4`; the yanked 3.0.4 build is excluded because its
reported datetime-related segfault risk intersects this callback contract. The
3.x-only range makes Copy-on-Write semantics part of the supported runtime
contract. It changes the dependency baseline, not the callback interface; the
existing vector-backtester runtime must be upgraded separately before both
packages can share one environment. The contract was checked against the
official pandas 3.0 documentation and distribution metadata on 2026-07-21.

```python
async def calculate_indicators(self, pair, dataframe):
    dataframe["sma_20"] = dataframe["close"].rolling(20).mean()
    return dataframe

async def calculate_entry_trend(self, pair, dataframe):
    dataframe["enter_long"] = dataframe["close"] > dataframe["sma_20"]
    return dataframe
```

Execution-affecting class and constructed-instance metadata must retain the
same neutral toy values, including leverage `1`, disabled exit-profit-only
behavior, zero warmup bars, empty contracts/legacy keys/charts, and an empty
parameter schedule.

## Capability inventory alignment

These coarse package capabilities are `supported` only with the qualifications
below. The bundled manifest notes remain the machine-readable authority; this
table prevents “supported” from being read as a generalized engine claim.

| Capability | Manifest state | Exact public qualification |
|---|---|---|
| `strategy.callback.lifecycle` | `supported` | toy runner only |
| `margin.cash` | `supported` | one long cash position |
| `margin.isolated` | `supported` | one long leveraged position, kernel-decided liquidation |
| `margin.cross` | `supported` | one long leveraged position, breach wipes equity to zero and stops the run |
| `calendar.trading` | `supported` | four profiles, load-time interval-overlap filtering |
| `cost.model` | `supported` | market entry and exit fills only |

## Accounting and artifacts

Account state is owned by the canonical `AccountLedger`
(`ohlryn.backtest.ledger`): one settlement currency, additive cash movement,
position lifecycle, realized/unrealized PnL, and deterministic fill, trade, and
equity events. Market fills call `calculate_fill_cost` through the ledger. Cash
entry debits execution notional plus commission and rejects insufficient cash;
exit credits execution notional minus commission and realizes
`(exit - entry) * quantity * multiplier` gross PnL with commissions separated.
Each candle resolves its pending stages through
`resolve_execution_stage_order` under `candle_event_order_v1`, so the cash risk
kernel evaluates before any entry or exit fill. Declared stops and targets
execute as engine stages with the historical trigger semantics: a long stop
fires when the candle low touches the stop and fills at the stop price, or at
the open when the candle opens beyond it; a long target fires when the high
reaches the target and fills at the target price, or at the open on a gap up.
The stop stage runs before signal exits and the target stage runs last, so a
stop always wins a same-candle collision; new exposure re-applies the same
candle's liquidation and stop checks immediately after the entry fill. Every
closed trade records its `exit_reason` (`signal`, `stop_loss`, `take_profit`,
or `liquidation`).

Three declarative, engine-driven ladders extend the payload (their callback
capability groups stay unsupported and fail fast). An add ladder
(`adjustment_trigger_rate` / `max_position_adjustments` /
`adjustment_stake_amount`, all-or-none) buys once per candle at the open when
the open trades at or below the average entry execution price times one minus
the trigger rate — never on a candle whose queued signal exit fills at that
same open. A grid (`grid_step_rate` / `grid_levels` / `grid_stake_amount`,
all-or-none, step times levels below one) anchors level prices at the entry
reference open and fills each level at most once when the candle low reaches
it: at the level price, or at the open with price improvement when the candle
gaps below the level — the same gap rule as the stop/target resolvers, and a
deliberate divergence from the historical simulator, which skipped a
gapped-through level for that candle. Because the gap fill price is
path-dependent, the grid stake is a budget cap and the fill quantity floors
to the instrument quantity_step. Every exposure-increasing fill grows
the position at its quantity-weighted average entry, re-applies the same
candle's liquidation decision, and fails the run on insufficient cash or free
margin instead of silently skipping. A partial target (`take_profit_percent`,
requires `take_profit_rate`) reduces that fraction of the position once at
the resolved target price and then disarms; the reduce quantity is quantized
down to the instrument quantity_step (the fillable amount depends on which
adds actually filled, so it cannot be pre-aligned), the reduced quantity
realizes against the average entry, and margin-style accounting releases
position margin proportionally. The trade record carries `adjustment_count`,
`reduce_count`, `reduced_quantity`, and `reduce_commission`; for a
reduce-bearing trade its `quantity` is the final closed leg while `gross_pnl`
covers the whole round trip including the reduced part.

Under isolated margin the ledger switches to margin-style accounting: entry
reserves `notional / leverage` as position margin and debits only commission;
close credits realized PnL minus commission; equity marks cash plus unrealized
PnL. Quantity scales with the account leverage
(`stake_amount * leverage / open`). The liquidation stage applies the public
risk kernel's per-position decision — a long position whose candle low touches
`entry * (1 - 1/leverage + maintenance_margin_rate)` is force-closed at that
liquidation price with `exit_reason: "liquidation"`. Liquidation runs first in
`candle_event_order_v1` and is never skipped because a safer declared stop
exists; new exposure is re-checked on its entry candle.

Under cross margin the whole account is shared collateral: when worst-case-mark
equity falls to or below the maintenance requirement, every position closes at
its worst-case mark, cash is wiped to exactly zero (the conservative research
model), a terminal `equity: 0` row is recorded on the breach candle, and the
run ends immediately with report status `account_stopped`. The run artifact
equity contract accepts non-negative values so the terminal zero is persisted
explicitly; the query-time summary reports `roi`/`mtm_mdd` of −100% for such
runs. Slippage is owned by execution
price and is not debited twice. Under isolated margin an enabled fixed-rate
funding component accrues once per carried candle as the first
`candle_event_order_v1` stage, against the candle open notional: positive
rates debit a long position's cash and negative rates credit it, and funding
never contaminates trade PnL. Every open position accrues before any instrument
resolves a later stage, because funding is an account-wide accrual: under cross
margin one leg's debit and another's credit are the same balance at the same
instant, and judging the account between them would judge a balance that never
existed. It still accrues once per carried candle and never at a timestamp its
own instrument does not trade into, so how often a position funds stays a
property of its own data. Funding with cash margin fails closed. One
completed entry-to-exit cycle per strategy and instrument,
close-marked equity series, and manifest become an
immutable `RunArtifact`, published atomically by `LocalRunArtifactStore`.
Each equity observation persists what the ledger settled, not only the close
mark: `realized_equity` is the account with every open mark removed, and
`min_equity` is its worst-mark bound, which equals the close mark here because
the observation loop marks at closes only. Each trade also records what it risked
at entry — `initial_quantity`, `initial_entry_price`, and `initial_stop_loss`,
the last one `null` when no stop was declared — separately from the round trip's
aggregated `quantity` and `entry_execution_price`. The
runner summary remains an in-memory caller value; it is not persisted as
canonical run state. Because cash is additive, the final equity value carries
ordinary binary floating-point residue instead of a re-derived
`initial_cash + net_pnl` decimal.

A run publishes all four canonical datasets, because it produced all four. The
cost ledger becomes `data/costs.jsonl`, one record per commission, slippage, or
funding application, ordered by the moment it was applied and numbered within
the run that owns it; the risk kernel's forced closes become
`data/liquidations.jsonl` in the order the run applied them. Both are published
as present even when empty, which is what separates a run that paid no funding
and liquidated nothing from one whose ledger was never written down: a report
rebuilt from the artifact reads a zero rather than an unavailable metric. The
ledger identifies an application by what produced it, so the dataset's ordering
key is assigned on publication rather than reused from the application id.

Output-root paths are not serialized. With identical config/workspace source,
data, and run identity/time inputs, two different output roots contain
byte-identical `manifest.json` and dataset files.

A referenced `ParameterScheduleSpec` determines results, and the spec snapshot
records only the reference, so the manifest digests the document itself:
`schedule_fingerprints` maps each scheduled strategy id to a SHA-256 over the
bytes the run read, the way `data_fingerprints` covers each instrument's
candles. Two runs whose schedule documents differ therefore attest differently,
and a run with no schedule carries an empty mapping. Without it a run would
prove reproducibility it does not have: everything else — config bytes,
strategy source, candles, run identity — can be identical across two runs that
trade differently.
The manually auditable fixture and expected bytes live in
`examples/event-driven-toy`. The query-time generic summary golden is stored
beside the v1 artifact fixture as `expected-generic-summary-v1.json`; it is not
part of the published artifact directory.

For this single-strategy tracer, each manifest strategy fingerprint is a
conservative source-set receipt rather than a claimed selected-class transitive
closure. It hashes sorted, UTF-8 logical paths relative to `workspace/strategies`
and the exact bytes of every supported physical `.py` source. Every directory
that contains Python source beneath the root must be a regular package with a
physical `__init__.py`; directory names such as `build`, `dist`, or `.venv` do
not exclude valid regular-package source. Non-Python artifacts such as normal
`__pycache__` contents, JSON metadata, and wheels do not participate. The
bounded workspace import transaction compiles supported local Python source
directly, so an existing timestamp-based bytecode cache is neither executed nor
deleted.

The explicit workspace directory and its `strategies` child must be physical
directories and neither path entry may itself be a symlink; the runner resolves
their physical root before scanning and import confinement. Namespace packages;
file, directory, helper, or workspace-root symlinks; sourceless bytecode;
extension, originless, or custom local loaders; and outside-tree local
resolution fail before strategy callbacks and artifact publication. A
colliding unsupported local candidate never falls through to ambient
`sys.path`. Standard-library and installed imports remain available when no
colliding local-root candidate exists. Traversal, inspection, and source-read
failures also fail closed.
This deterministic boundary assumes cooperative trusted strategy code; it is
not a sandbox. Intentional strategy self-mutation of `sys.meta_path` during
module import remains outside Phase 2.1 and requires process isolation.
Consequently an unrelated trusted Python source anywhere below
`workspace/strategies` may conservatively change the fingerprint.

## Unsupported scope

Multiple strategies, instruments, timeframes, or entry-to-exit cycles; shorting;
position adjustment;
stop-loss/take-profit; grid/ranking; funding or liquidation application; cross/
isolated margin; per-instrument calendars; holiday and early-close handling;
reaggregation; WFA; live/paper/deploy; retry/order-book behavior; and private or
vector imports are outside this tracer and fail closed where applicable.

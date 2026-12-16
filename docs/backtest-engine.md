---
title: "Backtest engine"
section: "Engine behavior"
purpose: "Follow prices through strategy evaluation and simulated fills."
---

# Backtest engine

`ohlryn backtest --config <path>` runs the event-driven engine. It is the only
executable backtest path: the configuration states what the run is, the engine
executes it, and a canonical run artifact is published from what it did.

The default runtime is Python. Use `--engine NAME` to select an installed
[execution provider](backtest-backends.md) without changing the config.

The loop walks the union timeline of every instrument's candles. Per candle it
resolves, in a fixed order, funding accrual, liquidation, stop losses, entries,
position adjustments, exit signals, grid levels and take profits, so an
account-wide effect is decided before any instrument creates or increases
exposure. Fill and liquidation prices come from the published resolvers, and
capital and positions from the account ledger.

After a partial take profit, the strategy may update its stop under
`POSITION_ADJUSTMENT`. If that stop is reached within the same candle, both
Python and Rust close the remainder at the new stop price, with the configured
execution costs. Ordinary stop orders that gap through their stop still fill
at the candle open; full take profits retain their target-or-open fill policy.

`bar-event` here means that each OHLCV candle advances one causal execution
step. It does not imply an event bus, arbitrary event types, or a production
order-event architecture.

## What a strategy declares, and what a configuration declares

Execution behaviour is strategy code. A stop, a target, a resting ladder or an
addition to an open position is expressed through the callback that owns it --
`custom_stop_loss`, `custom_take_profit`, `grid_entries`,
`adjust_trade_position` -- and not as a value in the configuration. A document
that names a field this runtime does not read is refused rather than run,
because a declared stop that nothing applies is worse than no stop at all.

What a configuration does state is the run: the account and its margin
permissions, costs, instruments, the calendar profile each one trades on, where
the candles and strategy sources live, and each strategy's parameters. Those
parameters are held to what the strategy class declares -- a name it does not
declare, or a value of a type it did not declare, is refused. The same rule
covers an instrument's overrides and each window of a parameter schedule.

## Local data and signal shape

Candles are read from local tabular files: feather for a crypto venue, parquet
for an equity one. CLI runs use `<OHLRYN_ROOT>/data` (locally
`~/.local/share/ohlryn/data`) so checkouts share one candle store; `--data` may
override it for one run.

A tabular file stores rows only, so it declares neither instrument nor
timeframe. Its path is that declaration, and the run's own values decide the
path: `data.exchange` names the venue directory, the instrument registry names
the instrument, and the strategy that trades it names the timeframe. The layout
under that data root is

| Instrument | Path |
|---|---|
| spot, `EXAMPLE/USDT` | `{exchange}/EXAMPLE_USDT-{timeframe}.feather` |
| perpetual, `EXAMPLE/USDT:USDT` | `{exchange}/futures/EXAMPLE_USDT_USDT-{timeframe}-futures.feather` |
| equity, `AAPL` | `stocks/{exchange}/{timeframe}/AAPL.parquet` |

An instrument id is a market's spelling, not a filename: `/` and `:` each become
`_`. Nothing infers an instrument from a filename in the other direction, so a
file no declared instrument resolves to is simply never opened.

Every file must carry an aware `date` column plus `open`, `high`, `low`,
`close`, and `volume`. Extra columns are ignored. An equity file may also carry
`adjusted_close`, and where it does the OHLC is split- and dividend-adjusted by
that factor; an intraday equity file takes the factor from the daily series
beside it.

`data.start` and `data.end` bound the run window. Left unstated, the window is
the extent of the files themselves, the union across the run's groups: the
instruments read at one venue, market type and timeframe form a group. The run
starts at the earliest first candle and ends at the latest group end, so one
late listing does not cut every other strategy's history. Each instrument
trades only on its own candles: none before its first, and none after its last.

A strategy may read three non-price series alongside its candles: open
interest, taker volume, and the observed funding series. They sit under the same
venue as the candles, in `{exchange}/futures/`, named
`{instrument}-{timeframe}-oi`, `{instrument}-{timeframe}-taker_volume`, and
`{instrument}-8h-funding_rate`, with the same `_` spelling and the same feather
format. Each is read once at startup and cached, which keeps file I/O out of the
loop.

A strategy that asks for a series the run has no file for is refused, and the
refusal names the path it looked for. Enabling funding applies the same preflight
to every perpetual, even when no strategy reads the series. An empty frame is a
legitimate answer -- the series exists and no settlement occurred in the
window -- while a missing file is refused.

The manifest records one `series_fingerprints` entry per series a run actually
opened, keyed `{instrument}:{kind}:{timeframe}`. The field is omitted entirely
when a run opened none, so a run that never read one stays byte-identical to the
same run before the axis existed. Observed funding is recorded as
`{instrument}:funding:8h`. Its signed rows are settlement events: `8h` preserves
the reader-path identity but is not enforced as their cadence. A present empty
funding file receives a fingerprint while a missing file is refused by the
startup preflight.

That observed series is the sole accounting source for funding. For every
candle interval, the loop sums settlements in `(previous candle time, current
candle time]` and applies that rate to open perpetual positions. Configuration
only decides whether funding is enabled; it does not supply a model or rate.

The configured calendar narrows those candles once, at load time: a bar
survives when its half-open `[open_time, open_time + timeframe)` interval
overlaps an order-eligible instant, which is what the migrated historical path
does with the same profiles. All five public profiles run. `always_open` admits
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

Signal callbacks retain the legacy backtester Python callback shape and receive
a mutable shallow Copy-on-Write working frame over the engine-owned canonical
frame for the instrument's whole executed timeline. The pass runs once per run
— and again only where a scheduled parameter change makes the published columns
stale — rather than once per candle, so a signal must be a function of its own
row rather than of how many rows the callback was handed.
`calculate_indicators`, `calculate_entry_trend`, and `calculate_exit_trend`
must each return a `pandas.DataFrame`; `list[dict]` and other compatibility
shapes are rejected. The canonical comparison snapshot is never passed to
strategy code, so in-place callback mutation cannot corrupt the validation
source. The latest row may contain boolean `enter_long` and `exit_long`
columns.
A signal on candle N becomes a market fill at candle N+1 open, never on N. A
final-candle signal fails because no next-open fill exists.

The engine injects minimal in-memory implementations of the existing
`TradeExecutor`, `DataProvider`, and `Repository` protocols. `bot_start` runs
once; this runtime does not invoke `bot_end`, so a strategy that implements it
is not called back. Entry control, risk exits, position adjustment, grid
ladders and cross-instrument ranking are executed through the callbacks that
declare them. No callback executes named signal filters: resolving a filter name
into a function is not part of this contract. A run that states a non-empty
filter list is refused when it is built rather than run with those names
ignored, and so is a strategy still defining the filter callback the contract
used to carry. A strategy that filters does so inside the signal callbacks it
already owns.
`DataProvider` has no market timestamps or data during `bot_start`; its raw and
analyzed methods return empty DataFrames. For the duration of a callback pass it
exposes the whole executed timeline — of every instrument, not only the one the
pass is about, since one clock bounds them all — and the analyzed frame starts
as the raw frame so the first callback of a pass reads a published frame. Outside a pass
every read is bounded by the candle the loop has reached, and an explicit
`current_time` bounds a read anywhere. Each strategy instance owns its analyzed
state, so two strategies on one instrument and timeframe cannot publish over
each other; they share the one simulation clock. Provider DataFrames are
mutation-isolated Copy-on-Write snapshots keyed by the exact pair and timeframe.
`bot_start` brackets a strategy instance's participation in a run; this runtime
does not invoke `bot_end`.
For each analysis pass, the engine creates one shallow Copy-on-Write working
frame and passes it through `indicators → entry → exit`. The callbacks may add
or update columns in place and return that same frame; returning a new frame is
also supported. Distinct parameter-schedule variants receive distinct working
frames while sharing untouched raw buffers.
Every callback may use vectorized pandas operations to add or update derived
and signal columns, but its returned index, row count/order, `date`, OHLCV
values, and canonical dtypes must exactly preserve the engine-owned
`CandleFrame` it was passed. A mutation fails before artifact publication.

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
existing legacy backtester runtime must be upgraded separately before both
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
same neutral values, including leverage `1`, disabled exit-profit-only
behavior, zero warmup bars, empty contracts/legacy keys/charts, and an empty
parameter schedule.

## Capability inventory alignment

These coarse package capabilities are `supported` only with the qualifications
below. The bundled manifest notes remain the machine-readable authority; this
table prevents "supported" from being read as a broader claim than the engine
makes.

| Capability | Manifest state | Exact public qualification |
|---|---|---|
| `strategy.callback.lifecycle` | `supported` | `bot_start` only |
| `margin.cash` | `supported` | leverage 1, no short, no liquidation, no funding |
| `margin.isolated` | `supported` | per-position liquidation at the resolved price |
| `margin.cross` | `supported` | shared collateral, breach wipes equity and stops the run |
| `calendar.trading` | `supported` | five profiles, load-time interval-overlap filtering |
| `cost.model` | `supported` | market entry and exit fills only |

## Strategy source

Each manifest strategy fingerprint is a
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
directories and neither path entry may itself be a symlink; the loader resolves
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

Named signal filters, order placement, reaggregation inputs, walk-forward
orchestration, and live/paper/deploy execution are outside this path and fail
closed where applicable. A run that reaches for one of them is refused when it
is built, before any callback is asked, rather than run with that part of its
behaviour dropped in silence: order placement from a strategy overriding the
callbacks that decide it, named filters from a run stating a non-empty filter
list or a strategy still carrying the retired filter callback, and the rest from
a strategy declaring the capability outright. A cash
margin account is refused at construction rather than run without a liquidation
rule.

## Checkpoint continuation (Python engine)

`engine.run_checkpointed(...)` returns a `CheckpointRunResult`: complete `trades`
and `equity`, an optional `BacktestCheckpoint`, `mode` (`full`, `resume`, or
`fallback_full`), `reason`, `active_events`, `warmup_events`, per-series `warmup` evidence, and
`elapsed_seconds`. `run_checkpointed_async` is the asynchronous equivalent. Use a
fresh engine for each invocation, with the same start, configuration and source
history and an extended end/as-of boundary.

```python
result = engine.run_checkpointed(
    producer_fingerprint=producer_fingerprint,
    generation_id=new_generation,
    checkpoint=previous_checkpoint,       # None for the first full run
    expected_generation_id=published_generation,
    source_gaps=venue_gaps,               # optional; see below
)
checkpoint_document = result.checkpoint.to_dict() if result.checkpoint else None
```

The native snapshot is an immutable private temporary MessagePack file. Capture
writes bounded chunks directly from engine state and computes SHA-256 while
writing, without a complete encoded tree, JSON checksum string or binary buffer. Public JSON constructors,
`payload_json`, `to_dict()` and `from_dict()` remain compatible and project only
when requested. `capture_checkpoint=False` omits a new snapshot while retaining
trades, equity and execution metrics; the default is `True`.
`intermediate_checkpoint_lead`, a positive `timedelta`, has a full run (a
fallback included) also checkpoint its last event at or before that long ahead
of its end, returned as `intermediate_checkpoint`. A resume from it over the
same inputs should end exactly where the full run did; the candidate build
compares the two (see below). A resume makes none, nor does a run too short to
have such an event. Reference publication
uses `msgpack_v2` binary files and can read older binary/JSON checkpoints.
Copies share the temporary file until its last owner is released. Public JSON
projection still computes the original logical checksum on request.

Persist checkpoint JSON with `BacktestCheckpoint.to_dict()` and read it with
`BacktestCheckpoint.from_dict()`. A raw checkpoint mapping can also be passed to
the runner. `producer_fingerprint` must name the engine and strategy code that
produced the checkpoint; a checkpoint from any other producer falls back to a
full run. The cursor names the union-timeline
ordinal, timestamp, ordered `(pair, strategy_id, timeframe)` participants and the
`after_equity_before_terminal_valuation` phase. The entire candle's funding,
risk, order and equity stages are atomic: partial-stage checkpoints are unsupported.

The checkpoint holds **open continuation state before terminal valuation**.
The returned results retain the existing `end_of_data` virtual closing trades and
costs used to value a finished run. Those closes, their callback mutations and the
terminal equity replacement never enter the checkpoint. Resuming the same target
runs zero active events and values the restored state again; extending the target
starts strictly after the stored cursor. A generation links the checkpoint to its
published result; their account/trade states intentionally differ at terminal
valuation.

A checkpoint carries no strategy state of its own, and a strategy declares
nothing to take part. A resume calls `bot_start()` as the full run does -- that
is where a strategy turns its parameters into the settings it trades by -- and
right after it the engine digests every attribute the strategy owns: its
instance attributes and the plain-data attributes of its classes, apart from
those the engine sets itself (services, grid ladders, the data-view clock, the
portfolio target cache). At the cursor it digests them again. If any changed,
the run makes no checkpoint and says which
(`strategy_state_mutated:<strategy_id>.<attribute>,...`); a scheduled parameter
is held to the value the schedule installed rather than to `bot_start()`'s. An
attribute with no data form, such as a client or a callable, leaves no
checkpoint either (`checkpoint_declined:strategy_state_undigestible:...`). A
resume compares its own post-`bot_start()` digests with the checkpoint's and
falls back to full when they differ (`strategy_start_revision:...`). State that
must carry from bar to bar therefore belongs in the repository (`set_kv`),
which the checkpoint carries, or in a portfolio decision's `state`. State kept
outside the strategy object, such as a module global, is not seen; the
resume check (`ohlryn candidate-resume-check`) is what catches a continuation
it changed. A
strategy still declaring the retired `checkpoint_state_version`,
`export_backtest_state()` or `restore_backtest_state()` is refused at preflight.
Indicator and trend computation must be deterministic, causal and free of
external side effects; execution and repository services are blocked during
resume preparation. Framework-owned grid state, data-view clock, repository
state, open positions, trade/order sequences, ledger, equity history and the
portfolio cycle (the admitted target, rebuilt from its repository document, and
the cycles left undecided) are restored separately. Numpy scalars a pandas-fed
strategy leaves in that state -- a computed stake or stop, a value in a trade's
`custom_data` or the repository -- are saved as their value and restored as the
same numpy type, since `1.0 / np.float64(0)` is `inf` where `1.0 / 0.0` raises;
as with a Python float, a non-finite one leaves no checkpoint. When the state
cannot be saved the reason says why, as in
`checkpoint_unavailable:CheckpointError:unsupported_engine_state:numpy.datetime64`.
This is not live-state recovery. V1 also declines checkpoints for undeclared candle inputs or auxiliary
series such as open interest and taker volume. WFA supports only the existing precomputed `parameter_schedule`; its
selection is recomputed at the cursor without replaying trading callbacks.

`resolve_warmup_budget()` returns `required_history_bars[timeframe]` as
declared. A strategy whose config has no `required_history_bars` is given
`ohlryn.warmup.DEFAULT_WARMUP_BARS`, 1000, where the setting is read, so every
consumer sees the same number. A stated count is taken as stated: 80 daily bars
asks for 80, and 0 asks for no history before the start.
A full backtest loads one shared source from the deepest start any strategy or
timeframe asks for, so a series can arrive with more history than it declared;
live fetches and resume prepares the declared count per timeframe.
The strategy's setting is the only input, and a strategy class declaring the
retired `warmup_bars` is refused. Scalar requirements apply to all declared
timeframes. Full, live, resume and the
Rust crate's `Backtester::history_start` use this resolver; live retains its
extra slot for an unfinished candle. Where a run's history begins is one
function, `ohlryn.backtest.engine.sessions.strategy_history_start`, which the
loop, the native provider and report prices all ask; a walk-forward window is
an ordinary run, so it loads its history the same way.
Session-bound
backtests request trading bars across closures. A young series with fewer bars is
valid; evidence reports target/available counts, first/last timestamps and
`leading_shortfall` rather than refusing the run.

Resume prepares
only the last `required_history_bars[timeframe]` (or 1000 where nothing is declared) observed candles at or
before the checkpoint -- at least the one at the checkpoint, even for 0 -- plus
appended data, for each declared timeframe and
strategy calendar. Each strategy gets its own budget even when a source is
shared. Original row labels and the global event ordinal are retained; warmup
feeds indicators but only events after the checkpoint execute trading callbacks.
An indicator whose value depends on where it started -- an exponential average,
or a rolling sum whose rounding carries its start -- differs from the full run's
at the cursor when its window is shorter than its memory: in its last bits for
a rolling sum, by more for an average the declared history does not reach.
Resume does not compare what the strategies computed, so the first kind never
sends a run full, and the second continues too and can trade differently. A
declared history long enough for the indicators is the strategy's to state;
`ohlryn candidate-resume-check` checks it for every strategy in a document:
each runs full on the given data, also checkpointing a day before the end, and
a resume from there must reproduce its trades, equity and continuation
exactly, or the check fails. A strategy that makes no checkpoint is reported as
skipped. `ohlryn build-candidate` does not run it. A strategy project runs it
in its own tests, on fixed data, for each strategy that checkpoints, so a
change that breaks a resume fails there; a difference only real data shows,
such as a hole or an indicator's last bits, is not checked before deployment.

Raw prefix validation is separate: scan one series at a time, validate the
entire old raw digest, then retain only the needed window for runtime reads.
Calendar and hole checks cover only the window the resume reads, which opens at
or before the prefix's last candle: a matching digest is the prefix the run that
made the checkpoint had validated, and a hole that appears in it is a revision
of that digest. Reuse that window instead of loading the source again. Funding
keeps its original validation range. Native source loaders may still read a whole
Feather/Parquet file while scanning; this is not a storage partition catalog.
The verified raw hash state is extended with new rows during capture, preserving
the same complete raw digest as full execution without retaining old raw frames.

Only inputs are evidence: the raw candles, funding and strategy start state
described here. Analyzed frames are neither kept nor digested. A checkpoint
made when they were (its evidence names `analyzed`) runs full once
(`analyzed_evidence_retired`) and captures the current evidence.
A series missing a candle between its
first and last still runs, without a checkpoint
(`checkpoint_declined:internal_candle_gap`; a resume falls back to full), unless
the caller states the hole in `source_gaps`:
`{(pair, timeframe): [(first_open, last_open), ...]}`, inclusive open-time spans
the venue confirmed it never published. Only those may be missing; the reference producer passes the holes it
records. The spans are not part of the checkpoint or its identity -- they decide
only whether one may be made, and the evidence hashes pin the data, so a hole
filled later forces full. An ended series that reappears beyond the cursor forces
full because the previous `pair_inactive` transition may no longer be valid.

A strategy on session candles (`session_bars_from`) is checkpointed on the finer
candles they are built from as well: those price the instrument around the
clock, so they are evidence and their holes are the ones judged (`source_gaps`
names them by that timeframe), while a session missing its candle is not a hole
of its own. A resume reads them from the open of the first session it warms up
on. A checkpoint made inside a session -- its run had no candle for that session
yet -- is not resumed over once the session has closed: the candle now under
the cursor is a revision of that evidence, and the run goes full.

Identity, producer, schema, compatibility, checksum, generation, cursor, data and
restore mismatches discard the attempted continuation and rebuild a fresh engine
for full execution. If full input completeness or active execution fails, the
exception propagates and no result is published. The checksum detects accidental
corruption; it is not a signature. Callers supply the producer fingerprint and
published generation and remain responsible for atomic publication and preserving
the previous successful reference on failure. Scheduling, composite fingerprints,
reference publishing and notifications are outside this engine API. Checkpoint
execution writes private temporary snapshots, but publishes no artifacts or
external messages.

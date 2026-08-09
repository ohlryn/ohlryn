# Ohlryn

Ohlryn is a research-to-live trading framework for external strategies.

The documentation is English-first. Korean translations live under `ko/`.

## Contracts

- [Indicator reference](indicators.md) — the complete 55-callable public
  surface, required OHLCV inputs, parameters, returns, and causal warm-up
  behavior.
- [Strategy source contract](strategy-contract.md) — canonical imports,
  callbacks, injected services, compatibility inventory, and capability states.
- [Trade runtime contract](trade-runtime-contract.md) — canonical runtime
  model parity, legacy codec fallbacks, and excluded vector-only behavior.
- [External strategy loader](strategy-loader.md) — trusted workspace source,
  deterministic catalog diagnostics, and explicit class selection.
- [Trading calendar runtime](trading-calendar.md) — canonical profiles,
  order-eligibility and next-open semantics, candle-overlap filtering, and
  library-backed NYSE holiday and early-close boundaries.
- [Market data contract](market-data.md) — canonical CandleFrame identity,
  interval-complete reads, strategy DataFrame projection, source adapters,
  historical/live lifecycle, and application query boundary.
- [Market data acquisition](market-data-acquisition.md) — obtaining public
  exchange candles into that same layout: the two Binance sources, the archive
  format properties that are undeclared and have changed, checksum
  verification, and how absence, failure and gaps are kept apart.
- [Strategy dependency ownership](strategy-dependency-ownership.json) — audited
  public/private/external/deferred disposition for migration dependencies.
- [Generic validation tools](validation-tools.md) — Monte Carlo trade
  resampling, candle perturbation and exact significance testing, the
  mechanism/policy boundary that keeps risk cutoffs out of the package, and the
  seed contract.

## Backtest Run Specs

- [Backtest engine](backtest-engine.md) — the executable backtest, with the
  fixed per-candle stage order, pandas DataFrame strategy callbacks,
  point-in-time signals, next-open fills, deterministic artifacts, a canonical
  physical regular-source strategy profile, and fail-closed unsupported scope.
- [Run artifact reporting](run-artifact-reporting.md) — strict v1 artifact
  reading, immutable canonical report inputs, scalar and structured metric
  values, and the query-time metric-set definitions registered over them.

- [Backtest config JSON Schema](backtest-config-schema.md) — versioned Complete
  config, Profile config, and Strategy config resources plus schema/runtime boundaries.
- [Legacy config translation contract](legacy-config-translation-contract.md) —
  test-only normalized envelope, ownership, identity, and private-adapter boundary.
- [Shared backtest/live config target](shared-backtest-live-config.md) — one
  strategy JSONC meaning, data/schedule/account boundaries, fingerprints, and
  generated release lock contract.
- [Deployment target contract](deployment-target-contract.md) — orthogonal
  trust/location targets, immutable deployment plans, and lifecycle receipts.

`ohlryn.backtest.ledger` owns the canonical single-settlement-currency cash
account ledger: additive cash movement, position lifecycle,
realized/unrealized PnL, and deterministic fill/trade/equity events. The engine
consumes it for every fill and equity observation, resolving per-candle
stages through the `candle_event_order_v1` execution policy, including
declared stop-loss/take-profit stage closes with historical gap semantics; cash and isolated
margin are supported (isolated applies the risk kernel's liquidation
decisions as forced closes); fixed-rate funding accrues per carried candle under
isolated and cross margin; a cross breach wipes equity to zero, records the
terminal zero equity row, and stops the run. Funding under cash margin,
shorting, and mixed settlement currencies fail fast before execution.

`ohlryn.backtest.spec` owns the public run-spec domain contract for external
workspace backtests. `ohlryn.config` is the JSONC parser/composer facade: it
accepts quoted-key JSON with comments and trailing commas, then resolves either
a Complete config or a Profile config plus one or more ordered Strategy config
files into an immutable `BacktestSpec`. Existing imports from `ohlryn.config`
remain compatible and re-export the exact canonical type objects from
`ohlryn.backtest.spec`.

The current schema is `schema_version: 1`. The Profile config owns account,
instrument registry, cost model, calendar, execution policy, mark policy,
liquidation policy, data, workspace, and report inputs. Strategy config files
only own a single `strategy` payload; profile-owned fields in strategy config
files are rejected as unknown top-level fields.

Account, instrument, cost, and calendar inputs are required and resolve to
immutable public types. There are no implicit account currencies, margin
aliases, cost defaults, or `USD == USDT` equivalence. The account's single
`settlement_currency` is also the run's reporting currency:

```jsonc
{
  "schema_version": 1,
  "account": {
    "settlement_currency": "USDT",
    "initial_cash": 10000,
    "margin": {
      "policy": "cash", // cash | cross | isolated
      "leverage": 1,
      "naked_short_enabled": false,
    },
    // Required only when an instrument settles in another currency.
    "fx_conversion": {
      "model": "external_series",
      "rates": [
        {
          "from_currency": "USD",
          "to_currency": "USDT",
          "series": "fx/usd-usdt",
        },
      ],
    },
  },
  "instruments": [
    {
      "id": "BTC-USD",
      "currency": "BTC",
      "settlement_currency": "USD",
      "type": "perpetual",
      "multiplier": 1,
      "tick_size": 0.1,
      "quantity_step": 0.001,
    },
  ],
  "cost_model": {
    "commission": {"enabled": true, "model": "proportional", "rate": 0.0004},
    "slippage": {"enabled": true, "model": "proportional", "rate": 0.0002},
    "funding": {"enabled": false, "model": "none", "rate": 0},
  },
  "calendar": {
    "id": "always_open",
    "kind": "always_open", // always_open | exchange | custom_weekly
    "version": "1",
    "timezone": "UTC",
  },
  "execution_policy": {
    "event_order": "candle_event_order_v1",
  },
  "mark_policy": {
    "policy": "position_worst",
  },
  "liquidation_policy": {
    "maintenance_margin_rate": 0,
  },
  "strategies": [
    {"id": "demo", "instrument_ids": ["BTC-USD"]},
  ],
}
```

When a strategy payload declares `instrument_ids`, it must be an array of
unique, non-empty IDs present in the profile registry. The field remains
optional for compatibility with strategies whose existing public contract does
not declare instrument ownership there. An executable `BacktestSpec` requires
at least one strategy and one instrument.

Resolved values use JSON-compatible types with string object keys. Integers are
limited to 512 decimal digits in both JSONC and direct constructors. This
resource bound is far above domain-scale money and precision inputs while
preventing parser or fingerprint failures on adversarial integer literals.
Duplicate JSONC object keys are rejected at every depth, and direct-constructor
containers must be acyclic. Container nesting is limited to 64: a root mapping,
list, or tuple has depth 1, each nested container adds 1, and scalar values do
not add depth.

Rates are decimal fractions, not basis points. Negative commission represents
a rebate and slippage cannot be negative. A positive funding rate means longs
pay and shorts receive; a negative rate reverses that direction. Enabled
commission and slippage currently support only `model: "proportional"`, while
enabled funding supports only `model: "fixed_rate"`. A zero-cost run still
declares all three components with `enabled: false`, `model: "none"`, and
`rate: 0`.

The only supported FX conversion model is `external_series`. Each mixed
settlement currency requires an exact directed `from_currency` → reporting
`to_currency` route; reverse routes and currency aliases are not inferred.

`TradingCalendarSpec` identifies one canonical order-eligibility profile. The
public runtime supports `always_open`, `us_rth`, `nyse_rth`, `cme_globex`, and
`off_us_rth`, including DST-aware next openings and separate candle interval
filtering. `nyse_rth` adds library-backed NYSE holiday and early-close session
boundaries; `us_rth` remains weekday-only. Candles are filtered into the declared profile at load time, keeping every bar whose interval overlaps an order-eligible instant, so session judgement never enters an execution loop.
Custom-provider, custom early-close override, and reaggregation behavior remain
unsupported. See the
[trading calendar runtime contract](trading-calendar.md). The public spec can
declare external FX inputs, but no runtime applies them, so a run declaring one
is refused rather than run without it. Proportional cost application is owned at
market entry and exit fills; execution timing other than the next candle's open
remains unsupported.

## Execution Policy and Stage Order

Every run must declare `execution_policy.event_order`; there is no implicit
default. The only public identifier is currently `candle_event_order_v1`, resolved
as an immutable `ExecutionPolicySpec`. Missing fields, extra fields, and unknown
policy identifiers fail before execution.

`ohlryn.backtest.resolve_execution_stage_order` exposes the deterministic stage
precedence for later engine use. Its complete order is:

1. `funding`
2. `liquidation`
3. `stop_loss`
4. `entry`
5. `position_adjustment`
6. `exit`
7. `grid`
8. `ranking_entry`
9. `take_profit`

The resolver accepts only a list or tuple of stage identifiers. It preserves
duplicates and Python's stable relative order for equal stages, while rejecting
unknown identifiers. Funding is the pre-resolution account accrual stage;
price-event resolution is risk-first from liquidation through take profit.
Because the risk stages precede entry and position adjustment, runtimes must
separately re-evaluate risk in the same candle after opening or increasing
exposure; moving one risk callback ahead of entry is not sufficient. The
resolver only orders stage declarations; callback execution, position
accounting, cost application, funding settlement, and liquidation application
remain outside the resolver. Mark and liquidation calculations are the separate
pure-kernel contract below.

### Why liquidation precedes the declared stop

Intuitively a long's stop-loss sits above its liquidation price, so on a real
path the stop would usually trigger first. `candle_event_order_v1` still
resolves liquidation before `stop_loss` as a deliberate, conservative modeling
choice for candle-resolution research:

- **The intra-candle path is unknown.** When one candle's low breaches both
  the stop and the liquidation price, assuming the stop filled first at its
  declared price picks the most optimistic reconstruction of the worst candle.
- **Stops have no fill guarantee; liquidation engines do not wait.** In a
  crash or wick candle a stop market order can fill far through its trigger
  or lose the race entirely, while an exchange liquidation engine acts
  unconditionally on the mark price.
- **Bias the error against the strategy.** Treating any candle that touched
  the liquidation price as liquidated understates rather than overstates
  performance, which is the correct default for research results that gate
  real deployment.

The historical simulator ran liquidation last in the candle for a different
reason: later stages such as grid fills add exposure mid-candle, and a single
end-of-candle check was the one place that saw all of it. `candle_event_order_v1`
replaces that design with the re-application rule above — every fill that opens
or increases exposure (entry, position adjustment, and grid when it ships)
re-applies the same candle's liquidation decision immediately, so late-stage
exposure keeps exactly the coverage the end-of-candle check provided, while
carried exposure is judged before any exit can rescue it at a better price.

For the same reason a liquidation decision is never skipped because a safer
declared stop exists on the position; the historical simulator's stop-safer
skip was deliberately removed when this contract was adopted. A path-aware
variant — fill the stop first whenever the candle opens above it, since a
monotonic path must cross the stop before reaching the liquidation price, and
keep liquidation-first only for gap-through opens — is a recognized sound
alternative. It is intentionally not part of `candle_event_order_v1`; if
adopted it will ship as a new versioned policy identifier rather than a
behavior change to this one.

## Mark and Liquidation Risk Kernel

Every run declares both `mark_policy` and `liquidation_policy`; neither has an
implicit default. The exact mark identifiers are `position_worst` and
`underlying_netting`. `maintenance_margin_rate` is a finite decimal fraction in
`[0, 1)`. Cash requires `position_worst` and rate `0`. Cross and isolated require
a rate strictly between `0` and `1`; only cross may use `underlying_netting`,
while isolated requires `position_worst`.

`ohlryn.backtest.evaluate_liquidation` is a pure, storage-agnostic risk kernel.
It accepts exact immutable `RiskPosition` values, a unique instrument registry,
and exactly one keyed `Candle` for every active instrument. Position IDs and
registry instrument IDs must be unique, position leverage cannot exceed the
account limit, and missing or excess candle keys fail before evaluation. All
active candles must have exactly the same `open_time`, so one decision never
mixes evaluation timestamps. `InstrumentCandle` does not carry a timeframe, so
the caller must also supply every active candle from the same timeframe and
evaluation interval; equal `open_time` alone does not prove that condition.
Active instruments must settle in the account settlement currency: an FX-series
declaration alone is insufficient because this kernel receives no FX rate
values. Unused registry instruments do not participate in this preflight. It
returns an immutable
`LiquidationDecision` containing the resolved marks, detailed forced-close
events, affected position IDs, and cross-account summary fields. The decision
is not an execution receipt and does not mutate cash or positions.

With `position_worst`, longs mark at candle low and shorts at candle high.
`underlying_netting` first groups signed absolute close notional by the exact
`InstrumentSpec.currency`: a net-long group marks every member at its low, a
net-short group at its high, and a flat group at close. Currency aliases and
cross-currency netting are not inferred. Each raw numeric exposure operand is
normalized to an exact rational before multiplication and aggregation, avoiding
binary-float drift and underflow in this sign-only decision. If close-notional is
zero, signed base exposure determines the direction; only a group flat on both
measures marks at close.

Cash resolves marks and never liquidates. Cross computes
`equity = current_cash + sum(unrealized_pnl)` and
`maintenance = sum(abs(mark * quantity * multiplier) * rate)`. Equity from one
position therefore offsets another under shared collateral. A breach occurs at
`equity <= maintenance`; every open position receives a forced-close event at
its resolved mark, the decision sets the terminal equity override to `0`, and
the run is marked stopped. With no open positions, maintenance is zero: zero or
positive cash continues, while negative cash is terminal insolvency and stops
with the same zero-equity override but no forced-close events.

Isolated evaluates each position independently. Its liquidation prices are
`entry * (1 - 1 / leverage + rate)` for a long and
`entry * (1 + 1 / leverage - rate)` for a short. Equality at the candle low or
high is a breach. Only breached positions receive events; unaffected positions
remain active and the run does not stop. Isolated evaluation requires a
strictly positive entry price. To preserve this conservative price formula,
isolated event maintenance uses entry notional,
`abs(entry * quantity * multiplier) * rate`; cross maintenance instead uses
current marked notional as described above.

`ohlryn.backtest.calculate_maintenance_margin` exposes that per-position
requirement on its own, so a caller holding its own position book computes the
same number without restating the arithmetic. It takes a keyword-only
`mark_price`, `quantity`, `multiplier`, and `rate`, returns
`abs(mark_price * quantity * multiplier) * rate` unrounded, and rejects a
non-finite mark, a non-positive quantity or multiplier, and a rate outside
`[0, 1)`. Notional is absolute, so a negative mark never yields a negative
requirement. The caller owns which price counts as the mark and how the
per-position requirements aggregate; `evaluate_liquidation` computes both its
cross sum and its isolated event maintenance from the same single arithmetic
definition. Validation belongs to the public boundary, not to the kernel's
per-candle evaluation loop, so the kernel reaches that shared arithmetic
directly from values its own specs already validated.

`margin.cash` covers one long cash position, the entry sufficiency check, and
per-event cash risk evaluation; the event-driven runtime refuses a cash account
outright, because it resolves no cash-account liquidation. `margin.cross` and
`margin.isolated` are applied by that runtime, long and short alike, at the
leverage each strategy declares. This kernel does not implement partial
liquidation or ADL, and the capability manifest states what each runtime applies
of what it offers.

## Cost Accounting Kernel

`ohlryn.backtest.calculate_fill_cost` resolves proportional commission and
slippage without depending on an engine or storage adapter. Long open/add and
short close/reduce actions buy; long close/reduce and short open/add actions
sell. With `impact = abs(reference_price) * slippage_rate`, buys execute at
`reference_price + impact` and sells at `reference_price - impact`. Execution
notional is always `abs(execution_price) * quantity * multiplier`. Commission
is that absolute notional times the signed commission rate, so a negative rate
remains a rebate. Slippage is recorded separately as the non-negative absolute
price difference times quantity and multiplier. Disabled components contribute
zero, and no result is rounded. The adverse `execution_price` is the sole
economic owner of slippage: position PnL uses that price, while a slippage
`CostEvent` reports the same impact and must never be debited a second time.

`ohlryn.backtest.calculate_funding_cost` accepts positive absolute notional.
For a positive funding rate, a long receives a positive cost (pays) and a short
receives a negative cost (is credited); a negative rate reverses those signs.
Disabled funding returns zero.

Each `CostEvent` has an aware UTC timestamp, a non-empty application ID, one of
the exact `commission`, `slippage`, or `funding` components, and a finite amount.
Commission and funding remain signed; slippage must be non-negative.
`CostLedger.record` validates and detaches an exact `CostEvent`, accepts an
application ID only once, and performs no sorting or aggregate calculation, so
recording is constant-time. Type, component, and duplicate failures occur before
mutation. The result-only immutable snapshot revalidates fresh event copies,
orders them by application ID, keeps component totals separate, and exposes
their sum as `total_cost` for economic reporting. Mutating an event from an old
snapshot cannot affect the ledger or a later snapshot. Its `cash_delta` is
`-(commission_total + funding_total)`;
slippage is deliberately excluded because execution prices already realize it.
Snapshot aggregation is deterministic and may raise `SpecValidationError` if a
mixed numeric sum is not finite; such a failure does not alter recorded events.
The pure kernel remains engine-agnostic. The event-driven engine now owns
market entry/exit application timing and therefore supports `cost.model` only
for its narrow proportional-fill path. Funding and all broader execution
semantics remain unsupported.

## Run Artifacts and Randomness

`ohlryn.backtest.RunManifest` records artifact schema version `1`, one safe
run ID, an exact UTC creation timestamp, the Ohlryn package version, a detached
canonical `BacktestSpec` snapshot and its SHA-256 fingerprint, and sorted
strategy, data, schedule and series fingerprint maps. Every strategy payload
must declare a non-empty unique `id`, and strategy fingerprint keys must exactly
equal those IDs. Data fingerprint keys must exactly equal the declared
instrument IDs; v1 records one aggregate normalized `CandleFrame`/data
fingerprint per run instrument.

The manifest records no build version and no seed. Neither is a fact about the
run: the loop consumes no randomness, so a seed recorded here would attest a
number nothing could have used, and a release identity is something only a
caller that has one can state. Funding likewise carries no fingerprint map --
funding is fully represented in the spec as disabled `none` or enabled
`fixed_rate`, and a field that could only ever be empty attested nothing. A
future external funding-series contract will introduce coverage rather than
reserve a slot for it now.

Fingerprint-map keys are exact trimmed UTF-8 strings of at most 4096 encoded
bytes; values are lowercase 64-character SHA-256 hex strings. Stable keys reject
every Unicode `Cc` control, including C0, DEL, and C1. Surrogates are rejected as `SpecValidationError` rather than failing
later during serialization. Multiple strategies remain separately keyed rather
than collapsed into one aggregate fingerprint.

`resolve_seed` preserves an explicit seed, including `0`, and resolves 64 bits
from the operating system's cryptographic entropy source when given none. It is
consumed by the validation tools, which genuinely draw randomness.
`derive_child_seed(parent, stable_key)`
is independent of Python hash randomization and iteration order. Its exact v1
preimage is the ASCII domain `ohlryn.backtest.child-seed.v1` plus a NUL byte,
the parent as eight big-endian bytes, the UTF-8 key length as eight big-endian
bytes, and the exact UTF-8 key; the first eight bytes of SHA-256 become the
big-endian child seed. Stable keys are non-empty, trimmed, control-free exact
UTF-8 strings of at most 4096 encoded bytes and are never case-folded or
path-normalized.

`RunArtifact` detaches an in-memory summary plus ordered strict JSON raw
datasets. Canonical persistence is `manifest.json` and present datasets under
`data/*.jsonl`; the in-memory summary is deliberately excluded. The closed
manifest content index records availability, canonical path, media type,
record-schema version, SHA-256, row count, and ordering key. Serialization uses
sorted object keys, compact separators, unescaped non-ASCII, finite numbers,
and one trailing newline per record. The same artifact therefore produces
byte-identical files and a stable content fingerprint.

`LocalRunArtifactStore` is POSIX-only and fails explicitly when directory-FD,
no-follow, and `flock` support are unavailable. It pins an opened non-symlink
root directory, writes the complete canonical tree into an owned sibling
temporary directory,
and atomically renames that complete directory into place. A root-local
exclusive reservation serializes cooperating `LocalRunArtifactStore` writers;
inside that reservation the destination is rechecked before publication. Thus
cooperating writers get atomic visibility and no overwrite: concurrent writes
of one run ID yield one success and one `FileExistsError`, while different run
IDs accumulate. Write or publication failures remove only the writer's owned
temporary directory.

External mutation of the artifact root during a write and crash durability are
unsupported. In particular, this local coordination contract does not claim to
prevent an unrelated process from racing publication with an arbitrary empty
target. The store does not implement a general security boundary or cloud
storage.

The event-driven engine supports `report.run_artifact` and
`randomness.seeded` by requiring an explicit seed and producing this exact local
artifact. The kernel itself remains reusable and storage-agnostic. Existing v1
artifacts can be read into an immutable canonical report model and queried for
any registered metric set described in
[run artifact reporting](run-artifact-reporting.md). Release-lock workflows,
broader performance metrics, WFA orchestration or fitness, and private/vector
assets remain outside the tracer.

## Candle Inputs

`ohlryn.data.candles` owns the immutable, storage-agnostic `Candle` and
`CandleFrame` contracts. A candle contains an aware UTC `open_time` and finite
OHLCV numbers. Volume cannot be negative, and high/low must enclose open and
close. Its interval is half-open: `[open_time, open_time + timeframe)`.

A frame belongs to one non-empty instrument ID and one positive `timedelta`.
Rows must already be strictly ascending, unique, and non-overlapping by their
half-open intervals. The next candle may begin exactly at the previous endpoint;
later starts preserve gaps. Construction does not sort, fill gaps, filter
sessions, or aggregate bars. Every interval endpoint must fit Python's
`datetime` range. Mapping rows are validated against the exact OHLCV shape and
detached into immutable candles. Zero-offset timestamps normalize to
`datetime.UTC`, while naive and non-zero offset timestamps are rejected.
UTC validation reads `utcoffset()` exactly once; failures are reported as
`SpecValidationError`. After that zero-offset check, normalization detaches the
original calendar fields and `fold` into a base `datetime` with `datetime.UTC`.
It does not invoke an overridable `astimezone()` implementation or repeat a
stateful offset lookup. `CandleFrame.fingerprint()` is deterministic and treats
integral integers and floats as the same numeric value.

```python
from datetime import UTC, datetime, timedelta

from ohlryn.data import CandleFrame

frame = CandleFrame(
    instrument_id="BTC-USDT",
    timeframe=timedelta(minutes=5),
    candles=[
        {
            "open_time": datetime(2026, 1, 1, tzinfo=UTC),
            "open": 100,
            "high": 110,
            "low": 90,
            "close": 105,
            "volume": 12,
        }
    ],
)
```

Source adapters, point-in-time reads, strategy DataFrame projection,
reaggregation, and historical/live lifecycle are specified by the
[market data contract](market-data.md). Calendar-aware interval filtering is
also described in the [trading calendar runtime contract](trading-calendar.md).
Execution arrays, signals, and parameter-schedule projections remain outside
the data core.

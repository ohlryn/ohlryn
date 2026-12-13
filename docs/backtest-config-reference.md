# Backtest config field reference

This page answers two different questions for every v1 config field:

1. What values does the config contract accept?
2. Does the current `ohlryn backtest` runtime actually use that value?

Those are not the same boundary. JSON Schema validation proves only structural
validity; an open object may still contain a field this runtime refuses, and a
valid public spec may describe a capability the current engine does not execute.
See [Backtest Config JSON Schema v1](backtest-config-schema.md) for authoring and
validation mechanics and [Configuration, account and costs](config-and-account.md)
for the accounting model.

Treat this page as a lookup, not a first-run checklist. Start with the
[configuration guide](guide/configuration.md), rely on the documented defaults,
use [Advanced settings](guide/advanced.md) to decide which control you need, and
return here for its exact accepted values.

## Support labels

| Label | Meaning |
|---|---|
| **Executed** | The current event-driven engine reads the value and it can affect the run |
| **Validated / recorded** | The value is validated and retained in the resolved spec or artifact, but the current engine does not fully apply it |
| **Refused** | The public v1 spec can represent the value, but `ohlryn backtest` stops during engine assembly |
| **Strategy-owned** | The engine supports the field shape, while the selected strategy class defines the permitted names or behavior |

This reference documents the current contract; it does not change the schema.

## Authoring surfaces and root fields

A Complete config contains Profile fields plus `strategies`. A composed run uses
one Profile config and one or more Strategy config files. A Strategy config has
only a single `strategy` payload.

| Field | Required | Accepted value | Runtime status and meaning |
|---|---:|---|---|
| `schema_version` | no | anything | **Ignored.** Earlier documents carried `1`; readers accept it and new documents omit it |
| `account` | yes, Profile/Complete | closed object | Account and reporting assumptions; fields are below |
| `cost_model` | yes, Profile/Complete | object of three components, each a scalar (typed object also accepted) | Commission, slippage, and observed funding switches |
| `calendar` | yes, Profile/Complete | one of five IDs | Selects the session profile |
| `execution_policy` | yes, Profile/Complete | closed object | Selects within-candle event order |
| `mark_policy` | yes, Profile/Complete | bare policy-name string (typed object also accepted) | Selects how open positions are marked for risk |
| `liquidation_policy` | yes, Profile/Complete | bare rate number (typed object also accepted) | Supplies the maintenance-margin rate |
| `data` | no | object; schema-open | Runtime accepts only the fields listed under [Data](#data) |
| `workspace` | no | object; schema-open | Runtime accepts only the fields listed under [Workspace](#workspace) |
| `strategies` | yes, Complete only | non-empty array of strategy payloads | Strategies assembled into one shared-account run |
| `strategy` | yes, Strategy config only | one strategy payload | Added to the composed run in caller-supplied document order |

Fixed strategies declare `strategies[].instruments`. A strategy without that
array can use `live.instrument_universe` to discover locally stored historical
perpetual candles. Optional root `instruments` freezes the registry used by
selectors. See [historical discovery](#historical-instrument-discovery).

## Several complete candle documents

`ohlryn backtest --config a.json b.json` (or repeated `--config`) composes a
single shared-account portfolio. File-local project/schedule paths resolve first;
strategy order, IDs, weights and parameters remain intact. Common account/window/
policy/workspace conflicts are refused; cost/exchange differences become existing
strategy overrides. `--strategy` selects across all input IDs. Single allocation
configs retain their own route. See [the browser workflow and input semantics](guide/backtesting.md#several-configs-and-a-local-browser-report).

## Account and margin

| Field | Required | Accepted value | Runtime status and meaning |
|---|---:|---|---|
| `account.settlement_currency` | yes | non-blank string | **Executed.** Account, ledger, margin, equity, PnL, costs, and reporting currency. A differently settled instrument needs an explicit directed FX route |
| `account.initial_cash` | yes | finite number `>= 0` | **Executed.** Starting account capital |
| `account.margin.policy` | yes | `cash`, `cross`, or `isolated` | **Executed.** `cash` runs at leverage 1 with no short, no liquidation, and no funding; a long-only strategy at leverage 1 trades the same under `cash` and an unlevered `cross` |
| `account.margin.max_leverage` | no | finite number `> 0` or `null`; cash permits only omitted or `1` | **Executed as an optional permission ceiling.** Omitted/`null` leaves cross and isolated uncapped. A finite value is checked against configured/default `custom_leverage` during assembly and again at each fill; it does not set strategy leverage |
| `account.margin.short_enabled` | no | boolean; cash permits only omitted or `false` | **Executed as an account permission.** It defaults to `true` for cross/isolated and `false` for cash. Strategy `can_short` gates short-candidate generation; this account permission is checked at each short fill, and a violation fails the run before ledger mutation |
| `account.fx_conversion` | no | `null` or FX object | **Executed** by the Python backtest engine. Omit it when every instrument settles in the account currency |
| `account.fx_conversion.model` | with FX object | `fixed_rate` or `external_series` | **Executed.** One explicit model applies to every declared route; other backends refuse FX before execution |
| `account.fx_conversion.rates` | with FX object | array of unique complete rate objects | Directed routes must cover every instrument settlement currency that differs from the account currency. Runtime also requires each `from_currency` → `to_currency` route to be unique even when `series` differs |
| `account.fx_conversion.rates[].from_currency` | yes per rate | non-blank string | Source settlement currency; must differ from `to_currency` |
| `account.fx_conversion.rates[].to_currency` | yes per rate | non-blank string | Destination/reporting currency |
| `account.fx_conversion.rates[].rate` | fixed rate | finite positive number | Constant multiplier from source currency into account currency; the example declares USD→USDT at `1.0` |
| `account.fx_conversion.rates[].series` | external series | relative path identifier | Reads `<data directory>/<series>.csv`; no automatic inverse route or acquisition |
| `account.fx_conversion.rates[].max_age_seconds` | no, external series | positive integer; default `604800` | Refuses a quote after this many seconds from its publication time |

An external FX CSV has exactly `observed_at,available_at,rate` columns. Timestamps
must include a UTC offset, `available_at` must strictly increase and cannot
precede observation, and rates must be finite and positive. A lookup uses the
latest rate published by that instant and fails when missing or stale. Candle
and FX bytes are fingerprinted in the run artifact. Detail records preserve
native amount, account amount, rate, and publication time. A constant rate has
no observation timestamp.

For exact liquidation behavior, see the
[engine capability inventory](backtest-engine.md).

## Instruments

Each strategy's `instruments` array holds a mix of two forms. A **bare id**
string in canonical `BASE/QUOTE` (spot) or `BASE/QUOTE:QUOTE` (linear
perpetual, settlement suffix must repeat the quote) form derives `currency`,
`settlement_currency`, and `type` from itself, with `multiplier` left
undeclared. A **full object** is required for an id outside that grammar, a
non-unit `multiplier`, or a `currency` that differs from the id's base; it is
closed, with `id`, `currency`, `settlement_currency`, and `type` required and
`multiplier` optional. Instrument IDs are the join key between config, candle
storage, strategy assignment, and run provenance. The engine reads each
strategy's declared instruments directly and refuses a traded ID that is
absent from them. Two strategies may declare the same id only when every
declaration resolves to identical metadata.

| Field | Required | Accepted value | Runtime status and meaning |
|---|---:|---|---|
| `instruments[]` (bare form) | -- | string matching `BASE/QUOTE` or `BASE/QUOTE:QUOTE` | **Executed.** Derives the full object below from the id itself |
| `instruments[].id` | yes (full form) | non-blank string; IDs must be unique at runtime | **Executed.** Strategy membership and candle lookup key |
| `instruments[].currency` | yes (full form) | non-blank string | **Executed.** Declared underlying used to group positions when `mark_policy.policy` is `underlying_netting`; it is not inferred from the ID |
| `instruments[].settlement_currency` | yes (full form) | non-blank string | **Executed.** Must match the account currency or have a declared directed FX route |
| `instruments[].type` | yes (full form) | `spot`, `perpetual`, or `synthetic` | **Executed for FX accounting.** Spot holds cash-funded inventory; perpetual reserves margin and settles PnL/funding. Funding data still follows the `:` suffix in the instrument ID |
| `instruments[].multiplier` | no | finite number `> 0` or `null` | **Executed when declared.** Base units represented by one contract. Quantity is contracts and notional is `price × quantity × multiplier`; stake sizing divides quantity by the multiplier. Omitted/`null` means no declared contract convention, so arithmetic uses a contract size of `1` |

Tick size, quantity step, minimum quantity, and minimum notional are not v1
backtest-config fields. The acquisition metadata surface and its venue coverage
are documented separately in [Market data acquisition](market-data-acquisition.md).

## Costs

Rates are decimal fractions: `0.0006` means 6 bp. All three components are
required, including disabled components. Documents write each one as a scalar:
a number (enabled proportional cost at that rate) or `false` for `commission`
and `slippage`, and `true`/`false` for `funding`. The rows below describe the
typed object each scalar resolves to, which is the form recorded in run
artifacts and also accepted as input; see
[Configuration, account and costs](config-and-account.md).

| Field | Required | Accepted value | Runtime status and meaning |
|---|---:|---|---|
| `cost_model.commission.enabled` | yes | boolean | **Executed.** Enables commission on executed fills |
| `cost_model.commission.model` | yes | `proportional` when enabled; `none` when disabled | No other commission model is supported |
| `cost_model.commission.rate` | yes | finite signed number; exactly `0` when disabled | Proportion of fill notional. A negative value is a rebate |
| `cost_model.slippage.enabled` | yes | boolean | **Executed.** Enables adverse execution-price adjustment |
| `cost_model.slippage.model` | yes | `proportional` when enabled; `none` when disabled | No other slippage model is supported |
| `cost_model.slippage.rate` | yes | finite number `>= 0`; exactly `0` when disabled | Proportion applied to execution price; negative slippage is refused |
| `cost_model.funding.enabled` | yes | boolean | **Executed.** When true, consumes observed 8-hour funding settlements for traded IDs containing `:`; there is no configured funding model or rate |

See [Cost kernel](cost-kernel.md) for the arithmetic and
[Report metric meanings](report-metrics.md) for report signs.

## Calendar and policies

Documents write `"mark_policy": "position_worst"` and
`"liquidation_policy": 0.005`; the `mark_policy.policy` and
`liquidation_policy.maintenance_margin_rate` rows name the recorded object
fields those scalars resolve to.

| Field | Required | Accepted value | Runtime status and meaning |
|---|---:|---|---|
| `calendar` | yes | `always_open`, `us_rth`, `nyse_rth`, `cme_globex`, or `off_us_rth` | **Executed.** Strategy trading session: the strategy reads the candles that overlap it, and decides and works a stop or target it watches itself only while it takes orders. A 24-hour instrument is still marked, funded and liquidated on every candle, and a stop or target resting at the venue (`live.stop_loss`/`live.take_profit` of `venue`) fills on any of them. A stock always follows its exchange's session. See [Reading a configuration](trading-calendar.md#reading-a-configuration) |
| `session_bars_from` | no | a timeframe finer than `timeframe`, splitting 09:30, 13:00 and 16:00 New York time, such as `30m` | **Executed.** For a 24-hour market on `1d` with `nyse_rth`: one daily candle per NYSE session built from these candles, which price the instrument. A session missing one of them has none and is listed under the manifest's `missing_sessions`. See [Session candles](trading-calendar.md#session-candles-and-fills-after-the-close). Refused for a stock, another timeframe or calendar; a live run builds them the same way |
| `after_close_fill` | no | `next_session_open` (default) or `immediate` | **Executed.** When a decision on a session's last candle fills: at the next session's open, or on the first market candle after the close. `immediate` is refused for a stock and a portfolio target; a live run decides then too |
| `execution_policy.event_order` | yes | `candle_event_order_v1` | **Executed.** The only supported within-candle event sequence |
| `mark_policy.policy` | yes | `position_worst` or `underlying_netting` | **Executed.** `isolated` margin requires `position_worst`; `cash` also permits only `position_worst` structurally |
| `liquidation_policy.maintenance_margin_rate` | yes | finite number `>= 0` and `< 1` | **Executed.** Must be `> 0` for `cross`/`isolated`; must be `0` for `cash` |

The behavioral differences are explained in
[Advanced — policy fields](guide/advanced.md) and the exact session definitions
in [Trading calendar](trading-calendar.md).

## Data

The run-level `data` block names the default source and optional window. An
individual strategy may override its exchange. Ohlryn derives the storage
location and market type instead of accepting duplicate settings.

| Field | Required | Accepted value | Runtime status and meaning |
|---|---:|---|---|
| `data.exchange` | yes in practice | non-blank string | **Executed.** Venue segment used to locate candle files |
| `data.start` | no | ISO-8601 UTC string ending in `Z` | **Executed.** Inclusive run start. If omitted, the earliest first candle of any instrument the run reads. An instrument trades only from its own first candle |
| `data.sources` | no | lowercase source name per `bars`, `splits`, `dividends`; per-symbol overrides under `symbols` | **Executed.** Main sources for stocks. When present the run reads the merged source-layered view and records it under `input_sources` in the manifest. See [Storage by source](guide/data.md#storage-by-source-and-the-one-view-a-run-reads) |
| `data.end` | no | ISO-8601 UTC string ending in `Z` | **Executed.** Inclusive run end. If omitted, the latest of the ends of the run's groups, a group being the instruments read at one venue, market type and timeframe. A group ends at the last candle every still-listed instrument in it has, so a refreshed store runs to its newest candle. An instrument whose candles stop more than a day before its group's newest is taken as delisted and does not shorten the group. An instrument whose candles stop before the run ends is not entered again; in a run with no stock, no FX conversion and every strategy on its instrument's calendar, its open position is also closed out at its last price. It must be after `start` |

`strategies[].data.exchange` selects that strategy's candle venue; when absent,
it inherits `data.exchange`. The same instrument ID cannot select different
sources within one run. Exchange `us` uses the stock file layout; other values
use the crypto layout. A mixed-source run refuses a missing primary candle file
and reports its resolved path. Whether a run reads one source or several, an
unstated window spans all of them, so a strategy whose instrument is listed late
does not cut another strategy's history.

Live loading and offline `live doctor` accept and validate the same strategy
override, including resolved run-manifest entries. It must contain only a
non-blank `exchange` string; empty, null, malformed and extra-field objects
are refused, and surrounding whitespace is trimmed. Live retains it as
historical metadata: every strategy still uses the run-level candle store
and the single `venue` feed/order connector. For example, root
`data.exchange: binance` with only WFA's `data.exchange: bybit` leaves Grid's
historical source on Binance and selects Bybit candles for WFA backtests.
It does not select a second live feed or store. Historical exchange metadata
is outside the live release fingerprint and verified-run settings comparison;
the manifest declaration is validated but does not attest live feed provenance.

CLI runs read candles from `<OHLRYN_ROOT>/data`; the local default is
`~/.local/share/ohlryn/data`, and `--data` overrides it for one run. Exchange
`us` derives the `stock` market type; every other exchange derives `crypto`.
Authored `dir` and `market_type` fields are rejected.

The configured timeframe is not resampled. A matching stored frame must exist;
see [Preparing data](guide/data.md).

For stock daily candles, a source date labels the exchange session: its open is
the executable timestamp, and its close becomes available at the actual NYSE
close (including early closes and DST). A close signal can fill at the next
eligible session open. A daily close also updates the last known valuation mark;
it does not create a fill. Existing protective orders follow the market's
trading calendar even when the strategy's calendar is closed. If only a daily
OHLC range reveals a protective trigger, the simulation submits a market exit
at the next eligible session open; it cannot reconstruct the intraday fill.

The runnable [mixed-source example](https://github.com/ohlryn/ohlryn/blob/main/examples/mixed-source-backtest/README.md)
contains Binance+US and Bybit+US configs, synthetic candles, and explicit
USD→USDT 1:1 conversion. Its crypto leg continues while the stock market is
closed. `ohlryn doctor --config ... --data ...` prints the effective source and
FX route before a run.

## Workspace

The schema also leaves `workspace` open, but the runtime accepts only these two
fields.

| Field | Required | Accepted value | Runtime status and meaning |
|---|---:|---|---|
| `workspace.source` | no | `external` only | **Executed.** Defaults to `external`, the only supported strategy source |
| `workspace.path` | no | non-blank path string | **Executed.** Workspace root; defaults to `[paths] strategies` in the nearest `ohlryn.toml`, then the config directory. `--workspace` overrides it |

The selected class must be importable from a physical Python module or regular
package under `workspace/strategies/`; see the
[Strategy loader contract](strategy-loader.md).

## Strategy payloads

The JSON Schema leaves a strategy payload open for composition compatibility.
The current runtime does not: it accepts exactly the fields below and refuses an
unknown field rather than silently ignoring it.

| Field | Required | Accepted value | Runtime status and meaning |
|---|---:|---|---|
| `id` | yes | non-blank string; IDs must be unique in the resolved run | **Executed.** Stable strategy-instance identity used for allocation, positions, caches, artifacts, and schedules. Resolved-spec preflight rejects a duplicate before strategy loading or candle I/O; artifact validation retains a defensive check |
| `class_name` | yes | non-blank string | **Executed.** Exact `IStrategy` subclass selected from the workspace |
| `instruments` | fixed cohort | non-empty array, each item a bare canonical id string or a full instrument object (see [Instruments](#instruments)); no duplicate ids | **Executed.** Instruments this strategy instance trades |
| `data` | no | object containing only a non-blank `exchange` string | **Executed.** Overrides the run-level candle source for this strategy; omitted inherits `data.exchange` |
| `signal_inputs` | no | array of `{kind: "candles", exchange, source, delivery: "closed", timeframe: "1d", calendar: "nyse_rth", symbols}` or  `{id, exchange, market_type, symbol, timeframe, required_history_bars}` | **Executed.** Closed candles of symbols the strategy reads and does not trade, from another market store; `series` and `live` delivery are refused. See [Signal inputs](guide/data.md#signal-inputs-deciding-on-data-the-venue-does-not-quote) |
| `timeframe` | yes | positive integer plus `m`, `h`, or `d`, at most `7d` | **Executed.** Candle frame requested for every assigned instrument |
| `strategy_params` | no | object or `null`; omitted/`null` uses the class defaults | **Strategy-owned.** A name must be a non-callable public class attribute and the value must match the default's broad type |
| `pair_params` | no | object keyed by this strategy's instrument IDs, or `null`; each keyed value is an object | **Strategy-owned.** Per-instrument overrides checked by the same rules as `strategy_params`; omitted/`null` means none |
| `capital_weight` | no | finite number `> 0`; default `1.0` | **Executed.** Share of shared account capital available to this strategy. Weights are not normalized |
| `parameter_schedule` | no | array of exact window objects, or `null` | **Executed.** Applies declared parameter changes over ordered, non-overlapping intervals; omitted/`null` means none |
| `parameter_schedule[].start` | yes per window | ISO-8601 instant | Start-inclusive bound |
| `parameter_schedule[].end` | yes per window | ISO-8601 instant later than `start` | End-exclusive bound |
| `parameter_schedule[].params` | yes per window | object | **Strategy-owned.** Names must be declared and, where contracts exist, schedulable with the declared kind |

For parameter type inference, gap behavior, and indicator recomputation, see
[Parameter schedules](guide/parameter-schedule.md). Strategy class attributes
such as `can_short` and `custom_leverage` are code-level strategy contracts; they
are not additional root config fields unless the class exposes them through
`strategy_params`. The history a strategy loads before the run is not one of
them: it is `required_history_bars`, and a class still declaring the retired
`warmup_bars` attribute is refused.

## Historical instrument discovery

A selector-only strategy keeps the existing `live.instrument_universe` form:

```json
"live": {
  "instrument_universe": {
    "source": "exchange", "quote": "USDT", "contract": "perpetual",
    "status": "trading", "refresh_interval_seconds": 300
  }
}
```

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
contracts are excluded for every supported combination. Unclear crypto metadata
remains unclassified. PAXG/XAUT-type tokens keep their venue crypto classification;
commodity opt-in does not reclassify those tokens. Historical selection uses
preserved product evidence without a current TRADING intersection; live selection
still requires TRADING. Explicit historical instruments remain a fixed cohort.

Omit the strategy's `instruments` and root `instruments` to discover candidates.
The source is `strategies[].data.exchange` or inherited `data.exchange`.
Discovery examines `<effective data root>/<exchange>/futures/`, requires preserved
[product classifications](guide/data.md#prepare-historical-product-classifications), and accepts
canonical `BASE_QUOTE_QUOTE-<primary timeframe>-futures.feather` candle names.
Funding, spot, unrelated sources/timeframes, and non-candle files are excluded.
Unclassified local candidates stop discovery; asset classes outside the requested policy are
excluded before timeframe checks. Every selected candidate must also have the declared informative candle timeframes;
missing required inputs and ambiguous settlement metadata are errors, with the
selector field and source directory identified. No download or live venue call
occurs. `status: trading` retains the live selector vocabulary; backtests retain
historical delisted members. A file's existence is a candidate identity, never a
future price/volume filter. Strategy listing/history and candle visibility rules
remain responsible for deciding when a candidate can actually trade.

`--data` resolves before discovery. Without it the ordinary project/Ohlryn local
root is used; multiple configs retain root-conflict checks and each file's own
workspace/schedule paths. Discovery runs independently for each strategy's
source and timeframe. An explicit root registry freezes selector membership;
fixed strategy arrays remain fixed even when a live selector is also present.

The manifest's `spec.instruments` records the resolved registry and
`spec.universe_membership` freezes each file's selector membership. Optional
`spec.universe_sources` records strategy membership, discovery file paths,
classification snapshot hashes and excluded candidates.
These receipts participate in the effective spec fingerprint; existing candle
and auxiliary-series fingerprints attest the data actually consumed. A stored
candidate without candles in the window and warmup retains its registry identity
with a deterministic empty-input fingerprint over instrument, timeframe, and
reader window. Missing files remain errors; no price candle is invented. New cache
files may expand the next run's cohort, changing its receipt/fingerprint/results.
For replay, retain the manifest and its data, or declare the same instruments
explicitly. Load and execute with the same `data_dir`; a conflicting execution
root is refused before simulation. Filename shorthand derives base currency,
quote settlement, perpetual type, and no non-unit contract multiplier. Special
metadata requires an explicit instrument object/registry.

From this checkout, the small runnable example uses existing guide strategies:

```sh
ohlryn backtest --config examples/guide-walkthrough/dynamic-universe.jsonc \
  --data examples/guide-walkthrough/data --output /tmp/ohlryn-dynamic --no-report
# Add --engine rust after building/installing examples/rust-provider/strategies.
```

The same selector form can replace the long instruments array of a cross-sectional
config while retaining that strategy's class, parameters, history, and costs.
Python callers pass `data_dir` to `load_backtest_spec`, `load_backtest_spec_file`,
or `load_backtest_spec_files`, then to `run_backtest`/`build_engine`.

Implementation baseline: Ohlryn `0cb314afc6723a957d596211b6ec07219458e163`
(2026-10-07). Backtest discovery uses local candle names and preserved product
metadata; a deployed reference does not rediscover, it reads the membership its
candidate resolved (`application/reference/producer.py::candidate_cohort`). Engine contract
checks live in `tests/test_historical_universe.py`; compiled Python/Rust CLI
parity is in `tests/test_rust_provider_example.py` (selector-only case). Both
backends produce the same trades, equity, and costs as the explicit cohort.
No trading-rule tests or consumer pins are changed.

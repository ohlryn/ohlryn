---
title: "Account settings"
section: "Configuration and data"
purpose: "Check how starting capital, account rules and costs affect a run."
---

# Configuration, account and costs

What one resolved configuration states: the account it settles in, the instruments it may trade, what trading costs, and when the market is open.

`ohlryn.backtest.ledger` owns the canonical single-settlement-currency cash
account ledger: additive cash movement, position lifecycle,
realized/unrealized PnL, and deterministic fill/trade/equity events. The engine
consumes it for every fill and equity observation, resolving per-candle
stages through the `candle_event_order_v1` execution policy, including
declared stop-loss/take-profit stage closes with historical gap semantics; isolated
and cross margin are supported (isolated applies its liquidation
decisions as forced closes); observed funding settlements accrue under isolated
and cross margin; a cross breach wipes equity to zero, records the
terminal zero equity row, and stops the run. Cash margin and mixed settlement
currencies fail fast before execution.

`ohlryn.backtest.spec` owns the public run-spec domain contract for external
workspace backtests. `ohlryn.config` is the JSONC parser/composer facade: it
accepts quoted-key JSON with comments and trailing commas, then resolves either
a Complete config or a Profile config plus one or more ordered Strategy config
files into an immutable `BacktestSpec`. Existing imports from `ohlryn.config`
remain compatible and re-export the exact canonical type objects from
`ohlryn.backtest.spec`.

A document carries no format version; an older one that still states
`schema_version: 1` reads the same, the field ignored. The Profile config owns
account, cost model, execution policy, mark policy, liquidation policy, data,
and workspace inputs. It does not own an instrument registry or a calendar:
each strategy declares the instruments it trades and its own `calendar`
(default `always_open`), and a run-level `calendar` is refused. Strategy config files only own a
single `strategy` payload; profile-owned fields in strategy config files are
rejected as unknown top-level fields.

For a field-by-field list of accepted values and the narrower set the current
runtime executes, see the [backtest config field reference](backtest-config-reference.md).

Account, instrument, and cost inputs are required and resolve to immutable
public types; each strategy's calendar defaults to `always_open`. There are no implicit account currencies, margin
aliases, cost defaults, or `USD == USDT` equivalence. The account's single
`settlement_currency` is also the run's reporting currency.

The following example shows the full public-spec shape. It is not runnable by
the current event engine because it declares both `cash` margin and FX
conversion; use the [field reference](backtest-config-reference.md) to separate
valid declarations from executable ones.

For cross and isolated runs, `max_leverage` is an account permission ceiling rather
than a value applied to every position; each strategy still requests its own
`custom_leverage`. The engine checks the strategy instance's current value at
each entry fill, so a runtime reassignment cannot exceed the account ceiling.
`short_enabled` is checked at the same boundary. It is independent of
strategy `can_short`: the strategy flag states whether the strategy may emit a
short, while the account flag states whether such a fill is permitted. Either
permission violation fails the run before the ledger mutates; it is not recorded
as a skipped entry or a successful artifact.

Only `policy` is required in `margin`. Cross and isolated accounts default to
no account-level leverage ceiling and permit short fills; add `max_leverage` or set
`short_enabled` to `false` only when the account should impose that
guardrail. Cash policy remains inherently one-times and long-only.

```jsonc
{
  "account": {
    "settlement_currency": "USDT",
    "initial_cash": 10000,
    "margin": {"policy": "cash"}, // cash | cross | isolated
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
  "cost_model": {
    "commission": 0.0004,
    "slippage": 0.0002,
    "funding": false,
  },
  "execution_policy": {
    "event_order": "candle_event_order_v1",
  },
  "mark_policy": "position_worst",
  "liquidation_policy": 0,
  "strategies": [
    {
      "id": "demo",
      "calendar": "always_open",
      "instruments": [
        {
          "id": "BTC-USD",
          "currency": "BTC",
          "settlement_currency": "USD",
          "type": "perpetual",
          "multiplier": 1,
        },
      ],
    },
  ],
}
```

A strategy's `instruments` array holds either a bare id in canonical
`BASE/QUOTE` (spot) or `BASE/QUOTE:QUOTE` (linear perpetual) form -- which
derives `currency`, `settlement_currency`, and `type` from the id itself -- or
the full object shown above, needed for an id outside that grammar (as `BTC-USD`
is here) or a non-unit `multiplier`. It must be a non-empty array with no
duplicate IDs. Two strategies may declare the same instrument id, but only
when every declaration resolves to identical metadata; a mismatch is refused.
An executable `BacktestSpec` requires at least one strategy and one instrument
declared somewhere across its strategies.

## What an instrument declaration decides

An instrument is not provenance the run writes down and ignores. The engine
reads it directly and never invents metadata for a pair it is asked to trade;
a run whose declarations omit a traded instrument is refused before it walks a
candle.

**`multiplier` is optional, and absent is not one.** No supported venue
publishes a contract multiplier, so requiring one would make every document
assert a contract convention it was never told about. An instrument that
declares none is counted in its own base asset. Writing `1` instead would be
indistinguishable from a document stating that this instrument's contract *is*
one base unit, which is the same distinction the venue metadata pass keeps.

**When declared, `multiplier` is the base units one contract stands for.** Quantity is counted
in contracts everywhere -- fills, positions, the trade dataset -- so every
notional is `price * quantity * multiplier`, and that one definition carries
commission, slippage, realized and unrealized profit, position margin,
maintenance margin and funding.

Sizing is stake-driven: a strategy states the quote-currency margin it wants to
commit, so `quantity = stake * leverage / (price * multiplier)`. The
consequence is worth stating plainly, because it is easy to expect the
opposite: **a multiplier changes the unit quantity is counted in and nothing
about the money.** The same stake on a 2x contract buys half as many contracts
over the same notional, pays the same commission, and realizes the same
profit. What it buys is a quantity in the venue's own contract units rather
than one this runtime made up.

**`currency` is the underlying.** Under `underlying_netting` it is what decides
which positions net against each other, rather than a prefix read off the
instrument id -- so a hedge whose two legs are named differently still nets.

**`settlement_currency` must be the account's.** This runtime converts nothing
between currencies, so an instrument settling elsewhere needs an FX route the
runtime then refuses to run; the boundary is preserved rather than crossed.

**`type` is recorded and never executed on.** Nothing in a run branches on it.
Whether funding accrues follows the settlement suffix in the instrument id, and
the candle layout is derived from `data.exchange` (`us` is stock; others are crypto). The
vocabulary is closed to `spot`, `perpetual` and `synthetic` so the record stays
comparable between runs -- an open string would let one document say
`perpetual` and the next say `perp` about the same instrument with nothing able
to disagree.

Resolved values use JSON-compatible types with string object keys. Integers are
limited to 512 decimal digits in both JSONC and direct constructors. This
resource bound is far above domain-scale money and precision inputs while
preventing parser or fingerprint failures on adversarial integer literals.
Duplicate JSONC object keys are rejected at every depth, and direct-constructor
containers must be acyclic. Container nesting is limited to 64: a root mapping,
list, or tuple has depth 1, each nested container adds 1, and scalar values do
not add depth.

Rates are decimal fractions, not basis points. Write `commission` and
`slippage` as a number to enable a proportional cost at that rate
(`"commission": 0.0004`), or `false` to disable it. Negative commission
represents a rebate and slippage cannot be negative. Write `funding` as `true`
or `false`; it has no configured model or rate: `true` consumes the
perpetual's observed 8h settlement series, where a positive rate makes longs
pay and shorts receive and a negative rate reverses that direction. A
zero-cost run writes `"commission": false`, `"slippage": false`, and
`"funding": false`. `mark_policy` is a bare policy name
(`"position_worst"`), and `liquidation_policy` is a bare maintenance-margin-rate
number (`0`).

**Recorded object form.** The engine resolves each of these values to a typed
object, and that object form is what it records in run artifacts -- the
manifest's `spec` and the spec fingerprint -- and what it reads back when a
recorded run is checked against a configuration. The example above resolves to:

```jsonc
{
  "cost_model": {
    "commission": {"enabled": true, "model": "proportional", "rate": 0.0004},
    "slippage": {"enabled": true, "model": "proportional", "rate": 0.0002},
    "funding": {"enabled": false},
  },
  "mark_policy": {"policy": "position_worst"},
  "liquidation_policy": {"maintenance_margin_rate": 0},
}
```

A disabled commission or slippage records as
`{"enabled": false, "model": "none", "rate": 0}`, and the only enabled model is
`proportional`. The object form is also accepted as input and resolves to the
identical value and fingerprint, so a document may mix both forms; new
documents should use the scalar form.

The only supported FX conversion model is `external_series`. Each mixed
settlement currency requires an exact directed `from_currency` → reporting
`to_currency` route; reverse routes and currency aliases are not inferred.

`TradingCalendarSpec` identifies one canonical order-eligibility profile. The
public runtime supports `always_open`, `us_rth`, `nyse_rth`, `cme_globex`, and
`off_us_rth`, including DST-aware next openings and separate candle interval
filtering. A config states only this ID; the registry resolves kind, version,
and timezone, and the run manifest records all four resolved fields.
`nyse_rth` adds library-backed NYSE holiday and early-close session
boundaries; `us_rth` remains weekday-only. Candles are filtered into the declared profile at load time, keeping every bar whose interval overlaps an order-eligible instant, so session judgement never enters an execution loop.
Custom-provider, custom early-close override, and reaggregation behavior remain
unsupported. See the
[trading calendar runtime contract](trading-calendar.md). The public spec can
declare external FX inputs, but no runtime applies them, so a run declaring one
is refused rather than run without it. Proportional cost application is owned at
market entry and exit fills; execution timing other than the next candle's open
remains unsupported.

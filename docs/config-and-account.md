# Configuration, account and costs

What one resolved configuration states: the account it settles in, the instruments it may trade, what trading costs, and when the market is open.

`ohlryn.backtest.ledger` owns the canonical single-settlement-currency cash
account ledger: additive cash movement, position lifecycle,
realized/unrealized PnL, and deterministic fill/trade/equity events. The engine
consumes it for every fill and equity observation, resolving per-candle
stages through the `candle_event_order_v1` execution policy, including
declared stop-loss/take-profit stage closes with historical gap semantics; cash and isolated
margin are supported (isolated applies the risk kernel's liquidation
decisions as forced closes); observed funding settlements accrue under isolated
and cross margin; a cross breach wipes equity to zero, records the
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
liquidation policy, data, and workspace inputs. Strategy config files
only own a single `strategy` payload; profile-owned fields in strategy config
files are rejected as unknown top-level fields.

Account, instrument, cost, and calendar inputs are required and resolve to
immutable public types. There are no implicit account currencies, margin
aliases, cost defaults, or `USD == USDT` equivalence. The account's single
`settlement_currency` is also the run's reporting currency:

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
  "schema_version": 1,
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
  "instruments": [
    {
      "id": "BTC-USD",
      "currency": "BTC",
      "settlement_currency": "USD",
      "type": "perpetual",
      "multiplier": 1,
    },
  ],
  "cost_model": {
    "commission": {"enabled": true, "model": "proportional", "rate": 0.0004},
    "slippage": {"enabled": true, "model": "proportional", "rate": 0.0002},
    "funding": {"enabled": false},
  },
  "calendar": "always_open",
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
a rebate and slippage cannot be negative. Enabled commission and slippage
support only `model: "proportional"`. Funding has no configured model or rate:
`enabled: true` consumes the perpetual's observed 8h settlement series, where a
positive rate makes longs pay and shorts receive and a negative rate reverses
that direction. A zero-cost run declares commission and slippage with
`enabled: false`, `model: "none"`, `rate: 0`, and funding with
`enabled: false`.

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

# What a config states

One config is the whole run: the account, what it trades, what trading costs,
when the market is open, where its inputs live, and which strategy trades what.

Start with the runnable shape below. It states the facts needed to reproduce the
run and leaves optional tuning alone: strategy parameters use their class
defaults, strategy capital weight is `1.0`, and a cross or isolated account has
no account-level leverage ceiling and permits short fills. Add a constraint or
override only when the run needs one.

Some facts cannot be inferred safely. There is no default account currency,
cost model, calendar, or execution policy, so those remain explicit.

```jsonc
{
  "schema_version": 1,

  "account": {
    "settlement_currency": "USDT",
    "initial_cash": 20000,
    "margin": {"policy": "cross"}
  },

  "cost_model": {
    "commission": 0.0006,
    "slippage": 0.0002,
    "funding": true
  },

  "execution_policy": {"event_order": "candle_event_order_v1"},
  "mark_policy": "position_worst",
  "liquidation_policy": 0.005,

  "data": {"dir": "data", "exchange": "demo-venue", "market_type": "crypto"},
  "workspace": {"source": "external", "path": "workspace"},

  "strategies": [
    {"id": "crossover-spot", "class_name": "CrossoverStrategy",
     "instruments": ["DEMO/USDT"], "timeframe": "1d",
     "calendar": "always_open"}
  ]
}
```

`cost_model.commission`/`slippage` take a number as shorthand for an enabled
proportional cost at that rate, or `false` to disable; `funding` takes a bare
`true`/`false`; `mark_policy` takes a bare policy name; `liquidation_policy`
takes a bare rate. `strategies[].instruments` takes a bare id in canonical
`BASE/QUOTE` (spot) or `BASE/QUOTE:QUOTE` (perpetual) form, which derives
currency, settlement_currency, and type from itself -- `DEMO/USDT` above has no
`:` suffix, so it derives to spot. The verbose object forms shown further down
this page remain fully supported for every one of these fields.

The shape above is the defaults-first starting point. The committed
`examples/guide-walkthrough/config.jsonc` adds strategy parameters, a parameter
schedule, capital weighting, and account guardrails so later guide chapters have
real features to explain; do not copy those options until you need them. For
every field's accepted values and current runtime support, use the
[backtest config field reference](../backtest-config-reference.md). The
[backtest config JSON Schema](../backtest-config-schema.md) owns editor and
structural validation mechanics.

## What you must state

Leave any of these out and the run is **refused**. Nothing stands in for them.

| Field | What it decides |
|---|---|
| `schema_version` | Which interpretation rules apply. Currently `1` |
| `account` | Starting capital, settlement currency, margin policy. The settlement currency is also the reporting currency |
| `strategies[].instruments` | What that strategy trades. Declared where it is traded, not in a run-wide registry |
| `cost_model` | Commission, slippage, funding |
| `execution_policy` | The order stages resolve in within one candle |
| `mark_policy` | **What price an open position is valued at** |
| `liquidation_policy` | The maintenance margin rate |
| `strategies` | At least one |

`data` and `workspace` are optional in the schema but **required in practice**.
Without `data` the run is refused for a missing `market_type`; without
`workspace` it looks for a `strategies/` directory beside the config and is
refused when there is none.

## What omission means

| Field | If omitted |
|---|---|
| `data.dir` | The directory the config file is in |
| `data.start` · `data.end` | Whatever extent the files hold |
| `workspace.source` | `external` — the only source this runtime knows |
| `workspace.path` | The directory the config file is in |
| `account.margin.max_leverage` | No account-level ceiling for cross/isolated |
| `account.margin.short_enabled` | `true` for cross/isolated |
| `strategies[].instruments[].multiplier` (full-object form only) | No declared contract convention; arithmetic counts one quantity as one base unit |
| `strategies[].calendar` | `always_open` -- open around the clock |
| `strategies[].capital_weight` | `1.0` |
| `strategies[].strategy_params` | The strategy class's own defaults |
| `strategies[].pair_params` | None |
| `strategies[].parameter_schedule` | None |

One strategy always carries `id`, `class_name`, `instruments` and
`timeframe`.

These defaults are enough for the first run. When you need to cap leverage,
forbid short fills, divide capital differently, override strategy parameters,
or schedule parameter changes, continue to [Advanced settings](advanced.md).
The [field reference](../backtest-config-reference.md) gives the exact accepted
values and runtime boundary for each option.

## Easy things to get wrong

**`account.margin.policy` is `cross` or `isolated`.** `cash` is valid in the
schema but refused here, because this execution path resolves no cash-account
liquidation. `settlement_currency` is the account's settlement currency and also
the **reporting currency**.

**Rates are decimal fractions, not basis points.** `0.0006` is 6 bp.

**`calendar` is stated per strategy.** Choosing what to trade is the strategy's
job, so the sessions it trades in are the strategy's statement too. Stating it for
the run is refused -- one value with two homes eventually disagrees with itself.
The value is one registry ID; the registry resolves its kind, version, and
timezone, and the manifest still records that complete resolved identity.

A calendar says when a strategy acts, not when the market has candles. Two
strategies may state different ones -- including for the same instrument, where
one works a market's regular hours and another what is left of the same day.
Each reads only the candles its own calendar keeps.

The run walks the union of the instants that have data, and an instrument
without a candle at one of them is skipped for that step.

**All three cost components are stated even when one is off.** Commission and
slippage use `enabled: false`, `model: "none"`, `rate: 0`; funding uses
`enabled: false`. Thus "left unsaid" and "disabled" stay distinguishable.

**Funding has no configured model or rate.** Enabling it makes the account use
the perpetual's observed `{instrument}-8h-funding_rate` settlement file. A
missing file refuses the run; an existing empty file means no settlement in the
window.

**The three policy fields change your numbers.** `execution_policy` decides the
order stages resolve in within a candle, `mark_policy` what price an open
position is valued at, and `liquidation_policy` the maintenance margin rate. The
example values are a fine starting point — what changes when you pick something
else is collected in [Advanced settings](advanced.md).

**Every entry in `instruments` is a bare canonical id or a full instrument
object.** A bare id in `BASE/QUOTE` (spot) or `BASE/QUOTE:QUOTE` (perpetual)
form derives its metadata from itself; anything else -- a non-canonical id, a
non-unit `multiplier`, a currency that isn't the id's base -- needs the full
object. Two strategies may share an instrument id only when their declarations
agree exactly. The `timeframe` is declared by the strategy and, as
[Preparing data](data.md) shows, becomes **part of the data file's path**.

**Leave `multiplier` out unless the venue defines how many base units one
contract represents.** If declared, it changes the unit in which quantity is
counted; the engine still sizes the same stake to the same notional. See
[Configuration, account and costs](../config-and-account.md) for the arithmetic.

**`capital_weight`** (`0.5` for the walkthrough's `crossover-perp`) is the share
of the account that strategy may spend. The account is shared and the weights
are not normalised.

## Where the inputs live

`data.dir` and `workspace.path` resolve **against the directory holding the
config file**, which is what makes the example run from anywhere. To move only
the locations:

```bash
ohlryn backtest --config path/to/config.jsonc \
  --data path/to/candles --workspace path/to/strategies
```

**Those two, plus `--output`, `--run-id` and `--created-at`, are the only things
the command line can override.** Overriding anything else would make the config
describe something other than what ran.

---

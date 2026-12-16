---
title: "Configure a backtest"
section: "Research"
purpose: "Choose strategies, instruments and account settings for a run."
---

# Set up a backtest

The config file tells Ohlryn what to trade, how much money to start with,
which costs to include, and where to read the data and strategy code.
Start with the example you ran in the installation chapter. Use the tables
below to check a setting before you change it.

This smaller example uses the strategy class's default parameters and a capital
weight of `1.0`. For cross and isolated accounts, it leaves account-level
leverage uncapped and allows short fills. Add limits only when you need them.
Account currency and costs must be explicit. A strategy's
calendar defaults to `always_open`; choose a different one if its market has sessions.

```jsonc
{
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

  "data": {"exchange": "demo-venue"},
  "workspace": {"source": "external", "path": "workspace"},

  "strategies": [
    {"id": "crossover-spot", "class_name": "CrossoverStrategy",
     "instruments": ["DEMO/USDT"], "timeframe": "1d",
     "calendar": "always_open"}
  ]
}
```

Write `cost_model.commission` and `slippage` as a plain number for an enabled
cost at that rate, or `false` to turn the cost off. `funding` is a bare
`true`/`false`, `mark_policy` a bare policy name, and `liquidation_policy` a
bare rate. This scalar form is the normal way to write these fields; the
engine records them as typed objects in run artifacts, described in
[Configuration, account and costs](../config-and-account.md).
Each strategy's `instruments` entry can be a bare id such as `DEMO/USDT`
(spot) or `BTC/USDT:USDT` (perpetual -- note the `:` before the settlement
currency); Ohlryn works out the currency, settlement currency, and type from
the id itself. The longer instrument object shown
further down this page is only for what an id cannot say.

The shape above is the defaults-first starting point. The committed
`examples/guide-walkthrough/config.jsonc` adds strategy parameters, a parameter
schedule, capital weighting, and account guardrails so later guide chapters have
real features to explain; do not copy those options until you need them. For
every field's accepted values and current runtime support, use the
[backtest config field reference](../backtest-config-reference.md). The
[backtest config JSON Schema](../backtest-config-schema.md) owns editor and
structural validation mechanics.

## What you must state

Check these fields first. The run refuses to start if one is missing.

| Field | What to put here |
|---|---|
| `account` | Starting cash, settlement currency, and margin policy. Reports use the settlement currency too |
| `strategies[].instruments` | What that strategy trades. Declared where it is traded, not in a separate top-level list |
| `cost_model` | Commission, slippage, and funding settings |
| `mark_policy` | The price used to value an open position |
| `liquidation_policy` | The maintenance margin rate |
| `strategies` | At least one strategy |

Also check `data` and `workspace`. The schema permits their omission, but
without `data` the run fails because `exchange` is missing. Without
`workspace`, a project setting can supply the source directory; otherwise it
looks for `strategies/` beside the config and fails if that folder does not exist.

## What omission means

You can leave these fields out when their defaults fit your run:

| Field | If omitted |
|---|---|
| candle data root | `ohlryn.toml` `[paths] data` in a strategy project; otherwise `<OHLRYN_ROOT>/data`; override with `--data` |
| `data.start` · `data.end` | Use the dates available in the files |
| `workspace.source` | `external`, the only supported source |
| `workspace.path` | `ohlryn.toml` `[paths] strategies` in a strategy project; otherwise the config folder. An explicit `workspace.path` in this document takes priority |
| `workspace.layout` | `direct` in an `ohlryn.toml` project, `nested` otherwise |
| `account.margin.max_leverage` | No account-level ceiling for cross/isolated |
| `account.margin.short_enabled` | `true` for cross/isolated |
| `strategies[].instruments[].multiplier` (full-object form only) | No declared contract unit; one quantity counts as one base unit |
| `execution_policy` | `candle_event_order_v1`, the only order events within a candle are handled in; the resolved spec records it either way |
| `strategies[].calendar` | `always_open`, open around the clock |
| `strategies[].capital_weight` | `1.0` |
| `strategies[].strategy_params` | Use the strategy class's defaults |
| `strategies[].pair_params` | No per-instrument overrides |
| `strategies[].parameter_schedule` | No scheduled changes |

Every strategy still needs `id`, `class_name`, `timeframe`, and either
`instruments` or a `live.instrument_universe` selector (see historical
instrument discovery in the [field reference](../backtest-config-reference.md)).

To cap leverage, forbid short fills, change capital shares or parameters, or
schedule changes, see [Advanced settings](advanced.md).
Check each option's exact allowed values and support in the
[field reference](../backtest-config-reference.md).

## Easy things to get wrong

**`account.margin.policy` is `cash`, `cross`, or `isolated`.** `cash` is for a
stock account: leverage 1, no short, no liquidation, and no funding.
`settlement_currency` is used for both settlement and reports.
`cross` shares collateral across positions; `isolated` checks collateral for
each position separately.

**Write rates as decimal fractions.** For example, `0.0006` means 6 basis
points (6 bp), or `0.06%`. One basis point is `0.01%`.

**Put `calendar` inside each strategy.** A top-level calendar is refused.
Use one registered calendar ID. Ohlryn looks up its kind, version, and timezone
and records all three in the manifest.

A calendar says when a strategy acts, not when the market has candles. Two
strategies may state different ones -- including for the same instrument, where
one works a market's regular hours and another what is left of the same day.
Each reads only the candles its own calendar keeps.

The run walks the union of the instants that have data, and an instrument
without a candle at one of them is skipped for that step.

**State all three cost settings, even to disable them.** `commission`,
`slippage`, and `funding` must each appear — omitting one is not the same as
disabling it. Write `false` to turn one off explicitly.

**Funding reads recorded settlements.** It has no config model or rate.
When enabled, it reads the perpetual's `{instrument}-8h-funding_rate` file.
A missing file stops the run. An existing empty file means there were no
settlements in that window.

**The three policy settings affect results.** `execution_policy` sets event
order, `mark_policy` sets the price used to value open positions, and
`liquidation_policy` sets the maintenance margin rate. Start with the example
values and see [Advanced settings](advanced.md) before changing them.

**Every entry in a strategy's `instruments` is a bare canonical id or a full
instrument object.** A bare id in `BASE/QUOTE` (spot) or `BASE/QUOTE:QUOTE`
(perpetual) form derives its metadata from itself; anything else -- a
non-canonical id, a non-unit `multiplier`, a currency that isn't the id's base
-- needs the full object. Two strategies may share an instrument id only when
their declarations agree exactly. The `timeframe` is declared by the strategy
and, as [Preparing data](data.md) shows, becomes **part of the data file's
path**.

**Use `multiplier` only for a venue-defined contract unit.** It says how many
base units one contract represents. It changes the quantity unit, but the
same stake still buys the same notional value. The calculation is in
[Configuration, account and costs](../config-and-account.md).

**`capital_weight` limits a strategy's share of account capital.** The
walkthrough uses `0.5` for `crossover-perp`. Strategies share the account;
Ohlryn does not rescale their weights to add up to one.

## Where the inputs live

An explicit `workspace.path` is relative to the config file's folder. The
project default, `ohlryn.toml` `[paths] strategies`, is relative to the folder
holding `ohlryn.toml`. Candle data defaults
to `<OHLRYN_ROOT>/data` (`~/.local/share/ohlryn/data` locally), so separate
checkouts reuse one store. To use other input locations for a run, pass:

```bash
ohlryn backtest --config path/to/config.jsonc \
  --data path/to/candles --workspace path/to/strategies
```

The command line can override those two locations and `--output`, `--run-id`,
and `--created-at`. Change other run settings in the config itself so the file
still describes what you ran.

---

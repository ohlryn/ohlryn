# What a config states

One config is the whole run: the account, what it trades, what trading costs,
when the market is open, where its inputs live, and which strategy trades what.

**The engine does not decide what you left unsaid.** There is no default account
currency, cost, or execution policy. Margin permissions are the deliberate
exception: a cross or isolated account is unrestricted unless you opt into a
`max_leverage` ceiling or `short_enabled: false`.

```jsonc
{
  "schema_version": 1,

  "account": {
    "settlement_currency": "USDT",
    "initial_cash": 20000,
    "margin": {"policy": "cross"}
  },

  "instruments": [
    {"id": "DEMO/USDT", "currency": "DEMO", "settlement_currency": "USDT",
     "type": "spot", "multiplier": 1}
  ],

  "cost_model": {
    "commission": {"enabled": true, "model": "proportional", "rate": 0.0006},
    "slippage": {"enabled": true, "model": "proportional", "rate": 0.0002},
    "funding": {"enabled": true}
  },

  "calendar": "always_open",
  "execution_policy": {"event_order": "candle_event_order_v1"},
  "mark_policy": {"policy": "position_worst"},
  "liquidation_policy": {"maintenance_margin_rate": 0.005},

  "data": {"dir": "data", "exchange": "demo-venue", "market_type": "crypto"},
  "workspace": {"source": "external", "path": "workspace"},

  "strategies": [
    {"id": "crossover-spot", "class_name": "CrossoverStrategy",
     "instrument_ids": ["DEMO/USDT"], "timeframe": "1d"}
  ]
}
```

The real thing, with comments, is `examples/guide-walkthrough/config.jsonc`.
Per-field permitted values are owned by the
[backtest config JSON Schema](../backtest-config-schema.md) and
[docs/index.md](../index.md).

## What you must state

Leave any of these out and the run is **refused**. Nothing stands in for them.

| Field | What it decides |
|---|---|
| `schema_version` | Which interpretation rules apply. Currently `1` |
| `account` | Starting capital, settlement currency, margin policy. The settlement currency is also the reporting currency |
| `instruments` | The registry of what can be traded. A strategy cannot name an id that is not here |
| `cost_model` | Commission, slippage, funding |
| `calendar` | The session. Candles are filtered into it at load time |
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
| `strategies[].capital_weight` | `1.0` |
| `strategies[].strategy_params` | The strategy class's own defaults |
| `strategies[].pair_params` | None |
| `strategies[].parameter_schedule` | None |

One strategy always carries `id`, `class_name`, `instrument_ids` and
`timeframe`.

## Easy things to get wrong

**`account.margin.policy` is `cross` or `isolated`.** `cash` is valid in the
schema but refused here, because this execution path resolves no cash-account
liquidation. `settlement_currency` is the account's settlement currency and also
the **reporting currency**.

**Rates are decimal fractions, not basis points.** `0.0006` is 6 bp.

**`calendar` is one registry ID.** The registry resolves its kind, version, and
timezone; the manifest still records that complete resolved identity.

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
else is collected in [Advanced — policy fields](advanced.md).

**Every entry in `instrument_ids` must be a registered id.** The `timeframe` is
declared by the strategy and, as [Preparing data](data.md) shows, becomes **part
of the data file's path**.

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

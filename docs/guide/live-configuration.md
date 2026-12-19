---
title: "Bot and exchange settings"
section: "Live operations"
purpose: "Choose the account, settlement currency, credentials and source of historical candles."
---

# Bot and exchange settings

## Bot configuration

One file defines the bot and its strategies. The paths below are relative to
`examples/live-walkthrough/bot.jsonc`. The example runs offline with orders disabled.

```jsonc
{
  "workspace": {"source": "external", "path": "workspace"},
  "account": {
    "settlement_currency": "USDT", "initial_cash": 10000,
    "margin": {"policy": "cross", "max_leverage": 1, "short_enabled": false}
  },
  "venue": {
    "exchange": "demo", "market": "futures", "position_mode": "one-way",
    "connector": "demo_venue:make_connector",
    "credentials": {
      "api_key_env": "OHLRYN_DEMO_API_KEY",
      "secret_key_env": "OHLRYN_DEMO_SECRET_KEY"
    }
  },
  "execution_policy": {"event_order": "candle_event_order_v1"},
  "cost_model": {
    "commission": 0.0005,
    "slippage": false,
    "funding": false
  },
  "mark_policy": "position_worst",
  "liquidation_policy": 0.005,
  "data": {"exchange": "demo"},
  "runtime": {"directory": "runtime", "account_audit_interval_seconds": 1, "orders": "disabled", "safety": {}},
  "strategies": [{
    "id": "demo-momentum", "class_name": "MomentumStrategy",
    "instruments": ["BTC/USDT:USDT"], "calendar": "always_open",
    "timeframe": "1h",
    "required_history_bars": 200,
    "informative_timeframes": [],
    "strategy_params": {"lookback": 20, "stake_amount": 100.0},
    "capital_weight": 1.0
  }]
}
```

## Settlement currency

Use one currency per bot. For USDC perpetuals on Binance or Bybit,
set `account.settlement_currency` to `"USDC"` and list matching contracts such
as `"BTC/USDC:USDC"` in `instruments`. For an exchange-selected universe, set
`live.instrument_universe.quote` to `"USDC"` as well. Position sizing applies
each strategy's `capital_weight` to the selected wallet balance. Balances in
other currencies do not contribute.

To run the same strategy in both USDT and USDC, use one bot per currency,
separate account or subaccount credentials, and a distinct `runtime.directory`
for each bot. Start a separate paper book for each currency too. Changing the
setting does not convert an existing paper balance or change the exchange's
collateral settings.

## Configuration fields

<div class="field-list" markdown="1">

| Field | What it states |
|---|---|
| `workspace.path` | Directory put on the import path while your strategy and plugins resolve, so a run keeps its code beside its config |
| `runtime.directory` | Where process observation, the checkpoint, trade store, event log and process lock live |
| `runtime.account_audit_interval_seconds` | Seconds between account checks. Default **60**. [How checks work](#account-checks) |
| `runtime.stream_safety_net_seconds` | Seconds between REST checks while the order stream is healthy. Default **300**. |
| `runtime.portfolio_limit_orders` | Removed. How a portfolio rebalance is sent -- at market or on a ladder of limits -- is the strategy's `execution` declaration ([Order execution](../portfolio-rebalance.md)), which the backtest reads too. A document that still states the block is refused with that pointer. A venue that takes no market order (KIS) refuses a portfolio strategy sent at market |
| `account.margin.policy` | `cross`, `isolated` or `cash`. Before the first decision, an order-enabled run asks the connector to assure the declared mode; how it does so depends on the venue. `cash` is for a venue with no margin account (`MARGIN_SUPPORTED = False`, KIS) and such a venue takes only `cash`; a mismatch is refused at assembly. The backtest resolves the same field |
| `venue.connector` | For a custom exchange connector factory. `binance`, `bybit` and `kis` need no line |
| `venue.testnet` | Ask the connector for its rehearsal endpoint. A connector that cannot be asked for one refuses rather than quietly using the live one |
| `venue.paper` | In place of `venue.credentials`: a paper account the run keeps itself, with its starting balance, fees and slippage ([Paper trading](paper-trading.md)). Needs `runtime.orders: "enabled"` |
| `strategies[]` | One strategy each, stated inline in this same document |
| `runtime.orders` | `disabled` (the default) or `enabled`. `enabled` also needs every strategy to name a `verified_run` that still matches. Where the orders go is the venue's account: the one `venue.credentials` opens, or `venue.paper` |
| `runtime.safety.account_observation_failure_threshold` | Halt entries after this many consecutive failed account checks. Omit to disable this trigger. |
| `runtime.safety.order_command_refusal_threshold` | Halt entries after this many consecutive order refusals. Omit to disable this trigger. |
| `runtime.plugins.repository` | Your own `ExecutionRepository`, instead of the portable file one |
| `runtime.plugins.event_sink` | Your own `EventSink`, instead of the portable JSONL log |
| `runtime.plugins.notifier` | Your own notifier, instead of the log |

</div>

Each `runtime.plugins.*` value is a `module:factory` reference, and the factory
is called with one keyword: `runtime_directory`, the run's own directory. A
factory that does not take it is refused at startup, naming both the reference
and what it was called with. The portable adapters this package ships are not
meant to be named here -- the run binds them to their paths itself, so they take
a path rather than a directory. Leaving a plugin field out is how you ask for
the portable one.

Every path resolves against the config file, so the same config is the same run
wherever it is checked out. A field this runtime does not read is refused rather
than ignored.

## Account checks

**With a healthy order stream**, fills arrive as events. Once the account has been
reconciled after connecting, REST checks the open orders, resting orders and displayed
balance every `stream_safety_net_seconds`. Checks may run up to 10% early to spread
the load. One list covers orders due on the same instrument. Only missing or changed
orders need individual requests. An event for an outside order triggers an immediate check.

**If the stream drops or reconciliation is pending**, the bot checks resting orders every
10 seconds and lists open orders on each account audit. A discrepancy then holds entries.
With a healthy stream the audit only logs discrepancies and alerts the operator.

**Position checks** always use `account_audit_interval_seconds`. A shorter interval
uses more REST requests but detects liquidation or automatic deleveraging (ADL) sooner.
Funding attribution requires position records within five minutes on each side of settlement.
The bot rejects intervals that could miss this window under load. Candle closes, early entries,
timeouts and retries have separate timers. Prices, fills and operator commands arrive as events.

**Rate limits.** The first rate-limit refusal pauses account reads for one minute without
counting as a failure. A refusal in the next window counts, so repeated refusals such as
an IP ban count in one-minute windows. Other failures count per audit. Without a stream,
the bot also marks the account unreconciled after the grace window until a read succeeds,
even if no [safety threshold](live-safety.md#runtime-safety-controls) is configured.

## Split strategy and runtime settings

A bot may state everything in one file, as above. It may also split off the
**live half** -- `venue` and `runtime` -- into a live config, leaving the
strategy document holding exactly what a backtest reads:

```bash
ohlryn backtest  --config strategy-run.jsonc
ohlryn live run  --config strategy-run.jsonc --live live-a.jsonc
ohlryn live run  --config strategy-run.jsonc --live live-b.jsonc
```

```jsonc
// live-a.jsonc
{
  "venue": {
    "exchange": "binance", "market": "linear", "position_mode": "one-way",
    "credentials": {
      "api_key_env": "BOT_A_API_KEY",
      "secret_key_env": "BOT_A_SECRET_KEY"
    }
  },
  "runtime": {"directory": "/srv/ohlryn/bot-a", "orders": "disabled"}
}
```

Why split: the same strategy is often deployed to several accounts. Stated in
one file, each account needs its own copy of the strategies -- and a copy is
something that can differ from the run that verified it. Split, every account
is given **the same strategy document a backtest was given**.

The two are read as a union, not as an override. Their fields do not overlap, so
no field has two possible owners and there is no rule about which file wins: a
live block stated in both is refused rather than resolved. What each file may
hold is closed both ways -- a live config cannot state `strategies` or
`account`, and a strategy document handed a live config cannot state `venue` or
`runtime`.

Each file resolves its own relative paths against itself, so a live config kept
beside its deployment names `runtime.directory` relative to that directory
rather than to wherever the strategy document is checked out.

`--live` is optional everywhere it is accepted. Without it a single document is
read exactly as before. `live doctor` and `live safety` take it too -- `safety`
needs it because the runtime directory it latches is what the live config names.

| Surface | Schema |
|---|---|
| One complete bot document | `live/v1/bot-config.schema.json` |
| Strategy half | `live/v1/strategy-config.schema.json` |
| Live half | no schema of its own: the loader allows only `venue` and `runtime`, shaped as in `bot-config.schema.json` |

## Exchange credentials

The bot's `venue.credentials` names **environment variables**, never their
values. This fragment replaces the demo venue when configuring Binance; it is
not a standalone account profile or a complete bot document:

```jsonc
{
  "venue": {
    "exchange": "binance", "market": "futures", "position_mode": "one-way",
    "credentials": {
      "api_key_env": "DEMO_VENUE_API_KEY",
      "secret_key_env": "DEMO_VENUE_SECRET_KEY"
    }
  }
}
```

The command that starts the process is the only thing that reads those
variables; `ohlryn.live` itself never does, which is what lets one connector
serve more than one deployment. A resolved value goes to the connector
constructor and nowhere else: it has no printable form, so it cannot appear in
a report, a refusal, a checkpoint or an event. `live doctor` prints the
variable **names** and says they resolved.

An unset or empty variable is refused by name before anything opens:

```
  refused: these environment variables are unset or empty: DEMO_VENUE_API_KEY
status: error
```

## Reuse historical candles

A live run's history is the same history its research ran on. When the document
declares a `data` block, the run reads that store before it asks the venue, and
then asks the venue only for what closed since the files were written.

```json
  "data": {"exchange": "binance"}
```

The store is `<OHLRYN_ROOT>/data` (`~/.local/share/ohlryn/data` locally and
`/var/lib/ohlryn/data` on a server). The deployed systemd unit and its preflight
receive the same root. The layout is the one the backtest and acquisition
commands use, so separate bots and worktrees do not download or keep duplicate
copies of the same public candles.

This matters most where it is least visible. A strategy that resolves a large
dynamic universe asks for every instrument's declared window at start-up, and
several bots sharing one address share the venue's per-address budget: a
start-up that re-fetches history everything already has is what pushes the
address over that budget, and the venue answers the rest of the fleet with
refusals. Seeding from the store turns those reads into the bars that closed
since the files were written.

The store is a head start, not a requirement. An instrument it has never seen
-- one listed after the files were written -- is answered by the venue exactly
as it would have been without a store, and a document that declares no `data`
block behaves exactly as before. Automatic reference refresh acquires only the
approved public sources (`binance` and `bybit`); paid or credentialed sources
are refused until an operator performs their separate approval flow.

A stock store keeps its bars as traded, and the series a strategy reads is
adjusted for splits and dividends the way its backtest is: each bar is
multiplied by its date's factor from the store's daily series, through the
same function the backtest loader uses, and a bar the venue appended past the
store's newest takes the newest factor (one, until a new ex-date).

The factors
are read again on every refresh, so an ex-date or split the reference refresh
records while the run is up moves the bars already held as well. The console
chart draws this adjusted series, so a split leaves no step. A corporate action
the store has not heard of yet leaves a step at its date until the next refresh.

## Margin and leverage checks

!!! warning "Account writes happen only after the order gate opens"

    A read-only run calculates diagnostic sizes but does not change the account.
    After both order gates pass, the runner first ensures the declared margin
    mode, then sets instrument leverage before recovery and the first decision.
    Binance applies margin mode per instrument. Bybit reads the UTA account mode
    and refuses startup if it differs from the config or cannot be checked.
    It never changes the account-wide mode. An operator must make any required
    Bybit mode change separately. See the [exchange contract](../live-exchange.md)
    for supported modes and refusal rules.

    Strategies sharing one canonical symbol must declare the same leverage.
    A conflict is refused before any venue write; matching declarations are
    applied once per symbol.

    A strategy's `custom_leverage` remains its own sizing and risk setting;
    `account.margin.max_leverage` is the bot-wide hard ceiling, not a replacement
    or a default for that setting. Composition resolves each strategy default
    and every instrument override named in `pair_params`. `live doctor` and
    `live run` both refuse the whole bot when any resolved value is above the
    ceiling, even when orders are disabled. Values equal to or below the ceiling
    pass, and omitting the ceiling leaves strategy sizing uncapped as before.

    Safety limits are also runner-owned rather than strategy-owned. They apply
    only to logical strategy-risk `INCREASE`; a strategy `DECREASE` is never
    trapped by a ceiling already exceeded, regardless of the account-level
    `reduceOnly` wire flag. If a market order cannot be priced for
    `max_notional`, it is held for a later close rather than treated as passing.

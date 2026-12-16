---
title: "Live setup and recovery"
section: "Live operations"
purpose: "Review offline checks, read-only access and restart recovery."
---

# Trading live

Ohlryn does not provide investment advice. Live orders can cause real financial
losses. Use Ohlryn at your own risk. The software is provided without warranty
under the [license](https://github.com/ohlryn/ohlryn/blob/main/LICENSE).

Live trading is the one place in this framework where being wrong costs money,
so the whole shape of this chapter is: prove it without an account, then prove
it against an account without orders, and only then open orders deliberately.

The default is not a setting you remember to leave alone. A run whose config
does not enable orders, or whose strategies no longer match their verified
runs, holds a venue capability that **has no order-writing method at all**. It
cannot place an order by mistake, because there is nothing to call.

## What Ohlryn owns, and what you bring

Ohlryn owns the process: it reads one config, binds the venue's credential
environment references to secret values, loads your strategy, decides the order
gate, opens the venue, restores the last checkpoint, decides the latest closed candle, and unwinds
everything in reverse when it stops or is stopped.

You bring the strategy — the same `IStrategy` you backtested. Ohlryn's live
driver owns everything that differs between the two modes: refreshing the
candles your strategy declared it needs, deciding which of them have closed,
running your indicator and signal callbacks over that prefix, reading each
strategy's position from its owned-fill ledger, and turning the last closed candle's signal into an
order under an id a restart can reproduce.

!!! note "There is one strategy contract, not two"

    A strategy you backtested is a strategy you can run live. You do not write
    a live version of it, and nothing in it mentions ticks, connectors,
    credentials, checkpoints or order ids — those are the driver's, and a
    strategy that could see them would be a strategy that could be written
    against the wrong one.

    There is no second contract to reach for, and nothing a config can point
    at but a strategy. What the driver does *not* do, it refuses to start
    rather than dropping: a strategy whose stop loss, take profit, grid ladder,
    position sizing adjustments, breakout entry targets or ranking this release
    cannot run live is named at preflight, callback by callback. See
    [what the driver runs](#what-the-driver-runs-and-what-it-refuses).

## Install

Live connectors are the only part of this package that authenticate and open a
socket, so their transports are an optional extra. Follow
[Install and first run](installation.md) first, then add the extra:

```bash
uv sync --extra live
```

Without uv:

```bash
python -m pip install -e '.[live]'
```

## Run the offline example

The repository ships a live run that reaches no network at all. Its venue is a
plugin that lives in the same process, and its strategy is an ordinary
`IStrategy` — the same kind of file you would backtest. Nothing here can touch
an exchange.

Its venue credentials name two environment variables, so export something for
them — the demo venue never signs anything with them:

```bash
export OHLRYN_DEMO_API_KEY=demo-key
export OHLRYN_DEMO_SECRET_KEY=demo-secret

ohlryn live doctor --config examples/live-walkthrough/bot.jsonc
```

```
Ohlryn <version>
config: examples/live-walkthrough/bot.jsonc
venue: demo futures one-way
  credential api_key_env: $OHLRYN_DEMO_API_KEY resolved
  credential secret_key_env: $OHLRYN_DEMO_SECRET_KEY resolved
  connector demo_venue:make_connector -> demo
  no testnet requested: this run reaches the venue's own default endpoint
  no order stream: fills are polled for, one read per open order on the coordinator's timer
  no price stream: every price a strategy asks for is fetched
account: cross margin, at most 1x
runtime: examples/live-walkthrough/runtime
  no periodic tick: candle closes, lead windows, order deadlines and retries are timers
  account audit every 1s (observation only)
  checkpoint portable file repository
  events portable JSONL event log
  news the log only; this config names no notifier
strategy 'demo-momentum' -> MomentumStrategy
  driven from examples/live-walkthrough/bot.jsonc
  instruments BTC/USDT:USDT
  candles 1h, 200 bars of history, closed-candle-only
  sizes at 1x, which the strategy declares as custom_leverage and the venue is set to when orders are enabled
  capital weight 1x of the account
  calendar always_open
  decides on closed candles only
  stop loss local, take profit local, entry target venue
  effective primary orders follow the strategy OrderSpec (existing driver default)
  driver runs calculate_indicators, calculate_entry_trend, calculate_exit_trend, bot_start, bot_end, confirm_trade_entry, custom_stake_amount, custom_exit, custom_stop_loss, custom_take_profit, after_close_position, adjust_trade_position, long_entry_target, short_entry_target, grid_entries, rank_candidates, portfolio_request, portfolio_weights, portfolio_rebalance_due, get_entry_order, get_exit_order, get_adjust_order
  driver refuses nothing it is asked
strategy 'demo-momentum': no verified run named; cannot open orders
orders: disabled
  closed because config states runtime.orders 'disabled'
  closed because no strategy was held against the run that verified it
status: ok
```

`live doctor` assembles the whole run and stops. Every refusal a live process
would reach in its first second — an unread config field, a plugin that will
not import, a strategy that does not answer the calls the loop makes, an
environment variable the deployment forgot, a verified run from another engine
— is reachable here, without a socket and without a production window.

Then run it. `--rounds` bounds the run so it stops on its own: one round
decides the latest closed candle, runs everything else that is due at that
moment, and leaves rather than waiting for the next candle to close:

```bash
ohlryn live run --config examples/live-walkthrough/bot.jsonc --rounds 1
```

The report is the same, and the last line says what the round did:

```
stopped after 3 tasks: 0 submitted, 0 cancelled, 1 suppressed, 0 refused, 0 over a stated limit
```

One order was wanted and it was not sent. Three tasks, one decision: the
candle close, the first look at the order book, and the monitor's reading of
the account. What the
order would have been is on the diagnostic stream, so a shadow run is readable
by redirecting it:

```
orders are disabled: not sending primary BUY BTC/USDT:USDT 1 @ market (client id oh1_
```

The line is cut after the stable version prefix because the rest is an opaque
digest of the strategy, instrument, decision, and closed candle. Those facts
move with the clock, but a process that restarts and reads the same closed
candle computes the same ID, finds the order it already placed, and does not
place a second one.

## What a live config states

One bot document states the process and its inline `strategies[]`. This is the
shape of `examples/live-walkthrough/bot.jsonc`, with paths relative to that
example directory. Its demo connector is offline and orders stay disabled:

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

| Field | What it states |
|---|---|
| `workspace.path` | Directory put on the import path while your strategy and plugins resolve, so a run keeps its code beside its config |
| `runtime.directory` | Where process observation, the checkpoint, trade store, event log and process lock live |
| `runtime.account_audit_interval_seconds` | How often the account is audited against the venue, for observation. Defaults to 60. There is no periodic tick to tie it to: a candle close, a lead window, an order's deadline and a refused entry's retry are each a timer of their own, and prices, fills and operator commands arrive as events, so this is the one cadence the document states. It is a REST cost paid against a budget the venue counts. What sets the floor of usefulness is how late you can afford to hear about a liquidation or an ADL — those are the only changes no fill reports. The ceiling is not yours to choose: this audit also writes the evidence that says which trade a funding fee belongs to, and a settlement with no evidence within five minutes on each side has its fee recorded against no trade, so an interval that leaves that window empty through a congested spell is refused. While the order stream is healthy the audit decides no order: a disagreement it finds is announced in the log and to the notifier, and nothing more. While the stream is down or absent, it is the run's picture of the venue again, and what it finds holds entries as a full reconciliation does |
| `runtime.stream_safety_net_seconds` | How often REST still checks what a healthy order stream reports. Defaults to 300. While the venue's order stream is connected and its last reconnection has been reconciled, fills are learned from the stream, and each resting order (a grid level, a venue-side stop), the whole open-order book and the screen's balance are read only this often — resting orders on one instrument that come due together are confirmed by one open-order listing, and only those missing from it or changed are looked up one by one; each comes due up to a tenth of this interval early, so orders restored together drift apart — positions keep `account_audit_interval_seconds`, because they carry the funding evidence. An order event for an order this run did not place reads the order book at once. While the stream is down or unreconciled the run polls resting orders every ten seconds and reads the book on every audit, as without a stream |
| `runtime.portfolio_limit_orders` | Removed. How a portfolio rebalance is sent -- at market or on a ladder of limits -- is the strategy's `execution` declaration ([Order execution](../portfolio-rebalance.md)), which the backtest reads too. A document that still states the block is refused with that pointer. A venue that takes no market order (KIS) refuses a portfolio strategy sent at market |
| `account.margin.policy` | `cross`, `isolated` or `cash`. Before the first decision, an order-enabled run asks the connector to assure the declared mode; how it does so depends on the venue. `cash` is for a venue with no margin account (`MARGIN_SUPPORTED = False`, KIS) and such a venue takes only `cash`; a mismatch is refused at assembly. The backtest resolves the same field |
| `venue.connector` | For a custom exchange connector factory. `binance`, `bybit` and `kis` need no line |
| `venue.testnet` | Ask the connector for its rehearsal endpoint. A connector that cannot be asked for one refuses rather than quietly using the live one |
| `venue.paper` | In place of `venue.credentials`: a paper account the run keeps itself, with its starting balance, fees and slippage ([Paper trading](#paper-trading)). Needs `runtime.orders: "enabled"` |
| `strategies[]` | One strategy each, stated inline in this same document |
| `runtime.orders` | `disabled` (the default) or `enabled`. `enabled` also needs every strategy to name a `verified_run` that still matches. Where the orders go is the venue's account: the one `venue.credentials` opens, or `venue.paper` |
| `runtime.safety.account_observation_failure_threshold` | Optional consecutive account-observation failures before an automatic entry halt. Omit it to disable this trigger. The first read the venue refuses for request rate is not one of these: it says the minute was busy, not that the account cannot be seen, and the run stands the reading down for a minute instead of counting it. A refusal drawn by the *next* window counts like any other failure, so an IP ban — which venues report with the same code — still reaches this threshold. Note the unit: because a refusal happens once per stand-down, this threshold counts one-minute windows for that failure kind where it counts audits for every other one. A run without an order stream whose excuse is spent also reports itself unreconciled until it sees the account again, which is the part that does not depend on this setting being present |
| `runtime.safety.order_command_refusal_threshold` | Optional consecutive routed order-command refusals before an automatic entry halt. Omit it to disable this trigger |
| `runtime.plugins.repository` | Your own `ExecutionRepository`, instead of the portable file one |
| `runtime.plugins.event_sink` | Your own `EventSink`, instead of the portable JSONL log |
| `runtime.plugins.notifier` | Your own notifier, instead of the log |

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

### One document, or two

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


## The venue and its credentials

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

## The strategy config: one document, both modes

Each entry in the bot document's `strategies[]` states one strategy's meaning.
Both modes read it. The following is one entry, not a standalone config:

```jsonc
{
  "id": "momentum-btc",
  "class_name": "MomentumStrategy",
  "strategy_params": {"lookback": 20, "stake_amount": 100.0},
  "instruments": ["BTC/USDT:USDT"],
  "calendar": "always_open",
  "timeframe": "1h",
  "required_history_bars": 200,
  "informative_timeframes": [],
  "live": {
    "stop_loss": "venue"
  },
  "capital_weight": 1.0
}
```

| Field | What it states |
|---|---|
| `id` | The stable identity of this strategy, used in order ids and reports |
| `class_name` | The `IStrategy` **class name**, selected from `workspace/strategies` |
| `strategy_params` | Values assigned onto the class attributes it declares. A name it does not declare is refused |
| `instruments` | What it trades. A bare id in canonical `BASE/QUOTE`/`BASE/QUOTE:QUOTE` form or a full instrument object |
| `calendar` | Which sessions it may trade in. Defaults to `always_open` |
| `timeframe` | The candles both backtest and live execution decide on |
| `required_history_bars` | Closed candles the strategy reads before it decides. Live execution fetches this many at startup; a backtest that starts after its data begins loads at least this many first (the deepest start any of its timeframes asks for). Taken as stated, 0 included; absent, every timeframe gets the default 1000. A scalar applies to every declared timeframe; a map states the primary and each informative timeframe exactly once |
| `informative_timeframes` | Informative candles shared by live, Python/Rust backtests, candidate verification and Reference. Each is refreshed at its declared history budget |
| `dividends` | Symbols whose cash dividends the strategy reads (it need not trade them), with `self.dp.load_dividends(symbol)`, bounded to the decision's moment. Kept under `stocks/us/dividends/` by the reference refresh of a venue whose history is read with the bot's key (KIS) ([US equity history a KIS bot keeps](data.md#us-equity-history-a-kis-bot-keeps)), or in the source layers `data.sources` names ([Storage by source](data.md#storage-by-source-and-the-one-view-a-run-reads)) |
| `macro` | Published macro series the strategy reads, as `SOURCE:CODE:CADENCE` (`FRED:UNRATE:1mo`), with `self.dp.load_macro_series(...)`. `ohlryn download --config` and a bot's reference refresh keep them current; a deploy needs the source's key (`FRED_API_KEY`) in the bot's environment file |
| `signal_inputs` | Data the strategy decides on from another market's store, such as a fund's daily closes for a future that tracks it. Read from the data directory, aligned to the declared calendar's sessions and never traded; a decision waits while the expected session is missing ([Signal inputs](data.md#signal-inputs-deciding-on-data-the-venue-does-not-quote)) |
| `capital_weight` | Fraction of the account's wallet balance (unrealized profit excluded) this strategy sizes against; re-read with the account every `stream_safety_net_seconds` (5 minutes by default) |
| `live.safety_limits.max_notional` | Refuse an exposure-increasing order whose notional is over this deployment ceiling |
| `live.safety_limits.max_open_positions` | Refuse an order that would open another strategy position beyond this deployment ceiling |
| `live.stop_loss` | Where this strategy's stop is enforced: `local` or `venue`. Defaults to `local`. `both` is no longer accepted: a document stating it is refused and told to use `venue`, which keeps the one thing `both` was for ([below](#where-a-stop-loss-and-a-take-profit-are-enforced)) |
| `live.take_profit` | The same, for its target |
| `live.entry_target` | Where a breakout entry (`long_entry_target`, `short_entry_target`) rests while the market has not reached it: `venue` (the default) as a stop-market order at the exchange, or `local`, watched by the engine on the price stream and entered at market when reached. Either is withdrawn when the candle that asked for it ends |

The common inputs are `timeframe`, `informative_timeframes` and `required_history_bars`. A strategy requesting an undeclared candle timeframe gets an error before data is read, even if storage or a sibling strategy cache contains it. Resampling candles already supplied to the strategy is a computation, not a stored-series request. Legacy `data_requirements` and `live.informative_timeframes` produce migration errors, including duplicate declarations with equal values. Move `primary_timeframe` to `timeframe` and the other data fields beside it. The optional common `event_timing` supports only `"closed-candle-only"`. A declared `required_history_bars` is the history loaded, as stated; only a timeframe that declares nothing (no setting, or 0) gets the default 1000. Bars are counted after calendar filtering. A startup warning that a venue has published fewer closed candles than the strategy targets compares against that same declared value.

Update the engine and configs together, rebuild the Rust provider against the new engine, and produce new backtest/candidate verification runs with every informative series before deployment. Old Reference identities and checkpoint/flat-resume reuse are invalidated for a full refresh. A fresh 15m series with missing or stale 1h/4h candles is unavailable or stale. Local checks do not complete operational data acquisition, deployment or live/backtest reconciliation.

### Scope of strategy-owned venue stops

The example's `"stop_loss": "venue"` submits a conditional market stop for the remaining quantity in that strategy's ledger. Binance USD-M uses `CONTRACT_PRICE` and Bybit uses `LastPrice` as the trigger source. Opposing strategies on one instrument each keep their own stop quantity. These stops do not use account-net `reduceOnly`: if A owns long 3 and B owns short 2, A's sell 3 leaves B's short 2 in the ledger. A venue may reject a triggered stop for insufficient margin or quantity limits.

When the level or quantity changes, the old stop must be confirmed canceled and any fill projected into the ledger before a replacement is submitted. While the venue holds no live stop for some of the quantity — between that cancellation and the replacement, after a refusal, before the first acknowledgement, on a venue that holds no conditional order at all — the engine watches that quantity on the price stream and closes it at market when the stop is reached; a quantity the venue holds a live stop for is left to the venue, so no quantity is ever closed from both sides. The interval between an entry fill and its first stop is kept short: when an entry or increase fill reaches the ledger, the run registers that position's stop at once — at the venue, or with the price watch for a `local` stop — without fetching candles or waiting for the candle to close, and with it a `take_profit` placed at the venue unless the stop has just closed the position. The close that follows finds both in place and sends nothing. A create-order acknowledgement does not confirm protection. The observation API's `positions[].stop_protection` reports requested quantity, independently observed resting quantity, uncovered quantity, unknown state, and last confirmation time. It does not promise that a future trigger will fill.

On a stop rejection or unknown-state alert, compare the strategy ledger quantity, venue conditional orders, and account net position before restoring protection. External/manual orders are recorded as reconciliation evidence; the run does not adopt or cancel them. Before enabling venue stops on a live account, decide whether the cancel/resubmit gap is acceptable and define when a failed stop pauses new entries and when that pause clears.

## History the venue does not have to publish twice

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
store's newest takes the newest factor (one, until a new ex-date). The factors
are read again on every refresh, so an ex-date or split the reference refresh
records while the run is up moves the bars already held as well. The console
chart draws this adjusted series, so a split leaves no step. A corporate action
the store has not heard of yet leaves a step at its date until the next refresh.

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

### Production parameter, universe, and order contract

The canonical bot document may carry the inputs that production execution must
not reconstruct in an adapter:

```jsonc
{
  "execution_policy": {
    "event_order": "candle_event_order_v1",
    "orders": {
      "order_type": "MARKET",
      "timeout_seconds": 60
    }
  },
  "strategies": [{
    "id": "momentum",
    "class_name": "MomentumStrategy",
    "instruments": ["BTC/USDT:USDT", "ETH/USDT:USDT"],
    "timeframe": "1h",
    "strategy_params": {"lookback": 20, "threshold": 1.5},
    "pair_params": {"ETH/USDT:USDT": {"threshold": 2.5}},
    "parameter_schedule": [{
      "start": "2026-09-01T00:00:00Z",
      "end": "2026-09-02T00:00:00Z",
      "params": {"lookback": 30}
    }],
    "required_history_bars": {"1h": 200, "4h": 100, "1d": 80},
    "informative_timeframes": ["4h", "1d"],
    "live": {
      "instrument_universe": {
        "source": "exchange", "quote": "USDT", "contract": "perpetual",
        "status": "trading", "refresh_interval_seconds": 300
      },
      "execution_policy": {
        "orders": {"order_type": "LIMIT", "time_in_force": "GTC", "timeout_seconds": 60}
      }
    }
  }]
}
```

`strategy_params` is applied first and an instrument's `pair_params` overlays
it. The document's `parameter_schedule` is then applied to every resolved
instrument instance with the same interval semantics as backtest. These values,
including per-instrument overrides, participate in backtest identity. Live order and safety settings are absent from the backtest spec.
`instrument_universe` is retained as a historical selector when instruments
are omitted, and its policy participates in that resolved run identity.

The bot-level order policy is the default for every strategy. A strategy's own
`live.execution_policy.orders` replaces that default for that strategy only. If
neither level declares one, the live driver keeps the strategy's existing
`OrderSpec` behavior. `live doctor`, venue capability validation, the driver,
and live release identity all use this same effective policy.

A strategy states fixed `instruments` as its reproducible historical snapshot,
`live.instrument_universe` alone (selector-only), or both; stating neither is a
config error. A `live.instrument_universe` is resolved from the catalog the
initialized exchange connector publishes, refreshed at the declared cadence,
and logged with a deterministic `sha256:` snapshot identity. Instruments that
leave the selector are retained only while this strategy still owns a position
or pending order. External/manual positions and orders are observed but never
adopted, cancelled, flattened, or used to halt all trading.

With explicit instruments, backtest runs the fixed strategy snapshot. A
selector-only backtest resolves the same universe policy from local candles and
preserved product metadata. A live run resolves current trading members from
the venue catalog; it does not rewrite the verified historical run. Until the
first catalog read, a selector-only strategy shows no instruments in the console.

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

Selecting TradFi products uses the same canonical perpetual instrument specs,
but account permission is a separate venue requirement. Binance documents a
signed [TradFi agreement endpoint](https://developers.binance.info/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/trade).
The operator must arrange the venue agreement and account/product eligibility
before enabling orders. This selector does not sign that agreement or activate
an account. Price/quantity increments and trading status still come from the venue.

For declarative `LIMIT`, `time_in_force` is required and is preserved through
the intent, checkpoint, and connector request. `live doctor` rejects a venue
that does not declare the requested combination before initialization or order
submission. A timed-out LIMIT is cancelled; this policy creates neither a
semantic retry nor a MARKET fallback. `MARKET` must not state a TIF.

## The strategy: the one you already wrote

There is nothing live in it. It is the `IStrategy` from
[Writing a strategy](writing-a-strategy.md), unchanged:

```python
from ohlryn.strategy import IStrategy


class MomentumStrategy(IStrategy):
    can_short = False
    lookback: int = 20
    stake_amount: float = 100.0

    async def calculate_indicators(self, pair, dataframe):
        dataframe["average"] = dataframe["close"].rolling(self.lookback).mean()
        dataframe["above"] = dataframe["close"] > dataframe["average"]
        return dataframe

    async def calculate_entry_trend(self, pair, dataframe):
        dataframe["enter_long"] = dataframe["above"].astype(int)
        return dataframe

    async def calculate_exit_trend(self, pair, dataframe):
        dataframe["exit_long"] = (~dataframe["above"]).astype(int)
        return dataframe

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return self.stake_amount
```

What the driver does with it at each candle close, per instrument:

1. **Refresh** the declared timeframes off the venue this run already opened.
2. **Cut** at the candles that have closed. The one in progress is never a
   decision input, in either mode.
3. **Analyze**, if that prefix ends on a candle it has not analyzed yet — the
   same single pass a backtest makes: `calculate_indicators`, then the four
   signal columns seeded to zero, then `calculate_entry_trend` and
   `calculate_exit_trend`.
4. **Read the last closed row.** That row is the decision, exactly as a
   backtest reads the previous candle's signals to act on this one.
5. **Read this strategy's position** from the attribution ledger built only
   from fills of orders Ohlryn owns.
6. **Decide**, in the order a backtest resolves a candle in. Holding: refresh
   the stop with `custom_stop_loss`, offer `adjust_trade_position` the chance
   to scale — a positive stake adds, a negative one trims — then ask whether
   the row wants out, then `custom_exit`. Flat and the row says enter: ask
   where it wants in. A `long_entry_target` above the market is a breakout,
   and the order waits at that level rather than entering now — the same
   trigger a backtest asks a candle about. One the market has already passed
   enters at market. Then ask `confirm_trade_entry` and size with
   `custom_stake_amount`. The management callbacks are asked once per candle,
   at the open of the candle that just started — the price their answer
   transacts at, and the backtest's moment and price.
7. **Take profit**, last, for a position that survived all of it. A round trip
   that ended is announced to `after_close_position` before the next close
   decides anything.

Between closes nothing is asked of the strategy. The stop, the target and a
`local` breakout level it registered are held against every price the venue
pushes (or, on a venue that pushes none, against a price fetched every five
seconds), and reached, they become the market order the backtest would have
filled. A strategy with `entry_lead_seconds` is asked for its entries once
more, exactly that many seconds before the close, on the candle still being
written; the close then decides everything else and skips an entry the lead
already placed.

The order carries a client order id derived from the strategy, the instrument,
which decision it is and the candle that produced it. Nothing about it is
counted or clock-read, so a restarted process computes the same id and finds
its own order rather than placing a second one. An entry the venue refused is
the exception: it took nothing, so the same candle places it again under a new
id, after waits that double from one minute up to thirty, until the venue
takes it or the next candle closes. A restart keeps the same waits.

### Shared accounts and authoritative venue state

A live account is not assumed to belong to Ohlryn. Orders, fills,
cancellations and position changes may come from a person or another system
before startup or at any moment. The venue snapshot is authoritative for
what the account actually holds and what is open. The strategy ledger answers
a different question: which Ohlryn-owned fills belong to each strategy, and
therefore which position and PnL that strategy may act on.

The runner reads positions and open orders at startup, when the order stream
reconnects after a drop, and on the audit interval.
Position differences become advisory reconciliation events. An unchanged
expected/observed direction and quantity is not emitted again; a changed
quantity or side produces new evidence. Open orders the coordinator does not
own increment the cumulative `unmanaged_orders` evidence when each identity is
newly observed, even if an external fill or cancellation later removes it from
the open snapshot. A recovered Ohlryn order that a read-only run must leave
passive also contributes to this counter. Ohlryn neither imports external
orders nor cancels, replaces or flattens them.

A same-symbol collision does not close the order gate or stop strategy
decisions, and orders that take risk off still go out. A plain venue order
this run does not own -- an operator's manual limit order -- holds nothing
back. A full reconciliation -- at startup, and after the order stream
reconnects -- holds exposure-increasing orders back on a symbol whose venue
position disagrees with the strategies' sum, until a later read matches it,
and on a symbol where an unowned conditional order (a stop left by another
engine or by hand) rests, until a complete open-order read no longer lists it:
such a stop can fire on the position a new entry opens and close it behind the
ledger's back. A narrow exception permits a verified external Manual protective
order to remain untouched while a strategy enters: the venue must explicitly
report one-way `BOTH`, `reduceOnly=true`, and `closePosition=false`; any order
not placed by Ohlryn is treated as Manual, while a detected client-id or venue
response source is retained only as informational `origin_detail`; all
remaining protective quantities together
must fit the Manual holding and the entire ledger's signed net in that holding's
direction after Ohlryn-managed pending orders that close that direction (and
the candidate intent when it also closes that direction). An exception that
already admitted a strategy entry is reassessed after a fill and account audit;
its admission survives a restart, while a fresh read removes a fired protector
before it can produce an unsafe-order warning. Missing flags, plain or
close-all orders,
overbooked protection, and a possible net-direction change keep entries held.
This observation exception grants no cancel, replace, or ownership rights and
does not bypass reconciliation, safety, leverage, or margin admission. The log
records the symbol and exact hold reason.

The Manual console separates holdings, open orders, durable order-history
pages, and closed-position/fill history. Open external orders are retained
even when newer terminal history exceeds the current 200-row cache. Cursor
pages load older recorded observations; they do not claim uncollected exchange
history is complete. Per-TP P&L is a gross linear-contract Manual allocation
estimate for that quantity and multiplier, excluding fees, funding and slippage.
Manual exits must specify only the Manual quantity: an app-wide close can close
strategy quantity too and reverse the Manual ledger share, which raises an
operator warning but never sends a compensating order.
Inverse, unknown, oversized and account-close-all quantities have no estimate;
one-way account fills may differ. An order's X opens a review of its exact
identity, direction, remaining quantity and price. A separate confirmation
requests only that cancel. Changed external attributes require another review;
an uncertain receipt keeps the same request identity rather than resubmitting.

The periodic audit, while the order stream is healthy, only
announces such a disagreement and releases a hold once the two agree; it
places none. Whether an exposure-increasing order may go out at all is
answered by the stream: it goes while the socket is up and is the one the last
full reconciliation covered, and is held from a drop until the reconnection
has been reconciled. A venue without an order stream answers from its last
audit instead. (A Bybit conditional *limit* order is listed as a plain limit order, so
it does not hold entries back.) Otherwise
Ohlryn submits the strategy's request through the normal verified-run,
explicit-enable, margin/leverage and safety-limit checks. The
venue then owns the actual result: one-way netting, reduce-only enforcement and
any rejection are observed as the venue reports them. Ohlryn never changes its
strategy ledger to make that actual account state disappear, and never adopts
the external quantity as an arbitrary strategy trade.

#### The operator's own holdings

An operator can hold a position on the same account as their own, under the
reserved owner `manual` (see
[operator controls](operator-controls.md)). The account is then
expected to hold `Σ strategies + manual`; only what is left over is the
unexplained difference that holds entries back and raises the disagreement
alert. A portfolio strategy's account check and the funding attribution use the
same definition. A manual holding comes from orders placed in that owner's
name, from fills the account's order history shows were placed outside Ohlryn
(the venue's app or API -- never a liquidation, auto-deleveraging or settlement
the venue made itself), or from a difference the operator explicitly registers.
No strategy is ever given it. Its own closing levels, stop-loss risk history and
leverage rules are in [operator controls](operator-controls.md).

On a one-way account the venue nets the manual holding and the strategies'
positions into one position, so these rules keep a strategy's decrease off the
manual quantity:

- A strategy's close is sized from its own ledger and is not reduce-only, so it
  takes exactly the strategy's quantity. Where the manual holding leans the
  other way -- a strategy short 1.028 and the operator's own long 0.002, which
  the account shows as short 1.026 -- the close buys 1.028, the account crosses
  to long 0.002, and that is the manual holding left as it was. A manual
  holding on the strategy's own side is left behind the same way.
- A venue take profit is reduce-only, which is account-net wire semantics, so
  it is placed for no more than the account holds on the side it closes: 1.026
  in that example. Binance documents refusing a reduce-only order larger than
  the position; Bybit trims or cancels it. A resting target whose size is no
  longer the one to send -- larger, or an untouched one cut down for the other
  owner, once that owner is gone -- is cancelled first and only then replaced, and when nothing
  is left on that side no target rests at all. The strategy's remainder stays
  its own: its venue stop covers it and its exits close it, neither
  reduce-only.
- A decrease below the venue's minimum order value goes reduce-only only when
  the account holds enough on that side, which a manual holding leaning the
  other way can prevent; it is then reported for a manual close, as before.

Funding is not split between a strategy and a manual holding on the same
instrument: while both hold it, that instrument's funding stays unattributed.
Manual PnL is shown with the holding, never in a strategy's figures. Hedge-mode
accounts are not supported: positions are reconciled per symbol and orders
carry no position side.

### Where a stop loss and a take profit are enforced

`custom_stop_loss` and `custom_take_profit` are asked once per candle while a
position is open, with the update context and the new candle's open as the
rate, exactly as a backtest asks them. Between closes the level they last
answered is held against the price stream; the callbacks are not asked again
on a price. What differs from a backtest is where the answer is *enforced*. A
backtest fills either at the level it resolves, having no venue rule of its
own; what it does follow is *when* each can fire, described below the table.
Each has its own `placement`, because a stop that must outlive the process and
a target that need not are different decisions.

| `placement` | What it does | What it costs |
|---|---|---|
| `local` (default) | The engine holds the level against every pushed price and closes at market when it is reached, resolved by the same function that resolves a backtest's stop | Protects nothing while the process is down |
| `venue` | A stop order rests at the exchange, replaced when the stop moves. Whatever quantity the venue holds no live stop for -- while it is being moved, after a refusal, on a venue that holds no conditional order -- the engine watches as it would a `local` one | Triggers on the venue's own rule rather than on the price this engine read, so it can fire where a backtest would not |

`both` -- a venue order and a local watch racing for one quantity -- is no
longer a placement; a document stating it is refused. A `venue` target on a
venue that holds no conditional order is watched by the engine as a `local`
one; `live doctor` and the start-up log say which it is for each strategy.

Outside the strategy's `calendar` nothing about a held position is decided: no
locally watched stop or target, no exit, no resize, no ladder. A breach while
the session is shut is acted on when the session opens. What rests at the
venue fills there regardless, so a `venue` stop still protects a position
across a closed session -- and can fire on a move the strategy never trades
in. A backtest follows the same rule: it loads no candle outside the
calendar for a strategy that only watches locally, and for one with a venue
order it loads the market's candles and fills only that order on them.

A strategy that ranks is asked once per candle, with every candidate that
candle produced, and the order it returns is the order they are taken in — until the
open-position cap it declared is reached. The cap counts what the strategy
holds across every instrument, which is the one question a venue cannot answer:
it knows the account's positions and not whose they are. An unreached breakout
is not offered as a candidate at all, because a candidate is an entry that
would happen now, which is what makes them comparable.

A grid ladder is different again: it is not one decision but a standing
declaration, so the driver keeps the venue's book equal to it — placing the
levels that are missing and withdrawing the ones that have left. A backtest
fills a level when a candle reaches it; a venue does that itself, given a limit
order resting there. A level is named by which one it is and where it sits, so
moving one is withdrawing an order and placing another.

A resting entry belongs to the candle that asked for it, and a candle ends: the
order is given the timeframe as its patience, so one that never triggers is
withdrawn exactly when that candle is over. That is all a backtest gives it —
the target is resolved against one candle's high and low and then forgotten.

A target may take the position whole or in part: a `TakeProfitRequest` whose
`percent` is below one, or whose `amount` is below what is held, reduces and
leaves the rest. The next close sees the smaller position and asks about the
level after this one — where a backtest walks the whole ladder inside one
candle, because its fill is instant and this one is an order that has not
filled yet.

A stop and a target rest side by side, and moving one does not withdraw the
other. A stop left resting behind a closed position is the one that opens the
next one, so the order that closed a position withdraws what was protecting it
the moment it settles, and a close withdraws what it finds. The orders are
reduce-only, which is the second guard on the same thing.

Two details are there because a stop that is briefly absent is a stop that was
not there:

- **A moved stop's quantity is watched while it is moved.** The old order is
  withdrawn and confirmed gone before the new one is placed, and for that
  stretch the engine holds the level itself, closing at market if the price
  reaches it.
- **A resting stop is not expired.** An ordinary order that outlives its
  deadline is cancelled, because waiting forever for a fill is not a plan. A
  protective order is the opposite: resting is the plan, and its deadline is a
  polling cadence rather than a patience limit.

What the run will *not* do is cancel a conditional order it did not place. One
left by a process whose checkpoint was lost, or placed by hand, is observed at
startup and on later audits and left alone — the same stance the ledger takes
on a position it cannot account for.

### What the driver runs, and what it refuses

Every callback this driver does not run is refused **before the run starts**,
by name. A live run that reported success while a strategy's stop loss never
executed would be reporting it about a different strategy.

| Runs | Refused at preflight |
|---|---|
| `calculate_indicators`, `calculate_entry_trend`, `calculate_exit_trend` | |
| `bot_start`, `bot_end`, `grid_entries` | |
| `custom_stop_loss`, `custom_take_profit` | |
| `adjust_trade_position`, `position_adjustment_enable` | |
| `confirm_trade_entry`, `long_entry_target`, `short_entry_target` | |
| `rank_candidates`, `max_open_trades` | |
| `custom_stake_amount`, `param_schedule` | |
| `get_entry_order`, `get_exit_order`, `get_adjust_order` | |
| `custom_exit`, `after_close_position` | |
| `can_short`, `exit_profit_only`, the declared leverage | |

**The right-hand column is empty today.** That is worth stating rather than
deleting the column for: what makes the left-hand one trustworthy is that a
declaration this driver could not honour would appear on the right and stop the
run, so an operator reading an empty column is reading a guarantee rather than
an omission. `live doctor` prints both, and prints "refuses nothing it is
asked" where there is nothing to list.

**Backtest invokes `bot_start` but not `bot_end`; live invokes both.** Both
execute the trading callback groups, including order selection, while their
fill timing differs. An empty live refusal column does not mean the two modes
have identical clocks or resource-cleanup behavior. General capability preflight
still refuses unsupported requests such as legacy filters.

A parameter schedule is resolved by the same schedule builder as a backtest.
At each candle close the live driver applies the interval covering that instant; after
the declared range ends it holds the last interval that started instead of
falling back to base parameters. Scheduled keys re-run analysis unless the
strategy declares them runtime-only. `custom_leverage` cannot be scheduled:
an order-enabled live run applies account leverage once before its first decision,
so changing the sizing leverage later would make account state and strategy
arithmetic disagree.

## State, shutdown and restart

`runtime.directory` holds five public runtime artifacts:

| File | What it is | When it appears |
|---|---|---|
| `live.lock` | Exclusive ownership. A second process on the same directory is refused, because two coordinators would each believe they own the order book | Every run |
| `safety.lock` | The process lock the safety latch is transitioned under. Zero bytes; the latch itself is a row in `trades.db` | Once the latch is first armed or halted |
| `checkpoint.json` | One aggregate, replaced atomically on every change. After any crash it holds the previous state or the new one, never half of either | Once there is order state or position-reconciliation evidence to save |
| `trades.db` | The run's trades, its capital series and certified baseline, the operator inbox, and whatever a strategy stored through its `Repository`. SQLite, written one row per change | Every run |
| `events.jsonl` | One line per delivered execution or reconciliation event | Once either produces one |
| `bot.log` | The run's own log, rotated at midnight and kept for 30 days. Every line is also written to stderr, and every credential this run was handed is removed from both | Every run |

A default read-only run has no order state, so it normally leaves the lock and
`trades.db`, but no checkpoint or event log. Missing order artifacts mean
“not recorded”, not an empty healthy order book.

Process lifecycle and the market view are **not** among these. They used to be
written as `observation.json` and `monitor.json`, so that a second process could
watch a runtime it did not own. Nothing does that any more — the observation API
is served from inside the run — and a reader at a distance had to pay for the
distance twice: once in the write, and again in refusing whatever it could not
prove the run had not changed underneath it. The API is handed the run's own
state instead: the document the recorder holds, and the coordinator's own order
snapshots. Both are as fresh as the last task, and neither can be outrun, so an
answer of `runtime-updating` no longer exists. What has to survive the process
— the account baseline a return is measured from — is in `trades.db`.

Each trade also records the account it was entered against: the account's
realized capital before any strategy weight (`entry_account_capital`, the
wallet balance), the unrealized profit then open across the account, and the
strategy's `capital_weight`. The console computes a trade's risk from them when
asked — what the initial stop would cost as a fraction of that realized
capital (`risk_pct`), or of the equity (`risk_pct_equity`) — rather than storing
a ratio. A backtest records the same three on its trades. The unrealized figure
comes from the account reading the run already makes, so it can be up to one
reading old. `trades.db` gains columns the schema adds when a run opens it, so
an older ledger needs no separate migration.

Delivery is **at-least-once** by design: an event stays in the checkpoint until
its sink call succeeds, so a crash between the two redelivers the same
`event_id` rather than losing it. Anything that must act once per event keys on
`event_id` rather than counting lines.

`SIGINT` and `SIGTERM` are a normal shutdown: the task in progress finishes and
every resource is released in the reverse of the order it was acquired — and
each step that talks to a network is given a bounded time to finish. What is
released last is the store and then the directory lock, and those are the two
that must not be skipped: a store left open holds a worker thread that keeps
the process alive, and a lock left held refuses the next run. A venue session
that hangs rather than fails would otherwise take both of them with it. The
same unwinding happens when startup itself fails halfway — a venue session that
was opened is closed, and the lock is released — so a refused start never
leaves the next run blocked.

On restart the process loads the checkpoint and reconciles it against what the
venue reports. **Absence from the venue's open-order list is not terminal
evidence**: a known order stays owned until an observation names a terminal
status, so a restart cannot quietly turn uncertainty into a cancellation.

### One manifest, several bots

A deployment manifest names the strategy documents for each bot, its
environment file, monitor port, and explicit placement. It is TOML; the
old JSONC `config`/`live` manifest is not accepted.

```bash
ohlryn live run    --deploy deploy.toml --bot paper
ohlryn live doctor --deploy deploy.toml --bot paper
```

```toml
repository = "."

[monitor]
host = "0.0.0.0"
allow_origin = "http://127.0.0.1:5173"

[servers.server1]
host = "ops@10.0.1.20"
root = "/var/lib/ohlryn"

[bots.bot_a]
server = "server1"
strategies = ["configs/strategy-a.json", "configs/strategy-b.json"]
environment_file = "env/bot-a.env"
monitor_port = 8014

[bots.paper]
server = "local"
strategies = ["configs/strategy-a.json"]
environment_file = "env/paper.env"
monitor_port = 8114
notifications = "none"
```

Strategy paths resolve against `repository`; environment paths resolve
against the manifest. The environment file declares the exchange in
`EXCHANGE` (`binance` or `bybit`), which decides the credential variable names,
the venue, and the data the candidate is verified on. A local bot must say `server = "local"`, while a
remote bot names a declared server. Monitor host and allowed browser origins are
shared. Each bot supplies its port, and Basic authentication always reads
`WEB_USERNAME` and `WEB_PASSWORD` from its environment file.

During assembly, Ohlryn combines every listed strategy document into one
generated bot document under `OHLRYN_ROOT`. Shared account and risk settings
must match. The bot's leverage comes from its strategies; a strategy document
may set `account.margin.max_leverage` as an account-wide ceiling, and the
deploy adds none of its own. Each source document keeps its own `cost_model`, which is copied to
its strategies and used for their fills.

**`live doctor --deploy` answers the question no single bot can be asked.** It
checks the assembled input and rejects enabled bots that collide on a server
port or use the same exchange API key. The key is hashed for comparison and is
never printed.

### Putting a bot on a machine

`ohlryn build-candidate` seals a verified candidate. `deploy plan` reads its
rollout steps without writing. `deploy apply --candidate DIGEST` rechecks the
target state, shows the comparison and asks for confirmation in a terminal.
Noninteractive use requires `--yes`.

```bash
ohlryn build-candidate --deploy deploy.toml --bot bot_a
ohlryn deploy plan --deploy deploy.toml --bot bot_a --candidate <digest>
ohlryn deploy apply --deploy deploy.toml --bot bot_a --candidate <digest> --yes
```

Candidate building assembles the bot, snapshots its source, builds the exact
Ohlryn Git commit supplying the installed CLI, and runs a verification
backtest. Strategy code remains owned by the strategy project, not Ohlryn; the
candidate contains only its immutable deployment snapshot. Candidate selection
is not a manifest field; `--candidate <digest>` selects a previously built one.

The remote order is **ship, check, then restart**:

1. ship and verify the immutable capsule and candidate;
2. materialize the release and register it;
3. run `live doctor` while the old process still runs;
4. activate the candidate and install the systemd unit;
5. install and verify the needrestart exclusion;
6. restart and wait until the run prints that it finished starting (recovery
   passed, every strategy started) while the same unit process stays active.

Applying the candidate that is already active skips steps 1 and 2, and step 4
confirms the candidate is still active instead of activating it: only the
environment files and unit are reinstalled before the restart, and the
registry is left unchanged.

A local bot is run with `ohlryn live run --deploy ...`; it is not a remote
deployment target. Moving an account away from another writer is still a
separate operational cutover.

### The run's own log

`ohlryn live run` writes `bot.log` into `runtime.directory` and the same lines to
stderr. Both, deliberately: the file is what the operator screen's `/logs` reads
and what survives a restart, and stderr is what a service manager collects.
stdout is left for what a caller reads.

A value shorter than eight characters is left to the shape rules instead of
being matched: at that length a "credential" is indistinguishable from ordinary
text, and matching `s` would turn every line containing the letter into noise.
The run says which variables those are, once, at startup — a protection that
quietly is not there is worse than one that was never claimed.

**Credentials never reach either.** The values behind
`venue.credentials.*_env` and `runtime.notifier.token_env` are removed at format
time, so the same line is cleaned on its way to both destinations -- and so is a
traceback, whose text only exists once it has been formatted. Values that merely
*look* like secrets are removed too: an `Authorization` header, a field named
like a key, a URL with a password in it. A third-party library logging its own
request is not obliged to say which of its values are secret.

`--log-level` sets the level for one run; it defaults to `INFO`. It is a
diagnostic flag rather than a deployment setting.

The engine owns this rather than leaving it to whatever starts the process,
because the two facts the log needs are facts only the engine holds: which
directory outlives releases, and which values are this run's credentials. A bot
started without a host would otherwise keep no log and print its keys into the
journal.

## Opening orders

Two independent things must agree, and neither is a restatement of the other.
One is what you asked for; the other is a fact about the strategy.

**1. The document asks for it.**

```jsonc
{
  "runtime": {
    "orders": "enabled"
  }
}
```

There is no second opt-in to type on the command line. A deployed process is
started by a unit file written once, so a flag that had to be typed every time
lived in that file anyway — ceremony rather than a gate.

**2. Every strategy still matches the run that verified it.**

```jsonc
{
  "strategies": [
    {"id": "momentum", "live": {"verified_run": "runs/run-1b982bb3"}}
  ]
}
```

That is a backtest run directory you already produced. Assembly reads its
manifest and compares the engine version string and strategy source digest.
When the manifest contains a resolved `spec` object, it also compares strategy
parameters, per-instrument parameters, the inline schedule, fixed historical
instruments, timeframe, informative series, history budgets, event timing and calendar. A mismatch in those checked values refuses
startup. A selector-only strategy has no fixed list to compare; its selector's
membership policy (every field except `refresh_interval_seconds`, which decides
no historical member) is compared instead, so a fixed run cannot verify a
selector-only document, or the reverse.

The comparison does **not** cover every computed fingerprint component. Margin
and the live refresh interval and order-policy declarations are not compared to the saved run,
and the computed semantic aggregate is not checked against a saved aggregate.
A manifest without a resolved `spec` object is refused; back-test the bot
document again. Use a current backtest artifact and review those remaining
inputs explicitly; `live doctor`'s fingerprint calculation is not proof that
all components were compared.

Every strategy, not any: a process that traded three strategies on the strength
of one being verified would be trading two that were not.

What this still does not prove is who says the run was good.
A complete preflight would bind three inputs —
the run artifact, an engine build receipt and a verification receipt. A
deployed candidate carries part of that chain: its sealed `candidate.json`
beside the original run manifest binds the run to this target through the same
engine, strategy source, documents and dependency lock, and through the
target's installation and import receipt. It does not attest a full backtest on
the target's dependency combination. A legacy run without that evidence has
none of it, so there `verified_run` means "an operator pointed at a run they
verified" rather than a receipt chain saying so. Nothing binds the run to the
account either. `live doctor` prints
both lists so you read what was checked rather than assuming it.

!!! warning "Rehearse on a testnet where the venue has one"

    `venue.testnet` is how a run says it wants the rehearsal endpoint:

    ```jsonc
    {"venue": {"testnet": true}}
    ```

    Of the connectors this package ships, Binance USDⓈ-M publishes one and
    Bybit V5 does not, so a Bybit rehearsal needs a `connector` plugin of your
    own.

    `live doctor` states which of three things happened, on its own line:
    no testnet was asked for; one was asked for and the connector **confirms**
    it is on one; or one was asked for and the connector does not report which
    endpoint it uses. The third is not a rehearsal you may rely on — a
    connector that takes arbitrary keyword arguments can accept `testnet` and
    ignore it. A connector whose signature cannot take the argument at all, and
    one that takes it and then reports it is *not* on a testnet, are both
    refused outright.

Run `ohlryn live doctor --config bot.jsonc` first. It performs both gates and
reports what it proved without opening anything. `ohlryn live run` has no
second order-enabling flag: `runtime.orders` is the standing deployment intent,
and the verified-run comparison is the independent evidence that keeps it from
trading edited strategy semantics.

!!! danger "Beyond this point orders reach a real account"

    With both gates passed, `ohlryn live run` places and cancels orders on
    the account whose credentials the bot resolves. Before the first such run: check the
    account is the one you meant, check the instruments and sizes the config
    states, run `live doctor` and read every line of it, and
    start with a runtime directory that has no checkpoint from another
    strategy. Initialize that runtime's safety state explicitly as described
    below; `runtime.orders: "enabled"` does not do it for you.

## Paper trading

A venue that states `paper` in place of `credentials` runs a verified strategy
against the venue's live market without an account: `runtime.orders:
"enabled"` sends the orders, and they go to a paper account. Every candle, price, instrument rule and settled
funding rate is the venue's own, read from its public endpoints; every order
fills in a book the process keeps beside its other state. Everything between
the two — the driver, the runner, the coordinator, the per-strategy ledger in
`trades.db`, venue-side stops and targets, the safety latch, the monitor API,
the console and Telegram — runs the code a funded run runs, because the
difference is confined to the venue object the run is handed.

```jsonc
{
  "venue": {
    "exchange": "binance",
    "market": "futures",
    "position_mode": "one-way",
    "paper": {"starting_balance": 10000, "slippage_bps": 2}
  },
  "runtime": {"directory": "runtime", "orders": "enabled"}
}
```

| Field | What it states |
|---|---|
| `venue.paper.starting_balance` | Settlement-currency balance a **new** book opens with. Defaults to `account.initial_cash`, the cash the verifying backtest started with. An existing book keeps its own balance |
| `venue.paper.maker_fee` / `taker_fee` | Fractions of notional (`0.0005` is 0.05%). Default to the commission the backtest charged (`cost_model.commission`, a strategy's own over the document's), for both: the backtest does not tell making from taking. Where strategies charged differently, the highest |
| `venue.paper.slippage_bps` | What a taker fill pays against the price it saw, in basis points. Defaults to the backtest's `cost_model.slippage` (`0.0002` is 2), the highest where strategies differ |

What a paper document must not state is refused rather than ignored:
`venue.testnet` (a rehearsal market is a different market) and
`runtime.orders: "disabled"` (a paper account is traded by a run that sends
orders). `venue.credentials` beside it names only the keys reading the venue's
market takes, which the connector declares (`MARKET_DATA_CREDENTIALS`): none on
Binance and Bybit, whose market is public, and the app key and secret on KIS,
which signs every quote. Any other key -- an account number, a key that signs
orders -- is refused at assembly, because the one document that must never be
mistaken for a funded one is the one that looks most like it. An `{}` states a
paper account with every default.

**It passes the same gate.** Paper still needs every strategy to match its
`verified_run`; what it is granted is a paper authorization, a different type
from the one that opens the account, and the only thing it can be exchanged
for is the paper book. `live doctor` prints `orders: paper`, the book's path
and the fees and slippage it fills with, and needs no key exported beyond what
reading the venue's market takes. Initialize
the runtime's safety state as for any run (see below): a new `trades.db` starts
`entry-halted` in paper too.

**How the book fills.**

- A market order fills at once at the price the run sees, moved against it by
  `slippage_bps`, and pays the taker fee — the backtest's sign rule.
- A limit order that crosses fills at once as a taker, no worse than its limit.
  One that does not rests and fills at its own price, as a maker, once the
  price reaches it. A post-only order that would cross expires; an IOC or FOK
  order that would rest expires.
- `STOP_MARKET` and `TAKE_PROFIT_MARKET` rest until the price crosses their
  trigger, report themselves triggered and fill as market orders. One that
  would trigger at once is refused, as the venues refuse it.
- `reduce_only` is held to the position, and an order that adds exposure the
  book cannot margin is refused. Leverage is what the run sets.
- Funding is charged at every settlement the venue published while a position
  was held, on the position held at that instant, at the settled rate and
  price. It reaches `trades.db` through the same cost ledger a funded run's
  venue ledger does.
- What the venue does not take, the book does not either: on a venue that
  declares no market order, no conditional order or no client order id, the
  book refuses that order as the venue would.

**On a cash-equity venue** (one that declares no margin, such as KIS):

- The book is a cash account. A buy is paid from cash -- the balance less what
  the holdings cost and what resting buys hold back, never an unrealized gain
  -- at leverage one, and a sell takes off at most the shares held and not
  already offered by a resting sell, so nothing opens a short.
- It keeps the exchange's hours (`nyse_rth`, as the backtest fills stocks):
  nothing fills while the exchange is shut, a market order then is refused, a
  limit that would cross rests until a price inside the next session reaches
  it, and an order expires at the close of the session it was placed for, as
  the broker cancels it.
- A cash dividend on the shares held going ex -- bought before the ex-date --
  is paid into cash once, gross, when the venue first states its amount (KIS
  states it around the payment). It is not a deposit, so it is not reported as
  a cash flow: like a funded account's dividend it shows as cash.

Resting orders are checked against every price pushed on the run's price
stream, before an order is placed or looked up, and once a second against a
price read by REST while none has been pushed recently, so a level crossed and
recrossed between two of those is not seen. An account read never fills
anything; it reports the book as it stands. What the book fills on its own is
pushed to the run on an in-process order stream the moment it happens, the way
a funded run hears its venue while the venue's stream is connected.

**What it keeps.** `runtime/paper_venue.db` holds every order, fill, position,
leverage setting, funding charge, dividend paid and the balance. A restart reads it back and
recovers exactly as a funded run recovers from the venue, ledger-against-venue
reconciliation included. Deleting it starts a new account; keep it beside
`trades.db`, because each describes the other.

A paper run and a run on the account never share a `runtime.directory`. The
ledger in `trades.db` does not know which kind of account it describes, so
assembly refuses a directory that holds a paper book for a run on the account
(`disabled` included), and refuses a directory where a run on the account has
recorded orders or trades for a paper run. Moving a strategy from paper to the
account is a new directory, with its safety state initialized again.

**How it shows.** The monitor API's process section carries
`order_mode: "paper"` beside `orders_enabled: true`, the console marks the bot
with a Paper badge, and every Telegram message from the run names the server as
`<name> · PAPER`.

| | `disabled` | `paper` | testnet | `enabled` |
|---|---|---|---|---|
| Market it decides on | live | live | the rehearsal venue's | live |
| Orders | none | filled in the run's own book | the rehearsal venue's | the account's |
| Ledger, stops, recovery exercised | no | yes | yes | yes |
| Keys | yes | none, or what reading the market takes | rehearsal keys | yes |
| Verified run required | no | yes | yes | yes |

What paper does not model: order-book depth, queue position, partial fills,
liquidation and auto-deleveraging. A paper fill is one a real order could have
had, not the one it would have had, so read a paper result as the strategy and
the engine's handling of it on the live market — not as what the account
would have made.

One paper account charges every strategy of a run the same commission and
slippage. Orders reach the book through the venue interface, which carries no
strategy, so where a run's strategies backtested with different `cost_model`
rates and `venue.paper` states none, each is charged the highest of them: no
strategy's paper result comes out better than its own backtest assumed, and a
strategy that assumed less pays more here than it did there. State the costs
in `venue.paper`, or give such strategies paper bots of their own, to compare
each with its backtest exactly.

## Runtime safety-control

Safety-control is the operational permission to increase exposure. It is not
economic risk policy, which decides entry size or whether positions should
close in a normally functioning market and is not the engine's to run.
Safety-control responds to operational incidents and can
only narrow the structural `runtime.orders` plus verified-run capability. It
never opens a capability those gates closed.

The latch is a row in the runtime's ledger, beside the operator inbox and the
orders it withholds. A valid state has a schema version, a monotonic revision,
`running` or `entry-halted`, and the current incident id, occurrence time,
trigger, source and public-safe reason. `entry-halted` survives restart and is
applied before the first strategy decision. Missing, unreadable or corrupt
state is effectively `entry-halted`; none is silently repaired to `running`.

What stays a file is `safety.lock`, and deliberately. An exposure admission is
held open across the venue submit it authorised, so that a halt cannot report
success while an already-admitted order is still in flight. A SQLite write
transaction held that long would block the same run from recording the fill it
is waiting for -- the latch would stall the trading it exists to stop. The lock
is zero bytes, never grows, and stays owner-only (`0600`).

A new directory therefore starts with the synthetic incident id
`uninitialized`. Inspect it, then deliberately create the first `running`
revision:

```bash
ohlryn live safety status --config bot.jsonc
ohlryn live safety re-arm --config bot.jsonc --incident-id uninitialized
```

A bot deployed with `ohlryn deploy apply` needs neither: the apply that starts
it arms a runtime directory that has never been armed, and only that
([Deploying](deploying.md#build-and-deploy-a-candidate)).

Halt locally with a reason suitable for the public observation surface:

```bash
ohlryn live safety halt --config bot.jsonc --reason "account observation degraded"
ohlryn live safety status --config bot.jsonc
ohlryn live safety re-arm --config bot.jsonc --incident-id <current-incident-id>
```

`re-arm` must name the exact incident currently printed by `status`. Every new
halt creates a new incident and revision, so a stale recovery command cannot
clear a newer incident. Corrupt and unreadable documents cannot be
re-armed or overwritten by this CLI. Preserve and diagnose the bad artifact,
then deliberately quarantine it; `status` will report `uninitialized` and the
explicit initialization command above becomes available again.

While entry-halted, the process, strategy decisions, account/order/fill
reconciliation and observation continue. `CancelOrder`, logical strategy
`DECREASE`, and protective submits continue. Strategy-risk `INCREASE`
`SubmitOrder` commands are suppressed. The moment the latch closes -- an
automatic trip inside the run, or an operator's `safety halt` put through the
running bot's API -- and once at every start, the runner converges by
cancelling only its coordinator-owned, non-terminal, logical-increase orders.
A latch written to the ledger from outside while the bot runs (a CLI with no
API to reach) is noticed by the run's internal sweep within thirty seconds
and converged on then.

`ohlryn live safety halt` and `re-arm` go through the running bot when there
is one: the bot records where its API answers in `api.json` beside its
runtime state, and the command needs the same operator credentials the API
does (`WEB_USERNAME`, `WEB_PASSWORD` by default). With no bot running the
ledger is written directly, as before, and the next start converges. A halt
the running bot cannot be asked for -- no credentials, no answer, a refusal
-- is written directly too, and said so; the bot converges on it at its next
internal sweep (within 30s). A re-arm reopens exposure and is not: it fails.
Venue `reduceOnly` is not the safety classification: primary strategy decreases
remain normal signed one-way orders, while only explicit account-level
protectors set that wire flag. The runner never adopts, cancels or flattens external/manual
orders or positions. Exposure admission and halt/re-arm use the same
cross-process lock. If halt acquires it first, the later venue submit does not
start. If a submit acquires it first, halt does not report success until that
venue call returns; the order was already in flight and cannot be claimed as
prevented. After its acknowledgement makes it observable as Ohlryn-owned, the
next safety refresh cancels it. A venue can still fill it before that
cancellation.

Automatic trips exist only when their positive thresholds are stated:

```jsonc
{
  "runtime": {
    "safety": {
      "account_observation_failure_threshold": 3,
      "order_command_refusal_threshold": 2
    }
  }
}
```

An account-observation success resets only the account-observation streak. A
successfully routed order command resets only the command-refusal streak. A
threshold trip latches and never auto-rearms. Omitting a threshold disables
that trigger; Ohlryn supplies no hidden default. External/unmanaged orders,
external/manual positions and ledger-versus-venue reconciliation mismatches are
advisory evidence only: they do not trip safety-control, stop decisions, block
trading or authorize mutation of shared-account state.

The read-only observation v1 snapshot exposes the public safety state,
artifact status, revision, incident and reason at
`/api/v1/snapshot`; each server URL identifies one bot runtime and safety
changes are part of the combined revision. The server has no halt
or re-arm route. Local CLI access to the config and runtime directory remains
the mutation authority.

This pre-release contract intentionally keeps `api_version: "v1"` while adding
the required top-level `safety` projection and safety component of `revision`.
Strict v1 consumers must update with this release; the validated example is the
compatibility fixture. Later incompatible shapes require a new API version.

## When something is wrong

| What you see | What it means |
|---|---|
| `another process already owns this runtime directory` | Another process holds the runtime lock. Identify the owner and stop it normally before restarting with the same runtime directory and ledger. Do not bypass the lock with `--runtime-dir` for the same bot/account: that can create a second writer without the existing checkpoint. On POSIX, process exit releases the lock; a leftover lock file alone does not mean it is held |
| `these environment variables are unset or empty` | The deployment did not export what venue.credentials names. The message names the variable, never its value |
| `declares behaviour the live driver does not run` | Your strategy uses a callback this release cannot drive live. The message names each one and why |
| `bot config strategy id must be a non-empty string` | Each inline strategy needs a stable `id` and a `class_name` selected from the workspace |
| `unknown strategy ... field: config` | External strategy-config references are withdrawn; state the entry inline in `strategies[]` |
| `must be spelled 'module.path:attribute'` | A plugin reference is missing its attribute half |
| `was verified by Ohlryn <version> and this is Ohlryn <version>` | The named run came from a different engine. Verify with this engine, or run the engine it names |
| `orders a read-only run cannot manage` | The checkpoint has live orders and this run cannot cancel them. Their timeouts are not driven until a run with orders enabled takes the directory over |
| `state: entry-halted` | New exposure is blocked. Read the artifact status, reason and current incident id; fix the cause and re-arm that exact incident deliberately |
| `artifact: corrupt` or `unreadable` | Exposure remains fail-closed and the CLI will not repair the document to `running`. Preserve and diagnose it before deliberately quarantining it |
| `strategy <id> failed to decide (candle)` | Your strategy raised. Its decision for this candle was lost and is asked again inside the candle; the other strategies' decisions and orders in the same round went on, and the traceback is on the diagnostic stream |
| `internal sweep: ... was due and had no timer` | The run's thirty-second sweep found a moment it should have had a timer for and ran it. Nothing was lost, but it is a scheduling defect worth reporting with the log line |
| `<command> was refused` | The coordinator or the venue rejected an order command — an expired key, an IP ban, too little margin, a duplicate id. The run continues and **exits non-zero**, because a run whose every command was refused otherwise looks exactly like a quiet one |
| `publishes no testnet endpoint to ask for` | `venue.testnet` was asked of a connector whose signature cannot take it. Bring a connector that has a rehearsal endpoint — dropping the line instead points the run at the live endpoint |
| `accepted venue.testnet and reports it is not on a testnet endpoint` | The connector took the argument and did not act on it. That is its defect to fix, not yours to work around |

Diagnostics go to stderr and results go to stdout, so a service can capture the
two separately.

## Venue-authoritative live costs

The runtime SQLite file now keeps an idempotent `cost_ledger`, durable
commission jobs and funding cursor/status. A terminal managed fill and its
commission intent commit together; the order and strategy paths never wait for
the later REST lookup. Stream fees are provisional comparison evidence. Only
the exchange execution/income ledger rebuilds `Trade.fees`, `funding_fee` and
per-order fees, including a confirmed zero commission.
Commission in a non-settlement asset remains durable evidence but is reported
unavailable instead of being added to a scalar in another unit.

Commission is attributed only when the venue order id belongs to an Ohlryn
order in this runtime. Funding is collected account-wide once per window and
is projected only when exactly one Ohlryn trade contains the settlement and
durable account snapshots bracket it with zero external residual. Everything
else, including snapshots more than five minutes from settlement, remains
`unmatched` or `orphan`; no proportional or modeled allocation is
made. A runtime directory remains bound to one account by deployment policy,
so do not reuse its database for another account.

Cost collection is low priority. A cost request already on the wire never
holds the admission path for order or account recovery. Commission uses bounded concurrency,
timeout, exponential backoff and jitter. Funding prefers one account-wide
request, runs at most once per interval, and defers at least 15 minutes after a
rate-limit refusal; per-pair fan-out exists only for connectors without the
account-wide method. The observation `evidence.costs` surface reports
`pending`, `failed`, `unavailable`, `unmatched`, `orphan` and
`last_success_at`. A trade's `actual_fee` is available only after every known
owned order succeeds; pending, failed and history-unavailable remain reasoned
unknowns.

Historical repair is offline and dry-run by default:

```bash
.venv/bin/python scripts/backfill_live_costs.py \
  --config bot.jsonc --start 2026-08-01T00:00:00Z --end 2026-08-29T00:00:00Z

.venv/bin/python scripts/backfill_live_costs.py \
  --config bot.jsonc --start 2026-08-01T00:00:00Z --end 2026-08-29T00:00:00Z --apply
```

The script takes the same `live.lock`, so it refuses to compete with a live
runtime. It pages windows with 1.5-second request pacing by default. `--apply`
creates a timestamped SQLite backup before opening the writable store and then
uses the same ledger/projection path. Current official retention is treated as
three calendar months for Binance USD-M income and user trades and two years
for the Bybit V5 execution and transaction logs; older ranges are reported unavailable and
never estimated.

## What this cannot tell you

Being honest about the edge of the evidence is part of the contract:

- **The `verified_run` comparison is not full projection preflight.** It checks
  the engine version string (and the build attestation or sealed `candidate.json`
  evidence when present) and the strategy source digest, and requires a resolved
  `spec`, against which it compares parameters, per-instrument parameters,
  schedule, fixed historical instruments (or a selector-only strategy's
  membership policy), data requirements and calendar.
  Margin, the live refresh interval, order policy and the semantic aggregate are not
  compared. A manifest without `spec` is refused.
- **No field in a verified run names an account**, so this gate does not bind
  the run to an intended account. `verified_run` names an existing backtest
  directory; there is no separate lock document to generate. The operator owns
  the verification verdict and the inputs the comparison does not cover.
- **A read-only run observes fills but drives nothing.** It applies what the
  venue reports about orders it recovered, so its checkpoint and event log
  stay honest — but no timeout expires and no cancellation is requested until
  a run with orders enabled takes the runtime directory over. That honesty
  costs one venue read per open order each time one comes due, with no
  backoff, so a read-only run left over a busy order book spends a real
  request budget.
- **Account evidence runs on its own clock.** Every run
  calls the connector's `get_positions` once at startup and then once per
  `account_audit_interval_seconds`; `get_open_orders` follows the same cadence
  while no healthy order stream is connected, and otherwise every
  `stream_safety_net_seconds`, so runtime external
  activity cannot be mistaken for a static account. A connector may fan
  `get_open_orders` out to ordinary and conditional-order endpoints. A
  reconnected order stream audits immediately rather than waiting out the
  interval — the gap a dropped socket left is exactly what a poll is for.
  These reads are made without the transport's rate-limit retry, so a busy
  venue costs an audit rather than the schedule; the first refusal for request
  rate stands them down for a minute and is logged rather than counted toward
  the account-observation threshold, and a refusal in the window after that is
  counted.
- **A testnet that is asked for is not always a testnet that was given.** A
  connector that accepts arbitrary keyword arguments can swallow the request.
  `live doctor` distinguishes confirmed from unconfirmed; treat unconfirmed as
  unknown.
- **There is no implicit circuit-breaker policy.** Only the two explicitly
  configured consecutive-failure thresholds above can trip safety-control.
  Refusals remain counted, logged and reflected in the exit status whether or
  not a threshold is configured.
- **The offline example is a teaching fixture, not a paper venue.** It has no
  market, no latency and no rejections. A run against it is evidence about this
  package, never about a strategy.
- **Offline tests do not establish production readiness.** A bounded mainnet
  canary can support only its recorded revision, venue and exercised paths. It
  does not establish long websocket recovery, rate-limit behavior or every
  fill-versus-cancel race; retain that evidence separately for each deployment.
- **A no-order run does not prove sizing.** It proves what would have been
  asked for, not that the venue would have accepted it. The driver sizes at
  contract multiplier one, which is right for a USDⓈ-margined perpetual and is
  not read from an instrument registry.
- **A read-only run does not set venue leverage or margin mode.** An
  order-enabled run assures margin mode and then sets leverage before recovery
  and the first decision. Bybit only verifies the account mode and refuses startup
  on a mismatch or unavailable evidence; it never changes that mode automatically.
- **A simulated fill is instant and a real one is not.** A decision that would
  open and close inside one backtest candle opens here and closes at a later
  candle, once the position it would close exists.
- **`live.safety_limits` are order ceilings, not a circuit breaker.**
  `max_notional` and `max_open_positions` refuse exposure-increasing orders and
  increment durable limit evidence. They do not stop the process, define a
  refusal threshold, or replace a separate safety-control mechanism.
- **A submission the venue refuses is not retried on that candle.** The
  coordinator registers an order before it calls the venue, so a rejection —
  too little margin, a lot-size error, a rate limit — leaves the id registered
  and the driver recognises it and moves on. The run counts the refusal and
  exits non-zero; it does not decide again until the next candle closes.
- **A position the run did not open is not adopted, and not corrected.** Each
  strategy's position is what its own fills built, so something the venue holds
  that no strategy accounts for shows up as a disagreement between the sum and
  the venue. The run reports it at startup and whenever it changes at runtime.
  The disagreement does not stop decisions or orders that take risk off, though
  a full reconciliation holds back exposure-increasing orders on that symbol
  until a later read matches it: adopting the venue's
  number would attribute someone's position to whichever strategy touched it
  next, while overriding it would trade against a book that does not exist.
  Fills the account's order history shows were placed outside Ohlryn become
  the operator's own manual holding, which is never a strategy's; a difference
  with no such fills can be registered as theirs by hand.
- **Venue cost history has a hard edge.** A worker or backfill cannot reconstruct
  rows the exchange no longer serves. Those ranges remain unavailable rather
  than being filled from a configured simulation rate.
- **`required_history_bars` is a strategy setting both modes read.** A
  scalar is normalized to the same budget for every declared timeframe. A map
  must name the primary and every informative timeframe exactly once; missing
  and unrelated keys are refused by the loader before a connector opens. JSON
  Schema validates the map's key/value shape; the loader owns this cross-field
  equality because standard JSON Schema cannot reference sibling values. The driver fetches
  and retains each series independently, paging history in venue-safe batches when a budget
  exceeds one request, and keeps the declared number of closed
  candles while allowing one extra in-progress
  candle at the venue boundary. That budget is what the *first* read of a
  series costs; every read after it asks only for the intervals that have
  closed since, so a long-lived run pays the declared window once per series
  rather than once per decision. A backtest that starts at its first candle walks
  the whole window regardless, so a depth declared smaller than a strategy's
  real lookback can leave an indicator empty only in live -- or in a backtest
  that starts later, such as a reference restarted from a flat point. `live
  doctor` prints every resolved budget; check each against the longest window
  that series serves. Stated inside `live` it is refused, with where it moved.
- **A calendar is applied, and it is the strategy config's own.** The driver
  filters candles into the declared sessions with the same function a backtest
  filters with, and refuses to send an order while that calendar is shut. What
  it does *not* need to reconcile two declarations: the calendar lives in the
  one strategy document both modes read, and an order-enabled run refuses one
  that differs from its verified run's resolved spec (a read-only run makes no
  such comparison).

Deployment is executed by `ohlryn deploy plan|apply|history` and
`ohlryn rollback`, not by `live run`.

## Telegram notifications

Install `ohlryn[live]` and select the built-in provider in the bot document. It
runs directly under `ohlryn live run`; no consumer adapter or event-sink plugin
is needed. Values below are environment variable **names**, never credentials:

```json
{
  "runtime": {
    "directory": "runtime",
    "notifier": {
      "type": "telegram",
      "token_env": "TELEGRAM_TOKEN",
      "chat_id_env": "TELEGRAM_CHAT_ID",
      "server_name_env": "SERVER_NAME"
    }
  }
}
```

This provider sends startup success/failure, ERROR logs, shutdown, accepted LIMIT
orders, first entry, additional/partial reduction fills, and final exit.
Cross-sectional rebalance results
are sent as one summary per target, with a follow-up once fees are confirmed. Missing token/chat values keep logging-only behavior. Without
`runtime.notifier`, the default remains log-only; `runtime.plugins.notifier`
continues to accept a custom `module:factory`. Selecting both is an error.
`live doctor` names the provider without opening Telegram or reporting secrets.

The native runner attaches the provider after the durable trade projection and
fans out to the configured event sink (the default is `events.jsonl`). Custom
repository and event-sink plugins remain usable. An accepted LIMIT event whose
order has already retired produces one unavailable-details warning, so it cannot
block subsequent fill events. Terminal events do not manufacture fill alerts.

Delivery uses an in-memory FIFO with three HTTP attempts, a 10-second request
timeout and 1/2-second connection backoff. Telegram's `parameters.retry_after`
controls rate-limit retries (a proxy `Retry-After` header is also accepted).
Startup failure receives a 40-second drain; normal drain and final worker stop
have separate 10-second budgets. ERROR forwarding stays attached through venue
and strategy teardown, then the provider closes its HTTP session and handler.
Failures before notifier creation (config parsing, composition or runtime lock
acquisition) are still reported through the command/log, not Telegram.

`telegram-receipts.sqlite3` deduplicates **local dispatch admission** by durable
event ID, including replay after a restart. It is not a remote-delivery receipt
or exactly-once guarantee: a crash after claiming an ID, exhausted retries, or a
drain timeout can lose an alert; an ambiguous HTTP retry can send a duplicate.
JSONL still records every attempted event delivery. The provider's tests use fake
HTTP; deployment and actual Telegram receipt are separate operator checks.

Transport reference: [Telegram sendMessage and formatting](https://core.telegram.org/bots/api#sendmessage)
and [ResponseParameters](https://core.telegram.org/bots/api#responseparameters),
checked 2026-09-13 against Bot API 10.3.

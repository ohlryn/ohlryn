---
title: "Operator controls"
section: "Live operations"
purpose: "Distinguish status checks from commands that change the running bot."
---

# Operator commands

Basic credentials are the operator's identity: a server that declares them can
be commanded, and one that declares only a monitor Bearer token stays read-only.
There is no separate opt-in flag, because the existing UI signs in with the same
Basic pair to read -- a switch that had to be on wherever anyone logs in could
only ever be wrong.

The inbox lives in the runtime's own ledger (`trades.db`). There is no second
path to configure, and so none to point at the wrong runtime:

```python
application = LiveApplication(composition, clock=clock)
app = create_app(
    "bot",
    Path("/srv/bot-runtime"),
    observations=application.observations,
    market=application.market,
    basic_username=os.environ["WEB_USERNAME"],
    basic_password=os.environ["WEB_PASSWORD"],
    allowed_origins=["http://localhost:5173"],
    operator_commands=application.operator_command,
)
application.attach(YourHttpService(app))
```

The existing order-enable gate and safety latch still apply. Neither command
configuration nor `start` enables orders or rearms a safety halt. Runtime JSON
configuration is unchanged.

Submitting a command writes to the runtime's ledger, and that file write access
is itself an operator capability. The runner holds the existing exclusive
runtime lock and writes its canonical order, fill and position state to the same
file; because the inbox lives in that ledger, there is no path by which another
runtime's inbox can be picked up. Without `operator_commands` the inbox still
records commands, but every order command is refused as `bot_not_running`.
Basic credentials require HTTPS or an SSH tunnel when transport leaves the host.

## HTTP contract

`POST /api/v1/commands` requires valid Basic credentials, `application/json`, and
a request body at most 16 KiB (1 MiB for `import_capital_baseline` and
`import_cost_evidence`). A browser's `Origin`, when present, must exactly
match an explicitly allowed origin. Originless authenticated CLI requests work.
A valid monitor Bearer gets 403 for POST. A server that declares no Basic
credentials does not carry these routes (404).

```json
{"request_id":"operator-20260913-001","action":"stop"}
```

`request_id` contains 1–128 ASCII letters, digits, `_` or `-`. A new request returns
202; the same ID and canonical payload return the stored receipt with 200; a
changed payload under that ID returns 409. Unknown actions, unsupported fields,
invalid numbers and malformed requests return 422. The client must reuse the same
ID when retrying the same operation, including after a lost HTTP response.

The request carries the command out before it answers, through the running
bot's own order interface in the same process: the receipt it returns is the
outcome, not a promise of one. Nothing polls the inbox; it is the record of what
was asked and how it was answered. A command that cannot be carried out now is
refused now, with the reason in `error.code`:

- `bot_not_running` — no bot is running behind this API, or it is starting or
  stopping. Nothing is held to be sent later.
- `paused` — the bot is paused, and the command adds exposure (`manual_entry`,
  `manual_add`, `resolve_leverage`, `resume_portfolio`). Commands that take risk
  off are carried out.
- `account_not_reconciled` — the bot's last account audit did not succeed, and
  the command adds exposure. Commands that take risk off are carried out.

A receipt that comes back `queued` means the inbox was too busy to carry the
command out at that moment; submit the same request again with the same
`request_id` and it is carried out then. An order command still queued when a
bot starts is refused (`bot_not_running`) rather than sent that late.

Read the receipt with `GET /api/v1/commands/{request_id}`. Its fields are:

- `request_id`, `action`, UTC `accepted_at` and `updated_at`.
- `status`: `queued`, `executing`, `completed`, `rejected` or `uncertain`.
- `result`: null, or an object with `outcomes` and optionally `paused`.
- `error`: null, or `{code, message}` with a public, sanitized explanation.

Each outcome reports `client_order_id`, `strategy_id`, `instrument_id`, `status`
and nullable `error`. Statuses are `planned`, `waiting_for_cancellation`,
`submitted`, `cancel_requested`, `deferred`, `rejected`, or `uncertain`. Mixed batch
results remain visible individually. `completed` means the bot handled the
request; it does **not** mean the exchange filled or cancelled every order. A
close that has to wait for an increase's cancellation to settle stays
`executing` with `waiting_for_cancellation`, and is carried on by that order's
own update -- pushed or polled -- rather than by a clock.
`deferred` means canonical decrease admission durably retained a close behind
protective orders. Subsequent exchange state belongs to the existing snapshots
and order event stream, not the command receipt.

`GET /api/v1/control/status` returns `enabled`, `runtime_identity` and persisted `paused`. There
is no heartbeat field: the process that executes commands is the process
answering this, so being answered at all is that evidence. Python consumers can use
`ohlryn.application.live.control.read_control_status(runtime_directory)` to read
the same state without creating files; it returns `None` when the run has no
ledger -- which is not the same answer as "running and not paused" -- and raises
`ValueError` for invalid state.

## Actions and ownership

| Action | Fields and behavior |
| --- | --- |
| `start`, `stop` | Resume/pause strategy decisions. Observation, fill reconciliation and manual commands that take risk off keep running. Persisted across restart. Applied by the request that submits it, with or without a running bot; one left `queued` by a busy inbox is applied by a repeat of the request or when a bot next starts. |
| `safety_halt` | `reason` (public-safe, at most 500 characters). Latches the entry halt in the runtime's ledger and, in the same moment, cancels the resting entry orders this run owns. The receipt's `result.safety` is the latch as written. `ohlryn live safety halt` sends this when a bot is running on the directory. |
| `safety_rearm` | `incident_id`: the current incident, exactly. Re-arms the latch; a stale id is refused (`safety_rearm_refused`). `ohlryn live safety re-arm` sends this when a bot is running. |
| `manual_entry` | `instrument_id`, `side` (`long`/`short`), optional `strategy_id`, `stake_amount`, `leverage`. Omitted stake uses the selected native strategy's `custom_stake_amount`. Must be flat for this strategy. The operator's own order (`strategy_id: "manual"`) also takes `amount`, `order_type`/`price` and `exits`; see Manual holdings. |
| `manual_add` | `instrument_id`, positive `stake_amount`, optional `strategy_id`. Adds in the existing strategy position's direction. |
| `manual_reduce` | `instrument_id`, positive `amount` in base-asset units, optional `strategy_id`. An amount at or above the owned quantity becomes a full close; a remainder below the venue's minimum is decided by decrease admission when the order is sized. |
| `close_position` | `instrument_id`, optional `strategy_id`. Closes only the selected strategy's owned quantity. |
| `cancel_order` | `client_order_id` and/or `venue_order_id`; optional strategy/instrument filters. If both IDs are given, both must identify the same managed order. |
| `cancel_grid_orders` | Optional strategy/instrument filters; only native managed grid orders. |
| `cancel_all_orders` | Optional strategy/instrument filters; only configured strategies' managed orders, including protectors. |
| `close_all_positions` | Optional strategy/instrument filters; close the frozen set of managed strategy positions. Without `strategy_id` it leaves the operator's own holdings (below) alone; `strategy_id: "manual"` closes those. |
| `adopt_residual` | `instrument_id`, `side` (`long`/`short`), positive `amount`, optional `strategy_id`. Books an unexplained account difference as the operator's own holding -- or, naming a strategy, as that strategy's. Sends no order. See Manual holdings below. |
| `release_manual` | `instrument_id`. Forgets the operator's own holding of that instrument. Sends no order. |
| `restate_split` | `instrument_id`, `ratio` (new shares per old: `2`, `0.1` or `"1/10"`), positive `expected_venue_amount`. Restates every holding of a share across a split the account already shows. Sends no order. See Splits below. |
| `manual_exit_set` | `instrument_id`, `role` (`tp`/`sl`), `kind` (`limit`/`market`), `price`, optional `size` (share in (0, 1]; omitted is the whole holding) and `exit_id` (move or resize that level). A closing level of the operator's own holding. |
| `manual_exit_remove` | `instrument_id`, `exit_id`. Removes a closing level and cancels its order. |
| `manual_watch` | `instrument_id`, `watch` (boolean). Adds or removes an instrument from the connection's watchlist on the manual screen. Sends no order. |
| `block_entries` | `scope` (`bot`/`instrument`/`strategy`), `target` (none for `bot`), optional `starts_at`, `ends_at` or `duration_seconds`, `cancel_pending` (default true), `include_operator` (default false), `reason`. Holds back new entries for a period. See Entry blocks. |
| `lift_entry_block` | `block_id`, optional `reason`. Ends a block now, or cancels one that has not started. |
| `resume_portfolio` | `strategy_id`. Resumes that portfolio strategy's stopped target -- halted, or carried to the next session -- planned again from what the strategy holds, its limit ladder from the first step. A resumed target is carried from session to session until it completes, past its start window. Refused with `strategy_missing_or_ambiguous`, `portfolio_not_configured` (not a portfolio strategy), `portfolio_not_started`, `portfolio_complete`, `portfolio_not_stopped` or `portfolio_orders_pending`, and like any increase while paused or before the account is reconciled. See [portfolio rebalancing](../portfolio-rebalance.md). |

A strategy's manual orders are market orders. `stake_amount` is quote-currency margin, converted
using the current price and the strategy's leverage. A strategy's manual order
cannot choose another leverage: a `leverage` that differs from the one bound to
the symbol (its leverage record, or the strategy's declared value) is refused
with `leverage_fixed_by_strategy`, and the same value is accepted. A
`limit` order is refused with `limit_requires_manual_owner` and an `amount`
with `amount_requires_manual_owner`; both are only for the operator's own
holding. Each such order is tagged `operator_*`, and the console marks the
trades it opens or closes as Operator (`entry_origin`/`exit_origin`) rather
than Signal.
Strategy/instrument selection must resolve to one
configured strategy for single-position operations; ambiguous or unknown targets
are rejected. Symbols use configured canonical instrument spelling. Global
`*_all_*` operations intentionally cover all eligible configured strategies.

Closures first cancel this strategy's pending increases, wait for terminal order
and fill projection, then size the remaining strategy-owned position. New strategy
increases on a waiting target are suppressed. Protective decreases use the native
`StrategyDecreaseAdmission` durable cancellation/defer/recovery path. Account-wide
venue cancel/flatten APIs and external positions are never used. Manual commands
still pass runner limits, order-enable and exposure safety admission.

`stop` pauses every strategy callback, including local stop-loss logic. Venue
protectors and canonical order/fill reconciliation continue, and so does placing
the venue stop of a position that fills while paused — an entry sent just before
the pause, or a manual one — which asks that strategy's stop callback once. A pause that lands
while a round is deciding asks no strategy that has not started deciding, and
holds back the exposure-increasing orders the others answer; their decreases —
stop losses, exits — are still sent. Use the safety latch
for an exposure halt without pausing strategy callbacks. A manual cancellation
does not disable the strategy; a subsequent candle close can request new orders.

Every command is carried out through the run's one serial queue, so it never
runs beside a decision or a fill being applied; it is still carried out inside
the request, at most one running task away.

## Manual holdings

A position an operator holds on the account as their own, apart from every
strategy, is kept under the reserved owner `manual`. No strategy signal opens,
adds to, reduces or closes it, and it is left out of strategy positions, trade
history and performance on the console. A config may not declare a strategy
with the id `manual`.

There are therefore two kinds of manual order, and they stay apart:

- **A strategy's manual order** -- `manual_entry`, `manual_add`,
  `manual_reduce` or `close_position` naming a strategy -- becomes that
  strategy's position, and its signals manage it from then on. Sized by stake,
  at the strategy's leverage, as above.
- **The operator's own order** -- the same actions with `strategy_id: "manual"`
  -- is booked to the manual holding through the order's client id. Size it with
  `amount` (base-asset quantity) or `stake_amount`. It passes the same gates as
  any other order: pause, account reconciliation, the safety latch, order
  enable and the venue's minimums. A strategy's `max_open_positions` and
  `max_notional` are that strategy's limits and do not apply to it.
  `cancel_all_orders` without a `strategy_id` leaves these orders alone, as
  `close_all_positions` leaves the holdings.

### What the operator's own order may trade

Any perpetual the venue lists as trading and settling in the account's currency
-- the one its strategies' contracts settle in -- not only the instruments this
run's strategies trade (`instrument_unknown_to_venue`, `instrument_not_tradable`,
`instrument_settles_in_another_currency` otherwise). The first order on a new instrument binds its venue alias and the
account's margin mode and is remembered, so a restart binds it again before
the holding is recovered.

`order_type: "limit"` with a `price` rests a good-till-cancelled limit order
until it fills or `cancel_order` takes it back; a market order is the default.
An entry on the side the holding already leans is an add; one against it is
refused (`opposite_to_manual_holding`) -- reduce or close it instead.

Leverage follows whoever depends on the symbol, decided in one place:

| The symbol is | Leverage | A different `leverage` |
| --- | --- | --- |
| Declared by a strategy (flat or not, dynamic universe included) | The strategy's | `leverage_fixed_by_strategy` |
| Held or on order by the manual owner | That holding's | `leverage_fixed_by_manual_holding` |
| Neither | The requested value, set while the account is flat on it | `leverage_required` when omitted |

A run whose recovered manual holding sits at another leverage than a strategy
that declares the same symbol refuses to start. A dynamic universe that picks
such a symbol while running is reported as an error and the manual value is
kept; that strategy's increases are refused by leverage admission.

### Closing levels

Each manual holding carries closing levels: a take profit (`tp`) or stop loss
(`sl`), at a price, for the whole holding (Full) or a fixed share. A take profit
is a resting `limit` or a `market` order at its trigger; a stop loss is always
a stop market (`stop_loss_is_stop_market`). Set them with `manual_exit_set`, or
attach them to an entry with `exits` (a list of `{role, kind, price, size?}`,
`size` a share of the entry's fill); attached levels are created from what
fills, and a Full one replaces the Full level already on that side. Refusals:
`exit_on_the_wrong_side` (a take profit sits beyond the entry in the holding's
favour, a stop loss against it), `exit_would_fire_now` (against the mark),
`full_level_exists`, `exits_exceed_holding`, `exit_not_found`, `invalid_size`,
`manual_not_held`; a strategy order carrying `exits` is refused with
`exits_require_manual_owner`.

The run keeps the venue's orders matched to the levels:

- Per side, fixed levels keep their quantity nearest the entry first; when the
  holding shrinks, the ones furthest from the entry shrink first. The Full level
  covers what is left and is not sent when nothing is.
- A fixed level is spent as its orders fill: it covers only what it has not
  closed yet and goes once it has closed it all. A Full level has nothing to
  spend and stays while anything is held. An attached level grows only by what the entry fills
  after it was made, so what it already closed stays closed.
- The orders are reduce-only, except where the strategies hold the other side
  of the same symbol: there the take profits and stop losses are plain orders
  sized to the manual amount (the console says "plain, not reduce-only"),
  withdrawn the moment that amount changes, and reduce-only again once the
  strategies are flat or on the holding's side.
- **Accepted risk on that symbol.** The venue does not net plain orders and
  does not cancel one when another fills: a take profit and a stop resting for
  the whole holding add up to twice it. When one fills, the run withdraws the
  other as soon as the fill reaches it. If the run is stopped or cut off from
  the venue when one fills, the other stays on the venue, and if it fires it
  opens a position no ledger owns. The full reconciliation the run makes when
  it starts again or its order stream reconnects finds it as an unexplained
  difference, which holds new strategy entries on the symbol back until it is
  booked or closed. A plain stop being replaced after a fill leaves a short gap
  with no stop, since the old one is withdrawn before the new one is sent.
- A replacement where both the old and the new order are reduce-only stops puts
  the new one first, so the holding is never unprotected; any other replacement
  cancels the old order first.
- A level the venue refuses is not sent again until it changes; the refusal is
  shown on the level. A stop loss the venue refuses, or one smaller than the
  venue trades, is also sent as a state alert once, since that share of the
  holding has no stop. The venue's limits on conditional orders and minimum
  order value are not checked in advance.
- Triggers use the venue's last price on both Binance and Bybit.
- When the holding closes, its levels go with it, so the next holding on that
  instrument does not inherit an old stop.

### Stop-loss risk history

Every change to a manual holding's quantity or stops appends a row to
`manual_risk_events` in `trades.db`, which is never rewritten: the stops at that
moment, the risk if they all fired (`Σ (entry − stop) × side × quantity`, a
negative value being profit locked), that risk as a share of capital and of
equity as the account was then read, the coverage, and the cause (dashboard,
venue app, registered, exit fill, released). The console reads it per position
(`/api/v1/console/manual/risk?position_id=`) and lists closed holdings with the
largest risk they carried (`/manual/history`).

### What the account is expected to hold

The account is expected to hold the strategies' sum **plus** the manual
holding. A venue position that matches that is reconciled, so it neither holds
entries back nor raises a disagreement alert. What is left over is the
unexplained difference, `venue − strategies − manual`, and it is still treated
exactly as before.

**Fills placed outside Ohlryn are booked to the manual owner on their own.**
When an audit finds an unexplained difference, the run reads the account's
order history for that symbol back to when it last matched (with five minutes'
margin, at most seven days). It leaves out every order an Ohlryn run placed
(its client ids), every order the venue placed itself -- liquidation,
auto-deleveraging and delisting settlement, as Binance (`autoclose-`,
`adl_autoclose`, `settlement_autoclose-`, type `LIQUIDATION`) and Bybit
(`createType`) document them -- and every order this run already knows. A Binance
conditional order that fires is placed as a separate order under the venue's own
client id; the history names its parent (the algo order's `actualOrderId`), and
one whose parent Ohlryn placed is left out too. Before booking, the run also asks
the venue about each stop or take profit of its own still resting on that
symbol: one that is no longer waiting for its trigger may be the fill, not yet in
the ledger, that the difference is made of, and nothing is booked. When the venue's answer cannot
say who placed a fill -- an order rebuilt from its fills because the order read
failed, or one whose fired parents could not all be read -- nothing is booked.
Only when
the fills left add up to exactly the difference are they booked, each under
`external:<venue order id>` so the same fill is never booked twice. The same
difference is read once, and not within 30 seconds of a fill landing in the
ledger. Orders from another automated system on the same account are booked
the same way: anything not placed by Ohlryn or by the venue is the operator's.
A difference the history does not explain exactly stays a difference.

`adopt_residual` is the fallback for a difference with no fills to prove it,
which the operator recognizes as their own. It is compare-and-set: the command
carries the signed difference the screen showed (`side` and `amount`), the bot
reads the account again, and anything else is refused. Refusals:

- `residual_changed` — the difference is no longer what was sent.
- `no_unexplained_difference` — the account agrees with the ledger.
- `orders_unresolved` — before reading the account, the bot asks the venue
  about every open order on that instrument, so that a fill still on its way
  reaches its strategy rather than being booked as yours; one the venue cannot
  find refuses the registration.
- `orders_in_flight` / `fill_just_landed` — a market order on that instrument
  has not settled, a fill is still being recorded, or one landed within the
  last 30 seconds, so the difference may be a strategy's fill the venue has not
  reported yet. Try again shortly.
- `instrument_not_traded_by_this_run` — neither a strategy in this run nor the
  manual owner trades it.

Naming a `strategy_id` books the difference to that strategy instead: what the
operator entered by hand on its behalf, which it then holds and plans from. This
is how a portfolio target that stopped short is completed by hand without the
next resume or cycle buying the same quantity again. The strategy must trade the
instrument (`strategy_missing_or_ambiguous`, `instrument_not_traded_by_strategy`).
A fill the run already booked as the operator's from the account history has to
be released with `release_manual` first; it is then unexplained again and can be
registered to the strategy.

On success the instrument is reconciled at once, and a difference that appears
later is a disagreement again. `release_manual` is the reverse: it drops the
holding without an order (`manual_not_held` when there is none,
`manual_orders_pending` while a manual order on it is open). If the account
still holds that quantity, the next audit reports it as a disagreement again.
Registering, releasing, booking an outside fill and manual fills are sent as
informational notifications.

### Splits

A split is not a fill. The morning after one the account holds the new number of
shares, the ledger still holds the old one, and every strategy holding the share
stops on the disagreement -- a portfolio target retries every minute and plans
nothing new. On a venue that trades shares the disagreement alert names the
ratio it is shaped like and the `restate_split` that would answer it. Registering
the difference with `adopt_residual` instead would book it as a fill at today's
price and get the cost and the profit wrong.

`restate_split` rewrites every owner's holding of the instrument -- each
strategy's and the operator's -- in post-split units: quantities times the
ratio, prices (average, entry, stop, target, and the fills the holding is made
of) divided by it, the money paid and made left as it was. A portfolio target
that counts the holding is restated with it, in the same transaction, so a
finished rebalance does not read as one that changed. It is compare-and-set: the
account is read again and the command goes through only when it holds exactly
the ledger times the ratio (`account_is_not_this_split` otherwise -- a cash-in-lieu
remainder is refused, not rounded) and exactly `expected_venue_amount`
(`venue_amount_changed`). It is refused while an order on the instrument is open
(`orders_pending`), while the operator's closing levels are set on it
(`manual_exits_set`; their prices are in the old units -- remove and set them
again), while a fill is landing, and when nothing is held (`nothing_held`). Run
again after it has gone through, it finds the account agreeing and is refused,
so it is never applied twice. Nothing restates a holding unasked.

## Entry blocks

`block_entries` holds back new entries for a period: the whole bot, one
instrument (every strategy on it) or one strategy (every instrument it trades).
While a block is in force, a strategy signal that would open or add is not
sent, and because a candle is decided once, that signal is skipped rather than
saved for after the block. Reductions, closes, stop losses and take profits keep
running. With `cancel_pending` the run cancels the resting entry orders the
block covers once, when it starts. Operator entries -- a strategy's manual
order, or the manual owner's -- are held back only when `include_operator` is
set (`entry_blocked`); a strategy-scoped block never covers the manual owner.

Blocks are kept in `trades.db` (`entry_blocks`) and never deleted, so they
survive restarts and stay in the history with when they were lifted and why.
Setting and lifting one is sent as an informational notification. Refusals:
`invalid_block_target`, `block_already_over` (the end is not after the start),
`block_not_found`, `block_not_in_force` (lifting one already over).

## Signal state

For each strategy and instrument, the operator document carries what the last
closed candle decided and what came of it, under
`strategies[].instruments[].signal`: the decision (`long`, `short` or none), the
result read from the order book (`filled`, `working`, `rejected`, `expired`,
`already_in_position`, `no_order`, `not_sent`, `none`, or `held` with the reason
the runner held it back -- `entry_block`, `position_mismatch`,
`account_not_reconciled`, `unowned_conditional_order`,
`operator_close_in_progress`, `paused`, `safety_limit`, `order_gate`), a resting
priced entry as a plan (side, price, order type, valid until) and when it decides
next. It is not restored after a restart: until the next candle closes, the state
is `unknown`.

## The console's manual screen

The bundled console gives each connection a manual trading screen
(`/manual/:connectionId`): the account and the manual holdings, a search over the
venue's perpetuals and a watchlist (`manual_watch`, stored per connection), a
chart of any instrument with the holding, its levels and resting orders drawn on
it, an order panel (limit or market, size in coin or USDT, the leverage the table
above fixes, closing levels, the margin it uses, an estimated liquidation price
and the stop-loss risk), and tabs for positions, open orders, closed positions
with their risk history, and the differences that need review. A new order and a
registration are confirmed before they go; moving a resting order or a level by
dragging is applied at once and offered back with Undo. Its reads are
`/api/v1/console/manual`, `/manual/instruments`, `/manual/quote`,
`/manual/candles`, `/manual/risk`, `/manual/history` and `/entry_blocks` (screen
routes, below); prices, mark, funding and candles of an instrument no strategy
streams are read over REST only while the screen asks. The bot screen shows the
signal state, the strategy's operator orders, entry blocks and the Origin of each
trade. The public `/api/v1/snapshot` lists the manual holding as the owner
`manual`, beside the strategies.

## Restart and incomplete outcomes

The runner persists claim and batch target identities before venue calls. It
never automatically requeues an executing request after a process interruption.
Such a request becomes `uncertain`, preserving its child IDs for comparison with
canonical order state. Already checkpointed orders are recovered by the existing
coordinator, using the same deterministic client IDs. A request interrupted
before any order was sent can also remain uncertain: this conservative outcome
avoids guessing that retry is safe.

Do not automatically issue a new ID for an uncertain or partially completed batch.
Inspect its child outcomes and canonical orders first. A cancellation ACK alone
is not a completed cancellation.

Force rebalance and backtest execution are not part of this operator slice. No production exchange call
is required to validate the contract: tests use offline venues and temporary
runtime/control directories.

Application addon routes can reuse `from ohlryn.server import require_operator` as a FastAPI dependency. `create_app(operator_writes_enabled=True)` explicitly enables this capability without a live command inbox and still requires Basic credentials. Declaring Basic credentials also enables it. POST requires JSON; DELETE requires JSON only when it has a body. Browser origins remain exact, and monitor Bearer credentials remain read-only.

## The bundled UI's own routes

`create_app(bot_config=...)` also mounts the routes the dashboard this project
ships reads, under `/api/v1/console`. They are behind the same credentials as
everything else under `/api/v1/`, and a deployment that names no `bot_config`
does not carry them at all.

**These are not a public API.** They are that screen's views: `is_running`,
`position_side` and `unrealized_pnl_pct` state what a dashboard
needs to draw, not what the run is. Nothing in `ohlryn.server.console` is
exported from `ohlryn.server`, whose public surface stays `create_app`,
`ApiService`, `SnapshotDTO`, `ServedRuntime` and `require_operator`. No stability is
promised to an outside consumer for these paths, these field names or these
values -- they move when the screen moves. Read the run itself through
`/api/v1/snapshot` and `/api/v1/performance`.

## Operator observations and history

There is no `operator.db` and no public observation reader any more. The run
keeps its current state in memory, its logs in `bot.log` in the runtime
directory (rotated at midnight, 30 days kept; `events.jsonl` is read when it is
absent), and its capital beside the trades in `trades.db`. Read them from inside
the run through the observation API -- `/api/v1/snapshot` and
`/api/v1/performance` -- and, for the bundled UI, the console routes above
(`/api/v1/console/logs` takes `limit` 1–5,000, a `cursor` and a minimum `level`).

## Risk management lives outside the engine

The engine runs no account-level risk policy: nothing in a run scales an entry
down or closes a position because a drawdown crossed a threshold. When a
deployment needs that, a separate process reads the observation API and acts
through the commands above.

Each order's `sizing_leverage` travels through the coordinator checkpoint and
events, so a late fill keeps the order's original sizing evidence even if the
configured default changes. A checkpoint written by an engine that still had a
live risk service carries `risk_scale` and `risk_scale_eligible` on its orders
and pending events; those two fields are read past, so the run starts again.

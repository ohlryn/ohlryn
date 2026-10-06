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
outcome, not a promise of one. No tick reads the inbox; it is the record of what
was asked and how it was answered. A command that cannot be carried out now is
refused now, with the reason in `error.code`:

- `bot_not_running` — no bot is running behind this API, or it is starting or
  stopping. Nothing is held to be sent later.
- `paused` — the bot is paused, and the command adds exposure (`manual_entry`,
  `manual_add`, `resolve_leverage`). Commands that take risk off are carried out.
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
own update -- pushed or polled -- rather than by a tick.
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
| `start`, `stop` | Resume/pause strategy ticks. Observation, fill reconciliation and manual commands that take risk off keep running. Persisted across restart. Applied by the request that submits it, with or without a running bot; one left `queued` by a busy inbox is applied by a repeat of the request or when a bot next starts. |
| `manual_entry` | `instrument_id`, `side` (`long`/`short`), optional `strategy_id`, `stake_amount`, `leverage`. Omitted stake uses the selected native strategy's `custom_stake_amount`. Must be flat for this strategy. |
| `manual_add` | `instrument_id`, positive `stake_amount`, optional `strategy_id`. Adds in the existing strategy position's direction. |
| `manual_reduce` | `instrument_id`, positive `amount` in base-asset units, optional `strategy_id`. An amount at or above the owned quantity becomes a full close; a remainder below the venue's minimum is decided by decrease admission when the order is sized. |
| `close_position` | `instrument_id`, optional `strategy_id`. Closes only the selected strategy's owned quantity. |
| `cancel_order` | `client_order_id` and/or `venue_order_id`; optional strategy/instrument filters. If both IDs are given, both must identify the same managed order. |
| `cancel_grid_orders` | Optional strategy/instrument filters; only native managed grid orders. |
| `cancel_all_orders` | Optional strategy/instrument filters; only configured strategies' managed orders, including protectors. |
| `close_all_positions` | Optional strategy/instrument filters; close the frozen set of managed strategy positions. |

Manual orders are market orders. `stake_amount` is quote-currency margin, converted
using the current price and the strategy's leverage. An integer `leverage`
override (at least 1) sizes the entry and is applied to the symbol through
durable leverage admission, which admits a change only while the account is
flat; a change whose outcome is `uncertain` is settled with `resolve_leverage`.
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
while a tick is deciding asks no strategy that has not started deciding, and
holds back the exposure-increasing orders the others answer; their decreases —
stop losses, exits — are still sent. Use the safety latch
for an exposure halt without pausing strategy callbacks. A manual cancellation
does not disable the strategy; a subsequent strategy tick can request new orders.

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

## Injecting a live risk policy

`LiveApplication(..., risk_service=service)` accepts the public
`ohlryn.application.live.risk.LiveRiskService` port. The policy receives detached
canonical trades, strategy sizing-capital provenance, account observations and
their observation time. It returns one `LiveRiskDecision` per configured strategy.
Consumer reference policy remains consumer-owned; the runner does not reinterpret
live trades as reference backtest data.

The runner applies `entry_scale` only to ordinary automatic strategy entries,
before exchange quantity precision. Manual entries/adds, automatic adjustments and
grid entries preserve their existing policy scope. Invalid, missing or failed
policy decisions refuse those ordinary entries while reductions remain possible.
No risk policy is installed by default. Existing resting orders are not cancelled
merely because a policy blocks future ordinary entries.

A `should_close` event creates a durable `cb_close` request independently of later
policy availability. The runner cancels pending owned increases, waits for their
terminal fill projection, and closes the resulting owned quantity through the
same protective-order decrease admission. A pending close fences further increases
until resolved, including across restart. Every target identity is written before
transport; lost coordinator ownership after submission becomes `uncertain`, never
an automatic resubmission. A terminal close with residual exposure remains explicit
as `terminal_with_residual`. An operator can inspect canonical state and resolve
that residual with a separate command.

Optional per-order `sizing_leverage`, `risk_scale` and `risk_scale_eligible` travel
through the coordinator checkpoint and events. Late fills retain the order's
original sizing evidence even if configured defaults change. Opening trades retain
`risk_scale`, and `order_risk_scales` preserves each order's scale. Legacy
checkpoints without these fields continue to use their original defaults.

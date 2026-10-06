# Operator commands

Basic credentials are the operator's identity: a server that declares them can
be commanded, and one that declares only a monitor Bearer token stays read-only.
There is no separate opt-in flag, because the existing UI signs in with the same
Basic pair to read -- a switch that had to be on wherever anyone logs in could
only ever be wrong.

The inbox lives in the runtime's own ledger (`trades.db`). There is no second
path to configure, and so none to point at the wrong runtime:

```python
application = LiveApplication(composition, clock=clock, control_enabled=True)
app = create_app(
    "bot",
    Path("/srv/bot-runtime"),
    observations=application.observations,
    market=application.market,
    basic_username=os.environ["WEB_USERNAME"],
    basic_password=os.environ["WEB_PASSWORD"],
    allowed_origins=["http://localhost:5173"],
)
application.attach(YourHttpService(app))
```

The existing order-enable gate and safety latch still apply. Neither command
configuration nor `start` enables orders or rearms a safety halt. Runtime JSON
configuration is unchanged.

The observer needs read access to the runtime and write access only to the control
directory; the runner holds the existing exclusive runtime lock and writes its
canonical order, fill and position state. The command database binds itself to
the canonical runtime path and refuses reuse for another runtime. Keep both paths
stable across process restarts. This local filesystem boundary assumes trusted
processes and directory ownership; filesystem write access to the inbox is itself
an operator capability. Basic credentials require HTTPS or an SSH tunnel when
transport leaves the host.

## HTTP contract

`POST /api/v1/commands` requires valid Basic credentials, `application/json`, and
a request body at most 16 KiB. A browser's `Origin`, when present, must exactly
match an explicitly allowed origin. Originless authenticated CLI requests work.
A valid monitor Bearer gets 403 for POST. Without the control opt-in, these routes
are absent (404).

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

`GET /api/v1/control/status` returns `enabled` and persisted `paused`. There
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
| `manual_reduce` | `instrument_id`, positive `amount` in base-asset units, optional `strategy_id`. At least 99.9% of the owned quantity becomes a full close. |
| `close_position` | `instrument_id`, optional `strategy_id`. Closes only the selected strategy's owned quantity. |
| `cancel_order` | `client_order_id` and/or `venue_order_id`; optional strategy/instrument filters. If both IDs are given, both must identify the same managed order. |
| `cancel_grid_orders` | Optional strategy/instrument filters; only native managed grid orders. |
| `cancel_all_orders` | Optional strategy/instrument filters; only configured strategies' managed orders, including protectors. |
| `close_all_positions` | Optional strategy/instrument filters; close the frozen set of managed strategy positions. |

Manual orders are market orders. `stake_amount` is quote-currency margin, converted
using the current price and configured strategy leverage. A leverage override that
differs from configuration is explicitly rejected: changing a shared account's
leverage is outside this slice. Strategy/instrument selection must resolve to one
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
while a tick is deciding stops that tick from asking any further strategy, and
holds back the exposure-increasing orders already answered; their decreases —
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

Force rebalance and backtest execution are not part of this operator slice.
Leverage changes are an explicit compatibility gap. No production exchange call
is required to validate the contract: tests use offline venues and temporary
runtime/control directories.

Application addon routes can reuse `from ohlryn.server import require_operator` as a FastAPI dependency. `create_app(operator_writes_enabled=True)` explicitly enables this capability without a live command inbox and still requires Basic credentials. Control-directory opt-in also enables it. POST requires JSON; DELETE requires JSON only when it has a body. Browser origins remain exact, and monitor Bearer credentials remain read-only.

## The bundled UI's own routes

`create_app(bot_config=...)` also mounts the routes the dashboard this project
ships reads, under `/api/v1/console`. They are behind the same credentials as
everything else under `/api/v1/`, and a deployment that names no `bot_config`
does not carry them at all.

**These are not a public API.** They are that screen's views: `is_running`,
`position_side` and `unrealized_pnl_pct` state what a dashboard
needs to draw, not what the run is. Nothing in `ohlryn.server.console` is
exported from `ohlryn.server`, whose public surface stays `create_app`,
`SnapshotDTO`, `ServedRuntime` and `require_operator`. No stability is
promised to an outside consumer for these paths, these field names or these
values -- they move when the screen moves. Read the run itself through
`/api/v1/snapshot` and `/api/v1/performance`.

## Operator observations and history

The runner publishes `operator.db` while holding the runtime's exclusive writer
lock. Observers use the public async reader without creating files or opening a
venue connection:

```python
from ohlryn.application.live.operator_observation import OperatorObservationReader

reader = OperatorObservationReader(runtime_directory)
current = await reader.read()
history = await reader.read_history(
    strategy_id="momentum", instrument_id="BTC/USDT:USDT", timeframe="1h",
    since=utc_datetime, limit=0,
)
logs = await reader.read_logs(limit=500, level="ERROR")
costs = await reader.read_costs(limit=200)
```

Every method returns `ObservationValue[dict]`. Missing operator artifacts report
`artifact-not-recorded`; malformed and unsupported artifacts report distinct
reasons. Current reads preserve the last value with unknown freshness when either
the process or its operator publication falls behind three tick intervals.
Missing or corrupt process evidence cannot certify a current snapshot. Historical
queries remain usable independently of a stopped or stale process.

`strategies` contains the actual runtime instance's `charts`, including inherited or
dynamically changed metadata, and whether each instrument holds analysis
(`analyzed`). Only an instrument traded by an override carries its own `charts`,
which then take precedence; analyzed rows are read on request. Rows include only
candles closed at their stated `as_of`; nonfinite or unavailable analysis scalars
become JSON null. Historical `since` is inclusive and `before` exclusive, both UTC
datetimes. `limit=0` reads the complete retained history. A page returns `as_of` and
an oldest-row ISO `next_cursor`; reuse that `as_of` with `before=next_cursor` to keep
same-candle revisions from changing subsequent pages.

Selection records actual ranked candidates, selected sides and currently held
positions. Its `cross_sectional` capability is independent of a dynamic universe.
Selection time is not claimed as completed rebalance time. Stream observations
publish registered, active, pending, failed, expected and missing subscriptions;
failed subscription messages are sanitized. Risk reports disabled until an actual
risk service is installed; observation does not invent a risk policy.

Runtime logs cover Python loggers during the runner lifetime, redact configured
credential values, authorization headers and credential fields, and retain the
latest 50,000 entries. Formatting includes tracebacks. Persistence failures count
as dropped records without printing the original message or stopping the runner.
`cursor=None` returns the latest chronological tail. Explicit decimal-string
cursors read forward; `next_cursor` is a monotonic record identity, not a byte
offset. `truncated` marks retention overtaking a supplied cursor. `level` is a
minimum severity, so ERROR includes CRITICAL. Limits are 1–5,000 for logs and
1–1,000 for costs.

Capital preserves the monitor's persisted `baseline_at` and `baseline_equity`,
account currency and current balances. Strategy sizing capital has a separate
`basis_at` (when the wallet balance it follows was last applied) and
`source=account_wallet_times_weight`; it is not the initial
capital for an arbitrarily longer trade history. Cost entries come from the
canonical trade ledger: commission retains its status, funding is null until
canonical funding reconciliation certifies completeness, and `observed_funding`
retains the recorded amount without claiming complete history. Reconciliation
status and provenance travel with the response. These reads never repair or
import missing financial evidence.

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

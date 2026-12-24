---
title: "Track and recover orders"
section: "Engine behavior"
purpose: "Order IDs and cumulative fills help recover state after a lost response."
---

# Live execution lifecycle

`ohlryn.live.execution` is the canonical single source of truth for a live
order's identity, state, cumulative fill watermark, replay, timeout, and
restart recovery. It composes an `IExchange`; it does not replace the connector
or decide what a strategy should trade.

## Read the run's status in `bot.log`

The live runner writes one status line each minute under the
`ohlryn.live.health` logger.

```text
[...] [INFO] [ohlryn.live.health] [...] status | 0 unresolved | scheduler ok | prices ok (3) | account audit ok
[...] [WARNING] [ohlryn.live.health] [...] stream down | orders
[...] [ERROR] [ohlryn.live.health] [...] status | 2 unresolved | order refused: demo ETH/USDT:USDT BUY 28s x3 | stream down: orders 48s | scheduler ok | prices ok (3) | account audit ok
[...] [INFO] [ohlryn.live.health] [...] recovered | stream down | orders | the stream is connected | WARNING for 56s | 1 unresolved
```

- A new problem is logged at once at its own level. A repeat is logged again
  only when its cause changes or its level rises. Otherwise the minute line
  carries how long it has lasted and how often it was seen.
- The minute line takes the highest unresolved level. It is at least `WARNING`
  while the run is starting or cannot confirm its scheduler, prices or account.
  A deployment's startup check can therefore list a `starting` line among the
  warnings it reports.
- A recovery is logged once, when the evidence for that problem arrives. A
  problem that stopped applying is logged as `closed`, without claiming recovery.
- Prices are judged by when they were received, not by whether they moved, and
  are late after 60 seconds, or 70 for a price the run polls. That includes an
  entry level it watches before holding a position. A closed market is `prices waiting`.
- The status reads what the run already holds in memory. It sends no venue
  request, and its lines are not forwarded to Telegram.

## Inspect local execution traces

The live runner writes `trace.jsonl` beside `bot.log` and the order ledger.
Its background writer closes the file daily or at 16 MiB as
`trace.jsonl.YYYY-MM-DD.NNNN`. A separate thread compresses each closed file to
`.gz` and removes the original after checking that it decompresses unchanged.
Closed files are kept for 30 recorded days within 512 MiB, oldest removed first.
Files closed in the last 48 hours are kept even when that exceeds the limit,
which the status line then reports. Dated files from earlier versions, which
have no sequence number, are neither compressed nor removed.

Use the standard-library script from a repository checkout with one runtime
directory or one JSONL file.

```sh
python3 scripts/query_live_trace.py /path/to/runtime --summary --since 2026-12-19T00:00:00Z
python3 scripts/query_live_trace.py /path/to/runtime --route '/api/v1/commands/{request_id}' --error-type 503
python3 scripts/query_live_trace.py /path/to/runtime --trace-id TRACE_ID
python3 scripts/query_live_trace.py /path/to/runtime --order-key ORDER_KEY
python3 scripts/query_live_trace.py /path/to/runtime --rollups
```

The script reads plain and gzip files together.

The summary groups completed requests by HTTP method and declared route. It
counts statuses 400 and above, uncaught exceptions and cancellations as errors,
and computes P50 and P95 by nearest rank. Time filters use completion time,
including the lower bound and excluding the upper bound.

Use the order key to follow one order across venue responses, durable events
and later protection or reconciliation spans. The query counts repeated
observations of the same durable event once. The connector span records a call
into the venue adapter. Its wire children record HTTP attempts, with separate
wait and retry spans. An acknowledgement reports the venue's reply and the
fill event records the coordinator's application of a fill. Paper orders can
produce acknowledgements and fills without a wire span. Command receipts record
the durable command status alongside the enclosing API's HTTP outcome.

Successful price watches, manual level checks and sweeps that took and waited
less than a second, with no child span or extra attribute, become one row per
minute with their count, total, maximum duration and maximum delay. `--rollups`
prints those rows. A history read postponed before it was sent, because the
request budget was spent, is counted by reason on its account audit instead of
appearing as a failed request. Failures and requests that were sent keep their
own rows.

Rotation, queue pressure and interruptions can leave gaps in the trace. The
order ledger remains the source for durable execution state.

## Public boundary

```python
from ohlryn.live import (
    ExecutionCheckpoint,
    ExecutionPolicy,
    ExecutionRepository,
    EventSink,
    LiveExecutionCoordinator,
    OrderIntent,
)
```

`LiveExecutionCoordinator` exposes commands through `submit()`, `cancel()`,
`on_exchange_update()`, `tick()`, `recover()`, and `reconcile_position()`.
Consumers query immutable snapshots with `get_order()`, `orders()`,
`pending_orders()`, `pending_pairs()`, and `has_pending_order()`.

A stateless adapter may translate consumer queries or commands. It must not mirror state or
own the order lifecycle. The consumer owns account IDs, bot names, credential resolution,
databases, notifications and deployment.

The coordinator applies accepted `OrderIntent` objects without resizing them or deciding
to close positions.

## Instrument identity boundary

The configured instrument id is the application, strategy, ledger, and
coordinator identity. A connector still sends and parses the venue spelling.
One immutable `InstrumentSymbols` registry translates only when an account or
order observation enters the application.

### Canonical instrument naming policy

Ohlryn live configuration uses its own canonical pair policy based on the
[CCXT unified contract naming convention](https://docs.ccxt.com/#/README?id=contract-naming-conventions).
The pair itself states the market; there is no second market-type flag that can
disagree with it.

This is an Ohlryn contract and does not imply a runtime or
configuration dependency on another trading framework. The shipped Binance
USD-M and Bybit linear connectors trade linear perpetuals, so the live policy
accepts only that market identity. Spot, inverse contracts, dated futures, and
options require an explicit connector market-capability contract before this
policy can expand.

| Market identity | Configured canonical form | Example | Live validation |
| --- | --- | --- | --- |
| linear perpetual | `BASE/QUOTE:QUOTE` | `BTC/USDT:USDT` | uppercase alphanumeric currency codes; settlement must equal quote |
| venue transport | exchange spelling | `BTCUSDT` | never valid as a configured canonical id; registered only as a wire alias |
| unmanaged observation | any venue-reported symbol not registered above | `MANUALUSDT` | preserved byte-for-byte; naming validation does not adopt or reject external activity |

Configured ids are validated before connector initialization. Symbol
correlation may remove separators and uppercase legacy aliases, but that key is
not an application identity and never relaxes the configured-id policy.

| Boundary | Connector input | Application output | Unknown symbol |
| --- | --- | --- | --- |
| startup bind | configured ids + `IExchange.clean_symbol()` | canonical ↔ venue registry | not registered |
| REST positions | `ExchangePosition.symbol` such as `DOGEUSDT` | runner reconciliation sees `DOGE/USDT:USDT` | preserved unchanged as unmanaged |
| REST submit ACK / poll / recovery | `ExchangeOrder.symbol` in venue spelling | coordinator snapshot and checkpoint use the configured id | preserved; order ownership still comes from client/order id |
| private order WebSocket | Binance ordinary/algo or every row in a Bybit batch | `StreamedFills` feeds the same coordinator ingress | preserved and never adopted by symbol alone |
| market WebSocket and price cache | venue topic/key such as `dogeusdt@markPrice@1s` | unchanged transport key | unchanged |

The registry is bound before `IExchange.initialize()`. Binance initialization
may make a signed account-limit read, so this ordering is what guarantees that
two configured ids which collapse to one venue symbol are rejected before the
first private account read or write. The registry changes identity labels only:
venue quantity, status, fills, and fees remain authoritative.

### Initialization decision log

| Date | Decision | Reason | Future connector rule |
| --- | --- | --- | --- |
| 2026-08-28 | treat synchronous `IExchange.clean_symbol()` as a pre-session contract and bind once before `initialize()` | enforces collision refusal before Binance can make signed initialization reads, without splitting `IExchange` lifecycle or adding a decorator | a venue whose spelling truly requires initialized metadata needs a separate minimal lifecycle-contract review; Binance and Bybit get no speculative phase abstraction |

| Official contract checked 2026-08-28 | Symbol/batch evidence used by fixtures |
| --- | --- |
| [Binance USD-M User Data Streams](https://developers.binance.info/en/docs/products/derivatives-trading-usds-futures/user-data-streams) and [schemas](https://developers.binance.info/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/ws-streams/~schemas) | `ORDER_TRADE_UPDATE` and `ALGO_UPDATE` carry an order object whose `s` is the venue symbol; new optional fields are ignored safely |
| [Binance USD-M changelog](https://developers.binance.info/en/docs/products/derivatives-trading-usds-futures/change-log) | 2026-08 changes add optional account/algo fields without changing symbol ownership |
| [Bybit Get Position Info](https://bybit-exchange.github.io/docs/v5/position) | each position row carries `symbol`, documented with `BTCUSDT`-style venue spelling |
| [Bybit private Order stream](https://bybit-exchange.github.io/docs/v5/websocket/private/order) | `data` is an array; every order row carries `symbol`, identity, status, and `cumExecQty`; duplicate `Filled` rows during a cancel/fill race are documented and safe |
| [Bybit private Execution stream](https://bybit-exchange.github.io/docs/v5/websocket/private/execution) | one message may contain multiple executions; `execId`, `execQty`, and `seq` remain optional connector evidence rather than application ledger keys |
| [Bybit private Position stream](https://bybit-exchange.github.io/docs/v5/websocket/private/position) and [V5 changelog](https://bybit-exchange.github.io/docs/changelog/v5) | position pushes use an array of symbol-bearing rows; newly added optional fields remain safe to ignore |

## Timers, events and the queue

A live run has no periodic tick. Everything with a moment of its own is a
timer set for exactly that moment, everything without one arrives as an
event, and all of them go through one serial queue (`application/live/schedule.py`).

The queue runs one task at a time and picks the most urgent of what is due
after each: what takes risk off first (a stop the price reached, a safety
halt to converge on, a fill to protect), then what settles an order (a pushed
update, a deadline, an operator's command), then a strategy's decision, then
bookkeeping.

A task that is due waits for at most the one task already
running. Deciding stays concurrent *inside* a task -- strategies whose
candles close together read and decide side by side and submit one at a time
-- only the tasks are serial.

| Moment | Timer or event | What runs |
|---|---|---|
| A strategy's candle closes | timer, a second after the boundary, per strategy, coalesced across strategies due together | the closed candle: the stop refreshed, resize, exit signal, `custom_exit`, entry, ladder, target -- the backtest's order; the management callbacks at the new candle's open |
| `entry_lead_seconds` before a close | timer, per leading strategy | that strategy's entries only, on the candle still forming |
| A decision could not be reached (the closed bar not published yet, a read failed) | timer, 1s doubling to 30s, inside the candle | the same close again |
| A refused entry's wait is over (#391: 1min doubling to 30min) | timer, per instrument | the same close again, which places the retry |
| An order's deadline, a cancellation's confirmation, an unacknowledged submission's look, a buffered update's expiry, the outbox's retry, a retired order's removal | one timer at `coordinator.next_due_at()`, reset after every change the run makes or hears | `coordinator.tick()` |
| A price the venue pushed | event, coalesced, at least 250ms apart; and a timer every 5s regardless -- the watch itself on a venue that pushes none, a safety net under a stream (it reads the cached price and costs no request) | the registered local stops, targets and breakout levels, and the venue-stop quantity the venue has not confirmed, held against the price; no callback |
| An order update the venue pushed | event, in arrival order | applied through the coordinator, then whatever was waiting on it: a deferred decrease, an operator command, the owner strategy's ladder or decrease retry, `after_close_position`, withdrawal of what protected a position that ended |
| An entry or increase fill reached the ledger | event | `protect_position`: the stop and target registered at once |
| A portfolio rebalance fill | event | the portfolio target carried on |
| The order stream came back on a new socket | event | every open order looked up, then a full account reconciliation; exposure-increasing orders are held until it completes |
| The safety latch closed | event, from the automatic trip or the operator API | resting entry orders cancelled |
| An operator command arrived | run now through the queue, in the request | the command |
| `account_audit_interval_seconds` | timer, held past a lead window when routine | the account and the order book read; observation only while the stream is healthy |
| The monitor's cadence (`stream_safety_net_seconds` while the stream is healthy, a minute otherwise) | timer | the screen's balance and quotes, the strategies' sizing capital, the capital history |
| A dynamic universe's `refresh_interval_seconds` | timer, per strategy | the catalog re-read |
| Every 30 seconds | timer | the internal sweep: a heartbeat for the observation API, and a look for any moment above that has no timer -- run then, with a warning and an alert, and counted |

The sweep asks the venue nothing. A healthy run finds nothing on any cadence;
what it finds is a defect in the run's own scheduling, which is why it is a
constant rather than a setting.

**Whether an order that adds exposure may go out** is answered by the order
stream: it goes while the socket is up and is the one the last full
reconciliation covered, and is held from a drop until the reconnection has
been reconciled. A venue without an order stream answers from its last
account audit. Orders that take risk off are never held for this.

**The periodic audit is observation.** While the stream is healthy it reports
a disagreement -- in the log, to the notifier, as reconciliation evidence --
and releases a hold once the two agree; the holds themselves are placed by a
full reconciliation, at startup and after a reconnection. While the stream is
down or absent the audit is the run's picture of the venue again and holds as
before.

Each decision is timed -- when it was scheduled, started, decided and
submitted, per strategy and trigger -- in the log and in the operator
document's `schedule` section, beside the timers the run currently keeps.

## Order identity and state

An `OrderIntent` is one semantic attempt with an explicit `client_order_id`.
The coordinator checkpoints `SUBMITTING` before it calls `create_order()`, so
restart can recover an uncertain submission without inventing another order.
Reusing a managed client ID is an error.

Every intent also carries two independent execution facts. `logical_risk` is
`INCREASE` or `DECREASE` for the position owned by that strategy; `reduce_only`
is only the venue's account-level wire flag. Safety admission, configured
limits, and halt convergence use `logical_risk`.

A primary one-way
`OPEN`/`ADD`/`REDUCE`/`CLOSE` is therefore always an ordinary signed order with
`reduce_only=false`, even when closing one strategy grows the venue's net after
other strategies or manual activity have offset it. Only an explicit
account-level protective order uses `reduce_only=true`.

`logical_risk` is also what tells a short from a sale. A venue declaring
`SHORT_SELLING_SUPPORTED = False` — a cash equity account — has `submit()`
refuse an intent that is `SELL` **and** `INCREASE`, with
`ShortSellingUnsupported`, before the order is registered and before the venue
is called.

Selling what the account holds is `DECREASE` and is untouched, which
is most of what such an account does; reading the side alone would refuse every
exit from a long. The refusal is definitive — nothing was sent and nothing
exists — so an operator command reports it `rejected` with the reason
`short_selling_unsupported`, never as an uncertain submission.

A connector can refuse an order the same way, after it is registered and before
any request leaves the process: a quantity that rounds to nothing at the venue's
step, a minimum the order misses, a missing price. Binance and Bybit raise
`OrderNotSent` for every failure in that stretch, whichever check it was, and
`UnsupportedOperation` says the same for a venue that cannot do what was asked.

`submit()` closes the order `REJECTED` on either, so the decision it served is
free to try again; an operator command reports it `rejected` with the reason
`order_not_sent`. `OrderNotSent` is a `ValueError` as well, which is what these
refusals were before they had a name.

A refused entry does not use up the candle that asked for it. Nothing was
taken, so the signal still stands, and the strategy driver places the entry
again: one minute after the refusal, then two, four and so on, doubling to at
most thirty minutes, for as long as that candle is the one being decided. Once
the next candle closes, the refused signal has been replaced and is not asked
about again.

Each retry has an id of its own, derived from the attempt it
replaces and the number of refusals so far, so no label is sent twice; a
restarted process walks the same chain off the restored order book and places
the next retry on the same schedule rather than at once. The strategy is asked
again at each retry, as a restart would ask it, so the size and the level are
the current ones.

A retry ends when the order it replaces would have: a
breakout that rests until its candle ends still does, however late in the
candle it is placed again. What counts as refused is read off the order's lifecycle,
`ExecutionOrderSnapshot.refused_on_submission`: refused by the call that
submitted it, which a venue refusal, `OrderNotSent` and `UnsupportedOperation`
all are.

A lost request (`AmbiguousOrderSubmission`) is never placed again,
not even after the coordinator closes it as never placed, because it may have
been taken. Exits, stops, adjustments, grid levels and a ranking strategy's
entries keep their own handling. Every retry the venue refuses again is one
more routed refusal toward `runtime.safety.order_command_refusal_threshold`.

The optional strategy
`tag` is preserved through snapshots, checkpoints, events, and projected
trade orders; the public order observation exposes all three fields.

Driver-generated IDs are versioned opaque identities with a 128-bit digest.
Ordinary decisions use the `oh1_` namespace and grid orders use the private
`ohg_` namespace, so grid reconciliation never has to parse variable identity
segments or treat another resting limit as a grid order.

Logical components are
length-framed before hashing, and all resulting IDs are 36 characters using
only letters, numbers, and `_`, which is inside both Binance and Bybit's wire
contracts. Strategy, raw canonical symbol, decision candle, decision kind,
grid/protective level, placement attempt, and the last durable closed round trip
contribute where applicable. That last value separates successive grid cycles
and remains the same after restart.

The driver recomputes legacy colon IDs only as exact restart candidates; it does
not parse new IDs to decide retry or protective ownership. Connectors validate
the typed client ID they actually send before opening the request and reserve
venue identity fields from generic `params`.

Binance sends `clientAlgoId` for
conditional orders and falls back from ordinary lookup to algo lookup by the
owned client ID. A restored legacy order can still be queried or cancelled by
its venue order ID. If only a legacy client ID that the venue no longer accepts
is available, the connector fails locally instead of truncating, aliasing, or
creating a replacement order.

The non-terminal states are `SUBMITTING`, `PENDING`, `PARTIALLY_FILLED`, and
`CANCEL_PENDING`. The terminal states are `FILLED`, `CANCELED`, `EXPIRED`, and
`REJECTED`. A terminal state never changes. A later observation may still
advance its fill watermark during the retired-identity window.

Cumulative filled quantity is a monotonic watermark. REST, WebSocket, and
recovery observations apply only the positive difference above the stored
quantity. Duplicate and out-of-order observations therefore cannot double
count or move the watermark backwards. By default, a market-order partial fill
is deferred until a terminal cumulative observation, preserving migration
parity.

Each applied fill increment is retained, including increments with the same
client order ID. SQLite `orders.fill_index` records its sequence within that
order: reopening and saving the trade updates those same rows, and later fills
append rows. The trade and delivery watermark commit atomically. Confirmed
commission is checked against the venue order quantity once and assigned to
the first fill row, so multiple fills do not duplicate the order's total fee.

Opening an older database adds `fill_index=0` before updating the unique index;
lost historical fills are not inferred. Read-only snapshots support both shapes.
Older writers' two-column upserts cannot write the upgraded index: rolling the
writer back requires restoring its pre-upgrade database backup as well.

Venue protection probes at most four adjacent floats above the holding in order,
accepting only the first normalized lot within representational noise. It does
not grow quantities by a relative percentage, and real fractional remainders
remain floored. The existing account-level stop reduce-only policy is unchanged.

Updates that arrive with only a venue order ID before the REST acknowledgement
are checkpointed for 30 seconds and replayed when identity becomes known, but
only for partial or filled observations while this coordinator owns a pending
order on the same pair. Unowned account-stream events are not absorbed.
Terminal identities remain matchable for 5 minutes. Connector-accepted symbol
aliases collapse onto the same per-pair lock.

`FILL_APPLIED` carries the positive quantity and quote delta, its derived fill
price, side, order role, strategy ID, and cumulative watermarks. When a stream
publishes no cumulative quote, the coordinator derives it from cumulative
quantity and average price.

## Timeout and cancellation

A cancel response is only a transport acknowledgement. `cancel()` enters
`CANCEL_PENDING` before calling the connector and retains pending ownership
until REST or WebSocket confirms a terminal status.

If a process stops after checkpointing `CANCEL_PENDING` but before transport,
or if the connector exhausts its own transport retry, `tick()` -- run by the
run's timer at the coordinator's next due moment -- queries
the order and reissues cancellation when it is still open. This repeats the
same cancel command; it is not a replacement order.

When an order deadline expires, `tick()` reads the same order and requests
cancellation if it is still open. That action never becomes a second semantic
order attempt. If the query returns no observation, the coordinator retains
ownership, emits `RECOVERY_REQUIRED`, and checks again; it neither cancels in
memory nor creates a replacement. Connector-level transport retry is separate.

One shape is closed on the venue's answer instead. A `MARKET` order that does
not rest, that never received a venue order ID or a fill, on a venue that
carries the client order ID, is closed `REJECTED` with a `SUBMISSION_REJECTED`
warning once the venue has kept answering "no such order" for
`ExecutionPolicy.unacknowledged_order_grace` (five minutes) — in every book it
keeps, ordinary and conditional — and the latest position reconciliation for
the instrument, taken at least that grace after the first such answer,
matched the ledger.

A market order cannot sit on a book, so had the venue taken
it, a lookup by that label would find it filled or expired; and a fill nobody
saw moves the account and not the ledger, which the reconciliation reports as a
mismatch. Closing an order that did fill would let the driver send a second
close, which is not reduce-only and opens the opposite position, so with no
matching reconciliation to go on the order is kept and the warning stays.

The grace counts from the first such answer this
process heard, not from the order's age; an order the venue shows even once is
no longer `SUBMITTING` and is never closed this way.
Limit, resting, and conditional orders, and venues that carry no client order
ID, are never closed this way.

Startup recovery and the audit after an order-stream reconnection leave an
order of this shape open when the venue denies it, instead of refusing to run:
refusing would also stop the timer that closes it, so a process restarted
into one would never start again. Every other missing managed order still stops
startup.

The limit is the venue's memory. Binance stops answering for an order after 90
days, and for one that expired unfilled after 3; Bybit's history reads back 7
days by default. An order first asked about after a process was down longer
than that can be denied after it filled; the reconciliation is what keeps it
from being closed.

### Strategy decrease admission

Every primary logical `DECREASE` crosses one in-memory admission boundary keyed
by `(canonical_symbol, strategy_id)`. It reads only the latest strategy-owned
`Trade.current_amount` and subtracts the unfilled remainder of already pending
managed decreases. It never adopts the venue account net, external residual,
manual activity, or another strategy's ownership as quantity to close.

A normal
decrease with no managed protector conflict performs no order lookup and goes
directly to the existing submit transport. Primary decreases remain
`reduce_only=false`, with the one exception below; account-level protectors
remain `reduce_only=true`.

The run's venue also holds a decrease to its minimums. A decrease that would
leave the strategy a remainder below the venue's minimum quantity, or worth
less than its minimum order value with 10% headroom, takes the remainder too;
no ratio is used, so a partial reduce of a large holding stays partial and an
operator `manual_reduce` follows the same rule.

A decrease below the minimum
quantity is not sent at all: it is reported once and the call returns without
an order, because sent it is refused and the driver asks again under a new id
every decision, which a refusal threshold would turn into a bot-wide halt.

One
below only the minimum order value goes `reduce_only=true` when the account
holds at least that much on the side it closes — Binance exempts reduce-only
orders from MIN_NOTIONAL and Bybit exempts closing orders from its minimum
notional value — and is otherwise reported the same way; an operator command
gets `below_venue_minimum`.

These read a price when a minimum order value is
declared and the order has none, and the account position only for the
reduce-only decision. A decrease is then recorded at the quantity the venue
will receive (half of 0.013 at a 0.001 step is 0.006, not 0.0065), so what is
reserved against it matches what was sent.

A venue take-profit applies the same
remainder rule and the same quantity, which its notification marker shares.
The backtest has no venue minimums, so a live run can close a strategy's last
fraction of a lot sooner than its backtest did.

If a signed close conflicts with managed stops or take profits for that strategy and instrument, persist the close intent and request cancellation of all its protectors. **A cancel acknowledgement alone cannot release the close.**

| Protector outcome | Close size after ledger update |
| --- | --- |
| Fully filled | Zero |
| Partially filled then cancelled | Remaining quantity |
| Cancelled unfilled | Entire current holding |

After cumulative fills and terminal status reach the ledger, recompute ownership under the symbol lock and submit at most once. Retry failed fill delivery from the durable outbox without polling terminal orders. The final acknowledgement resumes the close in the same call. An empty outbox adds no network request or checkpoint write.

The private order WebSocket is the immediate path. Duplicate and out-of-order
updates reuse the coordinator's cumulative watermark and the ledger's durable
projection idempotency before admission is revisited.

On restart, or when the
stream has a gap, only managed decrease dependencies named by durable deferred
state receive a bounded `get_order` query; the ordinary no-conflict path gains
no network round trip. An already checkpointed primary client ID wins over
stale deferred state, so recovery never creates a semantic replacement.

## Checkpoint, outbox, and recovery

`ExecutionRepository.save_checkpoint()` must atomically replace one complete
`ExecutionCheckpoint` for a single coordinator writer. The aggregate includes
orders, cumulative watermarks, unmatched updates, and pending events.

An event is checkpointed before `EventSink.emit()` and remains pending until
the call succeeds. A sink failure does not block a durable order command;
recovery or a later lifecycle pass redelivers the event with the same
`event_id`. This is an at-least-once delivery contract and requires sink-side
idempotency. It is not an exactly-once guarantee across the repository and an
external database, notification, or other side effect. Multi-writer fencing is
outside this contract.

The strategy ownership projection is narrower and stronger than general event
delivery. A managed `FILL_APPLIED` commits the changed `Trade` and its
`event_id`/client-order cumulative watermark in one SQLite transaction.

A
duplicate, late update, process restart, or redelivered close event cannot
apply it twice. A projection failure is still sent to the operations sink and
then raised so the coordinator retains it in the durable outbox. Fills without
a managed strategy identity remain external evidence and are never attributed.

### Recorded live slippage

The coordinator resolves a fill's reference from the explicit order price when
present, otherwise from the market decision's `OrderIntent.reference_price`.
It carries that value in `FILL_APPLIED.reference_price` in the checkpoint outbox;
`LedgerFedSink` records it as nullable `Order.reference_price` in the same SQLite
transaction as the fill and its cumulative watermark. Notifications read that
persisted reference, independently of the protection order book.

`Order.slippage` and `Trade.slippage` remain non-negative quote-currency amounts,
not percentages. For a live fill the amount is
`abs(fill_price - reference_price) * newly_owned_quantity * trade.multiplier`.
OPEN initializes the total; ADD, REDUCE and CLOSE add only the newly owned fill's
amount. A capped excess close measures only the quantity owned by that strategy.

The actual fill price already contains this price difference: neither ledger
cash nor net PnL subtracts it a second time. Backtest cost/PnL formulas and legacy checkpoint state digests are unchanged;
model dictionaries and backtest checkpoints omit an unset live reference and
restore it as None when reading older records.

The notification and Console order `slippage_pct` are signed percentages:
`(fill_price / reference_price - 1) * 100 * direction`, where buy is +1 and
sell is -1. Positive means adverse and negative means favorable on either side.

Both directions contribute their absolute magnitude to the existing amount
field. The Console trade percentage is that total divided by the sum of each
fill's reference notional (`reference * quantity * multiplier`), times 100;
it is an absolute magnitude, not a round-trip signed return.

Console trade/order responses retain their numeric `slippage` fields and add
`slippage_availability` and nullable `slippage_pct`; orders also expose
`reference_price`. A trade is `available` only if every recorded fill has
measurement evidence, `partial` if only some do, and `unavailable` otherwise.

The trade percentage is null unless complete. Missing/invalid reference or
required price observations are unmeasured; a valid equal-price fill is measured
zero. The UI shows unavailable or partial totals without inventing a percentage,
and displays the order reference and signed percentage separately.

Older SQLite rows, model dictionaries and pending events missing the new field
remain readable. A writable local store adds a nullable column; read-only legacy
access does not migrate anything.

Legacy zero (or nonzero) without provenance is
never certified as a new live measurement, and older Console responses without
availability are displayed as unavailable. No historical backfill is performed.
New checkpoints containing the added event field require this reader version;
older strict checkpoint readers cannot consume those new events on rollback.

Grid orders use their durable level key as `tag`. A partially filled terminal
level is attributed and retired; a zero-fill terminal level may be re-armed
under one deterministic new wire ID. Pending re-arms and restored checkpoints
prevent a second submission of the same attempt.

Absence from an open-order snapshot is not terminal evidence. `recover()`
applies only observations that explicitly identify an owned order; an absent
order stays owned until a later terminal observation confirms its outcome.

## Position reconciliation

The exchange remains authoritative for the account's actual state. The ledger
is authoritative only for strategy attribution and reports the advisory
residual `Q_external = Q_exchange - ΣQ_strategy - Q_manual`, where `Q_manual`
is what the operator holds as their own under the reserved owner `manual`. A
non-zero residual never
adopts, cancels, replaces, or flattens an external/manual order or position and
never halts decisions or routing by itself.

`reconcile_position()` classifies without mutating a consumer's trade book. It
returns `MATCHED`,
`DEFERRED_RECENT_FILL`, `MISSING`, `DISCOVERED`, `QUANTITY_CHANGED`, or
`SIDE_CHANGED`. A missing position is `DEFERRED_RECENT_FILL` for 30 seconds
after a fill. A caller may supply a venue minimum quantity so dust below that
boundary is treated as absent.

Every non-transient mismatch emits a persisted
`POSITION_RECONCILIATION_REQUIRED` event with `INFO` severity and the
expected/observed direction and quantity. The recent-fill deferral preserves
the legacy `WARNING` visibility. Routing and rendering remain consumer-owned;
the canonical layer does not promote these observations to a new critical
alert policy.

## Venue evidence

The fail-closed cancel and watermark rules match current official venue
contracts: [Binance USD-M New Order](https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api/New-Order),
[Bybit V5 Place Order](https://bybit-exchange.github.io/docs/v5/order/create-order),
[Bybit cancellation](https://bybit-exchange.github.io/docs/v5/order/cancel-order)
is asynchronous, the [Bybit private order stream](https://bybit-exchange.github.io/docs/v5/websocket/private/order)
documents duplicate terminal messages and cumulative execution quantity, and
the [Binance USD-M cancel response](https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api/Cancel-Order)
reports cumulative `executedQty` and client order identity.

Connector setup and parsing remain documented in
[Live exchange access](live-exchange.md).

## Live candles shared by strategies

A run reads each candle series once for all of its strategies. The run builds
one candle cache and every driven strategy subscribes to it, so a series is
keyed by instrument and timeframe rather than by strategy.

- **One read per series.** A read in flight is joined rather than repeated, and
  a read that succeeded for this moment counts for every strategy. Inside an
  entry lead window a series is read for every lead decision; outside it, once
  per candle once the candle before it is held.
- **Failures are not kept.** Every strategy waiting on a read that failed sees
  the failure, and the next request asks the venue again. One strategy giving
  up -- a cancelled or timed-out decision -- does not cancel a read another
  strategy is waiting on.
- **History.** The first read and the retention of a series follow the longest
  history any strategy reading it declared. Each strategy reads the window it
  would have read on its own: the newest candles it declared out of the first
  frame it saw, everything that arrived after them, and no more than its own
  retention. (A first read seeded from the candle store is the exception: on
  its own a strategy would also keep the bars between the store's end and now
  on top of its declared history; sharing, it keeps its declared history.) A
  strategy that starts reading a series later with a longer
  history makes the next read take the whole window again. A strategy whose
  universe drops an instrument releases it; the series, its candles and its
  refresh cursor stay while another strategy reads it.
- **Snapshots.** Each strategy fixes what it reads when its receive step ends --
  after the decision's reads, and again after an instrument's own retry -- so a
  decision never reads one timeframe as it was received and another as a
  different strategy fetched it since.
- **One bound.** At most 8 candle reads are in flight for the whole run, not
  8 per strategy.
- **Who shares.** Strategies share a series only when they read it the same
  way: the same calendar, the same candle store, and the same spelling of each
  timeframe on the wire (`60m` and `1h` are read separately).

Not shared: analysed frames, the moment a strategy's reads are bounded by
(including its entry lead), and the frame a strategy is handed, which is a copy
of read-only candle columns.

## Strategies decide side by side

A candle close asks every strategy whose candle closed at once. Reading
candles and deciding do not wait on another strategy's reads, decision or
orders, so the last strategy in a bot does not decide after every other one
has read, decided and submitted.

Submitting is one strategy at a time, in the order decisions end. The gate an
order passes -- account limits, leverage on the same instrument, the safety
latch, the rejection streak -- reads what the account holds and has already
asked for, so each strategy's orders go through it after the previous
strategy's, and that strategy's fills are protected before the next one's
orders are let in.

A strategy whose decision ends first does not wait for the
slowest one. When an account limit is nearly full, which strategy gets in first
therefore depends on how fast each decided that close, where a backtest walks
strategies in a fixed order.

One strategy failing to decide costs only its own orders. A submission that
breaks -- including submitting the stop for the fills it made (a stop callback
that fails is only logged and left to the next close) -- still fails the round,
and no strategy still waiting for its turn submits on the way down: what broke may be what keeps entries closed, such as a safety
halt that could not be recorded.

A pause that lands while a round is under way asks no strategy that has not
started deciding; what the others answer is still sent, entries excepted.

A portfolio target is the exception to deciding side by side. Its decision
reads the whole account -- the venue's net position against every strategy's
ledger, the balance, the margin every pending order reserves -- so it decides
inside a submission turn, between other strategies' submissions, and submits
in the same turn. In a bot that runs one, the other strategies still decide
side by side, but a strategy that finishes while the portfolio target is
deciding waits for that turn before it submits.

Everything else a strategy reads and writes while deciding is its own: its
positions and round trips in the ledger, its orders in the order book, and its
trade-store records (the store writes one call at a time) are keyed by
strategy, and while strategies are deciding, a strategy's orders reach the
venue only through a submission turn.

Orders sent outside that step do not take
a turn: a stop placed for a fill, a decrease resumed once an order settles,
and an operator's order command, which is carried out inside its request. All
of them go through the same queue as the decision, one task at a time, so none
of them lands while a round is deciding.

## Reading stored files and memory

A live process reads the stored candle files (feather, one file per series) for
its start-up seed and for console range reads. It never reads a whole file to
use a part of it.

A feather file is a list of independently compressed record
batches (about four per file for a 15m series of a few hundred thousand rows):
the seed opens batches from the last one backwards and stops once the newest
`last` bars the calendar opens for are in hand, and a range read opens only the
batches whose open times reach into `[start, end)`. Only the batches read are
normalized, and no file-sized frame is kept between reads. Both paths then call
`pyarrow.default_memory_pool().release_unused()` so the Arrow pool gives back
what the decompression borrowed. Parquet (equity) files and backtest loading are
unchanged. The batch readers do not validate the batches they never read; they
check that those are older than the bars kept, and read the file whole when
they are not.

The reason is measured. Reading and normalizing a whole 15m file to keep its end
left Arrow's mimalloc pool holding the decompressed size, which it does not
return by itself, so a bot's RSS grew by hundreds of MB shortly after start and
stayed there. Anonymous RSS on one host, 11 copies of 15m files, `last=1000`,
three runs each (about 61 MB before any read):

| Step | Whole-file read | Batch read + release |
| --- | --- | --- |
| After the seed, once per series | 220-229 MB | 116 MB |
| After the seed, twice | 268-294 MB | 77-99 MB |
| After 33 console range pages | 332-352 MB | 132-163 MB |

The seed took 0.04 s per series before and 0.05-0.06 s after. A range page
re-reads its batches instead of a cached whole-file frame: 0.014 s before,
0.065 s after.

To investigate a live process's memory, set `OHLRYN_MEMORY_DIAGNOSTICS=1` (see
`ohlryn.application.live.memory_diagnostics`) and compare RSS with the
`tracemalloc` traced total in its reports. Growth in RSS that the traced total
does not show is outside Python's allocator -- an Arrow or C-library pool -- and
is not a leak a Python object count will find.

## Live trade notifications

The standalone application's built-in Telegram provider stores notification targets and
progress in `telegram-receipts.sqlite3`, independently of execution outbox delivery.
A fill is projected to the position ledger and durably queued for notification before
execution delivery returns. Waiting for protection or commission never holds subsequent
fills or protective execution.

Fill messages use compact lines for strategy name/ID and trade ID, execution,
exit PnL, protection, costs, and reason/time, without section headings or blank
separators. Entry margin/leverage and costs share their respective lines; adds
and reductions retain the remaining quantity. Protection and commission are collected for
up to ten seconds from the first venue fill event.

Additional fills, polling, and restart
do not extend that deadline. A batch preserves quantity, average execution price, and
its first-to-last event timestamps in KST to the second. The projection polls every
0.5 seconds. Individual notification passes read open trades and trades with a
waiting notification from the ledger, and never holds fill delivery while it does.

Protection order facts come from the
execution coordinator's in-memory book; until that book is recovered at startup,
protection remains unconfirmed.
A caller that uses `TelegramNotifier` outside the live runner binds the book itself with
`notifier.observe_orders(coordinator.orders)` after recovery.

Unbound, venue protection and
post-exit cleanup stay unconfirmed in every message (bot-local protection needs no book).
Slippage instead uses the reference already recorded with the fill. Notifications still requiring those venue facts stay queued,
and their trades are re-read on every pass.

Local protection requires a persisted successful strategy callback. Venue protection
requires matching ownership, price and remaining quantity, an active order, and an
independent venue observation. A create ACK alone never grants `거래소 ✓`. Unused TP
is omitted; partial TP describes the active request's actual fraction. SL/TP executions
appear as partial/full exit reasons rather than protection-change messages.

Commission is confirmed only after execution history covers the owned fill quantity.
Empty/incomplete history is retried by the existing cost worker. Confirmed zero differs
from unknown; split notifications label an order's cumulative commission explicitly.
Full exits report whole-trade commission and observed funding, leaving absent funding
unknown.

A cash account (`MARGIN_SUPPORTED = False`) pays no funding, so the cost
worker settles its funding ledger as empty without asking the venue, and its
messages carry no funding line. Existing `trade.pnl`, `pnl_pct`, and exit-icon calculations remain unchanged.
Slippage compares average execution to the retained order reference price, with adverse
execution positive for both buys and sells; no reference means unmeasured.

Protection failures are announced without waiting for cost. Delayed confirmations and
recoveries use small follow-up messages. Protection-only initial settings and breakeven
moves are immediate; continuous changes use a fixed 60-second window from the first
change. Trade-related protection changes stay in the trade message. Pending fills,
change windows, and failure/recovery state survive restart.

### Portfolio result notifications

New built-in portfolio transactions send one normal rebalance result instead of
per-order fills, initial protection changes and individual commission follow-ups.
There are no normal start/ACK/partial-fill/progress alerts. A diagnosed failure
sends one grouped result per distinct reason; recovery of the same target may
send its completion result. No-order/no-change completion is silent.

Attribution is the durable `portfolio.order:{client_order_id}` link to target and
phase, written before transport. Strategy ID, time proximity or a tag alone never
suppresses independent stops, take-profits or manual exits. Migrated historical
v1 cycles retain individual notification policy and are not retroactively summarized.

Protection failure/recovery and venue/ledger mismatch warnings stay immediate.
Urgent protection projection runs before summary price enrichment; a slow price
read has a bounded 250ms enrichment window and leaves valuation unknown.

A normal result waits at most ten seconds after final reconciliation for fees and
protection. It shows this rebalance's unique close/reduce price PnL, confirmed
commission for its close/reduce/open/add identities, and their difference only
when all fees are known.

Prior realized reductions, entry fees outside the target
and funding are excluded; trade-life PnL and averaged per-trade percentages are
not portfolio period returns. Kept positions' unrealized PnL is separate, using
current read-only marks; unavailable marks are unknown, never zero or an old mark.

Composition and protection describe actual holdings when the result is dispatched.
If a stop changes holdings during the ten-second wait, the message separates the
completed target check from the subsequent composition change.

Unequal target
margin weights use allocated strategy capital and the captured common scale;
dust or changed composition is not labeled as an exact target weight match.
The built-in runner binds current prices automatically. Standalone notifier callers
can bind `observe_portfolio_prices(market.get_current_price)`; absent binding leaves
current unrealized valuation unknown.

The built-in runner also binds the venue's settlement currency and whether it is
a cash account, `observe_venue(market.balance_currency, cash_account=...)`.
Amounts are counted in that currency, which is right even where a symbol carries
no quote currency (a KIS `AAPL`).

On a cash account an entry reports its cost
rather than a margin and a leverage, an exit names no funding, and a portfolio
summary has no short line and weighs by target cost. Unbound, the currency is
read off the symbol and margin wording is kept.

Once every fee in a completed or permanently halted rebalance is confirmed,
at most one aggregate follow-up reports the latest realized PnL, commission and
after-fee amount. An ACK-only interrupted order keeps financial tracking open;
no currently filled rows does not establish a final zero fee while it is live.

Terminal status/quantity is recorded in a separate journal table before execution
outbox acknowledgement, so a worker crash, stale result-state write, terminal
snapshot retirement or restart cannot erase that evidence. Known amounts that
change after a late terminal fill are detected even without an intermediate poll
of the invalidated commission job.

Temporary failure with remaining execution does not spend that final follow-up.
Result payload, result-state receipt and target/kind dispatch claim commit together
in `telegram-receipts.sqlite3`; failure then completion is a permitted distinct
result. Restart does not replay claimed summaries or historical completed trades.

Dispatch receipts claim a local enqueue attempt **before** enqueueing; they prove
neither Telegram delivery nor exactly-once sending. A crash between claim and enqueue,
or transport retry exhaustion, can lose a message. Actual rendering and delivery need
separate post-deployment acceptance. Shutdown before the deadline preserves pending
notifications for the next start instead of forcing an early message.

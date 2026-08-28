# Live execution lifecycle

`ohlryn.live.execution` is the canonical single source of truth for a live
order's identity, state, cumulative fill watermark, replay, timeout, and
restart recovery. It composes an `IExchange`; it does not replace the connector
or decide what a strategy should trade.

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
`pending_orders()`, `pending_pairs()`, and `has_pending_order()`. The existing
`ohlryn.strategy.RiskManager` protocol is consumed through
`get_entry_scale()` and `should_close_positions()`.

A stateless query or command adapter may translate a consumer API onto these
methods. It must not mirror state or become a second lifecycle owner. Ohlryn
does not know a consumer account ID, bot name, credential resolver, database,
notification vendor, or deployment environment.

The concrete risk service and its thresholds remain at the composition
boundary. The coordinator delegates the two engine questions; it does not
define a second risk implementation or silently resize an accepted
`OrderIntent`.

## Order identity and state

An `OrderIntent` is one semantic attempt with an explicit `client_order_id`.
The coordinator checkpoints `SUBMITTING` before it calls `create_order()`, so
restart can recover an uncertain submission without inventing another order.
Reusing a managed client ID is an error.

Driver-generated IDs are versioned opaque identities with a 128-bit digest.
Ordinary decisions use the `oh1_` namespace and grid orders use the private
`ohg_` namespace, so grid reconciliation never has to parse variable identity
segments or treat another resting limit as a grid order. Logical components are
length-framed before hashing, and all resulting IDs are 36 characters using
only letters, numbers, and `_`, which is inside both Binance and Bybit's wire
contracts. Strategy, raw canonical symbol, decision candle, decision kind,
grid/protective level, placement attempt, and the last durable closed round trip
contribute where applicable. That last value separates successive grid cycles
and remains the same after restart.

The driver recomputes legacy colon IDs only as exact restart candidates; it does
not parse new IDs to decide retry or protective ownership. Connectors validate
the typed client ID they actually send before opening the request and reserve
venue identity fields from generic `params`. Binance sends `clientAlgoId` for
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
or if the connector exhausts its own transport retry, a later `tick()` queries
the order and reissues cancellation when it is still open. This repeats the
same cancel command; it is not a replacement order.

When an order deadline expires, `tick()` reads the same order and requests
cancellation if it is still open. That action never becomes a second semantic
order attempt. If the query returns no observation, the coordinator retains
ownership, emits `RECOVERY_REQUIRED`, and checks again; it neither cancels in
memory nor creates a replacement. Connector-level transport retry is separate.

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

Absence from an open-order snapshot is not terminal evidence. `recover()`
applies only observations that explicitly identify an owned order; an absent
order stays owned until a later terminal observation confirms its outcome.

## Position reconciliation

`reconcile_position()` classifies without mutating a consumer's trade book. It
returns `MATCHED`,
`DEFERRED_RECENT_FILL`, `MISSING`, `DISCOVERED`, `QUANTITY_CHANGED`, or
`SIDE_CHANGED`. A missing position is `DEFERRED_RECENT_FILL` for 30 seconds
after a fill. A caller may supply a venue minimum quantity so dust below that
boundary is treated as absent. Every non-transient mismatch emits a persisted
`POSITION_RECONCILIATION_REQUIRED` event with `INFO` severity and the
expected/observed direction and quantity. The recent-fill deferral preserves
the legacy `WARNING` visibility. Routing and rendering remain consumer-owned;
the canonical layer does not promote these observations to a new critical
alert policy.

## Venue evidence

The fail-closed cancel and watermark rules match current official venue
contracts: [Bybit cancellation](https://bybit-exchange.github.io/docs/v5/order/cancel-order)
is asynchronous, the [Bybit private order stream](https://bybit-exchange.github.io/docs/v5/websocket/private/order)
documents duplicate terminal messages and cumulative execution quantity, and
the [Binance USD-M cancel response](https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api/Cancel-Order)
reports cumulative `executedQty` and client order identity.

Connector setup and parsing remain documented in
[Live exchange access](live-exchange.md).

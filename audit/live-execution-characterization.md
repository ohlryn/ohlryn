# Live execution characterization

Characterized on 2026-08-21 from the read-only `vector-backtester` checkout at
`afb87e5a8c7b7eb8af6df9560ef2476fa402858c`.

## Codebase fit

The canonical lifecycle belongs in `ohlryn.live.execution` as a deep module
over `IExchange`. The connector owns authenticated transport and parsing. The
coordinator owns order identity, status, the cumulative fill watermark,
timeouts, replay, recovery, and public query/command semantics. A consumer owns
strategy composition, account selection, persistence technology, notifications,
and deployment.

The backtest `PositionManager` is not reused: it owns modeled accounting, while
live execution reconciles venue observations. A compatibility adapter may call
the coordinator but must not mirror lifecycle state.

## Legacy behavior retained by default

| Behavior | Characterized value | Canonical rule |
| --- | --- | --- |
| Unmatched order update buffer | 30 seconds, fill update on an owned pending pair only | Preserve and checkpoint |
| Retired order identity | 5 minutes | Preserve for late fill matching |
| Recent-fill position grace | 30 seconds | Return `DEFERRED_RECENT_FILL` |
| Market partial fill | Deferred | Apply terminal cumulative fill |
| Pair serialization | Per symbol | One lock owns each pair transition |
| Fill accounting | Cumulative venue quantity | Apply only a positive delta |
| Recent-fill visibility | Warning log | `WARNING` reconciliation event |
| Missing/flip visibility | Info log | `INFO` reconciliation event |

Transport retry is connector-owned. After connector retry is exhausted, the
lifecycle may reissue cancellation of the same known order after confirming it
is still open. A timeout never creates a replacement order.

## Reproduced recovery gap

The legacy startup path selected locally pending orders that were absent from
an open-order snapshot, queried only a filled-order endpoint, and then removed
every candidate. Therefore absence could silently retire an order without a
terminal observation.

The canonical regression is
`test_recovery_does_not_treat_absence_from_open_snapshot_as_terminal`: an empty
snapshot retains ownership and the pending query result. Only an explicit
terminal venue observation can close the order.

## Persistence guarantee

`ExecutionRepository.save_checkpoint()` atomically replaces one complete
`ExecutionCheckpoint` for one writer. The checkpoint contains order state,
watermarks, replay buffers, and an outbox. An event stays in the outbox until
its sink call succeeds and keeps a stable event ID across recovery.

This provides at-least-once event delivery. It is not an exactly-once guarantee
across the repository and a consumer database, notification system, or other
side effect. Consumers must deduplicate by `event_id`; multi-writer fencing and
cross-system transactions remain outside this contract.

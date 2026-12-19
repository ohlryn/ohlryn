---
title: "Trading costs and verification"
section: "Live operations"
purpose: "Compare fees and funding against the exchange ledger and check what a verified run covers."
---

# Trading costs and verification

## Reconcile costs with the exchange

The runtime SQLite file now keeps an idempotent `cost_ledger`, durable
commission jobs and funding cursor/status. A terminal managed fill and its
commission intent commit together; the order and strategy paths never wait for
the later REST lookup. Stream fees are provisional comparison evidence.

Only
the exchange execution/income ledger rebuilds `Trade.fees`, `funding_fee` and
per-order fees, including a confirmed zero commission.
Commission in a non-settlement asset remains durable evidence but is reported
unavailable instead of being added to a scalar in another unit.

Commission is attributed only when the venue order id belongs to an Ohlryn
order in this runtime. Funding is collected account-wide once per window and
is projected only when exactly one Ohlryn trade contains the settlement and
durable account snapshots bracket it with zero external residual.

Everything
else, including snapshots more than five minutes from settlement, remains
`unmatched` or `orphan`; no proportional or modeled allocation is
made. A runtime directory remains bound to one account by deployment policy,
so do not reuse its database for another account.

Orders and account recovery take priority. Commission requests use bounded concurrency, timeouts and jittered exponential retries. Funding runs once per interval across the account, falling back to per-pair calls only when required. Rate limits defer it for at least 15 minutes.

Check `pending`, `failed`, `unavailable`, `unmatched`, `orphan` and `last_success_at` in `evidence.costs`. `actual_fee` requires every known owned order to succeed. Pending, failed or unavailable history leaves it unknown with a reason.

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

## What verification covers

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
  [configured failure thresholds](live-configuration.md) can trip safety-control.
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

---
title: "Observe a live canary"
section: "Live operations"
purpose: "Collect evidence with order placement disabled."
---

# Observing a mainnet canary

This runbook establishes the evidence surface needed to review a live canary.
It does **not** authorize production access or orders. Account provisioning,
credentials, venue endpoints, order enablement, safety-control initialization,
actual circuit breaker thresholds and rollback control are separate operational
decisions.

Read [Trading live](live-trading.md) first. Keep `runtime.orders` disabled
through the read-only stages below.

## Install and bind one known runtime

Install the deployment runtime:

```bash
uv sync --extra deploy
```

Start the live process with the approved config in one terminal. The normal
offline form is:

```bash
ohlryn live run --config bot.jsonc
```

The observation API is hosted **by the run**, not beside it. `create_app`
requires the run's own observation and market sources, so the only process that
can serve for a runtime is the process executing it. There is no second command
to start and nothing to point at a directory: `ohlryn live run` serves it with
the `--serve-*` options (see [Monitor and receive notifications](monitoring-and-notifications.md)),
and an application that embeds the engine builds the app and attaches it to the
run:

```python
from ohlryn.application.live.runner import LiveApplication
from ohlryn.server import create_app

application = LiveApplication(composition, clock=clock)
app = create_app(
    "canary",
    runtime_directory,
    observations=application.observations,
    market=application.market,
)
application.attach(YourHttpService(app, host="127.0.0.1", port=8000))
```

`runtime_id` remains server-owned snapshot identity. The path is fixed when the
app is assembled, one runtime per app, and HTTP requests cannot supply a
path. Serving from inside the run is what lets every section answer
during a decision: there is no artifact between the run and the reader to be caught
half-written. The endpoint never repairs the directory, writes a runtime
artifact or enters the trading import path.

A loopback bind may run without authentication for local development. Anything
else needs an access token or the Basic pair below; these observation
credentials are separate from exchange credentials, and none of this is a
substitute for TLS. Public exposure and a TLS-terminating private proxy are
deployment work outside this runbook.


### Existing username/password clients

Basic authentication is optional and explicitly configured. No default username
or password is supplied, and existing `WEB_USERNAME`/`WEB_PASSWORD` variables
are read only if the host passes them:

```python
app = create_app(
    "canary",
    runtime_directory,
    observations=application.observations,
    market=application.market,
    basic_username=os.environ["WEB_USERNAME"],
    basic_password=os.environ["WEB_PASSWORD"],
    allowed_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
)
```

`basic_username` and `basic_password` are required together. Username cannot contain a colon; neither credential may be empty or
contain control characters. UTF-8 credentials and colons in passwords are
supported. Comparisons use fixed-size digests for both fields, and failures
return a generic 401 challenge without echoing credentials.

Basic and the existing Bearer token can coexist for HTTP reads. Origins are
exact: `localhost` and `127.0.0.1`, and different ports, require separate
allowlist entries.

Authentication does not enable trading controls: the server still offers only
observation endpoints. Use TLS or an encrypted local tunnel to protect Basic
credentials in transit. References checked 2026-09-13:
[RFC 7617](https://www.rfc-editor.org/rfc/rfc7617) and
[FastAPI HTTP Basic Auth](https://fastapi.tiangolo.com/advanced/security/http-basic-auth/).

## Read the v1 contract

Fetch a complete snapshot:

```bash
curl --fail --silent \
  http://127.0.0.1:8000/api/v1/snapshot
```

Poll it to follow the run: `revision` changes whenever any section does, so an
unchanged revision means nothing to re-read. There is no push endpoint.

The API exposes only its startup-registered runtime id, public safety state and
incident, process lifecycle, coordinator-owned orders, strategy trades and
positions, and summarized evidence. It does not expose filesystem paths,
credentials, account ids, raw
venue payloads or private strategy/config fields. See the validated
[example v1 snapshot](../examples/live-observation-v1.json). `safety` is a
direct effective projection with its own `artifact_status`; it remains
`entry-halted` when the safety artifact is missing or invalid. The process
value's `order_mode` is `disabled`, `paper` or `enabled`; `orders_enabled` is
true for both of the last two, so read `order_mode` before treating a fill as
the account's. The process, orders, strategies and evidence sections carry
`availability`, `reason` and `value`:

| State | Operator meaning |
|---|---|
| `available` | The named artifact supports this value. An empty list is known empty. |
| `unknown` | Do not infer empty or healthy. The runtime may be updating, stale, or may never have recorded that artifact. |
| `unavailable` | The runtime or artifact cannot be read safely or is corrupt. |

Reasons are stable v1 strings: `observation-not-recorded`,
`artifact-not-recorded`, `artifact-corrupt`,
`execution-not-opened`, `runtime-stale`, `actual-fee-not-recorded`,
`account-observation-failed`, `account-ledger-unsupported`,
`account-baseline-unavailable`, `market-observation-failed`,
`cost-reconcile-pending`, `cost-reconcile-failed` and
`cost-history-unavailable`. A running process becomes `runtime-stale` after
three heartbeat intervals -- the run's thirty-second internal sweep -- without
a heartbeat. A stale process value is
returned for diagnosis, but its availability is still `unknown`.

`actual_fee` is available only when every known owned order has completed its
venue-ledger reconcile. Inspect `evidence.costs` for pending, failed,
unavailable, unmatched, orphan and last-success state. A venue-confirmed zero
is available zero; missing or failed evidence is never replaced by a configured
simulation fee.

## Canary stages

Each stage requires a clean review of the previous stage's evidence. An
unavailable, unknown, stale or updating value at the decision point is a stop,
not a pass.

1. **P0 — offline rehearsal.** Run `live doctor` and the offline example with
   the observation server attached, against a disposable runtime. Confirm
   absent, missing and empty states remain distinguishable.
2. **P1 — authenticated read-only shadow.** Only after separate authorization
   for the account and endpoint, use the approved account and the smallest
   approved instrument set. The account need not be exclusive to Ohlryn. Keep
   `runtime.orders` disabled. Compare process, order, position and
   reconciliation evidence with the venue's own read-only view.
3. **P2 — one production order per observation window. BLOCKED.** Do not enter
   this stage until safety-control is deployed, its runtime is deliberately
   initialized, actual automatic circuit breaker thresholds are selected (or
   explicitly left disabled), and an operator approves production order access.
   Begin with one instrument and one order in a review window; increase neither
   size nor frequency while evidence is open.
4. **P3 — frequency increase. BLOCKED.** Raise frequency only after multiple
   complete review windows have no stop condition and the venue fee ledger is
   captured separately. Each increase is a new operator decision, not a
   consequence of this API reporting healthy values.

This repository's `live.safety_limits` remains an economic notional/open-position
cap, not the runtime circuit breaker. The separate persisted safety-control
still does not authorize P2 or P3 by itself.

## Advisory collision evidence

Non-empty reconciliation evidence and an increased unmanaged-order count mean
that the shared account changed outside Ohlryn. Review and retain them, but do
not stop the process, close the order gate, or block a strategy decision for that
reason alone. The venue is authoritative for actual account state; the
strategy ledger remains authoritative only for attribution of Ohlryn-owned
fills. Do not adopt an external quantity into a strategy, overwrite the venue
with the ledger, or cancel, replace or flatten an external order.

This allowance is not permission to enable or increase orders. Verified-run,
explicit order enablement, credentials and account binding, margin/leverage,
`max_notional`, `max_open_positions`, connector failures and every stage gate
below remain independent.

## Stop conditions

Stop the canary review and do not enable or increase orders when any of these
is true:

- any decision-relevant section is `unknown` or `unavailable`, including
  `runtime-stale` or corrupt artifacts;
- safety is not `running`, is not exposure-allowed, or names an incident that
  has not been reviewed;
- a revision regresses;
- refusal or limit-breach counts increase;
- actual fees are not independently available from the venue ledger;
- cost reconciliation has pending, failed, unavailable, unmatched or orphan
  evidence that is relevant to the review window;
- the account, instrument, size, endpoint or config fingerprint differs from
  the approved review record.

The observation routes are read-only. Acting on a stop condition -- pausing,
cancelling, closing -- goes through the operator commands the same server
carries when it declares Basic credentials (see
[Operator commands](operator-controls.md)), under the separately approved
operational control. A collision advisory is not itself such a condition.

## Evidence to retain

For every review window, retain:

- the first full snapshot and every accepted revision/delta;
- process logs and the relevant ledger, checkpoint and event-log revisions,
  including the safety latch state they carried;
- the approved config and strategy component fingerprints;
- the venue's read-only order, position and actual-fee ledger comparison;
- start/end times, reviewer, stop-condition result and the next explicit gate.

Redact credentials, account ids, absolute paths and raw venue payloads before
sharing evidence. A zero counter is evidence only when its containing section
is `available`; missing evidence is never zero.

For explicitly opted-in trading controls, see [Operator commands](operator-controls.md).

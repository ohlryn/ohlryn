# Observing a mainnet canary

This runbook establishes the evidence surface needed to review a live canary.
It does **not** authorize production access or orders. Account provisioning,
credentials, venue endpoints, order enablement, safety-control initialization,
actual circuit breaker thresholds and rollback control are separate operational
decisions.

Read [Trading live](live-trading.md) first. Keep `runtime.orders` disabled
through the read-only stages below.

## Install and bind one known runtime

Install the live and server extras:

```bash
uv sync --extra live --extra server
```

Start the live process with the approved config in one terminal. The normal
offline form is:

```bash
ohlryn live run --config bot.jsonc
```

In another terminal, start one observation server for that bot runtime. Its URL
identifies the bot endpoint; `runtime_id` remains server-owned snapshot identity.
The path is accepted only at server startup, exactly one runtime per server
process, and HTTP or WebSocket requests cannot supply a path.

```bash
python -m ohlryn.server \
  --runtime canary=/absolute/path/to/runtime \
  --host 127.0.0.1 \
  --port 8000
```

The server is a disposable reader. It never repairs the directory, writes a
runtime artifact or enters the trading import path. Stopping it does not stop
the bot. The default loopback bind may run without authentication for local
development. A non-loopback bind requires either `--auth-token-env NAME` or the
explicit Basic environment pair below. All named variables must be set and
nonempty; invalid or partial authentication configuration refuses startup even
when another authentication method is valid. These observation credentials are
separate from exchange credentials. It is
not a substitute for TLS; public exposure and a TLS-terminating private proxy are
deployment work outside this runbook.


### Existing username/password clients

Basic authentication is optional and explicitly configured. No default username
or password is supplied, and existing `WEB_USERNAME`/`WEB_PASSWORD` variables are
not read unless named by these options:

```bash
python -m ohlryn.server \
  --runtime canary=/absolute/path/to/runtime \
  --auth-username-env WEB_USERNAME \
  --auth-password-env WEB_PASSWORD \
  --allow-origin http://localhost:5173 \
  --allow-origin http://127.0.0.1:5173
```

Only environment variable names belong in command arguments. Programmatic hosts
can pass `basic_username` and `basic_password` to `create_app`; both are required
together. Username cannot contain a colon; neither credential may be empty or
contain control characters. UTF-8 credentials and colons in passwords are
supported. Comparisons use fixed-size digests for both fields, and failures
return a generic 401 challenge without echoing credentials.

Basic and the existing Bearer token can coexist for HTTP reads. Bearer WebSocket
subprotocol authentication remains unchanged. A non-browser WebSocket client can
also send a Basic `Authorization` header; a browser client that cannot set that
header should use Bearer WebSocket authentication or Basic HTTP polling. Enabling
Basic also protects the WebSocket endpoint. Origins are exact: `localhost` and
`127.0.0.1`, and different ports, require separate allowlist entries.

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

Subscribe at `ws://127.0.0.1:8000/api/v1/ws`. The first message
has `type: "snapshot"`. Later messages have `type: "delta"`, name both the
previous and new revision, and contain only changed top-level sections. No
message is sent while a revision is unchanged.

The API exposes only its startup-registered runtime id, public safety state and
incident, process lifecycle, coordinator-owned orders, strategy trades and
positions, and summarized evidence. It does not expose filesystem paths,
credentials, account ids, raw
venue payloads or private strategy/config fields. See the validated
[example v1 snapshot](../examples/live-observation-v1.json). `safety` is a
direct effective projection with its own `artifact_status`; it remains
`entry-halted` when the safety artifact is missing or invalid. The process,
orders, strategies and evidence sections carry `availability`, `reason` and
`value`:

| State | Operator meaning |
|---|---|
| `available` | The named artifact supports this value. An empty list is known empty. |
| `unknown` | Do not infer empty or healthy. The runtime may be updating, stale, or may never have recorded that artifact. |
| `unavailable` | The runtime or artifact cannot be read safely, is corrupt, or uses an unsupported version. |

Reasons are stable v1 strings: `runtime-missing`,
`observation-not-recorded`, `artifact-not-recorded`, `artifact-corrupt`,
`artifact-unsupported`, `runtime-updating`, `runtime-stale` and
`actual-fee-not-recorded`, `cost-reconcile-pending`, `cost-reconcile-failed`
and `cost-history-unavailable`. A running process becomes `runtime-stale` after
three stated tick intervals without a completed tick. A stale process value is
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

1. **P0 — offline rehearsal.** Run `live doctor`, the offline example and the
   server against a disposable runtime. Confirm absent, missing and empty
   states remain distinguishable and that stopping the server does not affect
   the run.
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
not stop the process, close the order gate, or block a strategy tick for that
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
  `runtime-stale`, `runtime-updating`, corrupt or unsupported artifacts;
- safety is not `running`, is not exposure-allowed, or names an incident that
  has not been reviewed;
- a revision regresses, a delta's `from_revision` does not match the last
  accepted revision, or the WebSocket disconnects without a fresh REST
  snapshot restoring continuity;
- refusal or limit-breach counts increase;
- actual fees are not independently available from the venue ledger;
- cost reconciliation has pending, failed, unavailable, unmatched or orphan
  evidence that is relevant to the review window;
- the account, instrument, size, endpoint or config fingerprint differs from
  the approved review record.

The API is observational. It cannot cancel an order, stop the bot or flatten a
position. Use the separately approved operational control, not this server, to
act on a stop condition. A collision advisory is not itself such a condition.

## Evidence to retain

For every review window, retain:

- the first full snapshot and every accepted revision/delta;
- process logs and the relevant `safety.json`, `observation.json`, checkpoint,
  trade store and event-log revisions;
- the approved config and strategy component fingerprints;
- the venue's read-only order, position and actual-fee ledger comparison;
- start/end times, reviewer, stop-condition result and the next explicit gate.

Redact credentials, account ids, absolute paths and raw venue payloads before
sharing evidence. A zero counter is evidence only when its containing section
is `available`; missing evidence is never zero.

For explicitly opted-in trading controls, see [Operator commands](operator-controls.md).

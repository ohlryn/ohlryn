# Slices 0.8b and 0.8c: what became of what they carried

Both slices were verified and their receipts stand. `receipt_sha` and
`receipt_evidence_routes` are history and are unchanged. This records what
happened to the surfaces they owned, so `current_evidence_routes` point at
things that exist rather than at files that were removed.

## 0.8b — replaced

The authoring contract this slice carried shipped in a different shape: one bot
document both execution modes read, instead of a shared strategy config plus an
account profile plus a generated release lock.

| What the receipt cited | What carries it now |
|---|---|
| `shared-strategy-config.schema.json` | `ohlryn/schemas/live/v1/bot-config.schema.json` |
| `live-account-profile.schema.json` | the same document's `account` and `venue.credentials` blocks |
| `release-lock.schema.json` | `ohlryn/application/live/verified.py`, `fingerprints.py` |
| `tests/test_shared_config_contract.py` | `tests/test_live_config_contract.py`, `tests/test_release_fingerprints.py` |

No check was given up. The lock's projection preflight recomputed five resolved
component fingerprints and compared the aggregate; `verified.py` recomputes the
same five and compares the same aggregate. The difference is when: the lock
froze the answer into a generated artifact, and a live run now asks the question
directly against the run that verified it. What the lock additionally described
-- an engine build receipt and a verification receipt carrying a `verified`
verdict -- was never implemented, and `verified.py` still says so in
`DEFERRED_CHECKS`.

## 0.8c — withdrawn

Deployment targets, plans and receipts are no longer a contract this package
intends to carry. Nothing replaces them: no runtime, no schema, no oracle.

They could not be kept apart from 0.8b, which is why the two are recorded
together. The deployment contract was layered directly on what 0.8b carried:
`deployment-receipt.schema.json` required `planned_release_lock_fingerprint` and
`active_release_lock_fingerprint`, `deployment-plan.schema.json` carried the
release lock with its semantic and verified-run fingerprints, and the
conformance suite validated its inputs against both
`shared-strategy-config.schema.json` and `live-account-profile.schema.json`.
Removing any one of 0.8b's schemas left the deployment contract referring to a
shape that no longer existed.

Withdrawing rather than keeping is deliberate. A specification nothing executes
is worth its upkeep only while somebody means to execute it, and an
unimplemented contract that justifies keeping the files it references -- which
were themselves kept only for it -- is a circle rather than a reason.

## What this correction is, and is not

Amending `slice_evidence` moves the canonical checkpoint projection, so the
checkpoint digest, the gate's checkpoint scope, and the gate's derived resume
token all move with it. The prior token was issued and never consumed, so it is
revoked the way the previous checkpoint correction revoked its own.

No gate decision is recorded here. `decision_history` stays empty and `status`
stays `pending`: whether phase 1 opens is a work-brief owner's decision, and
this correction does not make it or presume it.

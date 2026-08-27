"""Deterministic acceptance harness for the Phase 0 verification packet."""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
PACKET_PATH = ROOT / "audit" / "phase0" / "phase0-verification.json"
# Where the packet lived when the squash receipt was written. A receipt names
# objects in history, and history does not move when a file does, so the route
# read out of past commits stays what those commits actually contained.
HISTORICAL_PACKET_ROUTE = "docs/phase0-verification.json"
# The packet is frozen: the squash receipt names its object, so editing it would
# make the receipt attest something that no longer exists. Its own evidence
# routes therefore still point at where these files were written, and the move
# is resolved here rather than in the record.
_MOVED_ROUTES = {
    "docs/phase0-verification.json": "audit/phase0/phase0-verification.json",
    "docs/phase0-handoff.md": "audit/phase0/phase0-handoff.md",
    "docs/phase0-squash-merge-receipt.json": "audit/phase0/phase0-squash-merge-receipt.json",
    "docs/strategy-dependency-ownership.json": "audit/strategy-dependency-ownership.json",
    "docs/legacy-config-translation-contract.md": "spec/legacy-config-translation-contract.md",
    "docs/shared-backtest-live-config.md": "audit/phase0/phase0-0.8-supersession.md",
    "ohlryn/schemas/shared/v1/shared-strategy-config.schema.json": (
        "ohlryn/schemas/live/v1/bot-config.schema.json"
    ),
    "ohlryn/schemas/shared/v1/live-account-profile.schema.json": (
        "ohlryn/schemas/live/v1/bot-config.schema.json"
    ),
    "ohlryn/schemas/shared/v1/release-lock.schema.json": "ohlryn/application/live/verified.py",
    "tests/fixtures/shared_config/valid-resolved_fingerprint_inputs.json": (
        "tests/test_release_fingerprints.py"
    ),
    "tests/test_shared_config_contract.py": "tests/test_live_config_contract.py",
    "docs/deployment-target-contract.md": "audit/phase0/phase0-0.8-supersession.md",
    "ohlryn/schemas/shared/v1/deployment-target.schema.json": (
        "audit/phase0/phase0-0.8-supersession.md"
    ),
    "ohlryn/schemas/shared/v1/deployment-plan.schema.json": (
        "audit/phase0/phase0-0.8-supersession.md"
    ),
    "ohlryn/schemas/shared/v1/deployment-receipt.schema.json": (
        "audit/phase0/phase0-0.8-supersession.md"
    ),
    "tests/fixtures/shared_config/valid-deployment_target.json": (
        "audit/phase0/phase0-0.8-supersession.md"
    ),
    "tests/test_deployment_target_contract.py": "audit/phase0/phase0-0.8-supersession.md",
}


def _current_route(route: str) -> str:
    """Where an evidence route recorded in the packet lives today.

    The packet itself is sealed: ``phase0-squash-merge-receipt.json`` binds its
    blob to the squash that was audited, so evidence that moves is recorded
    here rather than by rewriting what the receipts said. A route whose surface
    was withdrawn rather than relocated resolves to the record of what happened
    to it.
    """

    return _MOVED_ROUTES.get(route, route)


HANDOFF_PATH = ROOT / "audit" / "phase0" / "phase0-handoff.md"
SQUASH_RECEIPT_PATH = ROOT / "audit" / "phase0" / "phase0-squash-merge-receipt.json"

EXPECTED_SLICES = {
    "0.1": "63c2c21c030ccb184710e37d2ee41dd8a62e98d2",
    "0.2": "c54354e07ac4bebd942c5f899aa56dbfe491137e",
    "0.3": "404865f9354bb7aaa4776c9769269dd6a51ea6b1",
    "0.4a": "2e0162b83bbcc4a666da64acb124914ad108c62c",
    "0.4b": "83e3712b26e2a7155654aadf637d347fc7d0deda",
    "0.4c": "060e30baa1483268b551d667ed038547278dcb08",
    "0.4d": "559a1f14dc679d5a38b8ba83276879ee680adbc4",
    "0.4e": "c2ae8b762a317bb076242148a64677c65fcb6c71",
    "0.6": "f7e1131d0ef52f5e9c53556a5a92e24a24397856",
    "0.8": "312a7983042659387deaf8793e8a0e5850597dad",
    "0.8b": "46e3fbd09c16d660f9ade7fffc771eb951d62f21",
    "0.8c": "7dd4b597131d5b95ad29d3ebf0719e0af12af7f1",
}

GATE_FIELDS = {
    "gate_id",
    "checkpoint_scope",
    "eligible",
    "issuance_condition",
    "issuance_sequence",
    "issued_resume_token",
    "idempotency_key",
    "status",
    "decision",
    "decision_history",
}
DECISION_FIELDS = {"outcome", "consumed_resume_token", "decision_ref"}
DECISION_REF_FIELDS = {"kind", "id", "recorded_at", "authority_claim"}
AUTHORITY_CLAIM_FIELDS = {"role", "evidence_ref"}
AUTHORITY_ROLE = "work-brief-owner"
AUTHORITY_EVIDENCE_PREFIX = "work-brief-progress-note:"
HUMAN_AUTHORITY_POLICY = {
    "allowed_roles": [AUTHORITY_ROLE],
    "authority_claim_exact_fields": sorted(AUTHORITY_CLAIM_FIELDS),
    "evidence_ref_prefix": AUTHORITY_EVIDENCE_PREFIX,
    "evidence_ref_binding": "prefix + decision_ref.id",
    "personal_identity_persistence": "forbidden",
    "repository_guarantee": (
        "Repository validation guarantees authority-claim shape, allowed role, and "
        "evidence-reference syntax and binding only; it does not verify that the referenced Work "
        "Brief note exists, who authored it, or personal identity."
    ),
    "trust_boundary": (
        "Only an explicit interactive response from the Work Brief owner may create an authority "
        "claim; agents, verifiers, and repository editors cannot self-approve."
    ),
}
HISTORY_RECORD_FIELDS = {
    "issuance_sequence",
    "checkpoint_scope",
    "issued_resume_token",
    "decision",
}
DECISION_REF_KIND = "work-brief-progress-note-then-repository-packet-commit"
SLICE06_GATE_ID = "ohlryn.phase0.next-slice.0.6"
ARCHIVED_SLICE08_GATE_ID = "ohlryn.phase0.next-slice.0.8"
PHASE1_GATE_ID = "ohlryn.phase0.transition.phase1"
SLICE06_APPROVAL_ID = "phase0-0.6-approval-20260719"
SLICE08_APPROVAL_ID = "phase0-0.8-approval-20260719"
SLICE08_APPROVAL_RECORDED_AT = "2026-07-18T23:50:14Z"
SLICE08_SEQ2_APPROVAL_ID = "phase0-0.8-approval-seq2-20260719"
SLICE08_SEQ2_APPROVAL_RECORDED_AT = "2026-07-19T00:45:34Z"
ARCHIVED_SLICE08_CANONICAL_SHA256 = (
    "cdc9264b45d0299fecf0ae52d1a7baf27e87471bbc88d74b6e678cf3b25f5b24"
)
EXPECTED_CHECKPOINT_CORRECTION = {
    "predecessor_git_sha": "6a4c8ea86d17c40da2fcd37bc39d913a71702350",
    "corrected_blocker_ids": ["P0-04", "P0-08"],
    "withdrawn_gate_id": "ohlryn.phase0.transition.phase1",
    "withdrawn_resume_token": (
        "ohlryn-phase0-phase1-5b39e55e7ad34c8c11262a18be5bc436ab9add1d414b594437a205478bdab205-01"
    ),
    "disposition": "revoked-unconsumed-by-checkpoint-correction",
    "human_terminal_history_recorded": False,
}
MUTABLE_GATE_FIELDS = {
    "issuance_sequence",
    "issued_resume_token",
    "idempotency_key",
    "status",
    "decision",
    "decision_history",
}
MUTABLE_TRANSITION_FIELDS = {"transition_ready", "transition_verdict"}
CHECKPOINT_EXCLUDED_PATHS = [
    "checkpoint_binding.digest",
    "transition.transition_ready",
    "transition.transition_verdict",
    "transition.phase1_transition_gate.checkpoint_scope.checkpoint_digest",
    "transition.phase1_transition_gate.issuance_sequence",
    "transition.phase1_transition_gate.issued_resume_token",
    "transition.phase1_transition_gate.idempotency_key",
    "transition.phase1_transition_gate.status",
    "transition.phase1_transition_gate.decision",
    "transition.phase1_transition_gate.decision_history",
]


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        assert key not in result, f"duplicate JSON key: {key}"
        result[key] = value
    return result


def _reject_json_constant(value: str) -> object:
    raise ValueError(f"non-standard JSON constant: {value}")


def _load_json(path: Path) -> object:
    return json.loads(
        path.read_text(encoding="utf-8"),
        object_pairs_hook=_unique_json_object,
        parse_constant=_reject_json_constant,
    )


def _packet() -> dict[str, object]:
    value = _load_json(PACKET_PATH)
    assert isinstance(value, dict)
    return value


def test_squash_merge_receipt_is_recorded_separately_from_historical_packet() -> None:
    assert SQUASH_RECEIPT_PATH.is_file(), "immutable squash/merge receipt is missing"


def _checkpoint_gate_nodes(packet: dict[str, object]) -> tuple[dict[str, object], ...]:
    return (packet["transition"]["phase1_transition_gate"],)


def _all_human_gates(packet: dict[str, object]) -> tuple[dict[str, object], ...]:
    transition = packet["transition"]
    archived = tuple(item["gate"] for item in transition["completed_phase0_slice_authorizations"])
    return (*archived, *_checkpoint_gate_nodes(packet))


def _canonical_checkpoint_projection(packet: dict[str, object]) -> dict[str, object]:
    json.dumps(packet, allow_nan=False, ensure_ascii=False, sort_keys=True)
    projection = copy.deepcopy(packet)
    projection["checkpoint_binding"].pop("digest")
    transition = projection["transition"]
    for field in MUTABLE_TRANSITION_FIELDS:
        transition.pop(field)
    for gate in _checkpoint_gate_nodes(projection):
        gate["checkpoint_scope"].pop("checkpoint_digest")
        for field in MUTABLE_GATE_FIELDS:
            gate.pop(field)
    return projection


def _checkpoint_digest(packet: dict[str, object]) -> str:
    canonical = json.dumps(
        _canonical_checkpoint_projection(packet),
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _canonical_object_digest(value: object) -> str:
    canonical = json.dumps(
        value,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _refresh_pending_checkpoint_scopes(packet: dict[str, object]) -> str:
    transition = packet["transition"]
    phase1_gate = transition["phase1_transition_gate"]
    if phase1_gate["status"] == "pending":
        phase1_gate["checkpoint_scope"] = {
            "packet_id": packet["packet_id"],
            "audited_through_sha": packet["audited_through_sha"],
            "checkpoint_digest": packet["checkpoint_binding"]["digest"],
            "target_phase": "phase-1",
            "required_open_blocker_ids": [],
        }
    digest = _checkpoint_digest(packet)
    packet["checkpoint_binding"]["digest"] = digest
    for gate in _checkpoint_gate_nodes(packet):
        if gate["status"] == "pending":
            gate["checkpoint_scope"]["checkpoint_digest"] = digest
    return digest


def _is_nonempty_trimmed_string(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _is_utc_timestamp(value: object) -> bool:
    if not _is_nonempty_trimmed_string(value):
        return False
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", value) is None:
        return False
    try:
        parsed = datetime.fromisoformat(value.removesuffix("Z") + "+00:00")
    except ValueError:
        return False
    return parsed.utcoffset() is not None and parsed.utcoffset().total_seconds() == 0


def _objective_blocker_ids(packet: dict[str, object]) -> list[str]:
    return sorted(item["id"] for item in packet["acceptance_items"] if item["status"] == "blocker")


def _expected_gate_context(
    packet: dict[str, object], gate_id: str
) -> tuple[dict[str, object], bool, str]:
    if gate_id == SLICE06_GATE_ID:
        archived = next(
            item
            for item in packet["transition"]["completed_phase0_slice_authorizations"]
            if item["gate"]["gate_id"] == SLICE06_GATE_ID
        )
        return (
            {
                "packet_id": packet["packet_id"],
                "audited_through_sha": packet["audited_through_sha"],
                "checkpoint_digest": packet["checkpoint_binding"]["digest"],
                "blocker_id": "P0-05",
                "next_slice_id": archived["id"],
            },
            False,
            "P0-05 is open and 0.6-json-schema-contract is the recommended next slice.",
        )
    if gate_id == ARCHIVED_SLICE08_GATE_ID:
        recommendation = packet["transition"].get("recommended_next_slice")
        if recommendation is None:
            recommendation = next(
                item
                for item in packet["transition"]["completed_phase0_slice_authorizations"]
                if item["gate"]["gate_id"] == ARCHIVED_SLICE08_GATE_ID
            )
        return (
            {
                "packet_id": packet["packet_id"],
                "audited_through_sha": packet["audited_through_sha"],
                "checkpoint_digest": packet["checkpoint_binding"]["digest"],
                "blocker_id": "P0-04",
                "next_slice_id": recommendation["id"],
            },
            "P0-04" in _objective_blocker_ids(packet),
            (
                "P0-04 is open and 0.8-legacy-config-translation-contract is the recommended "
                "next slice."
            ),
        )
    if gate_id == PHASE1_GATE_ID:
        return (
            {
                "packet_id": packet["packet_id"],
                "audited_through_sha": packet["audited_through_sha"],
                "checkpoint_digest": packet["checkpoint_binding"]["digest"],
                "target_phase": "phase-1",
                "required_open_blocker_ids": [],
            },
            not _objective_blocker_ids(packet),
            "objective_ready=true",
        )
    raise ValueError(f"unknown gate_id: {gate_id!r}")


def _derived_resume_token(gate_id: str, digest: str, issuance_sequence: int) -> str:
    stems = {
        SLICE06_GATE_ID: "ohlryn-phase0-next-06",
        ARCHIVED_SLICE08_GATE_ID: "ohlryn-phase0-next-08",
        PHASE1_GATE_ID: "ohlryn-phase0-phase1",
    }
    return f"{stems[gate_id]}-{digest}-{issuance_sequence:02d}"


def _checkpoint_binding_errors(packet: dict[str, object]) -> list[str]:
    binding = packet.get("checkpoint_binding")
    if not isinstance(binding, dict):
        return ["checkpoint_binding must be an object"]
    if set(binding) != {"algorithm", "projection_version", "excluded_mutable_paths", "digest"}:
        return ["checkpoint_binding fields must be exact"]
    errors: list[str] = []
    if binding["algorithm"] != "sha256":
        errors.append("checkpoint algorithm must be sha256")
    if binding["projection_version"] != 1:
        errors.append("checkpoint projection_version must be 1")
    if binding["excluded_mutable_paths"] != CHECKPOINT_EXCLUDED_PATHS:
        errors.append("checkpoint exclusions must match the canonical projection")
    digest = binding["digest"]
    if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        errors.append("checkpoint digest must be a full lowercase SHA-256 digest")
        return errors
    if digest != _checkpoint_digest(packet):
        errors.append("checkpoint digest does not match canonical packet projection")
    return errors


def _terminal_event_errors(event: object) -> list[str]:
    if not isinstance(event, dict) or set(event) != DECISION_FIELDS:
        return ["terminal event fields must be exact"]
    errors: list[str] = []
    if event["outcome"] not in {"approved", "rejected"}:
        errors.append("terminal outcome must be approved or rejected")
    if not _is_nonempty_trimmed_string(event["consumed_resume_token"]):
        errors.append("consumed resume token must be a nonempty trimmed string")
    decision_ref = event["decision_ref"]
    if not isinstance(decision_ref, dict) or set(decision_ref) != DECISION_REF_FIELDS:
        if isinstance(decision_ref, dict) and set(decision_ref) == (
            DECISION_REF_FIELDS - {"authority_claim"}
        ):
            return ["decision_ref authority_claim is required"]
        errors.append("decision_ref fields must be exact")
        return errors
    if decision_ref["kind"] != DECISION_REF_KIND:
        errors.append("decision_ref kind must encode Work Brief then repository packet")
    if not _is_nonempty_trimmed_string(decision_ref["id"]):
        errors.append("decision_ref id must be a nonempty trimmed string")
    if not _is_utc_timestamp(decision_ref["recorded_at"]):
        errors.append("decision_ref recorded_at must be a UTC RFC 3339 timestamp")
    authority = decision_ref["authority_claim"]
    if not isinstance(authority, dict) or set(authority) != AUTHORITY_CLAIM_FIELDS:
        errors.append("authority_claim fields must be exact")
        return errors
    if authority["role"] != AUTHORITY_ROLE:
        errors.append("authority_claim role must be work-brief-owner")
    evidence_ref = authority["evidence_ref"]
    if (
        not _is_nonempty_trimmed_string(evidence_ref)
        or not evidence_ref.startswith(AUTHORITY_EVIDENCE_PREFIX)
        or evidence_ref != f"{AUTHORITY_EVIDENCE_PREFIX}{decision_ref['id']}"
    ):
        errors.append("authority_claim evidence_ref must reference a Work Brief progress note")
    return errors


def _history_record_errors(record: object, gate_id: str) -> list[str]:
    if not isinstance(record, dict) or set(record) != HISTORY_RECORD_FIELDS:
        return ["history record fields must be exact"]
    errors: list[str] = []
    sequence = record["issuance_sequence"]
    scope = record["checkpoint_scope"]
    token = record["issued_resume_token"]
    if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 1:
        errors.append("history issuance_sequence must be a positive integer")
    if not isinstance(scope, dict):
        errors.append("history checkpoint_scope must be an object")
    else:
        scope_fields = {
            SLICE06_GATE_ID: {
                "packet_id",
                "audited_through_sha",
                "checkpoint_digest",
                "blocker_id",
                "next_slice_id",
            },
            ARCHIVED_SLICE08_GATE_ID: {
                "packet_id",
                "audited_through_sha",
                "checkpoint_digest",
                "blocker_id",
                "next_slice_id",
            },
            PHASE1_GATE_ID: {
                "packet_id",
                "audited_through_sha",
                "checkpoint_digest",
                "target_phase",
                "required_open_blocker_ids",
            },
        }[gate_id]
        if set(scope) != scope_fields:
            errors.append("history checkpoint_scope fields must match gate identity")
        digest = scope.get("checkpoint_digest")
        if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            errors.append("history checkpoint scope requires a full SHA-256 digest")
        elif isinstance(sequence, int) and not isinstance(sequence, bool):
            if token != _derived_resume_token(gate_id, digest, sequence):
                errors.append("history token must derive from its checkpoint digest")
    event_errors = _terminal_event_errors(record["decision"])
    errors.extend(f"decision: {error}" for error in event_errors)
    if not event_errors and record["decision"]["consumed_resume_token"] != token:
        errors.append("history decision must consume the recorded token")
    return errors


def _gate_validation_errors(gate: object, packet: dict[str, object]) -> list[str]:
    errors = _checkpoint_binding_errors(packet)
    policy = packet.get("transition", {}).get("gate_protocol", {}).get("human_authority_policy")
    if policy != HUMAN_AUTHORITY_POLICY:
        errors.append("human authority policy must match the public trust boundary")
    if not isinstance(gate, dict) or set(gate) != GATE_FIELDS:
        return [*errors, "gate fields must be exact"]
    if not _is_nonempty_trimmed_string(gate["gate_id"]):
        return [*errors, "gate_id must be a nonempty trimmed string"]
    try:
        expected_scope, expected_eligibility, expected_condition = _expected_gate_context(
            packet, gate["gate_id"]
        )
    except (KeyError, ValueError):
        return [*errors, "gate_id or checkpoint context is unknown"]
    if gate["issuance_condition"] != expected_condition:
        errors.append("gate issuance_condition does not match gate identity")

    status = gate["status"]
    sequence = gate["issuance_sequence"]
    token = gate["issued_resume_token"]
    history = gate["decision_history"]
    if not isinstance(history, list):
        return [*errors, "decision_history must be a list"]
    for index, record in enumerate(history):
        errors.extend(
            f"history[{index}]: {error}"
            for error in _history_record_errors(record, gate["gate_id"])
        )
    history_tokens = [
        record.get("issued_resume_token") for record in history if isinstance(record, dict)
    ]
    history_ref_ids = [
        record.get("decision", {}).get("decision_ref", {}).get("id")
        for record in history
        if isinstance(record, dict)
        and isinstance(record.get("decision"), dict)
        and isinstance(record.get("decision", {}).get("decision_ref"), dict)
    ]
    if len(history_tokens) != len(set(history_tokens)):
        errors.append("decision_history cannot reuse a consumed resume token")
    if len(history_ref_ids) != len(set(history_ref_ids)):
        errors.append("decision_history cannot reuse a decision_ref id")

    decision = gate["decision"]
    if status == "pending":
        if gate["checkpoint_scope"] != expected_scope:
            errors.append("pending gate checkpoint_scope must match current packet digest")
        if not isinstance(gate["eligible"], bool) or gate["eligible"] is not expected_eligibility:
            errors.append("pending gate eligibility does not match objective packet state")
        if expected_eligibility:
            if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 1:
                errors.append("eligible gate issuance_sequence must be a positive integer")
            elif token != _derived_resume_token(
                gate["gate_id"], packet["checkpoint_binding"]["digest"], sequence
            ):
                errors.append("issued resume token is not derived from checkpoint digest")
        elif sequence != 0 or token is not None:
            errors.append("ineligible pending gate must have sequence zero and no issued token")
        if decision is not None:
            errors.append("pending gate decision must be null")
        if token is not None and token in history_tokens:
            errors.append("pending gate token must be genuinely new")
        if gate["idempotency_key"] != token:
            errors.append("idempotency_key must equal issued resume token")
        return errors
    if status not in {"approved", "rejected"} or token is None:
        return [*errors, "terminal gate requires approved/rejected status and issued token"]
    if gate["eligible"] is not True:
        errors.append("terminal gate must preserve its eligible issuance state")
    if gate["idempotency_key"] != token:
        errors.append("idempotency_key must equal issued resume token")
    event_errors = _terminal_event_errors(decision)
    errors.extend(f"decision: {error}" for error in event_errors)
    if not event_errors:
        if decision["outcome"] != status:
            errors.append("decision outcome must equal gate status")
        if decision["consumed_resume_token"] != token:
            errors.append("decision must consume the currently issued token")
        if not history:
            errors.append("terminal gate must append a history record")
        else:
            current_record = {
                "issuance_sequence": sequence,
                "checkpoint_scope": gate["checkpoint_scope"],
                "issued_resume_token": token,
                "decision": decision,
            }
            if history[-1] != current_record:
                errors.append("terminal state must equal the last append-only history record")
    return errors


def _gate_is_valid(gate: object, packet: dict[str, object]) -> bool:
    return not _gate_validation_errors(gate, packet)


def _packet_gate_identity_errors(packet: dict[str, object]) -> list[str]:
    tokens: list[object] = []
    reference_ids: list[object] = []
    for gate in _all_human_gates(packet):
        history = gate.get("decision_history", [])
        if isinstance(history, list):
            for record in history:
                if not isinstance(record, dict):
                    continue
                tokens.append(record.get("issued_resume_token"))
                decision = record.get("decision")
                if isinstance(decision, dict) and isinstance(decision.get("decision_ref"), dict):
                    reference_ids.append(decision["decision_ref"].get("id"))
        if gate.get("status") == "pending" and gate.get("issued_resume_token") is not None:
            tokens.append(gate["issued_resume_token"])
    errors: list[str] = []
    if len(tokens) != len(set(tokens)):
        errors.append("resume tokens must be unique across all human gates")
    if len(reference_ids) != len(set(reference_ids)):
        errors.append("decision_ref ids must be unique across all human gates")
    return errors


def _packet_with_gate(packet: dict[str, object], gate: dict[str, object]) -> dict[str, object]:
    candidate = copy.deepcopy(packet)
    for current in _checkpoint_gate_nodes(candidate):
        if current["gate_id"] == gate["gate_id"]:
            current.clear()
            current.update(copy.deepcopy(gate))
            return candidate
    raise ValueError(f"unknown gate_id: {gate['gate_id']!r}")


def _gate_authorizes_current_checkpoint(gate: object, packet: dict[str, object]) -> bool:
    return (
        isinstance(gate, dict)
        and _gate_is_valid(gate, packet)
        and gate["status"] == "approved"
        and gate["checkpoint_scope"]["checkpoint_digest"] == packet["checkpoint_binding"]["digest"]
        and not _packet_gate_identity_errors(_packet_with_gate(packet, gate))
    )


def _current_gate_is_authorized(packet: dict[str, object], gate: object) -> bool:
    return _gate_authorizes_current_checkpoint(gate, packet)


def _apply_terminal_decision(
    gate: dict[str, object], event: object, packet: dict[str, object]
) -> dict[str, object]:
    existing = gate["decision"]
    if existing is not None:
        if not _gate_is_valid(gate, packet):
            raise ValueError("cannot replay an invalid terminal gate")
        if gate["checkpoint_scope"]["checkpoint_digest"] != packet["checkpoint_binding"]["digest"]:
            raise ValueError("stale terminal checkpoint; newly issued token required")
        if event == existing:
            return copy.deepcopy(gate)
        raise ValueError("conflicting terminal gate replay requires a newly issued token")

    pending_errors = _gate_validation_errors(gate, packet)
    if pending_errors:
        raise ValueError(f"invalid pending gate: {'; '.join(pending_errors)}")
    candidate = copy.deepcopy(gate)
    if not isinstance(event, dict):
        raise ValueError("terminal decision must be a structured event")
    candidate["status"] = event.get("outcome")
    candidate["decision"] = copy.deepcopy(event)
    candidate["decision_history"] = [
        *candidate["decision_history"],
        {
            "issuance_sequence": candidate["issuance_sequence"],
            "checkpoint_scope": copy.deepcopy(candidate["checkpoint_scope"]),
            "issued_resume_token": candidate["issued_resume_token"],
            "decision": copy.deepcopy(event),
        },
    ]
    errors = _gate_validation_errors(candidate, packet)
    errors.extend(_packet_gate_identity_errors(_packet_with_gate(packet, candidate)))
    if errors:
        raise ValueError(f"invalid terminal gate decision: {'; '.join(errors)}")
    return candidate


def _reissue_gate(gate: dict[str, object], packet: dict[str, object]) -> dict[str, object]:
    if not _gate_is_valid(gate, packet):
        raise ValueError("cannot reissue an invalid gate")
    expected_scope, expected_eligibility, expected_condition = _expected_gate_context(
        packet, gate["gate_id"]
    )
    if not expected_eligibility:
        raise ValueError("cannot reissue an ineligible gate")
    candidate = copy.deepcopy(gate)
    candidate["checkpoint_scope"] = expected_scope
    candidate["eligible"] = True
    candidate["issuance_condition"] = expected_condition
    candidate["issuance_sequence"] += 1
    candidate["issued_resume_token"] = _derived_resume_token(
        gate["gate_id"], packet["checkpoint_binding"]["digest"], candidate["issuance_sequence"]
    )
    candidate["idempotency_key"] = candidate["issued_resume_token"]
    candidate["status"] = "pending"
    candidate["decision"] = None
    if not _gate_is_valid(candidate, packet):
        raise ValueError("reissued gate is invalid")
    identity_errors = _packet_gate_identity_errors(_packet_with_gate(packet, candidate))
    if identity_errors:
        raise ValueError(f"reissued gate identity conflict: {'; '.join(identity_errors)}")
    return candidate


def _gate_evolution_errors(
    previous_gate: dict[str, object],
    current_gate: dict[str, object],
    previous_packet: dict[str, object],
    current_packet: dict[str, object],
) -> list[str]:
    previous_errors = _gate_validation_errors(previous_gate, previous_packet)
    if (
        "human_authority_policy" not in previous_packet["transition"]["gate_protocol"]
        and previous_gate.get("decision") is None
        and previous_gate.get("decision_history") == []
    ):
        previous_errors = [
            error
            for error in previous_errors
            if error != "human authority policy must match the public trust boundary"
        ]
    if any(
        path.startswith("transition.recommended_next_slice.")
        for path in previous_packet["checkpoint_binding"]["excluded_mutable_paths"]
    ):
        previous_errors = [
            error
            for error in previous_errors
            if error
            not in {
                "checkpoint exclusions must match the canonical projection",
                "checkpoint digest does not match canonical packet projection",
            }
        ]
    errors = [
        *(f"previous: {error}" for error in previous_errors),
        *(f"current: {error}" for error in _gate_validation_errors(current_gate, current_packet)),
    ]
    if previous_gate.get("gate_id") != current_gate.get("gate_id"):
        errors.append("gate_id must remain stable across revisions")
        return errors
    previous_history = previous_gate.get("decision_history", [])
    current_history = current_gate.get("decision_history", [])
    if current_history[: len(previous_history)] != previous_history:
        errors.append("decision_history must preserve the exact predecessor prefix")
    previous_sequence = previous_gate.get("issuance_sequence")
    current_sequence = current_gate.get("issuance_sequence")
    if isinstance(previous_sequence, int) and isinstance(current_sequence, int):
        if current_sequence < previous_sequence:
            errors.append("issuance_sequence cannot decrease")
        token_changed = previous_gate.get("issued_resume_token") != current_gate.get(
            "issued_resume_token"
        )
        if token_changed and current_sequence <= previous_sequence:
            errors.append("a new token requires a greater issuance_sequence")
        if current_sequence > previous_sequence and not token_changed:
            errors.append("reissue requires a genuinely new token")
    previous_status = previous_gate.get("status")
    current_status = current_gate.get("status")
    if previous_status in {"approved", "rejected"}:
        if current_gate.get("status") == "pending" and current_history != previous_history:
            errors.append("terminal-to-pending reissue must preserve immutable history")
        if current_status in {"approved", "rejected"} and current_gate != previous_gate:
            errors.append("terminal-to-terminal evolution permits identical replay only")
    if (
        current_status in {"approved", "rejected"}
        and current_gate.get("checkpoint_scope", {}).get("checkpoint_digest")
        != current_packet["checkpoint_binding"]["digest"]
    ):
        errors.append(
            "terminal gate has no current checkpoint authority; preserved-history reissue required"
        )
    if previous_status == "pending" and current_status == "pending":
        appended = current_history[len(previous_history) :]
        collapsed_terminal_reissue = (
            len(appended) == 1
            and isinstance(appended[0], dict)
            and appended[0].get("issuance_sequence") == previous_sequence
            and appended[0].get("checkpoint_scope") == previous_gate.get("checkpoint_scope")
            and appended[0].get("issued_resume_token") == previous_gate.get("issued_resume_token")
            and not _terminal_event_errors(appended[0].get("decision"))
            and appended[0]["decision"].get("consumed_resume_token")
            == previous_gate.get("issued_resume_token")
            and isinstance(current_sequence, int)
            and isinstance(previous_sequence, int)
            and current_sequence > previous_sequence
        )
        if current_history != previous_history and not collapsed_terminal_reissue:
            errors.append("pending-to-pending evolution cannot append or rewrite history")
    if previous_status == "pending" and current_status in {
        "approved",
        "rejected",
    }:
        appended_record = current_history[-1] if current_history else None
        if (
            current_history[:-1] != previous_history
            or not isinstance(appended_record, dict)
            or appended_record.get("decision") != current_gate.get("decision")
        ):
            errors.append("pending terminalization must append exactly one decision event")
        if current_gate.get("issued_resume_token") != previous_gate.get("issued_resume_token"):
            errors.append("pending terminalization must consume the predecessor token")
        if current_gate.get("checkpoint_scope") != previous_gate.get("checkpoint_scope"):
            errors.append("pending terminalization must preserve the issued checkpoint scope")
        if current_gate.get("issuance_sequence") != previous_gate.get("issuance_sequence"):
            errors.append("pending terminalization must preserve the issuance sequence")
        if current_packet["checkpoint_binding"]["digest"] != previous_gate.get(
            "checkpoint_scope", {}
        ).get("checkpoint_digest"):
            errors.append("pending terminalization cannot use a stale checkpoint token")
    if (
        isinstance(previous_sequence, int)
        and isinstance(current_sequence, int)
        and current_sequence > previous_sequence
    ):
        try:
            expected_scope = _expected_gate_context(current_packet, current_gate["gate_id"])[0]
        except (KeyError, ValueError):
            errors.append("reissued gate has no valid current checkpoint context")
        else:
            if current_gate.get("checkpoint_scope") != expected_scope:
                errors.append("reissued gate must bind the current checkpoint scope")
    return errors


def _transition_is_ready(packet: dict[str, object], phase1_gate: object) -> bool:
    return not _objective_blocker_ids(packet) and _gate_authorizes_current_checkpoint(
        phase1_gate, packet
    )


def _markdown_section(markdown: str, heading: str) -> str:
    start = markdown.index(f"## {heading}") + len(f"## {heading}")
    next_heading = markdown.find("\n## ", start)
    return markdown[start:] if next_heading == -1 else markdown[start:next_heading]


def _markdown_bullet_map(section: str) -> dict[str, str]:
    bullets: dict[str, str] = {}
    for line in section.splitlines():
        if not line.startswith("- "):
            continue
        key, value = line.removeprefix("- ").split(": ", 1)
        assert key not in bullets
        bullets[key] = " ".join(value.split())
    return bullets


def _markdown_ordered_steps(section: str) -> list[str]:
    steps: list[str] = []
    for line in section.splitlines():
        match = re.match(r"^\d+\. (.+)$", line)
        if match:
            steps.append(match.group(1))
        elif steps and line.startswith("   "):
            steps[-1] = f"{steps[-1]} {line.strip()}"
    return [" ".join(step.split()) for step in steps]


def _git(*arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    if shutil.which("git") is None:
        pytest.skip("repo-only historical receipt validation requires the git executable")
    probe = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        pytest.skip("repo-only historical receipt validation requires local git metadata")
    return subprocess.run(
        ["git", *arguments],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=check,
    )


def _historical_commit_availability(*commit_shas: str) -> dict[str, bool]:
    return {
        commit_sha: (
            _git("cat-file", "-e", f"{commit_sha}^{{commit}}", check=False).returncode == 0
        )
        for commit_sha in dict.fromkeys(commit_shas)
    }


def _skip_unavailable_historical_commit_objects(availability: dict[str, bool]) -> None:
    missing = [commit_sha for commit_sha, available in availability.items() if not available]
    if missing:
        pytest.skip(
            "repo-only historical receipt validation requires unavailable commit objects "
            f"(shallow or incomplete checkout): {', '.join(missing)}"
        )


def _squash_receipt(path: Path = SQUASH_RECEIPT_PATH) -> dict[str, object]:
    assert path.is_file(), "immutable squash/merge receipt is missing"
    value = _load_json(path)
    assert isinstance(value, dict), "squash/merge receipt must be an object"
    return value


def _git_blob_oid(payload: bytes) -> str:
    header = f"blob {len(payload)}\0".encode()
    return hashlib.sha1(header + payload, usedforsecurity=False).hexdigest()


def _validate_squash_receipt(
    receipt: dict[str, object],
    *,
    git_runner=None,
) -> None:
    assert set(receipt) == {
        "schema_version",
        "mapping_kind",
        "audited_through_sha",
        "source_head",
        "source_tree",
        "squash_commit",
        "squash_tree",
        "historical_packet_blob",
    }
    assert receipt["schema_version"] == 1
    assert receipt["mapping_kind"] == "github-squash-full-tree-identity"
    sha_fields = set(receipt) - {"schema_version", "mapping_kind"}
    for field in sha_fields:
        assert isinstance(receipt[field], str)
        assert re.fullmatch(r"[0-9a-f]{40}", receipt[field]), field
    assert receipt["source_tree"] == receipt["squash_tree"], "mapped full trees differ"
    packet = _packet()
    assert receipt["audited_through_sha"] == packet["audited_through_sha"]
    assert receipt["historical_packet_blob"] == _git_blob_oid(PACKET_PATH.read_bytes())

    run_git = git_runner or _git
    commits = (
        receipt["audited_through_sha"],
        receipt["source_head"],
        receipt["squash_commit"],
    )
    availability = {
        commit: run_git("cat-file", "-e", f"{commit}^{{commit}}", check=False).returncode == 0
        for commit in commits
    }
    _skip_unavailable_historical_commit_objects(availability)

    route = HISTORICAL_PACKET_ROUTE
    assert (
        run_git("rev-parse", f"{receipt['source_head']}^{{tree}}").stdout.strip()
        == receipt["source_tree"]
    )
    assert (
        run_git("rev-parse", f"{receipt['squash_commit']}^{{tree}}").stdout.strip()
        == receipt["squash_tree"]
    )
    for commit in (receipt["source_head"], receipt["squash_commit"]):
        assert (
            run_git("rev-parse", f"{commit}:{route}").stdout.strip()
            == receipt["historical_packet_blob"]
        )
    assert (
        run_git(
            "merge-base",
            "--is-ancestor",
            receipt["audited_through_sha"],
            receipt["source_head"],
            check=False,
        ).returncode
        == 0
    )
    assert (
        run_git(
            "merge-base",
            "--is-ancestor",
            receipt["squash_commit"],
            "HEAD",
            check=False,
        ).returncode
        == 0
    )


def test_packet_schema_slice_receipts_and_evidence_routes_are_complete() -> None:
    packet = _packet()

    assert set(packet) == {
        "schema_version",
        "packet_id",
        "phase",
        "audited_through_sha",
        "checkpoint_binding",
        "slice_evidence",
        "acceptance_items",
        "work_items",
        "transition",
        "ownership",
    }
    assert packet["schema_version"] == 1
    assert packet["packet_id"] == "ohlryn-phase0-verification-v1"
    assert packet["phase"] == "phase-0"
    assert packet["audited_through_sha"] == EXPECTED_SLICES["0.8c"]
    assert not _checkpoint_binding_errors(packet)
    slices = packet["slice_evidence"]
    assert isinstance(slices, list)
    assert len({item["id"] for item in slices}) == len(slices)
    assert {item["id"]: item["receipt_sha"] for item in slices} == EXPECTED_SLICES
    assert {item["state"] for item in slices} == {"verified"}
    for item in slices:
        assert item["owned_surfaces"]
        assert item["receipt_evidence_routes"]
        assert item["current_evidence_routes"]
        for route in item["current_evidence_routes"]:
            assert (ROOT / _current_route(route)).exists(), route
    slice06 = next(item for item in slices if item["id"] == "0.6")
    review_notes = slice06["nonblocking_review_notes"]
    assert len(review_notes) == 4
    assert {item["id"] for item in review_notes} == {
        "v1-schema-layout",
        "named-definition-refactor",
        "sdist-to-wheel-hop",
        "stale-repeated-strategy-wording",
    }
    assert {item["disposition"] for item in review_notes} == {"recorded-no-repair"}
    assert {item["severity"] for item in review_notes} == {"nonblocking"}


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_packet_json_rejects_nonstandard_numeric_constants(tmp_path: Path, constant: str) -> None:
    raw = PACKET_PATH.read_text(encoding="utf-8").replace(
        '"schema_version": 1', f'"schema_version": {constant}', 1
    )
    candidate = tmp_path / "packet.json"
    candidate.write_text(raw, encoding="utf-8")
    with pytest.raises(ValueError, match="non-standard JSON constant"):
        _load_json(candidate)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_checkpoint_canonical_json_rejects_nonfinite_numbers(value: float) -> None:
    packet = _packet()
    packet["schema_version"] = value
    with pytest.raises(ValueError, match="Out of range float"):
        _checkpoint_digest(packet)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_checkpoint_rejects_nonfinite_numbers_in_excluded_mutable_state(value: float) -> None:
    packet = _packet()
    packet["transition"]["transition_ready"] = value
    with pytest.raises(ValueError, match="Out of range float"):
        _checkpoint_digest(packet)


def test_historical_receipt_routes_use_recorded_full_tree_squash_mapping() -> None:
    packet = _packet()
    audited_through = packet["audited_through_sha"]
    receipts = [item["receipt_sha"] for item in packet["slice_evidence"]]
    availability = _historical_commit_availability(audited_through, *receipts)
    _validate_squash_receipt(_squash_receipt())
    for item in packet["slice_evidence"]:
        receipt = item["receipt_sha"]
        if not availability[receipt]:
            continue
        if availability[audited_through]:
            ancestor = _git(
                "merge-base",
                "--is-ancestor",
                receipt,
                audited_through,
                check=False,
            )
            assert ancestor.returncode == 0
        for route in item["receipt_evidence_routes"]:
            result = _git("cat-file", "-e", f"{receipt}:{route}", check=False)
            assert result.returncode == 0, (item["id"], receipt, route, result.stderr)
    _skip_unavailable_historical_commit_objects(availability)


def test_squash_merge_receipt_missing_mapping_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(AssertionError, match="receipt is missing"):
        _squash_receipt(tmp_path / "missing.json")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("source_tree", "0" * 40),
        ("historical_packet_blob", "0" * 40),
        ("source_head", "not-a-sha"),
    ],
)
def test_squash_merge_receipt_rejects_bad_mapping(field: str, value: str) -> None:
    receipt = _squash_receipt()
    receipt[field] = value
    with pytest.raises(AssertionError):
        _validate_squash_receipt(receipt)


def test_squash_merge_receipt_does_not_depend_on_feature_refs() -> None:
    receipt = _squash_receipt()
    calls: list[tuple[str, ...]] = []

    def object_only_git(*arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        stdout = ""
        if arguments[:1] == ("rev-parse",):
            object_name = arguments[1]
            values = {
                f"{receipt['source_head']}^{{tree}}": f"{receipt['source_tree']}\n",
                f"{receipt['squash_commit']}^{{tree}}": f"{receipt['squash_tree']}\n",
                f"{receipt['source_head']}:docs/phase0-verification.json": (
                    f"{receipt['historical_packet_blob']}\n"
                ),
                f"{receipt['squash_commit']}:docs/phase0-verification.json": (
                    f"{receipt['historical_packet_blob']}\n"
                ),
            }
            stdout = values[object_name]
        return subprocess.CompletedProcess(
            ["git", *arguments],
            returncode=0,
            stdout=stdout,
            stderr="",
        )

    _validate_squash_receipt(receipt, git_runner=object_only_git)
    flattened = " ".join(" ".join(call) for call in calls)
    assert "rev-list" not in flattened
    assert "--all" not in flattened
    assert str(receipt["source_head"]) in flattened


def test_squash_merge_receipt_exact_mapping_matches_committed_objects() -> None:
    _validate_squash_receipt(_squash_receipt())


def test_acceptance_ledger_has_every_phase0_item_and_honest_status_evidence() -> None:
    packet = _packet()
    items = packet["acceptance_items"]
    assert isinstance(items, list)
    assert len({item["id"] for item in items}) == len(items)
    assert {item["id"] for item in items} == {f"P0-{index:02d}" for index in range(1, 21)}
    assert {item["status"] for item in items} <= {"verified", "deferred", "blocker"}
    assert sum(item["status"] == "verified" for item in items) == 15
    assert sum(item["status"] == "deferred" for item in items) == 5
    assert sum(item["status"] == "blocker" for item in items) == 0
    work_items = {item["id"]: item for item in packet["work_items"]}
    for item in items:
        assert item["concern"]
        if item["status"] == "verified":
            assert item["evidence"]
            for route in item["evidence"]:
                assert (ROOT / _current_route(route)).exists(), route
        else:
            assert set(item) >= {"id", "concern", "status", "implementation_level", "work_item_id"}
            assert "owner" not in item and "target_phase" not in item and "next_action" not in item
            assert item["work_item_id"] in work_items

    assert {item["id"] for item in items if item["status"] == "blocker"} == set()
    assert {item["id"] for item in items if item["status"] == "deferred"} == {
        "P0-08",
        "P0-14",
        "P0-15",
        "P0-16",
        "P0-19",
    }
    cost = next(item for item in items if item["id"] == "P0-11")
    assert cost["implementation_level"] == "signed-cost-kernel-contract-execution-deferred"
    for route in cost["evidence"]:
        assert (ROOT / _current_route(route)).exists(), route

    for item_id in ("P0-04", "P0-05", "P0-11", "P0-13"):
        acceptance_item = next(item for item in items if item["id"] == item_id)
        assert acceptance_item["status"] == "verified"
        assert "work_item_id" not in acceptance_item

    legacy = next(item for item in items if item["id"] == "P0-04")
    assert legacy["implementation_level"] == "synthetic-public-translation-contract"
    assert set(legacy["evidence"]) == {
        "docs/legacy-config-translation-contract.md",
        "tests/fixtures/legacy_config_translation/cases.json",
        "tests/fixtures/legacy_config_translation/contract.json",
        "tests/fixtures/legacy_config_translation/test-contract.schema.json",
        "tests/test_legacy_config_translation_contract.py",
    }

    margin = next(item for item in items if item["id"] == "P0-08")
    assert margin["status"] == "deferred"
    assert margin["work_item_id"] == "WI-PRIVATE-LEGACY-ADAPTERS"
    assert set(margin["evidence"]) >= {
        "ohlryn/backtest/spec.py",
        "ohlryn/backtest/risk.py",
        "ohlryn/schemas/backtest/v1/common.schema.json",
        "tests/test_backtest_domain_specs.py",
        "tests/test_liquidation_risk.py",
    }
    assert work_items[margin["work_item_id"]]["target_phase"] == (
        "Phase 3 private migration handoff"
    )

    assert work_items["WI-P0-CALENDAR-ADAPTER-CONTRACT"]["target_phase"].startswith("Phase 2")
    assert work_items["WI-P0-WFA-FITNESS-CONTRACT"]["target_phase"].startswith("Phase 3b")
    assert work_items["WI-P0-TRACER-RED-CONTRACT"]["target_phase"].startswith("Phase 2")
    assert all(item["target_phase"] != "Phase 0 follow-up" for item in work_items.values())


def test_phase0_objective_closure_issues_only_a_pending_phase1_gate() -> None:
    packet = _packet()
    transition = packet["transition"]
    statuses = [item["status"] for item in packet["acceptance_items"]]
    assert statuses.count("verified") == 15
    assert statuses.count("deferred") == 5
    assert statuses.count("blocker") == 0
    assert packet["audited_through_sha"] == EXPECTED_SLICES["0.8c"]
    assert packet["slice_evidence"][-1]["id"] == "0.8c"
    assert transition["objective_ready"] is True
    assert transition["transition_ready"] is False
    assert transition["transition_verdict"] == "awaiting-human-approval"
    assert transition["blocker_ids"] == []
    assert "recommended_next_slice" not in transition

    phase1 = transition["phase1_transition_gate"]
    assert phase1["eligible"] is True
    assert phase1["status"] == "pending"
    assert phase1["issuance_sequence"] == 1
    assert phase1["issued_resume_token"] == _derived_resume_token(
        PHASE1_GATE_ID, packet["checkpoint_binding"]["digest"], 1
    )
    assert phase1["idempotency_key"] == phase1["issued_resume_token"]
    assert phase1["decision"] is None
    assert phase1["decision_history"] == []
    assert _gate_is_valid(phase1, packet)
    assert not _transition_is_ready(packet, phase1)


def test_completed_authorization_archive_preserves_prefix_and_appends_slice08() -> None:
    packet = _packet()
    archived = packet["transition"]["completed_phase0_slice_authorizations"]

    assert [item["id"] for item in archived] == [
        "0.6-json-schema-contract",
        "0.8-legacy-config-translation-contract",
    ]


def test_archived_slice08_exactness_is_self_contained_and_mutation_sensitive() -> None:
    packet = _packet()
    archived_slice08 = packet["transition"]["completed_phase0_slice_authorizations"][1]

    assert _canonical_object_digest(archived_slice08) == ARCHIVED_SLICE08_CANONICAL_SHA256

    changed_object = copy.deepcopy(archived_slice08)
    changed_object["work_item_id"] = "changed-work-item"
    assert _canonical_object_digest(changed_object) != ARCHIVED_SLICE08_CANONICAL_SHA256

    changed_history = copy.deepcopy(archived_slice08)
    changed_history["gate"]["decision_history"][0]["decision"]["decision_ref"]["recorded_at"] = (
        "2026-07-18T23:50:15Z"
    )
    assert _canonical_object_digest(changed_history) != ARCHIVED_SLICE08_CANONICAL_SHA256


def test_slice08_approvals_are_exact_archived_history_only() -> None:
    packet = _packet()
    transition = packet["transition"]
    archived = transition["completed_phase0_slice_authorizations"]
    assert [item["id"] for item in archived] == [
        "0.6-json-schema-contract",
        "0.8-legacy-config-translation-contract",
    ]
    slice08 = archived[1]
    assert _canonical_object_digest(slice08) == ARCHIVED_SLICE08_CANONICAL_SHA256
    gate = slice08["gate"]
    assert gate["checkpoint_scope"]["blocker_id"] == "P0-04"
    assert gate["issuance_sequence"] == 2
    assert gate["status"] == "approved"
    assert [record["decision"]["decision_ref"]["id"] for record in gate["decision_history"]] == [
        SLICE08_APPROVAL_ID,
        SLICE08_SEQ2_APPROVAL_ID,
    ]
    assert not _gate_authorizes_current_checkpoint(gate, packet)
    assert transition["checkpoint_correction"] == EXPECTED_CHECKPOINT_CORRECTION


def _mutate_checkpoint_fact(packet: dict[str, object], case: str) -> None:
    acceptance = {item["id"]: item for item in packet["acceptance_items"]}
    work_items = {item["id"]: item for item in packet["work_items"]}
    mutations = {
        "acceptance-concern": lambda: acceptance["P0-04"].__setitem__("concern", "changed"),
        "acceptance-status": lambda: acceptance["P0-04"].__setitem__("status", "deferred"),
        "work-item-owner": lambda: work_items["WI-P0-CALENDAR-ADAPTER-CONTRACT"].__setitem__(
            "owner", "changed-owner"
        ),
        "work-item-action": lambda: work_items["WI-P0-CALENDAR-ADAPTER-CONTRACT"].__setitem__(
            "next_action", "changed-action"
        ),
        "protocol-rule": lambda: packet["transition"]["gate_protocol"].__setitem__(
            "conflict_rule", "changed-rule"
        ),
        "authority-policy": lambda: packet["transition"]["gate_protocol"][
            "human_authority_policy"
        ].__setitem__("allowed_roles", ["agent"]),
        "archive": lambda: packet["transition"]["completed_phase0_slice_authorizations"][
            0
        ].__setitem__("id", "changed-slice"),
        "archive-history": lambda: packet["transition"]["completed_phase0_slice_authorizations"][0][
            "gate"
        ]["decision_history"][0]["decision"]["decision_ref"].__setitem__(
            "recorded_at", "2026-07-18T23:50:15Z"
        ),
        "ownership": lambda: packet["ownership"].__setitem__(
            "dependency_direction", "changed-direction"
        ),
        "packet-id": lambda: packet.__setitem__("packet_id", "changed-packet"),
        "audited-sha": lambda: packet.__setitem__("audited_through_sha", "0" * 40),
    }
    mutations[case]()


@pytest.mark.parametrize(
    "case",
    [
        "acceptance-concern",
        "acceptance-status",
        "work-item-owner",
        "work-item-action",
        "protocol-rule",
        "authority-policy",
        "archive",
        "archive-history",
        "ownership",
        "packet-id",
        "audited-sha",
    ],
)
def test_checkpoint_digest_invalidates_stale_token_for_representative_audit_fact_change(
    case: str,
) -> None:
    packet = _packet()
    original_digest = packet["checkpoint_binding"]["digest"]
    original_token = packet["transition"]["phase1_transition_gate"]["issued_resume_token"]
    assert original_digest == _checkpoint_digest(packet)

    mutated = copy.deepcopy(packet)
    _mutate_checkpoint_fact(mutated, case)
    assert _checkpoint_digest(mutated) != original_digest
    assert "checkpoint digest does not match canonical packet projection" in (
        _checkpoint_binding_errors(mutated)
    )

    new_digest = _refresh_pending_checkpoint_scopes(mutated)
    assert new_digest != original_digest
    mutated_gate = mutated["transition"]["phase1_transition_gate"]
    assert mutated_gate["issued_resume_token"] == original_token
    assert mutated_gate["checkpoint_scope"]["checkpoint_digest"] == new_digest
    assert mutated_gate["issued_resume_token"] != _derived_resume_token(
        PHASE1_GATE_ID, new_digest, mutated_gate["issuance_sequence"]
    )
    assert not _current_gate_is_authorized(mutated, mutated_gate)
    if case == "authority-policy":
        assert "human authority policy must match the public trust boundary" in (
            _gate_validation_errors(mutated_gate, mutated)
        )


def test_transition_verdict_is_mechanically_derived_and_human_gated() -> None:
    packet = _packet()
    items = packet["acceptance_items"]
    transition = packet["transition"]
    blocker_ids = sorted(item["id"] for item in items if item["status"] == "blocker")

    phase1_gate = transition["phase1_transition_gate"]
    archived = transition["completed_phase0_slice_authorizations"]
    assert not _packet_gate_identity_errors(packet)
    assert transition["blocker_ids"] == blocker_ids
    assert transition["objective_ready"] is (not blocker_ids)
    assert transition["transition_ready"] is _transition_is_ready(packet, phase1_gate)
    assert transition["transition_verdict"] == "awaiting-human-approval"
    assert transition["human_gate_required"] is True
    assert "recommended_next_slice" not in transition
    assert {item["id"] for item in archived} == {
        "0.6-json-schema-contract",
        "0.8-legacy-config-translation-contract",
    }
    assert {item["gate"]["gate_id"] for item in archived} == {
        SLICE06_GATE_ID,
        ARCHIVED_SLICE08_GATE_ID,
    }
    assert all(item["gate"]["status"] == "approved" for item in archived)
    assert all(not _gate_authorizes_current_checkpoint(item["gate"], packet) for item in archived)

    assert _gate_is_valid(phase1_gate, packet)
    assert phase1_gate["gate_id"] == PHASE1_GATE_ID
    assert phase1_gate["checkpoint_scope"] == {
        "packet_id": packet["packet_id"],
        "audited_through_sha": packet["audited_through_sha"],
        "checkpoint_digest": packet["checkpoint_binding"]["digest"],
        "target_phase": "phase-1",
        "required_open_blocker_ids": [],
    }
    assert phase1_gate["eligible"] is True
    assert phase1_gate["issuance_condition"] == "objective_ready=true"
    assert phase1_gate["issuance_sequence"] == 1
    assert phase1_gate["issued_resume_token"] == _derived_resume_token(
        PHASE1_GATE_ID, packet["checkpoint_binding"]["digest"], 1
    )
    assert phase1_gate["idempotency_key"] == phase1_gate["issued_resume_token"]
    assert phase1_gate["status"] == "pending"
    assert phase1_gate["decision"] is None
    assert phase1_gate["decision_history"] == []
    assert all(item["gate"]["gate_id"] != phase1_gate["gate_id"] for item in archived)

    protocol = transition["gate_protocol"]
    assert transition["gate_protocol"]["allowed_statuses"] == [
        "pending",
        "approved",
        "rejected",
    ]
    assert protocol["terminal_outcomes"] == ["approved", "rejected"]
    assert protocol["decision_event_exact_fields"] == sorted(DECISION_FIELDS)
    assert protocol["decision_ref_exact_fields"] == sorted(DECISION_REF_FIELDS)
    assert protocol["history_record_exact_fields"] == sorted(HISTORY_RECORD_FIELDS)
    assert protocol["decision_ref_kind"] == DECISION_REF_KIND
    assert protocol["durable_decision_order"] == [
        "Work Brief progress note",
        "repository packet commit",
    ]

    assert not _transition_is_ready(packet, phase1_gate)


def _slice08_archival_predecessor(packet: dict[str, object]) -> dict[str, object]:
    previous = copy.deepcopy(packet)
    archived = previous["transition"]["completed_phase0_slice_authorizations"]
    previous["transition"]["completed_phase0_slice_authorizations"] = archived[:-1]
    previous["transition"]["recommended_next_slice"] = archived[-1]
    return previous


def _predecessor_transition_errors(
    previous: dict[str, object], current: dict[str, object]
) -> list[str]:
    errors: list[str] = []
    previous_transition = previous["transition"]
    current_transition = current["transition"]
    expected_archive = copy.deepcopy(
        previous_transition.get("completed_phase0_slice_authorizations", [])
    )
    previous_recommendation = previous_transition.get("recommended_next_slice")
    current_recommendation = current_transition.get("recommended_next_slice")
    if (
        isinstance(previous_recommendation, dict)
        and previous_recommendation["gate"]["status"] in {"approved", "rejected"}
        and (
            not isinstance(current_recommendation, dict)
            or current_recommendation["gate"]["gate_id"]
            != previous_recommendation["gate"]["gate_id"]
        )
        and previous_recommendation not in expected_archive
    ):
        expected_archive.append(copy.deepcopy(previous_recommendation))
    if current_transition["completed_phase0_slice_authorizations"] != expected_archive:
        errors.append("completed authorization archive must preserve predecessor evidence exactly")

    if isinstance(current_recommendation, dict):
        current_gate = current_recommendation["gate"]
        if (
            isinstance(previous_recommendation, dict)
            and previous_recommendation["gate"]["gate_id"] == current_gate["gate_id"]
        ):
            errors.extend(
                f"recommendation: {error}"
                for error in _gate_evolution_errors(
                    previous_recommendation["gate"], current_gate, previous, current
                )
            )
        else:
            if current_gate["status"] != "pending":
                errors.append("a new recommendation must begin pending")
            if current_gate["decision"] is not None or current_gate["decision_history"] != []:
                errors.append("a new recommendation cannot inherit a human decision")
            errors.extend(
                f"recommendation: {error}"
                for error in _gate_validation_errors(current_gate, current)
            )
    elif (
        isinstance(previous_recommendation, dict)
        and previous_recommendation["gate"]["status"] == "pending"
    ):
        errors.append("a pending recommendation cannot disappear without terminal evidence")

    previous_phase1 = previous_transition["phase1_transition_gate"]
    current_phase1 = current_transition["phase1_transition_gate"]
    correction_withdrawal = (
        previous_phase1["status"] == current_phase1["status"] == "pending"
        and previous_phase1["eligible"] is True
        and previous_phase1["issued_resume_token"] is not None
        and previous_phase1["decision"] is None
        and previous_phase1["decision_history"] == []
        and current_phase1["eligible"] is False
        and current_phase1["issuance_sequence"] == 0
        and current_phase1["issued_resume_token"] is None
        and current_phase1["idempotency_key"] is None
        and current_phase1["decision"] is None
        and current_phase1["decision_history"] == []
        and not _objective_blocker_ids(previous)
        and bool(_objective_blocker_ids(current))
        and previous["checkpoint_binding"]["digest"] != current["checkpoint_binding"]["digest"]
    )
    if correction_withdrawal:
        stale_token = previous_phase1["issued_resume_token"]
        current_tokens = {
            gate["issued_resume_token"]
            for gate in _all_human_gates(current)
            if gate.get("issued_resume_token") is not None
        }
        if stale_token in current_tokens:
            errors.append("withdrawn unconsumed token cannot authorize or be reused")
        errors.extend(
            f"phase1: {error}" for error in _gate_validation_errors(current_phase1, current)
        )
    elif current_phase1 != previous_phase1:
        errors.extend(
            f"phase1: {error}"
            for error in _gate_evolution_errors(previous_phase1, current_phase1, previous, current)
        )
    return errors


def test_closure_packet_is_valid_without_repository_history() -> None:
    current = _packet()
    previous = _slice08_archival_predecessor(current)
    assert not _predecessor_transition_errors(previous, current)
    current_phase1 = current["transition"]["phase1_transition_gate"]
    assert not _checkpoint_binding_errors(current)
    assert _gate_is_valid(current_phase1, current)
    assert current["transition"]["checkpoint_correction"] == EXPECTED_CHECKPOINT_CORRECTION

    assert "recommended_next_slice" not in current["transition"]
    archived_slice08 = current["transition"]["completed_phase0_slice_authorizations"][1]
    assert _canonical_object_digest(archived_slice08) == ARCHIVED_SLICE08_CANONICAL_SHA256
    assert archived_slice08["gate"]["status"] == "approved"
    assert not _gate_authorizes_current_checkpoint(archived_slice08["gate"], current)


def test_predecessor_rules_cover_archive_carry_terminal_reissue_and_correction() -> None:
    packet = _packet()
    assert not _predecessor_transition_errors(packet, packet)
    previous = _slice08_archival_predecessor(packet)
    assert not _predecessor_transition_errors(previous, packet)

    for mutation in ("erase", "rewrite"):
        changed = copy.deepcopy(packet)
        archive = changed["transition"]["completed_phase0_slice_authorizations"]
        if mutation == "erase":
            archive.clear()
        else:
            archive[0]["gate"]["decision"]["outcome"] = "rejected"
        assert "checkpoint digest does not match canonical packet projection" in (
            _checkpoint_binding_errors(changed)
        )


def test_predecessor_rules_reject_reordered_completed_authorizations() -> None:
    current = _packet()
    previous = _slice08_archival_predecessor(current)

    reordered = copy.deepcopy(current)
    reordered["transition"]["completed_phase0_slice_authorizations"].reverse()

    assert "completed authorization archive must preserve predecessor evidence exactly" in (
        _predecessor_transition_errors(previous, reordered)
    )


def _decision_event(
    token: str,
    outcome: str,
    reference_id: str,
    *,
    recorded_at: str = "2026-07-18T10:30:00Z",
) -> dict[str, object]:
    return {
        "outcome": outcome,
        "consumed_resume_token": token,
        "decision_ref": {
            "kind": DECISION_REF_KIND,
            "id": reference_id,
            "recorded_at": recorded_at,
            "authority_claim": {
                "role": AUTHORITY_ROLE,
                "evidence_ref": f"{AUTHORITY_EVIDENCE_PREFIX}{reference_id}",
            },
        },
    }


def _pending_phase1_gate(packet: dict[str, object]) -> dict[str, object]:
    pending = copy.deepcopy(packet["transition"]["phase1_transition_gate"])
    assert pending["eligible"] is True
    assert pending["status"] == "pending"
    assert pending["decision"] is None
    assert pending["decision_history"] == []
    return pending


@pytest.mark.parametrize("outcome", ["approved", "rejected"], ids=["approve", "reject"])
def test_eligible_gate_appends_one_valid_terminal_history_record(outcome: str) -> None:
    packet = _packet()
    pending = _pending_phase1_gate(packet)
    event = _decision_event(pending["issued_resume_token"], outcome, f"decision-{outcome}")

    terminal = _apply_terminal_decision(pending, event, packet)

    assert not _gate_validation_errors(terminal, packet)
    assert terminal["status"] == outcome
    assert _gate_authorizes_current_checkpoint(terminal, packet) is (outcome == "approved")
    assert terminal["decision"] == event
    assert terminal["decision_history"] == [
        *pending["decision_history"],
        {
            "issuance_sequence": pending["issuance_sequence"],
            "checkpoint_scope": pending["checkpoint_scope"],
            "issued_resume_token": pending["issued_resume_token"],
            "decision": event,
        },
    ]
    assert not _gate_evolution_errors(pending, terminal, packet, packet)

    terminal_packet = copy.deepcopy(packet)
    terminal_packet["transition"]["phase1_transition_gate"] = terminal
    assert _checkpoint_digest(terminal_packet) == packet["checkpoint_binding"]["digest"]


@pytest.mark.parametrize(
    "invalid_ref",
    [
        pytest.param("", id="empty-string"),
        pytest.param(" ", id="whitespace-string"),
        pytest.param([], id="list"),
        pytest.param({}, id="empty-object"),
        pytest.param(0, id="zero"),
        pytest.param(False, id="false"),
        pytest.param({"kind": "repo-commit", "id": "missing-time"}, id="missing-field"),
        pytest.param(
            {"kind": "repo-commit", "id": "decision", "recorded_at": "2026-07-18T10:30:00Z"},
            id="wrong-kind",
        ),
        pytest.param(
            {"kind": DECISION_REF_KIND, "id": "", "recorded_at": "2026-07-18T10:30:00Z"},
            id="empty-id",
        ),
        pytest.param(
            {"kind": DECISION_REF_KIND, "id": "decision", "recorded_at": "2026-07-18 10:30:00"},
            id="non-utc-time",
        ),
    ],
)
def test_terminal_decision_rejects_malformed_reference(invalid_ref: object) -> None:
    packet = _packet()
    gate = _pending_phase1_gate(packet)
    event = _decision_event(gate["issued_resume_token"], "approved", "decision")
    event["decision_ref"] = invalid_ref

    with pytest.raises(ValueError, match="invalid terminal gate decision"):
        _apply_terminal_decision(gate, event, packet)


def test_terminal_decision_rejects_wrong_token_scope_state_and_shape() -> None:
    packet = _packet()
    gate = _pending_phase1_gate(packet)
    approved = _decision_event(gate["issued_resume_token"], "approved", "decision")

    wrong_token = copy.deepcopy(approved)
    wrong_token["consumed_resume_token"] = "wrong-token"
    with pytest.raises(ValueError, match="currently issued token"):
        _apply_terminal_decision(gate, wrong_token, packet)

    wrong_scope = copy.deepcopy(gate)
    wrong_scope["checkpoint_scope"] = {"packet_id": "wrong"}
    with pytest.raises(ValueError, match="checkpoint_scope"):
        _apply_terminal_decision(wrong_scope, approved, packet)

    pending_with_decision = copy.deepcopy(gate)
    pending_with_decision["decision"] = approved
    assert "pending gate decision must be null" in _gate_validation_errors(
        pending_with_decision, packet
    )

    terminal_without_token = copy.deepcopy(gate)
    terminal_without_token["issued_resume_token"] = None
    terminal_without_token["idempotency_key"] = None
    terminal_without_token["status"] = "approved"
    terminal_without_token["decision"] = approved
    assert any(
        "issued token" in error for error in _gate_validation_errors(terminal_without_token, packet)
    )

    wrong_shape = copy.deepcopy(approved)
    wrong_shape["unexpected"] = "field"
    with pytest.raises(ValueError, match="fields must be exact"):
        _apply_terminal_decision(gate, wrong_shape, packet)


def test_terminal_replay_is_idempotent_and_same_token_conflicts_are_rejected() -> None:
    packet = _packet()
    pending = _pending_phase1_gate(packet)
    approved = _decision_event(pending["issued_resume_token"], "approved", "approval-1")
    terminal = _apply_terminal_decision(pending, approved, packet)

    assert _apply_terminal_decision(terminal, approved, packet) == terminal

    changed_reference = copy.deepcopy(approved)
    changed_reference["decision_ref"]["id"] = "approval-conflict"
    opposite = _decision_event(pending["issued_resume_token"], "rejected", "rejection-conflict")
    for conflict in (changed_reference, opposite):
        with pytest.raises(ValueError, match="newly issued token"):
            _apply_terminal_decision(terminal, conflict, packet)


def test_identical_terminal_replay_and_carry_forward_reject_stale_checkpoint() -> None:
    packet = _packet()
    pending = _pending_phase1_gate(packet)
    approved = _decision_event(pending["issued_resume_token"], "approved", "approval-current")
    terminal = _apply_terminal_decision(pending, approved, packet)
    changed = copy.deepcopy(packet)
    changed["work_items"][0]["owner"] = "changed-after-approval"
    _refresh_pending_checkpoint_scopes(changed)
    assert not _current_gate_is_authorized(changed, terminal)

    with pytest.raises(ValueError, match="stale.*newly issued token"):
        _apply_terminal_decision(terminal, approved, changed)
    assert any(
        "current checkpoint authority" in error
        for error in _gate_evolution_errors(terminal, terminal, packet, changed)
    )

    reissued = _reissue_gate(terminal, changed)
    assert not _gate_evolution_errors(terminal, reissued, packet, changed)
    refreshed_event = _decision_event(
        reissued["issued_resume_token"], "approved", "approval-refreshed"
    )
    refreshed_terminal = _apply_terminal_decision(reissued, refreshed_event, changed)
    assert not _gate_evolution_errors(reissued, refreshed_terminal, changed, changed)
    assert _current_gate_is_authorized(changed, refreshed_terminal)


def test_terminal_decision_requires_public_work_brief_owner_authority_claim() -> None:
    packet = _packet()
    policy = packet["transition"]["gate_protocol"]["human_authority_policy"]
    assert policy == HUMAN_AUTHORITY_POLICY

    pending = _pending_phase1_gate(packet)
    missing_claim = _decision_event(pending["issued_resume_token"], "approved", "missing-authority")
    missing_claim["decision_ref"].pop("authority_claim")
    with pytest.raises(ValueError, match="authority"):
        _apply_terminal_decision(pending, missing_claim, packet)

    invalid_claims = (
        {"role": "agent", "evidence_ref": "work-brief-progress-note:agent"},
        {"role": AUTHORITY_ROLE, "evidence_ref": "repository-commit:only"},
        {"role": AUTHORITY_ROLE, "evidence_ref": AUTHORITY_EVIDENCE_PREFIX},
        {"role": AUTHORITY_ROLE, "evidence_ref": "work-brief-progress-note:other-decision"},
        {"role": AUTHORITY_ROLE, "evidence_ref": ""},
    )
    for claim in invalid_claims:
        invalid = _decision_event(pending["issued_resume_token"], "approved", "invalid")
        invalid["decision_ref"]["authority_claim"] = claim
        with pytest.raises(ValueError, match="authority"):
            _apply_terminal_decision(pending, invalid, packet)


def test_gate_evolution_preserves_history_and_requires_new_token_and_reference() -> None:
    packet = _packet()
    pending = _pending_phase1_gate(packet)
    first_event = _decision_event(pending["issued_resume_token"], "approved", "approval-1")
    terminal = _apply_terminal_decision(pending, first_event, packet)

    changed_packet = copy.deepcopy(packet)
    changed_packet["work_items"][0]["owner"] = "changed-before-decision"
    _refresh_pending_checkpoint_scopes(changed_packet)
    stale_terminal = copy.deepcopy(terminal)
    assert any(
        "stale checkpoint token" in error
        for error in _gate_evolution_errors(pending, stale_terminal, packet, changed_packet)
    )

    erased = copy.deepcopy(terminal)
    erased["status"] = "pending"
    erased["decision"] = None
    erased["decision_history"] = []
    assert any(
        "predecessor prefix" in error
        for error in _gate_evolution_errors(terminal, erased, packet, packet)
    )

    rewritten = copy.deepcopy(terminal)
    rewritten["decision_history"][0]["decision"]["decision_ref"]["id"] = "rewritten"
    assert any(
        "predecessor prefix" in error
        for error in _gate_evolution_errors(terminal, rewritten, packet, packet)
    )

    changed_scope = copy.deepcopy(terminal)
    changed_scope["checkpoint_scope"]["target_phase"] = "phase-2"
    changed_scope["decision_history"][-1]["checkpoint_scope"]["target_phase"] = "phase-2"
    assert any(
        "preserve the issued checkpoint scope" in error
        for error in _gate_evolution_errors(pending, changed_scope, packet, packet)
    )

    reissued = _reissue_gate(terminal, packet)
    assert reissued["decision_history"] == terminal["decision_history"]
    assert reissued["issued_resume_token"] != terminal["issued_resume_token"]
    assert reissued["issuance_sequence"] == terminal["issuance_sequence"] + 1
    assert not _gate_evolution_errors(terminal, reissued, packet, packet)
    assert not _gate_evolution_errors(pending, reissued, packet, packet)

    reused_reference = _decision_event(
        reissued["issued_resume_token"], "rejected", first_event["decision_ref"]["id"]
    )
    with pytest.raises(ValueError, match="cannot reuse a decision_ref id"):
        _apply_terminal_decision(reissued, reused_reference, packet)

    second_event = _decision_event(reissued["issued_resume_token"], "rejected", "rejection-2")
    second_terminal = _apply_terminal_decision(reissued, second_event, packet)
    assert second_terminal["decision_history"][:-1] == terminal["decision_history"]
    assert any(
        "identical replay only" in error
        for error in _gate_evolution_errors(terminal, second_terminal, packet, packet)
    )
    assert not _gate_evolution_errors(reissued, second_terminal, packet, packet)


def test_phase1_token_issuance_and_history_require_objective_closure() -> None:
    packet = _packet()
    phase1 = packet["transition"]["phase1_transition_gate"]
    assert packet["transition"]["objective_ready"] is True
    assert not _gate_validation_errors(phase1, packet)

    phase1_event = _decision_event(phase1["issued_resume_token"], "approved", "phase1-approved")
    reused_reference = _decision_event(
        phase1["issued_resume_token"], "approved", SLICE06_APPROVAL_ID
    )
    with pytest.raises(ValueError, match="unique across all human gates"):
        _apply_terminal_decision(phase1, reused_reference, packet)

    approved_phase1 = _apply_terminal_decision(phase1, phase1_event, packet)
    assert not _gate_evolution_errors(phase1, approved_phase1, packet, packet)
    assert _transition_is_ready(packet, approved_phase1)
    assert packet["transition"]["transition_ready"] is False
    assert packet["transition"]["transition_verdict"] == "awaiting-human-approval"

    changed_checkpoint = copy.deepcopy(packet)
    changed_checkpoint["work_items"][0]["owner"] = "changed-after-approval"
    changed_checkpoint["checkpoint_binding"]["digest"] = _checkpoint_digest(changed_checkpoint)
    assert not _transition_is_ready(changed_checkpoint, approved_phase1)


def test_phase0_capability_ownership_is_preserved_as_a_runtime_upgrade_baseline() -> None:
    packet = _packet()
    runtime = _load_json(ROOT / "ohlryn" / "strategy" / "capabilities.json")
    actual = {name: value["state"] for name, value in runtime["capabilities"].items()}
    declared: dict[str, str] = {}
    for group in packet["ownership"]["capability_groups"]:
        assert group["ownership"] in {"ohlryn-public", "vector-private-extension"}
        assert group["state"] in {"supported", "unsupported", "private-extension"}
        for capability in group["capabilities"]:
            assert capability not in declared
            declared[capability] = group["state"]

    # The packet is an immutable Phase 0 receipt. Later approved slices may
    # upgrade runtime capabilities; project them back to unsupported before
    # comparing with the historical baseline.
    phase0_runtime = dict(actual)
    upgraded_after_phase0 = {
        "loader.workspace",
        "strategy.callback.lifecycle",
        "strategy.callback.signals",
        "config.backtest_spec",
        "account.instrument",
        "calendar.trading",
        "cost.model",
        "data.candle_frame",
        "margin.cross",
        "margin.isolated",
        "backtest.event_driven",
        "report.run_artifact",
        "randomness.seeded",
        # Upgraded once the event-driven engine became the shipped runtime and
        # each callback group was observed firing on the benchmark cases.
        "strategy.callback.entry_control",
        "strategy.callback.risk_exit",
        "strategy.callback.position_adjustment",
        "strategy.callback.grid",
        "strategy.callback.ranking",
        # Upgraded once both modes learned to honour a limit order.
        "strategy.callback.orders",
        # Upgraded once the walk-forward producer landed: the engine no longer
        # only consumes a parameter schedule, it can produce one.
        "wfa.orchestration",
        "wfa.fitness.standard",
    }
    for capability in upgraded_after_phase0:
        phase0_runtime[capability] = "unsupported"
    # Cash margin was upgraded after phase 0 and then withdrawn: the runtime
    # that ran it is gone, and the one that remains refuses a cash account. It
    # is back where phase 0 left it rather than counted as an upgrade.
    phase0_runtime["margin.cash"] = "unsupported"
    # Capabilities the packet never declared, because the surface they name did
    # not exist at phase 0. A receipt cannot be asked about something that
    # landed after it was signed, so they leave the comparison rather than being
    # back-dated into it.
    introduced_after_phase0 = {"wfa.windows", "live.strategy_driver"}
    for capability in introduced_after_phase0:
        del phase0_runtime[capability]
    assert declared == phase0_runtime
    assert all(actual[capability] == "supported" for capability in introduced_after_phase0)
    assert declared["loader.workspace"] == "unsupported"
    assert all(actual[capability] == "supported" for capability in upgraded_after_phase0)
    for capability in (
        "backtest.event_driven",
        "report.run_artifact",
        "randomness.seeded",
    ):
        assert declared[capability] == "unsupported"
    for capability in (
        "wfa.fitness.ess",
        "wfa.neighbor_selection",
        "migration.vector_legacy_adapter",
        "strategy.production_catalog",
        "rust.strategy_backend",
    ):
        assert declared[capability] == "private-extension"

    for capability in ("config.backtest_spec", "account.instrument", "data.candle_frame"):
        notes = runtime["capabilities"][capability]["notes"]
        assert "backtest" in notes.lower()
        assert "unsupported" in notes.lower()
        assert any(word in notes.lower() for word in ("live", "account", "adapter"))

    kernel_items = {item["id"]: item for item in packet["acceptance_items"]}
    assert kernel_items["P0-09"]["implementation_level"] == "kernel-only"
    assert kernel_items["P0-11"]["implementation_level"] == (
        "signed-cost-kernel-contract-execution-deferred"
    )
    assert kernel_items["P0-12"]["implementation_level"] == "kernel-only"
    assert kernel_items["P0-17"]["implementation_level"] == "kernel-only"
    assert kernel_items["P0-18"]["implementation_level"] == "kernel-only"


def _matches_source_pattern(path: str, pattern: dict[str, str]) -> bool:
    if pattern["match"] == "exact":
        return path == pattern["pattern"]
    if pattern["match"] == "python-prefix":
        return path.startswith(pattern["pattern"]) and path.endswith(".py")
    raise AssertionError(f"unknown source ownership match: {pattern['match']}")


def test_every_ohlryn_python_source_has_one_public_owner_and_no_forbidden_import() -> None:
    ownership = _packet()["ownership"]
    patterns = ownership["public_source_patterns"] + [
        {
            "id": "indicators",
            "match": "exact",
            "pattern": "ohlryn/indicators.py",
            "owner": "ohlryn-public",
        },
        {
            "id": "domain-models",
            "match": "python-prefix",
            "pattern": "ohlryn/models/",
            "owner": "ohlryn-public",
        },
        {
            "id": "trading-calendar-runtime",
            "match": "exact",
            "pattern": "ohlryn/calendar.py",
            "owner": "ohlryn-public",
        },
        {
            "id": "shared-domain-validation",
            "match": "exact",
            "pattern": "ohlryn/_validation.py",
            "owner": "ohlryn-public",
        },
        {
            "id": "allocation-read-only-kernel",
            "match": "python-prefix",
            "pattern": "ohlryn/allocation/",
            "owner": "ohlryn-public",
        },
        {
            "id": "market-data-contracts",
            "match": "python-prefix",
            "pattern": "ohlryn/data/",
            "owner": "ohlryn-public",
        },
        {
            "id": "application-contracts",
            "match": "python-prefix",
            "pattern": "ohlryn/application/",
            "owner": "ohlryn-public",
        },
        {
            "id": "generic-validation-tools",
            "match": "python-prefix",
            "pattern": "ohlryn/validation/",
            "owner": "ohlryn-public",
        },
        {
            "id": "market-data-acquisition",
            "match": "python-prefix",
            "pattern": "ohlryn/acquisition/",
            "owner": "ohlryn-public",
        },
        {
            "id": "live-exchange-connectors",
            "match": "python-prefix",
            "pattern": "ohlryn/live/",
            "owner": "ohlryn-public",
        },
        {
            "id": "observation-server",
            "match": "python-prefix",
            "pattern": "ohlryn/server/",
            "owner": "ohlryn-public",
        },
        {
            "id": "walk-forward-contracts",
            "match": "python-prefix",
            "pattern": "ohlryn/wfa/",
            "owner": "ohlryn-public",
        },
    ]
    sources = sorted(path for path in (ROOT / "ohlryn").rglob("*.py") if path.is_file())
    assert sources
    for source in sources:
        relative = source.relative_to(ROOT).as_posix()
        matches = [pattern for pattern in patterns if _matches_source_pattern(relative, pattern)]
        assert len(matches) == 1, (relative, matches)
        assert matches[0]["owner"] == "ohlryn-public"

        tree = ast.parse(source.read_text(encoding="utf-8"), filename=relative)
        imports: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.append(node.module)
        for imported in imports:
            for prefix in ownership["forbidden_dependency_prefixes"]:
                assert imported != prefix and not imported.startswith(f"{prefix}."), (
                    relative,
                    imported,
                )

    for forbidden_root in ownership["forbidden_repository_roots"]:
        assert not (ROOT / forbidden_root).exists(), forbidden_root
    for forbidden_glob in ownership["forbidden_private_asset_globs"]:
        assert not list(ROOT.glob(forbidden_glob)), forbidden_glob
    assert ownership["dependency_direction"] == (
        "vector-private-extension -> ohlryn-public-contracts"
    )


def test_work_item_catalog_owns_actions_and_all_cross_views_reference_it() -> None:
    packet = _packet()
    ownership = packet["ownership"]
    work_items = packet["work_items"]
    work_item_ids = [item["id"] for item in work_items]
    assert len(work_item_ids) == len(set(work_item_ids))
    for item in work_items:
        assert isinstance(item["owner"], str) and item["owner"].strip()
        assert isinstance(item["target_phase"], str) and item["target_phase"].strip()
        assert isinstance(item["next_action"], str) and item["next_action"].strip()
    pattern_ids = [item["id"] for item in ownership["public_source_patterns"]]
    deferred_ids = [item["id"] for item in ownership["deferred_seams"]]
    assert len(pattern_ids) == len(set(pattern_ids))
    assert len(deferred_ids) == len(set(deferred_ids))
    private_ids = {item["id"] for item in ownership["private_extension_items"]}
    assert private_ids == {
        "rust-strategy-backend",
        "production-strategies-config-results",
        "ess-fitness",
        "neighbor-selection",
        "legacy-adapters",
    }
    for item in [*ownership["private_extension_items"], *ownership["deferred_seams"]]:
        assert set(item) == {"id", "work_item_id"}
        assert item["work_item_id"] in work_item_ids

    referenced_work_items = {
        item["work_item_id"] for item in packet["acceptance_items"] if item["status"] != "verified"
    }
    referenced_work_items.update(
        item["work_item_id"]
        for item in [*ownership["private_extension_items"], *ownership["deferred_seams"]]
    )
    assert referenced_work_items == set(work_item_ids)
    archived_work_items = {
        item["work_item_id"]
        for item in packet["transition"]["completed_phase0_slice_authorizations"]
    }
    assert archived_work_items.isdisjoint(work_item_ids)


def test_handoff_exposes_objective_closure_pending_authority_and_consumer_impact() -> None:
    packet = _packet()
    handoff = HANDOFF_PATH.read_text(encoding="utf-8")
    assert handoff.splitlines()[2] == (
        "**PHASE 0 OBJECTIVE READY — PHASE 1 AWAITS OWNER APPROVAL**"
    )
    for heading in (
        "## Transition Verdict",
        "## Audited Closure Truth",
        "## Verified Phase 0 Foundation",
        "## Deferred Work",
        "## Completed Phase 0 Authorizations",
        "## Phase 1 Owner Gate",
        "## Review Surface",
        "## Rollback and Consumer Impact",
        "## Next Step",
    ):
        assert heading in handoff

    transition = packet["transition"]
    phase1 = transition["phase1_transition_gate"]
    summary = _markdown_bullet_map(_markdown_section(handoff, "Transition Verdict"))
    assert summary == {
        "Objective state": "`ready`",
        "Verified items": "`15`",
        "Deferred items": "`5`",
        "Blocker IDs": "none",
        "Audited through SHA": f"`{packet['audited_through_sha']}`",
        "Checkpoint digest": f"`{packet['checkpoint_binding']['digest']}`",
        "Dependency direction": f"`{packet['ownership']['dependency_direction']}`",
        "Phase 1 gate eligibility": "`eligible`",
        "Phase 1 gate status": "`pending`",
        "Phase 1 issuance sequence": "`1`",
        "Phase 1 resume token": f"`{phase1['issued_resume_token']}`",
        "Transition state": "`awaiting-human-approval`",
    }

    normalized = " ".join(handoff.split())
    for fact in (
        "PHASE 0 OBJECTIVE READY — PHASE 1 AWAITS OWNER APPROVAL",
        "15 verified / 5 deferred / 0 blocker",
        "`WI-PRIVATE-LEGACY-ADAPTERS`",
        "public cash/cross/isolated/mark/liquidation semantics are already verified",
        "No Slice 0.7 product evidence is claimed",
        "historical evidence only and cannot authorize Phase 1",
        "stale `recommended_next_slice` projection has therefore been retired",
        "`phase0-0.8-approval-20260719`",
        "`phase0-0.8-approval-seq2-20260719`",
        "false-DONE commit `6a4c8ea`",
        "`checkpoint_correction` remains unchanged",
        "Agents, verifiers, and repository editors cannot self-approve",
        "No runtime capability state is upgraded",
        "No vector-backtester consumer changed",
        "Rust backend",
        "NaN",
        "Infinity",
    ):
        assert fact in normalized
    assert "PHASE 1 APPROVED" not in handoff
    assert _markdown_ordered_steps(_markdown_section(handoff, "Phase 1 Owner Gate")) == [
        "Add the human decision to the Work Brief progress note.",
        "Add a repository packet commit carrying the structured `decision_ref` and terminal event.",
    ]


def test_leak_inventory_is_bounded_and_requires_manual_semantic_review() -> None:
    packet = _packet()
    leak_scope = packet["ownership"]["leak_review"]
    assert leak_scope["automated_scope"] == "bounded"
    assert leak_scope["manual_semantic_diff_required"] is True
    assert leak_scope["manual_owner"]
    ownership_item = next(item for item in packet["acceptance_items"] if item["id"] == "P0-20")
    assert ownership_item["implementation_level"] == (
        "bounded-automated-scan-plus-manual-semantic-review"
    )


def test_packet_is_repo_audit_data_not_a_packaged_runtime_resource() -> None:
    """The packet is audit data for this repository, not something the wheel ships.

    Checked against what decides it -- the build backend's own inclusion
    settings -- rather than against the whole file. Reading the file for the
    substring "docs" also matched the optional dependency group that installs
    the documentation toolchain, which packages nothing and lives in a section
    the build backend never consults for file inclusion.
    """

    import tomllib

    # 이 패킷은 감사 기록이지 문서가 아니다. `docs/`는 공개 사이트가 빌드되는
    # 곳이라, 프로젝트의 내부 전환 상태가 거기 있으면 그대로 발행된다.
    assert PACKET_PATH.relative_to(ROOT).parts[0] == "audit"
    assert HANDOFF_PATH.relative_to(ROOT).parts[0] == "audit"

    manifest = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    build = manifest.get("tool", {}).get("hatch", {}).get("build", {})
    inclusions = [
        entry
        for key in ("include", "artifacts", "force-include", "only-include")
        for entry in _flatten(build.get(key, []))
    ]
    for target in build.get("targets", {}).values():
        for key in ("include", "artifacts", "force-include", "only-include"):
            inclusions.extend(_flatten(target.get(key, [])))

    assert not [entry for entry in inclusions if "docs" in entry], inclusions


def _flatten(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [str(item) for item in value]
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return []

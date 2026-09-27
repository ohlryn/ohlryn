"""Reference refresh decision logic -- ported from Vector's own
``tests/scripts/test_native_reference.py``, which already tested these
scenarios deterministically without touching Vector-specific code (the
function under test never did either). Only the import path changes.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime

import pytest
from _bot_configs import bot

from ohlryn.application.reference.producer import (
    ReferenceRefreshContext,
    assess_reference_producer,
    plan_reference_refresh,
    refresh_bot,
)


def _producer(strategy_revision: str = "strategy-a") -> dict:
    payload = {
        "schema_version": 1,
        "ohlryn_engine_version": "a" * 64,
        "reference_runner_version": "b" * 64,
        "strategy_source_fingerprint": strategy_revision,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return {**payload, "fingerprint": hashlib.sha256(encoded.encode()).hexdigest()}


def test_automatic_reference_refresh_refuses_a_source_without_public_approval(
    tmp_path,
) -> None:
    document = bot()
    document["data"]["exchange"] = "databento"
    document["venue"]["exchange"] = "databento"
    strategy_id = document["strategies"][0]["id"]
    reference_dir = tmp_path / "reference"

    outcomes = refresh_bot(
        document,
        "paid-source-bot",
        reference_dir,
        config_root=tmp_path,
        as_of=datetime(2026, 9, 27, tzinfo=UTC),
        producers={strategy_id: _producer()},
    )

    assert outcomes == {strategy_id: False}
    failure = json.loads((reference_dir / f"{strategy_id}.failure.json").read_text())
    assert "automatic acquisition refuses source 'databento'" in failure["reason"]


def test_hourly_cadence_waits_for_grace_then_becomes_due() -> None:
    artifact = {
        "identity": {"fingerprint": "identity"},
        "producer": {"fingerprint": "producer"},
        "data_end": "2026-09-21T11:00:00+00:00",
        "refresh": {"cadence_slot": "2026-09-21T11:00:00+00:00", "input_fingerprint": "input"},
    }
    base = {
        "runtime_id": "bybit-flat",
        "strategy_id": "flat",
        "primary_timeframe": "15m",
        "expected_identity": artifact["identity"],
        "expected_producer": artifact["producer"],
        "current_artifact": artifact,
    }

    waiting = plan_reference_refresh(
        ReferenceRefreshContext(as_of=datetime(2026, 9, 21, 12, 4, 59, tzinfo=UTC), **base)
    )
    due = plan_reference_refresh(
        ReferenceRefreshContext(as_of=datetime(2026, 9, 21, 12, 5, tzinfo=UTC), **base)
    )

    assert (waiting.mode, waiting.reason) == ("skip", "SKIP_NOT_DUE")
    assert (due.mode, due.reason) == ("full", "FULL_DUE")


@pytest.mark.parametrize(
    ("field", "expected_reason"),
    [
        ("expected_identity", "FULL_IDENTITY_MISMATCH"),
        ("expected_producer", "FULL_PRODUCER_MISMATCH"),
    ],
)
def test_identity_and_producer_mismatch_force_full_before_cadence(
    field: str, expected_reason: str
) -> None:
    artifact = {
        "identity": {"fingerprint": "identity"},
        "producer": {"fingerprint": "producer"},
        "data_end": "2026-09-21T11:00:00+00:00",
        "refresh": {"cadence_slot": "2026-09-21T11:00:00+00:00", "input_fingerprint": "input"},
    }
    base = {
        "runtime_id": "bybit-flat",
        "strategy_id": "flat",
        "primary_timeframe": "15m",
        "as_of": datetime(2026, 9, 21, 12, 5, tzinfo=UTC),
        "expected_identity": artifact["identity"],
        "expected_producer": artifact["producer"],
        "current_artifact": artifact,
    }
    base[field] = {"fingerprint": "something-else"}

    plan = plan_reference_refresh(ReferenceRefreshContext(**base))

    assert (plan.mode, plan.reason) == ("full", expected_reason)


def test_legacy_artifact_without_producer_is_rebuilt_once() -> None:
    artifact = {
        "identity": {"fingerprint": "identity"},
        "data_end": "2026-09-21T11:00:00+00:00",
        "refresh": {"cadence_slot": "2026-09-21T11:00:00+00:00"},
    }
    plan = plan_reference_refresh(
        ReferenceRefreshContext(
            runtime_id="bybit-flat",
            strategy_id="flat",
            primary_timeframe="15m",
            as_of=datetime(2026, 9, 21, 12, 5, tzinfo=UTC),
            expected_identity=artifact["identity"],
            expected_producer={"fingerprint": "producer"},
            current_artifact=artifact,
        )
    )

    assert (plan.mode, plan.reason) == ("full", "FULL_PRODUCER_MISMATCH")


@pytest.mark.parametrize("cadence_slot", ["2026-09-21T11:00:00+00:00", "not-a-timestamp"])
def test_invalid_refresh_metadata_rebuilds_instead_of_skipping_or_failing(
    cadence_slot: str,
) -> None:
    artifact = {
        "identity": {"fingerprint": "identity"},
        "producer": {"fingerprint": "producer"},
        "data_end": "2026-09-21T11:00:00+00:00",
        "refresh": {}
        if cadence_slot == "2026-09-21T11:00:00+00:00"
        else {"cadence_slot": cadence_slot},
    }
    # The first parametrization has valid refresh metadata but with no
    # cadence_slot key at all -- a legacy shape -- the second has a malformed
    # value. Both must rebuild rather than crash or silently skip.
    plan = plan_reference_refresh(
        ReferenceRefreshContext(
            runtime_id="bybit-flat",
            strategy_id="flat",
            primary_timeframe="15m",
            as_of=datetime(2026, 9, 21, 12, 5, tzinfo=UTC),
            expected_identity=artifact["identity"],
            expected_producer=artifact["producer"],
            current_artifact=artifact,
        )
    )

    assert (plan.mode, plan.reason) == ("full", "FULL_REFRESH_METADATA_INVALID")


def test_planner_resumes_when_a_checkpoint_is_available_and_audits_when_due() -> None:
    artifact = {
        "identity": {"fingerprint": "identity"},
        "producer": {"fingerprint": "producer"},
        "data_end": "2026-09-21T11:00:00+00:00",
        "refresh": {
            "cadence_slot": "2026-09-21T11:00:00+00:00",
            "input_fingerprint": "old-input",
            "checkpoint_available": True,
        },
    }
    base = {
        "runtime_id": "bybit-flat",
        "strategy_id": "flat",
        "primary_timeframe": "15m",
        "as_of": datetime(2026, 9, 21, 12, 5, tzinfo=UTC),
        "expected_identity": artifact["identity"],
        "expected_producer": artifact["producer"],
        "current_artifact": artifact,
        "target_data_end": datetime(2026, 9, 21, 12, 0, tzinfo=UTC),
        "input_fingerprint": "new-input",
    }

    resumed = plan_reference_refresh(ReferenceRefreshContext(**base))
    audited = plan_reference_refresh(ReferenceRefreshContext(**{**base, "audit_required": True}))

    assert (resumed.mode, resumed.reason) == ("resume", "RESUME_DUE")
    assert (audited.mode, audited.reason) == ("full", "AUDIT_DUE")


def test_resumes_on_same_data_end_with_a_changed_input_fingerprint() -> None:
    artifact = {
        "identity": {"fingerprint": "identity"},
        "producer": {"fingerprint": "producer"},
        "data_end": "2026-09-21T11:00:00+00:00",
        "refresh": {
            "cadence_slot": "2026-09-21T11:00:00+00:00",
            "input_fingerprint": "old-input",
            "checkpoint_available": True,
        },
    }
    plan = plan_reference_refresh(
        ReferenceRefreshContext(
            runtime_id="bybit-flat",
            strategy_id="flat",
            primary_timeframe="15m",
            as_of=datetime(2026, 9, 21, 12, 5, tzinfo=UTC),
            expected_identity=artifact["identity"],
            expected_producer=artifact["producer"],
            current_artifact=artifact,
            target_data_end=datetime(2026, 9, 21, 11, 0, tzinfo=UTC),
            input_fingerprint="new-input",
        )
    )

    assert (plan.mode, plan.reason) == ("resume", "RESUME_INPUT_CHANGED")


def test_unchanged_input_skips_unless_an_audit_is_due() -> None:
    artifact = {
        "identity": {"fingerprint": "identity"},
        "producer": {"fingerprint": "producer"},
        "data_end": "2026-09-21T11:00:00+00:00",
        "refresh": {"cadence_slot": "2026-09-21T11:00:00+00:00", "input_fingerprint": "same-input"},
    }
    base = {
        "runtime_id": "bybit-flat",
        "strategy_id": "flat",
        "primary_timeframe": "15m",
        "as_of": datetime(2026, 9, 21, 12, 5, tzinfo=UTC),
        "expected_identity": artifact["identity"],
        "expected_producer": artifact["producer"],
        "current_artifact": artifact,
        "target_data_end": datetime(2026, 9, 21, 11, 0, tzinfo=UTC),
        "input_fingerprint": "same-input",
    }

    skipped = plan_reference_refresh(ReferenceRefreshContext(**base))
    audited = plan_reference_refresh(ReferenceRefreshContext(**{**base, "audit_required": True}))

    assert (skipped.mode, skipped.reason) == ("skip", "SKIP_UNCHANGED")
    assert (audited.mode, audited.reason) == ("full", "AUDIT_DUE")


def test_assess_reference_producer_rejects_absent_malformed_or_stale_evidence() -> None:
    expected = _producer("strategy-a")

    assert assess_reference_producer({"producer": expected}, expected) == ("available", None)
    assert assess_reference_producer({}, expected) == ("mismatch", "reference-producer-mismatch")
    assert assess_reference_producer({"producer": _producer("strategy-b")}, expected) == (
        "mismatch",
        "reference-producer-mismatch",
    )
    tampered = {**expected, "fingerprint": "0" * 64}
    assert assess_reference_producer({"producer": tampered}, expected) == (
        "mismatch",
        "reference-producer-mismatch",
    )

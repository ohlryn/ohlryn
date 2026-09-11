"""Durable runtime safety-control, separate from economic risk policy."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ohlryn.application.live.errors import SafetyTransitionError
from ohlryn.application.live.safety import (
    SAFETY_LOCK_FILE,
    UNINITIALIZED_INCIDENT_ID,
    FileSafetyRepository,
    SafetyArtifactStatus,
    SafetyStateName,
)


async def test_missing_state_is_fail_closed_until_explicitly_rearmed(tmp_path: Path) -> None:
    """주문 가능 runtime도 safety 원장이 없으면 명시적 operator arm 전에는 닫혀 있다."""

    repository = FileSafetyRepository(tmp_path / "runtime")

    missing = await repository.status()

    assert missing.artifact_status is SafetyArtifactStatus.MISSING
    assert missing.state is SafetyStateName.ENTRY_HALTED
    assert missing.incident_id == UNINITIALIZED_INCIDENT_ID
    assert not missing.exposure_allowed
    assert not (tmp_path / "runtime" / "safety.json").exists()

    running = await repository.rearm(UNINITIALIZED_INCIDENT_ID)

    assert running.artifact_status is SafetyArtifactStatus.AVAILABLE
    assert running.state is SafetyStateName.RUNNING
    assert running.revision == 1
    assert running.incident_id is None
    assert running.exposure_allowed


async def test_safety_document_stays_group_readable_across_atomic_replaces(
    tmp_path: Path,
) -> None:
    """별도 observer principal은 safety 원장을 읽되 process lock은 열 수 없다."""

    repository = FileSafetyRepository(tmp_path / "runtime")
    previous_umask = os.umask(0o077)
    try:
        await repository.rearm(UNINITIALIZED_INCIDENT_ID)
        assert stat.S_IMODE(repository.path.stat().st_mode) == 0o640

        await repository.halt(
            occurred_at=datetime(2026, 9, 11, 5, 30, tzinfo=UTC),
            trigger="manual",
            source="operator-cli",
            reason="operator requested an entry halt",
        )
        assert stat.S_IMODE(repository.path.stat().st_mode) == 0o640
    finally:
        os.umask(previous_umask)

    lock_path = repository.path.with_name(SAFETY_LOCK_FILE)
    assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600


async def test_rearm_must_name_the_latest_persisted_incident(tmp_path: Path) -> None:
    """오래된 operator 요청은 그 뒤에 발생한 halt를 지울 수 없다."""

    repository = FileSafetyRepository(tmp_path / "runtime")
    first = await repository.halt(
        occurred_at=datetime(2026, 8, 28, 1, 0, tzinfo=UTC),
        trigger="manual",
        source="operator-cli",
        reason="operator requested an entry halt",
    )
    second = await repository.halt(
        occurred_at=datetime(2026, 8, 28, 1, 1, tzinfo=UTC),
        trigger="order-command-refusals",
        source="live-runner",
        reason="order commands were refused consecutively",
    )

    assert first.state is SafetyStateName.ENTRY_HALTED
    assert first.revision == 1
    assert second.revision == 2
    assert second.incident_id != first.incident_id

    with pytest.raises(SafetyTransitionError, match="stale safety incident"):
        await repository.rearm(first.incident_id or "")

    running = await repository.rearm(second.incident_id or "")
    assert running.state is SafetyStateName.RUNNING
    assert running.revision == 3


async def test_corrupt_state_stays_observable_and_cannot_be_rearmed(tmp_path: Path) -> None:
    """손상 원장을 running으로 고쳐 쓰면 손상이 신규 노출 권한으로 바뀐다."""

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    path = runtime / "safety.json"
    path.write_text('{"schema_version": 1,', encoding="utf-8")
    repository = FileSafetyRepository(runtime)

    status = await repository.status()

    assert status.artifact_status is SafetyArtifactStatus.CORRUPT
    assert status.state is SafetyStateName.ENTRY_HALTED
    assert not status.exposure_allowed
    with pytest.raises(SafetyTransitionError, match="cannot replace"):
        await repository.rearm(UNINITIALIZED_INCIDENT_ID)
    assert path.read_text(encoding="utf-8") == '{"schema_version": 1,'


async def test_out_of_range_timestamp_is_observable_as_corrupt(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    document = {
        "schema_version": 1,
        "revision": 1,
        "state": "entry-halted",
        "incident_id": "incident",
        "occurred_at": "0001-01-01T00:00:00+23:59",
        "trigger": "manual",
        "source": "operator-cli",
        "reason": "operator requested an entry halt",
    }
    (runtime / "safety.json").write_text(json.dumps(document), encoding="utf-8")

    status = await FileSafetyRepository(runtime).status()

    assert status.artifact_status is SafetyArtifactStatus.CORRUPT
    assert status.state is SafetyStateName.ENTRY_HALTED
    assert not status.exposure_allowed


async def test_unsupported_state_is_fail_closed_and_not_repaired(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    path = runtime / "safety.json"
    document = {
        "schema_version": 2,
        "revision": 7,
        "state": "running",
        "incident_id": None,
        "occurred_at": None,
        "trigger": None,
        "source": None,
        "reason": None,
    }
    path.write_text(json.dumps(document), encoding="utf-8")

    status = await FileSafetyRepository(runtime).status()

    assert status.artifact_status is SafetyArtifactStatus.UNSUPPORTED
    assert status.state is SafetyStateName.ENTRY_HALTED
    assert not status.exposure_allowed


async def test_future_state_with_added_fields_is_classified_as_unsupported(
    tmp_path: Path,
) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    document = {
        "schema_version": 2,
        "revision": 7,
        "state": "running",
        "incident_id": None,
        "occurred_at": None,
        "trigger": None,
        "source": None,
        "reason": None,
        "future_field": "defined by schema v2",
    }
    (runtime / "safety.json").write_text(json.dumps(document), encoding="utf-8")

    status = await FileSafetyRepository(runtime).status()

    assert status.artifact_status is SafetyArtifactStatus.UNSUPPORTED
    assert not status.exposure_allowed


async def test_concurrent_halts_keep_every_revision_under_the_process_lock(
    tmp_path: Path,
) -> None:
    repository = FileSafetyRepository(tmp_path / "runtime")

    results = await asyncio.gather(
        *(
            repository.halt(
                trigger="manual",
                source="test-operator",
                reason=f"incident {index}",
                occurred_at=datetime(2026, 8, 28, 2, index, tzinfo=UTC),
            )
            for index in range(12)
        )
    )

    assert sorted(result.revision for result in results if result.revision is not None) == list(
        range(1, 13)
    )
    assert (await repository.status()).revision == 12


async def test_a_failed_atomic_replace_keeps_the_previous_safety_state(tmp_path: Path) -> None:
    repository = FileSafetyRepository(tmp_path / "runtime")
    running = await repository.rearm(UNINITIALIZED_INCIDENT_ID)
    before = repository.path.read_text(encoding="utf-8")
    original = FileSafetyRepository._replace

    def fail_replace(self, temporary: Path) -> None:
        raise OSError("power cut")

    FileSafetyRepository._replace = fail_replace  # type: ignore[method-assign]
    try:
        with pytest.raises(OSError, match="power cut"):
            await repository.halt(
                trigger="manual",
                source="operator-cli",
                reason="operator requested an entry halt",
            )
    finally:
        FileSafetyRepository._replace = original  # type: ignore[method-assign]

    assert running.state is SafetyStateName.RUNNING
    assert repository.path.read_text(encoding="utf-8") == before
    assert not list((tmp_path / "runtime").glob("*.tmp"))

"""Durable runtime safety-control, separate from economic risk policy."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest
from _safety_state import RUNNING_STATE, raw_safety_state, write_safety_state

from ohlryn.application.live.errors import SafetyTransitionError
from ohlryn.application.live.safety import (
    UNINITIALIZED_INCIDENT_ID,
    LedgerSafetyRepository,
    SafetyArtifactStatus,
    SafetyStateName,
)


async def test_missing_state_is_fail_closed_until_explicitly_rearmed(tmp_path: Path) -> None:
    """주문 가능 runtime도 safety 원장이 없으면 명시적 operator arm 전에는 닫혀 있다."""

    repository = LedgerSafetyRepository(tmp_path / "runtime")

    missing = await repository.status()

    assert missing.artifact_status is SafetyArtifactStatus.MISSING
    assert missing.state is SafetyStateName.ENTRY_HALTED
    assert missing.incident_id == UNINITIALIZED_INCIDENT_ID
    assert not missing.exposure_allowed
    # Reading did not create the ledger. A runtime directory named by mistake
    # does not quietly gain one.
    assert not (tmp_path / "runtime" / "trades.db").exists()

    running = await repository.rearm(UNINITIALIZED_INCIDENT_ID)

    assert running.artifact_status is SafetyArtifactStatus.AVAILABLE
    assert running.state is SafetyStateName.RUNNING
    assert running.revision == 1
    assert running.incident_id is None
    assert running.exposure_allowed


async def test_the_latch_lives_in_the_ledger_behind_a_private_process_lock(
    tmp_path: Path,
) -> None:
    """상태는 원장 안에 있고, 밖에 남는 파일은 그 전이를 줄 세우는 락 하나다."""

    runtime = tmp_path / "runtime"
    repository = LedgerSafetyRepository(runtime)
    previous_umask = os.umask(0o077)
    try:
        await repository.rearm(UNINITIALIZED_INCIDENT_ID)
        await repository.halt(
            occurred_at=datetime(2026, 9, 11, 5, 30, tzinfo=UTC),
            trigger="manual",
            source="operator-cli",
            reason="operator requested an entry halt",
        )
    finally:
        os.umask(previous_umask)

    assert json.loads(raw_safety_state(runtime) or "")["state"] == "entry-halted"
    assert not (runtime / "safety.json").exists()
    assert stat.S_IMODE(repository.lock_path.stat().st_mode) == 0o600
    assert repository.lock_path.stat().st_size == 0


async def test_rearm_must_name_the_latest_persisted_incident(tmp_path: Path) -> None:
    """오래된 operator 요청은 그 뒤에 발생한 halt를 지울 수 없다."""

    repository = LedgerSafetyRepository(tmp_path / "runtime")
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
    write_safety_state(runtime, '{"schema_version": 1,')
    repository = LedgerSafetyRepository(runtime)

    status = await repository.status()

    assert status.artifact_status is SafetyArtifactStatus.CORRUPT
    assert status.state is SafetyStateName.ENTRY_HALTED
    assert not status.exposure_allowed
    with pytest.raises(SafetyTransitionError, match="cannot replace"):
        await repository.rearm(UNINITIALIZED_INCIDENT_ID)
    assert raw_safety_state(runtime) == '{"schema_version": 1,'


async def test_out_of_range_timestamp_is_observable_as_corrupt(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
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
    write_safety_state(runtime, json.dumps(document))

    status = await LedgerSafetyRepository(runtime).status()

    assert status.artifact_status is SafetyArtifactStatus.CORRUPT
    assert status.state is SafetyStateName.ENTRY_HALTED
    assert not status.exposure_allowed


async def test_unsupported_state_is_fail_closed_and_not_repaired(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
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
    write_safety_state(runtime, json.dumps(document))

    status = await LedgerSafetyRepository(runtime).status()

    assert status.artifact_status is SafetyArtifactStatus.UNSUPPORTED
    assert status.state is SafetyStateName.ENTRY_HALTED
    assert not status.exposure_allowed


async def test_future_state_with_added_fields_is_classified_as_unsupported(
    tmp_path: Path,
) -> None:
    runtime = tmp_path / "runtime"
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
    write_safety_state(runtime, json.dumps(document))

    status = await LedgerSafetyRepository(runtime).status()

    assert status.artifact_status is SafetyArtifactStatus.UNSUPPORTED
    assert not status.exposure_allowed


async def test_concurrent_halts_keep_every_revision_under_the_process_lock(
    tmp_path: Path,
) -> None:
    repository = LedgerSafetyRepository(tmp_path / "runtime")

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


async def test_a_failed_write_keeps_the_previous_safety_state(tmp_path: Path) -> None:
    """전이가 실패하면 이전 상태 그대로다. 반쯤 적용된 래치는 없다."""

    runtime = tmp_path / "runtime"
    repository = LedgerSafetyRepository(runtime)
    running = await repository.rearm(UNINITIALIZED_INCIDENT_ID)
    before = raw_safety_state(runtime)
    original = LedgerSafetyRepository._connect

    def fail_connect(self) -> sqlite3.Connection:
        raise sqlite3.OperationalError("power cut")

    LedgerSafetyRepository._connect = fail_connect  # type: ignore[method-assign]
    try:
        with pytest.raises(sqlite3.OperationalError, match="power cut"):
            await repository.halt(
                trigger="manual",
                source="operator-cli",
                reason="operator requested an entry halt",
            )
    finally:
        LedgerSafetyRepository._connect = original  # type: ignore[method-assign]

    assert running.state is SafetyStateName.RUNNING
    assert raw_safety_state(runtime) == before
    assert (await repository.status()).state is SafetyStateName.RUNNING


async def test_a_transition_leaves_the_operator_pause_flag_where_it_is(tmp_path: Path) -> None:
    """래치와 운영자 일시정지가 이제 같은 테이블에 산다. 한쪽이 다른 쪽을 지우면 안 된다."""

    from ohlryn.application.live.control import ControlStore

    runtime = tmp_path / "runtime"
    control = ControlStore(runtime)
    control.set_paused(True)
    repository = LedgerSafetyRepository(runtime)

    await repository.rearm(UNINITIALIZED_INCIDENT_ID)
    halted = await repository.halt(
        trigger="manual",
        source="operator-cli",
        reason="operator requested an entry halt",
    )

    assert halted.state is SafetyStateName.ENTRY_HALTED
    assert control.status()["paused"] is True


async def test_a_transition_works_against_a_ledger_that_already_has_the_table(
    tmp_path: Path,
) -> None:
    """스키마는 없을 때만 만든다. 이미 있는 원장에서도 전이는 그대로 된다."""

    runtime = tmp_path / "runtime"
    write_safety_state(runtime, RUNNING_STATE)
    repository = LedgerSafetyRepository(runtime)

    halted = await repository.halt(
        trigger="order-command-refusals",
        source="live-runner",
        reason="order commands were refused consecutively",
    )

    assert halted.state is SafetyStateName.ENTRY_HALTED
    assert halted.revision == 2
    assert (await repository.status()).incident_id == halted.incident_id

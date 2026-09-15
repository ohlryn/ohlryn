"""Public live observation snapshots preserve absence instead of inventing health."""

import json
import sqlite3
from datetime import UTC, datetime

import pytest

from ohlryn.application.live.observation import (
    Availability,
    AvailabilityReason,
    LiveObservationReader,
    ProcessStatus,
    RunCounters,
    RuntimeObservationRecorder,
)
from ohlryn.application.live.persistence import FileExecutionRepository, JsonlEventSink
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.live import (
    ExecutionCheckpoint,
    ExecutionEvent,
    ExecutionEventKind,
    ExecutionEventSeverity,
    ExecutionOrderRole,
    ExecutionOrderSnapshot,
    ExecutionStatus,
    OrderSide,
    PositionReconciliationKind,
    StrategyRisk,
)
from ohlryn.models.trade import OrderType, PositionSide, Trade


async def test_an_absent_runtime_is_one_public_unavailable_snapshot(tmp_path) -> None:
    runtime = tmp_path / "not-created"
    captured_at = datetime(2026, 8, 27, 5, 30, tzinfo=UTC)

    snapshot = await LiveObservationReader(runtime).snapshot(captured_at=captured_at)

    assert snapshot.captured_at == captured_at
    assert snapshot.revision == "unavailable:runtime-missing"
    for section in (
        snapshot.process,
        snapshot.orders,
        snapshot.strategies,
        snapshot.evidence,
    ):
        assert section.availability is Availability.UNAVAILABLE
        assert section.reason is AvailabilityReason.RUNTIME_MISSING
        assert section.value is None
    assert not runtime.exists()


async def test_an_existing_runtime_without_observation_never_looks_idle_or_healthy(
    tmp_path,
) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()

    snapshot = await LiveObservationReader(runtime).snapshot()

    assert snapshot.revision == "unavailable:observation-not-recorded"
    for section in (
        snapshot.process,
        snapshot.orders,
        snapshot.strategies,
        snapshot.evidence,
    ):
        assert section.availability is Availability.UNKNOWN
        assert section.reason is AvailabilityReason.OBSERVATION_NOT_RECORDED
        assert section.value is None


async def test_a_completed_tick_is_a_durable_public_process_observation(tmp_path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    recorder = RuntimeObservationRecorder(runtime, run_id="run-1")
    started_at = datetime(2026, 8, 27, 5, 30, tzinfo=UTC)
    tick_at = datetime(2026, 8, 27, 5, 30, 5, tzinfo=UTC)

    await recorder.started(
        at=started_at,
        orders_enabled=False,
        tick_interval_seconds=5,
    )
    await recorder.running(at=started_at)
    await recorder.tick_started(at=tick_at)
    await recorder.tick_completed(
        at=tick_at,
        counters=RunCounters(refused=2, limit_breaches=3),
    )
    snapshot = await LiveObservationReader(runtime).snapshot(captured_at=tick_at)

    assert snapshot.revision == "run-1:4"
    assert snapshot.process.availability is Availability.AVAILABLE
    process = snapshot.process.value
    assert process is not None
    assert process.status is ProcessStatus.RUNNING
    assert process.started_at == started_at
    assert process.last_tick_at == tick_at
    assert process.orders_enabled is False
    assert process.ticks == 1
    assert snapshot.evidence.value is not None
    assert snapshot.evidence.value.refused == 2
    assert snapshot.evidence.value.limit_breaches == 3
    for section in (snapshot.orders, snapshot.strategies):
        assert section.availability is Availability.UNKNOWN
        assert section.reason is AvailabilityReason.ARTIFACT_NOT_RECORDED


async def test_a_failed_observation_replace_invalidates_the_previous_public_guard(
    tmp_path, monkeypatch
) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    at = datetime(2026, 8, 27, 5, 30, tzinfo=UTC)
    recorder = RuntimeObservationRecorder(runtime, run_id="failed-replace")
    await recorder.started(at=at, orders_enabled=False, tick_interval_seconds=5)

    def refuse_replace(source, destination) -> None:
        raise OSError("observation replace unavailable")

    monkeypatch.setattr("ohlryn.application.live.observation.os.replace", refuse_replace)
    with pytest.raises(OSError, match="replace unavailable"):
        await recorder.running(at=at)

    snapshot = await LiveObservationReader(runtime).snapshot(captured_at=at)
    assert snapshot.process.availability is Availability.UNKNOWN
    assert snapshot.process.reason is AvailabilityReason.OBSERVATION_NOT_RECORDED


async def test_a_corrupt_observation_is_publicly_unavailable_without_its_bytes(tmp_path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "observation.json").write_text("account=secret-value", encoding="utf-8")

    snapshot = await LiveObservationReader(runtime).snapshot()

    assert snapshot.revision == "unavailable:artifact-corrupt"
    for section in (
        snapshot.process,
        snapshot.orders,
        snapshot.strategies,
        snapshot.evidence,
    ):
        assert section.availability is Availability.UNAVAILABLE
        assert section.reason is AvailabilityReason.ARTIFACT_CORRUPT
        assert section.value is None
    assert "secret-value" not in repr(snapshot)


async def test_an_unknown_observation_version_is_unsupported_not_corrupt(tmp_path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "observation.json").write_text(
        json.dumps({"version": 99, "private_config": "must-not-escape"}),
        encoding="utf-8",
    )

    snapshot = await LiveObservationReader(runtime).snapshot()

    assert snapshot.revision == "unavailable:artifact-unsupported"
    assert snapshot.process.reason is AvailabilityReason.ARTIFACT_UNSUPPORTED
    assert snapshot.process.availability is Availability.UNAVAILABLE
    assert "must-not-escape" not in repr(snapshot)


@pytest.mark.parametrize("version", (None, True, "1"))
async def test_a_missing_or_malformed_observation_version_is_corrupt(tmp_path, version) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    document = {"private_config": "must-not-escape"}
    if version is not None:
        document["version"] = version
    (runtime / "observation.json").write_text(json.dumps(document), encoding="utf-8")

    snapshot = await LiveObservationReader(runtime).snapshot()

    assert snapshot.process.availability is Availability.UNAVAILABLE
    assert snapshot.process.reason is AvailabilityReason.ARTIFACT_CORRUPT
    assert "must-not-escape" not in repr(snapshot)


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("started_at", "2026-08-27T05:30:00"),
        ("tick_interval_seconds", float("nan")),
        ("ticks", -1),
        ("run_id", "private/account"),
        ("revision", -1),
    ),
)
async def test_semantically_invalid_observation_values_are_corrupt(tmp_path, field, value) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    at = datetime(2026, 8, 27, 5, 30, tzinfo=UTC)
    recorder = RuntimeObservationRecorder(runtime, run_id="invalid-values")
    await recorder.started(at=at, orders_enabled=False, tick_interval_seconds=5)
    await recorder.running(at=at)
    path = runtime / "observation.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document[field] = value
    path.write_text(json.dumps(document), encoding="utf-8")

    snapshot = await LiveObservationReader(runtime).snapshot(captured_at=at)

    assert snapshot.process.availability is Availability.UNAVAILABLE
    assert snapshot.process.reason is AvailabilityReason.ARTIFACT_CORRUPT


async def test_an_in_progress_tick_no_longer_hides_artifacts_that_are_whole(tmp_path) -> None:
    """틱 중이라는 사실만으로 읽을 수 있는 artifact를 가리지 않는다.

    가리던 규칙은 찢긴 읽기를 **관측**한 것이 아니라 **예측**했다. 체크포인트는
    rename으로 교체되고 원장은 트랜잭션이며 이벤트 로그는 자라기만 하므로, 틱이
    도는 동안에도 각각은 통째로 읽힌다. 실제로 런이 움직였는지는 아래의 재확인
    가드가 답한다.
    """

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    recorder = RuntimeObservationRecorder(runtime, run_id="run-2")
    at = datetime(2026, 8, 27, 5, 30, tzinfo=UTC)
    await recorder.started(at=at, orders_enabled=False, tick_interval_seconds=5)
    repository = FileExecutionRepository(runtime / "checkpoint.json")
    await repository.save_checkpoint(
        ExecutionCheckpoint(
            version=1,
            revision=7,
            saved_at=at,
            orders=(),
            unmatched_updates=(),
            pending_events=(),
            position_event_sequence=0,
        )
    )
    await recorder.running(at=at)
    await recorder.tick_started(at=at)

    snapshot = await LiveObservationReader(runtime).snapshot(captured_at=at)

    assert snapshot.revision == "run-2:3"
    assert snapshot.process.value is not None
    assert snapshot.process.value.status is ProcessStatus.UPDATING
    assert snapshot.orders.availability is Availability.AVAILABLE
    assert snapshot.orders.value == ()
    assert snapshot.evidence.availability is Availability.AVAILABLE


async def test_a_stopping_runtime_still_shows_what_it_recorded(tmp_path) -> None:
    """내려가는 중이 바로 보고 싶은 순간이다. 그때 섹션을 가리지 않는다."""

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    at = datetime(2026, 8, 27, 5, 30, tzinfo=UTC)
    recorder = RuntimeObservationRecorder(runtime, run_id="run-stopping")
    await recorder.started(at=at, orders_enabled=False, tick_interval_seconds=5)
    repository = FileExecutionRepository(runtime / "checkpoint.json")
    await repository.save_checkpoint(
        ExecutionCheckpoint(
            version=1,
            revision=7,
            saved_at=at,
            orders=(),
            unmatched_updates=(),
            pending_events=(),
            position_event_sequence=0,
        )
    )
    await recorder.running(at=at)
    await recorder.stopping(at=at)

    snapshot = await LiveObservationReader(runtime).snapshot(captured_at=at)

    assert snapshot.process.value is not None
    assert snapshot.process.value.status is ProcessStatus.STOPPING
    assert snapshot.orders.availability is Availability.AVAILABLE
    assert snapshot.evidence.availability is Availability.AVAILABLE


async def test_overlapping_updates_report_running_only_when_the_last_one_finishes(
    tmp_path,
) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    at = datetime(2026, 8, 27, 5, 30, tzinfo=UTC)
    recorder = RuntimeObservationRecorder(runtime, run_id="overlapping-updates")
    await recorder.started(at=at, orders_enabled=False, tick_interval_seconds=5)
    await recorder.running(at=at)
    await recorder.tick_started(at=at)
    await recorder.update_started(at=at)
    await recorder.tick_completed(at=at, counters=RunCounters())

    updating = await LiveObservationReader(runtime).snapshot(captured_at=at)

    assert updating.process.value is not None
    assert updating.process.value.status is ProcessStatus.UPDATING

    await recorder.update_completed(at=at, counters=RunCounters())
    completed = await LiveObservationReader(runtime).snapshot(captured_at=at)
    assert completed.process.value is not None
    assert completed.process.value.status is ProcessStatus.RUNNING
    assert completed.process.value.ticks == 1


async def test_a_recorded_empty_order_book_is_available_empty_not_unknown(tmp_path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    at = datetime(2026, 8, 27, 5, 30, tzinfo=UTC)
    recorder = RuntimeObservationRecorder(runtime, run_id="run-3")
    await recorder.started(at=at, orders_enabled=False, tick_interval_seconds=5)
    repository = FileExecutionRepository(runtime / "checkpoint.json")
    await repository.save_checkpoint(
        ExecutionCheckpoint(
            version=1,
            revision=7,
            saved_at=at,
            orders=(),
            unmatched_updates=(),
            pending_events=(),
            position_event_sequence=0,
        )
    )
    await recorder.running(at=at)

    snapshot = await LiveObservationReader(runtime).snapshot(captured_at=at)

    assert snapshot.orders.availability is Availability.AVAILABLE
    assert snapshot.orders.reason is None
    assert snapshot.orders.value == ()


async def test_order_observation_keeps_logical_risk_separate_from_wire_reduce_only(
    tmp_path,
) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    at = datetime(2026, 8, 27, 5, 30, tzinfo=UTC)
    recorder = RuntimeObservationRecorder(runtime, run_id="order-risk")
    await recorder.started(at=at, orders_enabled=False, tick_interval_seconds=5)
    repository = FileExecutionRepository(runtime / "checkpoint.json")
    await repository.save_checkpoint(
        ExecutionCheckpoint(
            version=1,
            revision=7,
            saved_at=at,
            orders=(
                ExecutionOrderSnapshot(
                    client_order_id="strategy-a-close",
                    order_id="venue-1",
                    symbol="BTC/USDT:USDT",
                    side=OrderSide.SELL,
                    order_type=OrderType.MARKET,
                    amount=1.0,
                    price=None,
                    reduce_only=False,
                    role=ExecutionOrderRole.PRIMARY,
                    strategy_id="strategy-a",
                    status=ExecutionStatus.FILLED,
                    cumulative_filled_quantity=1.0,
                    cumulative_filled_quote=100.0,
                    average_fill_price=100.0,
                    created_at=at,
                    updated_at=at,
                    deadline=at,
                    cancel_requested_at=None,
                    last_fill_at=at,
                    event_sequence=2,
                    logical_risk=StrategyRisk.DECREASE,
                    tag="grid:1",
                ),
            ),
            unmatched_updates=(),
            pending_events=(),
            position_event_sequence=0,
        )
    )
    await recorder.running(at=at)

    snapshot = await LiveObservationReader(runtime).snapshot(captured_at=at)

    assert snapshot.orders.value is not None
    (order,) = snapshot.orders.value
    assert order.logical_risk == "decrease"
    assert not order.reduce_only
    assert order.tag == "grid:1"


async def test_strategy_trades_and_positions_are_read_without_inventing_actual_fees(
    tmp_path,
) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    at = datetime(2026, 8, 27, 5, 30, tzinfo=UTC)
    recorder = RuntimeObservationRecorder(runtime, run_id="run-4")
    await recorder.started(at=at, orders_enabled=False, tick_interval_seconds=5)
    store = SqliteTradeStore(runtime / "trades.db")
    trade = Trade(
        pair="BTC/USDT:USDT",
        entry_date=at,
        entry_price=100.0,
        side=PositionSide.LONG,
        stake_amount=1_000.0,
        amount=10.0,
        leverage=1,
        fees=42.0,
        strategy_id="momentum",
    )
    await store.save_trade(trade)
    store.close()
    await recorder.running(at=at)

    snapshot = await LiveObservationReader(runtime).snapshot(captured_at=at)

    assert snapshot.strategies.availability is Availability.AVAILABLE
    strategies = snapshot.strategies.value
    assert strategies is not None
    (strategy,) = strategies
    assert strategy.strategy_id == "momentum"
    assert len(strategy.trades) == 1
    assert len(strategy.positions) == 1
    observed_trade = strategy.trades[0]
    assert observed_trade.instrument_id == "BTC/USDT:USDT"
    assert observed_trade.actual_fee.availability is Availability.UNKNOWN
    assert observed_trade.actual_fee.reason is AvailabilityReason.ACTUAL_FEE_NOT_RECORDED
    assert observed_trade.actual_fee.value is None
    assert "42.0" not in repr(observed_trade.actual_fee)


async def test_a_semantically_corrupt_trade_store_is_unavailable_not_public_data(
    tmp_path,
) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    at = datetime(2026, 8, 27, 5, 30, tzinfo=UTC)
    recorder = RuntimeObservationRecorder(runtime, run_id="corrupt-trade")
    await recorder.started(at=at, orders_enabled=False, tick_interval_seconds=5)
    store = SqliteTradeStore(runtime / "trades.db")
    trade = Trade(
        pair="BTC/USDT:USDT",
        entry_date=at,
        entry_price=100.0,
        side=PositionSide.LONG,
        stake_amount=1_000.0,
        amount=10.0,
        leverage=1,
        strategy_id="momentum",
    )
    await store.save_trade(trade)
    store.close()
    with sqlite3.connect(runtime / "trades.db") as connection:
        connection.execute("UPDATE trades SET entry_price = -1")
    await recorder.running(at=at)

    snapshot = await LiveObservationReader(runtime).snapshot(captured_at=at)

    assert snapshot.strategies.availability is Availability.UNAVAILABLE
    assert snapshot.strategies.reason is AvailabilityReason.ARTIFACT_CORRUPT
    assert snapshot.strategies.value is None


async def test_reconciliation_evidence_is_deduplicated_by_event_identity(tmp_path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    at = datetime(2026, 8, 27, 5, 30, tzinfo=UTC)
    recorder = RuntimeObservationRecorder(runtime, run_id="run-5")
    await recorder.started(at=at, orders_enabled=False, tick_interval_seconds=5)
    event = ExecutionEvent(
        event_id="position:BTC-USDT:1",
        kind=ExecutionEventKind.POSITION_RECONCILIATION_REQUIRED,
        severity=ExecutionEventSeverity.WARNING,
        client_order_id=None,
        order_id=None,
        symbol="BTC/USDT:USDT",
        occurred_at=at,
        status=None,
        position_reconciliation=PositionReconciliationKind.QUANTITY_CHANGED,
        expected_position_quantity=1.0,
        observed_position_quantity=1.5,
    )
    sink = JsonlEventSink(runtime / "events.jsonl")
    await sink.emit(event)
    await sink.emit(event)
    await recorder.running(at=at)

    snapshot = await LiveObservationReader(runtime).snapshot(captured_at=at)

    evidence = snapshot.evidence.value
    assert evidence is not None
    assert evidence.reconciliations.availability is Availability.AVAILABLE
    reconciliations = evidence.reconciliations.value
    assert reconciliations is not None
    (reconciliation,) = reconciliations
    assert reconciliation.event_id == "position:BTC-USDT:1"
    assert reconciliation.kind == "quantity_changed"
    assert reconciliation.expected_quantity == 1.0
    assert reconciliation.observed_quantity == 1.5


async def test_a_running_process_three_tick_periods_behind_is_explicitly_stale(
    tmp_path,
) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    tick_at = datetime(2026, 8, 27, 5, 30, tzinfo=UTC)
    recorder = RuntimeObservationRecorder(runtime, run_id="run-6")
    await recorder.started(at=tick_at, orders_enabled=False, tick_interval_seconds=5)
    await recorder.running(at=tick_at)
    await recorder.tick_started(at=tick_at)
    await recorder.tick_completed(at=tick_at, counters=RunCounters())

    snapshot = await LiveObservationReader(runtime).snapshot(
        captured_at=datetime(2026, 8, 27, 5, 30, 16, tzinfo=UTC)
    )

    assert snapshot.process.availability is Availability.UNKNOWN
    assert snapshot.process.reason is AvailabilityReason.RUNTIME_STALE
    assert snapshot.process.value is not None
    assert snapshot.process.value.last_tick_at == tick_at


async def test_a_running_process_that_never_completed_its_first_tick_becomes_stale(
    tmp_path,
) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    started_at = datetime(2026, 8, 27, 5, 30, tzinfo=UTC)
    recorder = RuntimeObservationRecorder(runtime, run_id="run-before-first-tick")
    await recorder.started(at=started_at, orders_enabled=False, tick_interval_seconds=5)
    await recorder.running(at=started_at)

    snapshot = await LiveObservationReader(runtime).snapshot(
        captured_at=datetime(2026, 8, 27, 5, 30, 16, tzinfo=UTC)
    )

    assert snapshot.process.availability is Availability.UNKNOWN
    assert snapshot.process.reason is AvailabilityReason.RUNTIME_STALE
    assert snapshot.process.value is not None
    assert snapshot.process.value.last_tick_at is None


async def test_a_revision_change_during_read_is_retried_and_then_answered(
    tmp_path,
    monkeypatch,
) -> None:
    """읽는 도중 런이 한 번 움직이면 다시 읽어서 답한다. 포기하지 않는다."""

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    at = datetime(2026, 8, 27, 5, 30, tzinfo=UTC)
    recorder = RuntimeObservationRecorder(runtime, run_id="run-7")
    await recorder.started(at=at, orders_enabled=False, tick_interval_seconds=5)
    await recorder.running(at=at)
    original = LiveObservationReader._orders
    changed = False

    async def change_revision_after_orders(self):
        nonlocal changed
        result = await original(self)
        if not changed:
            changed = True
            await recorder.tick_started(at=at)
        return result

    monkeypatch.setattr(LiveObservationReader, "_orders", change_revision_after_orders)

    snapshot = await LiveObservationReader(runtime).snapshot(captured_at=at)

    assert snapshot.revision == "run-7:3"
    assert snapshot.process.value is not None
    assert snapshot.process.value.status is ProcessStatus.UPDATING
    assert snapshot.evidence.availability is Availability.AVAILABLE


async def test_a_run_that_moves_on_every_attempt_is_reported_as_updating(
    tmp_path,
    monkeypatch,
) -> None:
    """매번 움직이는 런은 결국 「지금은 못 잡는다」로 답한다.

    이것이 남은 하나의 updating 가드다. 틱 중이라는 상태를 보고 예측하는 것이
    아니라, 이 읽기가 실제로 움직이는 런을 따라잡지 못했음을 관측한 결과다.
    """

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    at = datetime(2026, 8, 27, 5, 30, tzinfo=UTC)
    recorder = RuntimeObservationRecorder(runtime, run_id="run-8")
    await recorder.started(at=at, orders_enabled=False, tick_interval_seconds=5)
    await recorder.running(at=at)
    original = LiveObservationReader._orders
    attempts = 0

    async def change_revision_after_orders(self):
        nonlocal attempts
        result = await original(self)
        attempts += 1
        await recorder.update_started(at=at)
        return result

    monkeypatch.setattr(LiveObservationReader, "_orders", change_revision_after_orders)

    snapshot = await LiveObservationReader(runtime).snapshot(captured_at=at)

    assert attempts == 3
    for section in (snapshot.orders, snapshot.strategies, snapshot.evidence):
        assert section.availability is Availability.UNKNOWN
        assert section.reason is AvailabilityReason.RUNTIME_UPDATING
        assert section.value is None


@pytest.mark.parametrize("completed_tick", [False, True], ids=["first-tick", "later-tick"])
@pytest.mark.parametrize("age_seconds", [15, 16], ids=["within-grace", "past-grace"])
async def test_an_unfinished_tick_obeys_the_same_freshness_grace_as_running(
    tmp_path, completed_tick, age_seconds
) -> None:
    from datetime import timedelta

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    at = datetime(2026, 8, 27, 5, 30, tzinfo=UTC)
    recorder = RuntimeObservationRecorder(runtime, run_id="unfinished-tick")
    await recorder.started(
        at=at - timedelta(minutes=1) if completed_tick else at,
        orders_enabled=False,
        tick_interval_seconds=5,
    )
    await recorder.running(at=at)
    if completed_tick:
        await recorder.tick_started(at=at)
        await recorder.tick_completed(at=at, counters=RunCounters())
    await recorder.tick_started(at=at)
    before = (runtime / "observation.json").read_bytes()

    snapshot = await LiveObservationReader(runtime).snapshot(
        captured_at=at + timedelta(seconds=age_seconds)
    )

    assert snapshot.process.value is not None
    assert snapshot.process.value.status is ProcessStatus.UPDATING
    if age_seconds > 15:
        assert snapshot.process.availability is Availability.UNKNOWN
        assert snapshot.process.reason is AvailabilityReason.RUNTIME_STALE
    else:
        assert snapshot.process.availability is Availability.AVAILABLE
        assert snapshot.process.reason is None
    # Freshness is the only thing an unfinished tick decides. The artifacts
    # it has not written yet are absent, which is a different answer from
    # "present but not to be trusted while a tick runs".
    for section in (snapshot.orders, snapshot.strategies):
        assert section.value is None
        assert section.availability is Availability.UNKNOWN
        assert section.reason is AvailabilityReason.ARTIFACT_NOT_RECORDED
    assert snapshot.evidence.availability is Availability.AVAILABLE
    assert (runtime / "observation.json").read_bytes() == before

"""Public live observation snapshots preserve absence instead of inventing health.

Everything here reads the run through the reader standing beside it, because
that is the only reader there is. The artifact these used to parse is gone: it
existed to cross a process boundary, and the transport that answers for a run
now lives in the same process as the run.

What that removes from this file is the whole class of "the bytes on disk were
wrong" cases -- a truncated document, an unreadable version, a value the writer
could never have produced. What it keeps is every question about the run
itself: whether a tick is in flight, whether the run is keeping its cadence,
and whether a section that has nothing to say says so instead of answering
empty.
"""

import asyncio
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ohlryn.application.live.observation import (
    Availability,
    AvailabilityReason,
    ProcessStatus,
    RunCounters,
    RuntimeObservationReader,
    RuntimeObservationRecorder,
)
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.live import (
    ExecutionOrderRole,
    ExecutionOrderSnapshot,
    ExecutionStatus,
    OrderSide,
    StrategyRisk,
)
from ohlryn.models.trade import OrderType, PositionSide, Trade

AT = datetime(2026, 8, 27, 5, 30, tzinfo=UTC)


def _reader(
    runtime: Path,
    recorder: RuntimeObservationRecorder,
    orders: Callable[[], tuple[ExecutionOrderSnapshot, ...] | None] = lambda: None,
) -> RuntimeObservationReader:
    return RuntimeObservationReader(runtime, recorded=recorder.observation, orders=orders)


def _runtime(tmp_path: Path) -> Path:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    return runtime


async def test_a_completed_tick_is_a_durable_public_process_observation(tmp_path) -> None:
    runtime = _runtime(tmp_path)
    recorder = RuntimeObservationRecorder(run_id="run-1")
    tick_at = AT + timedelta(seconds=5)

    await recorder.started(at=AT, orders_enabled=False, heartbeat_interval_seconds=5)
    await recorder.running(at=AT)
    await recorder.update_started(at=tick_at)
    await recorder.update_completed(
        at=tick_at,
        counters=RunCounters(refused=2, limit_breaches=3),
    )
    await recorder.heartbeat(
        at=tick_at,
        counters=RunCounters(refused=2, limit_breaches=3),
    )
    snapshot = await _reader(runtime, recorder).snapshot(captured_at=tick_at)

    assert snapshot.revision == "run-1:5"
    assert snapshot.process.availability is Availability.AVAILABLE
    process = snapshot.process.value
    assert process is not None
    assert process.status is ProcessStatus.RUNNING
    assert process.started_at == AT
    assert process.last_heartbeat_at == tick_at
    assert process.orders_enabled is False
    assert process.heartbeats >= 0
    assert snapshot.evidence.value is not None
    assert snapshot.evidence.value.refused == 2
    assert snapshot.evidence.value.limit_breaches == 3
    assert snapshot.orders.availability is Availability.UNKNOWN
    assert snapshot.orders.reason is AvailabilityReason.EXECUTION_NOT_OPENED
    assert snapshot.strategies.availability is Availability.UNKNOWN
    assert snapshot.strategies.reason is AvailabilityReason.ARTIFACT_NOT_RECORDED


async def test_an_in_progress_tick_no_longer_hides_artifacts_that_are_whole(tmp_path) -> None:
    """틱이 도는 중이라는 사실만으로 읽을 수 있는 것을 가리지 않는다.

    가리던 규칙은 찢긴 읽기를 **관측**한 것이 아니라 **예측**했다. 예측할 대상
    자체가 사라졌다 — 이 리더는 틱이 작업 중인 바로 그 값들을 본다.
    """

    runtime = _runtime(tmp_path)
    recorder = RuntimeObservationRecorder(run_id="run-2")
    await recorder.started(at=AT, orders_enabled=False, heartbeat_interval_seconds=5)
    await recorder.running(at=AT)
    await recorder.update_started(at=AT)

    snapshot = await _reader(runtime, recorder, orders=lambda: ()).snapshot(captured_at=AT)

    assert snapshot.revision == "run-2:3"
    assert snapshot.process.value is not None
    assert snapshot.process.value.status is ProcessStatus.UPDATING
    assert snapshot.orders.availability is Availability.AVAILABLE
    assert snapshot.orders.value == ()
    assert snapshot.evidence.availability is Availability.AVAILABLE


async def test_a_stopping_runtime_still_shows_what_it_recorded(tmp_path) -> None:
    """내려가는 중이 바로 보고 싶은 순간이다. 그때 섹션을 가리지 않는다."""

    runtime = _runtime(tmp_path)
    recorder = RuntimeObservationRecorder(run_id="run-stopping")
    await recorder.started(at=AT, orders_enabled=False, heartbeat_interval_seconds=5)
    await recorder.running(at=AT)
    await recorder.stopping(at=AT)

    snapshot = await _reader(runtime, recorder, orders=lambda: ()).snapshot(captured_at=AT)

    assert snapshot.process.value is not None
    assert snapshot.process.value.status is ProcessStatus.STOPPING
    assert snapshot.orders.availability is Availability.AVAILABLE
    assert snapshot.evidence.availability is Availability.AVAILABLE


async def test_overlapping_updates_report_running_only_when_the_last_one_finishes(
    tmp_path,
) -> None:
    runtime = _runtime(tmp_path)
    recorder = RuntimeObservationRecorder(run_id="overlapping-updates")
    await recorder.started(at=AT, orders_enabled=False, heartbeat_interval_seconds=5)
    await recorder.running(at=AT)
    await recorder.update_started(at=AT)
    await recorder.update_started(at=AT)
    await recorder.update_completed(at=AT, counters=RunCounters())
    await recorder.heartbeat(at=AT, counters=RunCounters())

    updating = await _reader(runtime, recorder).snapshot(captured_at=AT)

    assert updating.process.value is not None
    assert updating.process.value.status is ProcessStatus.UPDATING

    await recorder.update_completed(at=AT, counters=RunCounters())
    completed = await _reader(runtime, recorder).snapshot(captured_at=AT)
    assert completed.process.value is not None
    assert completed.process.value.status is ProcessStatus.RUNNING
    assert completed.process.value.heartbeats >= 0


async def test_order_observation_keeps_logical_risk_separate_from_wire_reduce_only(
    tmp_path,
) -> None:
    runtime = _runtime(tmp_path)
    recorder = RuntimeObservationRecorder(run_id="order-risk")
    await recorder.started(at=AT, orders_enabled=False, heartbeat_interval_seconds=5)
    await recorder.running(at=AT)
    order = ExecutionOrderSnapshot(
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
        created_at=AT,
        updated_at=AT,
        deadline=AT,
        cancel_requested_at=None,
        last_fill_at=AT,
        event_sequence=2,
        logical_risk=StrategyRisk.DECREASE,
        tag="grid:1",
    )

    snapshot = await _reader(runtime, recorder, orders=lambda: (order,)).snapshot(captured_at=AT)

    assert snapshot.orders.value is not None
    (observed,) = snapshot.orders.value
    assert observed.logical_risk == "decrease"
    assert not observed.reduce_only
    assert observed.tag == "grid:1"


async def test_stop_protection_reports_unconfirmed_and_confirmed_remaining_quantity(
    tmp_path,
) -> None:
    runtime = _runtime(tmp_path)
    recorder = RuntimeObservationRecorder(run_id="stop-coverage")
    await recorder.started(at=AT, orders_enabled=False, heartbeat_interval_seconds=5)
    await recorder.running(at=AT)
    store = SqliteTradeStore(runtime / "trades.db")
    trade = Trade(
        pair="BTC/USDT:USDT",
        entry_date=AT,
        entry_price=100.0,
        side=PositionSide.LONG,
        stake_amount=140.0,
        amount=1.4,
        leverage=1,
        strategy_id="ensemble-a",
        stop_loss=90.09,
    )
    trade.set_custom_data("live_position_order_id:vsl", "strategy-stop")
    trade.set_custom_data("live_venue_stop_level", 90.0)
    await store.save_trade(trade)
    store.close()
    order = ExecutionOrderSnapshot(
        client_order_id="strategy-stop",
        order_id="venue-stop",
        symbol="BTC/USDT:USDT",
        side=OrderSide.SELL,
        order_type=OrderType.STOP_MARKET,
        amount=1.0,
        price=90.0,
        reduce_only=False,
        role=ExecutionOrderRole.PROTECTIVE,
        strategy_id="ensemble-a",
        status=ExecutionStatus.PENDING,
        cumulative_filled_quantity=0.0,
        cumulative_filled_quote=0.0,
        average_fill_price=0.0,
        created_at=AT,
        updated_at=AT,
        deadline=AT + timedelta(hours=1),
        cancel_requested_at=None,
        last_fill_at=None,
        event_sequence=2,
    )

    unconfirmed = await _reader(runtime, recorder, orders=lambda: (order,)).snapshot(captured_at=AT)
    protection = unconfirmed.strategies.value[0].positions[0].stop_protection
    assert protection.requested_quantity == pytest.approx(1.4)
    assert protection.confirmed_quantity == 0.0
    assert protection.unprotected_quantity == pytest.approx(1.4)
    assert protection.unknown

    confirmed = await _reader(
        runtime,
        recorder,
        orders=lambda: (replace(order, last_venue_observed_at=AT),),
    ).snapshot(captured_at=AT)
    protection = confirmed.strategies.value[0].positions[0].stop_protection
    assert protection.confirmed_quantity == pytest.approx(1.0)
    assert protection.unprotected_quantity == pytest.approx(0.4)
    assert not protection.unknown
    assert protection.last_confirmed_at == AT

    triggered = await _reader(
        runtime,
        recorder,
        orders=lambda: (replace(order, conditional_triggered=True, last_venue_observed_at=AT),),
    ).snapshot(captured_at=AT)
    protection = triggered.strategies.value[0].positions[0].stop_protection
    assert protection.confirmed_quantity == 0.0
    assert protection.unknown

    from ohlryn.server.dto import SnapshotDTO

    wire = SnapshotDTO.from_observation("run", confirmed)
    wire_protection = wire.strategies.value[0].positions[0].stop_protection
    assert wire_protection.unprotected_quantity == pytest.approx(0.4)

    cancelling = await _reader(
        runtime,
        recorder,
        orders=lambda: (
            replace(order, status=ExecutionStatus.CANCEL_PENDING, last_venue_observed_at=AT),
        ),
    ).snapshot(captured_at=AT)
    protection = cancelling.strategies.value[0].positions[0].stop_protection
    assert protection.confirmed_quantity == 0.0
    assert protection.unknown


async def test_stop_below_venue_minimum_remains_visible_without_an_order_id(tmp_path) -> None:
    runtime = _runtime(tmp_path)
    recorder = RuntimeObservationRecorder(run_id="stop-below-minimum")
    await recorder.started(at=AT, orders_enabled=False, heartbeat_interval_seconds=5)
    await recorder.running(at=AT)
    store = SqliteTradeStore(runtime / "trades.db")
    trade = Trade(
        pair="BTC/USDT:USDT",
        entry_date=AT,
        entry_price=100.0,
        side=PositionSide.LONG,
        stake_amount=10.0,
        amount=0.1,
        leverage=1,
        strategy_id="ensemble-a",
        stop_loss=90.0,
    )
    trade.set_custom_data("live_venue_protection_shortfall:vsl", "90:0.1")
    await store.save_trade(trade)
    store.close()

    snapshot = await _reader(runtime, recorder, orders=lambda: ()).snapshot(captured_at=AT)
    protection = snapshot.strategies.value[0].positions[0].stop_protection
    assert protection.requested_quantity == pytest.approx(0.1)
    assert protection.confirmed_quantity == 0.0
    assert protection.unprotected_quantity == pytest.approx(0.1)
    assert protection.excess_quantity == 0.0
    assert not protection.unknown
    assert protection.last_confirmed_at is None


async def test_strategy_trades_and_positions_are_read_without_inventing_actual_fees(
    tmp_path,
) -> None:
    runtime = _runtime(tmp_path)
    recorder = RuntimeObservationRecorder(run_id="run-4")
    await recorder.started(at=AT, orders_enabled=False, heartbeat_interval_seconds=5)
    store = SqliteTradeStore(runtime / "trades.db")
    await store.save_trade(
        Trade(
            pair="BTC/USDT:USDT",
            entry_date=AT,
            entry_price=100.0,
            side=PositionSide.LONG,
            stake_amount=1_000.0,
            amount=10.0,
            leverage=1,
            fees=42.0,
            strategy_id="momentum",
        )
    )
    store.close()
    await recorder.running(at=AT)

    snapshot = await _reader(runtime, recorder).snapshot(captured_at=AT)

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
    runtime = _runtime(tmp_path)
    recorder = RuntimeObservationRecorder(run_id="corrupt-trade")
    await recorder.started(at=AT, orders_enabled=False, heartbeat_interval_seconds=5)
    store = SqliteTradeStore(runtime / "trades.db")
    await store.save_trade(
        Trade(
            pair="BTC/USDT:USDT",
            entry_date=AT,
            entry_price=100.0,
            side=PositionSide.LONG,
            stake_amount=1_000.0,
            amount=10.0,
            leverage=1,
            strategy_id="momentum",
        )
    )
    store.close()
    with sqlite3.connect(runtime / "trades.db") as connection:
        connection.execute("UPDATE trades SET entry_price = -1")
    await recorder.running(at=AT)

    snapshot = await _reader(runtime, recorder).snapshot(captured_at=AT)

    assert snapshot.strategies.availability is Availability.UNAVAILABLE
    assert snapshot.strategies.reason is AvailabilityReason.ARTIFACT_CORRUPT
    assert snapshot.strategies.value is None


async def test_a_running_process_three_tick_periods_behind_is_explicitly_stale(
    tmp_path,
) -> None:
    runtime = _runtime(tmp_path)
    recorder = RuntimeObservationRecorder(run_id="run-6")
    await recorder.started(at=AT, orders_enabled=False, heartbeat_interval_seconds=5)
    await recorder.running(at=AT)
    await recorder.update_started(at=AT)
    await recorder.update_completed(at=AT, counters=RunCounters())
    await recorder.heartbeat(at=AT, counters=RunCounters())

    snapshot = await _reader(runtime, recorder).snapshot(captured_at=AT + timedelta(seconds=16))

    assert snapshot.process.availability is Availability.UNKNOWN
    assert snapshot.process.reason is AvailabilityReason.RUNTIME_STALE
    assert snapshot.process.value is not None
    assert snapshot.process.value.last_heartbeat_at == AT


async def test_a_running_process_that_never_completed_its_first_tick_becomes_stale(
    tmp_path,
) -> None:
    runtime = _runtime(tmp_path)
    recorder = RuntimeObservationRecorder(run_id="run-before-first-tick")
    await recorder.started(at=AT, orders_enabled=False, heartbeat_interval_seconds=5)
    await recorder.running(at=AT)

    snapshot = await _reader(runtime, recorder).snapshot(captured_at=AT + timedelta(seconds=16))

    assert snapshot.process.availability is Availability.UNKNOWN
    assert snapshot.process.reason is AvailabilityReason.RUNTIME_STALE
    assert snapshot.process.value is not None
    assert snapshot.process.value.last_heartbeat_at is None


@pytest.mark.parametrize("completed_tick", [False, True], ids=["first-tick", "later-tick"])
@pytest.mark.parametrize("age_seconds", [15, 16], ids=["within-grace", "past-grace"])
async def test_an_unfinished_tick_obeys_the_same_freshness_grace_as_running(
    tmp_path, completed_tick, age_seconds
) -> None:
    runtime = _runtime(tmp_path)
    recorder = RuntimeObservationRecorder(run_id="unfinished-tick")
    await recorder.started(
        at=AT - timedelta(minutes=1) if completed_tick else AT,
        orders_enabled=False,
        heartbeat_interval_seconds=5,
    )
    await recorder.running(at=AT)
    if completed_tick:
        await recorder.update_started(at=AT)
        await recorder.update_completed(at=AT, counters=RunCounters())
        await recorder.heartbeat(at=AT, counters=RunCounters())
    await recorder.update_started(at=AT)

    snapshot = await _reader(runtime, recorder).snapshot(
        captured_at=AT + timedelta(seconds=age_seconds)
    )

    assert snapshot.process.value is not None
    assert snapshot.process.value.status is ProcessStatus.UPDATING
    if age_seconds > 15:
        assert snapshot.process.availability is Availability.UNKNOWN
        assert snapshot.process.reason is AvailabilityReason.RUNTIME_STALE
    else:
        assert snapshot.process.availability is Availability.AVAILABLE
        assert snapshot.process.reason is None
    # Freshness is the only thing an unfinished tick decides. A section with no
    # source yet is absent, which is a different answer from "present but not
    # to be trusted while a tick runs".
    assert snapshot.orders.availability is Availability.UNKNOWN
    assert snapshot.orders.reason is AvailabilityReason.EXECUTION_NOT_OPENED
    assert snapshot.strategies.availability is Availability.UNKNOWN
    assert snapshot.strategies.reason is AvailabilityReason.ARTIFACT_NOT_RECORDED
    assert snapshot.evidence.availability is Availability.AVAILABLE


async def test_a_cancelled_positions_read_leaves_the_ledger_to_its_reading_thread(
    tmp_path, monkeypatch
) -> None:
    """A cancelled read does not close the ledger under the thread still reading it.

    The console's position read opened a store, awaited a query on a worker
    thread, and closed the store in a ``finally``. A cancelled request runs that
    ``finally`` at once, while the thread -- which cannot be stopped -- is still
    in the statement: the connection was closed under it, and the process died
    (the console test that failed one run in three under xdist).
    """

    runtime = _runtime(tmp_path)
    recorder = RuntimeObservationRecorder(run_id="cancelled-read")
    await recorder.started(at=AT, orders_enabled=False, heartbeat_interval_seconds=5)
    await recorder.running(at=AT)
    store = SqliteTradeStore(runtime / "trades.db")
    await store.save_trade(
        Trade(
            pair="BTC/USDT:USDT",
            entry_date=AT,
            entry_price=100.0,
            side=PositionSide.LONG,
            stake_amount=100.0,
            amount=1.0,
            leverage=1,
            strategy_id="ensemble-a",
        )
    )
    store.close()

    entered, release, closed = threading.Event(), threading.Event(), threading.Event()
    in_statement: list[int] = []
    closed_mid_statement: list[bool] = []

    class HeldConnection(sqlite3.Connection):
        """Holds the first trades query on its thread until the test lets go."""

        def execute(self, sql, *arguments):
            in_statement.append(1)
            try:
                if "FROM trades" in sql and not entered.is_set():
                    entered.set()
                    release.wait(5)
                return super().execute(sql, *arguments)
            finally:
                in_statement.pop()

        def close(self) -> None:
            closed_mid_statement.append(bool(in_statement))
            super().close()
            closed.set()

    connect = sqlite3.connect
    monkeypatch.setattr(
        sqlite3, "connect", lambda *args, **kwargs: connect(*args, factory=HeldConnection, **kwargs)
    )

    reading = asyncio.create_task(_reader(runtime, recorder).positions())
    assert await asyncio.to_thread(entered.wait, 5)
    reading.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reading
    release.set()

    assert await asyncio.to_thread(closed.wait, 5)
    assert closed_mid_statement == [False]

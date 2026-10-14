"""What a run answers about itself when the reader is standing next to it.

There used to be a second reader that watched a runtime from another process,
and it had to assume a torn read: a document written while a tick was in flight
could be read half-written, so the only honest thing it could say about the
sections that tick touched was "the run is updating". A tick holds that state
for much of every interval, which is why a third of the requests for resting
orders failed against a run that was working perfectly.

That reader is gone, along with the document it parsed. These tests pin what
the remaining one owes: that it answers during a tick and outside one alike,
and that where it has genuinely not been given a source it says so rather than
returning an empty section that reads as "nothing is there".
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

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

AT = datetime(2026, 9, 15, 5, 30, tzinfo=UTC)


def _order(client_order_id: str, *, status: ExecutionStatus = ExecutionStatus.PENDING):
    return ExecutionOrderSnapshot(
        client_order_id=client_order_id,
        order_id=f"venue-{client_order_id}",
        symbol="BTC/USDT:USDT",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        amount=1.0,
        price=100.0,
        reduce_only=False,
        role=ExecutionOrderRole.PRIMARY,
        strategy_id="strategy-a",
        status=status,
        cumulative_filled_quantity=0.0,
        cumulative_filled_quote=0.0,
        average_fill_price=0.0,
        created_at=AT,
        updated_at=AT,
        deadline=AT,
        cancel_requested_at=None,
        last_fill_at=None,
        event_sequence=1,
        logical_risk=StrategyRisk.INCREASE,
        tag="1:L:grid",
    )


async def _recorded_runtime(
    tmp_path: Path, *, run_id: str
) -> tuple[Path, RuntimeObservationRecorder]:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    recorder = RuntimeObservationRecorder(run_id=run_id)
    await recorder.started(at=AT, orders_enabled=True, heartbeat_interval_seconds=5)
    await recorder.running(at=AT)
    return runtime, recorder


async def _one_open_trade(runtime: Path) -> None:
    store = SqliteTradeStore(runtime / "trades.db")
    try:
        await store.save_trade(
            Trade(
                pair="BTC/USDT:USDT",
                side=PositionSide.LONG,
                entry_price=100.0,
                amount=1.0,
                stake_amount=100.0,
                entry_date=AT,
                strategy_id="strategy-a",
                leverage=1,
            )
        )
    finally:
        store.close()


async def test_a_tick_in_flight_still_answers_with_orders_and_strategies(tmp_path: Path) -> None:
    """틱이 도는 중에도 in-process 리더는 orders·strategies·evidence를 내준다.

    틱 중과 틱 밖의 답을 함께 고정한다. 둘이 같아야 한다는 것이 요점이다 --
    틱은 프로세스가 무엇을 아는지를 바꾸지 않는다.
    """

    runtime, recorder = await _recorded_runtime(tmp_path, run_id="in-flight")
    await _one_open_trade(runtime)
    orders = (_order("resting-1"),)
    reader = RuntimeObservationReader(runtime, recorded=recorder.observation, orders=lambda: orders)

    await recorder.update_started(at=AT)
    during = await reader.snapshot(captured_at=AT)

    assert during.process.value is not None
    assert during.process.value.status is ProcessStatus.UPDATING
    for section in (during.orders, during.strategies, during.evidence):
        assert section.availability is Availability.AVAILABLE
        assert section.reason is None
    assert during.orders.value is not None
    assert [order.client_order_id for order in during.orders.value] == ["resting-1"]
    assert during.strategies.value is not None
    assert [strategy.strategy_id for strategy in during.strategies.value] == ["strategy-a"]

    await recorder.update_completed(at=AT, counters=RunCounters(submitted=1))
    await recorder.heartbeat(at=AT, counters=RunCounters(submitted=1))
    outside = await reader.snapshot(captured_at=AT)
    assert outside.process.value is not None
    assert outside.process.value.status is ProcessStatus.RUNNING
    for section in (outside.orders, outside.strategies, outside.evidence):
        assert section.availability is Availability.AVAILABLE


async def test_a_run_that_has_not_started_says_nothing_is_observed_yet(tmp_path: Path) -> None:
    """transport는 run보다 먼저 붙는다. 그때의 정직한 답은 빈 스냅샷이 아니다."""

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    reader = RuntimeObservationReader(runtime, recorded=lambda: None, orders=lambda: None)

    snapshot = await reader.snapshot(captured_at=AT)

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


async def test_orders_before_execution_opens_are_unknown_rather_than_none_resting(
    tmp_path: Path,
) -> None:
    """코디네이터가 아직 없을 때 빈 주문 목록은 '없다'는 거짓말이다."""

    runtime, recorder = await _recorded_runtime(tmp_path, run_id="not-open")
    reader = RuntimeObservationReader(runtime, recorded=recorder.observation, orders=lambda: None)

    snapshot = await reader.snapshot(captured_at=AT)

    assert snapshot.orders.availability is Availability.UNKNOWN
    assert snapshot.orders.reason is AvailabilityReason.EXECUTION_NOT_OPENED
    assert snapshot.orders.value is None
    assert snapshot.process.availability is Availability.AVAILABLE


async def test_resting_orders_come_from_the_coordinator_not_the_checkpoint_it_writes(
    tmp_path: Path,
) -> None:
    """주문은 체크포인트가 아니라 코디네이터에서 온다.

    체크포인트는 주문이 바뀔 때마다 쓰이므로 두 경로의 신선도는 같다. 다른
    것은 파싱 한 단계와, 그 파싱이 실패할 수 있다는 사실뿐이다 — 아래처럼
    체크포인트가 읽히지 않아도 주문 섹션은 그대로 답한다.
    """

    runtime, recorder = await _recorded_runtime(tmp_path, run_id="from-coordinator")
    (runtime / "checkpoint.json").write_text("{ not json", encoding="utf-8")
    reader = RuntimeObservationReader(
        runtime, recorded=recorder.observation, orders=lambda: (_order("live-1"),)
    )

    snapshot = await reader.snapshot(captured_at=AT)

    assert snapshot.orders.availability is Availability.AVAILABLE
    assert snapshot.orders.value is not None
    (order,) = snapshot.orders.value
    assert order.client_order_id == "live-1"
    assert order.tag == "1:L:grid"
    assert order.logical_risk == "increase"


async def test_a_stopping_run_still_shows_the_orders_and_trades_it_held(tmp_path: Path) -> None:
    """내려가는 중이 바로 보고 싶은 순간이다. 그때 섹션을 가리지 않는다."""

    runtime, recorder = await _recorded_runtime(tmp_path, run_id="stopping")
    await _one_open_trade(runtime)
    reader = RuntimeObservationReader(
        runtime, recorded=recorder.observation, orders=lambda: (_order("resting-1"),)
    )

    await recorder.stopping(at=AT)
    snapshot = await reader.snapshot(captured_at=AT)

    assert snapshot.process.value is not None
    assert snapshot.process.value.status is ProcessStatus.STOPPING
    assert snapshot.orders.availability is Availability.AVAILABLE
    assert snapshot.strategies.availability is Availability.AVAILABLE


async def test_a_run_that_stopped_answering_its_cadence_is_still_reported_stale(
    tmp_path: Path,
) -> None:
    """메모리에서 읽는다고 해서 오래된 tick이 최신인 척하지는 않는다."""

    runtime, recorder = await _recorded_runtime(tmp_path, run_id="stale")
    await recorder.update_started(at=AT)
    await recorder.update_completed(at=AT, counters=RunCounters())
    await recorder.heartbeat(at=AT, counters=RunCounters())
    reader = RuntimeObservationReader(runtime, recorded=recorder.observation, orders=lambda: ())

    snapshot = await reader.snapshot(captured_at=AT.replace(minute=45))

    assert snapshot.process.availability is Availability.UNKNOWN
    assert snapshot.process.reason is AvailabilityReason.RUNTIME_STALE
    assert snapshot.orders.availability is Availability.AVAILABLE


async def test_narrow_reads_answer_what_the_snapshot_answers(tmp_path: Path) -> None:
    """콘솔이 값 하나를 얻으려고 스냅샷 전체를 만들지 않게 한 좁은 읽기들.

    `process()`·`orders()`·`positions()`는 스냅샷의 같은 섹션과 같은 답을 해야
    한다. 다른 것은 읽는 양뿐이다 -- 포지션은 열린 거래만 읽으니, 닫힌 거래만
    가진 전략은 스냅샷에서는 포지션 없는 행으로, 여기서는 행 없이 나온다.
    손절 보호는 코디네이터 주문으로 계산하므로 그 주문도 함께 넘겨 비교한다.
    """

    from dataclasses import replace

    runtime, recorder = await _recorded_runtime(tmp_path, run_id="narrow")
    await _one_open_trade(runtime)
    protected = Trade(
        pair="ETH/USDT:USDT",
        side=PositionSide.SHORT,
        entry_price=50.0,
        amount=2.0,
        stake_amount=100.0,
        entry_date=AT,
        strategy_id="strategy-b",
        leverage=2,
        stop_loss=55.0,
    )
    protected.set_custom_data("live_position_order_id:vsl", "stop-1")
    store = SqliteTradeStore(runtime / "trades.db")
    try:
        await store.save_trade(protected)
        await store.save_trade(
            Trade(
                pair="SOL/USDT:USDT",
                side=PositionSide.LONG,
                entry_price=10.0,
                amount=1.0,
                stake_amount=10.0,
                entry_date=AT,
                strategy_id="strategy-c",
                leverage=1,
                is_open=False,
                exit_date=AT,
                exit_price=11.0,
                pnl=1.0,
            )
        )
    finally:
        store.close()
    stop = replace(
        _order("stop-1"),
        symbol="ETH/USDT:USDT",
        side=OrderSide.BUY,
        order_type=OrderType.STOP_MARKET,
        amount=2.0,
        price=55.0,
        role=ExecutionOrderRole.PROTECTIVE,
        strategy_id="strategy-b",
        logical_risk=StrategyRisk.DECREASE,
        tag=None,
        last_venue_observed_at=AT,
    )
    orders = (_order("resting-1"), stop)
    reader = RuntimeObservationReader(runtime, recorded=recorder.observation, orders=lambda: orders)

    snapshot = await reader.snapshot(captured_at=AT)
    positions = await reader.positions()

    assert reader.process(captured_at=AT) == snapshot.process
    assert reader.orders() == snapshot.orders
    assert positions.availability is Availability.AVAILABLE
    assert snapshot.strategies.value is not None and positions.value is not None
    assert [(s.strategy_id, s.positions) for s in positions.value] == [
        (s.strategy_id, s.positions) for s in snapshot.strategies.value if s.positions
    ]
    assert [s.strategy_id for s in positions.value] == ["strategy-a", "strategy-b"]
    (protection,) = [p.stop_protection for p in positions.value[1].positions]
    assert protection is not None and protection.confirmed_quantity == 2.0


async def test_narrow_reads_say_what_is_missing_the_way_the_snapshot_does(
    tmp_path: Path,
) -> None:
    """run이 시작 전이거나 원장이 없을 때, 좁은 읽기도 빈 값 대신 이유를 말한다."""

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    unstarted = RuntimeObservationReader(runtime, recorded=lambda: None, orders=lambda: None)
    for section in (unstarted.process(), unstarted.orders(), await unstarted.positions()):
        assert section.availability is Availability.UNKNOWN
        assert section.reason is AvailabilityReason.OBSERVATION_NOT_RECORDED
        assert section.value is None

    (tmp_path / "started").mkdir()
    ledgerless, recorder = await _recorded_runtime(tmp_path / "started", run_id="no-ledger")
    started = RuntimeObservationReader(ledgerless, recorded=recorder.observation, orders=lambda: ())
    snapshot = await started.snapshot(captured_at=AT)
    assert await started.positions() == snapshot.strategies
    assert snapshot.strategies.reason is AvailabilityReason.ARTIFACT_NOT_RECORDED

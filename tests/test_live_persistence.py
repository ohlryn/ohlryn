"""What a standalone run's durable state has to survive.

The coordinator's contract is that saving one checkpoint is atomic from the
repository's perspective and that an event stays pending until its sink call
succeeds. A portable default that is not atomic would turn a power cut into a
checkpoint that names orders it has no fills for.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ohlryn.application.live.errors import LiveRuntimeLockError
from ohlryn.application.live.persistence import (
    FileExecutionRepository,
    JsonlEventSink,
    RuntimeDirectory,
)
from ohlryn.application.live.repair import (
    KNOWN_BINANCE_SIGNATURE_REJECTION_CLIENT_ID,
    repair_known_binance_signature_rejection,
)
from ohlryn.live import (
    BufferedExchangeUpdate,
    ExchangeOrder,
    ExchangePositionSide,
    ExecutionCheckpoint,
    ExecutionEvent,
    ExecutionEventKind,
    ExecutionEventSeverity,
    ExecutionOrderRole,
    ExecutionOrderSnapshot,
    ExecutionStatus,
    LiveExecutionCoordinator,
    OrderSide,
    OrderStatus,
    StrategyRisk,
    TimeInForce,
)
from ohlryn.models.trade import OrderType

_NOW = datetime(2026, 8, 23, 12, 0, tzinfo=UTC)


def _snapshot() -> ExecutionOrderSnapshot:
    return ExecutionOrderSnapshot(
        client_order_id="demo-1",
        order_id="venue-1",
        symbol="BTC/USDT:USDT",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        amount=0.5,
        price=60000.0,
        reduce_only=False,
        role=ExecutionOrderRole.PRIMARY,
        strategy_id="demo",
        status=ExecutionStatus.PARTIALLY_FILLED,
        cumulative_filled_quantity=0.25,
        cumulative_filled_quote=15000.0,
        average_fill_price=60000.0,
        created_at=_NOW,
        updated_at=_NOW + timedelta(seconds=1),
        deadline=_NOW + timedelta(seconds=10),
        cancel_requested_at=None,
        last_fill_at=_NOW + timedelta(seconds=1),
        event_sequence=2,
        logical_risk=StrategyRisk.DECREASE,
        tag="grid:7",
        time_in_force=TimeInForce.GTC,
        last_venue_observed_at=_NOW + timedelta(seconds=1),
    )


def _event() -> ExecutionEvent:
    return ExecutionEvent(
        event_id="demo-1:2",
        kind=ExecutionEventKind.FILL_APPLIED,
        severity=ExecutionEventSeverity.INFO,
        client_order_id="demo-1",
        order_id="venue-1",
        symbol="BTC/USDT:USDT",
        occurred_at=_NOW + timedelta(seconds=1),
        status=ExecutionStatus.PARTIALLY_FILLED,
        strategy_id="demo",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        role=ExecutionOrderRole.PRIMARY,
        logical_risk=StrategyRisk.DECREASE,
        tag="grid:7",
        fill_quantity=0.25,
        fill_quote=15000.0,
        fill_price=60000.0,
        cumulative_filled_quantity=0.25,
        cumulative_filled_quote=15000.0,
    )


def _checkpoint(tif: TimeInForce = TimeInForce.GTC) -> ExecutionCheckpoint:
    return ExecutionCheckpoint(
        revision=7,
        saved_at=_NOW,
        orders=(_snapshot(),),
        unmatched_updates=(
            BufferedExchangeUpdate(
                received_at=_NOW,
                update=ExchangeOrder(
                    order_id="venue-2",
                    client_order_id="demo-2",
                    symbol="BTC/USDT:USDT",
                    status=OrderStatus.PENDING,
                    type=OrderType.MARKET,
                    side=OrderSide.SELL,
                    position_side=ExchangePositionSide.BOTH,
                    price=0.0,
                    avg_price=0.0,
                    orig_qty=0.1,
                    exec_qty=0.0,
                    exec_quote=0.0,
                    time_in_force=tif,
                    updated_at=_NOW,
                ),
            ),
        ),
        pending_events=(_event(),),
        position_event_sequence=3,
    )


@pytest.mark.parametrize("tif", [TimeInForce.GTC, TimeInForce.GTE_GTC])
async def test_a_saved_checkpoint_reads_back_as_the_same_state(tmp_path: Path, tif) -> None:
    """재시작이 복구하는 것은 저장한 그 상태여야 한다."""

    repository = FileExecutionRepository(tmp_path / "checkpoint.json")

    assert await repository.load_checkpoint() is None
    await repository.save_checkpoint(_checkpoint(tif))

    restored = await FileExecutionRepository(tmp_path / "checkpoint.json").load_checkpoint()
    assert restored == _checkpoint(tif)
    assert restored.unmatched_updates[0].update.time_in_force is tif


async def test_a_checkpoint_is_saved_without_a_format_version(tmp_path: Path) -> None:
    path = tmp_path / "checkpoint.json"
    await FileExecutionRepository(path).save_checkpoint(_checkpoint())

    assert "version" not in json.loads(path.read_text(encoding="utf-8"))


async def test_a_checkpoint_saved_with_its_old_format_version_still_recovers(
    tmp_path: Path,
) -> None:
    """배포 서버의 checkpoint.json에는 "version": 1이 남아 있다.

    못 읽으면 업그레이드 직후 봇이 기동을 거부하므로, 그 키는 무시하고 나머지를 복구한다.
    """

    path = tmp_path / "checkpoint.json"
    repository = FileExecutionRepository(path)
    await repository.save_checkpoint(_checkpoint())
    document = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({"version": 1, **document}), encoding="utf-8")

    assert await repository.load_checkpoint() == _checkpoint()


async def test_a_checkpoint_with_an_unknown_field_is_still_refused(tmp_path: Path) -> None:
    path = tmp_path / "checkpoint.json"
    repository = FileExecutionRepository(path)
    await repository.save_checkpoint(_checkpoint())
    document = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**document, "future": 1}), encoding="utf-8")

    with pytest.raises(ValueError, match="unknown field: future"):
        await repository.load_checkpoint()


def _with_retired_risk_scale(path: Path) -> dict:
    """The checkpoint at ``path`` as an engine with a live risk service wrote it.

    That engine stored both fields on every order and outbox event, set or not.
    """

    document = json.loads(path.read_text(encoding="utf-8"))
    for row in (*document["orders"], *document["pending_events"]):
        row.update(risk_scale=0.5, risk_scale_eligible=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return document


async def test_a_checkpoint_carrying_retired_risk_scale_fields_still_recovers(
    tmp_path: Path,
) -> None:
    """배포 서버의 checkpoint.json에는 주문·outbox 이벤트마다 두 필드가 남아 있다.

    엔진이 라이브 리스크 서비스를 지우면서 주문의 risk_scale·risk_scale_eligible도
    지웠다. 못 읽으면 업그레이드 직후 봇이 기동을 거부하므로 두 필드만 버리고
    나머지를 복구한다. 다시 저장한 문서에는 두 필드가 없다.
    """

    path = tmp_path / "checkpoint.json"
    repository = FileExecutionRepository(path)
    await repository.save_checkpoint(_checkpoint())
    _with_retired_risk_scale(path)

    restored = await repository.load_checkpoint()
    assert restored == _checkpoint()

    await repository.save_checkpoint(restored)
    saved = json.loads(path.read_text(encoding="utf-8"))
    for row in (*saved["orders"], *saved["pending_events"]):
        assert "risk_scale" not in row and "risk_scale_eligible" not in row


async def test_a_coordinator_recovers_orders_and_outbox_from_a_retired_field_checkpoint(
    tmp_path: Path,
) -> None:
    """재시작 경로 그대로: coordinator가 그 checkpoint에서 주문과 outbox를 되살린다."""

    path = tmp_path / "checkpoint.json"
    repository = FileExecutionRepository(path)
    await repository.save_checkpoint(_checkpoint())
    _with_retired_risk_scale(path)
    coordinator = LiveExecutionCoordinator(
        exchange=object(),  # type: ignore[arg-type]
        repository=repository,
        event_sink=JsonlEventSink(tmp_path / "events.jsonl"),
    )

    (order,) = await coordinator.recover([])

    assert order.client_order_id == "demo-1"
    assert order.status is ExecutionStatus.PARTIALLY_FILLED
    (delivered,) = [
        json.loads(line)
        for line in (tmp_path / "events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert delivered["event_id"] == "demo-1:2"
    assert "risk_scale" not in delivered


async def test_a_retired_field_is_read_past_only_where_it_was_stored(tmp_path: Path) -> None:
    path = tmp_path / "checkpoint.json"
    repository = FileExecutionRepository(path)
    await repository.save_checkpoint(_checkpoint())
    document = json.loads(path.read_text(encoding="utf-8"))
    document["unmatched_updates"][0]["risk_scale"] = 0.5
    path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(ValueError, match="unknown field: risk_scale"):
        await repository.load_checkpoint()


async def test_a_legacy_checkpoint_defaults_new_intent_metadata_without_rewriting_it(
    tmp_path: Path,
) -> None:
    """Adding logical risk and tags must not strand a verified v1 checkpoint."""

    path = tmp_path / "checkpoint.json"
    repository = FileExecutionRepository(path)
    await repository.save_checkpoint(_checkpoint())
    document = json.loads(path.read_text(encoding="utf-8"))
    document["orders"][0].pop("logical_risk")
    document["orders"][0].pop("tag")
    document["orders"][0].pop("time_in_force")
    document["orders"][0].pop("last_venue_observed_at")
    document["orders"][0].pop("conditional_triggered")
    document["pending_events"][0].pop("logical_risk")
    document["pending_events"][0].pop("tag")
    path.write_text(json.dumps(document), encoding="utf-8")

    restored = await repository.load_checkpoint()

    assert restored is not None
    assert restored.orders[0].logical_risk is None
    assert restored.orders[0].tag is None
    assert restored.orders[0].time_in_force is None
    assert restored.orders[0].last_venue_observed_at is None
    assert not restored.orders[0].conditional_triggered
    assert restored.pending_events[0].logical_risk is None
    assert restored.pending_events[0].tag is None


async def test_a_checkpoint_is_replaced_rather_than_rewritten_in_place(tmp_path: Path) -> None:
    """중간에 죽어도 반쯤 쓰인 checkpoint가 남으면 안 된다.

    파일을 열어 덮어쓰면 그 순간의 crash가 잘린 문서를 남긴다. 임시 파일에
    다 쓰고 원자적으로 바꿔 넣으면 남는 것은 이전 상태 아니면 새 상태다.
    """

    path = tmp_path / "checkpoint.json"
    repository = FileExecutionRepository(path)
    await repository.save_checkpoint(_checkpoint())
    first = path.read_text(encoding="utf-8")

    opened: list[str] = []
    original_replace = FileExecutionRepository._replace

    def refusing_replace(self, temporary: Path) -> None:
        opened.append(temporary.name)
        raise OSError("power cut")

    FileExecutionRepository._replace = refusing_replace  # type: ignore[method-assign]
    try:
        with pytest.raises(OSError):
            await repository.save_checkpoint(_checkpoint())
    finally:
        FileExecutionRepository._replace = original_replace  # type: ignore[method-assign]

    assert opened, "the repository wrote straight to the checkpoint path"
    assert path.read_text(encoding="utf-8") == first
    assert not list(tmp_path.glob("*.tmp*")), "a failed save left its temporary file behind"


async def test_the_event_log_records_one_line_for_each_delivered_event(tmp_path: Path) -> None:
    """이벤트 로그는 배달된 사실의 append-only 기록이다."""

    sink = JsonlEventSink(tmp_path / "events.jsonl")
    await sink.emit(_event())
    await sink.emit(_event())

    lines = (tmp_path / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    recorded = json.loads(lines[0])
    assert recorded["event_id"] == "demo-1:2"
    assert recorded["kind"] == "fill_applied"
    assert recorded["fill_quantity"] == 0.25


def test_two_processes_cannot_own_one_runtime_directory(tmp_path: Path) -> None:
    """같은 runtime 디렉터리를 두 프로세스가 쓰면 주문 소유권이 깨진다."""

    with RuntimeDirectory(tmp_path / "runtime").acquired():
        with pytest.raises(LiveRuntimeLockError):
            with RuntimeDirectory(tmp_path / "runtime").acquired():
                pass

    # 정상 종료 뒤에는 다시 잡을 수 있다.
    with RuntimeDirectory(tmp_path / "runtime").acquired():
        pass


def test_known_signature_rejection_repair_preserves_backup_and_audit(tmp_path: Path) -> None:
    fixture = Path(__file__).parent / "fixtures/legacy_binance_signature_rejection_checkpoint.json"
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    checkpoint = runtime / "checkpoint.json"
    original = fixture.read_bytes()
    checkpoint.write_bytes(original)
    backup = tmp_path / "evidence/checkpoint.before.json"
    audit = tmp_path / "evidence/repair.json"

    receipt = repair_known_binance_signature_rejection(
        runtime,
        backup_path=backup,
        audit_path=audit,
        expected_checkpoint_sha256=hashlib.sha256(original).hexdigest(),
        reason="Binance -1022 definitive rejection captured before any venue order id existed",
    )

    repaired = json.loads(checkpoint.read_text(encoding="utf-8"))
    assert repaired["orders"][0]["client_order_id"] == (KNOWN_BINANCE_SIGNATURE_REJECTION_CLIENT_ID)
    assert repaired["orders"][0]["status"] == "rejected"
    assert repaired["orders"][0]["order_id"] is None
    assert repaired["revision"] == 4
    assert backup.read_bytes() == original
    evidence = json.loads(audit.read_text(encoding="utf-8"))
    assert evidence["status"] == "completed"
    assert evidence["evidence"] == {"code": -1022, "venue": "binance"}
    assert evidence["before_sha256"] == receipt.before_sha256
    assert evidence["after_sha256"] == receipt.after_sha256
    assert receipt.client_order_id == KNOWN_BINANCE_SIGNATURE_REJECTION_CLIENT_ID
    restored = asyncio.run(FileExecutionRepository(checkpoint).load_checkpoint())
    assert restored is not None
    assert restored.orders[0].status is ExecutionStatus.REJECTED


def test_known_repair_refuses_unreviewed_checkpoint_drift_without_artifacts(
    tmp_path: Path,
) -> None:
    fixture = Path(__file__).parent / "fixtures/legacy_binance_signature_rejection_checkpoint.json"
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    checkpoint = runtime / "checkpoint.json"
    document = json.loads(fixture.read_text(encoding="utf-8"))
    document["orders"][0]["cumulative_filled_quantity"] = 0.1
    checkpoint.write_text(json.dumps(document), encoding="utf-8")
    before = checkpoint.read_bytes()
    backup = tmp_path / "evidence/checkpoint.before.json"
    audit = tmp_path / "evidence/repair.json"

    with pytest.raises(ValueError, match="hash does not match"):
        repair_known_binance_signature_rejection(
            runtime,
            backup_path=backup,
            audit_path=audit,
            expected_checkpoint_sha256=hashlib.sha256(fixture.read_bytes()).hexdigest(),
            reason="captured Binance -1022 evidence",
        )

    assert checkpoint.read_bytes() == before
    assert not backup.exists()
    assert not audit.exists()


async def test_a_decision_price_is_stored_only_when_an_order_has_one(tmp_path: Path) -> None:
    """시장가 기준가는 있을 때만 쓴다.

    이전 엔진은 모르는 필드를 거부하므로, 기준가가 없는 체크포인트는 롤백 대상
    엔진도 그대로 읽어야 한다. 있으면 저장한 그대로 돌아온다.
    """

    from dataclasses import replace

    path = tmp_path / "checkpoint.json"
    repository = FileExecutionRepository(path)
    await repository.save_checkpoint(_checkpoint())
    (stored,) = json.loads(path.read_text(encoding="utf-8"))["orders"]
    assert "reference_price" not in stored

    priced = replace(_checkpoint(), orders=(replace(_snapshot(), reference_price=101.5),))
    await repository.save_checkpoint(priced)
    (stored,) = json.loads(path.read_text(encoding="utf-8"))["orders"]
    assert stored["reference_price"] == 101.5
    assert await repository.load_checkpoint() == priced


async def test_an_entry_capital_is_stored_only_when_an_order_has_one(tmp_path: Path) -> None:
    from dataclasses import replace

    from ohlryn.live import EntryCapital

    path = tmp_path / "checkpoint.json"
    repository = FileExecutionRepository(path)
    await repository.save_checkpoint(_checkpoint())
    document = json.loads(path.read_text(encoding="utf-8"))
    assert "entry_capital" not in document["orders"][0]
    assert "entry_capital" not in document["pending_events"][0]

    capital = EntryCapital(account_capital=1_000.0, account_unrealized_pnl=None, weight=0.5)
    sized = replace(
        _checkpoint(),
        orders=(replace(_snapshot(), entry_capital=capital),),
        pending_events=(replace(_event(), entry_capital=capital),),
    )
    await repository.save_checkpoint(sized)
    assert await repository.load_checkpoint() == sized

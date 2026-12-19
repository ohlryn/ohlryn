"""Strategy-owned decrease admission at the runner/coordinator boundary."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from _control_fixtures import (
    NOW,
    PAIR,
    RAW_PAIR,
    AdmissionVenue,
    VenueWithMinimums,
    admission_holding,
    admission_setup,
    decrease_intent,
    venue_order,
)
from _execution_doubles import MemoryRepository, NullEventSink

from ohlryn.application.live.decrease_admission import StrategyDecreaseAdmission
from ohlryn.application.live.position_ledger import LedgerFedSink, LivePositionLedger
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.live import (
    ExecutionOrderRole,
    InstrumentSymbols,
    LiveExecutionCoordinator,
    OrderIntent,
    OrderSide,
    OrderStatus,
    StrategyRisk,
)
from ohlryn.models.trade import OrderType


async def _race(tmp_path, *, side: OrderSide = OrderSide.SELL):
    setup = await admission_setup(tmp_path, side=side)
    _store, _ledger, _venue, _repository, _coordinator, admission, close = setup
    assert await admission.submit(close) is False
    return setup[:-1]


@pytest.mark.parametrize(
    ("executed", "expected_primary"),
    [(1.0, []), (0.4, [0.6]), (0.0, [1.0])],
    ids=["full-fill", "partial-fill", "zero-fill"],
)
@pytest.mark.parametrize("side", [OrderSide.SELL, OrderSide.BUY], ids=["long", "short"])
async def test_terminal_protector_resumes_only_the_current_strategy_remainder(
    tmp_path,
    executed: float,
    expected_primary: list[float],
    side: OrderSide,
) -> None:
    store, ledger, venue, _repository, coordinator, admission = await _race(tmp_path, side=side)

    snapshot = await coordinator.on_exchange_update(
        venue_order(
            status=OrderStatus.FILLED if executed == 1.0 else OrderStatus.CANCELED,
            executed=executed,
            side=side,
        )
    )
    await admission.on_projection(PAIR)

    position = ledger.position(PAIR, "strategy-a")
    assert (0.0 if position is None else position.current_amount) == pytest.approx(1.0 - executed)
    assert [order["amount"] for order in venue.created[1:]] == pytest.approx(expected_primary)
    assert venue.created[0]["reduce_only"] is False
    assert all(order["reduce_only"] is False for order in venue.created[1:])
    assert snapshot is not None and snapshot.status.is_terminal
    store.close()


async def test_cancel_pending_never_submits_a_signed_decrease(tmp_path) -> None:
    store, _ledger, venue, _repository, coordinator, admission = await _race(tmp_path)

    await admission.on_projection(PAIR)

    protector = coordinator.get_order("protector")
    assert protector is not None and protector.status.value == "cancel_pending"
    assert venue.created[1:] == []
    store.close()


@pytest.mark.parametrize("target_type", [OrderType.TAKE_PROFIT_MARKET, OrderType.LIMIT])
async def test_both_stop_and_take_profit_must_be_terminal_before_resume(
    tmp_path, target_type
) -> None:
    store, _ledger, venue, _repository, coordinator, admission, close = await admission_setup(
        tmp_path
    )
    take_profit = OrderIntent(
        client_order_id="take-profit",
        symbol=PAIR,
        side=OrderSide.SELL,
        order_type=target_type,
        amount=1.0,
        price=110.0,
        reduce_only=True,
        role=ExecutionOrderRole.PROTECTIVE,
        rests=True,
        strategy_id="strategy-a",
        logical_risk=StrategyRisk.DECREASE,
    )
    await coordinator.submit(take_profit)

    assert await admission.submit(close) is False
    assert venue.cancelled == ["venue-1", "venue-2"]

    await coordinator.on_exchange_update(venue_order(status=OrderStatus.CANCELED, executed=0.0))
    await admission.on_projection(PAIR)
    assert venue.created[2:] == []

    await coordinator.on_exchange_update(
        venue_order(
            client_order_id="take-profit",
            order_id="venue-2",
            order_type=target_type,
            status=OrderStatus.CANCELED,
            executed=0.0,
        )
    )
    await admission.on_projection(PAIR)

    assert [order["amount"] for order in venue.created[2:]] == pytest.approx([1.0])
    store.close()


async def test_duplicate_and_out_of_order_terminal_fill_releases_once(tmp_path) -> None:
    store, ledger, venue, _repository, coordinator, admission = await _race(tmp_path)
    terminal = venue_order(status=OrderStatus.CANCELED, executed=0.4)

    for update in (
        terminal,
        terminal,
        replace(
            terminal,
            status=OrderStatus.PARTIALLY_FILLED,
            exec_qty=0.2,
            exec_quote=18.0,
            updated_at=NOW - timedelta(seconds=1),
        ),
    ):
        await coordinator.on_exchange_update(update)
        await admission.on_projection(RAW_PAIR)

    position = ledger.position(PAIR, "strategy-a")
    assert position is not None and position.current_amount == pytest.approx(0.6)
    assert [order["amount"] for order in venue.created[1:]] == pytest.approx([0.6])
    store.close()


async def test_tick_retries_terminal_fill_projection_and_resumes_deferred_decrease(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, ledger, venue, _repository, coordinator, admission = await _race(tmp_path)
    save_projected_fill = store.save_projected_fill
    failed = False

    async def fail_once(*args, **kwargs):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("projection unavailable")
        return await save_projected_fill(*args, **kwargs)

    monkeypatch.setattr(store, "save_projected_fill", fail_once)
    terminal = venue_order(status=OrderStatus.CANCELED, executed=0.4)

    await coordinator.on_exchange_update(terminal)
    await admission.on_projection(PAIR)

    position = ledger.position(PAIR, "strategy-a")
    assert position is not None and position.current_amount == pytest.approx(1.0)
    assert venue.created[1:] == []

    changed = await coordinator.tick(NOW + timedelta(seconds=1))
    for symbol in {order.symbol for order in changed}:
        await admission.on_projection(symbol)

    assert position.current_amount == pytest.approx(0.6)
    assert venue.queries == []
    assert [order["amount"] for order in venue.created[1:]] == pytest.approx([0.6])
    store.close()


async def test_tick_preserves_projection_retry_when_outbox_ack_save_fails(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, ledger, venue, repository, coordinator, admission = await _race(tmp_path)
    save_projected_fill = store.save_projected_fill
    projection_failed = False

    async def fail_projection_once(*args, **kwargs):
        nonlocal projection_failed
        if not projection_failed:
            projection_failed = True
            raise OSError("projection unavailable")
        return await save_projected_fill(*args, **kwargs)

    monkeypatch.setattr(store, "save_projected_fill", fail_projection_once)
    await coordinator.on_exchange_update(venue_order(status=OrderStatus.CANCELED, executed=0.4))

    save_checkpoint = repository.save_checkpoint
    checkpoint_saves = 0

    async def fail_fill_ack_once(checkpoint):
        nonlocal checkpoint_saves
        checkpoint_saves += 1
        if checkpoint_saves == 2:
            raise OSError("outbox ACK unavailable")
        await save_checkpoint(checkpoint)

    monkeypatch.setattr(repository, "save_checkpoint", fail_fill_ack_once)

    with pytest.raises(OSError, match="outbox ACK unavailable"):
        await coordinator.tick(NOW + timedelta(seconds=1))

    assert coordinator.has_pending_fill_projection("protector")
    assert venue.created[1:] == []

    changed = await coordinator.tick(NOW + timedelta(seconds=2))
    for symbol in {order.symbol for order in changed}:
        await admission.on_projection(symbol)

    position = ledger.position(PAIR, "strategy-a")
    assert position is not None and position.current_amount == pytest.approx(0.6)
    assert venue.queries == []
    assert [order["amount"] for order in venue.created[1:]] == pytest.approx([0.6])
    store.close()


async def test_an_unprojected_terminal_dependency_is_not_retired(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, ledger, venue, _repository, coordinator, _admission = await _race(tmp_path)

    async def fail_projection(*args, **kwargs):
        raise OSError("projection unavailable")

    monkeypatch.setattr(store, "save_projected_fill", fail_projection)
    await coordinator.on_exchange_update(venue_order(status=OrderStatus.FILLED, executed=1.0))

    first = await coordinator.tick(NOW + timedelta(days=1))
    second = await coordinator.tick(NOW + timedelta(days=2))

    assert first == second == ()
    assert coordinator.get_order("protector") is not None
    assert coordinator.has_pending_fill_projection("protector")
    position = ledger.position(PAIR, "strategy-a")
    assert position is not None and position.current_amount == pytest.approx(1.0)
    assert venue.queries == []
    assert venue.created[1:] == []
    store.close()


async def test_restart_pending_terminal_fill_converges_on_coordinator_tick(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _ledger, _venue, repository, coordinator, _admission = await _race(tmp_path)

    async def fail_projection(*args, **kwargs):
        raise OSError("projection unavailable")

    monkeypatch.setattr(store, "save_projected_fill", fail_projection)
    await coordinator.on_exchange_update(venue_order(status=OrderStatus.CANCELED, executed=0.4))
    store.close()

    reopened = SqliteTradeStore(tmp_path / "trades.db")
    ledger = LivePositionLedger(reopened)
    await ledger.restore()
    venue = AdmissionVenue()
    symbols = InstrumentSymbols.bind((PAIR,), lambda _symbol: RAW_PAIR)
    restored_coordinator = LiveExecutionCoordinator(
        venue,  # type: ignore[arg-type]
        repository,
        LedgerFedSink(ledger, NullEventSink(), {"strategy-a": 1}),
        instrument_symbols=symbols,
    )
    save_projected_fill = reopened.save_projected_fill
    failed = False

    async def fail_once(*args, **kwargs):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("projection still unavailable")
        return await save_projected_fill(*args, **kwargs)

    monkeypatch.setattr(reopened, "save_projected_fill", fail_once)
    await restored_coordinator.recover([])
    restored_admission = StrategyDecreaseAdmission(
        restored_coordinator,
        ledger,
        symbols,
        state_store=reopened,
    )
    await restored_admission.restore()

    changed = await restored_coordinator.tick(NOW + timedelta(seconds=1))
    for symbol in {order.symbol for order in changed}:
        await restored_admission.on_projection(symbol)

    position = ledger.position(PAIR, "strategy-a")
    assert position is not None and position.current_amount == pytest.approx(0.6)
    assert venue.queries == []
    assert [order["amount"] for order in venue.created] == pytest.approx([0.6])
    assert not restored_coordinator.has_pending_fill_projection("protector")
    assert await reopened.get_kv("live.strategy-decrease-admission.v1") is None
    reopened.close()


async def test_a_terminal_protector_with_an_unprojected_fill_blocks_new_decrease(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _ledger, venue, _repository, coordinator, admission, close = await admission_setup(
        tmp_path
    )

    async def fail_projection(*args, **kwargs):
        raise OSError("projection unavailable")

    monkeypatch.setattr(store, "save_projected_fill", fail_projection)
    await coordinator.on_exchange_update(venue_order(status=OrderStatus.FILLED, executed=1.0))

    assert await admission.submit(close) is False
    assert venue.created[1:] == []
    store.close()


async def test_an_unprojected_primary_fill_cannot_release_its_reservation(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, ledger, venue, _repository, coordinator, admission, close = await admission_setup(
        tmp_path
    )
    await coordinator.on_exchange_update(venue_order(status=OrderStatus.CANCELED, executed=0.0))
    prior = OrderIntent(
        client_order_id="prior-close",
        symbol=PAIR,
        side=OrderSide.SELL,
        order_type=OrderType.MARKET,
        amount=0.4,
        reduce_only=False,
        strategy_id="strategy-a",
        logical_risk=StrategyRisk.DECREASE,
    )
    await coordinator.submit(prior)
    save_projected_fill = store.save_projected_fill
    failed = False

    async def fail_once(*args, **kwargs):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("projection unavailable")
        return await save_projected_fill(*args, **kwargs)

    monkeypatch.setattr(store, "save_projected_fill", fail_once)
    terminal = venue_order(
        client_order_id="prior-close",
        order_id="venue-2",
        order_type=OrderType.MARKET,
        status=OrderStatus.FILLED,
        executed=0.4,
        original=0.4,
    )
    await coordinator.on_exchange_update(terminal)

    assert await admission.submit(close) is False
    assert venue.created[2:] == []
    assert venue.cancelled == []

    await coordinator.on_exchange_update(terminal)
    await admission.on_projection(PAIR)

    position = ledger.position(PAIR, "strategy-a")
    assert position is not None and position.current_amount == pytest.approx(0.6)
    assert [order["amount"] for order in venue.created[2:]] == pytest.approx([0.6])
    store.close()


async def test_a_deferred_close_adopts_a_new_projection_dependency(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, ledger, venue, _repository, coordinator, admission = await _race(tmp_path)
    prior = OrderIntent(
        client_order_id="prior-close",
        symbol=PAIR,
        side=OrderSide.SELL,
        order_type=OrderType.MARKET,
        amount=0.4,
        reduce_only=False,
        strategy_id="strategy-a",
        logical_risk=StrategyRisk.DECREASE,
    )
    await coordinator.submit(prior)
    save_projected_fill = store.save_projected_fill

    async def fail_prior(*args, **kwargs):
        if kwargs.get("client_order_id") == "prior-close":
            raise OSError("primary projection unavailable")
        return await save_projected_fill(*args, **kwargs)

    monkeypatch.setattr(store, "save_projected_fill", fail_prior)
    primary_terminal = venue_order(
        client_order_id="prior-close",
        order_id="venue-2",
        order_type=OrderType.MARKET,
        status=OrderStatus.FILLED,
        executed=0.4,
        original=0.4,
    )
    await coordinator.on_exchange_update(primary_terminal)
    await coordinator.on_exchange_update(venue_order(status=OrderStatus.CANCELED, executed=0.0))

    await admission.on_projection(PAIR)

    assert venue.created[2:] == []
    document = await store.get_kv("live.strategy-decrease-admission.v1")
    assert isinstance(document, dict)
    assert document["deferred"][0]["dependency_ids"] == ["protector", "prior-close"]

    monkeypatch.setattr(store, "save_projected_fill", save_projected_fill)
    await coordinator.on_exchange_update(primary_terminal)
    await admission.on_projection(PAIR)

    position = ledger.position(PAIR, "strategy-a")
    assert position is not None and position.current_amount == pytest.approx(0.6)
    assert [order["amount"] for order in venue.created[2:]] == pytest.approx([0.6])
    store.close()


async def test_a_fully_filled_protector_before_admission_submits_no_primary(tmp_path) -> None:
    store, ledger, venue, _repository, coordinator, admission, close = await admission_setup(
        tmp_path
    )
    await coordinator.on_exchange_update(venue_order(status=OrderStatus.FILLED, executed=1.0))

    assert await admission.submit(close) is False
    assert ledger.position(PAIR, "strategy-a") is None
    assert venue.created[1:] == []
    assert venue.cancelled == []
    store.close()


async def test_a_projected_terminal_protector_keeps_new_decrease_in_memory(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, ledger, venue, _repository, coordinator, admission, close = await admission_setup(
        tmp_path
    )
    await coordinator.on_exchange_update(venue_order(status=OrderStatus.CANCELED, executed=0.4))

    async def unexpected_projection_lookup(*args, **kwargs):
        raise AssertionError("the in-memory outbox already proves projection completion")

    monkeypatch.setattr(store, "fill_projection_applied", unexpected_projection_lookup)

    assert await admission.submit(close) is True
    position = ledger.position(PAIR, "strategy-a")
    assert position is not None and position.current_amount == pytest.approx(0.6)
    assert [order["amount"] for order in venue.created[1:]] == pytest.approx([0.6])
    store.close()


async def test_restart_uses_one_bounded_order_query_to_finish_a_pending_cancel(
    tmp_path,
) -> None:
    store, _ledger, _venue, repository, _coordinator, admission = await _race(tmp_path)
    store.close()

    reopened = SqliteTradeStore(tmp_path / "trades.db")
    ledger = LivePositionLedger(reopened)
    await ledger.restore()
    venue = AdmissionVenue()
    venue.recovered = venue_order(status=OrderStatus.CANCELED, executed=0.4)
    symbols = InstrumentSymbols.bind((PAIR,), lambda _symbol: RAW_PAIR)
    coordinator = LiveExecutionCoordinator(
        venue,  # type: ignore[arg-type]
        repository,
        LedgerFedSink(ledger, NullEventSink(), {"strategy-a": 1}),
        instrument_symbols=symbols,
    )
    await coordinator.recover([])
    recovered = StrategyDecreaseAdmission(
        coordinator,
        ledger,
        symbols,
        state_store=reopened,
    )

    await recovered.restore()
    await recovered.recover(venue)  # type: ignore[arg-type]

    assert venue.queries == ["venue-1"]
    assert [order["amount"] for order in venue.created] == pytest.approx([0.6])
    assert await reopened.get_kv("live.strategy-decrease-admission.v1") is None
    reopened.close()


async def test_websocket_gap_uses_the_existing_due_order_poll_as_fallback(tmp_path) -> None:
    store, ledger, venue, _repository, coordinator, admission = await _race(tmp_path)
    venue.recovered = venue_order(status=OrderStatus.CANCELED, executed=0.4)

    changed = await coordinator.tick(datetime.now(UTC) + timedelta(seconds=11))
    for symbol in {order.symbol for order in changed}:
        await admission.on_projection(symbol)

    position = ledger.position(PAIR, "strategy-a")
    assert position is not None and position.current_amount == pytest.approx(0.6)
    assert venue.queries == ["venue-1"]
    assert [order["amount"] for order in venue.created[1:]] == pytest.approx([0.6])
    store.close()


async def test_tick_without_pending_outbox_has_no_network_or_checkpoint_write(tmp_path) -> None:
    store, _ledger, venue, repository, coordinator, _admission, _close = await admission_setup(
        tmp_path
    )
    checkpoint = repository.checkpoint

    changed = await coordinator.tick(NOW)

    assert changed == ()
    assert venue.queries == []
    assert repository.checkpoint is checkpoint
    store.close()


async def test_no_conflict_decrease_uses_only_the_submit_transport(tmp_path) -> None:
    store = SqliteTradeStore(tmp_path / "trades.db")
    ledger = LivePositionLedger(store)
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id="strategy-a",
        side=OrderSide.BUY,
        quantity=1.0,
        price=100.0,
        at=NOW,
        order_id="entry",
        client_order_id="entry",
    )
    venue = AdmissionVenue()
    symbols = InstrumentSymbols.bind((PAIR,), lambda _symbol: RAW_PAIR)
    coordinator = LiveExecutionCoordinator(
        venue,  # type: ignore[arg-type]
        MemoryRepository(),
        LedgerFedSink(ledger, NullEventSink(), {"strategy-a": 1}),
        instrument_symbols=symbols,
    )
    admission = StrategyDecreaseAdmission(coordinator, ledger, symbols)

    submitted = await admission.submit(
        OrderIntent(
            client_order_id="close",
            symbol=PAIR,
            side=OrderSide.SELL,
            order_type=OrderType.MARKET,
            amount=1.0,
            reduce_only=False,
            strategy_id="strategy-a",
            logical_risk=StrategyRisk.DECREASE,
        )
    )

    assert submitted is True
    assert len(venue.created) == 1
    assert venue.queries == []
    assert venue.cancelled == []
    store.close()


async def test_a_pre_admission_trade_store_restores_with_no_migration(tmp_path) -> None:
    store = SqliteTradeStore(tmp_path / "trades.db")
    await store.set_kv("existing-strategy-state", {"kept": True})
    ledger = LivePositionLedger(store)
    symbols = InstrumentSymbols.bind((PAIR,), lambda _symbol: RAW_PAIR)
    admission = StrategyDecreaseAdmission(
        LiveExecutionCoordinator(
            AdmissionVenue(),  # type: ignore[arg-type]
            MemoryRepository(),
            LedgerFedSink(ledger, NullEventSink(), {}),
            instrument_symbols=symbols,
        ),
        ledger,
        symbols,
        state_store=store,
    )

    await admission.restore()

    assert await store.get_kv("existing-strategy-state") == {"kept": True}
    assert await store.get_kv("live.strategy-decrease-admission.v1") is None
    store.close()


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [("row", "dependency_ids", []), ("intent", "reduce_only", True)],
)
async def test_corrupt_deferred_state_fails_closed(
    tmp_path, section: str, field: str, value: object
) -> None:
    store, ledger, _venue, _repository, coordinator, _admission = await _race(tmp_path)
    document = await store.get_kv("live.strategy-decrease-admission.v1")
    assert isinstance(document, dict)
    row = document["deferred"][0]
    target = row if section == "row" else row["intent"]
    target[field] = value
    await store.set_kv("live.strategy-decrease-admission.v1", document)
    symbols = InstrumentSymbols.bind((PAIR,), lambda _symbol: RAW_PAIR)
    restored = StrategyDecreaseAdmission(
        coordinator,
        ledger,
        symbols,
        state_store=store,
    )

    with pytest.raises(ValueError):
        await restored.restore()

    store.close()


async def test_concurrent_decreases_reserve_one_strategy_position_once(tmp_path) -> None:
    store = SqliteTradeStore(tmp_path / "trades.db")
    ledger = LivePositionLedger(store)
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id="grid",
        side=OrderSide.BUY,
        quantity=1.0,
        price=100.0,
        at=NOW,
        order_id="entry",
        client_order_id="entry",
    )
    venue = AdmissionVenue()
    symbols = InstrumentSymbols.bind((PAIR,), lambda _symbol: RAW_PAIR)
    coordinator = LiveExecutionCoordinator(
        venue,  # type: ignore[arg-type]
        MemoryRepository(),
        LedgerFedSink(ledger, NullEventSink(), {"grid": 1}),
        instrument_symbols=symbols,
    )
    admission = StrategyDecreaseAdmission(coordinator, ledger, symbols)

    intents = tuple(
        OrderIntent(
            client_order_id=f"grid-close-{index}",
            symbol=PAIR,
            side=OrderSide.SELL,
            order_type=OrderType.MARKET,
            amount=0.7,
            reduce_only=False,
            strategy_id="grid",
            logical_risk=StrategyRisk.DECREASE,
            tag="grid",
        )
        for index in range(2)
    )

    assert await asyncio.gather(*(admission.submit(intent) for intent in intents)) == [True, True]
    assert [order["amount"] for order in venue.created] == pytest.approx([0.7, 0.3])
    assert sum(order["amount"] for order in venue.created) == pytest.approx(1.0)
    store.close()


async def test_opposing_strategies_reserve_only_their_own_ownership(tmp_path) -> None:
    store = SqliteTradeStore(tmp_path / "trades.db")
    ledger = LivePositionLedger(store)
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id="ensemble-long",
        side=OrderSide.BUY,
        quantity=1.0,
        price=100.0,
        at=NOW,
        order_id="long-entry",
        client_order_id="long-entry",
    )
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id="ensemble-short",
        side=OrderSide.SELL,
        quantity=2.0,
        price=100.0,
        at=NOW,
        order_id="short-entry",
        client_order_id="short-entry",
    )
    venue = AdmissionVenue()
    symbols = InstrumentSymbols.bind((PAIR,), lambda _symbol: RAW_PAIR)
    coordinator = LiveExecutionCoordinator(
        venue,  # type: ignore[arg-type]
        MemoryRepository(),
        LedgerFedSink(
            ledger,
            NullEventSink(),
            {"ensemble-long": 1, "ensemble-short": 1},
        ),
        instrument_symbols=symbols,
    )
    admission = StrategyDecreaseAdmission(coordinator, ledger, symbols)

    for strategy_id, side, amount in (
        ("ensemble-long", OrderSide.SELL, 0.8),
        ("ensemble-short", OrderSide.BUY, 1.5),
    ):
        assert await admission.submit(
            OrderIntent(
                client_order_id=f"{strategy_id}-close",
                symbol=PAIR,
                side=side,
                order_type=OrderType.MARKET,
                amount=amount,
                reduce_only=False,
                strategy_id=strategy_id,
                logical_risk=StrategyRisk.DECREASE,
                tag="ensemble",
            )
        )

    assert [order["amount"] for order in venue.created] == pytest.approx([0.8, 1.5])
    assert all(order["reduce_only"] is False for order in venue.created)
    assert venue.queries == []
    store.close()


async def test_deferred_state_saved_with_the_old_version_key_restores() -> None:
    from unittest.mock import AsyncMock, MagicMock

    from ohlryn.application.live.decrease_admission import StrategyDecreaseAdmission

    store = MagicMock()
    store.get_kv = AsyncMock(return_value={"version": 1, "deferred": []})
    admission = StrategyDecreaseAdmission(MagicMock(), MagicMock(), MagicMock(), state_store=store)
    await admission.restore()


async def test_opposing_venue_stops_project_only_their_own_fills(tmp_path) -> None:
    store = SqliteTradeStore(tmp_path / "trades.db")
    ledger = LivePositionLedger(store)
    for strategy_id, side, amount in (
        ("long", OrderSide.BUY, 3.0),
        ("short", OrderSide.SELL, 2.0),
    ):
        await ledger.apply_fill(
            pair=PAIR,
            strategy_id=strategy_id,
            side=side,
            quantity=amount,
            price=100.0,
            at=NOW,
            order_id=f"{strategy_id}-entry",
            client_order_id=f"{strategy_id}-entry",
        )
    venue = AdmissionVenue()
    symbols = InstrumentSymbols.bind((PAIR,), lambda _symbol: RAW_PAIR)
    coordinator = LiveExecutionCoordinator(
        venue,  # type: ignore[arg-type]
        MemoryRepository(),
        LedgerFedSink(ledger, NullEventSink(), {"long": 1, "short": 1}),
        instrument_symbols=symbols,
    )
    for strategy_id, side, amount, level in (
        ("long", OrderSide.SELL, 3.0, 90.0),
        ("short", OrderSide.BUY, 2.0, 130.0),
    ):
        await coordinator.submit(
            OrderIntent(
                client_order_id=f"{strategy_id}-stop",
                symbol=PAIR,
                side=side,
                order_type=OrderType.STOP_MARKET,
                amount=amount,
                price=level,
                reduce_only=False,
                role=ExecutionOrderRole.PROTECTIVE,
                rests=True,
                strategy_id=strategy_id,
                logical_risk=StrategyRisk.DECREASE,
            )
        )
    assert [(o["side"], o["amount"], o["reduce_only"]) for o in venue.created] == [
        ("SELL", 3.0, False),
        ("BUY", 2.0, False),
    ]
    assert coordinator.get_order("long-stop").last_venue_observed_at is None
    await coordinator.on_exchange_update(
        venue_order(
            client_order_id="long-stop",
            order_id="venue-1",
            side=OrderSide.SELL,
            status=OrderStatus.PENDING,
            executed=0.0,
            original=3.0,
        )
    )
    assert coordinator.get_order("long-stop").last_venue_observed_at is not None

    long_fill = venue_order(
        client_order_id="long-stop",
        order_id="venue-1",
        side=OrderSide.SELL,
        status=OrderStatus.FILLED,
        executed=3.0,
        original=3.0,
    )
    await coordinator.on_exchange_update(long_fill)
    await coordinator.on_exchange_update(long_fill)  # duplicate venue event
    assert ledger.position(PAIR, "long") is None
    assert ledger.position(PAIR, "short").current_amount == pytest.approx(2.0)

    await coordinator.on_exchange_update(
        venue_order(
            client_order_id="short-stop",
            order_id="venue-2",
            side=OrderSide.BUY,
            status=OrderStatus.FILLED,
            executed=2.0,
            original=2.0,
        )
    )
    assert ledger.position(PAIR, "short") is None
    store.close()


async def test_what_is_left_after_a_pending_decrease_is_a_whole_lot(tmp_path) -> None:
    """0.011 held with 0.001 already on its way out leaves 0.01, not 0.009999999999999998."""

    store = SqliteTradeStore(tmp_path / "trades.db")
    ledger = LivePositionLedger(store)
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id="strategy-a",
        side=OrderSide.BUY,
        quantity=0.011,
        price=100.0,
        at=NOW,
        order_id="entry",
        client_order_id="entry",
    )
    venue = AdmissionVenue()
    symbols = InstrumentSymbols.bind((PAIR,), lambda _symbol: RAW_PAIR)
    coordinator = LiveExecutionCoordinator(
        venue,  # type: ignore[arg-type]
        MemoryRepository(),
        LedgerFedSink(ledger, NullEventSink(), {"strategy-a": 1}),
        instrument_symbols=symbols,
    )
    admission = StrategyDecreaseAdmission(coordinator, ledger, symbols)

    def close(client_order_id: str, amount: float) -> OrderIntent:
        return OrderIntent(
            client_order_id=client_order_id,
            symbol=PAIR,
            side=OrderSide.SELL,
            order_type=OrderType.LIMIT,
            amount=amount,
            price=110.0,
            strategy_id="strategy-a",
            logical_risk=StrategyRisk.DECREASE,
        )

    assert await admission.submit(close("first", 0.001)) is True
    assert await admission.submit(close("rest", 0.011)) is True

    assert [order["amount"] for order in venue.created] == [0.001, 0.01]
    store.close()


@pytest.mark.parametrize(
    ("held", "requested", "price", "sent", "min_quantity"),
    [
        # Half of 0.013 at 85k leaves 0.007, worth $595: a real position, kept.
        (0.013, 0.006, 85_000.0, 0.006, 0.001),
        # 0.0125 of 0.013 leaves 0.0005, under the 0.001 minimum quantity.
        (0.013, 0.0125, 85_000.0, 0.013, 0.001),
        # 0.003 left is a whole number of steps, but under a 0.005 minimum.
        (0.013, 0.01, 85_000.0, 0.013, 0.005),
        # Half of 0.002 at 40k leaves 0.001, worth $40: under $50 and its headroom.
        (0.002, 0.001, 40_000.0, 0.002, 0.001),
        # 0.001 left at 52k is $52: over $50, inside the headroom for the price to move.
        (0.002, 0.001, 52_000.0, 0.002, 0.001),
        # A live account's float-residue lot is the lot, not a remainder, and is
        # sent as the venue receives it.
        (0.0009999999999999992, 0.0009999999999999992, 85_000.0, 0.001, 0.001),
    ],
    ids=[
        "large-partial-kept",
        "below-one-step",
        "below-min-qty",
        "below-min-notional",
        "inside-headroom",
        "residue-lot",
    ],
)
async def test_a_decrease_takes_a_remainder_too_small_to_close_on_its_own(
    tmp_path, held, requested, price, sent, min_quantity
) -> None:
    venue = VenueWithMinimums(price=price, min_quantity=min_quantity)
    store, admission = await admission_holding(tmp_path, venue, held)
    try:
        assert await admission.submit(decrease_intent("reduce", requested)) is True
        assert [order["amount"] for order in venue.created] == [sent]
        assert venue.created[0]["reduce_only"] is False
    finally:
        store.close()


async def test_a_close_under_the_minimum_value_goes_reduce_only_when_the_account_holds_it(
    tmp_path,
) -> None:
    """ETH-like: 0.003 at $2,500 is $7.50 against a $20 minimum; reduce-only is exempt."""

    venue = VenueWithMinimums(price=2_500.0, min_notional=20.0, account=("LONG", 0.01))
    store, admission = await admission_holding(tmp_path, venue, 0.003)
    try:
        assert await admission.submit(decrease_intent("close", 0.003)) is True
        assert venue.created[0]["amount"] == 0.003
        assert venue.created[0]["reduce_only"] is True
    finally:
        store.close()


@pytest.mark.parametrize(
    "account",
    [None, ("SHORT", 0.01), ("LONG", 0.002)],
    ids=["flat", "other-side", "too-small"],
)
async def test_a_close_under_the_minimum_value_is_reported_once_when_reduce_only_cannot_take_it(
    tmp_path, caplog, account
) -> None:
    venue = VenueWithMinimums(price=2_500.0, min_notional=20.0, account=account)
    store, admission = await admission_holding(tmp_path, venue, 0.003)
    try:
        with caplog.at_level("ERROR", logger="ohlryn.live"):
            for attempt in range(3):
                assert await admission.submit(decrease_intent(f"close-{attempt}", 0.003)) is False

        assert venue.created == []
        assert admission.shortfall("close-2") == "notional"
        assert len([r for r in caplog.records if "not sending decrease" in r.message]) == 1
    finally:
        store.close()


async def test_a_holding_under_the_minimum_quantity_is_never_sent_and_reported_once(
    tmp_path, caplog
) -> None:
    """Sent, it is refused before it leaves; the driver would ask again every tick."""

    venue = VenueWithMinimums(price=85_000.0, account=("LONG", 0.0004))
    store, admission = await admission_holding(tmp_path, venue, 0.0004)
    try:
        with caplog.at_level("ERROR", logger="ohlryn.live"):
            for attempt in range(3):
                assert await admission.submit(decrease_intent(f"close-{attempt}", 0.0004)) is False

        assert venue.created == []
        # Only the latest attempt is remembered: the driver asks under a new id each tick.
        assert admission.shortfall("close-2") == "quantity"
        assert admission.shortfall("close-0") is None
        assert len([r for r in caplog.records if "not sending decrease" in r.message]) == 1
    finally:
        store.close()


async def test_a_tradable_amount_under_the_minimum_quantity_is_never_sent(tmp_path) -> None:
    """0.003 is whole steps, and still under a 0.005 minimum."""

    venue = VenueWithMinimums(price=85_000.0, min_quantity=0.005, account=("LONG", 0.003))
    store, admission = await admission_holding(tmp_path, venue, 0.003)
    try:
        assert await admission.submit(decrease_intent("close", 0.003)) is False
        assert venue.created == []
        assert admission.shortfall("close") == "quantity"
    finally:
        store.close()


async def test_a_reduce_only_decrease_under_the_minimum_value_is_sent_as_it_is(tmp_path) -> None:
    """Already exempt from the minimum order value; the account is not even asked."""

    venue = VenueWithMinimums(price=2_500.0, min_notional=20.0, account=None)
    store, admission = await admission_holding(tmp_path, venue, 0.003)
    try:
        assert await admission.submit(decrease_intent("close", 0.003, reduce_only=True)) is True
        assert venue.created[0]["reduce_only"] is True
    finally:
        store.close()


async def test_a_resting_venue_target_reserves_only_what_was_sent(tmp_path) -> None:
    """A 0.006 target on 0.013 leaves 0.007 to close, not 0.0065.

    The target is recorded at the quantity the venue received
    (`_venue_take_profit_quantity`); recorded at 0.0065 it would hold back
    half a lot the venue never put on its book.
    """

    venue = VenueWithMinimums(price=85_000.0)
    store, admission = await admission_holding(tmp_path, venue, 0.013)
    try:
        await admission._coordinator.submit(
            OrderIntent(
                client_order_id="target",
                symbol=PAIR,
                side=OrderSide.SELL,
                order_type=OrderType.TAKE_PROFIT_MARKET,
                amount=0.006,
                price=95_000.0,
                reduce_only=True,
                role=ExecutionOrderRole.PROTECTIVE,
                rests=True,
                strategy_id="strategy-a",
                logical_risk=StrategyRisk.DECREASE,
            )
        )

        assert admission._capacity(decrease_intent("close", 0.013), PAIR) == 0.007
    finally:
        store.close()


async def test_deferred_decrease_keeps_ownership_until_account_margin_admits_it(tmp_path):
    store, ledger, venue, _, coordinator, _ = await _race(tmp_path)
    await coordinator.on_exchange_update(venue_order(status=OrderStatus.CANCELED, executed=0))
    allowed = False

    async def checked_submit(intent):
        if not allowed:
            return False
        await coordinator.submit(intent)
        return True

    admission = StrategyDecreaseAdmission(
        coordinator,
        ledger,
        InstrumentSymbols.bind((PAIR,), lambda _symbol: RAW_PAIR),
        state_store=store,
        submit_order=checked_submit,
    )
    await admission.restore()
    assert await admission.on_projection(PAIR) == 0
    assert admission.deferred_request_id(PAIR, "strategy-a") is not None
    assert len(venue.created) == 1
    allowed = True
    assert await admission.on_projection(PAIR) == 1
    assert admission.deferred_request_id(PAIR, "strategy-a") is None
    assert len(venue.created) == 2
    store.close()

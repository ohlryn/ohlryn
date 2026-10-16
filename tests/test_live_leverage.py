"""Per-order leverage admission never changes a shared symbol with live exposure."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from ohlryn.application.live.handler import LiveContext
from ohlryn.application.live.position_ledger import LivePositionLedger
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.live import InstrumentSymbols, OrderIntent, OrderSide
from ohlryn.models.trade import OrderType

NOW = datetime(2026, 9, 13, tzinfo=UTC)
PAIR = "BTC/USDT:USDT"


class Venue:
    def __init__(self):
        self.positions = []
        self.orders = []
        self.changes = []
        self.maximum = 20
        self.on_change = None

    async def get_positions(self, *, retry_rate_limit=True):
        return self.positions

    async def get_open_orders_strict(self, symbol=None):
        return self.orders

    async def get_max_leverage(self, symbol):
        return self.maximum

    async def set_leverage_strict(self, symbol, leverage):
        if self.on_change:
            await self.on_change(symbol, leverage)
        self.changes.append((symbol, leverage))


@pytest.fixture
async def setup(tmp_path):
    store = SqliteTradeStore(tmp_path / "trades.db")
    venue = Venue()
    ledger = LivePositionLedger(store)
    pending = []
    context = LiveContext(
        NOW, venue, SimpleNamespace(all=lambda: tuple(pending)), True, store, ledger
    )
    symbols = InstrumentSymbols.bind((PAIR,), lambda _: "BTCUSDT")
    strategies = (SimpleNamespace(strategy_id="alpha", instrument_ids=(PAIR,), sizing_leverage=3),)
    yield venue, context, symbols, strategies, pending
    store.close()


def intent(*, leverage=5, client="manual", strategy="alpha"):
    return OrderIntent(
        client,
        PAIR,
        OrderSide.BUY,
        OrderType.MARKET,
        2,
        strategy_id=strategy,
        sizing_leverage=leverage,
    )


async def test_flat_symbol_override_is_write_ahead_durable_and_does_not_resize_order(setup):
    from ohlryn.application.live.leverage import LeverageAdmission

    venue, context, symbols, strategies, _ = setup
    admission = LeverageAdmission(venue, 10, strategies, symbols)

    async def inspect_write_ahead(symbol, leverage):
        restored = LeverageAdmission(venue, 10, strategies, symbols)
        await restored.restore(context.store)
        assert restored.bindings() == {PAIR: 5}

    venue.on_change = inspect_write_ahead
    request = intent()
    assert await admission.admit(request, context) == request
    assert venue.changes == [(PAIR, 5)]
    restarted = LeverageAdmission(venue, 10, strategies, symbols)
    await restarted.restore(context.store)
    assert restarted.bindings() == {PAIR: 5}
    await restarted.admit(intent(client="retry"), context)
    assert venue.changes == [(PAIR, 5)]


@pytest.mark.parametrize(
    "source",
    ["owned_position", "owned_pending", "external_position", "external_order", "unreadable"],
)
async def test_override_refuses_any_same_symbol_exposure_or_unavailable_account(setup, source):
    from ohlryn.application.live.leverage import LeverageAdmission, LeverageAdmissionError
    from ohlryn.live import ExecutionStatus, OrderStatus

    venue, context, symbols, strategies, pending = setup
    if source == "owned_position":
        await context.ledger.apply_fill(
            pair=PAIR,
            strategy_id="other",
            side=OrderSide.BUY,
            quantity=1,
            price=100,
            at=NOW,
            order_id="entry",
            client_order_id="entry",
        )
    elif source == "owned_pending":
        pending.append(SimpleNamespace(symbol="BTCUSDT", status=ExecutionStatus.PENDING))
    elif source == "external_position":
        venue.positions.append(SimpleNamespace(symbol="BTCUSDT", position_amount=1))
    elif source == "external_order":
        venue.orders.append(SimpleNamespace(symbol="BTCUSDT", status=OrderStatus.PENDING))
    else:
        venue.positions = None
    with pytest.raises(LeverageAdmissionError):
        await LeverageAdmission(venue, 10, strategies, symbols).admit(intent(), context)
    assert venue.changes == []


async def test_unrelated_account_activity_does_not_block_a_flat_symbol(setup):
    from ohlryn.application.live.leverage import LeverageAdmission
    from ohlryn.live import OrderStatus

    venue, context, symbols, strategies, _ = setup
    venue.positions = [SimpleNamespace(symbol="ETHUSDT", position_amount=1)]
    venue.orders = [SimpleNamespace(symbol="ETHUSDT", status=OrderStatus.PENDING)]
    await LeverageAdmission(venue, 10, strategies, symbols).admit(intent(), context)
    assert venue.changes == [(PAIR, 5)]


async def test_uncertain_change_survives_restart_and_only_same_flat_request_can_resume(setup):
    from ohlryn.application.live.leverage import LeverageAdmission, LeverageAdmissionError

    venue, context, symbols, strategies, _ = setup

    async def uncertain(*args):
        raise TimeoutError("venue reply lost")

    venue.on_change = uncertain
    admission = LeverageAdmission(venue, 10, strategies, symbols)
    with pytest.raises(TimeoutError):
        await admission.admit(intent(), context)
    restarted = LeverageAdmission(venue, 10, strategies, symbols)
    await restarted.restore(context.store)
    assert restarted.bindings() == {PAIR: 5}
    with pytest.raises(LeverageAdmissionError, match="original request"):
        await restarted.admit(intent(client="different"), context)
    pending = restarted.pending_binding(PAIR)
    assert pending["client_order_id"] == "manual" and pending["strategy_id"] == "alpha"
    pending["leverage"] = 99
    assert restarted.pending_binding(PAIR)["leverage"] == 5
    venue.on_change = None
    venue.positions = [SimpleNamespace(symbol="BTCUSDT", position_amount=1)]
    with pytest.raises(LeverageAdmissionError):
        await restarted.admit(intent(), context)
    venue.positions = []
    await restarted.admit(intent(), context)
    assert venue.changes == [(PAIR, 5)]


async def test_write_ahead_failure_prevents_venue_mutation(setup, monkeypatch):
    from ohlryn.application.live.leverage import LeverageAdmission

    venue, context, symbols, strategies, _ = setup

    async def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(context.store, "set_kv", fail)
    admission = LeverageAdmission(venue, 10, strategies, symbols)
    with pytest.raises(OSError):
        await admission.admit(intent(), context)
    assert venue.changes == [] and admission.bindings() == {}


@pytest.mark.parametrize("value", [0, -1, 2.5, float("nan"), True, 11])
async def test_invalid_or_over_account_limit_leverage_is_rejected(setup, value):
    from ohlryn.application.live.leverage import LeverageAdmission, LeverageAdmissionError

    venue, context, symbols, strategies, _ = setup
    # Exercise boundary validation even when a custom producer supplies an invalid typed value.
    request = intent()
    object.__setattr__(request, "sizing_leverage", value)
    with pytest.raises(LeverageAdmissionError):
        await LeverageAdmission(venue, 10, strategies, symbols).admit(request, context)
    assert venue.changes == []


async def test_instrument_limit_checked_but_unknown_limit_is_not_invented(setup):
    from ohlryn.application.live.leverage import LeverageAdmission, LeverageAdmissionError

    venue, context, symbols, strategies, _ = setup
    venue.maximum = 4
    admission = LeverageAdmission(venue, 10, strategies, symbols)
    with pytest.raises(LeverageAdmissionError, match="instrument limit"):
        await admission.admit(intent(), context)
    venue.maximum = None
    await admission.admit(intent(), context)
    assert venue.changes == [(PAIR, 5)]


async def test_decrease_does_not_change_or_revalidate_leverage(setup):
    from dataclasses import replace

    from ohlryn.application.live.leverage import LeverageAdmission
    from ohlryn.live import StrategyRisk

    venue, context, symbols, strategies, _ = setup
    venue.positions = None
    request = replace(intent(), logical_risk=StrategyRisk.DECREASE)
    assert await LeverageAdmission(venue, 2, strategies, symbols).admit(request, context) == request
    assert venue.changes == []


async def test_missing_account_ceiling_and_default_handler_sizing_are_not_invented(setup):
    from dataclasses import replace

    from ohlryn.application.live.leverage import LeverageAdmission

    venue, context, symbols, _, _ = setup
    strategies = (SimpleNamespace(strategy_id="alpha", instrument_ids=(PAIR,)),)
    admission = LeverageAdmission(venue, None, strategies, symbols)
    default = await admission.admit(replace(intent(), sizing_leverage=None), context)
    assert default.sizing_leverage == 1 and venue.changes == []
    await admission.admit(intent(), context)
    assert venue.changes == [(PAIR, 5)]


async def test_successful_venue_change_with_failed_confirmation_write_remains_pending(
    setup, monkeypatch
):
    from ohlryn.application.live.leverage import LeverageAdmission, LeverageAdmissionError

    venue, context, symbols, strategies, _ = setup
    save = context.store.set_kv
    writes = 0

    async def fail_confirmation(key, value):
        nonlocal writes
        writes += 1
        if writes == 2:
            raise OSError("confirmation disk full")
        await save(key, value)

    monkeypatch.setattr(context.store, "set_kv", fail_confirmation)
    with pytest.raises(OSError):
        await LeverageAdmission(venue, 10, strategies, symbols).admit(intent(), context)
    assert venue.changes == [(PAIR, 5)]
    restarted = LeverageAdmission(venue, 10, strategies, symbols)
    await restarted.restore(context.store)
    assert restarted.bindings() == {PAIR: 5}
    with pytest.raises(LeverageAdmissionError, match="original request"):
        await restarted.admit(intent(client="another"), context)
    await restarted.admit(intent(), context)
    assert venue.changes == [(PAIR, 5), (PAIR, 5)]


async def test_restore_rejects_corrupt_bindings_without_contacting_venue(setup, monkeypatch):
    from unittest.mock import AsyncMock

    from ohlryn.application.live.leverage import LeverageAdmission, LeverageAdmissionError

    venue, context, symbols, strategies, _ = setup
    monkeypatch.setattr(context.store, "get_kv", AsyncMock(return_value={"bindings": []}))
    with pytest.raises(LeverageAdmissionError, match="artifact"):
        await LeverageAdmission(venue, 10, strategies, symbols).restore(context.store)
    assert venue.changes == []


async def test_override_cannot_change_an_instrument_outside_its_strategy_binding(setup):
    from dataclasses import replace

    from ohlryn.application.live.leverage import LeverageAdmission, LeverageAdmissionError

    venue, context, symbols, strategies, _ = setup
    with pytest.raises(LeverageAdmissionError, match="instrument"):
        await LeverageAdmission(venue, 10, strategies, symbols).admit(
            replace(intent(), symbol="ETH/USDT:USDT"), context
        )
    assert venue.changes == []


async def test_unprojected_fill_refuses_only_a_change_that_reads_the_symbol_as_flat(setup):
    """미반영 fill은 flat 판정을 낡게 만들므로 레버리지 변경만 막는다."""
    from ohlryn.application.live.leverage import LeverageAdmission, LeverageAdmissionError

    venue, context, symbols, strategies, _ = setup
    admission = LeverageAdmission(venue, 10, strategies, symbols)

    with pytest.raises(LeverageAdmissionError, match="projected"):
        await admission.admit(intent(), context, fill_projection_pending=lambda _: True)

    assert venue.changes == []
    assert admission.bindings() == {}


async def test_an_unprojected_fill_never_refuses_an_entry_that_changes_no_leverage(tmp_path):
    """레버리지를 바꾸지 않는 일반 전략 진입은 미반영 fill 때문에 거부되지 않는다.

    가드는 flat 판정을 읽는 변경 경로의 것이다. 그 경로를 타지 않는 진입까지
    막으면 주문이 `refused`로 집계되고, 연속 거부는 safety를 트립시킨다.
    """
    from _control_fixtures import setup_control

    from ohlryn.application.live.handler import SubmitOrder
    from ohlryn.application.live.leverage import LeverageAdmission
    from ohlryn.application.live.runner import LiveApplication

    store, _, venue, coordinator, decrease, context, _, control = await setup_control(tmp_path)
    try:
        strategy = control.strategies[0]
        app = LiveApplication(
            SimpleNamespace(
                strategies=(strategy,),
                config=SimpleNamespace(strategies=(), runtime=SimpleNamespace(directory=tmp_path)),
                gate=SimpleNamespace(orders_enabled=True),
            ),
            clock=SimpleNamespace(now=lambda: NOW),
        )
        app._decrease_admission = decrease
        app._live_context = context
        app._leverage_admission = LeverageAdmission(
            venue, None, (strategy,), InstrumentSymbols.bind((PAIR,), lambda _: "BTCUSDT")
        )
        await app._leverage_admission.restore(store)
        coordinator.has_pending_fill_projection = lambda _client_order_id: True

        ordinary = SubmitOrder(
            OrderIntent(
                "ordinary",
                PAIR,
                OrderSide.BUY,
                OrderType.MARKET,
                1,
                strategy_id=strategy.strategy_id,
            )
        )
        assert await app._route(coordinator, control.safety, ordinary, NOW)
        assert venue.created[-1]["client_order_id"] == "ordinary"
    finally:
        store.close()


async def test_bindings_saved_with_the_old_version_key_restore(setup, monkeypatch):
    from unittest.mock import AsyncMock

    from ohlryn.application.live.leverage import LeverageAdmission

    venue, context, symbols, strategies, _ = setup
    monkeypatch.setattr(
        context.store, "get_kv", AsyncMock(return_value={"version": 1, "bindings": {}})
    )
    admission = LeverageAdmission(venue, 10, strategies, symbols)
    await admission.restore(context.store)
    assert admission.bindings() == {}


async def test_a_manual_order_on_a_strategys_symbol_takes_its_leverage_and_no_other(setup):
    """Leverage is one setting per symbol; a strategy declaring it fixes it, flat or not."""

    from ohlryn.application.live.leverage import LeverageAdmission, LeverageAdmissionError

    venue, context, symbols, strategies, _ = setup
    admission = LeverageAdmission(venue, 10, strategies, symbols)
    admitted = await admission.admit(intent(leverage=None, strategy="manual"), context)
    assert admitted.sizing_leverage == 3
    with pytest.raises(LeverageAdmissionError) as refused:
        await admission.admit(intent(leverage=7, strategy="manual"), context)
    assert refused.value.code == "leverage_fixed_by_strategy"
    assert venue.changes == []

    await admission.admit(intent(leverage=5), context)
    assert (
        await admission.admit(intent(leverage=None, strategy="manual"), context)
    ).sizing_leverage == 5

    async def uncertain(*args):
        raise TimeoutError("venue reply lost")

    venue.on_change = uncertain
    with pytest.raises(TimeoutError):
        await admission.admit(intent(leverage=4, client="other"), context)
    with pytest.raises(LeverageAdmissionError, match="original request"):
        await admission.admit(intent(leverage=None, strategy="manual", client="manual-2"), context)


async def test_a_manual_order_on_a_free_symbol_sets_the_leverage_asked_and_then_holds_it(setup):
    """Nobody depends on ETH here: the operator picks, and from then on depends on it."""

    from ohlryn.application.live.leverage import LeverageAdmission, LeverageAdmissionError
    from ohlryn.live import OrderSide

    venue, context, symbols, strategies, pending = setup
    eth = "ETH/USDT:USDT"
    admission = LeverageAdmission(venue, 10, strategies, symbols)

    def manual(leverage, client="eth-1"):
        return OrderIntent(
            client,
            eth,
            OrderSide.BUY,
            OrderType.MARKET,
            1,
            strategy_id="manual",
            sizing_leverage=leverage,
        )

    with pytest.raises(LeverageAdmissionError) as unstated:
        await admission.admit(manual(None), context)
    assert unstated.value.code == "leverage_required"
    assert (await admission.admit(manual(5), context)).sizing_leverage == 5
    assert venue.changes == [(eth, 5)]

    await context.ledger.apply_fill(
        pair=eth,
        strategy_id="manual",
        side=OrderSide.BUY,
        quantity=1,
        price=2000,
        at=NOW,
        order_id="eth",
        client_order_id="eth-1",
        leverage=5,
    )
    with pytest.raises(LeverageAdmissionError) as fixed:
        admission.manual_leverage(eth, 3, context)
    assert fixed.value.code == "leverage_fixed_by_manual_holding"
    assert admission.manual_leverage(eth, None, context) == 5


async def test_a_cash_account_trades_every_order_at_its_one_leverage_and_sets_nothing(setup):
    """A cash account has no leverage setting: a manual share order is at 1x, asked or not.

    Admission used to ask the venue to bind a free symbol, which a cash
    account's connector refuses -- so no operator order on a share any strategy
    did not already trade could ever be sent.
    """

    from ohlryn.application.live.leverage import LeverageAdmission, LeverageAdmissionError
    from ohlryn.live import OrderSide

    venue, context, symbols, strategies, _ = setup

    async def refuse(symbol, leverage):
        raise AssertionError("a cash account has no leverage to set")

    venue.set_leverage_strict = refuse
    admission = LeverageAdmission(venue, None, strategies, symbols, fixed_leverage=1)

    def share(leverage):
        return OrderIntent(
            "aapl-1",
            "AAPL",
            OrderSide.BUY,
            OrderType.LIMIT,
            2,
            price=150.0,
            strategy_id="manual",
            sizing_leverage=leverage,
        )

    assert admission.manual_leverage("AAPL", None, context) == 1
    assert (await admission.admit(share(None), context)).sizing_leverage == 1
    assert (await admission.admit(share(1), context)).sizing_leverage == 1
    with pytest.raises(LeverageAdmissionError) as asked:
        admission.manual_leverage("AAPL", 2, context)
    assert asked.value.code == "leverage_fixed_by_account"
    with pytest.raises(LeverageAdmissionError):
        await admission.admit(share(3), context)


def test_only_an_account_with_no_margin_fixes_every_orders_leverage():
    from ohlryn.application.live.runner import _fixed_leverage
    from ohlryn.live.exchange.binance import BinanceFuturesClient
    from ohlryn.live.exchange.declarations import VenueDeclarations
    from ohlryn.live.exchange.kis import KisUsStockClient

    assert _fixed_leverage(VenueDeclarations.of(KisUsStockClient)) == 1
    assert _fixed_leverage(VenueDeclarations.of(BinanceFuturesClient)) is None

"""Offline runner/coordinator integration of portfolio event wakeups."""

import asyncio
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from _live_driver_fixtures import MemoryEventSink, MemoryRepository
from _live_rounds import tick as _tick
from _live_rounds import wait_for_fills as _wait_for_fills
from _safety_state import write_running_safety
from test_live_portfolio import OLD, PAIRS, PortfolioVenue, Run, TrailingPositionsVenue
from test_live_runner import _enabled_config

from ohlryn.application.live.composition import compose_live_run
from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.decrease_admission import StrategyDecreaseAdmission
from ohlryn.application.live.position_ledger import LedgerFedSink
from ohlryn.application.live.runner import LiveApplication
from ohlryn.application.live.safety import LedgerSafetyRepository
from ohlryn.live import LiveExecutionCoordinator, OrderStatus


async def test_all_projected_closes_resume_opens_without_a_tick_or_other_strategy(
    tmp_path, monkeypatch, demo_credentials
):
    run = Run(PortfolioVenue(defer_fills=True))
    for i in range(10):
        await run.seed(f"OLD{i}/USDT:USDT", 1)
    await run.start()
    ordinary = SimpleNamespace(strategy_id="ordinary", on_candle_close=AsyncMock(return_value=()))
    composition = replace(
        compose_live_run(load_live_run_config(_enabled_config(tmp_path))),
        venue=run.venue,
        strategies=(run.driver, ordinary),
    )
    app = LiveApplication(composition, clock=run.clock)
    app._audit_ok = True
    run.coordinator = LiveExecutionCoordinator(
        run.venue,
        MemoryRepository(),
        LedgerFedSink(
            run.ledger, MemoryEventSink(), {"portfolio": 1}, on_projected=app._fill_projected
        ),
        clock=run.clock,
    )
    write_running_safety(tmp_path / "safety")
    safety = LedgerSafetyRepository(tmp_path / "safety")
    await _tick(app, run.coordinator, safety, run.context(), run.now)
    assert len(run.venue.orders) == 10
    assert all(o.side.value == "SELL" for o in run.venue.orders.values())
    assert ordinary.on_candle_close.call_count == 1
    closes = list(run.venue.orders.values())
    for order in closes[:-1]:
        filled = replace(
            order,
            status=OrderStatus.FILLED,
            exec_qty=order.orig_qty,
            avg_price=100,
            exec_quote=order.orig_qty * 100,
        )
        run.venue._apply_fill(order.symbol, order.side, order.orig_qty, 100)
        await run.coordinator.on_exchange_update(filled)
    await app._resume_portfolios(run.coordinator, safety, run.context())
    assert len(run.venue.orders) == 10
    order = closes[-1]
    filled = replace(
        order,
        status=OrderStatus.FILLED,
        exec_qty=order.orig_qty,
        avg_price=100,
        exec_quote=order.orig_qty * 100,
    )
    opens_arrived = asyncio.Event()
    create_order = run.venue.create_order

    async def observe_submission(*args, **kwargs):
        result = await create_order(*args, **kwargs)
        if len(run.venue.orders) == 20:
            opens_arrived.set()
        return result

    monkeypatch.setattr(run.venue, "create_order", observe_submission)
    waiter = asyncio.create_task(_wait_for_fills(app, run.coordinator, safety, run.context(), 5.0))
    run.venue._apply_fill(order.symbol, order.side, order.orig_qty, 100)
    await run.coordinator.on_exchange_update(filled)
    await run.coordinator.on_exchange_update(filled)  # repeated WS/REST evidence
    try:
        await asyncio.wait_for(opens_arrived.wait(), timeout=1.0)
    finally:
        app.stop()
        await waiter
    assert len(run.venue.orders) == 20
    assert {o.symbol for o in list(run.venue.orders.values())[10:]} == set(PAIRS)
    assert ordinary.on_candle_close.call_count == 1
    assert run.driver._portfolio.state["status"] == "RUNNING"
    await app._resume_portfolios(run.coordinator, safety, run.context())
    assert len(run.venue.orders) == 20


async def test_a_candle_that_only_advances_the_phase_resumes_without_the_next_candle(
    tmp_path, demo_credentials
):
    # An empty account: nothing to close or reduce, so the candle's turn moves
    # the target to SYNC and sends nothing. No fill is coming to wake it, and
    # on a daily run the next candle is a session away -- a live rehearsal sat
    # at SYNC from the open until it was restarted.
    run = Run(PortfolioVenue(defer_fills=True))
    await run.start()
    composition = replace(
        compose_live_run(load_live_run_config(_enabled_config(tmp_path))),
        venue=run.venue,
        strategies=(run.driver,),
    )
    app = LiveApplication(composition, clock=run.clock)
    app._audit_ok = True
    write_running_safety(tmp_path / "safety")
    safety = LedgerSafetyRepository(tmp_path / "safety")

    await _tick(app, run.coordinator, safety, run.context(), run.now)
    assert run.venue.orders == {}
    assert run.driver._portfolio.state["phase"] == "SYNC"

    assert app._portfolio_resume_ids == {"portfolio"}
    await app._resume_portfolios(run.coordinator, safety, run.context())
    assert {o.symbol for o in run.venue.orders.values()} == set(PAIRS)


async def test_ack_only_portfolio_entries_respect_reserved_position_slots(
    tmp_path, monkeypatch, demo_credentials
):
    run = Run(PortfolioVenue(defer_fills=True))
    await run.start()
    composition = replace(
        compose_live_run(load_live_run_config(_enabled_config(tmp_path))),
        venue=run.venue,
        strategies=(run.driver,),
    )
    app = LiveApplication(composition, clock=run.clock)
    app._safety_limits = {"portfolio": {"max_open_positions": 1}}
    app._audit_ok = True
    write_running_safety(tmp_path / "safety")
    safety = LedgerSafetyRepository(tmp_path / "safety")
    for _ in range(3):
        await _tick(app, run.coordinator, safety, run.context(), run.now)
    assert len(run.venue.orders) == 1
    assert run.driver._portfolio.state["status"] == "INCOMPLETE"
    assert run.driver._portfolio.state["progress"]["unsent"] == 9


async def test_portfolio_resume_preserves_calendar_admission(monkeypatch):
    run = Run()
    await run.start()
    await run.tick()
    monkeypatch.setattr("ohlryn.application.live.driver.is_order_eligible", lambda *args: False)
    assert await run.driver.on_candle_close(run.context()) == ()
    assert await run.driver.resume_portfolio(run.context()) == ()
    assert run.venue.orders == {}


async def test_failed_ledger_projection_never_wakes_or_advances_the_phase(
    tmp_path, monkeypatch, demo_credentials
):
    from _live_driver_fixtures import MemoryTradeStore

    class FailOnce(MemoryTradeStore):
        fail = True

        async def save_trade(self, trade):
            if self.fail and trade.orders[-1].tag == "portfolio_rebalance":
                self.fail = False
                raise OSError("simulated ledger write failure")
            await super().save_trade(trade)

    run = Run(store=FailOnce())
    await run.seed("OLD/USDT:USDT", 1)
    await run.start()
    composition = replace(
        compose_live_run(load_live_run_config(_enabled_config(tmp_path))),
        venue=run.venue,
        strategies=(run.driver,),
    )
    app = LiveApplication(composition, clock=run.clock)
    app._audit_ok = True
    run.coordinator = LiveExecutionCoordinator(
        run.venue,
        MemoryRepository(),
        LedgerFedSink(
            run.ledger, MemoryEventSink(), {"portfolio": 1}, on_projected=app._fill_projected
        ),
        clock=run.clock,
    )
    write_running_safety(tmp_path / "safety")
    safety = LedgerSafetyRepository(tmp_path / "safety")
    await _tick(app, run.coordinator, safety, run.context(), run.now)
    assert len(run.venue.orders) == 1
    assert not app._portfolio_resume_ids
    assert run.driver._portfolio.state["phase"] == "CLOSE"
    assert run.coordinator.has_pending_fill_projection(next(iter(run.venue.orders)))
    await app._resume_portfolios(run.coordinator, safety, run.context())
    assert len(run.venue.orders) == 1
    await _tick(app, run.coordinator, safety, run.context(), run.now)
    await app._resume_portfolios(run.coordinator, safety, run.context())
    assert len(run.venue.orders) == 11
    assert run.driver._portfolio.state["status"] == "COMPLETE"


async def test_a_dropped_holding_under_the_minimum_value_is_closed_reduce_only(
    tmp_path, demo_credentials
):
    class RefusesSmallOrders(PortfolioVenue):
        """Holds an order to its minimum value unless it is reduce-only, as Binance and Bybit do."""

        reduce_only = {}

        def get_min_notional_value(self, symbol):
            return 150.0

        async def create_order(self, symbol, side, order_type, amount, **kwargs):
            exempt = kwargs.get("reduce_only", False)
            assert exempt or amount * 100 >= 150
            self.reduce_only = self.reduce_only | {symbol: exempt}
            return await super().create_order(symbol, side, order_type, amount, **kwargs)

    run = Run(RefusesSmallOrders())
    await run.seed(OLD, 1)
    await run.start()
    composition = replace(
        compose_live_run(load_live_run_config(_enabled_config(tmp_path))),
        venue=run.venue,
        strategies=(run.driver,),
    )
    app = LiveApplication(composition, clock=run.clock)
    app._audit_ok = True
    app._decrease_admission = StrategyDecreaseAdmission(
        run.coordinator, run.ledger, app._instrument_symbols, venue=run.venue
    )
    write_running_safety(tmp_path / "safety")
    safety = LedgerSafetyRepository(tmp_path / "safety")
    for _ in range(6):
        await _tick(app, run.coordinator, safety, run.context(), run.now)
    assert run.venue.reduce_only == {OLD: True} | dict.fromkeys(PAIRS, False)
    assert run.ledger.position(OLD, "portfolio") is None
    assert run.driver._portfolio.state["status"] == "COMPLETE"


async def test_terminal_signals_during_checkpoint_save_are_consumed_without_idle_spin(
    tmp_path, monkeypatch, demo_credentials
):
    from ohlryn.live import ExecutionPolicy

    run = Run(PortfolioVenue(defer_fills=True))
    await run.start()
    ordinary = SimpleNamespace(strategy_id="ordinary", on_candle_close=AsyncMock(return_value=()))
    composition = replace(
        compose_live_run(load_live_run_config(_enabled_config(tmp_path))),
        venue=run.venue,
        strategies=(run.driver, ordinary),
    )
    app = LiveApplication(composition, clock=run.clock)
    app._audit_ok = True
    run.coordinator = LiveExecutionCoordinator(
        run.venue,
        MemoryRepository(),
        LedgerFedSink(
            run.ledger, MemoryEventSink(), {"portfolio": 1}, on_projected=app._fill_projected
        ),
        clock=run.clock,
        policy=ExecutionPolicy(defer_market_partial_fills=False),
    )
    write_running_safety(tmp_path / "safety")
    safety = LedgerSafetyRepository(tmp_path / "safety")
    await run.tick()
    await run.tick()
    first = next(iter(run.venue.orders.values()))
    run.venue._apply_fill(first.symbol, first.side, 0.5, 100)
    partial = replace(
        first, status=OrderStatus.PARTIALLY_FILLED, exec_qty=0.5, exec_quote=50, avg_price=100
    )
    run.venue.orders[first.client_order_id] = partial
    await run.coordinator.on_exchange_update(partial)
    await run.driver.on_candle_close(
        run.context()
    )  # pending metadata already reflects this first signal
    save = run.store.set_kv_many
    injected = False

    async def terminal_during_save(values):
        nonlocal injected
        if not injected:
            injected = True
            for order in list(run.venue.orders.values()):
                run.venue._apply_fill(
                    order.symbol, order.side, order.orig_qty - order.exec_qty, 100
                )
                filled = replace(
                    order,
                    status=OrderStatus.FILLED,
                    exec_qty=order.orig_qty,
                    exec_quote=order.orig_qty * 100,
                    avg_price=100,
                )
                run.venue.orders[order.client_order_id] = filled
                await run.coordinator.on_exchange_update(filled)
        await save(values)

    monkeypatch.setattr(run.store, "set_kv_many", terminal_during_save)
    resume = app._resume_portfolios
    calls = 0

    async def counted(*args):
        nonlocal calls
        calls += 1
        return await resume(*args)

    monkeypatch.setattr(app, "_resume_portfolios", counted)
    await app._resume_portfolios(run.coordinator, safety, run.context())
    await _wait_for_fills(app, run.coordinator, safety, run.context(), 0.02)
    assert calls <= 2
    assert run.driver._portfolio.state["status"] == "COMPLETE"
    assert not app._portfolio_resume_ids and not app._scheduler.has_events
    assert len(run.venue.orders) == 10
    assert ordinary.on_candle_close.call_count == 0


async def test_a_quote_withdrawn_unfilled_wakes_the_portfolio_to_quote_again(
    tmp_path, demo_credentials
):
    """No fill arrives for a quote the book never reached; its withdrawal is the event."""

    from datetime import timedelta

    from test_live_portfolio import LimitOnlyVenue, limit_run

    run = limit_run(LimitOnlyVenue(0, 0))
    await run.start()
    composition = replace(
        compose_live_run(load_live_run_config(_enabled_config(tmp_path))),
        venue=run.venue,
        strategies=(run.driver,),
    )
    app = LiveApplication(composition, clock=run.clock)
    app._audit_ok = True
    run.coordinator = LiveExecutionCoordinator(
        run.venue,
        MemoryRepository(),
        LedgerFedSink(
            run.ledger, MemoryEventSink(), {"portfolio": 1}, on_projected=app._fill_projected
        ),
        clock=run.clock,
    )
    write_running_safety(tmp_path / "safety")
    safety = LedgerSafetyRepository(tmp_path / "safety")
    for _ in range(3):
        await _tick(app, run.coordinator, safety, run.context(), run.now)
    assert [o.price for o in run.venue.orders.values()] == [100.1, 100.1]

    run.venue.price_override = 101
    for _ in range(3):
        run.now += timedelta(seconds=61)
        run.clock.set(run.now)
        run.venue.now = run.now
        await run.coordinator.tick(run.now)
    assert app._portfolio_resume_ids == {"portfolio"}

    await app._resume_portfolios(run.coordinator, safety, run.context())
    assert [o.price for o in run.venue.orders.values()] == [100.1, 100.1, 101.3, 101.3]


async def test_concurrent_owner_closes_share_one_account_margin_reservation(
    tmp_path, demo_credentials
):
    from test_live_portfolio import CrossMarginVenue

    from ohlryn.application.live.handler import SubmitOrder
    from ohlryn.live import OrderIntent, OrderSide, StrategyRisk
    from ohlryn.models.trade import OrderType

    run = Run(CrossMarginVenue(defer_fills=True))
    pair = PAIRS[0]
    for owner, signed in (("a", 10), ("b", -20), ("c", 10)):
        side = OrderSide.BUY if signed > 0 else OrderSide.SELL
        run.venue._apply_fill(pair, side, abs(signed), 100)
        await run.ledger.apply_fill(
            pair=pair,
            strategy_id=owner,
            side=side,
            quantity=abs(signed),
            price=100,
            at=run.now,
            order_id=owner,
            client_order_id=owner,
        )
    run.venue.margin_ceiling = 1000
    composition = replace(
        compose_live_run(load_live_run_config(_enabled_config(tmp_path))),
        venue=run.venue,
        strategies=(),
    )
    app = LiveApplication(composition, clock=run.clock)
    app._live_context = run.context()
    write_running_safety(tmp_path / "safety")
    safety = LedgerSafetyRepository(tmp_path / "safety")
    original_balance = run.venue.get_balance

    async def yielding_balance(**kwargs):
        value = await original_balance(**kwargs)
        await asyncio.sleep(0)
        return value

    run.venue.get_balance = yielding_balance
    commands = [
        SubmitOrder(
            OrderIntent(
                client_order_id=f"close-{owner}",
                symbol=pair,
                side=OrderSide.SELL,
                order_type=OrderType.MARKET,
                amount=10,
                strategy_id=owner,
                logical_risk=StrategyRisk.DECREASE,
                sizing_leverage=1,
            )
        )
        for owner in ("a", "c")
    ]
    results = await asyncio.wait_for(
        asyncio.gather(
            *(app._route(run.coordinator, safety, command, run.now) for command in commands)
        ),
        timeout=2,
    )
    assert sorted(results) == [False, True]
    assert len(run.venue.orders) == 1
    assert run.ledger.position(pair, "b").current_amount == 20


async def test_account_locked_dispatch_records_order_gate_reason(tmp_path, demo_credentials):
    from unittest.mock import Mock

    from ohlryn.application.live.handler import SubmitOrder
    from ohlryn.live import OrderIntent, OrderSide, StrategyRisk
    from ohlryn.models.trade import OrderType

    run = Run()
    composition = replace(
        compose_live_run(load_live_run_config(_enabled_config(tmp_path))),
        venue=run.venue,
        strategies=(),
    )
    app = LiveApplication(composition, clock=run.clock)
    write_running_safety(tmp_path / "safety")
    safety = LedgerSafetyRepository(tmp_path / "safety")
    strategy = SimpleNamespace(strategy_id="ordinary", note_held=Mock())
    command = SubmitOrder(
        OrderIntent(
            client_order_id="blocked-entry",
            symbol=PAIRS[0],
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            amount=1,
            strategy_id="ordinary",
            logical_risk=StrategyRisk.INCREASE,
        )
    )
    app._route = AsyncMock(return_value=False)
    await app._apply(
        run.coordinator, safety, strategy, (command,), run.now, run.context(), allow_increase=True
    )
    strategy.note_held.assert_called_once_with("blocked-entry", "order_gate")


async def test_a_target_waiting_on_the_venue_is_taken_up_when_it_asked(tmp_path, demo_credentials):
    # A live rebalance stopped short behind a venue a second late, and its
    # retry a minute on waited for the next half-hour candle instead.
    run = Run(TrailingPositionsVenue())
    await run.start()
    composition = replace(
        compose_live_run(load_live_run_config(_enabled_config(tmp_path))),
        venue=run.venue,
        strategies=(run.driver,),
    )
    app = LiveApplication(composition, clock=run.clock)
    app._audit_ok = True
    write_running_safety(tmp_path / "safety")
    safety = LedgerSafetyRepository(tmp_path / "safety")
    await _tick(app, run.coordinator, safety, run.context(), run.now)  # nothing to close: SYNC

    run.venue.trail()
    await app._resume_portfolios(run.coordinator, safety, run.context())
    assert len(run.venue.orders) == 1
    retry_at = datetime.fromisoformat(run.driver._portfolio.state["retry_at"])
    assert app._scheduler.timer_at(("portfolio-retry", "portfolio")) == retry_at

    async def fire(at):
        run.now = at
        run.clock.set(at)
        run.venue.now = at
        await app._scheduler.run_due(at)

    # Still behind when it looks again: the order is held once more, and the
    # look after that is armed as well -- an admission that stops short
    # changes nothing a resume pass would notice.
    await fire(retry_at)
    assert len(run.venue.orders) == 1
    later = datetime.fromisoformat(run.driver._portfolio.state["retry_at"])
    assert later > retry_at
    assert app._scheduler.timer_at(("portfolio-retry", "portfolio")) == later

    run.venue.catch_up()
    await fire(later)
    assert {o.symbol for o in run.venue.orders.values()} == set(PAIRS)

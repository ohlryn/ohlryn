"""Portfolio summaries use real durable fills, costs and local dispatch receipts."""

from datetime import timedelta

import pytest
from _live_driver_fixtures import MemoryRepository
from _margin_account import MarginAccount, PriceMoveRun
from test_live_portfolio import OLD, PortfolioVenue, Run, sessions  # noqa: F401 -- a fixture
from test_live_trade_notifications import confirm_fee, notifier

from ohlryn.application.live.position_ledger import LedgerFedSink, LivePositionLedger
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.live import LiveExecutionCoordinator, OrderSide


async def interrupt(run):
    """Halt the running target as a protective stop does, then tick once."""

    from ohlryn.strategy.portfolio import PortfolioTarget

    target = PortfolioTarget.parse(run.driver._portfolio.state["target"])
    await run.driver._portfolio.halt(run.context(), target, "protective stop interrupted target")
    await run.tick()


async def test_twenty_rebalance_fills_emit_one_summary_and_one_late_fee_followup(tmp_path):
    messages = []
    store = SqliteTradeStore(tmp_path / "trades.db")
    run = Run(PortfolioVenue(), store=store)
    adapter = notifier(tmp_path, run.clock, messages)
    run.coordinator = LiveExecutionCoordinator(
        run.venue,
        MemoryRepository(),
        LedgerFedSink(run.ledger, adapter, {"portfolio": 1}),
        clock=run.clock,
    )
    adapter.observe_orders(run.coordinator.orders)
    adapter.observe_portfolio_prices(run.venue.get_current_price)
    try:
        for i in range(10):
            pair = f"OLD{i}/USDT:USDT"
            await run.seed(pair, 2)
            run.venue._apply_fill(pair, OrderSide.SELL, 1, 105)
            await run.ledger.apply_fill(
                pair=pair,
                strategy_id="portfolio",
                side=OrderSide.SELL,
                quantity=1,
                price=105,
                at=run.now,
                order_id=f"old-reduce-{i}",
                client_order_id=f"old-reduce-{i}",
            )
        await run.start()
        for _ in range(5):
            await run.tick()
        assert len(run.commands) == 20
        assert run.driver._portfolio.state["status"] == "COMPLETE"
        await adapter.process_pending()
        run.now += timedelta(seconds=10)
        run.clock.set(run.now)
        await adapter.process_pending()
        assert len(messages) == 1
        assert "리밸런싱 완료" in messages[0]
        assert "실현손익 10 USDT" in messages[0] and "수수료 미확인" in messages[0]
        assert "보유 미실현손익" in messages[0]
        assert "청산 10 · 신규 10" in messages[0]
        assert "체결 20/20" in messages[0]
        assert "차감 후" not in messages[0]
        await confirm_fee(store, run.clock, amount=0.1)
        await confirm_fee(store, run.clock, amount=0.1)
        await confirm_fee(store, run.clock, amount=0.1)
        await confirm_fee(store, run.clock, amount=0.1)
        await adapter.process_pending()
        assert len(messages) == 2
        assert "수수료 2" in messages[-1] and "차감 후" in messages[-1]
        await adapter.process_pending()
        adapter._journal.close()
        adapter = notifier(tmp_path, run.clock, messages)
        adapter.observe_orders(run.coordinator.orders)
        adapter.observe_portfolio_prices(run.venue.get_current_price)
        await adapter.process_pending()
        assert len(messages) == 2
    finally:
        adapter._journal.close()
        store.close()


async def test_split_fills_count_only_current_realized_increments_and_one_order_fee(tmp_path):
    from dataclasses import replace

    from ohlryn.live import ExecutionPolicy, OrderStatus

    messages = []
    store = SqliteTradeStore(tmp_path / "trades.db")
    run = Run(PortfolioVenue(defer_fills=True), store=store)
    adapter = notifier(tmp_path, run.clock, messages)
    run.coordinator = LiveExecutionCoordinator(
        run.venue,
        MemoryRepository(),
        LedgerFedSink(run.ledger, adapter, {"portfolio": 1}),
        clock=run.clock,
        policy=ExecutionPolicy(defer_market_partial_fills=False),
    )
    adapter.observe_orders(run.coordinator.orders)
    adapter.observe_portfolio_prices(run.venue.get_current_price)
    try:
        await run.seed("OLD/USDT:USDT", 2)
        await run.start()
        await run.tick()
        order = next(iter(run.venue.orders.values()))
        for quantity, price in ((0.5, 110), (2.0, 115)):
            prior = 0 if quantity == 0.5 else 0.5
            delta_price = price if prior == 0 else (2 * 115 - 0.5 * 110) / 1.5
            run.venue._apply_fill(order.symbol, order.side, quantity - prior, delta_price)
            update = replace(
                order,
                exec_qty=quantity,
                exec_quote=quantity * price,
                avg_price=price,
                status=OrderStatus.FILLED if quantity == 2 else OrderStatus.PARTIALLY_FILLED,
            )
            await run.coordinator.on_exchange_update(update)
            await run.coordinator.on_exchange_update(update)
        jobs = await store.claim_due_commission_jobs(
            now=run.now, scheduled_before=run.now, limit=10, lease=timedelta(seconds=1)
        )
        close_job = next(job for job in jobs if job.venue_order_id == order.order_id)
        assert await store.commission_expected_quantity(close_job) == 2.0
        await interrupt(run)  # report the realized close even on interruption
        await adapter.process_pending()
        assert len(messages) == 1
        assert "리밸런싱 미완료" in messages[0] and "실현손익 30 USDT" in messages[0]
        assert "수수료 미확인" in messages[0] and "차감 후" not in messages[0]
    finally:
        adapter._journal.close()
        store.close()


async def test_failed_target_reports_once_and_allows_a_completion_after_recovery(tmp_path):
    import pytest

    from ohlryn.live.errors import DefinitiveOrderRejection

    class RejectOnce(PortfolioVenue):
        rejected = False

        async def create_order(self, *args, **kwargs):
            if len(self.orders) == 2 and not self.rejected:
                self.rejected = True
                raise DefinitiveOrderRejection("fixture", 1, "margin unavailable")
            return await super().create_order(*args, **kwargs)

    messages = []
    store = SqliteTradeStore(tmp_path / "trades.db")
    run = Run(RejectOnce(), store=store)
    adapter = notifier(tmp_path, run.clock, messages)
    run.coordinator = LiveExecutionCoordinator(
        run.venue,
        MemoryRepository(),
        LedgerFedSink(run.ledger, adapter, {"portfolio": 1}),
        clock=run.clock,
    )
    adapter.observe_orders(run.coordinator.orders)
    adapter.observe_portfolio_prices(run.venue.get_current_price)
    try:
        await run.start()
        await run.tick()
        with pytest.raises(DefinitiveOrderRejection):
            await run.tick()
        await adapter.process_pending()
        assert len(messages) == 1 and "리밸런싱 미완료" in messages[0]
        assert "P2/USDT:USDT" in messages[0] and "order rejected" in messages[0]
        for _ in range(10):
            await run.tick()
            await adapter.process_pending()
        assert len(messages) == 1
        for _ in range(10):
            await run.tick()
        run.clock.set(run.now + timedelta(seconds=10))
        await adapter.process_pending()
        assert len(messages) == 2 and "리밸런싱 완료" in messages[-1]
    finally:
        adapter._journal.close()
        store.close()


async def test_a_shortage_whose_amounts_keep_moving_is_reported_once(tmp_path):
    messages = []
    store = SqliteTradeStore(tmp_path / "trades.db")
    run = PriceMoveRun(MarginAccount(moves={1: 112.0}), store=store)
    adapter = notifier(tmp_path, run.clock, messages)
    run.coordinator = LiveExecutionCoordinator(
        run.venue,
        MemoryRepository(),
        LedgerFedSink(run.ledger, adapter, {"portfolio": 1}),
        clock=run.clock,
    )
    adapter.observe_orders(run.coordinator.orders)
    adapter.observe_portfolio_prices(run.venue.get_current_price)
    try:
        reasons = set()
        for price in (112.0, 113.0, 114.0):
            await run.until("INCOMPLETE")
            await run.until("COMPLETE", ticks=6)
            reasons.add(run.state["reason"])
            await adapter.process_pending()
            run.venue.price_override = price + 1
        assert len(reasons) == 3
        shortages = [m for m in messages if "available balance cannot fund" in m]
        assert len(shortages) == 1
        assert "5320.00 USDT needed, 5250.00 USDT available" in shortages[0]
    finally:
        adapter._journal.close()
        store.close()


async def test_initial_protection_is_summarized_but_same_strategy_stop_is_individual(tmp_path):
    from ohlryn.live import OrderIntent, StrategyRisk
    from ohlryn.models.trade import OrderType

    messages = []
    store = SqliteTradeStore(tmp_path / "trades.db")
    run = Run(store=store)
    adapter = notifier(tmp_path, run.clock, messages)
    run.coordinator = LiveExecutionCoordinator(
        run.venue,
        MemoryRepository(),
        LedgerFedSink(run.ledger, adapter, {"portfolio": 1}),
        clock=run.clock,
    )
    adapter.observe_orders(run.coordinator.orders)
    adapter.observe_portfolio_prices(run.venue.get_current_price)
    try:
        await run.start()
        for _ in range(5):
            await run.tick()
        for trade in await store.get_trades(is_open=True):
            trade.stop_loss = 90 if trade.side.value == 1 else 110
            for kind in ("stop_loss", "take_profit"):
                trade.set_custom_data(
                    f"live_notification_{kind}",
                    {
                        "placement": "local",
                        "at": run.now.isoformat(),
                        "fill_count": len(trade.orders),
                        "quantity": trade.current_amount,
                    },
                )
            await store.save_trade(trade)
        await confirm_fee(store, run.clock)
        await adapter.process_pending()
        assert len(messages) == 1
        assert "SL 확인 10/10" in messages[0] and "수수료 0 USDT" in messages[0]
        for _ in range(3):
            await adapter.process_pending()
        assert len(messages) == 1
        trade = (await store.get_trades(is_open=True))[0]
        await run.coordinator.submit(
            OrderIntent(
                client_order_id="independent-stop",
                symbol=trade.pair,
                side=OrderSide.SELL if trade.side.value == 1 else OrderSide.BUY,
                order_type=OrderType.MARKET,
                amount=trade.current_amount,
                strategy_id="portfolio",
                logical_risk=StrategyRisk.DECREASE,
                tag="stop_loss",
            )
        )
        await confirm_fee(store, run.clock)
        await adapter.process_pending()
        assert len(messages) == 2
        assert "청산 완료" in messages[-1] and "손절" in messages[-1]
    finally:
        adapter._journal.close()
        store.close()


async def test_protection_shortfall_remains_immediate_while_summary_waits(tmp_path):
    messages = []
    store = SqliteTradeStore(tmp_path / "trades.db")
    run = Run(store=store)
    adapter = notifier(tmp_path, run.clock, messages)
    run.coordinator = LiveExecutionCoordinator(
        run.venue,
        MemoryRepository(),
        LedgerFedSink(run.ledger, adapter, {"portfolio": 1}),
        clock=run.clock,
    )
    adapter.observe_orders(run.coordinator.orders)
    adapter.observe_portfolio_prices(run.venue.get_current_price)
    try:
        await run.start()
        for _ in range(3):
            await run.tick()
        trade = (await store.get_trades(is_open=True))[0]
        trade.stop_loss = 90
        trade.set_custom_data(
            "live_notification_stop_loss",
            {
                "placement": "venue",
                "at": run.now.isoformat(),
                "fill_count": len(trade.orders),
                "quantity": trade.current_amount,
            },
        )
        trade.set_custom_data("live_venue_protection_shortfall:vsl", "90:0")
        await store.save_trade(trade)
        # Completion was only 5s ago: normal summary still waits for enrichment.
        await adapter.process_pending()
        assert len(messages) == 1 and "보호 실패" in messages[0]
        await adapter.process_pending()
        assert len(messages) == 1
        run.clock.set(run.now + timedelta(seconds=10))
        await adapter.process_pending()
        assert len(messages) == 2 and "보호 확인 지연" in messages[-1]
    finally:
        adapter._journal.close()
        store.close()


async def test_partial_entry_history_survives_disk_restart_without_duplicate_dispatch(tmp_path):
    from dataclasses import replace

    from ohlryn.live import ExecutionPolicy, OrderStatus

    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    run = Run(PortfolioVenue(defer_fills=True), store=store)
    repository = MemoryRepository()
    run.coordinator = LiveExecutionCoordinator(
        run.venue,
        repository,
        LedgerFedSink(run.ledger, notifier(tmp_path, run.clock, []), {"portfolio": 1}),
        clock=run.clock,
        policy=ExecutionPolicy(defer_market_partial_fills=False),
    )
    await run.start()
    await run.tick()
    await run.tick()
    order = next(iter(run.venue.orders.values()))
    for quantity in (0.5, order.orig_qty):
        delta = quantity if quantity == 0.5 else quantity - 0.5
        run.venue._apply_fill(order.symbol, order.side, delta, 100)
        update = replace(
            order,
            exec_qty=quantity,
            exec_quote=quantity * 100,
            avg_price=100,
            status=OrderStatus.FILLED
            if quantity == order.orig_qty
            else OrderStatus.PARTIALLY_FILLED,
        )
        run.venue.orders[order.client_order_id] = update
        await run.coordinator.on_exchange_update(update)
    store.close()
    restored = Run(run.venue, store=SqliteTradeStore(path), repository=repository)
    try:
        await restored.ledger.restore()
        await restored.coordinator.recover(await restored.venue.get_open_orders())
        await restored.start()
        await restored.tick()
        assert restored.commands == []
        assert len(restored.venue.orders) == 10
        assert restored.driver._portfolio.state["status"] == "RUNNING"
        held = restored.ledger.position(order.symbol, "portfolio")
        assert held.current_amount == order.orig_qty
        assert (
            sum(o.amount for o in held.orders if o.client_order_id == order.client_order_id)
            == order.orig_qty
        )
    finally:
        restored.store.close()


async def test_unequal_weights_use_allocated_capital(tmp_path, monkeypatch):
    from test_live_portfolio import PAIRS, PortfolioStrategy

    from ohlryn.models.trade import PositionSide
    from ohlryn.strategy.portfolio import PortfolioWeight

    async def unequal(self, request, instrument_ids):
        return tuple(
            PortfolioWeight(
                pair, PositionSide.LONG if i < 5 else PositionSide.SHORT, 0.05 if i < 5 else 0.15
            )
            for i, pair in enumerate(PAIRS)
        )

    monkeypatch.setattr(PortfolioStrategy, "portfolio_weights", unequal)
    messages = []
    store = SqliteTradeStore(tmp_path / "trades.db")
    run = Run(store=store)
    adapter = notifier(tmp_path, run.clock, messages)
    run.coordinator = LiveExecutionCoordinator(
        run.venue,
        MemoryRepository(),
        LedgerFedSink(run.ledger, adapter, {"portfolio": 1}),
        clock=run.clock,
    )
    adapter.observe_orders(run.coordinator.orders)
    adapter.observe_portfolio_prices(run.venue.get_current_price)
    try:
        await run.start()
        for _ in range(3):
            await run.tick()
        run.clock.set(run.now + timedelta(seconds=10))
        await adapter.process_pending()
        assert len(messages) == 1
        assert "목표 5%" in messages[0] and "목표 15%" in messages[0]
        assert "전략 배정 자본 · 목표 증거금" in messages[0]
    finally:
        adapter._journal.close()
        store.close()


async def test_a_cash_account_summary_names_its_currency_and_no_short_book(tmp_path, monkeypatch):
    from dataclasses import replace

    import test_live_portfolio as live

    from ohlryn.models.trade import PositionSide
    from ohlryn.strategy.portfolio import PortfolioWeight

    class LongOnly(live.PortfolioStrategy):
        can_short = False

        def portfolio_request(self, current_time, instrument_ids):
            request = super().portfolio_request(current_time, instrument_ids)
            return replace(request, long_count=2, short_count=0)

        async def portfolio_weights(self, request, instrument_ids):
            return (
                PortfolioWeight(live.PAIRS[0], PositionSide.LONG, 0.4),
                PortfolioWeight(live.PAIRS[1], PositionSide.LONG, 0.6),
            )

    monkeypatch.setattr(live, "PortfolioStrategy", LongOnly)
    messages = []
    store = SqliteTradeStore(tmp_path / "trades.db")
    run = Run(store=store)
    adapter = notifier(tmp_path, run.clock, messages)
    adapter.observe_venue("USD", cash_account=True)
    run.coordinator = LiveExecutionCoordinator(
        run.venue,
        MemoryRepository(),
        LedgerFedSink(run.ledger, adapter, {"portfolio": 1}),
        clock=run.clock,
    )
    adapter.observe_orders(run.coordinator.orders)
    adapter.observe_portfolio_prices(run.venue.get_current_price)
    try:
        await run.start()
        for _ in range(3):
            await run.tick()
        run.clock.set(run.now + timedelta(seconds=10))
        await adapter.process_pending()
        (summary,) = [m for m in messages if "리밸런싱" in m]
        assert "목표 40%" in summary and "목표 60%" in summary
        assert "전략 배정 자본 · 목표 금액" in summary
        assert "실현손익 0 USD" in summary and "USDT" not in summary
        assert "숏" not in summary
    finally:
        adapter._journal.close()
        store.close()


async def test_a_holding_the_account_disagrees_with_is_named_rather_than_priced(tmp_path):
    messages = []
    store = SqliteTradeStore(tmp_path / "trades.db")
    run = Run(PortfolioVenue(), store=store)
    adapter = notifier(tmp_path, run.clock, messages)
    run.coordinator = LiveExecutionCoordinator(
        run.venue,
        MemoryRepository(),
        LedgerFedSink(run.ledger, adapter, {"portfolio": 1}),
        clock=run.clock,
    )
    adapter.observe_orders(run.coordinator.orders)
    adapter.observe_portfolio_prices(run.venue.get_current_price)
    try:
        await run.start()
        for _ in range(5):
            await run.tick()
        assert run.driver._portfolio.state["status"] == "COMPLETE"
        trade = (await store.get_trades(is_open=True))[0]
        # Read a minute after the fills, past the endpoint's lag: the account
        # holds half of what the ledger does, as after a reverse split.
        later = run.now + timedelta(seconds=60)
        await store.record_position_residual(
            symbol=trade.pair, observed_at=later, residual=-trade.current_amount / 2
        )
        run.clock.set(later)
        await adapter.process_pending()

        summary = next(m for m in messages if "리밸런싱" in m)
        assert (
            "보유 미실현손익 계산 안 함 · 원장·계좌 수량 불일치 " + trade.pair.split("/")[0]
            in summary
        )
    finally:
        adapter._journal.close()
        store.close()


async def test_a_holding_restated_to_the_account_is_priced_and_its_cost_named_estimated(
    tmp_path,
):
    from ohlryn.application.attention import COST_ESTIMATED_KEY

    messages = []
    store = SqliteTradeStore(tmp_path / "trades.db")
    run = Run(PortfolioVenue(), store=store)
    adapter = notifier(tmp_path, run.clock, messages)
    run.coordinator = LiveExecutionCoordinator(
        run.venue,
        MemoryRepository(),
        LedgerFedSink(run.ledger, adapter, {"portfolio": 1}),
        clock=run.clock,
    )
    adapter.observe_orders(run.coordinator.orders)
    adapter.observe_portfolio_prices(run.venue.get_current_price)
    try:
        await run.start()
        for _ in range(5):
            await run.tick()
        trade = (await store.get_trades(is_open=True))[0]
        trade.set_custom_data(COST_ESTIMATED_KEY, {"at": run.now.isoformat()})
        await store.save_trade(trade)
        run.clock.set(run.now + timedelta(seconds=10))
        await adapter.process_pending()

        summary = next(m for m in messages if "리밸런싱" in m)
        line = next(line for line in summary.splitlines() if "보유 미실현손익" in line)
        assert line.endswith("불일치 뒤 원가 추정 " + trade.pair.split("/")[0])
    finally:
        adapter._journal.close()
        store.close()


async def test_stop_during_summary_wait_reports_current_composition_and_current_valuation(tmp_path):
    from ohlryn.live import OrderIntent, StrategyRisk
    from ohlryn.models.trade import OrderType

    messages = []
    store = SqliteTradeStore(tmp_path / "trades.db")
    run = Run(store=store)
    adapter = notifier(tmp_path, run.clock, messages)
    run.coordinator = LiveExecutionCoordinator(
        run.venue,
        MemoryRepository(),
        LedgerFedSink(run.ledger, adapter, {"portfolio": 1}),
        clock=run.clock,
    )
    adapter.observe_orders(run.coordinator.orders)
    adapter.observe_portfolio_prices(run.venue.get_current_price)
    try:
        await run.start()
        for _ in range(3):
            await run.tick()
        trade = (await store.get_trades(is_open=True))[0]
        await run.coordinator.submit(
            OrderIntent(
                client_order_id="wait-time-stop",
                symbol=trade.pair,
                side=OrderSide.SELL,
                order_type=OrderType.MARKET,
                amount=trade.current_amount,
                strategy_id="portfolio",
                logical_risk=StrategyRisk.DECREASE,
                tag="stop_loss",
            )
        )
        await confirm_fee(store, run.clock)
        await confirm_fee(store, run.clock)
        run.clock.set(run.now + timedelta(seconds=10))
        await adapter.process_pending()
        summary = next(m for m in messages if "리밸런싱" in m)
        assert "이후 구성 변경" in summary and "현재 구성 변경" in summary
        assert "롱 4:" in summary and "숏 5:" in summary
        assert "P0" not in summary
        assert "보유 미실현손익 1.9 USDT" in summary
        assert "완료 시 목표 대조 ✓" in summary
        assert any("손절" in m for m in messages)
    finally:
        adapter._journal.close()
        store.close()


async def test_permanent_halt_receives_one_late_aggregate_fee_confirmation(tmp_path):
    messages = []
    store = SqliteTradeStore(tmp_path / "trades.db")
    run = Run(store=store)
    adapter = notifier(tmp_path, run.clock, messages)
    run.coordinator = LiveExecutionCoordinator(
        run.venue,
        MemoryRepository(),
        LedgerFedSink(run.ledger, adapter, {"portfolio": 1}),
        clock=run.clock,
    )
    adapter.observe_orders(run.coordinator.orders)
    adapter.observe_portfolio_prices(run.venue.get_current_price)
    try:
        await run.seed("OLD/USDT:USDT", 2)
        await run.start()
        await run.tick()
        await interrupt(run)
        await adapter.process_pending()
        assert len(messages) == 1 and "실현손익 2 USDT" in messages[0]
        await confirm_fee(store, run.clock, amount=0.5)
        await adapter.process_pending()
        await adapter.process_pending()
        assert len(messages) == 2
        assert "수수료 0.5 USDT" in messages[-1] and "차감 후 1.5 USDT" in messages[-1]
    finally:
        adapter._journal.close()
        store.close()


async def test_a_round_that_kept_an_uncloseable_holding_names_it_once_and_settles_its_fees(
    tmp_path,
):
    class Minimum(PortfolioVenue):
        def get_min_order_quantity(self, symbol):
            return 2 if symbol == OLD else None

    messages = []
    store = SqliteTradeStore(tmp_path / "trades.db")
    run = Run(Minimum(), store=store)
    adapter = notifier(tmp_path, run.clock, messages)
    run.coordinator = LiveExecutionCoordinator(
        run.venue,
        MemoryRepository(),
        LedgerFedSink(run.ledger, adapter, {"portfolio": 1}),
        clock=run.clock,
    )
    adapter.observe_orders(run.coordinator.orders)
    try:
        await run.seed(OLD, 1)
        await run.start()
        for _ in range(8):
            await run.tick()
            await adapter.process_pending()
        assert len(messages) == 1
        assert "리밸런싱 미완료" in messages[0] and "체결 10/10" in messages[0]
        assert OLD in messages[0]
        for _ in range(4):
            await confirm_fee(store, run.clock, amount=0.1)
        for _ in range(3):
            await adapter.process_pending()
        assert len(messages) == 2
        assert "수수료 1 USDT" in messages[1]
    finally:
        adapter._journal.close()
        store.close()


async def test_slow_current_price_enrichment_cannot_delay_protection_failure(tmp_path):
    import asyncio

    messages = []
    store = SqliteTradeStore(tmp_path / "trades.db")
    run = Run(store=store)
    adapter = notifier(tmp_path, run.clock, messages)
    run.coordinator = LiveExecutionCoordinator(
        run.venue,
        MemoryRepository(),
        LedgerFedSink(run.ledger, adapter, {"portfolio": 1}),
        clock=run.clock,
    )
    adapter.observe_orders(run.coordinator.orders)
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_price(symbol):
        entered.set()
        await release.wait()
        return 100.0

    adapter.observe_portfolio_prices(slow_price)
    try:
        await run.start()
        for _ in range(3):
            await run.tick()
        trade = (await store.get_trades(is_open=True))[0]
        trade.stop_loss = 90
        trade.set_custom_data(
            "live_notification_stop_loss",
            {
                "placement": "venue",
                "at": run.now.isoformat(),
                "fill_count": len(trade.orders),
                "quantity": trade.current_amount,
            },
        )
        trade.set_custom_data("live_venue_protection_shortfall:vsl", "90:0")
        await store.save_trade(trade)
        task = asyncio.create_task(adapter.process_pending())
        try:
            await asyncio.wait_for(entered.wait(), 1.0)
            assert any("보호 실패" in m for m in messages)
        finally:
            release.set()
            await task
    finally:
        adapter._journal.close()
        store.close()


@pytest.mark.parametrize("stale_worker", [False, True])
@pytest.mark.parametrize("quantity", [1.0, 2.0])
async def test_halted_ack_close_reports_late_realized_pnl_and_fee_after_journal_restart(
    tmp_path, quantity, stale_worker
):
    from dataclasses import replace

    from ohlryn.live import OrderStatus

    messages = []
    store = SqliteTradeStore(tmp_path / "trades.db")
    run = Run(PortfolioVenue(defer_fills=True), store=store)
    adapter = notifier(tmp_path, run.clock, messages)
    run.coordinator = LiveExecutionCoordinator(
        run.venue,
        MemoryRepository(),
        LedgerFedSink(run.ledger, adapter, {"portfolio": 1}),
        clock=run.clock,
    )
    adapter.observe_orders(run.coordinator.orders)
    adapter.observe_portfolio_prices(run.venue.get_current_price)
    try:
        await run.seed("OLD/USDT:USDT", 2)
        await run.start()
        await run.tick()
        close = next(iter(run.venue.orders.values()))
        await interrupt(run)
        await adapter.process_pending()
        assert len(messages) == 1
        assert "수수료 미확인" in messages[0] and "차감 후" not in messages[0]
        previous_record = await adapter._journal.run(
            lambda db: db.execute(
                "SELECT target_key, state FROM notification_portfolios"
            ).fetchone()
        )
        run.venue._apply_fill(close.symbol, close.side, quantity, 110)
        filled = replace(
            close,
            status=OrderStatus.FILLED if quantity == 2 else OrderStatus.CANCELED,
            exec_qty=quantity,
            exec_quote=quantity * 110,
            avg_price=110,
        )
        run.venue.orders[close.client_order_id] = filled
        await run.coordinator.on_exchange_update(filled)
        if stale_worker:
            # A pending pass read this state before the terminal event and
            # commits it afterwards. Transport evidence must survive it.
            await adapter._journal.run(
                lambda db: db.execute(
                    "UPDATE notification_portfolios SET state = ? WHERE target_key = ?",
                    (previous_record["state"], previous_record["target_key"]),
                )
            )
        # Crash/restart before the next worker pass: emit must already have
        # persisted the terminal witness for the later retired snapshot.
        assert len(messages) == 1
        run.clock.set(run.now + timedelta(seconds=301))
        await run.coordinator.tick(run.clock.now())
        assert run.coordinator.get_order(close.client_order_id) is None
        adapter._journal.close()
        adapter = notifier(tmp_path, run.clock, messages)
        adapter.observe_orders(run.coordinator.orders)
        adapter.observe_portfolio_prices(run.venue.get_current_price)
        await confirm_fee(store, run.clock, amount=0.5)
        await adapter.process_pending()
        assert len(messages) == 2
        assert f"실현손익 {quantity * 10:g} USDT" in messages[-1]
        assert (
            "수수료 0.5 USDT" in messages[-1]
            and f"차감 후 {quantity * 10 - 0.5:g} USDT" in messages[-1]
        )
        await adapter.process_pending()
        assert len(messages) == 2
    finally:
        adapter._journal.close()
        store.close()


async def test_late_terminal_fill_changes_confirmed_primary_financials_once(tmp_path):
    from dataclasses import replace

    from ohlryn.live import OrderStatus

    messages = []
    store = SqliteTradeStore(tmp_path / "trades.db")
    run = Run(PortfolioVenue(defer_fills=True), store=store)
    adapter = notifier(tmp_path, run.clock, messages)
    run.coordinator = LiveExecutionCoordinator(
        run.venue,
        MemoryRepository(),
        LedgerFedSink(run.ledger, adapter, {"portfolio": 1}),
        clock=run.clock,
    )
    adapter.observe_orders(run.coordinator.orders)
    adapter.observe_portfolio_prices(run.venue.get_current_price)
    try:
        await run.seed("OLD/USDT:USDT", 2)
        await run.start()
        await run.tick()
        close = next(iter(run.venue.orders.values()))
        await interrupt(run)
        for quantity, fee in ((1.0, 0.5), (1.5, 0.75)):
            delta = 1 if quantity == 1 else 0.5
            run.venue._apply_fill(close.symbol, close.side, delta, 110)
            update = replace(
                close,
                status=OrderStatus.CANCELED,
                exec_qty=quantity,
                exec_quote=quantity * 110,
                avg_price=110,
            )
            run.venue.orders[close.client_order_id] = update
            await run.coordinator.on_exchange_update(update)
            await confirm_fee(store, run.clock, amount=fee)
            # No poll while the fee is invalidated: catch the changed finalized
            # amounts, not merely an observed fee_pending transition.
            await adapter.process_pending()
        assert len(messages) == 2
        assert "실현손익 10 USDT" in messages[0] and "수수료 0.5 USDT" in messages[0]
        assert "실현손익 15 USDT" in messages[-1] and "수수료 0.75 USDT" in messages[-1]
        assert "차감 후 14.25 USDT" in messages[-1]
        await adapter.process_pending()
        assert len(messages) == 2
    finally:
        adapter._journal.close()
        store.close()


@pytest.mark.usefixtures("sessions")
async def test_a_target_carried_to_the_next_session_says_so_with_what_is_left(tmp_path):
    from test_live_portfolio import LimitOnlyVenue, limit_run, quote_rounds

    messages = []
    store = SqliteTradeStore(tmp_path / "trades.db")
    run = limit_run(LimitOnlyVenue(*[0] * 6))
    run.store = store
    run.ledger = LivePositionLedger(store)
    adapter = notifier(tmp_path, run.clock, messages)
    run.coordinator = LiveExecutionCoordinator(
        run.venue,
        MemoryRepository(),
        LedgerFedSink(run.ledger, adapter, {"portfolio": 1}),
        clock=run.clock,
    )
    adapter.observe_orders(run.coordinator.orders)
    try:
        await run.start()
        await quote_rounds(run, 3)
        await adapter.process_pending()

        (message,) = messages
        assert message.startswith("⏸️ portfolio 리밸런싱 다음 세션으로 이월")
        assert "limit orders unfilled at the 50 bps ceiling in the S1 session" in message
        assert "P0/USDT:USDT BUY 9 @ 100.5" in message
    finally:
        adapter._journal.close()
        store.close()


async def test_a_skipped_window_is_announced_once_across_restarts(tmp_path, monkeypatch):
    from test_live_portfolio import LimitOnlyVenue, limit_run, outside_the_start_window

    outside_the_start_window(monkeypatch)
    messages = []
    store = SqliteTradeStore(tmp_path / "trades.db")
    run = limit_run(LimitOnlyVenue())
    run.store = store
    run.ledger = LivePositionLedger(store)
    adapter = notifier(tmp_path, run.clock, messages)
    try:
        await run.start()
        await run.tick()
        await adapter.process_pending()
        await adapter.process_pending()
        adapter._journal.close()
        adapter = notifier(tmp_path, run.clock, messages)
        await adapter.process_pending()

        assert messages == [
            "⏭️ portfolio 리밸런싱 건너뜀\n"
            "사유: the run was not trading while this target could start\n"
            "이 목표로는 주문하지 않습니다. 필요하면 수동 진입 후 전략 보유로 등록하세요."
        ]
    finally:
        adapter._journal.close()
        store.close()


def test_a_retired_requoted_order_does_not_inflate_the_filled_denominator():
    from ohlryn.application.live.portfolio_notifications import _render

    state = {
        "status": "COMPLETE",
        "target": {"weights": []},
        "result_snapshot": {"held": [], "unrealized_pnl": 0.0},
        "orders": [
            # Blocked at admission, then retired and replanned under a new
            # client_order_id once the phase's other orders had settled.
            {
                "client_order_id": "a-1",
                "phase": "OPEN",
                "symbol": "BTC/USDT",
                "status": "blocked",
                "filled_quantity": 0.0,
                "retired": True,
            },
            {
                "client_order_id": "a-2",
                "phase": "OPEN",
                "symbol": "BTC/USDT",
                "status": "filled",
                "filled_quantity": 1.0,
            },
        ],
    }

    summary = _render(state, "portfolio", 0.0, 0.0, 0)

    assert "체결 1/1" in summary
    assert "신규 1" in summary


def test_holdings_match_ignores_source_order_but_not_real_changes():
    from ohlryn.application.live.portfolio_notifications import _holdings_match

    a = [
        {"trade_id": 1, "symbol": "SPY/USDT", "side": 1, "amount": 0.11},
        {"trade_id": 2, "symbol": "PAXG/USDT", "side": 1, "amount": 0.016},
    ]
    # Same two holdings, read back in a different order (as the engine's
    # pair-sorted snapshot and the store's entry-date-sorted read would).
    b = [
        {"trade_id": 2, "symbol": "PAXG/USDT", "side": 1, "amount": 0.016},
        {"trade_id": 1, "symbol": "SPY/USDT", "side": 1, "amount": 0.11},
    ]
    assert _holdings_match(a, b)

    c = [
        {"trade_id": 2, "symbol": "PAXG/USDT", "side": 1, "amount": 0.016},
    ]
    assert not _holdings_match(a, c)

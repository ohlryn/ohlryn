from datetime import timedelta

import pytest

from ohlryn.application.live.driver import LiveStrategyDriver
from ohlryn.application.live.position_ledger import LedgerFedSink, LivePositionLedger
from ohlryn.application.live.shared_config import StrategyDataRequirements
from ohlryn.application.live.tick import LiveContext, LiveOrderBook
from ohlryn.live import AccountBalance, LiveExecutionCoordinator, OrderSide
from ohlryn.models.trade import PositionSide
from ohlryn.strategy.portfolio import PortfolioRequest, PortfolioWeight
from tests._live_driver_fixtures import (
    CrossoverStrategy,
    FixedClock,
    MemoryEventSink,
    MemoryRepository,
    MemoryTradeStore,
    ReplayVenue,
    candles,
)

PAIRS = tuple(f"P{i}/USDT:USDT" for i in range(10))


class PortfolioStrategy(CrossoverStrategy):
    portfolio_rebalance_enable = True
    can_short = True
    rank_calls = 0

    def portfolio_request(self, current_time, instrument_ids):
        return PortfolioRequest(
            signal_at=candles().index[-2].to_pydatetime(),
            revision="revision-1",
            data_fingerprint="data-1",
            data_through=candles().index[-1].to_pydatetime(),
            long_count=5,
            short_count=5,
            deadband=0.05,
        )

    async def portfolio_weights(self, request, instrument_ids):
        type(self).rank_calls += 1
        return tuple(
            PortfolioWeight(p, PositionSide.LONG if i < 5 else PositionSide.SHORT, 0.1)
            for i, p in enumerate(PAIRS)
        )

    async def custom_exit(self, **kwargs):
        raise AssertionError("portfolio diff owns exits")

    async def adjust_trade_position(self, **kwargs):
        raise AssertionError("portfolio diff owns resizing")


class PortfolioVenue(ReplayVenue):
    balance_currency = "USDT"

    def __init__(self, **kwargs):
        super().__init__(candles(), **kwargs)
        self.price_override = 100.0
        self.balance_reads = 0
        self.equity = 2000.0
        self.margin_ceiling = 2000.0

    async def get_balance(self, **kwargs):
        self.balance_reads += 1
        used = sum(p.position_amount * 100 for p in self.positions.values())
        return {
            "USDT": AccountBalance(
                self.equity, self.equity - 100, max(0, self.margin_ceiling - used), used, 100
            )
        }


class Run:
    def __init__(self, venue=None, *, store=None, repository=None):
        self.venue = venue or PortfolioVenue()
        self.now = candles().index[-1].to_pydatetime()
        self.venue.now = self.now
        self.store = store or MemoryTradeStore()
        self.ledger = LivePositionLedger(self.store)
        self.clock = FixedClock(self.now)
        self.coordinator = LiveExecutionCoordinator(
            self.venue,
            repository or MemoryRepository(),
            LedgerFedSink(self.ledger, MemoryEventSink(), {"portfolio": 1}),
            clock=self.clock,
        )
        self.commands = []
        self.entry_scales = None

    def context(self):
        return LiveContext(
            self.now,
            self.venue,
            LiveOrderBook(self.coordinator),
            True,
            self.store,
            self.ledger,
            self.entry_scales,
        )

    async def start(self):
        self.driver = LiveStrategyDriver(
            strategy_id="portfolio",
            strategy_type=PortfolioStrategy,
            params={},
            instrument_ids=PAIRS + ("OLD/USDT:USDT",),
            capital_weight=0.95,
            requirements=StrategyDataRequirements(primary_timeframe="1h", required_history_bars=18),
        )
        await self.driver.start(self.context())

    async def tick(self):
        self.now += timedelta(seconds=5)
        self.clock.set(self.now)
        self.venue.now = self.now
        commands = await self.driver.on_tick(self.context())
        for command in commands:
            self.commands.append(command.intent)
            await self.coordinator.submit(command.intent)
        return commands

    async def seed(self, pair, amount):
        self.venue._apply_fill(pair, OrderSide.BUY, amount, 100)
        await self.ledger.apply_fill(
            pair=pair,
            strategy_id="portfolio",
            side=OrderSide.BUY,
            quantity=amount,
            price=100,
            at=self.now,
            order_id=f"seed-{pair}",
            client_order_id=f"seed-{pair}",
        )


async def test_close_reduce_sync_open_and_restart_use_one_95_percent_budget():
    PortfolioStrategy.rank_calls = 0
    run = Run()
    await run.seed("OLD/USDT:USDT", 2)
    await run.seed(PAIRS[0], 3)
    await run.start()
    for _ in range(30):
        await run.tick()
    assert len(run.ledger.positions_of("portfolio")) == 10
    assert [o.symbol for o in run.commands[:2]] == ["OLD/USDT:USDT", PAIRS[0]]
    assert all(o.side is OrderSide.SELL for o in run.commands[:2])
    assert all(p.current_amount == pytest.approx(1.9) for p in run.ledger.positions_of("portfolio"))
    state = run.driver.operator_observation(run.context())["selection"]["last_rebalance"]
    assert state["status"] == "COMPLETE"
    assert state["budget"] == 1900
    assert run.venue.balance_reads >= len(run.commands)
    before = len(run.commands)
    await run.start()
    await run.tick()
    assert len(run.commands) == before
    assert PortfolioStrategy.rank_calls == 1


async def test_an_unfilled_close_blocks_every_open_even_after_restart():
    run = Run(PortfolioVenue(defer_fills=True))
    await run.seed("OLD/USDT:USDT", 2)
    await run.start()
    await run.tick()
    await run.start()
    for _ in range(5):
        await run.tick()
    assert len(run.commands) == 1
    assert run.commands[0].symbol == "OLD/USDT:USDT"
    assert (
        run.driver.operator_observation(run.context())["selection"]["last_rebalance"]["status"]
        != "COMPLETE"
    )


async def test_margin_preflight_scales_all_ten_slots_equally():
    run = Run()
    run.venue.margin_ceiling = 1000
    await run.start()
    for _ in range(20):
        await run.tick()
    assert len(run.ledger.positions_of("portfolio")) == 10
    assert all(p.current_amount == pytest.approx(1) for p in run.ledger.positions_of("portfolio"))
    state = run.driver.operator_observation(run.context())["selection"]["last_rebalance"]
    assert state["scale"] == pytest.approx(1000 / 1900)
    assert state["status"] == "COMPLETE"


async def test_impossible_minimum_aborts_before_closing_an_existing_position():
    class HighMinimum(PortfolioVenue):
        def get_min_notional_value(self, symbol):
            return 200

    run = Run(HighMinimum())
    await run.seed("OLD/USDT:USDT", 2)
    await run.start()
    await run.tick()
    assert run.commands == []
    assert len(run.ledger.positions_of("portfolio")) == 1
    assert (
        run.driver.operator_observation(run.context())["selection"]["last_rebalance"]["status"]
        == "INCOMPLETE"
    )


async def test_a_retired_filled_open_is_not_submitted_again():
    run = Run()
    await run.start()
    await run.tick()  # close/reduce -> sync
    await run.tick()  # first open fills
    first = run.commands[0]
    run.now += timedelta(minutes=6)
    run.clock.set(run.now)
    run.venue.now = run.now
    await run.coordinator.tick(run.now)
    assert run.coordinator.get_order(first.client_order_id) is None
    await run.start()
    await run.tick()
    assert len([o for o in run.commands if o.symbol == first.symbol]) == 1
    assert run.ledger.position(first.symbol, "portfolio").current_amount == pytest.approx(1.9)


async def test_preflight_validates_resize_deltas_before_any_close():
    class Minimum(PortfolioVenue):
        def get_min_notional_value(self, symbol):
            return 50

    run = Run(Minimum())
    await run.seed("OLD/USDT:USDT", 2)
    await run.seed(PAIRS[0], 2.2)
    await run.start()
    await run.tick()
    assert run.commands == []
    assert len(run.ledger.positions_of("portfolio")) == 2


async def test_complete_drift_is_reported_without_reopening_a_closed_slot():
    run = Run()
    await run.start()
    for _ in range(20):
        await run.tick()
    run.venue._apply_fill(PAIRS[0], OrderSide.SELL, 1.9, 100)
    await run.ledger.apply_fill(
        pair=PAIRS[0],
        strategy_id="portfolio",
        side=OrderSide.SELL,
        quantity=1.9,
        price=100,
        at=run.now,
        order_id="stop",
        client_order_id="stop",
    )
    before = len(run.commands)
    await run.tick()
    state = run.driver.operator_observation(run.context())["selection"]["last_rebalance"]
    assert state["status"] == "INCOMPLETE"
    await run.start()
    for _ in range(15):
        await run.tick()
    assert len(run.commands) == before


@pytest.mark.parametrize("ticks", [2, 20])
async def test_disk_restart_restores_target_fills_and_transaction(tmp_path, ticks):
    from ohlryn.application.live.persistence import FileExecutionRepository
    from ohlryn.application.live.trade_store import SqliteTradeStore

    path = tmp_path / "trades.db"
    checkpoint = tmp_path / "orders.json"
    run = Run(store=SqliteTradeStore(path), repository=FileExecutionRepository(checkpoint))
    await run.start()
    for _ in range(ticks):
        await run.tick()
    run.now += timedelta(minutes=6)
    run.clock.set(run.now)
    run.venue.now = run.now
    await run.coordinator.tick(run.now)
    run.store.close()
    restarted = Run(
        run.venue, store=SqliteTradeStore(path), repository=FileExecutionRepository(checkpoint)
    )
    restarted.now = run.now
    restarted.clock.set(run.now)
    restarted.venue.now = run.now
    await restarted.ledger.restore()
    await restarted.coordinator.recover(await restarted.venue.get_open_orders())
    await restarted.start()
    await restarted.tick()
    assert all(o.symbol != PAIRS[0] for o in restarted.commands)
    if ticks == 20:
        assert restarted.commands == []
    else:
        assert len(restarted.commands) == 1
    assert restarted.ledger.position(PAIRS[0], "portfolio").current_amount == pytest.approx(1.9)
    restarted.store.close()


async def test_margin_rejection_is_incomplete_with_bounded_retry():
    from ohlryn.live.errors import DefinitiveOrderRejection

    class Rejected(PortfolioVenue):
        async def create_order(self, *args, **kwargs):
            raise DefinitiveOrderRejection("binance", -2019, "insufficient margin")

    run = Run(Rejected())
    await run.start()
    await run.tick()
    with pytest.raises(DefinitiveOrderRejection):
        await run.tick()
    await run.tick()
    state = run.driver.operator_observation(run.context())["selection"]["last_rebalance"]
    assert state["status"] == "INCOMPLETE"
    assert state["reason"] == "order rejected"
    for _ in range(5):
        await run.tick()
    assert len(run.commands) == 1


async def test_partial_fill_cannot_advance_or_complete():
    from dataclasses import replace

    from ohlryn.live import OrderStatus

    run = Run(PortfolioVenue(defer_fills=True))
    await run.start()
    await run.tick()
    await run.tick()
    intent = run.commands[0]
    order = run.venue.orders[intent.client_order_id]
    partial = replace(
        order, status=OrderStatus.PARTIALLY_FILLED, exec_qty=0.5, avg_price=100, exec_quote=50
    )
    run.venue._apply_fill(intent.symbol, intent.side, 0.5, 100)
    await run.coordinator.on_exchange_update(partial)
    await run.tick()
    state = run.driver.operator_observation(run.context())["selection"]["last_rebalance"]
    assert state["status"] == "INCOMPLETE"
    for _ in range(5):
        await run.tick()
    assert len(run.commands) == 1


async def test_stop_during_open_phase_halts_target_across_restart(monkeypatch):
    run = Run()
    await run.start()
    await run.tick()
    await run.tick()

    async def stop(self, **kwargs):
        return 101.0

    monkeypatch.setattr(PortfolioStrategy, "custom_stop_loss", stop)
    await run.tick()
    assert run.commands[-1].tag == "stop_loss"
    assert run.ledger.position(PAIRS[0], "portfolio") is None
    await run.start()
    for _ in range(20):
        await run.tick()
    assert len(run.commands) == 2
    assert run.driver._portfolio.state["status"] == "INCOMPLETE"


async def test_temporary_error_cannot_reactivate_completed_target():
    run = Run()
    await run.start()
    for _ in range(20):
        await run.tick()
    await run.driver._portfolio.incomplete(run.context(), "temporary analysis failure")
    run.venue._apply_fill(PAIRS[0], OrderSide.SELL, 1.9, 100)
    await run.ledger.apply_fill(
        pair=PAIRS[0],
        strategy_id="portfolio",
        side=OrderSide.SELL,
        quantity=1.9,
        price=100,
        at=run.now,
        order_id="stop",
        client_order_id="stop",
    )
    before = len(run.commands)
    await run.start()
    for _ in range(30):
        await run.tick()
    assert len(run.commands) == before


async def test_defensive_scale_applies_once_to_every_slot_and_later_risk_halts():
    run = Run()
    run.entry_scales = {"portfolio": 0.5}
    await run.start()
    for _ in range(20):
        await run.tick()
    assert len(run.ledger.positions_of("portfolio")) == 10
    assert all(
        p.current_amount == pytest.approx(0.95) for p in run.ledger.positions_of("portfolio")
    )
    assert run.driver._portfolio.state["status"] == "COMPLETE"
    before = len(run.commands)
    run.entry_scales = {"portfolio": 0}
    await run.tick()
    assert run.driver._portfolio.state["status"] == "INCOMPLETE"
    run.entry_scales = {"portfolio": 1}
    await run.start()
    for _ in range(20):
        await run.tick()
    assert len(run.commands) == before


async def test_corrupt_execution_checkpoint_refuses_start():
    from ohlryn.strategy.portfolio import PortfolioTargetError

    run = Run()
    await run.store.set_kv("portfolio.execution.v1:portfolio", {"version": 1, "phase": "OPEN"})
    with pytest.raises(PortfolioTargetError, match="checkpoint"):
        await run.start()
    assert run.commands == []

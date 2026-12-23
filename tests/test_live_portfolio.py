import math
import sqlite3
import sys
from contextlib import closing
from dataclasses import replace
from datetime import timedelta

import pytest
from _live_driver_fixtures import (
    CrossoverStrategy,
    FixedClock,
    MemoryEventSink,
    MemoryRepository,
    MemoryTradeStore,
    ReplayVenue,
    candles,
)

from ohlryn.application.live.driver import LiveStrategyDriver
from ohlryn.application.live.handler import CancelOrder, LiveContext, LiveOrderBook
from ohlryn.application.live.position_ledger import LedgerFedSink, LivePositionLedger
from ohlryn.application.live.shared_config import StrategyDataRequirements
from ohlryn.live import AccountBalance, LiveExecutionCoordinator, OrderSide
from ohlryn.live.exchange.binance._rest import BinanceFuturesClient
from ohlryn.models.trade import PositionSide
from ohlryn.strategy import LimitLadder
from ohlryn.strategy.portfolio import PortfolioRequest, PortfolioWeight

PAIRS = tuple(f"P{i}/USDT:USDT" for i in range(10))
OLD = "OLD/USDT:USDT"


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


class BinanceLotVenue(PortfolioVenue, BinanceFuturesClient):
    """Offline fills with the real Binance quantity normalization and minimums."""

    get_min_order_quantity = BinanceFuturesClient.get_min_order_quantity
    get_min_notional_value = BinanceFuturesClient.get_min_notional_value

    def __init__(self):
        super().__init__()
        self.equity = self.margin_ceiling = 2000 * 100.6 / 190
        self.precisions = {
            self.clean_symbol(pair): {
                "quantity_step": ("0.01", "0.025", "0.03")[index % 3],
                "min_qty": "0.01",
                "min_notional": "5",
            }
            for index, pair in enumerate((*PAIRS, "OLD/USDT:USDT"))
        }


class CrossMarginVenue(PortfolioVenue):
    async def get_positions(self, **kwargs):
        return [
            replace(p, releasable_margin=p.position_amount * 100) for p in self.positions.values()
        ]


class Run:
    def __init__(
        self,
        venue=None,
        *,
        store=None,
        repository=None,
        execution_policy=None,
        strategy_type=None,
    ):
        self.strategy_type = strategy_type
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
            policy=execution_policy,
            clock=self.clock,
        )
        self.commands = []

    def context(self):
        return LiveContext(
            self.now,
            self.venue,
            LiveOrderBook(self.coordinator),
            True,
            self.store,
            self.ledger,
        )

    async def start(self):
        self.driver = LiveStrategyDriver(
            strategy_id="portfolio",
            # Looked up here rather than bound as a default: other suites swap
            # the module's PortfolioStrategy for their own.
            strategy_type=self.strategy_type or PortfolioStrategy,
            params={},
            instrument_ids=tuple(
                dict.fromkeys(
                    PAIRS
                    + ("OLD/USDT:USDT",)
                    + tuple(p.pair for p in self.ledger.positions_of("portfolio"))
                )
            ),
            capital_weight=0.95,
            requirements=StrategyDataRequirements(primary_timeframe="1h", required_history_bars=18),
        )
        await self.driver.start(self.context())

    async def tick(self):
        self.now += timedelta(seconds=5)
        self.clock.set(self.now)
        self.venue.now = self.now
        context = self.context()
        ask = (
            self.driver.on_lead
            if self.driver.lead_window_closing(context.now) is not None
            else self.driver.on_candle_close
        )
        commands = await ask(context)
        for command in commands:
            if isinstance(command, CancelOrder):
                await self.coordinator.cancel(command.client_order_id)
                continue
            planned = await self.driver.prepare_portfolio_order(self.context(), command)
            if planned is False:
                break
            self.commands.append(command.intent)
            try:
                await self.coordinator.submit(command.intent)
            except Exception:
                if planned is True:
                    await self.driver.portfolio_order_result(self.context(), command)
                raise
            if planned is True and not await self.driver.portfolio_order_result(
                self.context(), command
            ):
                break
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


async def test_all_ten_opens_are_submitted_on_first_dispatch_without_fills():
    run = Run(PortfolioVenue(defer_fills=True))
    await run.start()
    # The first tick may be the close/reduce account barrier; the first
    # dispatch must contain the entire OPEN phase despite ACK-only replies.
    for _ in range(2):
        commands = await run.tick()
        if commands:
            break
    assert len(commands) == 10
    assert len(run.venue.orders) == 10
    assert not run.ledger.positions_of("portfolio")
    identities = set(run.venue.orders)
    await run.start()
    await run.tick()
    assert set(run.venue.orders) == identities


async def test_partial_dispatch_restart_submits_only_saved_unsent_identities():
    run = Run(PortfolioVenue(defer_fills=True))
    await run.start()
    await run.tick()
    commands = await run.driver.on_candle_close(run.context())
    assert len(commands) == 10
    for command in commands[:2]:
        assert await run.driver.prepare_portfolio_order(run.context(), command)
        await run.coordinator.submit(command.intent)
        # Crash after ACK, before recording the local submission receipt.
    await run.start()
    resumed = await run.tick()
    assert [c.intent.client_order_id for c in resumed] == [
        c.intent.client_order_id for c in commands[2:]
    ]
    assert len(run.venue.orders) == 10


async def test_market_close_keeps_its_planned_price_through_restarts_and_partial_fills(tmp_path):
    from ohlryn.application.live.persistence import FileExecutionRepository
    from ohlryn.application.live.trade_store import SqliteTradeStore
    from ohlryn.live import ExecutionPolicy, OrderStatus
    from ohlryn.server.console.stats import trade_order

    pair = "OLD/USDT:USDT"
    venue = PortfolioVenue(defer_fills=True)
    path = tmp_path / "trades.db"
    repository = FileExecutionRepository(tmp_path / "orders.json")
    policy = ExecutionPolicy(defer_market_partial_fills=False)
    with closing(SqliteTradeStore(path)) as store:
        original = Run(venue, store=store, repository=repository)
        await original.seed(pair, 2)
        await original.start()
        (planned,) = await original.driver.on_candle_close(original.context())

    venue.price_override = 101
    with closing(SqliteTradeStore(path)) as store:
        resumed = Run(venue, store=store, repository=repository, execution_policy=policy)
        await resumed.ledger.restore()
        await resumed.start()
        await resumed.tick()
        assert resumed.commands == [planned.intent]
        order = venue.orders[planned.intent.client_order_id]
        partial = replace(order, status=OrderStatus.PARTIALLY_FILLED, exec_qty=0.5, exec_quote=49.5)
        venue.orders[order.client_order_id] = partial
        venue._apply_fill(pair, OrderSide.SELL, 0.5, 99)
        await resumed.coordinator.on_exchange_update(partial)

    with closing(SqliteTradeStore(path)) as store:
        restarted = Run(venue, store=store, repository=repository, execution_policy=policy)
        await restarted.ledger.restore()
        await restarted.coordinator.recover([partial])
        await restarted.start()
        for status, cumulative, quote, quantity, price in (
            (OrderStatus.PARTIALLY_FILLED, 1, 99.5, 0.5, 100),
            (OrderStatus.FILLED, 2, 200.5, 1, 101),
        ):
            venue._apply_fill(pair, OrderSide.SELL, quantity, price)
            await restarted.coordinator.on_exchange_update(
                replace(order, status=status, exec_qty=cumulative, exec_quote=quote)
            )
        (trade,) = await store.get_trades(pair=pair)

    assert trade.pnl == pytest.approx(0.5)
    legacy, *fills = [trade_order(fill, costs_known=True) for fill in trade.orders]
    assert legacy["slippage_availability"] == "unavailable"
    assert legacy["slippage_pct"] is None
    assert [fill["client_order_id"] for fill in fills] == [order.client_order_id] * 3
    assert [fill["reference_price"] for fill in fills] == [100, 100, 100]
    assert [fill["price"] for fill in fills] == [99, 100, 101]
    assert [fill["amount"] for fill in fills] == [0.5, 0.5, 1]
    assert [fill["slippage_availability"] for fill in fills] == ["available"] * 3
    assert [fill["slippage_pct"] for fill in fills] == pytest.approx([1, 0, -1])


@pytest.mark.parametrize("reflected", [False, True])
async def test_ack_reservations_neither_overspend_nor_double_subtract_free(reflected):
    class ReservedVenue(PortfolioVenue):
        async def get_balance(self, **kwargs):
            balance = (await super().get_balance())["USDT"]
            reserved = sum(o.orig_qty * 100 for o in self.orders.values()) if reflected else 0
            return {
                "USDT": replace(balance, free=balance.free - reserved, used=balance.used + reserved)
            }

    run = Run(ReservedVenue(defer_fills=True))
    await run.start()
    await run.tick()
    await run.tick()
    assert len(run.venue.orders) == 10
    assert sum(o.orig_qty * 100 for o in run.venue.orders.values()) <= 1900
    await run.start()
    await run.tick()
    assert len(run.venue.orders) == 10


async def test_third_rejection_holds_remaining_orders_then_recovers_same_target():
    from ohlryn.live.errors import DefinitiveOrderRejection

    class RejectOnce(PortfolioVenue):
        rejected = False

        async def create_order(self, *args, **kwargs):
            if len(self.orders) == 2 and not self.rejected:
                self.rejected = True
                raise DefinitiveOrderRejection("binance", -2019, "insufficient margin")
            return await super().create_order(*args, **kwargs)

    run = Run(RejectOnce())
    await run.start()
    await run.tick()
    with pytest.raises(DefinitiveOrderRejection):
        await run.tick()
    target = run.driver._portfolio.state["target_id"]
    assert len(run.venue.orders) == 2
    for _ in range(10):
        await run.tick()
    assert len(run.venue.orders) == 2
    for _ in range(8):
        await run.tick()
    assert run.driver._portfolio.state["status"] == "COMPLETE"
    assert run.driver._portfolio.state["target_id"] == target
    assert len(run.venue.orders) == 10


async def test_legacy_unknown_submission_migrates_without_reissuing_identity():
    import copy

    run = Run(PortfolioVenue(defer_fills=True))
    await run.start()
    await run.tick()
    commands = await run.driver.on_candle_close(run.context())
    state = copy.deepcopy(run.driver._portfolio.state)
    state.pop("phase_id")
    state.pop("orders")
    state["pending"] = vars_intent(commands[0].intent)
    await run.store.delete_kv(run.driver._portfolio._key)
    await run.store.set_kv("portfolio.execution.v1:portfolio", state)
    await run.start()
    for _ in range(15):
        await run.tick()
    assert run.commands == []
    assert (
        run.driver._portfolio.state["orders"][0]["client_order_id"]
        == commands[0].intent.client_order_id
    )
    assert run.driver._portfolio.state["status"] == "INCOMPLETE"
    assert (await run.store.get_kv("portfolio.execution.v1:portfolio"))["phase"] == "MIGRATED_V2"


def vars_intent(intent):
    return {
        "client_order_id": intent.client_order_id,
        "symbol": intent.symbol,
        "side": intent.side.value,
        "amount": intent.amount,
        "strategy_id": intent.strategy_id,
        "logical_risk": intent.logical_risk.value,
        "sizing_leverage": intent.sizing_leverage,
    }


async def test_execution_plan_and_legacy_fence_are_an_atomic_transaction(tmp_path):
    import sqlite3

    from ohlryn.application.live.trade_store import SqliteTradeStore

    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    try:
        await store.set_kv("portfolio.execution.v1:portfolio", {"phase": "OPEN"})
        with sqlite3.connect(path) as connection:
            connection.execute("""CREATE TRIGGER refuse_fence BEFORE UPDATE ON strategy_state
                WHEN NEW.key = 'portfolio.execution.v1:portfolio'
                BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="simulated write failure"):
            await store.set_kv_many(
                {
                    "portfolio.execution.v2:portfolio": {"phase": "OPEN"},
                    "portfolio.execution.v1:portfolio": {"phase": "MIGRATED_V2"},
                }
            )
        assert await store.get_kv("portfolio.execution.v2:portfolio") is None
        assert await store.get_kv("portfolio.execution.v1:portfolio") == {"phase": "OPEN"}
    finally:
        store.close()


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


async def test_one_fractional_step_keeps_every_slot_inside_its_budget(monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "PAIRS", ("ONE/USDT:USDT", *PAIRS[1:]))
    venue = BinanceLotVenue()
    run = Run(venue)
    await run.start()
    for _ in range(25):
        await run.tick()
    state = run.driver._portfolio.state
    assert state["status"] == "COMPLETE"
    held = run.ledger.positions_of("portfolio")
    assert len(held) == 10
    assert sum(p.side is PositionSide.LONG for p in held) == 5
    assert sum(p.side is PositionSide.SHORT for p in held) == 5
    # ONE's assigned amount is 100.6 lot steps: nearest rounding would overspend.
    assert state["amounts"]["ONE/USDT:USDT"] == 1.0
    allocation = venue.equity * 0.95 / 10
    assert all(p.current_amount * 100 <= allocation for p in held)
    assert sum(p.current_amount * 100 for p in held) <= venue.equity * 0.95
    assert all(p.current_amount >= 0.01 and p.current_amount * 100 >= 5 for p in held)
    before = len(run.commands)
    await run.start()
    await run.tick()
    assert len(run.commands) == before


@pytest.mark.parametrize(
    "equity,held_amount,reduction", [(10000, 10.2, 0.7), (2000 * 100.1 / 190, 1.2, 0.2)]
)
async def test_reduce_decimal_delta_cannot_leave_one_lot_over_budget(
    equity, held_amount, reduction
):
    venue = BinanceLotVenue()
    venue.equity = venue.margin_ceiling = equity
    for precision in venue.precisions.values():
        precision["quantity_step"] = "0.01"
    run = Run(venue)
    await run.seed(PAIRS[0], held_amount)
    await run.start()
    for _ in range(25):
        await run.tick()
    assert run.driver._portfolio.state["status"] == "COMPLETE"
    assert run.commands[0].amount == reduction
    held = run.ledger.positions_of("portfolio")
    assert all(p.current_amount * 100 <= venue.equity * 0.95 / 10 for p in held)
    assert sum(p.current_amount * 100 for p in held) <= venue.equity * 0.95
    before = len(run.commands)
    await run.start()
    await run.tick()
    assert len(run.commands) == before


@pytest.mark.parametrize("minimum_type", ["min_qty", "min_notional"])
@pytest.mark.parametrize("held_amount", [9.3, 9.7])
@pytest.mark.parametrize("minimum,dust", [(5, False), (50, True)])
async def test_resize_ignores_deadband_and_only_accepts_untradeable_dust(
    held_amount, minimum, dust, minimum_type
):
    venue = BinanceLotVenue()
    venue.equity = venue.margin_ceiling = 10000
    for precision in venue.precisions.values():
        precision["quantity_step"] = "0.01"
        precision[minimum_type] = str(minimum / 100 if minimum_type == "min_qty" else minimum)
    run = Run(venue)
    await run.seed("OLD/USDT:USDT", 1)
    await run.seed(PAIRS[0], held_amount)
    await run.start()
    for _ in range(25):
        await run.tick()
    state = run.driver._portfolio.state
    assert state["status"] == "COMPLETE"
    orders = [o for o in run.commands if o.symbol == PAIRS[0]]
    if dust:
        assert orders == []
        assert state["dust"][PAIRS[0]]["notional"] == pytest.approx(20)
        assert state["dust"][PAIRS[0]]["equity_fraction"] == pytest.approx(0.002)
        assert state["dust"][PAIRS[0]]["direction"] == ("under" if held_amount < 9.5 else "over")
    else:
        assert len(orders) == 1 and orders[0].amount == 0.2
        assert not state["dust"]
    before = len(run.commands)
    await run.start()
    await run.tick()
    assert len(run.commands) == before
    assert run.driver._portfolio.state["status"] == "COMPLETE"


async def test_float_conversion_cannot_round_ten_allocations_above_budget():
    venue = BinanceLotVenue()
    venue.equity = venue.margin_ceiling = 2000 * 100 / 190
    for precision in venue.precisions.values():
        precision["quantity_step"] = "0.01"
    run = Run(venue)
    await run.start()
    for _ in range(25):
        await run.tick()
    state = run.driver._portfolio.state
    assert state["status"] == "COMPLETE"
    held = run.ledger.positions_of("portfolio")
    assert sum(p.current_amount * 100 for p in held) <= state["budget"]
    assert all(p.current_amount * 100 <= state["budget"] / 10 for p in held)


async def test_restart_cannot_mark_an_over_budget_completed_slot_complete():
    run = Run(BinanceLotVenue())
    await run.start()
    for _ in range(25):
        await run.tick()
    assert run.driver._portfolio.state["status"] == "COMPLETE"
    await run.seed(PAIRS[0], 0.05)
    before = len(run.commands)
    await run.start()
    await run.tick()
    assert run.driver._portfolio.state["status"] == "INCOMPLETE"
    assert len(run.commands) == before


@pytest.mark.parametrize("held_amount,reduction", [(0.4, 0.3), (0.8, 0.7), (100.0, 99.9)])
async def test_reduced_ledger_float_residue_completes_without_a_dust_order(held_amount, reduction):
    venue = BinanceLotVenue()
    venue.equity = venue.margin_ceiling = 2000 * 10.01 / 190
    for precision in venue.precisions.values():
        precision["quantity_step"] = "0.01"
    run = Run(venue)
    await run.seed(PAIRS[0], held_amount)
    await run.start()
    for _ in range(25):
        await run.tick()
    assert run.driver._portfolio.state["status"] == "COMPLETE"
    assert run.commands[0].amount == reduction
    assert len(run.commands) == 10
    assert len(run.ledger.positions_of("portfolio")) == 10
    before = len(run.commands)
    await run.start()
    await run.tick()
    assert len(run.commands) == before


@pytest.mark.parametrize(
    "held_amount,history_amount,step",
    [
        (19.48, 19.480000000000004, "0.01"),
        (19.48, 19.479999999999997, "0.01"),
        (1e-8, math.nextafter(1e-8, math.inf), "0.0000000001"),
        (1e-8, math.nextafter(1e-8, 0.0), "0.0000000001"),
    ],
)
async def test_legacy_open_float_noise_does_not_block_rebalance(
    tmp_path, held_amount, history_amount, step
):
    from ohlryn.application.live.trade_store import SqliteTradeStore

    pair = "OLD/USDT:USDT"
    path = tmp_path / "trades.db"
    venue = BinanceLotVenue()
    venue.precisions[venue.clean_symbol(pair)].update(
        quantity_step=step, min_qty=step, min_notional=step
    )
    run = Run(venue, store=SqliteTradeStore(path))
    try:
        await run.seed(pair, held_amount)
        # Legacy rows can retain binary noise in the original fill while the
        # durable current quantity is already aligned to the venue lot.
        with sqlite3.connect(path) as legacy:
            legacy.execute("UPDATE trades SET amount = ? WHERE pair = ?", (history_amount, pair))
            legacy.execute("UPDATE orders SET amount = ? WHERE symbol = ?", (history_amount, pair))
        await run.ledger.restore()
        await run.start()
        for _ in range(25):
            await run.tick()
        assert run.driver._portfolio.state["status"] == "COMPLETE"
        assert run.commands[0].symbol == pair
        assert run.commands[0].side is OrderSide.SELL
        assert run.commands[0].amount == held_amount
        assert run.ledger.position(pair, "portfolio") is None
        assert len(run.ledger.positions_of("portfolio")) == 10
    finally:
        run.store.close()


@pytest.mark.parametrize("held_amount,history_amount", [(19.48, 19.48000001), (1e-8, 1.01e-8)])
async def test_legacy_open_quantity_mismatch_still_blocks_rebalance(
    tmp_path, held_amount, history_amount
):
    from ohlryn.application.live.trade_store import SqliteTradeStore

    pair = "OLD/USDT:USDT"
    path = tmp_path / "trades.db"
    run = Run(BinanceLotVenue(), store=SqliteTradeStore(path))
    try:
        await run.seed(pair, held_amount)
        with sqlite3.connect(path) as legacy:
            legacy.execute("UPDATE trades SET amount = ? WHERE pair = ?", (history_amount, pair))
            legacy.execute("UPDATE orders SET amount = ? WHERE symbol = ?", (history_amount, pair))
        await run.ledger.restore()
        await run.start()
        await run.tick()
        assert run.commands == []
        assert run.driver._portfolio.state["status"] == "INCOMPLETE"
        assert "fill history" in run.driver._portfolio.state["reason"]
    finally:
        run.store.close()


@pytest.mark.parametrize("missing_fill", [False, True])
async def test_persisted_partial_fill_history_rebalances_only_when_complete(tmp_path, missing_fill):
    from ohlryn.application.live.trade_store import SqliteTradeStore

    venue = BinanceLotVenue()
    venue.equity = venue.margin_ceiling = 2000 * 10.01 / 190
    for precision in venue.precisions.values():
        precision["quantity_step"] = "0.01"
    path = tmp_path / "trades.db"
    run = Run(venue, store=SqliteTradeStore(path))
    await run.seed(PAIRS[0], 0.8)
    for amount in (0.3, 0.4):
        venue._apply_fill(PAIRS[0], OrderSide.SELL, amount, 100)
        await run.ledger.apply_fill(
            pair=PAIRS[0],
            strategy_id="portfolio",
            side=OrderSide.SELL,
            quantity=amount,
            price=100,
            at=run.now,
            order_id="partial",
            client_order_id="partial",
        )
    run.store.close()
    if missing_fill:
        with sqlite3.connect(path) as legacy:
            legacy.execute(
                "DELETE FROM orders WHERE client_order_id = ? AND amount = ?", ("partial", 0.3)
            )
    run.store = SqliteTradeStore(path)
    run.ledger = LivePositionLedger(run.store)
    run.coordinator = LiveExecutionCoordinator(
        venue,
        MemoryRepository(),
        LedgerFedSink(run.ledger, MemoryEventSink(), {"portfolio": 1}),
        clock=run.clock,
    )
    await run.ledger.restore()
    await run.start()
    for _ in range(25):
        await run.tick()
    if missing_fill:
        assert run.commands == []
        assert run.driver._portfolio.state["status"] == "INCOMPLETE"
        assert "fill history" in run.driver._portfolio.state["reason"]
    else:
        assert run.driver._portfolio.state["status"] == "COMPLETE"
        assert len(run.commands) == 9
        assert all(command.symbol != PAIRS[0] for command in run.commands)
    run.store.close()


@pytest.mark.parametrize("minimum", ["min_qty", "min_notional"])
async def test_floor_below_exchange_minimum_skips_only_that_slot(minimum):
    venue = BinanceLotVenue()
    venue.equity = venue.margin_ceiling = 2000 * 10.6 / 190
    venue.precisions[venue.clean_symbol(PAIRS[0])][minimum] = (
        "0.11" if minimum == "min_qty" else "10.5"
    )
    run = Run(venue)
    await run.seed("OLD/USDT:USDT", 0.3)
    await run.start()
    await run.tick()
    await run.start()
    for _ in range(12):
        await run.tick()
    state = run.driver._portfolio.state
    assert state["status"] == "COMPLETE"
    assert state["skipped_minimum"] == {PAIRS[0]: None}
    assert [c.symbol for c in run.commands] == ["OLD/USDT:USDT", *PAIRS[1:]]
    assert all(c.amount * 100 <= 10.6 for c in run.commands[1:])
    await run.start()
    await run.tick()
    assert len(run.commands) == 10


async def test_lot_normalization_preserves_close_reduce_sync_open_increase_order():
    run = Run(BinanceLotVenue())
    await run.seed("OLD/USDT:USDT", 0.3)
    await run.seed(PAIRS[0], 1.5)
    await run.seed(PAIRS[1], 0.5)
    await run.start()
    observed = []
    for _ in range(25):
        commands = await run.tick()
        observed.append((run.driver._portfolio.state["phase"], len(commands)))
    assert run.driver._portfolio.state["status"] == "COMPLETE"
    assert [order.symbol for order in run.commands[:2]] == ["OLD/USDT:USDT", PAIRS[0]]
    assert all(order.side is OrderSide.SELL for order in run.commands[:2])
    assert ("SYNC", 0) in observed
    assert [phase for phase, count in observed if count] == [
        "CLOSE",
        "REDUCE",
        "OPEN",
        "INCREASE",
    ]
    assert run.commands[-1].symbol == PAIRS[1]
    before = len(run.commands)
    await run.start()
    await run.tick()
    assert len(run.commands) == before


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


async def test_profitable_owned_cross_margin_funds_95_percent_after_close_and_sync():
    run = Run(CrossMarginVenue())
    # Five units entered at 50 now require 500 at the current 100 mark. Equity
    # already includes the 250 unrealized gain; do not add the PnL a second time.
    run.venue._apply_fill("OLD/USDT:USDT", OrderSide.BUY, 5, 100)
    await run.ledger.apply_fill(
        pair="OLD/USDT:USDT",
        strategy_id="portfolio",
        side=OrderSide.BUY,
        quantity=5,
        price=50,
        at=run.now,
        order_id="seed",
        client_order_id="seed",
    )
    await run.start()
    for _ in range(25):
        await run.tick()
    state = run.driver._portfolio.state
    assert state["status"] == "COMPLETE"
    assert state["scale"] == 1
    assert sum(
        p.current_amount * 100 for p in run.ledger.positions_of("portfolio")
    ) == pytest.approx(1900)
    assert run.commands[0].symbol == "OLD/USDT:USDT"
    before = len(run.commands)
    await run.start()
    await run.tick()
    assert len(run.commands) == before


@pytest.mark.parametrize("venue_type", [CrossMarginVenue, PortfolioVenue])
@pytest.mark.parametrize("other_side", [OrderSide.BUY, OrderSide.SELL])
async def test_margin_credit_preserves_shared_owners_and_external_order_reservations(
    other_side, venue_type
):
    run = Run(venue_type())
    run.venue.margin_ceiling = 1900  # 100 reserved by an external order.
    pair = "OLD/USDT:USDT"
    await run.seed(pair, 5)
    run.venue._apply_fill(pair, other_side, 2, 100)
    await run.ledger.apply_fill(
        pair=pair,
        strategy_id="other",
        side=other_side,
        quantity=2,
        price=100,
        at=run.now,
        order_id="other",
        client_order_id="other",
    )
    await run.start()
    for _ in range(25):
        await run.tick()
    state = run.driver._portfolio.state
    assert run.ledger.position(pair, "other").current_amount == 2
    if other_side is OrderSide.SELL:
        assert state["status"] == "INCOMPLETE"
        assert run.commands == []
    else:
        assert state["status"] == "COMPLETE"
        assert state["scale"] == pytest.approx(1700 / 1900)
        assert sum(
            p.current_amount * 100 for p in run.ledger.positions_of("portfolio")
        ) == pytest.approx(1700)
        assert run.venue.positions[pair].position_amount == 2


@pytest.mark.parametrize(
    "venue_amount,residual,allowed", [(100000000.2, 0.0, True), (100000000.2001, 0.0001, False)]
)
async def test_decimal_shared_holdings_pass_preflight_and_real_residuals_still_block(
    venue_amount, residual, allowed
):
    venue = CrossMarginVenue()
    venue.equity = venue.margin_ceiling = 100000000.2 * 100
    run = Run(venue)
    pair = PAIRS[0]
    await run.seed(pair, 100000000.1)
    await run.ledger.apply_fill(
        pair=pair,
        strategy_id="other",
        side=OrderSide.BUY,
        quantity=0.1,
        price=100,
        at=run.now,
        order_id="other",
        client_order_id="other",
    )
    venue.positions[pair] = replace(venue.positions[pair], position_amount=venue_amount)
    assert run.ledger.net(pair) == 100000000.2
    assert run.ledger.external_residual(pair, venue.positions[pair]) == residual
    await run.start()
    await run.tick()
    if allowed:
        assert run.driver._portfolio.state["status"] == "RUNNING"
        assert run.commands[0].side is OrderSide.SELL
    else:
        assert run.driver._portfolio.state["status"] == "INCOMPLETE"
        assert run.commands == []
        assert "position mismatch" in run.driver._portfolio.state["reason"]


class TrailingPositionsVenue(PortfolioVenue):
    """Reports a fill at once and keeps answering the position from before it.

    Binance did this on a live rebalance: its position read showed the
    account without the order it had just reported filled for a tenth of a
    second after the fill, and caught up within half a minute.
    """

    def __init__(self):
        super().__init__()
        self.answered = None

    def trail(self):
        self.answered = dict(self.positions)

    def catch_up(self):
        self.answered = None

    async def get_positions(self, **kwargs):
        if self.answered is None:
            return await super().get_positions(**kwargs)
        return list(self.answered.values())


async def _opening_behind_the_venue():
    run = Run(TrailingPositionsVenue())
    await run.start()
    await run.tick()  # nothing to close: SYNC
    run.venue.trail()
    await run.tick()  # the first open fills; the next is admitted against the venue
    return run


async def test_a_venue_behind_its_own_fill_is_looked_at_again_not_reported():
    run = await _opening_behind_the_venue()
    state = run.driver._portfolio.state
    assert len(run.commands) == 1
    assert state["status"] == "RUNNING"
    assert state["retry_at"] == (run.now + timedelta(seconds=5)).isoformat()

    run.venue.catch_up()
    for _ in range(4):
        await run.tick()
    state = run.driver._portfolio.state
    assert state["status"] == "COMPLETE"
    assert {p.pair for p in run.ledger.positions_of("portfolio")} == set(PAIRS)
    assert "converging_since" not in state


async def test_a_phase_whose_last_fill_the_venue_trails_waits_at_its_barrier():
    # The last fill of a phase is checked against the venue before the next
    # phase is planned -- the one look every phase takes right after a fill.
    run = Run(TrailingPositionsVenue())
    await run.seed("OLD/USDT:USDT", 5)
    await run.start()
    run.venue.trail()
    await run.tick()  # the close fills; the venue still answers the holding
    assert [c.symbol for c in run.commands] == ["OLD/USDT:USDT"]

    await run.tick()
    state = run.driver._portfolio.state
    assert state["status"] == "RUNNING"
    assert state["retry_at"] == (run.now + timedelta(seconds=5)).isoformat()

    run.venue.catch_up()
    for _ in range(4):
        await run.tick()
    assert run.driver._portfolio.state["status"] == "COMPLETE"


async def test_a_venue_still_behind_after_the_wait_is_reported():
    run = await _opening_behind_the_venue()
    for _ in range(11):
        await run.tick()
    assert run.driver._portfolio.state["status"] == "RUNNING"

    await run.tick()  # a minute after the venue was first found behind
    state = run.driver._portfolio.state
    assert state["status"] == "INCOMPLETE"
    assert "position mismatch" in state["reason"]
    assert len(run.commands) == 1


async def test_a_new_target_finding_the_venue_apart_is_reported_at_once():
    # Nothing of a target not yet started can be what the venue trails.
    from ohlryn.strategy.portfolio import PortfolioTarget

    run = Run(TrailingPositionsVenue())
    await run.start()
    for _ in range(4):
        await run.tick()
    state = run.driver._portfolio.state
    assert state["status"] == "COMPLETE"
    previous = PortfolioTarget.parse(state["target"])
    following = replace(
        previous,
        request=replace(
            previous.request,
            signal_at=previous.request.signal_at + timedelta(days=14),
            data_through=previous.request.data_through + timedelta(days=14),
            data_fingerprint="next-cycle",
        ),
    )

    run.venue.answered = {}
    await run.driver._portfolio.tick(run.context(), following, allow_start=True)
    state = run.driver._portfolio.state
    assert state["status"] == "INCOMPLETE"
    assert "position mismatch" in state["reason"]


async def test_fresh_sync_balance_must_cover_the_entire_missing_portfolio_before_open():
    run = Run(CrossMarginVenue())
    await run.seed("OLD/USDT:USDT", 5)
    await run.start()
    await run.tick()  # close
    await run.tick()  # terminal fill and SYNC
    assert run.driver._portfolio.state["phase"] == "SYNC"
    # Enough for one slot is not evidence for the complete ten-slot plan.
    run.venue.margin_ceiling = 1000
    before = len(run.commands)
    await run.tick()
    assert len(run.commands) == before
    assert run.driver._portfolio.state["status"] == "INCOMPLETE"


async def test_valid_exits_still_execute_if_every_new_slot_is_too_small():
    class HighMinimum(PortfolioVenue):
        def get_min_notional_value(self, symbol):
            return 200

    run = Run(HighMinimum())
    await run.seed("OLD/USDT:USDT", 2)
    await run.start()
    for _ in range(8):
        await run.tick()
    assert [(c.symbol, c.side) for c in run.commands] == [("OLD/USDT:USDT", OrderSide.SELL)]
    assert run.driver._portfolio.state["status"] == "COMPLETE"
    assert run.driver._portfolio.state["amounts"] == {}


async def test_exits_and_flips_under_the_minimum_value_close_while_a_small_slot_is_kept():
    class Minimum(PortfolioVenue):
        def get_min_notional_value(self, symbol):
            return {PAIRS[0]: 200, PAIRS[5]: 150, OLD: 200}.get(symbol, 5)

    run = Run(Minimum())
    for pair in (PAIRS[0], PAIRS[5], OLD):
        await run.seed(pair, 1)
    await run.start()
    for _ in range(10):
        await run.tick()
    await run.start()
    await run.tick()
    state = run.driver._portfolio.state
    assert state["status"] == "COMPLETE"
    closes = [(c.symbol, c.side, c.amount) for c in run.commands[:2]]
    assert closes == [(OLD, OrderSide.SELL, 1), (PAIRS[5], OrderSide.SELL, 1)]
    # The flip then opens its short; the slot whose own target is too small stays.
    assert sorted(c.symbol for c in run.commands[2:]) == sorted(PAIRS[1:])
    assert run.ledger.position(OLD, "portfolio") is None
    assert run.ledger.position(PAIRS[5], "portfolio").side == PositionSide.SHORT
    kept = run.ledger.position(PAIRS[0], "portfolio")
    assert (kept.side, kept.current_amount) == (PositionSide.LONG, 1)


@pytest.mark.parametrize("old", [OLD, PAIRS[0], PAIRS[5]])
async def test_uncloseable_holding_cannot_fund_new_orders_or_pass_as_closed(old):
    class Minimum(PortfolioVenue):
        def get_min_order_quantity(self, symbol):
            return 9 if symbol == old else None

    run = Run(Minimum())
    await run.seed(old, 8)
    run.venue.margin_ceiling = 1300  # 800 locked, 500 still available.
    await run.start()
    for _ in range(20):
        await run.tick()
    # A slot the target keeps is where it belongs; a dropped or flipped one is not.
    unresolved = [] if old == PAIRS[0] else [old]
    expected = set(PAIRS) - {old}
    for stored_status in (None, "COMPLETE"):
        if stored_status:
            # A round an older engine stored as complete says so too.
            saved = await run.store.get_kv("portfolio.execution.v2:portfolio")
            saved.update(status=stored_status, reason=None)
            await run.store.set_kv("portfolio.execution.v2:portfolio", saved)
        await run.start()
        await run.tick()
        state = run.driver._portfolio.state
        assert state["status"] == ("INCOMPLETE" if unresolved else "COMPLETE")
        assert state["progress"]["unfinished_symbols"] == unresolved
        assert all(pair in state["reason"] for pair in unresolved)
        # Reported once and followed as a finished round: nothing is retried.
        assert not state.get("halted") and state["retry_at"] is None
        assert {c.symbol for c in run.commands} == expected
        assert len(run.commands) == len(expected)
    assert all(c.amount == pytest.approx(0.5) for c in run.commands)
    assert run.ledger.position(old, "portfolio").current_amount == 8


async def test_an_exit_under_the_minimum_value_stays_when_the_account_cannot_absorb_it():
    """Another strategy's short leaves the account net smaller than this holding."""

    class Minimum(CrossMarginVenue):
        def get_min_notional_value(self, symbol):
            return 200 if symbol == OLD else 5

    run = Run(Minimum())
    await run.seed(OLD, 1)
    run.venue._apply_fill(OLD, OrderSide.SELL, 0.4, 100)
    await run.ledger.apply_fill(
        pair=OLD,
        strategy_id="other",
        side=OrderSide.SELL,
        quantity=0.4,
        price=100,
        at=run.now,
        order_id="other-short",
        client_order_id="other-short",
    )
    await run.start()
    for _ in range(20):
        await run.tick()
    state = run.driver._portfolio.state
    assert {c.symbol for c in run.commands} == set(PAIRS)
    assert state["status"] == "INCOMPLETE"
    assert OLD in state["reason"]
    assert run.ledger.position(OLD, "portfolio").current_amount == 1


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


async def test_untradeable_resize_dust_does_not_prevent_valid_closes_and_opens():
    class Minimum(PortfolioVenue):
        def get_min_notional_value(self, symbol):
            return 50

    run = Run(Minimum())
    await run.seed("OLD/USDT:USDT", 2)
    await run.seed(PAIRS[0], 2.2)
    await run.start()
    for _ in range(25):
        await run.tick()
    assert run.driver._portfolio.state["status"] == "COMPLETE"
    assert run.driver._portfolio.state["dust"][PAIRS[0]]["notional"] == pytest.approx(30)
    assert len(run.ledger.positions_of("portfolio")) == 10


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
    assert restarted.commands == []
    assert len(restarted.ledger.positions_of("portfolio")) == 10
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
    assert state["status"] == "RUNNING"
    for _ in range(5):
        await run.tick()
    assert len(run.commands) == 10


async def _answer(run, intent, status, filled):
    """The venue reports ``filled`` of ``intent`` done so far, with ``status``."""
    order = run.venue.orders[intent.client_order_id]
    if filled > order.exec_qty:
        run.venue._apply_fill(intent.symbol, intent.side, filled - order.exec_qty, 100)
    update = replace(order, status=status, exec_qty=filled, avg_price=100, exec_quote=100 * filled)
    run.venue.orders[intent.client_order_id] = update
    await run.coordinator.on_exchange_update(update)


@pytest.mark.parametrize("restart", [False, True])
async def test_a_market_open_cancelled_part_filled_is_retried_for_only_its_remainder(restart):
    from ohlryn.live import OrderStatus

    run = Run(PortfolioVenue(defer_fills=True))
    await run.start()
    for _ in range(3):
        if run.commands:
            break
        await run.tick()
    cut, *rest = run.commands
    assert len(rest) == 9
    await _answer(run, cut, OrderStatus.PARTIALLY_FILLED, 0.5)
    if restart:
        await run.start()
    await _answer(run, cut, OrderStatus.CANCELED, 0.5)
    for intent in rest:
        await _answer(run, intent, OrderStatus.FILLED, intent.amount)
    await run.tick()
    state = run.driver._portfolio.state
    assert (state["status"], state["reason"]) == ("INCOMPLETE", "order canceled")
    assert run.ledger.position(cut.symbol, "portfolio").current_amount == pytest.approx(0.5)

    run.venue._defer_fills = False
    for _ in range(30):
        await run.tick()
    assert run.driver._portfolio.state["status"] == "COMPLETE"
    (retry,) = run.commands[10:]
    assert (retry.symbol, retry.side) == (cut.symbol, cut.side)
    assert retry.amount == pytest.approx(cut.amount - 0.5)
    assert retry.client_order_id not in {c.client_order_id for c in run.commands[:10]}
    assert run.ledger.position(cut.symbol, "portfolio").current_amount == pytest.approx(cut.amount)
    assert run.venue.positions[cut.symbol].position_amount == pytest.approx(cut.amount)


async def test_market_cancel_pending_restart_restores_fills_and_retries_only_remainder(tmp_path):
    from ohlryn.application.live.persistence import FileExecutionRepository
    from ohlryn.application.live.trade_store import SqliteTradeStore
    from ohlryn.live import ExecutionPolicy, ExecutionStatus, OrderStatus
    from ohlryn.models.trade import OrderType

    venue = PortfolioVenue(defer_fills=True)
    database = tmp_path / "trades.db"
    checkpoint = tmp_path / "orders.json"
    # Persist part of the fill before shutdown so the cancellation can report
    # both already accounted for and newly executed quantities.
    policy = ExecutionPolicy(defer_market_partial_fills=False)
    with closing(SqliteTradeStore(database)) as store:
        run = Run(
            venue,
            store=store,
            repository=FileExecutionRepository(checkpoint),
            execution_policy=policy,
        )
        await run.start()
        await run.tick()
        await run.tick()
        cut, *rest = run.commands
        assert len(rest) == 9
        assert cut.order_type is OrderType.MARKET
        for intent in rest:
            await _answer(run, intent, OrderStatus.FILLED, intent.amount)
        await _answer(run, cut, OrderStatus.PARTIALLY_FILLED, 0.5)
        pending = await run.coordinator.cancel(cut.client_order_id)
        assert pending.status is ExecutionStatus.CANCEL_PENDING

    submitted = set(venue.orders)
    submission_count = venue._sequence
    # The venue fills another 0.25 before confirming cancellation while the
    # application is down. No update is delivered to the old coordinator.
    venue._apply_fill(cut.symbol, cut.side, 0.25, 100)
    venue.orders[cut.client_order_id] = replace(
        venue.orders[cut.client_order_id], status=OrderStatus.CANCELED, exec_qty=0.75, exec_quote=75
    )

    with closing(SqliteTradeStore(database)) as store:
        restarted = Run(
            venue,
            store=store,
            repository=FileExecutionRepository(checkpoint),
            execution_policy=policy,
        )
        restarted.now = pending.deadline
        restarted.clock.set(restarted.now)
        venue.now = restarted.now
        await restarted.ledger.restore()
        assert restarted.ledger.position(cut.symbol, "portfolio").current_amount == pytest.approx(
            0.5
        )

        await restarted.coordinator.recover(await venue.get_open_orders())
        recovered = restarted.coordinator.get_order(cut.client_order_id)
        assert recovered is not None
        assert recovered.status is ExecutionStatus.CANCEL_PENDING
        await restarted.coordinator.tick(restarted.now)
        settled = restarted.coordinator.get_order(cut.client_order_id)
        assert settled is not None
        assert settled.status is ExecutionStatus.CANCELED
        assert restarted.ledger.position(cut.symbol, "portfolio").current_amount == pytest.approx(
            0.75
        )

        await restarted.start()
        venue._defer_fills = False
        for _ in range(30):
            await restarted.tick()

        (retry,) = restarted.commands
        assert (retry.symbol, retry.side) == (cut.symbol, cut.side)
        assert retry.amount == pytest.approx(cut.amount - 0.75)
        assert retry.client_order_id not in submitted
        assert set(venue.orders) == submitted | {retry.client_order_id}
        assert venue._sequence == submission_count + 1
        assert restarted.driver._portfolio.state["status"] == "COMPLETE"
        assert restarted.ledger.position(cut.symbol, "portfolio").current_amount == pytest.approx(
            cut.amount
        )
        assert venue.positions[cut.symbol].position_amount == pytest.approx(cut.amount)


@pytest.mark.parametrize("restart", [False, True])
async def test_a_reversal_whose_close_is_cancelled_part_filled_closes_the_rest_before_opening(
    restart,
):
    from ohlryn.live import OrderStatus, StrategyRisk

    run = Run(PortfolioVenue(defer_fills=True))
    pair = PAIRS[6]  # target SHORT; start with a LONG of the same symbol
    await run.seed(pair, 2)
    await run.start()
    await run.tick()
    (close,) = run.commands
    await _answer(run, close, OrderStatus.PARTIALLY_FILLED, 0.5)
    if restart:
        await run.start()
    await _answer(run, close, OrderStatus.CANCELED, 0.5)
    for _ in range(3):
        await run.tick()
    state = run.driver._portfolio.state
    assert (state["status"], state["reason"]) == ("INCOMPLETE", "order canceled")
    assert run.commands == [close]
    assert run.ledger.position(pair, "portfolio").side is PositionSide.LONG

    run.venue._defer_fills = False
    for _ in range(30):
        await run.tick()
    assert run.driver._portfolio.state["status"] == "COMPLETE"
    remainder, *opens = run.commands[1:]
    assert (remainder.symbol, remainder.side) == (pair, OrderSide.SELL)
    assert remainder.logical_risk is StrategyRisk.DECREASE
    assert remainder.amount == pytest.approx(1.5)
    assert len(opens) == 10
    assert all(o.logical_risk is StrategyRisk.INCREASE for o in opens)
    assert run.ledger.position(pair, "portfolio").side is PositionSide.SHORT
    assert run.venue.positions[pair].position_amount == pytest.approx(
        next(o.amount for o in opens if o.symbol == pair)
    )


async def test_stop_during_open_phase_halts_target_across_restart(monkeypatch):
    run = Run()
    await run.start()
    await run.tick()
    await run.tick()

    async def stop(self, **kwargs):
        return 101.0 if kwargs["trade"].pair == PAIRS[0] else None

    monkeypatch.setattr(PortfolioStrategy, "custom_stop_loss", stop)
    await run.tick()
    assert run.commands[-1].tag == "stop_loss"
    assert run.ledger.position(PAIRS[0], "portfolio") is None
    await run.start()
    for _ in range(20):
        await run.tick()
    assert len(run.commands) == 11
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


async def test_corrupt_execution_checkpoint_refuses_start():
    from ohlryn.strategy.portfolio import PortfolioTargetError

    run = Run()
    await run.store.set_kv("portfolio.execution.v1:portfolio", {"version": 1, "phase": "OPEN"})
    with pytest.raises(PortfolioTargetError, match="checkpoint"):
        await run.start()
    assert run.commands == []


async def test_off_schedule_start_exposes_target_but_does_not_trade(monkeypatch):
    monkeypatch.setattr(
        PortfolioStrategy, "portfolio_rebalance_due", lambda self, now: False, raising=False
    )
    run = Run()
    await run.seed("OLD/USDT:USDT", 2)
    await run.seed(PAIRS[0], 3)
    await run.start()
    for _ in range(20):
        await run.tick()
    observation = run.driver.operator_observation(run.context())["selection"]
    assert len(observation["selected"]) == 10
    assert not run.commands
    assert run.driver._portfolio.state is None
    await run.start()
    for _ in range(3):
        await run.tick()
    assert not run.commands


async def test_running_transaction_resumes_off_schedule_and_complete_does_not_reopen(monkeypatch):
    run = Run()
    await run.start()
    await run.tick()
    await run.tick()
    assert len(run.commands) == 10
    monkeypatch.setattr(PortfolioStrategy, "portfolio_rebalance_due", lambda self, now: False)
    await run.start()
    for _ in range(20):
        await run.tick()
    assert run.driver._portfolio.state["status"] == "COMPLETE"
    assert len(run.commands) == 10
    await run.start()
    for _ in range(3):
        await run.tick()
    assert len(run.commands) == 10


async def test_off_schedule_preview_becomes_executable_when_rebalance_is_due(monkeypatch):
    monkeypatch.setattr(PortfolioStrategy, "portfolio_rebalance_due", lambda self, now: False)
    run = Run()
    await run.start()
    await run.tick()
    preview = run.driver._default_strategy.portfolio_snapshot
    assert not run.commands
    monkeypatch.setattr(PortfolioStrategy, "portfolio_rebalance_due", lambda self, now: True)
    for _ in range(20):
        await run.tick()
    assert run.driver._portfolio.state["status"] == "COMPLETE"
    assert run.driver._portfolio.state["target_id"] == preview.identity
    assert len(run.commands) == 10


@pytest.mark.parametrize("protection", ["stop", "profit"])
async def test_completed_cycle_keeps_protection_without_refilling_after_restart(
    monkeypatch, protection
):
    from ohlryn.models.trade import TakeProfitRequest

    run = Run()
    await run.start()
    for _ in range(20):
        await run.tick()
    target_id = run.driver._portfolio.state["target_id"]
    assert len(run.commands) == 10

    async def protect(self, **kwargs):
        if kwargs["trade"].pair != PAIRS[0]:
            return None
        return 101.0 if protection == "stop" else TakeProfitRequest(price=99.0)

    monkeypatch.setattr(
        PortfolioStrategy,
        "custom_stop_loss" if protection == "stop" else "custom_take_profit",
        protect,
    )
    monkeypatch.setattr(PortfolioStrategy, "portfolio_rebalance_due", lambda self, now: False)
    await run.tick()
    assert run.commands[-1].tag == ("stop_loss" if protection == "stop" else "take_profit")
    assert run.ledger.position(PAIRS[0], "portfolio") is None
    await run.start()
    for _ in range(20):
        await run.tick()
    assert len(run.commands) == 11
    assert run.driver._portfolio.state["target_id"] == target_id


async def test_restart_target_validation_failure_does_not_disable_protection(monkeypatch):
    run = Run()
    await run.start()
    for _ in range(20):
        await run.tick()
    original = PortfolioStrategy.portfolio_request
    monkeypatch.setattr(
        PortfolioStrategy,
        "portfolio_request",
        lambda self, *args: replace(original(self, *args), data_fingerprint="corrected"),
    )

    async def stop(self, **kwargs):
        return 101.0 if kwargs["trade"].pair == PAIRS[0] else None

    monkeypatch.setattr(PortfolioStrategy, "custom_stop_loss", stop)
    await run.start()
    await run.tick()
    assert run.commands[-1].tag == "stop_loss"
    assert run.ledger.position(PAIRS[0], "portfolio") is None
    assert len(run.commands) == 11


async def test_universe_analysis_failure_keeps_owned_position_protection(monkeypatch):
    run = Run()
    await run.start()
    for _ in range(20):
        await run.tick()

    async def broken(*args):
        raise RuntimeError("candle refresh failed")

    async def stop(self, **kwargs):
        return 101.0 if kwargs["trade"].pair == PAIRS[0] else None

    monkeypatch.setattr(run.driver, "_prepare_analysis", broken)
    monkeypatch.setattr(PortfolioStrategy, "custom_stop_loss", stop)
    await run.tick()
    assert run.commands[-1].tag == "stop_loss"
    assert run.ledger.position(PAIRS[0], "portfolio") is None


@pytest.mark.parametrize("available, expected", [(1600, 1600), (1200, 1200)])
async def test_partial_investment_scales_requested_investment_not_cash(available, expected):
    from ohlryn.application.live.portfolio import PortfolioRebalancer
    from ohlryn.strategy.portfolio import PortfolioTarget

    run = Run()
    run.venue.margin_ceiling = available
    request = PortfolioRequest(run.now - timedelta(hours=1), "partial", "data", run.now, 1, 1, 0)
    target = PortfolioTarget(
        "portfolio",
        request,
        (
            PortfolioWeight(PAIRS[0], PositionSide.LONG, 0.6),
            PortfolioWeight(PAIRS[1], PositionSide.SHORT, 0.2),
        ),
        cash_weight=0.2,
    )
    handler = PortfolioRebalancer("portfolio", 1, lambda pair: 1)
    await handler.tick(run.context(), target)
    assert sum(handler.state["amounts"].values()) * 100 == pytest.approx(expected)
    assert handler.state["amounts"][PAIRS[0]] / handler.state["amounts"][PAIRS[1]] == pytest.approx(
        3
    )


async def test_cash_only_closes_when_free_margin_is_zero():
    from ohlryn.application.live.portfolio import PortfolioRebalancer
    from ohlryn.strategy.portfolio import PortfolioTarget

    run = Run()
    await run.seed(PAIRS[0], 2)
    run.venue.margin_ceiling = 0
    target = PortfolioTarget(
        "portfolio",
        PortfolioRequest(run.now - timedelta(hours=1), "cash", "data", run.now, 0, 0, 0),
        (),
        cash_weight=1,
    )
    handler = PortfolioRebalancer("portfolio", 1, lambda pair: 1)
    commands = await handler.tick(run.context(), target)
    assert len(commands) == 1 and commands[0].intent.amount == 2
    await run.coordinator.submit(commands[0].intent)
    for _ in range(4):
        run.now += timedelta(seconds=5)
        await handler.tick(run.context(), target)
    assert handler.state["status"] == "COMPLETE"
    restarted = PortfolioRebalancer("portfolio", 1, lambda pair: 1)
    assert await restarted.tick(run.context(), target) == ()


def _count_strategy_frames(monkeypatch):
    import ohlryn.strategy.data as data

    built = []
    original = data.to_strategy_frame

    def counting(frame):
        built.append(frame.instrument_id)
        return original(frame)

    monkeypatch.setattr(data, "to_strategy_frame", counting)
    return built


async def test_steady_ticks_do_not_rebuild_frames_until_a_candle_closes(monkeypatch):
    # the ranking example ticks every 5s over a 527-instrument universe of daily candles.
    # Each tick used to turn every held candle list into a new DataFrame only
    # to read its last timestamp and find the analysis already current: about
    # a second of CPU per tick for a frame thrown straight away.
    run = Run()
    await run.start()
    await run.tick()
    built = _count_strategy_frames(monkeypatch)
    for _ in range(5):
        await run.tick()
    assert built == []
    run.now += timedelta(hours=1)
    await run.tick()
    assert sorted(set(built)) == sorted(run.driver._instrument_ids)
    built.clear()
    await run.tick()
    assert built == []


async def test_a_universe_whose_candles_stopped_is_still_refused_without_a_new_frame(monkeypatch):
    # The skipped frame used to be where staleness was read. An instrument the
    # venue stopped publishing leaves its last analysis current forever; that
    # is exactly the case the skip would otherwise wave through.
    run = Run()
    await run.start()
    await run.tick()
    # The fixture's last candle closes here; after it the venue publishes none.
    run.now += timedelta(hours=1)
    await run.tick()
    reasons = []
    original = run.driver._portfolio.incomplete

    async def record(context, reason, *args, **kwargs):
        reasons.append(reason)
        return await original(context, reason, *args, **kwargs)

    monkeypatch.setattr(run.driver._portfolio, "incomplete", record)
    built = _count_strategy_frames(monkeypatch)
    run.now += timedelta(hours=3)
    await run.tick()
    assert reasons == ["universe analysis incomplete"]
    assert built == []


async def test_a_portfolio_checkpoint_saved_with_the_old_version_key_restores():
    # Checkpoints on running bots were saved with "version": 1. The key is
    # gone from new saves; the ones already stored must restore as they are.
    run = Run()
    await run.start()
    for _ in range(20):
        await run.tick()
    rebalancer = run.driver._portfolio
    stored = await run.store.get_kv(rebalancer._key)
    assert stored is not None and "version" not in stored
    await run.store.set_kv(rebalancer._key, {**stored, "version": 1})
    rebalancer._loaded = False
    await rebalancer.restore(run.context())
    assert rebalancer.state == stored


@pytest.mark.parametrize("reflected", [False, True])
async def test_other_strategy_ack_reservations_are_never_portfolio_capital(reflected):
    from ohlryn.live import OrderIntent, StrategyRisk
    from ohlryn.models.trade import OrderType

    class AccountReservations(PortfolioVenue):
        async def get_balance(self, **kwargs):
            balance = (await super().get_balance())["USDT"]
            reserved = sum(o.orig_qty * 100 for o in self.orders.values()) if reflected else 0
            return {
                "USDT": replace(balance, free=balance.free - reserved, used=balance.used + reserved)
            }

    run = Run(AccountReservations(defer_fills=True))
    await run.coordinator.submit(
        OrderIntent(
            client_order_id="other-pending",
            symbol="OTHER/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            amount=10,
            strategy_id="other",
            logical_risk=StrategyRisk.INCREASE,
            sizing_leverage=1,
        )
    )
    await run.start()
    await run.tick()
    await run.tick()
    assert len(run.commands) == 10
    assert sum(o.amount * 100 for o in run.commands) <= 1000


async def test_halt_cancels_accepted_entries_and_never_resumes():
    from ohlryn.live import OrderStatus
    from ohlryn.strategy.portfolio import PortfolioTarget

    run = Run(PortfolioVenue(defer_fills=True))
    await run.start()
    await run.tick()
    await run.tick()
    assert len(run.venue.orders) == 10
    target = PortfolioTarget.parse(run.driver._portfolio.state["target"])
    await run.driver._portfolio.halt(run.context(), target, "protective stop interrupted target")
    await run.tick()
    assert all(o.status is OrderStatus.CANCELED for o in run.venue.orders.values())
    await run.start()
    for _ in range(15):
        await run.tick()
    assert len(run.venue.orders) == 10
    assert run.driver._portfolio.state["halted"]


async def test_ambiguous_third_submission_keeps_identity_and_holds_unsent_after_restart():
    from ohlryn.live.errors import AmbiguousOrderSubmission

    class Uncertain(PortfolioVenue):
        async def create_order(self, *args, **kwargs):
            response = await super().create_order(*args, **kwargs)
            if len(self.orders) == 3:
                raise AmbiguousOrderSubmission(
                    "fixture", "timeout", "reply lost after venue accepted"
                )
            return response

    run = Run(Uncertain(defer_fills=True))
    await run.start()
    await run.tick()
    with pytest.raises(AmbiguousOrderSubmission):
        await run.tick()
    ids = set(run.venue.orders)
    await run.start()
    for _ in range(15):
        await run.tick()
    assert len(run.commands) == 3
    assert set(run.venue.orders) == ids
    assert run.driver._portfolio.state["status"] == "INCOMPLETE"


@pytest.mark.parametrize("explicit_current_margin", [False, True])
async def test_price_gain_cannot_be_mistaken_for_a_reflected_ack_reservation(
    explicit_current_margin,
):
    from ohlryn.live import OrderIntent, StrategyRisk
    from ohlryn.models.trade import OrderType

    class MarkedAccount(PortfolioVenue):
        async def get_balance(self, **kwargs):
            return {"USDT": AccountBalance(4000, 4000, 2000, 2000, 0)}

    venue = MarkedAccount(defer_fills=True)
    venue.price_override = 200
    run = Run(venue)
    venue._apply_fill("OTHER/USDT:USDT", OrderSide.BUY, 10, 100)
    position = venue.positions["OTHER/USDT:USDT"]
    venue.positions[position.symbol] = replace(
        position, mark_price=200, releasable_margin=2000 if explicit_current_margin else None
    )
    await run.ledger.apply_fill(
        pair=position.symbol,
        strategy_id="other",
        side=OrderSide.BUY,
        quantity=10,
        price=100,
        at=run.now,
        order_id="other-seed",
        client_order_id="other-seed",
    )
    await run.coordinator.submit(
        OrderIntent(
            client_order_id="other-ack",
            symbol=position.symbol,
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            amount=5,
            strategy_id="other",
            logical_risk=StrategyRisk.INCREASE,
            sizing_leverage=1,
        )
    )
    await run.start()
    await run.tick()
    await run.tick()
    assert len(run.commands) == 10
    assert sum(o.amount * 200 for o in run.commands) <= 1000


async def test_unknown_current_position_margin_does_not_double_charge_new_ack_reservations():
    class ReflectedWithExistingHoldings(PortfolioVenue):
        async def get_balance(self, **kwargs):
            reserved = sum(o.orig_qty * 100 for o in self.orders.values())
            return {"USDT": AccountBalance(2000, 2000, 1000 - reserved, 1000 + reserved, 0)}

    run = Run(ReflectedWithExistingHoldings(defer_fills=True))
    run.venue._apply_fill("OTHER/USDT:USDT", OrderSide.BUY, 10, 100)
    await run.ledger.apply_fill(
        pair="OTHER/USDT:USDT",
        strategy_id="other",
        side=OrderSide.BUY,
        quantity=10,
        price=100,
        at=run.now,
        order_id="other-seed",
        client_order_id="other-seed",
    )
    await run.start()
    await run.tick()
    await run.tick()
    assert len(run.commands) == 10
    assert sum(o.amount * 100 for o in run.commands) <= 1000


async def test_unknown_margin_mixed_ack_and_fill_preserves_confirmed_reservation_credit():
    from ohlryn.live import OrderStatus

    class Mixed(PortfolioVenue):
        async def get_balance(self, **kwargs):
            held = sum(p.position_amount * 100 for p in self.positions.values())
            reserved = sum(
                o.orig_qty * 100 for o in self.orders.values() if o.status is not OrderStatus.FILLED
            )
            return {"USDT": AccountBalance(2000, 2000, 2000 - held - reserved, held + reserved, 0)}

        async def create_order(self, *args, **kwargs):
            self._defer_fills = len(self.orders) != 1
            return await super().create_order(*args, **kwargs)

    run = Run(Mixed(defer_fills=True))
    run.venue._apply_fill("OTHER/USDT:USDT", OrderSide.BUY, 10, 100)
    await run.ledger.apply_fill(
        pair="OTHER/USDT:USDT",
        strategy_id="other",
        side=OrderSide.BUY,
        quantity=10,
        price=100,
        at=run.now,
        order_id="other-seed",
        client_order_id="other-seed",
    )
    await run.start()
    await run.tick()
    await run.tick()
    assert len(run.commands) == 10
    assert len(run.venue.orders) == 10
    assert sum(o.amount * 100 for o in run.commands) <= 1000
    assert run.driver._portfolio.state["status"] == "RUNNING"


async def test_other_owner_reflection_cannot_be_carried_as_own_ack_credit(monkeypatch):
    from dataclasses import replace

    from ohlryn.live import OrderIntent, OrderStatus, StrategyRisk
    from ohlryn.models.trade import OrderType

    class OtherOnlyReflected(PortfolioVenue):
        async def get_balance(self, **kwargs):
            held = sum(p.position_amount * 100 for p in self.positions.values())
            reserved = sum(
                o.orig_qty * 100
                for key, o in self.orders.items()
                if key == "other-ack" and o.status is not OrderStatus.FILLED
            )
            return {"USDT": AccountBalance(2000, 2000, 2000 - held - reserved, held + reserved, 0)}

        async def get_current_price(self, symbol):
            return 100.0 if symbol == "OTHER/USDT:USDT" else self.price_override

    run = Run(OtherOnlyReflected(defer_fills=True))
    await run.coordinator.submit(
        OrderIntent(
            client_order_id="other-ack",
            symbol="OTHER/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            amount=10,
            strategy_id="other",
            logical_risk=StrategyRisk.INCREASE,
            sizing_leverage=1,
        )
    )
    await run.start()
    await run.tick()
    prepare = run.driver.prepare_portfolio_order
    changed = False

    async def before_third(context, command):
        nonlocal changed
        if len(run.commands) == 2 and not changed:
            changed = True
            order = run.venue.orders["other-ack"]
            run.venue._apply_fill(order.symbol, order.side, 10, 100)
            filled = replace(
                order, exec_qty=10, exec_quote=1000, avg_price=100, status=OrderStatus.FILLED
            )
            run.venue.orders["other-ack"] = filled
            await run.coordinator.on_exchange_update(filled)
            run.venue.price_override = 110
        return await prepare(context, command)

    monkeypatch.setattr(run.driver, "prepare_portfolio_order", before_third)
    await run.tick()
    assert len(run.commands) == 2
    assert run.driver._portfolio.state["status"] == "INCOMPLETE"
    assert not any(run.driver._portfolio.state.get("reservation_reflected", {}).values())


async def test_same_symbol_reversal_waits_for_terminal_close_and_ledger_projection():
    from dataclasses import replace

    from ohlryn.live import OrderStatus, StrategyRisk

    run = Run(PortfolioVenue(defer_fills=True))
    pair = PAIRS[6]  # target SHORT; start with a LONG of the same symbol
    await run.seed(pair, 2)
    await run.start()
    await run.tick()
    assert len(run.commands) == 1
    close = run.commands[0]
    assert close.symbol == pair and close.logical_risk is StrategyRisk.DECREASE
    await run.start()
    await run.tick()
    assert len(run.commands) == 1
    order = run.venue.orders[close.client_order_id]
    run.venue._apply_fill(pair, close.side, close.amount, 100)
    filled = replace(
        order,
        status=OrderStatus.FILLED,
        exec_qty=close.amount,
        exec_quote=close.amount * 100,
        avg_price=100,
    )
    run.venue.orders[close.client_order_id] = filled
    await run.coordinator.on_exchange_update(filled)
    run.venue._defer_fills = False
    for _ in range(3):
        await run.tick()
    assert run.driver._portfolio.state["status"] == "COMPLETE"
    assert run.ledger.position(pair, "portfolio").side is PositionSide.SHORT
    reverse = next(o for o in run.commands[1:] if o.symbol == pair)
    assert reverse.side is OrderSide.SELL and reverse.logical_risk is StrategyRisk.INCREASE
    assert reverse.client_order_id != close.client_order_id


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("ack_only", [False, True])
async def test_halted_target_does_not_block_the_next_cycle(restart, ack_only):
    from ohlryn.application.live.portfolio import PortfolioRebalancer
    from ohlryn.strategy.portfolio import PortfolioTarget

    run = Run(PortfolioVenue(defer_fills=ack_only))
    await run.start()
    for _ in range(3):
        await run.tick()
    previous = PortfolioTarget.parse(run.driver._portfolio.state["target"])
    await run.driver._portfolio.halt(run.context(), previous, "protective stop interrupted target")
    await run.tick()
    assert run.driver._portfolio.state["halted"]
    rebalancer = (
        PortfolioRebalancer("portfolio", 0.95, lambda pair: 1) if restart else run.driver._portfolio
    )
    run.now += timedelta(days=14)
    run.clock.set(run.now)
    run.venue.now = run.now
    await run.coordinator.tick(run.now)  # independent confirmation of requested cancellations
    assert await rebalancer.tick(run.context(), previous) == ()
    future = replace(
        previous,
        request=replace(
            previous.request,
            signal_at=previous.request.signal_at + timedelta(days=14),
            data_through=previous.request.data_through + timedelta(days=14),
            data_fingerprint="next-cycle",
        ),
        weights=tuple(
            replace(
                w, side=PositionSide.SHORT if w.side is PositionSide.LONG else PositionSide.LONG
            )
            for w in previous.weights
        ),
    )
    commands = await rebalancer.tick(run.context(), future, allow_start=True)
    assert rebalancer.state["target_id"] == future.identity
    if not commands:
        commands = await rebalancer.tick(run.context(), future, allow_start=True)
    assert len(commands) == 10
    assert not rebalancer.state.get("halted")


class LongPortfolio(PortfolioStrategy):
    """Two long slots, the shape a cash account can hold."""

    can_short = False

    def portfolio_request(self, current_time, instrument_ids):
        return replace(
            super().portfolio_request(current_time, instrument_ids), long_count=2, short_count=0
        )

    async def portfolio_weights(self, request, instrument_ids):
        return tuple(PortfolioWeight(p, PositionSide.LONG, 0.5) for p in PAIRS[:2])


class LimitOnlyVenue(PortfolioVenue):
    """A venue that takes priced orders only, in whole shares, filling each as its script says."""

    MARKET_ORDERS_SUPPORTED = False

    def __init__(self, *fills):
        super().__init__(defer_fills=True)
        # The share of each order, in the order they are sent, that fills on
        # arrival. Every order past the script fills whole.
        self.fills = list(fills)

    def get_price_precision(self, symbol):
        return 2

    def get_min_order_quantity(self, symbol):
        return 1.0

    def round_amount_down(self, symbol, amount):
        return str(math.floor(amount))

    async def create_order(self, symbol, side, order_type, amount, client_order_id=None, **kw):
        from ohlryn.live import OrderStatus, UnsupportedOperation

        if order_type.upper() != "LIMIT":
            raise UnsupportedOperation("this venue takes limit orders only")
        order = await super().create_order(symbol, side, order_type, amount, client_order_id, **kw)
        share = self.fills.pop(0) if self.fills else 1.0
        if share:
            filled = math.floor(amount * share)
            order = replace(
                order,
                status=OrderStatus.FILLED if share == 1 else OrderStatus.PARTIALLY_FILLED,
                avg_price=order.price,
                exec_qty=filled,
                exec_quote=filled * order.price,
            )
            self.orders[order.client_order_id] = order
            self._apply_fill(symbol, OrderSide(side), filled, order.price)
        return order

    async def cancel_order(self, symbol, order_id=None, client_order_id=None):
        from ohlryn.live import OrderStatus

        for key, order in list(self.orders.items()):
            names = (order.order_id, order.client_order_id)
            if (order_id in names or client_order_id in names) and order.status in (
                OrderStatus.PENDING,
                OrderStatus.PARTIALLY_FILLED,
            ):
                self.orders[key] = replace(order, status=OrderStatus.CANCELED, updated_at=self.now)
        return {}


class LadderPortfolio(LongPortfolio):
    """The two long slots, sent on the default ladder."""

    execution = LimitLadder()


async def test_a_schedule_that_would_move_the_execution_is_refused_at_start():
    from ohlryn.application.live.errors import LiveConfigError
    from ohlryn.strategy import MarketOrders

    class Scheduled(LongPortfolio):
        limit_ladder = False
        param_schedule = [
            {
                "start": candles().index[0].isoformat(),
                "end": candles().index[-1].isoformat(),
                "params": {"limit_ladder": True},
            }
        ]

        @property
        def execution(self):
            return LimitLadder() if self.limit_ladder else MarketOrders()

    run = Run(LimitOnlyVenue(), strategy_type=Scheduled)
    with pytest.raises(LiveConfigError, match="schedule window 0 changes the portfolio execution"):
        await run.start()


def limit_run(venue):
    return Run(venue, strategy_type=LadderPortfolio)


async def withdraw_at_deadline(run, *, price=None):
    """Let every resting quote reach its deadline and the venue confirm it withdrawn."""

    if price is not None:
        run.venue.price_override = price
    for _ in range(3):
        run.now += timedelta(seconds=61)
        run.clock.set(run.now)
        run.venue.now = run.now
        await run.coordinator.tick(run.now)
    assert not run.coordinator.pending_orders()


async def ticks_until_orders(run, count, *, limit=10):
    """Tick until ``count`` more orders have gone out, and return them."""

    before = len(run.commands)
    for _ in range(limit):
        await run.tick()
        if len(run.commands) - before >= count:
            break
    return run.commands[before:]


async def test_a_limit_only_venue_is_quoted_through_the_price_and_sized_at_the_limit():
    from ohlryn.models.trade import OrderType
    from ohlryn.strategy.quantity import slot_quantity

    run = limit_run(LimitOnlyVenue())
    # A slot of 1002: ten shares at the first step's limit, nine at the ceiling's.
    run.venue.equity = run.venue.margin_ceiling = 2004 / 0.95
    await run.seed("OLD/USDT:USDT", 2)
    await run.start()
    for _ in range(10):
        await run.tick()

    assert run.driver._portfolio.state["status"] == "COMPLETE"
    # The close is sold first, below the price; the opens are bought above it,
    # each at the first step.
    assert [(c.symbol, c.side, c.order_type, c.price) for c in run.commands] == [
        ("OLD/USDT:USDT", OrderSide.SELL, OrderType.LIMIT, 99.9),
        (PAIRS[0], OrderSide.BUY, OrderType.LIMIT, 100.1),
        (PAIRS[1], OrderSide.BUY, OrderType.LIMIT, 100.1),
    ]
    assert {c.timeout for c in run.commands} == {timedelta(seconds=60)}
    # Sized at the ceiling's limit, which a later quote may be asked for, not
    # at the price or at the first step.
    assert slot_quantity(2004, 0.5, 1, 100.5) < 10 <= slot_quantity(2004, 0.5, 1, 100.1)
    assert [c.amount for c in run.commands] == [2, 9, 9]


async def test_a_venue_taking_market_orders_is_still_sent_them():
    from ohlryn.models.trade import OrderType

    run = Run(strategy_type=LongPortfolio)
    await run.start()
    for _ in range(10):
        await run.tick()

    assert run.driver._portfolio.state["status"] == "COMPLETE"
    assert {(c.order_type, c.price, c.timeout, c.reference_price) for c in run.commands} == {
        (OrderType.MARKET, None, None, 100)
    }


async def test_an_unfilled_quote_is_withdrawn_and_quoted_again_from_the_new_price():
    run = limit_run(LimitOnlyVenue(0, 0))
    await run.start()
    first = await ticks_until_orders(run, 2)
    assert [c.price for c in first] == [100.1, 100.1]

    await withdraw_at_deadline(run, price=101)
    second = await ticks_until_orders(run, 2)

    # From the price then, one step wider.
    assert [(c.symbol, c.price, c.amount) for c in second] == [
        (c.symbol, 101.3, c.amount) for c in first
    ]
    assert {c.client_order_id for c in second}.isdisjoint(c.client_order_id for c in first)
    for _ in range(5):
        await run.tick()
    state = run.driver._portfolio.state
    assert state["status"] == "COMPLETE"
    assert [e["quote"] for e in state["orders"]] == [1, 1, 2, 2]
    # A withdrawn quote is not a failure of the rebalance.
    assert state["progress"]["failed"] == 0


async def test_a_part_filled_quote_is_quoted_again_for_what_it_did_not_fill():
    run = limit_run(LimitOnlyVenue(0.5))
    await run.start()
    first = await ticks_until_orders(run, 2)
    target = first[0].amount

    await withdraw_at_deadline(run, price=101)
    second = await ticks_until_orders(run, 1)

    assert [(c.symbol, c.side, c.price) for c in second] == [(PAIRS[0], OrderSide.BUY, 101.3)]
    assert second[0].amount == target - math.floor(target / 2)
    for _ in range(5):
        await run.tick()
    assert run.driver._portfolio.state["status"] == "COMPLETE"
    assert run.ledger.position(PAIRS[0], "portfolio").current_amount == pytest.approx(target)


async def test_around_the_clock_a_ceiling_quote_unfilled_is_quoted_again_from_the_next_utc_date():
    from datetime import UTC, datetime, time

    # The calendar a perpetual runs on (`always_open`, the driver's default)
    # has no close: each UTC date is a session. The ladder does not read the
    # venue's declaration -- only composition does, which is where a venue
    # taking market orders opts in -- so a scripted limit venue climbs it here,
    # and one unfilled at the ceiling waits for the next date rather than chasing.
    run = limit_run(LimitOnlyVenue(*[0] * 6))
    await run.start()
    prices = await quote_rounds(run, 3)

    assert prices == [[100.1, 100.1], [100.3, 100.3], [100.5, 100.5]]
    today = run.now.date()
    state = run.driver._portfolio.state
    assert state["status"] == "INCOMPLETE"
    assert not state.get("halted")
    assert state["reason"].startswith(
        f"limit orders unfilled at the 50 bps ceiling in the {today.isoformat()} session: "
    )
    assert state["retry_at"] == (
        datetime.combine(today + timedelta(days=1), time(0), tzinfo=UTC).isoformat()
    )
    # Quoted again from the first step there, as any session's carry is (see
    # the carry test below, whose sessions are turned by hand).
    assert len(run.commands) == 6


class Sessions:
    """The strategy's sessions, turned by hand: the one the run is in, its close, the next open."""

    def __init__(self, now):
        self.key = "S1"
        self.closes_at = None
        self.next_opens_at = now + timedelta(minutes=30)

    def __call__(self, calendar, at):
        from ohlryn.calendar import OrderSession

        return OrderSession(self.key, self.closes_at, self.next_opens_at)

    def open_next(self, run):
        self.key = f"S{int(self.key[1:]) + 1}"
        run.now = self.next_opens_at
        run.clock.set(run.now)
        run.venue.now = run.now
        self.next_opens_at = run.now + timedelta(minutes=30)


@pytest.fixture
def sessions(monkeypatch):
    clock = Sessions(candles().index[-1].to_pydatetime())
    monkeypatch.setattr("ohlryn.application.live.driver.order_session", clock)
    return clock


def outside_the_start_window(monkeypatch):
    monkeypatch.setattr(LongPortfolio, "portfolio_rebalance_due", lambda self, now: False)


async def quote_rounds(run, rounds):
    """Let ``rounds`` rounds of both slots' quotes go out and be withdrawn unfilled."""

    prices = []
    for _ in range(rounds):
        quotes = await ticks_until_orders(run, 2)
        prices.append([c.price for c in quotes])
        await withdraw_at_deadline(run)
    for _ in range(5):
        await run.tick()
    return prices


@pytest.mark.parametrize("restart", [False, True])
async def test_quotes_widen_to_the_ceiling_and_one_unfilled_there_carries_to_the_next_session(
    sessions, restart
):
    run = limit_run(LimitOnlyVenue(*[0] * 6))
    await run.start()
    prices = []
    for round_ in range(3):
        quotes = await ticks_until_orders(run, 2)
        prices.append([c.price for c in quotes])
        await withdraw_at_deadline(run)
        if restart and round_ == 0:
            # The ladder is counted off the checkpoint, so it resumes where it was.
            await run.start()
    for _ in range(5):
        await run.tick()

    assert prices == [[100.1, 100.1], [100.3, 100.3], [100.5, 100.5]]
    state = run.driver._portfolio.state
    assert state["status"] == "INCOMPLETE"
    assert not state.get("halted")
    assert state["reason"] == (
        "limit orders unfilled at the 50 bps ceiling in the S1 session: "
        f"{PAIRS[0]} BUY 9 @ 100.5, {PAIRS[1]} BUY 9 @ 100.5; "
        "quoted again from 10 bps at the next session"
    )
    assert state["retry_at"] == sessions.next_opens_at.isoformat()
    # Not chased past the ceiling for the rest of the session.
    assert len(run.commands) == 6
    assert state["progress"]["failed"] == 0

    sessions.open_next(run)
    reopened = await ticks_until_orders(run, 2)
    for _ in range(5):
        await run.tick()

    # The same target, from the first step again.
    assert [(c.symbol, c.price, c.amount) for c in reopened] == [
        (PAIRS[0], 100.1, 9),
        (PAIRS[1], 100.1, 9),
    ]
    state = run.driver._portfolio.state
    assert state["status"] == "COMPLETE"
    assert "carried" not in state
    assert [run.ledger.position(pair, "portfolio").current_amount for pair in PAIRS[:2]] == [9, 9]


@pytest.mark.parametrize(
    ("left", "price", "rests"),
    [
        # A quote that would still be resting at the close goes at the ceiling,
        # and rests only until the close.
        (timedelta(seconds=40), 100.5, None),
        # One that ends before it is quoted at the first step for its full time.
        (timedelta(hours=2), 100.1, timedelta(seconds=60)),
    ],
)
async def test_a_quote_that_would_rest_past_the_close_goes_at_the_ceiling_until_the_close(
    sessions, left, price, rests
):
    run = limit_run(LimitOnlyVenue(0, 0))
    sessions.closes_at = run.now + left
    await run.start()
    quotes = await ticks_until_orders(run, 2)

    assert [c.price for c in quotes] == [price, price]
    until_close = timedelta(seconds=math.floor((sessions.closes_at - run.now).total_seconds()))
    assert {c.timeout for c in quotes} == {rests or until_close}


async def test_a_ceiling_quote_withdrawn_at_the_close_and_seen_at_the_next_open_starts_its_ladder(
    sessions,
):
    run = limit_run(LimitOnlyVenue(0, 0))
    sessions.closes_at = run.now + timedelta(seconds=40)
    await run.start()
    assert [c.price for c in await ticks_until_orders(run, 2)] == [100.5, 100.5]
    # Withdrawn at the close, while no decision is asked for: the session is shut.
    for _ in range(3):
        run.now += timedelta(seconds=30)
        run.clock.set(run.now)
        run.venue.now = run.now
        await run.coordinator.tick(run.now)
    assert not run.coordinator.pending_orders()

    sessions.closes_at = None
    sessions.open_next(run)
    reopened = await ticks_until_orders(run, 2)

    # The new session quotes from the first step rather than ending at once.
    assert [c.price for c in reopened] == [100.1, 100.1]
    assert "carried" not in run.driver._portfolio.state


async def test_a_target_carried_past_its_start_window_stops_and_waits_for_the_operator(
    sessions, monkeypatch
):
    # The first quote of the first slot fills four of its nine. The rest of it
    # waits for the increase phase, behind the open of the second slot.
    run = limit_run(LimitOnlyVenue(0.5, 0, 0, 0))
    await run.start()
    await quote_rounds(run, 3)
    assert run.driver._portfolio.state["carried"]["orders"] == [f"{PAIRS[1]} BUY 9 @ 100.5"]

    outside_the_start_window(monkeypatch)
    sessions.open_next(run)
    for _ in range(5):
        await run.tick()

    state = run.driver._portfolio.state
    assert state["halted"]
    assert state["reason"] == (
        f"start window ended with the target unfinished ({PAIRS[0]}, {PAIRS[1]}); "
        "enter by hand and adopt it to the strategy, or resume the rebalance"
    )
    # Nothing more is sent, in this session or the next.
    sessions.open_next(run)
    for _ in range(5):
        await run.tick()
    assert len(run.commands) == 4
    assert run.ledger.position(PAIRS[0], "portfolio").current_amount == 4


async def test_a_target_completed_by_a_fill_booked_after_the_close_completes_in_the_next_session(
    sessions, monkeypatch
):
    """Nothing is left of it, so the end of its window does not stop it."""

    run = limit_run(LimitOnlyVenue(1, 1))
    await run.start()
    await ticks_until_orders(run, 2)
    assert run.driver._portfolio.state["status"] == "RUNNING"

    outside_the_start_window(monkeypatch)
    sessions.open_next(run)
    for _ in range(5):
        await run.tick()

    state = run.driver._portfolio.state
    assert state["status"] == "COMPLETE"
    assert not state.get("halted")


async def test_a_window_that_closes_inside_the_session_a_cycle_started_in_does_not_stop_it(
    sessions, monkeypatch
):
    """A window as short as one candle: the cycle it started climbs its ladder all the same."""

    opened = candles().index[-1].to_pydatetime()
    monkeypatch.setattr(
        LongPortfolio,
        "portfolio_rebalance_due",
        lambda self, now: now < opened + timedelta(minutes=2),
    )
    run = limit_run(LimitOnlyVenue(*[0] * 6))
    await run.start()
    prices = await quote_rounds(run, 3)

    assert prices == [[100.1, 100.1], [100.3, 100.3], [100.5, 100.5]]


async def test_a_fill_at_the_close_not_yet_seen_at_the_next_open_is_waited_for_not_stopped(
    sessions, monkeypatch
):
    """The venue filled both quotes at the close; the run hears of it only after it reopens."""

    from ohlryn.live import OrderStatus

    run = limit_run(LimitOnlyVenue(0, 0))
    await run.start()
    await ticks_until_orders(run, 2)
    for key, order in list(run.venue.orders.items()):
        run.venue.orders[key] = replace(
            order,
            status=OrderStatus.FILLED,
            exec_qty=order.orig_qty,
            avg_price=order.price,
            exec_quote=order.orig_qty * order.price,
        )
        run.venue._apply_fill(order.symbol, OrderSide(order.side), order.orig_qty, order.price)

    outside_the_start_window(monkeypatch)
    sessions.open_next(run)
    await run.tick()
    assert not run.driver._portfolio.state.get("halted")
    for _ in range(3):
        await run.coordinator.tick(run.now)
        await run.tick()

    state = run.driver._portfolio.state
    assert state["status"] == "COMPLETE"
    assert not state.get("halted")


async def test_a_fill_still_on_its_way_to_the_ledger_is_waited_for_before_the_window_ends_it(
    sessions, monkeypatch
):
    from ohlryn.application.live.handler import LiveOrderBook

    run = limit_run(LimitOnlyVenue(*[0] * 6))
    await run.start()
    await quote_rounds(run, 3)
    outside_the_start_window(monkeypatch)
    sessions.open_next(run)

    with monkeypatch.context() as booking:
        booking.setattr(LiveOrderBook, "has_pending_fill_projection", lambda self, identity: True)
        await run.tick()
        assert not run.driver._portfolio.state.get("halted")
        # Nor does it start the new session's ladder meanwhile, which would
        # put it past the judgement.
        assert len(run.commands) == 6

    # Booked, and nothing came of it: the target is unfinished, and stops.
    await run.tick()
    assert run.driver._portfolio.state["halted"]


async def test_a_ceiling_quote_unfilled_in_the_last_session_of_its_window_stops_it_there(
    sessions, monkeypatch
):
    """Not announced as carried to a session that would only stop it."""

    monkeypatch.setattr(
        LongPortfolio, "portfolio_rebalance_due", lambda self, now: now < sessions.next_opens_at
    )
    run = limit_run(LimitOnlyVenue(*[0] * 6))
    await run.start()
    await quote_rounds(run, 3)

    state = run.driver._portfolio.state
    assert state["halted"]
    assert "carried" not in state
    assert state["reason"].endswith(
        "; the start window ends with this session; "
        "enter by hand and adopt it to the strategy, or resume the rebalance"
    )


async def test_a_resumed_target_is_carried_past_its_window_until_it_completes(
    sessions, monkeypatch
):
    run = limit_run(LimitOnlyVenue(*[0] * 12))
    await run.start()
    await quote_rounds(run, 3)
    outside_the_start_window(monkeypatch)
    sessions.open_next(run)
    await run.tick()
    assert run.driver._portfolio.state["halted"]

    await run.driver.resume_stopped_portfolio(run.context())
    await quote_rounds(run, 3)
    assert run.driver._portfolio.state["carried"]["session"] == "S2"
    # Its retry is the next opening, which that session's first candle takes up.
    assert run.driver._portfolio.state["retry_at"]
    assert run.driver.portfolio_retry_at() is None

    # The operator asked for it: the next session quotes it again, window or not.
    sessions.open_next(run)
    reopened = await ticks_until_orders(run, 2)
    for _ in range(5):
        await run.tick()
    assert [c.price for c in reopened] == [100.1, 100.1]
    assert run.driver._portfolio.state["status"] == "COMPLETE"


async def test_the_operator_resumes_a_stopped_target_from_what_the_strategy_holds(
    sessions, monkeypatch
):
    run = limit_run(LimitOnlyVenue(0.5, 0, 0, 0))
    await run.start()
    await quote_rounds(run, 3)
    outside_the_start_window(monkeypatch)
    sessions.open_next(run)
    for _ in range(5):
        await run.tick()
    assert run.driver._portfolio.state["halted"]

    # The operator buys the second slot by hand and books it to the strategy.
    run.venue._apply_fill(PAIRS[1], OrderSide.BUY, 9, 100)
    await run.ledger.adopt(
        PAIRS[1], 9, price=100, at=run.now, client_order_id="manual-adopt:op", owner="portfolio"
    )
    resumed = await run.driver.resume_stopped_portfolio(run.context())
    assert resumed["unfinished"] == [PAIRS[0]]
    quotes = await ticks_until_orders(run, 1)
    for _ in range(5):
        await run.tick()

    # Only what the strategy does not hold yet, from the first step; the
    # adopted slot is not bought again.
    assert [(c.symbol, c.amount, c.price) for c in quotes] == [(PAIRS[0], 5, 100.1)]
    assert run.driver._portfolio.state["status"] == "COMPLETE"
    assert [run.ledger.position(pair, "portfolio").current_amount for pair in PAIRS[:2]] == [9, 9]
    assert [run.venue.positions[pair].position_amount for pair in PAIRS[:2]] == [9, 9]


async def test_only_a_stopped_target_is_resumed(sessions, monkeypatch):
    from ohlryn.application.live.portfolio import PortfolioResumeRefused

    async def refusal(run):
        with pytest.raises(PortfolioResumeRefused) as refused:
            await run.driver.resume_stopped_portfolio(run.context())
        return refused.value.code

    run = limit_run(LimitOnlyVenue(0, 0))
    await run.start()
    assert await refusal(run) == "portfolio_not_started"
    await ticks_until_orders(run, 2)
    assert await refusal(run) == "portfolio_not_stopped"

    done = limit_run(LimitOnlyVenue())
    await done.start()
    for _ in range(10):
        await done.tick()
    assert done.driver._portfolio.state["status"] == "COMPLETE"
    assert await refusal(done) == "portfolio_complete"

    # Halted with its orders still out: what they fill is not known yet.
    from ohlryn.strategy.portfolio import PortfolioTarget

    working = limit_run(LimitOnlyVenue(0, 0))
    await working.start()
    await ticks_until_orders(working, 2)
    target = PortfolioTarget.parse(working.driver._portfolio.state["target"])
    await working.driver._portfolio.halt(working.context(), target, "protective stop")
    assert await refusal(working) == "portfolio_orders_pending"


async def test_a_session_ends_only_once_every_order_of_the_phase_has_answered(sessions):
    run = limit_run(LimitOnlyVenue(*[0] * 6))
    await run.start()
    for _ in range(2):
        await ticks_until_orders(run, 2)
        await withdraw_at_deadline(run)
    first, second = await ticks_until_orders(run, 2)

    # The first ceiling quote is withdrawn early; the second is still resting.
    await run.coordinator.cancel(first.client_order_id)
    for _ in range(3):
        await run.coordinator.tick(run.now)
        await run.tick()
    assert "carried" not in run.driver._portfolio.state
    assert [o.client_order_id for o in run.coordinator.pending_orders()] == [second.client_order_id]

    await withdraw_at_deadline(run)
    for _ in range(3):
        await run.tick()
    assert run.driver._portfolio.state["carried"]["orders"] == [
        f"{PAIRS[0]} BUY 9 @ 100.5",
        f"{PAIRS[1]} BUY 9 @ 100.5",
    ]


async def test_a_ceiling_quote_cancelled_by_a_halt_does_not_end_the_resumed_ladder(sessions):
    from ohlryn.strategy.portfolio import PortfolioTarget

    run = limit_run(LimitOnlyVenue(*[0] * 6))
    await run.start()
    for _ in range(2):
        await ticks_until_orders(run, 2)
        await withdraw_at_deadline(run)
    assert [c.price for c in await ticks_until_orders(run, 2)] == [100.5, 100.5]
    rebalancer = run.driver._portfolio
    target = PortfolioTarget.parse(rebalancer.state["target"])
    await rebalancer.halt(run.context(), target, "protective stop interrupted target")
    await run.tick()  # the halt withdraws the resting entries
    await withdraw_at_deadline(run)

    await run.driver.resume_stopped_portfolio(run.context())
    resumed = await ticks_until_orders(run, 2)

    # Withdrawn before the resume, at the ceiling of the ladder the resume
    # replaced: it ends nothing, and the new ladder starts at the first step.
    assert [c.price for c in resumed] == [100.1, 100.1]
    assert "carried" not in rebalancer.state


async def test_a_carried_target_is_resumed_now_from_the_first_step(sessions):
    run = limit_run(LimitOnlyVenue(*[0] * 6))
    await run.start()
    await quote_rounds(run, 3)
    assert run.driver._portfolio.state["carried"]

    await run.driver.resume_stopped_portfolio(run.context())
    quotes = await ticks_until_orders(run, 2)

    # Inside the same session, without waiting for the next one.
    assert [c.price for c in quotes] == [100.1, 100.1]


async def test_a_new_target_replaces_one_carried_to_the_next_session(sessions):
    from ohlryn.strategy.portfolio import PortfolioTarget

    run = limit_run(LimitOnlyVenue(*[0] * 6))
    await run.start()
    await quote_rounds(run, 3)
    rebalancer = run.driver._portfolio
    carried = PortfolioTarget.parse(rebalancer.state["target"])
    following = replace(
        carried,
        request=replace(
            carried.request,
            signal_at=carried.request.signal_at + timedelta(days=30),
            data_through=carried.request.data_through + timedelta(days=30),
            data_fingerprint="next-cycle",
        ),
    )

    commands = await rebalancer.tick(run.context(), following, allow_start=True)
    assert rebalancer.state["target_id"] == following.identity
    if not commands:
        commands = await rebalancer.tick(run.context(), following, allow_start=True)

    assert "carried" not in rebalancer.state
    assert [c.intent.price for c in commands] == [100.1, 100.1]


def skips(run):
    return {
        key: value
        for key, value in run.store.values.items()
        if key.startswith("portfolio.result:portfolio:skipped:")
    }


async def test_a_window_that_passes_without_its_target_is_announced_once(monkeypatch):
    from ohlryn.strategy.portfolio import PortfolioTargetError

    class Unprepared(LongPortfolio):
        async def portfolio_weights(self, request, instrument_ids):
            raise PortfolioTargetError("dividend history missing for P0")

    run = Run(LimitOnlyVenue(), strategy_type=Unprepared)
    await run.start()
    for _ in range(3):
        await run.tick()
    assert skips(run) == {}

    monkeypatch.setattr(Unprepared, "portfolio_rebalance_due", lambda self, now: False)
    for _ in range(3):
        await run.tick()
    await run.start()
    for _ in range(3):
        await run.tick()

    (skipped,) = skips(run).values()
    assert skipped["reason"] == "dividend history missing for P0"
    assert skipped["skipped"] and skipped["status"] == "INCOMPLETE"
    assert run.commands == []


async def test_a_target_prepared_only_after_its_window_was_announced_is_not_announced_again(
    monkeypatch,
):
    from ohlryn.strategy.portfolio import PortfolioTargetError

    class LateData(LongPortfolio):
        ready = False

        async def portfolio_weights(self, request, instrument_ids):
            if not type(self).ready:
                raise PortfolioTargetError("dividend history missing for P0")
            return await super().portfolio_weights(request, instrument_ids)

    run = Run(LimitOnlyVenue(), strategy_type=LateData)
    await run.start()
    for _ in range(3):
        await run.tick()
    monkeypatch.setattr(LateData, "portfolio_rebalance_due", lambda self, now: False)
    await run.tick()
    LateData.ready = True
    for _ in range(3):
        await run.tick()

    (skipped,) = skips(run).values()
    assert skipped["reason"] == "dividend history missing for P0"
    assert run.commands == []


async def test_a_target_first_met_outside_its_window_is_announced_once_across_restarts(
    monkeypatch,
):
    outside_the_start_window(monkeypatch)
    run = limit_run(LimitOnlyVenue())
    await run.start()
    await run.tick()
    announced = run.now
    for _ in range(3):
        await run.tick()
    await run.start()
    for _ in range(3):
        await run.tick()

    (skipped,) = skips(run).values()
    assert skipped["reason"] == "the run was not trading while this target could start"
    # Written when it was first met, not again at every later decision.
    assert skipped["captured_at"] == announced.isoformat()
    assert run.commands == []


async def test_a_window_whose_cycle_started_announces_nothing(monkeypatch):
    run = limit_run(LimitOnlyVenue())
    await run.start()
    for _ in range(10):
        await run.tick()
    assert run.driver._portfolio.state["status"] == "COMPLETE"
    outside_the_start_window(monkeypatch)
    for _ in range(3):
        await run.tick()
    await run.start()
    await run.tick()

    assert skips(run) == {}


async def test_a_portfolio_decided_while_its_session_is_shut_is_asked_again_when_it_opens(
    monkeypatch,
):
    """A daily candle closes at midnight UTC, when no US session is open: its
    decision is held for the open rather than for the next close."""

    from ohlryn.calendar import get_calendar

    run = limit_run(LimitOnlyVenue())
    await run.start()
    # 2026-03-01 is a Sunday. The opening is put before this hourly candle's
    # close, as a daily candle's close is after the next opening.
    run.driver._calendar = get_calendar("nyse_rth")
    opens = run.now + timedelta(minutes=10)
    monkeypatch.setattr("ohlryn.application.live.driver.next_open", lambda calendar, at: opens)
    assert await run.driver.on_candle_close(run.context()) == ()

    assert run.commands == []
    assert run.driver.next_decision_at(run.context(), run.now) == opens


async def test_a_refused_quote_is_not_quoted_again():
    from ohlryn.live.errors import DefinitiveOrderRejection

    class Refusing(LimitOnlyVenue):
        async def create_order(self, *args, **kwargs):
            raise DefinitiveOrderRejection("kis", "APBK0952", "insufficient cash")

    run = limit_run(Refusing())
    await run.start()
    refusals = 0
    # Inside the minute an incomplete rebalance waits before it is tried again.
    for _ in range(10):
        try:
            await run.tick()
        except DefinitiveOrderRejection:
            refusals += 1

    assert refusals == 1

    state = run.driver._portfolio.state
    assert state["status"] == "INCOMPLETE"
    assert state["reason"] == "order rejected"
    assert len(run.commands) == 1
    # The phase stops at the refusal: its other order is held, never sent.
    assert [(e["status"], e.get("requoted"), e["quote"]) for e in state["orders"]] == [
        ("rejected", None, 1),
        ("planned", None, 1),
    ]

    # Once the minute is up the phase is planned again, the refused instrument
    # last. It is let go as a failure, not quoted again: a refusal spends no quote.
    for _ in range(15):
        try:
            await run.tick()
        except DefinitiveOrderRejection:
            refusals += 1
    assert refusals == 2
    assert [
        (e["symbol"], e["status"], e.get("requoted"), e["quote"])
        for e in run.driver._portfolio.state["orders"]
    ] == [
        (PAIRS[0], "rejected", None, 1),
        (PAIRS[1], "planned", None, 1),
        (PAIRS[1], "rejected", None, 1),
        (PAIRS[0], "planned", None, 1),
    ]


_LIMIT_ONLY_CONNECTOR = """
from demo_venue import DemoVenue


class LimitOnlyVenue(DemoVenue):
    MARKET_ORDERS_SUPPORTED = False


def make_connector(**credentials):
    return LimitOnlyVenue(**credentials)
"""


def _portfolio_source(execution=""):
    from test_live_runner import _STRATEGY_BASE

    return (
        _STRATEGY_BASE
        + f"""
from ohlryn.strategy import LimitLadder, MarketOrders


class Strategy(Base):
    portfolio_rebalance_enable = True
    {execution}
"""
    )


@pytest.mark.parametrize(
    ("connector", "execution", "quoted"),
    [
        # A venue that takes market orders -- a perpetual's -- sends what the
        # strategy declares: at market unless it declares a ladder.
        ("demo_venue:make_connector", "", None),
        ("demo_venue:make_connector", "execution = MarketOrders()", None),
        ("demo_venue:make_connector", "execution = LimitLadder()", {}),
        (
            "demo_venue:make_connector",
            "execution = LimitLadder(offset_steps_bps=(5, 15), requote_seconds=30)",
            {"offset_steps_bps": (5.0, 15.0), "requote_seconds": 30},
        ),
        # One that takes none runs the ladder the strategy declares.
        (
            "limit_venue:make_connector",
            "execution = LimitLadder(offset_steps_bps=(20, 40))",
            {"offset_steps_bps": (20.0, 40.0)},
        ),
    ],
)
def test_the_strategy_declares_how_its_portfolio_is_sent(
    tmp_path, demo_credentials, connector, execution, quoted
):
    from test_live_runner import _enabled_config

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.strategy import LimitLadder

    config = _enabled_config(
        tmp_path, connector=connector, strategy_source=_portfolio_source(execution)
    )
    (tmp_path / "enabled-workspace" / "limit_venue.py").write_text(
        _LIMIT_ONLY_CONNECTOR, encoding="utf-8"
    )

    (driver,) = compose_live_run(load_live_run_config(config)).strategies

    expected = None if quoted is None else LimitLadder(**quoted)
    assert driver._portfolio.limit_orders == expected


@pytest.mark.parametrize("execution", ["", "execution = MarketOrders()"])
def test_a_portfolio_sent_at_market_is_refused_where_the_venue_takes_no_market_order(
    tmp_path, demo_credentials, execution
):
    from test_live_runner import _enabled_config

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.errors import LiveConfigError

    config = _enabled_config(
        tmp_path,
        connector="limit_venue:make_connector",
        strategy_source=_portfolio_source(execution),
    )
    (tmp_path / "enabled-workspace" / "limit_venue.py").write_text(
        _LIMIT_ONLY_CONNECTOR, encoding="utf-8"
    )

    # Refused, not quoted for it: nobody chose the price a ladder would trade at.
    with pytest.raises(LiveConfigError, match="'demo' sends its portfolio rebalance at market"):
        compose_live_run(load_live_run_config(config))


@pytest.mark.parametrize("ladder", [True, False])
def test_a_bot_document_chooses_the_execution_a_strategy_computes_from_its_parameters(
    tmp_path, demo_credentials, ladder
):
    from test_live_runner import _enabled_config

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.errors import LiveConfigError
    from ohlryn.strategy import LimitLadder

    computed = """limit_ladder = False

    @property
    def execution(self):
        return LimitLadder() if self.limit_ladder else MarketOrders()"""
    config = _enabled_config(
        tmp_path,
        connector="limit_venue:make_connector",
        strategy_source=_portfolio_source(computed),
        strategy_changes={"strategy_params": {"limit_ladder": ladder}},
    )
    (tmp_path / "enabled-workspace" / "limit_venue.py").write_text(
        _LIMIT_ONLY_CONNECTOR, encoding="utf-8"
    )

    if not ladder:
        # The same class, at market by this document's choice: refused on a venue without it.
        with pytest.raises(LiveConfigError, match="sends its portfolio rebalance at market"):
            compose_live_run(load_live_run_config(config))
        return
    (driver,) = compose_live_run(load_live_run_config(config)).strategies
    assert driver._portfolio.limit_orders == LimitLadder()


def test_a_candle_strategy_on_a_venue_without_market_orders_is_not_held_to_a_ladder(
    tmp_path, demo_credentials
):
    from test_live_runner import _enabled_config

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config

    config = _enabled_config(tmp_path, connector="limit_venue:make_connector")
    (tmp_path / "enabled-workspace" / "limit_venue.py").write_text(
        _LIMIT_ONLY_CONNECTOR, encoding="utf-8"
    )

    (driver,) = compose_live_run(load_live_run_config(config)).strategies

    assert driver.portfolio_execution is None


def test_an_undeclarable_execution_is_refused_at_start(tmp_path, demo_credentials):
    from test_live_runner import _enabled_config

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.errors import LiveConfigError

    config = _enabled_config(tmp_path, strategy_source=_portfolio_source('execution = "limit"'))

    with pytest.raises(LiveConfigError, match="must be MarketOrders\\(\\) or LimitLadder"):
        compose_live_run(load_live_run_config(config))


def test_a_bot_document_still_stating_the_runtime_ladder_says_where_it_went(
    tmp_path, demo_credentials
):
    from test_live_runner import _enabled_config

    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.errors import LiveConfigError

    config = _enabled_config(tmp_path)
    _state_runtime(config, portfolio_limit_orders={})

    with pytest.raises(LiveConfigError, match="execution = LimitLadder"):
        load_live_run_config(config)


def _state_runtime(config, **fields):
    import json

    from ohlryn.config import parse_jsonc

    document = parse_jsonc(config.read_text(encoding="utf-8"))
    document["runtime"] = {**document["runtime"], **fields}
    config.write_text(json.dumps(document), encoding="utf-8")


@pytest.mark.parametrize(
    ("side", "price", "limit"),
    [
        # 101.37 * 1.003 = 101.674..., 101.37 * 0.997 = 101.065...: the tick
        # is never allowed to carry the price past the offset.
        (OrderSide.BUY, 101.37, 101.67),
        (OrderSide.SELL, 101.37, 101.07),
        # 2.50 * 1.003 = 2.5075: rounded inward the offset would vanish and
        # the order rest at the price, so it goes one tick through instead.
        (OrderSide.BUY, 2.5, 2.51),
        (OrderSide.SELL, 2.5, 2.49),
    ],
)
def test_a_quote_is_rounded_to_the_tick_on_the_side_of_the_offset(side, price, limit):
    from types import SimpleNamespace

    from ohlryn.application.live.portfolio import PortfolioRebalancer

    rebalancer = PortfolioRebalancer("portfolio", 1, lambda pair: 1, limit_orders=LimitLadder())
    context = SimpleNamespace(market=LimitOnlyVenue())

    assert rebalancer._limit_price(context, PAIRS[0], side, price, 30) == limit


async def test_remaining_target_is_funded_at_the_limit_before_any_open_is_sent():
    run = limit_run(LimitOnlyVenue())
    run.venue.equity = run.venue.margin_ceiling = 2001 / 0.95
    await run.start()
    await run.tick()
    # Nine and nine shares: 1800 at the price, 1805.40 at the limit.
    run.venue.margin_ceiling = 1803
    await run.tick()

    for _ in range(5):
        await run.tick()
    state = run.driver._portfolio.state
    assert state["status"] == "COMPLETE"
    assert state["amounts"] == dict.fromkeys(PAIRS[:2], 8)
    assert [c.amount for c in run.commands] == [8, 8]
    assert sum(c.amount * 100.5 for c in run.commands) <= 1803


async def test_funding_resize_preserves_existing_shares_and_scales_only_missing_buys():
    run = limit_run(LimitOnlyVenue())
    run.venue.equity = run.venue.margin_ceiling = 2001 / 0.95
    await run.seed(PAIRS[0], 5)
    await run.start()
    await run.tick()
    assert run.driver._portfolio.state["amounts"] == dict.fromkeys(PAIRS[:2], 9)
    # 703 free after the five held shares. Only the missing 4 + 9 shares
    # are scaled, then floored independently to 2 + 4, never selling the five.
    run.venue.margin_ceiling = 1203
    for _ in range(8):
        await run.tick()
    state = run.driver._portfolio.state
    assert state["status"] == "COMPLETE"
    assert state["amounts"] == {PAIRS[0]: 7, PAIRS[1]: 4}
    assert [(c.side, c.amount) for c in run.commands] == [(OrderSide.BUY, 4), (OrderSide.BUY, 2)]
    assert sum(c.amount * 100.5 for c in run.commands) <= 703


async def test_ladder_funding_resize_can_fund_only_one_of_two_minimums():
    class DifferentMinimums(LimitOnlyVenue):
        def get_min_order_quantity(self, symbol):
            return 5 if symbol == PAIRS[0] else 1

    run = limit_run(DifferentMinimums())
    await run.start()
    await run.tick()
    run.venue.margin_ceiling = 805
    for _ in range(8):
        await run.tick()
    assert [(c.symbol, c.amount) for c in run.commands] == [(PAIRS[1], 4)]
    assert run.driver._portfolio.state["status"] == "COMPLETE"
    await run.start()
    await run.tick()
    assert len(run.commands) == 1


async def test_funding_below_one_share_leaves_the_whole_target_retryable():
    run = limit_run(LimitOnlyVenue())
    await run.start()
    await run.tick()
    before = dict(run.driver._portfolio.state["amounts"])
    run.venue.margin_ceiling = 0.5
    await run.tick()
    state = run.driver._portfolio.state
    assert state["status"] == "INCOMPLETE"
    assert "below exchange minimum" in state["reason"]
    assert state["amounts"] == before
    assert "funding_adjustment" not in state
    assert run.commands == []


async def test_resting_buys_are_settled_before_any_funding_resize():
    run = limit_run(LimitOnlyVenue(0, 0))
    await run.start()
    await ticks_until_orders(run, 2)
    before = dict(run.driver._portfolio.state["amounts"])
    run.venue.margin_ceiling = 0
    for _ in range(3):
        await run.tick()
    assert run.driver._portfolio.state["amounts"] == before
    assert "funding_adjustment" not in run.driver._portfolio.state
    assert len(run.commands) == 2


async def test_funding_resize_also_replans_a_withdrawn_open_without_repeating_fills():
    run = limit_run(LimitOnlyVenue(0, 0))
    run.venue.equity = run.venue.margin_ceiling = 2001 / 0.95
    await run.start()
    await ticks_until_orders(run, 2)
    assert [c.amount for c in run.commands] == [9, 9]
    await withdraw_at_deadline(run)
    run.venue.margin_ceiling = 1700
    for _ in range(10):
        await run.tick()
    assert run.driver._portfolio.state["status"] == "COMPLETE"
    assert run.driver._portfolio.state["amounts"] == dict.fromkeys(PAIRS[:2], 8)
    assert [c.amount for c in run.commands] == [9, 9, 8, 8]


async def test_a_quote_whose_acknowledgement_was_lost_is_never_placed_twice():
    """The venue holds the order and the answer never arrived: wait, then quote again."""

    from ohlryn.live.errors import AmbiguousOrderSubmission

    class LosesTheFirstAnswer(LimitOnlyVenue):
        lost = False

        async def create_order(self, *args, **kwargs):
            order = await super().create_order(*args, **kwargs)
            if not self.lost:
                self.lost = True
                raise AmbiguousOrderSubmission("kis", "timeout", "no answer")
            return order

    run = limit_run(LosesTheFirstAnswer(0))
    await run.start()
    unanswered = 0
    for _ in range(10):
        try:
            await run.tick()
        except AmbiguousOrderSubmission:
            unanswered += 1
    assert unanswered == 1
    # Nothing goes out after the unanswered one, and nothing replaces it.
    assert [c.symbol for c in run.commands] == [PAIRS[0]]
    assert len(run.venue.orders) == 1

    await withdraw_at_deadline(run, price=101)
    for _ in range(10):
        await run.tick()

    # The order held behind it is planned again with the remainder, at the
    # price then: the withdrawn one a step wider, the never-sent one at the first.
    assert [(c.symbol, c.price) for c in run.commands] == [
        (PAIRS[0], 100.1),
        (PAIRS[0], 101.3),
        (PAIRS[1], 101.1),
    ]
    assert run.driver._portfolio.state["status"] == "COMPLETE"


async def test_a_requote_is_held_to_the_budget_at_its_limit_not_at_the_price():
    run = limit_run(LimitOnlyVenue(0, 0))
    run.venue.equity = run.venue.margin_ceiling = 2001 / 0.95
    await run.start()
    assert [c.amount for c in await ticks_until_orders(run, 2)] == [9, 9]

    # 9 at the ceiling's 111.45 leaves 997.95 of the 2001 budget: 8.95 shares,
    # where the price alone (110.90) would have left room for a ninth.
    await withdraw_at_deadline(run, price=110.9)
    second = await ticks_until_orders(run, 2)

    assert [(c.symbol, c.price, c.amount) for c in second] == [
        (PAIRS[0], 111.23, 9),
        (PAIRS[1], 111.23, 8),
    ]


async def test_a_held_quote_is_planned_again_at_the_size_its_price_then_funds():
    """Repricing a held order alone would keep a size the budget no longer covers."""

    from ohlryn.live.errors import AmbiguousOrderSubmission

    class LosesTheFirstAnswer(LimitOnlyVenue):
        lost = False

        async def create_order(self, *args, **kwargs):
            order = await super().create_order(*args, **kwargs)
            if not self.lost:
                self.lost = True
                raise AmbiguousOrderSubmission("kis", "timeout", "no answer")
            return order

    run = limit_run(LosesTheFirstAnswer(0))
    run.venue.equity = run.venue.margin_ceiling = 2001 / 0.95
    await run.start()
    for _ in range(10):
        try:
            await run.tick()
        except AmbiguousOrderSubmission:
            pass
    await withdraw_at_deadline(run, price=110.9)
    await ticks_until_orders(run, 2)

    # Planned at 100.10 for nine; at 110.90 the budget funds nine and then
    # eight, the withdrawn one quoted a step wider and the never-sent one at the first.
    assert [(c.symbol, c.price, c.amount) for c in run.commands] == [
        (PAIRS[0], 100.1, 9),
        (PAIRS[0], 111.23, 9),
        (PAIRS[1], 111.01, 8),
    ]


class AdmissionRefused(Exception):
    """Refused before transport, as a runner admission gate refuses."""


@pytest.mark.parametrize("where", ["venue", "admission"])
async def test_an_instrument_that_keeps_being_refused_does_not_hold_the_rest_of_its_phase(where):
    """A held order is planned again; it must not be planned behind the same refusal."""

    from ohlryn.live.errors import DefinitiveOrderRejection

    class RefusesOld(LimitOnlyVenue):
        async def create_order(self, symbol, *args, **kwargs):
            if symbol == "OLD/USDT:USDT":
                raise DefinitiveOrderRejection("kis", "APBK1234", "trading halted")
            return await super().create_order(symbol, *args, **kwargs)

    run = limit_run(RefusesOld() if where == "venue" else LimitOnlyVenue())
    if where == "admission":
        submit = run.coordinator.submit

        async def admit(intent):
            if intent.symbol == "OLD/USDT:USDT":
                raise AdmissionRefused(intent.symbol)
            return await submit(intent)

        run.coordinator.submit = admit
    await run.seed("OLD/USDT:USDT", 2)
    await run.seed("OLE/USDT:USDT", 2)
    await run.start()
    for _ in range(4):
        run.now += timedelta(seconds=61)
        run.clock.set(run.now)
        run.venue.now = run.now
        for _ in range(3):
            try:
                await run.tick()
            except (DefinitiveOrderRejection, AdmissionRefused):
                pass

    assert [c.symbol for c in run.commands][:3] == [
        "OLD/USDT:USDT",
        "OLE/USDT:USDT",
        "OLD/USDT:USDT",
    ]
    assert [p.pair for p in run.ledger.positions_of("portfolio")] == ["OLD/USDT:USDT"]
    assert run.driver._portfolio.state["phase"] == "CLOSE"


async def test_an_instrument_refused_once_is_not_held_behind_one_refused_for_good():
    from ohlryn.live.errors import DefinitiveOrderRejection

    class Refuses(LimitOnlyVenue):
        refused_ole = False

        async def create_order(self, symbol, *args, **kwargs):
            if symbol == "OLD/USDT:USDT" or (symbol == "OLE/USDT:USDT" and not self.refused_ole):
                self.refused_ole |= symbol == "OLE/USDT:USDT"
                raise DefinitiveOrderRejection("kis", "APBK1234", "refused")
            return await super().create_order(symbol, *args, **kwargs)

    run = limit_run(Refuses())
    await run.seed("OLD/USDT:USDT", 2)
    await run.seed("OLE/USDT:USDT", 2)
    await run.start()
    for _ in range(6):
        run.now += timedelta(seconds=61)
        run.clock.set(run.now)
        run.venue.now = run.now
        for _ in range(3):
            try:
                await run.tick()
            except DefinitiveOrderRejection:
                pass

    assert [p.pair for p in run.ledger.positions_of("portfolio")] == ["OLD/USDT:USDT"]


async def test_a_holding_on_the_other_side_is_not_the_target_however_large():
    from ohlryn.strategy.portfolio import PortfolioTarget

    run = Run(strategy_type=LongPortfolio)
    await run.start()
    for _ in range(10):
        await run.tick()
    rebalancer = run.driver._portfolio
    assert rebalancer._unfinished(run.context()) == []
    held = PortfolioTarget.parse(rebalancer.state["target"])
    rebalancer.state["target"] = replace(
        held,
        request=replace(held.request, long_count=0, short_count=2),
        weights=tuple(replace(w, side=PositionSide.SHORT) for w in held.weights),
    ).document()

    assert rebalancer._unfinished(run.context()) == sorted(PAIRS[:2])


@pytest.mark.parametrize("direction", [1, -1])
@pytest.mark.parametrize("free, expected", [(1000, "COMPLETE"), (999, "INCOMPLETE")])
async def test_net_zero_owner_close_requires_real_account_margin(direction, free, expected):
    from ohlryn.application.live.portfolio import PortfolioRebalancer
    from ohlryn.strategy.portfolio import PortfolioTarget

    run = Run(CrossMarginVenue())
    pair = PAIRS[0]
    for owner, signed in (("portfolio", 10 * direction), ("other", -10 * direction)):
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
    run.venue.margin_ceiling = free
    target = PortfolioTarget(
        "portfolio",
        PortfolioRequest(run.now - timedelta(hours=1), "cash", "data", run.now, 0, 0, 0),
        (),
        1,
    )
    handler = PortfolioRebalancer("portfolio", 1, lambda pair: 1)
    for _ in range(8):
        for command in await handler.tick(run.context(), target):
            if await handler.prepare_submission(run.context(), command.intent.client_order_id):
                run.commands.append(command.intent)
                await run.coordinator.submit(command.intent)
                await handler.submission_result(run.context(), command.intent.client_order_id)
    assert handler.state["status"] == expected
    assert run.ledger.position(pair, "other").current_amount == 10
    if expected == "INCOMPLETE":
        assert run.commands == []
        assert run.ledger.position(pair, "portfolio").current_amount == 10
    else:
        assert run.ledger.position(pair, "portfolio") is None
        assert run.venue.positions[pair].position_amount == 10


async def test_a_portfolio_target_does_not_fill_after_the_close_live():
    # Refused by its backtest too: neither would verify what the other runs.
    from ohlryn.application.live.errors import LiveConfigError

    run = Run()
    driver = LiveStrategyDriver(
        strategy_id="portfolio",
        strategy_type=PortfolioStrategy,
        params={},
        instrument_ids=PAIRS,
        capital_weight=0.95,
        requirements=StrategyDataRequirements(
            primary_timeframe="1h", required_history_bars=18, after_close_fill="immediate"
        ),
    )

    with pytest.raises(LiveConfigError, match="does not fill after the close"):
        await driver.start(run.context())

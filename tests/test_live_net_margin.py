"""Net margin across virtual owners, exercised through checkpointed execution."""

from dataclasses import replace
from datetime import timedelta

import pytest
from _live_driver_fixtures import MemoryEventSink
from test_live_portfolio import PAIRS, CrossMarginVenue, Run

from ohlryn.application.live.portfolio import PortfolioRebalancer
from ohlryn.application.live.position_ledger import LedgerFedSink
from ohlryn.live import (
    ExecutionOrderRole,
    LiveExecutionCoordinator,
    OrderIntent,
    OrderSide,
    OrderStatus,
    StrategyRisk,
)
from ohlryn.live.errors import AmbiguousOrderSubmission
from ohlryn.models.trade import OrderType, PositionSide
from ohlryn.strategy.portfolio import PortfolioRequest, PortfolioTarget, PortfolioWeight

PAIR = PAIRS[0]


async def seed(run, owner, signed):
    side = OrderSide.BUY if signed > 0 else OrderSide.SELL
    run.venue._apply_fill(PAIR, side, abs(signed), 100)
    await run.ledger.apply_fill(
        pair=PAIR,
        strategy_id=owner,
        side=side,
        quantity=abs(signed),
        price=100,
        at=run.now,
        order_id=owner,
        client_order_id=owner,
    )


def target(run, signed):
    weights = (
        ()
        if not signed
        else (
            PortfolioWeight(
                PAIR,
                PositionSide.LONG if signed > 0 else PositionSide.SHORT,
                abs(signed) * 100 / run.venue.equity,
            ),
        )
    )
    return PortfolioTarget(
        "portfolio",
        PortfolioRequest(
            run.now - timedelta(hours=1),
            "net",
            "data",
            run.now,
            int(signed > 0),
            int(signed < 0),
            0,
        ),
        weights,
        1 - sum(w.weight for w in weights),
    )


async def advance(run, handler, desired, count=8):
    for _ in range(count):
        commands = await handler.tick(run.context(), desired)
        for command in commands:
            identity = command.intent.client_order_id
            if not await handler.prepare_submission(run.context(), identity):
                break
            run.commands.append(command.intent)
            try:
                await run.coordinator.submit(command.intent)
            finally:
                await handler.submission_result(run.context(), identity)


@pytest.mark.parametrize("sign", [1, -1])
@pytest.mark.parametrize(
    "own,other,desired,free,complete",
    [
        (5, -10, 10, 0, True),  # Increasing virtual ownership decreases actual net risk.
        (0, -2, 10, 600, True),  # Cross through zero, rebuild eight units of net risk.
        (0, -2, 10, 599, False),
        (10, -10, 5, 500, True),  # Logical reduction creates a new net position.
        (10, -10, 5, 499, False),
        (10, -3, 0, 0, True),  # Close crosses zero; remaining net is smaller.
    ],
)
async def test_target_uses_actual_net_change_symmetrically(
    sign, own, other, desired, free, complete
):
    run = Run(CrossMarginVenue())
    if own:
        await seed(run, "portfolio", own * sign)
    await seed(run, "other", other * sign)
    used = sum(p.position_amount * 100 for p in run.venue.positions.values())
    run.venue.margin_ceiling = used + free
    handler = PortfolioRebalancer("portfolio", 1, lambda symbol: 1)
    await advance(run, handler, target(run, desired * sign))
    assert handler.state["status"] == ("COMPLETE" if complete else "INCOMPLETE")
    assert run.ledger.position(PAIR, "other").current_amount == abs(other)
    if complete:
        held = run.ledger.position(PAIR, "portfolio")
        assert (held.current_amount if held else 0) == pytest.approx(abs(desired))
        actual = run.venue.positions.get(PAIR)
        assert (actual.position_amount if actual else 0) == pytest.approx(abs(other + desired))
    else:
        assert run.commands == []


@pytest.mark.parametrize("reflected", [False, True])
@pytest.mark.parametrize("cancel_requested", [False, True])
@pytest.mark.parametrize("role", [ExecutionOrderRole.PRIMARY, ExecutionOrderRole.PROTECTIVE])
@pytest.mark.parametrize("free,complete", [(1500, True), (1499, False)])
async def test_pending_logical_decrease_is_reserved_even_when_protective(
    reflected, cancel_requested, role, free, complete
):
    class Reserved(CrossMarginVenue):
        async def get_balance(self, **kwargs):
            balance = (await super().get_balance())["USDT"]
            reserved = 500 if reflected else 0
            return {
                "USDT": replace(balance, free=balance.free - reserved, used=balance.used + reserved)
            }

    run = Run(Reserved(defer_fills=True))
    await seed(run, "portfolio", 10)
    await seed(run, "other", -15)
    await seed(run, "third", 5)
    run.venue.margin_ceiling = free
    await run.coordinator.submit(
        OrderIntent(
            client_order_id="pending-close-third",
            symbol=PAIR,
            side=OrderSide.SELL,
            order_type=OrderType.LIMIT,
            amount=5,
            price=100,
            strategy_id="third",
            logical_risk=StrategyRisk.DECREASE,
            sizing_leverage=1,
            role=role,
        )
    )
    if cancel_requested:
        await run.coordinator.cancel("pending-close-third")
    handler = PortfolioRebalancer("portfolio", 1, lambda symbol: 1)
    await advance(run, handler, target(run, 0))
    assert len(run.commands) == (1 if complete else 0)
    # The pending close cannot become collateral, whichever side fills first.
    assert run.ledger.position(PAIR, "portfolio").current_amount == 10


async def test_partial_fill_cancel_and_checkpoint_recovery_keep_remaining_net_reservation(tmp_path):
    from ohlryn.application.live.persistence import FileExecutionRepository
    from ohlryn.application.live.trade_store import SqliteTradeStore

    checkpoint = tmp_path / "orders.json"
    database = tmp_path / "trades.db"
    run = Run(
        CrossMarginVenue(defer_fills=True),
        store=SqliteTradeStore(database),
        repository=FileExecutionRepository(checkpoint),
    )
    await seed(run, "portfolio", 10)
    await seed(run, "other", -15)
    await seed(run, "third", 5)
    run.venue.margin_ceiling = 1500
    handler = PortfolioRebalancer("portfolio", 1, lambda symbol: 1)
    desired = target(run, 0)
    await advance(run, handler, desired)
    (intent,) = run.commands
    order = run.venue.orders[intent.client_order_id]
    partial = replace(
        order, status=OrderStatus.PARTIALLY_FILLED, exec_qty=4, avg_price=100, exec_quote=400
    )
    run.venue._apply_fill(PAIR, order.side, 4, 100)
    run.venue.orders[intent.client_order_id] = partial
    await run.coordinator.on_exchange_update(partial)
    await run.coordinator.cancel(intent.client_order_id)
    canceled = replace(partial, status=OrderStatus.CANCELED)
    run.venue.orders[intent.client_order_id] = canceled
    await run.coordinator.on_exchange_update(canceled)
    run.store.close()

    restored = Run(
        run.venue, store=SqliteTradeStore(database), repository=FileExecutionRepository(checkpoint)
    )
    await restored.ledger.restore()
    await restored.coordinator.recover(await restored.venue.get_open_orders())
    handler = PortfolioRebalancer("portfolio", 1, lambda symbol: 1)
    await handler.restore(restored.context())
    assert handler.state["net_margin"]
    # Complete retries use fresh remaining ownership, not the original ten.
    restored.now += timedelta(minutes=2)
    restored.clock.set(restored.now)
    await advance(restored, handler, desired)
    restored.now += timedelta(minutes=2)
    restored.clock.set(restored.now)
    await advance(restored, handler, desired)
    assert len(restored.commands) == 1
    assert restored.commands[0].amount == 6
    assert restored.ledger.position(PAIR, "other").current_amount == 15
    assert restored.ledger.position(PAIR, "third").current_amount == 5
    restored.store.close()


async def test_unknown_submission_is_not_reissued_or_released_after_recovery(tmp_path):
    from ohlryn.application.live.persistence import FileExecutionRepository

    class Uncertain(CrossMarginVenue):
        async def create_order(self, *args, **kwargs):
            await super().create_order(*args, **kwargs)
            raise AmbiguousOrderSubmission("fixture", "timeout", "accepted but response lost")

    path = tmp_path / "orders.json"
    run = Run(Uncertain(defer_fills=True), repository=FileExecutionRepository(path))
    await seed(run, "portfolio", 10)
    await seed(run, "other", -10)
    run.venue.margin_ceiling = 1000
    handler = PortfolioRebalancer("portfolio", 1, lambda symbol: 1)
    desired = target(run, 0)
    with pytest.raises(AmbiguousOrderSubmission):
        await advance(run, handler, desired)
    ids = set(run.venue.orders)
    run.coordinator = LiveExecutionCoordinator(
        run.venue,
        FileExecutionRepository(path),
        LedgerFedSink(run.ledger, MemoryEventSink(), {"portfolio": 1}),
        clock=run.clock,
    )
    await run.coordinator.recover(await run.venue.get_open_orders())
    handler = PortfolioRebalancer("portfolio", 1, lambda symbol: 1)
    await advance(run, handler, desired)
    assert set(run.venue.orders) == ids
    assert len(run.commands) == 1
    assert handler.state["status"] != "COMPLETE"


@pytest.mark.parametrize("pnl", [140, -160])
@pytest.mark.parametrize("capital_basis", ["realized", "account_equity"])
@pytest.mark.parametrize("seam_adjustment", [0, 37])
async def test_live_budget_uses_fresh_callback_capital_and_freezes_once(
    monkeypatch, pnl, capital_basis, seam_adjustment
):
    from ohlryn.application.live.driven_services import DriverTradeExecutor
    from ohlryn.live import AccountBalance

    class Fresh(CrossMarginVenue):
        async def get_balance(self, **kwargs):
            return {"USDT": AccountBalance(2000 + self.pnl, 2000, 3000, 0, self.pnl)}

    run = Run(Fresh())
    run.venue.pnl = pnl
    executor = DriverTradeExecutor(17, 0.3)  # Last monitor reading is deliberately stale.
    executor.account_unrealized_pnl = 123
    original = DriverTradeExecutor.get_capital
    calls = []

    def capital(self, strategy_id=None, *, include_unrealized=False):
        calls.append((strategy_id, include_unrealized))
        value = original(self, strategy_id, include_unrealized=include_unrealized)
        return value + seam_adjustment if include_unrealized else value

    monkeypatch.setattr(DriverTradeExecutor, "get_capital", capital)
    handler = PortfolioRebalancer(
        "portfolio", 0.3, lambda symbol: 1, capital_executor=executor, capital_basis=capital_basis
    )
    desired = target(run, 5)
    await handler.tick(run.context(), desired)
    include = capital_basis == "account_equity"
    expected = (2000 + (pnl if include else 0)) * 0.3 + (seam_adjustment if include else 0)
    assert handler.state["budget"] == pytest.approx(expected)
    assert ("portfolio", include) in calls
    assert executor.get_capital("portfolio", include_unrealized=include) == pytest.approx(expected)
    assert executor.get_capital("portfolio") == 600
    run.venue.pnl = pnl + 200
    await handler.tick(run.context(), desired)
    assert handler.state["budget"] == pytest.approx(expected)
    restored = PortfolioRebalancer(
        "portfolio", 0.3, lambda symbol: 1, capital_executor=executor, capital_basis=capital_basis
    )
    await restored.restore(run.context())
    assert restored.state["capital_basis"] == capital_basis
    assert restored.state["budget"] == pytest.approx(expected)
    restored.capital_basis = "realized" if include else "account_equity"
    assert await restored.tick(run.context(), desired) == ()
    assert "frozen portfolio target" in restored.state["reason"]


async def test_confirmed_close_phase_can_fund_a_net_increasing_reduction():
    run = Run(CrossMarginVenue())
    await seed(run, "portfolio", 10)
    await seed(run, "other", -10)
    old = "OLD/USDT:USDT"
    run.venue._apply_fill(old, OrderSide.BUY, 10, 100)
    await run.ledger.apply_fill(
        pair=old,
        strategy_id="portfolio",
        side=OrderSide.BUY,
        quantity=10,
        price=100,
        at=run.now,
        order_id="old",
        client_order_id="old",
    )
    run.venue.margin_ceiling = 1000  # No initial free margin.
    handler = PortfolioRebalancer("portfolio", 1, lambda symbol: 1)
    await advance(run, handler, target(run, 5))
    assert handler.state["status"] == "COMPLETE"
    assert [o.symbol for o in run.commands] == [old, PAIR]
    assert run.ledger.position(PAIR, "other").current_amount == 10
    assert run.ledger.position(PAIR, "portfolio").current_amount == 5

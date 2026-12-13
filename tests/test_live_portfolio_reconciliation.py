"""A rebalance round reconciled instrument by instrument, through restarts."""

from dataclasses import replace
from decimal import Decimal

import pytest
import test_live_portfolio
from _live_driver_fixtures import candles
from test_live_portfolio import PortfolioStrategy, PortfolioVenue, Run

from ohlryn.application.live.portfolio_reconciliation import exposure, reconcile_round
from ohlryn.live import OrderStatus
from ohlryn.models.trade import PositionSide
from ohlryn.strategy.portfolio import PortfolioRequest, PortfolioWeight

LONGS = tuple(f"L{i}/USDT:USDT" for i in range(5))
SHORTS = tuple(f"S{i}/USDT:USDT" for i in range(8))
#: Under the venue minimum at the start: their share stays in cash.
TOO_SMALL = (LONGS[4], SHORTS[7])


class FiveEightPortfolio(PortfolioStrategy):
    def portfolio_request(self, current_time, instrument_ids):
        return PortfolioRequest(
            signal_at=candles().index[-2].to_pydatetime(),
            revision="revision-5-8",
            data_fingerprint="data-1",
            data_through=candles().index[-1].to_pydatetime(),
            long_count=5,
            short_count=8,
            deadband=0.05,
        )

    async def portfolio_weights(self, request, instrument_ids):
        return tuple(PortfolioWeight(p, PositionSide.LONG, 0.1) for p in LONGS) + tuple(
            PortfolioWeight(p, PositionSide.SHORT, 0.0625) for p in SHORTS
        )


class MinimumVenue(PortfolioVenue):
    def get_min_notional_value(self, symbol):
        return 1000.0 if symbol in TOO_SMALL else None


async def answer(run, intent, status, filled):
    order = run.venue.orders[intent.client_order_id]
    already = order.exec_qty
    if filled > already:
        run.venue._apply_fill(intent.symbol, intent.side, filled - already, 100)
    await run.coordinator.on_exchange_update(
        replace(order, status=status, exec_qty=filled, avg_price=100, exec_quote=100 * filled)
    )
    run.venue.orders[intent.client_order_id] = replace(order, status=status, exec_qty=filled)


async def test_five_long_eight_short_round_reconciles_through_partial_fill_and_restart(
    monkeypatch,
):
    monkeypatch.setattr(test_live_portfolio, "PAIRS", LONGS + SHORTS)
    run = Run(MinimumVenue(defer_fills=True), strategy_type=FiveEightPortfolio)
    await run.seed(LONGS[0], 1.0)
    await run.start()
    for _ in range(3):
        if run.commands:
            break
        await run.tick()
    opens = {intent.symbol: intent for intent in run.commands}
    # Held L0 waits for INCREASE; the two under the minimum are never ordered.
    assert set(opens) == set(LONGS[1:4] + SHORTS[:7])

    partial, rejected = opens[LONGS[1]], opens[SHORTS[0]]
    await answer(run, partial, OrderStatus.PARTIALLY_FILLED, 0.5)
    await answer(run, partial, OrderStatus.PARTIALLY_FILLED, 1.0)
    await answer(run, partial, OrderStatus.CANCELED, 1.0)
    await answer(run, rejected, OrderStatus.REJECTED, 0.0)
    for intent in opens.values():
        if intent not in (partial, rejected):
            await answer(run, intent, OrderStatus.FILLED, intent.amount)
    await run.tick()
    rebalancer = run.driver._portfolio
    assert rebalancer.state["status"] == "INCOMPLETE"

    before = rebalancer.reconciliation(run.context())
    # Each order once at its cumulative fill: two partial reports are not 1.5.
    row = before.instrument(LONGS[1])
    assert (row.bought, row.gap) == (1.0, "unfilled")
    assert [o.outcome for o in row.orders] == ["unfilled"]
    assert row.residual == pytest.approx(row.target - 1.0)
    row = before.instrument(SHORTS[0])
    assert (row.sold, row.gap, row.residual) == (0.0, "rejected", -row.target)
    for symbol in TOO_SMALL:
        row = before.instrument(symbol)
        assert (row.excluded, row.adjustment, row.gap, row.orders) == (
            True,
            "below_minimum",
            "excluded",
            (),
        )
    row = before.instrument(LONGS[0])
    assert (row.held_before, row.held, row.gap) == (1.0, 1.0, "not_ordered")
    assert all(i.balanced for i in before.instruments)
    assert before.sent_orders == 10

    # The ledger alone gives the round's long and short holdings back.
    ledger = {p.pair: p for p in run.ledger.positions_of("portfolio")}
    money = exposure(before, rebalancer.state)
    assert money["held_long"] == pytest.approx(
        sum(p.current_amount * 100 for p in ledger.values() if p.side is PositionSide.LONG)
    )
    assert money["held_short"] == pytest.approx(
        sum(p.current_amount * 100 for p in ledger.values() if p.side is PositionSide.SHORT)
    )
    # Every unit of budget is a target, the funding cut, cash or the remainder.
    assert Decimal(str(money["target_long"] + money["target_short"] + money["unused"])) == (
        pytest.approx(Decimal(str(before.budget)))
    )
    assert money["in_cash"] == pytest.approx(before.spendable * (0.1 + 0.0625))

    await run.start()
    after = run.driver._portfolio.reconciliation(run.context())
    assert after.target_id == before.target_id
    assert after.sent_orders == before.sent_orders
    assert [(i.symbol, i.residual, i.bought, i.sold) for i in after.instruments] == [
        (i.symbol, i.residual, i.bought, i.sold) for i in before.instruments
    ]


def test_never_sent_rejected_and_unfilled_are_told_apart_and_counted_once():
    state = {
        "strategy_id": "s",
        "target_id": "t",
        "target": {
            "weights": [
                {"instrument_id": "A", "side": 1, "weight": 0.5},
                {"instrument_id": "B", "side": -1, "weight": 0.25},
                {"instrument_id": "C", "side": 1, "weight": 0.25},
            ]
        },
        "budget": 100.0,
        "scale": 1.0,
        "amounts": {"A": 5.0, "B": 2.0, "C": 2.0},
        "skipped_minimum": {},
        "slots": {
            pair: {"held": 0.0, "price": 10.0, "leverage": 1.0, "sized": amount}
            for pair, amount in (("A", 5.0), ("B", 2.0), ("C", 2.0))
        },
        "orders": [
            # A: a withdrawn quote, then its rest planned again and not yet sent.
            {"client_order_id": "a1", "symbol": "A", "side": "BUY", "amount": 5.0,
             "phase": "OPEN", "status": "canceled", "filled_quantity": 2.0,
             "retired": True, "requoted": True},
            {"client_order_id": "a2", "symbol": "A", "side": "BUY", "amount": 3.0,
             "phase": "OPEN", "status": "blocked", "filled_quantity": 0.0},
            {"client_order_id": "b1", "symbol": "B", "side": "SELL", "amount": 2.0,
             "phase": "OPEN", "status": "rejected", "filled_quantity": 0.0},
            {"client_order_id": "c1", "symbol": "C", "side": "BUY", "amount": 2.0,
             "phase": "OPEN", "status": "accepted", "filled_quantity": 0.5},
        ],
    }  # fmt: skip
    result = reconcile_round(state, {"A": 2.0, "C": 1.5}, fills={"c1": 1.5, "a1": 2.0})
    a, b, c = (result.instrument(p) for p in "ABC")
    assert [o.outcome for o in a.orders] == ["unfilled", "not_sent"]
    assert (a.bought, a.residual, a.gap, a.balanced) == (2.0, 3.0, "not_sent", True)
    assert (b.gap, b.residual, b.balanced) == ("rejected", -2.0, True)
    # The order book's newer cumulative fill replaces the checkpoint's, not adds to it.
    assert (c.bought, c.gap, c.balanced) == (1.5, "working", True)
    assert result.sent_orders == 3

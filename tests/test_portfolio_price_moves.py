"""A price that moves while a portfolio target is being filled."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from _live_driver_fixtures import candles
from _margin_account import LONG, PAIRS, SHORT, MarginAccount, PriceMoveRun

from ohlryn.application.live.portfolio import FUNDING_SHORTFALL
from ohlryn.backtest.engine import Backtester, StrategyRun
from ohlryn.backtest.engine.data import HistoricalDataSource
from ohlryn.backtest.spec import InstrumentSpec, InstrumentType
from ohlryn.strategy.portfolio import PortfolioWeight
from ohlryn.strategy.target import (
    IntervalSchedule,
    PortfolioData,
    PortfolioStrategy,
    TargetDecision,
)

FIXTURES = Path(__file__).parent / "fixtures"
SHARED = json.loads((FIXTURES / "portfolio-price-moves.json").read_text())
STOPPED = json.loads((FIXTURES / "portfolio-stopped-by-budget.json").read_text())["cases"]
SIDES = {"long": LONG, "short": SHORT}
TEN = (LONG,) * 5 + (SHORT,) * 5


def named(cases):
    return pytest.mark.parametrize("case", cases, ids=lambda case: case["name"])


@named(SHARED["cases"])
async def test_live_fills_a_target_across_prices(case):
    first, *later = case["prices_after_first_fill"]
    run = PriceMoveRun(
        MarginAccount(wallet=SHARED["capital"], moves={1: first}),
        sides=tuple(SIDES[side] for _, side, _ in SHARED["slots"]),
        weight=SHARED["capital_weight"],
    )
    if case["held"]:
        for pair, (_, side, _) in zip(PAIRS, SHARED["slots"], strict=False):
            await run.hold(pair, SIDES[side].value * case["held"])
    status = await run.until("COMPLETE", "INCOMPLETE")
    for price in later:
        assert status == "INCOMPLETE"
        run.venue.price_override = price
        status = await run.until("COMPLETE")
    assert run.venue.sent == [
        (PAIRS[slot], quantity, price) for slot, quantity, price in case["orders"]
    ]
    assert (status == "COMPLETE") is case["complete"]
    assert run.venue.unfunded == 0


class GappedCandles(HistoricalDataSource):
    def load_ohlcv_data(self, pair, timeframe):
        return self.frames[pair]


@named(SHARED["cases"])
async def test_backtest_fills_a_target_across_prices(case, tmp_path):
    start, hour = datetime(2024, 1, 1, tzinfo=UTC), timedelta(hours=1)
    pairs = [pair for pair, _, _ in SHARED["slots"]]
    decided = 8
    prices = [SHARED["price"]] * (decided + 1) + case["prices_after_first_fill"]
    first_share = case["held"] * SHARED["price"] / (SHARED["capital"] * SHARED["capital_weight"])

    class Target(PortfolioStrategy):
        data = PortfolioData(history_bars=1, min_history_bars=1)
        schedule = IntervalSchedule(anchor=start + 2 * hour, interval=6 * hour)
        can_short = True

        async def compute_target(self, context):
            final = context.data_through == start + decided * hour
            if not final and not first_share:
                return TargetDecision.cash()
            weights = tuple(
                PortfolioWeight(pair, SIDES[side], weight if final else first_share)
                for pair, side, weight in SHARED["slots"]
            )
            return TargetDecision.allocate(
                weights, cash_weight=0.0 if final else 1 - 2 * first_share
            )

    frame = candles(prices, start=start)
    for column in ("open", "high", "low", "close"):
        frame[column] = prices
    end = start + (len(prices) - 1) * hour
    sessions = dict.fromkeys(pairs, "always_open")
    source = GappedCandles(start, end, str(tmp_path), "crypto", "fixture", sessions)
    source.frames = {pairs[0]: frame, pairs[1]: frame.drop(frame.index[decided])}
    engine = Backtester(
        start,
        end,
        [
            StrategyRun(
                "1h",
                pairs,
                Target,
                strategy_id="portfolio",
                capital_weight=SHARED["capital_weight"],
            )
        ],
        data_dir=str(tmp_path),
        market_type="crypto",
        exchange="fixture",
        initial_capital=SHARED["capital"],
        settlement_currency="USDT",
        commission_rate=0,
        slippage_rate=0,
        margin_mode="cross",
        maintenance_margin_rate=0.01,
        apply_funding_fee=False,
        pair_session_map=sessions,
        data_provider=source,
        instruments=[
            InstrumentSpec(
                pair,
                pair.split("/")[0],
                "USDT",
                InstrumentType.PERPETUAL,
                quantity_step=SHARED["quantity_step"],
            )
            for pair in pairs
        ],
    )
    trades, _ = await engine.run_async()
    orders = sorted(
        (order.timestamp, pairs.index(trade.pair), order.amount, order.price)
        for trade in trades
        for order in trade.orders
        if order.tag == "portfolio_rebalance" and order.timestamp >= start + decided * hour
    )
    assert [list(order[1:]) for order in orders] == case["orders"]
    state = await engine.repository.get_kv("portfolio.backtest.v1:portfolio")
    assert (state["status"] == "COMPLETE") is case["complete"]
    assert state["amounts"] == dict.fromkeys(pairs, 47.5)


@pytest.mark.parametrize("moved_after", [1, 5, 10])
@pytest.mark.parametrize("weight,sized", [(0.95, 9.5), (0.5, 5.0)])
async def test_a_rise_the_balance_covers_leaves_every_slot_at_its_sized_quantity(
    moved_after, weight, sized
):
    run = PriceMoveRun(MarginAccount(moves={moved_after: 101.0}), sides=TEN, weight=weight)
    assert await run.until("COMPLETE", "INCOMPLETE") == "COMPLETE"
    assert run.held == {pair: side.value * sized for pair, side in zip(PAIRS, TEN, strict=True)}
    assert len(run.venue.sent) == 10
    assert run.venue.unfunded == 0


async def test_an_increase_after_a_rise_stops_at_the_sized_quantity():
    run = PriceMoveRun(MarginAccount(moves={9: 101.0}), sides=TEN)
    await run.hold(PAIRS[0], 5)
    assert await run.until("COMPLETE", "INCOMPLETE") == "COMPLETE"
    assert run.venue.sent[-1] == (PAIRS[0], 4.5, 101.0)
    assert {abs(amount) for amount in run.held.values()} == {9.5}


async def test_restarts_after_a_rise_repeat_no_order():
    run = PriceMoveRun(MarginAccount(moves={5: 101.0}), sides=TEN)
    for _ in range(20):
        await run.dispatch((await run.plan())[:1])
        run.restart()
    assert await run.until("COMPLETE") == "COMPLETE"
    assert len(run.venue.sent) == 10
    assert {abs(amount) for amount in run.held.values()} == {9.5}


async def test_a_shortage_stops_with_both_amounts_and_resumes_on_the_balance_then():
    run = PriceMoveRun(MarginAccount(moves={5: 112.0}), sides=TEN)
    assert await run.until("INCOMPLETE") == "INCOMPLETE"
    assert run.state["reason"] == (
        f"{FUNDING_SHORTFALL}: 5320.00 USDT needed, 5250.00 USDT available"
    )
    sized = dict(run.state["amounts"])
    await run.until("COMPLETE", ticks=30)
    assert len(run.venue.sent) == 5
    assert run.state["amounts"] == sized

    run.venue.wallet += 100
    assert await run.until("COMPLETE") == "COMPLETE"
    assert {abs(amount) for amount in run.held.values()} == {9.5}
    assert run.venue.unfunded == 0


async def test_a_balance_trailing_its_own_fills_funds_nothing_more():
    run = PriceMoveRun(MarginAccount(moves={5: 112.0}), sides=TEN)
    run.venue.reported_free = 10_000.0
    assert await run.until("INCOMPLETE") == "INCOMPLETE"
    assert len(run.venue.sent) == 5
    assert run.venue.unfunded == 0


@pytest.mark.parametrize("adopted", [5.0, 9.5])
@pytest.mark.parametrize("refused", [False, True])
async def test_a_holding_registered_beside_a_saved_order_counts_toward_its_quantity(
    adopted, refused
):
    run = PriceMoveRun(MarginAccount(refuse_order=0 if refused else None), sides=TEN)
    while not (commands := await run.plan()):
        pass
    if refused:
        await run.dispatch(commands)
        assert run.state["status"] == "INCOMPLETE"
    await run.hold(PAIRS[1], adopted)
    run.restart()
    assert await run.until("COMPLETE") == "COMPLETE"
    assert {abs(amount) for amount in run.held.values()} == {9.5}
    bought = sum(quantity for pair, quantity, _ in run.venue.sent if pair == PAIRS[1])
    assert bought == 9.5 - adopted


async def test_a_holding_registered_on_the_other_side_holds_its_saved_order_back():
    run = PriceMoveRun()
    while not (commands := await run.plan()):
        pass
    await run.hold(PAIRS[0], -5)
    await run.dispatch(commands[:1])
    assert run.venue.sent == []


async def test_a_net_position_target_completes_after_a_rise():
    run = PriceMoveRun(MarginAccount(moves={1: 101.0}))
    await run.hold(PAIRS[0], -10, owner="other")
    assert await run.until("COMPLETE", "INCOMPLETE") == "COMPLETE"
    assert run.state["net_margin"]
    assert {abs(amount) for amount in run.held.values()} == {47.5}


RESUMED = {
    "half_filled": [(PAIRS[1], 47.5, 101.0)],
    "filled": [],
    "increase_cut": [(PAIRS[0], 0.95, 101.0)],
}


@named(STOPPED)
@pytest.mark.parametrize("price", [101.0, 112.0])
async def test_a_target_an_older_engine_stopped_resumes_to_its_saved_quantities(case, price):
    run = PriceMoveRun()
    seeded, saved = case["seeded"], case["state"]
    if seeded:
        await run.hold(PAIRS[0], seeded)
    for entry in saved["orders"]:
        if entry["status"] != "filled":
            continue
        side = 1 if entry["side"] == "BUY" else -1
        await run.hold_fill(entry["symbol"], side * entry["amount"], entry)
    await run.store.set_kv("portfolio.execution.v2:portfolio", saved)
    run.now = datetime.fromisoformat(saved["retry_at"])
    run.venue.price_override = price

    status = await run.until("COMPLETE", "INCOMPLETE")

    if price == 112.0 and RESUMED[case["name"]]:
        assert status == "INCOMPLETE"
        assert run.state["reason"].startswith(FUNDING_SHORTFALL)
        assert run.venue.sent == []
        return
    assert status == "COMPLETE"
    assert run.venue.sent == [
        (pair, quantity, price) for pair, quantity, _ in RESUMED[case["name"]]
    ]
    assert run.held == {PAIRS[0]: 47.5, PAIRS[1]: -47.5}

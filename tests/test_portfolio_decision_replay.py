"""Replay one synthetic portfolio decision through the Python and live entry points.

The Rust candle loop reads the same fixture in portfolio_decision_replay.rs.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from _live_driver_fixtures import (
    FixedClock,
    MemoryEventSink,
    MemoryRepository,
    MemoryTradeStore,
    ReplayVenue,
    candles,
)

from ohlryn.application.live.driver import LiveStrategyDriver
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.application.live.handler import LiveContext, LiveOrderBook
from ohlryn.application.live.position_ledger import LedgerFedSink, LivePositionLedger
from ohlryn.application.live.shared_config import StrategyDataRequirements
from ohlryn.backtest.engine import Backtester, StrategyRun
from ohlryn.backtest.engine.data import HistoricalDataSource
from ohlryn.backtest.spec import InstrumentSpec, InstrumentType
from ohlryn.live import AccountBalance, LiveExecutionCoordinator, StrategyRisk
from ohlryn.models.trade import PositionEffect, PositionSide
from ohlryn.strategy.portfolio import PortfolioTarget, PortfolioWeight
from ohlryn.strategy.target import (
    IntervalSchedule,
    PortfolioData,
    PortfolioStrategy,
    TargetDecision,
)
from ohlryn.strategy.target_stages import (
    equal_weights,
    inverse_volatility_weights,
    rank,
    staged_target,
    volatility_scale,
)

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures/portfolio-decision-replay.json").read_text()
)
INSTRUMENTS = {instrument["pair"]: instrument for instrument in FIXTURE["instruments"]}
PAIRS = tuple(INSTRUMENTS)
HOUR = timedelta(hours=1)
START = datetime.fromtimestamp(FIXTURE["start_ms"] / 1000, UTC)
DECISION_HOUR = FIXTURE["decision_hour"]
DECISION = START + DECISION_HOUR * HOUR
INTERVAL = FIXTURE["interval_hours"] * HOUR
ROTATION = DECISION + INTERVAL
PRICE = FIXTURE["price"]
STRATEGY_ID = "portfolio"
EXPECTED_TARGET = [tuple(slot) for slot in FIXTURE["expected_target"]]


def frame(pair, rotate):
    final_hour = DECISION_HOUR + (FIXTURE["interval_hours"] if rotate else 0)
    prices = [PRICE] * (final_hour + 2)
    prices[DECISION_HOUR - 2] = INSTRUMENTS[pair]["prior_close"]
    if rotate:
        prices[final_hour - 2] = INSTRUMENTS[pair]["rotation_prior_close"]
    raw = candles(prices, start=START)
    for column in ("open", "high", "low"):
        raw[column] = prices
    return raw


def order_side(side):
    return "buy" if side is PositionSide.LONG else "sell"


def rotation_of(case):
    return FIXTURE["rotation"] | case.get("rotation", {})


def replay_strategy(decisions, example=None, case=None):
    rotation = rotation_of(case or {})

    class CandlePortfolio(PortfolioStrategy):
        data = PortfolioData(history_bars=2, min_history_bars=2, include_holdings=True)
        schedule = IntervalSchedule(anchor=DECISION, interval=INTERVAL)
        can_short = True
        custom_leverage = FIXTURE["leverage"]
        # Positions opened before the rotation keep the leverage they were opened at.
        param_schedule = (
            [
                {
                    "start": (DECISION + HOUR).isoformat(),
                    "end": (ROTATION + HOUR).isoformat(),
                    "params": {"custom_leverage": case["rotation_leverage"]},
                }
            ]
            if case and "rotation_leverage" in case
            else []
        )

        async def compute_target(self, context):
            series = {pair: data["close"] for pair, data in context.price_data.items()}
            if example is not None:
                decision = staged_example(example, series)
                decisions.append(recorded(context, series, decision))
                return decision
            # The shared ranking step picks the slots; the weights stay this strategy's.
            selection = rank(
                [(pair, data.iloc[-1] / data.iloc[0]) for pair, data in series.items()],
                long_count=1,
                short_count=2,
            )
            rotated = context.data_through == ROTATION
            short_weight = FIXTURE["short_weight"]
            first_short = rotation["first_short_weight"] if rotated else short_weight
            long_weight = (
                rotation.get("long_weight", FIXTURE["long_weight"])
                if rotated
                else FIXTURE["long_weight"]
            )
            weights = tuple(
                PortfolioWeight(pair, side, weight)
                for (pair, side), weight in zip(
                    selection, (long_weight, first_short, short_weight), strict=True
                )
            )
            decision = TargetDecision.allocate(
                weights,
                cash_weight=rotation["cash_weight"] if rotated else FIXTURE["cash_weight"],
            )
            decisions.append(recorded(context, series, decision))
            return decision

    return CandlePortfolio


def staged_example(example, series):
    """Rank by the window's return, then allocate and scale with the shared steps."""
    selection = rank(
        [(pair, data.iloc[-1] / data.iloc[0]) for pair, data in series.items()],
        long_count=example["long_count"],
        short_count=example["short_count"],
    )
    volatility = example.get("volatility")
    weights = (
        equal_weights(selection)
        if volatility is None
        else inverse_volatility_weights(selection, volatility)
    )
    risk = example.get("risk")
    scale = 1.0 if risk is None else volatility_scale(risk["realized"], risk["target"])
    return staged_target(selection, weights, scale)


def recorded(context, series, decision):
    return (
        context.data_through,
        context.as_of,
        tuple(sorted((pair, list(closes)) for pair, closes in series.items())),
        {
            pair: (order_side(PositionSide(holding["side"])), holding["amount"])
            for pair, holding in context.holdings.items()
        },
        [(w.instrument_id, order_side(w.side), w.weight) for w in decision.weights],
        decision.cash_weight,
    )


def assert_example_decision(decisions, example):
    assert [d[0] for d in decisions] == [DECISION]
    assert decisions[0][4:] == (
        [tuple(slot) for slot in example["target"]],
        example["cash_weight"],
    )


def assert_decisions(observed, case):
    def closes(key):
        return tuple((pair, [inst[key], PRICE]) for pair, inst in INSTRUMENTS.items())

    expected = [
        (
            DECISION,
            DECISION - HOUR,
            closes("prior_close"),
            {},
            EXPECTED_TARGET,
            FIXTURE["cash_weight"],
        )
    ]
    if case.get("rotate"):
        expected.append(
            (
                ROTATION,
                ROTATION - HOUR,
                closes("rotation_prior_close"),
                {
                    pair: (side, amount)
                    for (pair, side, _), amount in zip(
                        EXPECTED_TARGET, case["backtest"], strict=True
                    )
                },
                [tuple(slot) for slot in rotation_of(case)["target"]],
                rotation_of(case)["cash_weight"],
            )
        )
    assert observed == expected


class History(HistoricalDataSource):
    def load_ohlcv_data(self, pair, timeframe):
        return self.frames[pair]


def assert_admitted_target(target, decision):
    at, signal_at, _, _, weights, cash = decision
    assert target.request.data_through == at
    assert target.request.signal_at == signal_at
    assert [(w.instrument_id, order_side(w.side), w.weight) for w in target.weights] == weights
    assert target.cash_weight == cash


async def backtest(case, tmp_path, run=None, example=None):
    capital, slippage = case["capital"], case["slippage"]
    rotate = case.get("rotate", False)
    decisions = []
    sessions = dict.fromkeys(PAIRS, "always_open")
    end = (ROTATION if rotate else DECISION) + HOUR
    source = History(
        start_date=START,
        end_date=end,
        data_dir=str(tmp_path),
        market_type="crypto",
        exchange="fixture",
        pair_session_map=sessions,
    )
    source.frames = {pair: frame(pair, rotate) for pair in PAIRS}
    engine = Backtester(
        START,
        end,
        [
            StrategyRun(
                "1h",
                list(PAIRS),
                replay_strategy(decisions, example, case),
                strategy_id=STRATEGY_ID,
            )
        ],
        data_dir=str(tmp_path),
        market_type="crypto",
        exchange="fixture",
        initial_capital=capital,
        settlement_currency="USDT",
        commission_rate=0,
        slippage_rate=slippage,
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
                quantity_step=FIXTURE["quantity_step"],
                min_quantity=FIXTURE["min_quantity"],
                min_notional=inst["min_notional"],
                rule_history=[
                    {
                        "effective_from": (START + entry["effective_hour"] * HOUR).isoformat(),
                        "observed_at": (START + entry["observed_hour"] * HOUR).isoformat(),
                        **{k: v for k, v in entry.items() if not k.endswith("_hour")},
                    }
                    for entry in case.get("history", {}).get(pair, [])
                ],
            )
            for pair, inst in INSTRUMENTS.items()
        ],
    )
    trades, _ = await engine.run_async()
    if run is not None:
        run.update(engine=engine, trades=trades)
    if example is None:
        assert_decisions(decisions, case)
    else:
        assert_example_decision(decisions, example)
    target = engine.strategy_map[(PAIRS[0], STRATEGY_ID)].portfolio_snapshot
    assert_admitted_target(target, decisions[-1])
    entries = sorted(
        (int(order.order_id), trade.pair, order)
        for trade in trades
        for order in trade.orders
        if order.tag == "portfolio_rebalance"
    )
    orders = {DECISION: [], ROTATION: []}
    for _, pair, order in entries:
        side = order_side(order.side)
        assert order.price == PRICE
        assert order.avg_price == pytest.approx(
            PRICE * (1 + slippage * (1 if side == "buy" else -1))
        )
        assert order.fees == 0
        reducing = order.position_effect in (PositionEffect.REDUCE, PositionEffect.CLOSE)
        orders[order.timestamp].append((pair, side, order.amount, reducing))
    state = await engine.repository.get_kv(f"portfolio.backtest.v1:{STRATEGY_ID}")
    return orders, state


class Venue(ReplayVenue):
    balance_currency = "USDT"

    def __init__(self, case):
        rotate = case.get("rotate", False)
        super().__init__(frame(PAIRS[0], rotate))
        self.frames = {pair: frame(pair, rotate) for pair in PAIRS}
        self.price_override = PRICE
        self.capital = case["capital"]
        self.slippage = case["slippage"]

    async def fetch_ohlcv(self, symbol, timeframe, limit=1000, since=None):
        data = self.frames[symbol]
        return data.loc[data.index <= self.now].tail(limit).copy()

    def round_amount_down(self, symbol, amount):
        step = Decimal(str(FIXTURE["quantity_step"]))
        return float(Decimal(str(amount)) // step * step)

    def get_min_order_quantity(self, symbol):
        return FIXTURE["min_quantity"]

    def get_min_notional_value(self, symbol):
        return INSTRUMENTS[symbol]["min_notional"]

    async def get_balance(self, **kwargs):
        used = sum(position.position_amount * PRICE for position in self.positions.values())
        costs = sum(abs(order.avg_price - PRICE) * order.exec_qty for order in self.orders.values())
        equity = self.capital - costs
        return {"USDT": AccountBalance(equity, equity, equity - used, used, 0)}

    async def create_order(self, symbol, side, order_type, amount, **kwargs):
        assert order_type == "MARKET"
        fill = PRICE * (1 + self.slippage * (1 if side.lower() == "buy" else -1))
        order = await super().create_order(
            symbol, side, order_type, amount, **(kwargs | {"price": fill})
        )
        order = replace(order, price=0)
        self.orders[order.client_order_id] = order
        return order


async def live(case, example=None):
    slippage = case["slippage"]
    decisions = []
    venue = Venue(case)
    venue.now = DECISION
    clock = FixedClock(DECISION)
    store = MemoryTradeStore()
    ledger = LivePositionLedger(store)
    coordinator = LiveExecutionCoordinator(
        venue,
        MemoryRepository(),
        LedgerFedSink(ledger, MemoryEventSink(), {STRATEGY_ID: 1}),
        clock=clock,
    )
    driver = LiveStrategyDriver(
        strategy_id=STRATEGY_ID,
        strategy_type=replay_strategy(decisions, example),
        params={},
        instrument_ids=PAIRS,
        capital_weight=1.0,
        requirements=StrategyDataRequirements(primary_timeframe="1h", required_history_bars=2),
    )
    order_book = LiveOrderBook(coordinator)

    def context():
        return LiveContext(venue.now, venue, order_book, True, store, ledger)

    await driver.start(context())
    plans = {DECISION: [], ROTATION: []}
    for cycle in (DECISION, ROTATION) if case.get("rotate") else (DECISION,):
        # Stay within each decision candle while the close/sync/open phases settle.
        for second in range(5):
            venue.now = cycle + timedelta(seconds=second)
            clock.set(venue.now)
            for command in await driver.on_candle_close(context()):
                assert await driver.prepare_portfolio_order(context(), command) is True
                intent = command.intent
                plans[cycle].append(
                    (
                        intent.symbol,
                        intent.side.value.lower(),
                        intent.amount,
                        intent.logical_risk is StrategyRisk.DECREASE,
                    )
                )
                await coordinator.submit(intent)
                assert await driver.portfolio_order_result(context(), command)

    if example is None:
        assert_decisions(decisions, case)
    else:
        assert_example_decision(decisions, example)
    assert [plan[:3] for batch in plans.values() for plan in batch] == [
        (o.symbol, o.side.value.lower(), o.orig_qty) for o in venue.orders.values()
    ]
    for order in venue.orders.values():
        assert order.exec_qty == order.orig_qty
        assert order.avg_price == pytest.approx(
            PRICE * (1 + slippage * (1 if order.side.value.lower() == "buy" else -1))
        )
    state = driver.operator_observation(context())["selection"]["last_rebalance"]
    if state and state.get("target"):
        assert_admitted_target(PortfolioTarget.parse(state["target"]), decisions[-1])
    held = {position.pair: position.current_amount for position in ledger.positions_of(STRATEGY_ID)}
    assert held == (state or {}).get("amounts", {})
    return plans, state


def assert_order_plan(path, case, orders, state, warnings):
    label = (path, case["capital"], case["slippage"], case.get("rotate", False))
    expected = []
    skipped = set()
    for (pair, side, _), amount in zip(EXPECTED_TARGET, case[path], strict=True):
        if amount is None:
            skipped.add(pair)
        else:
            expected.append((pair, side, amount, False))
    if skipped and not orders[DECISION]:
        assert not orders[ROTATION], label
        assert any("target/order below exchange minimum" in msg for msg in warnings), label
        if path == "live":
            assert state["reason"] == "target/order below exchange minimum for CCC/USDT:USDT"
            assert "amounts" not in state
        else:
            assert state is None
        return "before"

    assert orders[DECISION] == expected, label
    assert state["budget"] == case["capital"], label
    assert state["scale"] == 1.0, label
    assert set(state.get("skipped_minimum", {})) == skipped, label
    assert state["status"] == "COMPLETE", label
    if case.get("rotate"):
        assert orders[ROTATION] == [tuple(order) for order in FIXTURE["rotation"]["orders"]], label
        assert state["amounts"] == {PAIRS[0]: 1.2, PAIRS[1]: 2.4, PAIRS[3]: 106.8}, label
    else:
        assert not orders[ROTATION], label
        assert state["amounts"] == {p: amount for p, _, amount, _ in expected}, label
    return "after" if skipped else None


async def test_portfolio_decision_replay(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    observed_policies = set()
    for case in FIXTURE["cases"]:
        caplog.clear()
        orders, state = await backtest(case, tmp_path)
        backtest_policy = assert_order_plan("backtest", case, orders, state, caplog.messages)
        caplog.clear()
        orders, state = await live(case)
        live_policy = assert_order_plan("live", case, orders, state, caplog.messages)
        assert backtest_policy == live_policy, case
        if backtest_policy:
            observed_policies.add(backtest_policy)

    assert len(observed_policies) == 1, "minimum policy differs across cost cases"
    profile = os.environ.get("OHLRYN_REPLAY_MINIMUM_POLICY")
    if profile:
        assert observed_policies == {profile}


async def test_held_position_keeps_the_leverage_it_was_opened_at(tmp_path):
    """BBB's short was opened at 1x; the rotation raises the leverage to 2x.

    Its increase is paid at the 1x it is held at, so the 24 USDT left in the
    budget buys 2.4 rather than the 3.6 a 2x position would take. The Rust
    twin is `held_position_keeps_the_leverage_it_was_opened_at`.
    """
    case = FIXTURE["held_leverage"]
    orders, state = await backtest(case, tmp_path)
    assert orders[DECISION] == [
        (pair, side, amount, False)
        for (pair, side, _), amount in zip(EXPECTED_TARGET, case["backtest"], strict=True)
    ]
    assert orders[ROTATION] == [tuple(order) for order in case["rotation_orders"]]
    assert state["amounts"] == {PAIRS[3]: 230.4, PAIRS[1]: 3.6, PAIRS[0]: 2.4}
    assert state["status"] == "COMPLETE"


def test_live_refuses_the_leverage_change_a_held_position_needs():
    """A live account holds one leverage, so the schedule above never starts."""
    with pytest.raises(LiveConfigError, match="schedules custom_leverage"):
        LiveStrategyDriver(
            strategy_id=STRATEGY_ID,
            strategy_type=replay_strategy([], case=FIXTURE["held_leverage"]),
            params={},
            instrument_ids=PAIRS,
            capital_weight=1.0,
            requirements=StrategyDataRequirements(primary_timeframe="1h", required_history_bars=2),
        )


@pytest.mark.parametrize("example", FIXTURE["examples"], ids=lambda example: example["name"])
async def test_stage_examples_replay(example, tmp_path):
    """Each stage example, and each one-step swap, gives the same orders on every path."""
    case = {"capital": example["capital"], "slippage": 0.0}
    expected = [tuple(order) for order in example["orders"]]
    paths = (await backtest(case, tmp_path, example=example), await live(case, example))
    for orders, state in paths:
        assert orders == {DECISION: expected, ROTATION: []}, example["name"]
        assert state["status"] == "COMPLETE", example["name"]
        assert state["amounts"] == {pair: amount for pair, _, amount, _ in expected}


def artifact_rules(run):
    """(time, instrument, quantity_rule) of every published order that carries one."""
    from ohlryn.backtest.engine.artifact import _order_records, _ordered_trades

    trades = _ordered_trades(run["trades"])
    records = _order_records("run", trades, run["engine"])
    pairs = {f"run:trade:{index:08d}": trade.pair for index, trade in enumerate(trades)}
    return [
        (record["timestamp"], pairs[record["trade_id"]], record.get("quantity_rule"))
        for record in records
    ], trades


def native_rules(trades, instruments):
    """The same fills as the native engine hands them over, through its publisher."""
    from ohlryn.backtest.native_provider import _order_records

    native = [
        {
            "pair": trade.pair,
            "orders": [
                {
                    "timestamp": int(order.timestamp.timestamp() * 1000),
                    "order_id": int(order.order_id),
                    "tag": order.tag,
                    "effect": order.position_effect.value,
                    "requested_price": order.price,
                    "price": order.avg_price,
                    "amount": order.amount,
                    "realized_pnl": order.realized_pnl,
                    "fees": order.fees,
                    "slippage": order.slippage,
                }
                for order in trade.orders
            ],
        }
        for trade in trades
    ]
    pairs = {f"run:trade:{index:08d}": trade["pair"] for index, trade in enumerate(native)}
    return [
        (record["timestamp"], pairs[record["trade_id"]], record.get("quantity_rule"))
        for record in _order_records("run", native, instruments)
    ]


async def test_rule_history_applies_the_rule_in_force_at_each_order(tmp_path):
    """A rule that starts later is not used early; one in force is, whenever it was seen.

    Every portfolio order of the run artifact says which rule it was sized by, so
    an order placed before the history begins reads as unknown and substituted.
    """
    case = FIXTURE["rule_history"]
    aaa, bbb, ccc, ddd = PAIRS

    def hour(n):
        return (START + n * HOUR).isoformat()

    def rule(source, effective=None, observed=None, *, missing=False, step=0.001, notional):
        return {
            "source": source,
            "missing": missing,
            "effective_from": None if effective is None else hour(effective),
            "observed_at": None if observed is None else hour(observed),
            "quantity_step": step,
            "min_quantity": step,
            "min_notional": notional,
        }

    run = {}
    orders, state = await backtest(case, tmp_path, run)
    assert orders[DECISION] == [tuple(order) for order in case["orders"]]
    assert orders[ROTATION] == [tuple(order) for order in case["rotation_orders"]]
    # The 20 USDT minimum is in force at the rotation. CCC's 12 USDT short still
    # closes: a reduce-only order is exempt from it.
    assert state["amounts"] == {aaa: 1.0, bbb: 2.4, ddd: 106.8}
    assert state["skipped_minimum"] == {}
    assert state["status"] == "COMPLETE"

    published, trades = artifact_rules(run)
    decided, rotated = (
        (when.isoformat().replace("+00:00", ".000000Z")) for when in (DECISION, ROTATION)
    )
    # Instruments without a history keep the record they had: no field. Nor
    # does the run's final close, which is not a portfolio order.
    assert {item[2] for item in published if item[0] not in (decided, rotated)} == {None}
    assert sorted(
        (item for item in published if item[0] in (decided, rotated)),
        key=lambda item: item[:2],
    ) == [
        (decided, aaa, rule("history", 0, 30, notional=5.0)),
        (decided, bbb, None),
        # CCC's only entry starts after this decision: its rule then is unknown
        # and the fixed one stood in rather than the later 20 USDT minimum.
        (decided, ccc, rule("fixed", missing=True, notional=INSTRUMENTS[ccc]["min_notional"])),
        (rotated, aaa, rule("history", 40, 40, step=1.0, notional=5.0)),
        (rotated, aaa, rule("history", 40, 40, step=1.0, notional=5.0)),
        (rotated, bbb, None),
        (rotated, ccc, rule("history", 50, 50, notional=20.0)),
        (rotated, ddd, None),
    ]
    instruments = {pair: run["engine"].executor.instrument(pair) for pair in PAIRS}
    assert native_rules(trades, instruments) == published

    plain = {}
    await backtest(FIXTURE["cases"][4], tmp_path, plain)
    assert all(item[2] is None for item in artifact_rules(plain)[0])

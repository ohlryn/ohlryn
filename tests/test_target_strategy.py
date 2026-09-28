from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

from ohlryn.models.trade import PositionSide
from ohlryn.strategy import (
    IntervalSchedule,
    PortfolioData,
    PortfolioStrategy,
    PortfolioWeight,
    TargetDecision,
)
from ohlryn.strategy.portfolio import prepare_portfolio_target
from tests._live_driver_fixtures import MemoryTradeStore
from tests.test_candle_portfolio_request import frames

NOW = datetime(2026, 9, 22, tzinfo=UTC)


class Momentum(PortfolioStrategy):
    investment = 0.8
    data = PortfolioData(history_bars=3, min_history_bars=2)
    schedule = IntervalSchedule(anchor=NOW, interval=timedelta(days=14))

    async def compute_target(self, context):
        self.calls.append(context)
        assert all(
            frame.index.max() < context.data_through for frame in context.price_data.values()
        )
        return TargetDecision.allocate(
            (
                PortfolioWeight("A", PositionSide.LONG, context.params["investment"] * 0.75),
                PortfolioWeight("B", PositionSide.SHORT, context.params["investment"] * 0.25),
            ),
            cash_weight=1 - context.params["investment"],
        )


def strategy(cls=Momentum, store=None):
    data = frames()
    instance = cls(
        "1d",
        SimpleNamespace(),
        SimpleNamespace(
            get_analyzed_dataframe=lambda pair, timeframe, through: data[pair].loc[
                data[pair].index < through
            ]
        ),
        store or MemoryTradeStore(),
    )
    instance.strategy_id = "test"
    instance.calls = []
    return instance


async def test_strategy_controls_unequal_weights_and_cash_and_reuses_cycle():
    s = strategy()
    target = await prepare_portfolio_target(s, NOW, ("A", "B"), capital_weight=0.95)
    assert [w.weight for w in target.weights] == pytest.approx([0.6, 0.2])
    assert target.cash_weight == pytest.approx(0.2)
    assert (
        await prepare_portfolio_target(s, NOW + timedelta(days=1), ("A", "B"), capital_weight=0.95)
        == target
    )
    assert len(s.calls) == 1
    restarted = strategy(store=s.repository)
    assert await prepare_portfolio_target(restarted, NOW, ("A", "B"), capital_weight=0.95) == target
    assert restarted.calls == []


async def test_keep_cash_and_unavailable_have_distinct_durable_meanings():
    class Choice(Momentum):
        choice = "keep"

        async def compute_target(self, context):
            self.calls.append(context)
            return {
                "keep": TargetDecision.keep,
                "cash": TargetDecision.cash,
                "unavailable": lambda: TargetDecision.unavailable("missing prices"),
            }[self.choice]()

    s = strategy(Choice)
    assert await prepare_portfolio_target(s, NOW, ("A", "B")) is None
    assert await prepare_portfolio_target(s, NOW + timedelta(days=1), ("A", "B")) is None
    restarted = strategy(Choice, s.repository)
    assert await prepare_portfolio_target(restarted, NOW, ("A", "B")) is None
    assert restarted.calls == []
    s = strategy(Choice)
    s.choice = "cash"
    target = await prepare_portfolio_target(s, NOW, ("A", "B"))
    assert target.weights == () and target.cash_weight == 1
    s = strategy(Choice)
    s.choice = "unavailable"
    from ohlryn.strategy import PortfolioTargetError

    with pytest.raises(PortfolioTargetError, match="missing prices"):
        await prepare_portfolio_target(s, NOW, ("A", "B"))
    assert await s.repository.get_kv("portfolio.target.v1:test") is None


async def test_holdings_decision_is_restored_after_execution_without_recalculating():
    class Turnover(Momentum):
        data = PortfolioData(history_bars=3, min_history_bars=2, include_holdings=True)

        async def compute_target(self, context):
            self.calls.append(context)
            side = PositionSide.LONG if context.holdings["A"]["amount"] > 2 else PositionSide.SHORT
            return TargetDecision.allocate(
                (PortfolioWeight("A", side, 0.7),), cash_weight=0.3, state={"previous": "A"}
            )

    s = strategy(Turnover)
    target = await prepare_portfolio_target(s, NOW, ("A", "B"), holdings={"A": {"amount": 3}})
    restarted = strategy(Turnover, s.repository)
    restored = await prepare_portfolio_target(
        restarted, NOW, ("A", "B"), holdings={"A": {"amount": 1}}
    )
    assert restored == target and not restarted.calls
    assert restored.decision_inputs["holdings"]["A"]["amount"] == 3
    with pytest.raises(TypeError):
        s.calls[0].holdings["A"]["amount"] = 6


async def test_instance_only_override_waits_for_the_next_cycle_and_context_is_detached():
    s = strategy()
    s._configured_parameter_keys = ("extra",)
    s.extra = {"limit": [2]}
    target = await prepare_portfolio_target(s, NOW, ("A", "B"))
    with pytest.raises(TypeError):
        s.calls[0].params["extra"]["limit"][0] = 8
    restarted = strategy(store=s.repository)
    restarted._configured_parameter_keys = ("extra",)
    restarted.extra = {"limit": [3]}
    assert await prepare_portfolio_target(restarted, NOW, ("A", "B")) == target
    assert restarted.calls == []


def test_month_end_and_explicit_schedules_preserve_off_day_preview():
    from ohlryn.strategy import DateSchedule, MonthEndSchedule

    month = MonthEndSchedule(timezone="Asia/Seoul")
    start, end = month.window(datetime(2026, 9, 22, tzinfo=UTC))
    assert start.isoformat() == "2026-08-31T00:00:00+09:00"
    assert end.isoformat() == "2026-09-30T00:00:00+09:00"
    dates = DateSchedule((NOW, NOW + timedelta(days=9), NOW + timedelta(days=25)))
    assert dates.window(NOW + timedelta(days=3)) == (NOW, NOW + timedelta(days=9))


async def test_declared_auxiliary_data_is_cut_off_and_not_reread_mid_cycle():
    class Macro(Momentum):
        data = PortfolioData(history_bars=3, min_history_bars=2, additional_data=(("INDEX", "1d"),))

        async def compute_target(self, context):
            self.calls.append(context)
            assert context.additional_data[("INDEX", "1d")].index.max() < NOW
            return TargetDecision.cash()

    s = strategy(Macro)
    data = frames()["A"]
    original = s.dp.get_analyzed_dataframe
    s.dp.get_analyzed_dataframe = lambda pair, tf, through: (
        data if pair == "INDEX" else original(pair, tf, through)
    )
    target = await prepare_portfolio_target(s, NOW, ("A", "B"))
    s.calls[0].additional_data[("INDEX", "1d")].iloc[0, 0] = 999
    assert data.iloc[0, 0] != 999
    restarted = strategy(Macro, s.repository)
    restarted.dp = s.dp
    data.loc[NOW - timedelta(days=1), "close"] = 40
    assert await prepare_portfolio_target(restarted, NOW, ("A", "B")) == target
    assert restarted.calls == []
    assert target.cash_weight == 1


async def test_a_universe_refresh_waits_for_the_next_rebalance():
    s = strategy()
    original = s.dp.get_analyzed_dataframe
    reads = []

    def read(pair, tf, through):
        reads.append(pair)
        return original("A" if pair == "C" else pair, tf, through)

    s.dp.get_analyzed_dataframe = read
    target = await prepare_portfolio_target(s, NOW, ("A", "B"))
    assert len(s.calls) == 1
    # The same process refreshes its universe hourly; a new listing arrives.
    reads.clear()
    mid = await prepare_portfolio_target(s, NOW + timedelta(days=13), ("A", "B", "C"))
    assert mid == target
    assert len(s.calls) == 1 and reads == []
    s.dp.get_analyzed_dataframe = lambda pair, tf, through: read(pair, tf, through).set_axis(
        read(pair, tf, through).index + timedelta(days=14)
    )
    decided = await prepare_portfolio_target(s, NOW + timedelta(days=14), ("A", "B", "C"))
    assert len(s.calls) == 2
    assert decided.request.signal_at == target.request.signal_at + timedelta(days=14)


async def test_kept_cycle_restores_preview_and_target_metadata_is_immutable():
    class Keeping(Momentum):
        async def compute_target(self, context):
            if context.data_through > NOW:
                return TargetDecision.keep()
            return await super().compute_target(context)

    s = strategy(Keeping)
    target = await prepare_portfolio_target(s, NOW, ("A", "B"))
    # Metadata cannot change either the live object or its durable identity.
    document = target.document()
    document["decision_inputs"]["params"]["investment"] = 0.1
    assert target.document()["decision_inputs"]["params"]["investment"] == 0.8
    with pytest.raises(TypeError):
        target.decision_inputs["params"]["investment"] = 0.1
    # Next cycle gets new completed input, then explicitly keeps the last target.
    original = s.dp.get_analyzed_dataframe
    s.dp.get_analyzed_dataframe = lambda pair, tf, through: original(pair, tf, through).set_axis(
        original(pair, tf, through).index + timedelta(days=14)
    )
    assert await prepare_portfolio_target(s, NOW + timedelta(days=14), ("A", "B")) is None
    restarted = strategy(Keeping, s.repository)
    restarted.dp = s.dp
    assert await prepare_portfolio_target(restarted, NOW + timedelta(days=14), ("A", "B")) is None
    assert restarted.portfolio_snapshot == target


async def test_a_kept_cycle_survives_a_universe_change_without_deciding_again():
    class Keeping(Momentum):
        async def compute_target(self, context):
            if context.data_through > NOW:
                return TargetDecision.keep()
            return await super().compute_target(context)

    s = strategy(Keeping)
    target = await prepare_portfolio_target(s, NOW, ("A", "B"))
    original = s.dp.get_analyzed_dataframe
    s.dp.get_analyzed_dataframe = lambda pair, tf, through: original(pair, tf, through).set_axis(
        original(pair, tf, through).index + timedelta(days=14)
    )
    assert await prepare_portfolio_target(s, NOW + timedelta(days=14), ("A", "B")) is None
    restarted = strategy(Keeping, s.repository)
    restarted.dp = SimpleNamespace(
        get_analyzed_dataframe=lambda pair, tf, through: pytest.fail(f"read {pair} mid-cycle")
    )
    later = NOW + timedelta(days=20)
    assert await prepare_portfolio_target(restarted, later, ("A", "B", "C")) is None
    assert restarted._portfolio_kept is True
    assert restarted.portfolio_snapshot == target
    assert restarted.calls == []


async def test_a_kept_cycle_still_stops_when_a_held_instrument_leaves_the_universe():
    from ohlryn.strategy import PortfolioTargetError

    class Keeping(Momentum):
        async def compute_target(self, context):
            if context.data_through > NOW:
                return TargetDecision.keep()
            return await super().compute_target(context)

    s = strategy(Keeping)
    await prepare_portfolio_target(s, NOW, ("A", "B"))
    original = s.dp.get_analyzed_dataframe
    s.dp.get_analyzed_dataframe = lambda pair, tf, through: original(pair, tf, through).set_axis(
        original(pair, tf, through).index + timedelta(days=14)
    )
    assert await prepare_portfolio_target(s, NOW + timedelta(days=14), ("A", "B")) is None
    # B is still held by the kept target; a transaction still in progress would
    # otherwise go on to order an instrument the venue no longer trades.
    restarted = strategy(Keeping, s.repository)
    with pytest.raises(PortfolioTargetError, match="outside the analyzed universe"):
        await prepare_portfolio_target(restarted, NOW + timedelta(days=20), ("A",))


async def test_local_calendar_boundary_reads_latest_closed_utc_candle():
    from ohlryn.strategy import MonthEndSchedule

    s = strategy()
    s.schedule = MonthEndSchedule("Asia/Seoul")
    now = datetime(2026, 9, 30, 0, tzinfo=__import__("zoneinfo").ZoneInfo("Asia/Seoul"))
    data = frames()
    for f in data.values():
        f.index += timedelta(days=7)
    s.dp.get_analyzed_dataframe = lambda pair, tf, through: data[pair]
    target = await prepare_portfolio_target(s, now, ("A", "B"))
    assert target is not None
    assert target.request.signal_at == datetime(2026, 9, 28, tzinfo=UTC)


async def test_pure_target_strategy_runs_through_live_driver_and_restart(monkeypatch):
    import tests.test_live_portfolio as live

    class Pure(PortfolioStrategy):
        data = PortfolioData(history_bars=3)
        schedule = IntervalSchedule(live.candles().index[-1].to_pydatetime(), timedelta(days=1))

        async def compute_target(self, context):
            return TargetDecision.allocate(
                (
                    PortfolioWeight(live.PAIRS[0], PositionSide.LONG, 0.6),
                    PortfolioWeight(live.PAIRS[1], PositionSide.SHORT, 0.2),
                ),
                cash_weight=0.2,
            )

    monkeypatch.setattr(live, "PortfolioStrategy", Pure)
    run = live.Run()
    await run.start()
    for _ in range(10):
        await run.tick()
    assert run.driver._portfolio.state["status"] == "COMPLETE"
    assert len(run.ledger.positions_of("portfolio")) == 2
    assert sum(
        p.current_amount * 100 for p in run.ledger.positions_of("portfolio")
    ) == pytest.approx(2000 * 0.95 * 0.8)
    restarted = live.Run(run.venue, store=run.store, repository=run.coordinator._repository)
    await restarted.start()
    assert await restarted.tick() == ()


@pytest.mark.parametrize(
    ("entry_cost", "returns", "expected"),
    [
        (0.0, (0.2, 0.02), {"A", "B"}),
        (0.03, (0.2, 0.02), {"A"}),
        (0.0, (-0.2, -0.02), set()),
    ],
)
async def test_momentum_can_vary_slots_weights_and_cash_using_turnover_cost(
    entry_cost, returns, expected
):
    class CostAwareMomentum(Momentum):
        data = PortfolioData(history_bars=3, min_history_bars=2, include_holdings=True)
        entry_cost = 0.0

        async def compute_target(self, context):
            scores = {
                pair: float(frame.close.iloc[-1] / frame.close.iloc[0] - 1)
                - (0 if pair in context.holdings else context.params["entry_cost"])
                for pair, frame in context.price_data.items()
            }
            selected = {pair: score for pair, score in scores.items() if score > 0}
            if not selected:
                return TargetDecision.cash()
            total = sum(selected.values())
            invested = context.params["investment"]
            return TargetDecision.allocate(
                tuple(
                    PortfolioWeight(pair, PositionSide.LONG, invested * score / total)
                    for pair, score in selected.items()
                ),
                cash_weight=1 - invested,
            )

    s = strategy(CostAwareMomentum)
    s.entry_cost = entry_cost
    inputs = frames()
    for pair, momentum in zip(("A", "B"), returns, strict=True):
        inputs[pair]["close"] = 10.0
        inputs[pair].loc[NOW - timedelta(days=1), "close"] = 10 * (1 + momentum)
    s.dp.get_analyzed_dataframe = lambda pair, tf, through: inputs[pair].loc[
        inputs[pair].index < through
    ]
    target = await prepare_portfolio_target(
        s, NOW, ("A", "B"), capital_weight=0.95, holdings={"A": {"amount": 3}}
    )
    assert {weight.instrument_id for weight in target.weights} == expected
    assert target.cash_weight == pytest.approx(0.2 if expected else 1.0)
    if len(expected) == 2:
        assert target.weights[0].weight / target.weights[1].weight == pytest.approx(10)


@pytest.mark.parametrize(("include_holdings", "decisions"), [(False, 2), (True, 4)])
async def test_a_backtest_asks_a_failed_decision_again_only_at_the_next_rebalance(
    include_holdings, decisions
):
    from ohlryn.backtest.engine.portfolio import rebalance_portfolios

    class Unavailable(Momentum):
        data = PortfolioData(history_bars=3, min_history_bars=2, include_holdings=include_holdings)

        async def compute_target(self, context):
            self.calls.append(context)
            return TargetDecision.unavailable("no positive weights")

    s = strategy(Unavailable)
    dates = pd.date_range(NOW - timedelta(days=5), periods=20, tz="UTC")
    longer = {pair: pd.DataFrame({"close": 10.0}, index=dates) for pair in ("A", "B")}
    s.dp.get_analyzed_dataframe = lambda pair, tf, through: longer[pair].loc[
        longer[pair].index < through
    ]
    engine = SimpleNamespace(
        strategy_runs=[SimpleNamespace(strategy_id="test", pairs=("A", "B"), capital_weight=1.0)],
        strategy_map={("A", "test"): s, ("B", "test"): s},
        executor=SimpleNamespace(get_all_positions=lambda: []),
        portfolio_undecided_until={},
    )

    # Nothing the decision reads changes inside the cycle, so without holdings
    # the second day would fail the same way; the next cycle is asked again.
    for now in (NOW, NOW + timedelta(days=1), NOW + timedelta(days=2), NOW + timedelta(days=14)):
        await rebalance_portfolios(engine, now, {}, {}, {}, set())

    assert len(s.calls) == decisions


async def test_a_strategy_writing_to_its_window_leaves_the_published_frame_alone():
    class Writer(Momentum):
        async def compute_target(self, context):
            frame = context.price_data["A"]
            frame.iloc[-1, frame.columns.get_loc("close")] = -1.0
            frame["scratch"] = 1
            return await super().compute_target(context)

    s = strategy(Writer)
    published = s.dp.get_analyzed_dataframe("A", "1d", NOW).copy()
    await prepare_portfolio_target(s, NOW, ("A", "B"))

    pd.testing.assert_frame_equal(s.dp.get_analyzed_dataframe("A", "1d", NOW), published)

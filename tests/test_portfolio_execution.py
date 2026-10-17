"""A portfolio strategy's ``execution`` declaration: what it accepts, and who reads it."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import pytest
from _engine_backtest import _EPOCH, _VENUE, _frame, _FrameDataSource
from _live_driver_fixtures import MemoryTradeStore

from ohlryn.models.trade import PositionSide
from ohlryn.strategy import (
    IntervalSchedule,
    LimitLadder,
    MarketOrders,
    PortfolioData,
    PortfolioStrategy,
    TargetDecision,
)
from ohlryn.strategy.portfolio import PortfolioTargetError, PortfolioWeight
from ohlryn.strategy.portfolio_execution import portfolio_execution


def test_a_ladder_takes_its_defaults_field_by_field():
    assert LimitLadder() == LimitLadder((10.0, 30.0, 50.0), 60)
    assert LimitLadder(requote_seconds=30) == LimitLadder((10.0, 30.0, 50.0), 30)
    stated = LimitLadder(offset_steps_bps=[15, 45])
    assert stated == LimitLadder((15.0, 45.0), 60)
    assert stated.ceiling_bps == 45.0


@pytest.mark.parametrize(
    "steps", [(), (0,), (10, 10_000), ("10",), 30, (30, 10), (10, 30, 30), (10, True)]
)
def test_a_ladder_that_does_not_widen_is_refused(steps):
    with pytest.raises(PortfolioTargetError, match="offset_steps_bps must be a non-empty"):
        LimitLadder(offset_steps_bps=steps)


@pytest.mark.parametrize("seconds", [0, 1.5, True])
def test_a_ladder_needs_a_whole_number_of_seconds(seconds):
    with pytest.raises(PortfolioTargetError, match="requote_seconds must be a positive integer"):
        LimitLadder(requote_seconds=seconds)


def test_a_strategy_that_declares_nothing_sends_at_market():
    class Undeclared:
        pass

    assert portfolio_execution(Undeclared()) == MarketOrders()
    with pytest.raises(PortfolioTargetError, match="must be MarketOrders"):
        portfolio_execution(type("Misspelt", (), {"execution": {"offset_steps_bps": [10]}})())


def _request(execution):
    from test_candle_portfolio_request import CandleStrategy, frames

    strategy = CandleStrategy(MemoryTradeStore(), frames())
    if execution is not None:
        strategy.execution = execution
    return strategy.portfolio_request(datetime(2026, 9, 22, tzinfo=UTC), ("A", "B"))


def test_the_ladder_is_part_of_the_target_and_market_orders_are_not():
    undeclared = _request(None)

    # Declaring the default keeps the identity a strategy had before it could.
    assert _request(MarketOrders()) == undeclared
    laddered = _request(LimitLadder())
    assert laddered.revision != undeclared.revision
    assert _request(LimitLadder()) == laddered
    assert _request(LimitLadder(requote_seconds=30)).revision != laddered.revision
    assert _request(LimitLadder(offset_steps_bps=(10, 30))).revision != laddered.revision


def test_an_execution_computed_from_a_parameter_is_read_from_the_instance():
    from test_candle_portfolio_request import CandleStrategy, frames

    class Chosen(CandleStrategy):
        # As `data` and `schedule` may be: one class, a ladder per bot document.
        limit_ladder = False

        @property
        def execution(self):
            return LimitLadder() if self.limit_ladder else MarketOrders()

    now = datetime(2026, 9, 22, tzinfo=UTC)
    at_market = Chosen(MemoryTradeStore(), frames())
    laddered = Chosen(MemoryTradeStore(), frames())
    laddered.limit_ladder = True

    assert portfolio_execution(at_market) == MarketOrders()
    assert portfolio_execution(laddered) == LimitLadder()
    assert (
        laddered.portfolio_request(now, ("A", "B")).revision
        != at_market.portfolio_request(now, ("A", "B")).revision
    )


_PAIRS = ("AAA/USDT:USDT", "BBB/USDT:USDT")


def _holder(execution):
    class Holder(PortfolioStrategy):
        """Holds the first pair long, every cycle."""

        data = PortfolioData(history_bars=2, min_history_bars=2, long_count=1)
        schedule = IntervalSchedule(_EPOCH, timedelta(hours=4))

        async def compute_target(self, context):
            return TargetDecision.allocate(
                (PortfolioWeight(_PAIRS[0], PositionSide.LONG, 0.5),), cash_weight=0.5
            )

    Holder.execution = execution
    return Holder


def _chosen_holder():
    class Chosen(_holder(None)):
        limit_ladder = False

        @property
        def execution(self):
            return LimitLadder() if self.limit_ladder else MarketOrders()

    return Chosen


def _backtest(execution, *, slippage, params=None, strategy=None):
    from ohlryn.backtest.engine.loop import Backtester, StrategyRun

    hours = 12
    frames = {
        pair: _frame([100.0 + 3 * math.sin(hour + shift) for hour in range(hours)])
        for shift, pair in enumerate(_PAIRS)
    }
    sessions = dict.fromkeys(_PAIRS, "always_open")
    source = _FrameDataSource(
        frames[_PAIRS[0]],
        pair_frames=frames,
        start_date=_EPOCH,
        end_date=_EPOCH + timedelta(hours=hours),
        data_dir="/nonexistent",
        market_type="crypto",
        exchange=_VENUE,
        pair_session_map=sessions,
    )
    engine = Backtester(
        _EPOCH,
        _EPOCH + timedelta(hours=hours),
        [
            StrategyRun(
                "1h",
                list(_PAIRS),
                strategy or _holder(execution),
                strategy_params=params,
                strategy_id="holder",
            )
        ],
        data_dir="/nonexistent",
        market_type="crypto",
        exchange=_VENUE,
        initial_capital=1_000.0,
        commission_rate=0.001,
        slippage_rate=slippage,
        margin_mode="cross",
        maintenance_margin_rate=0.01,
        apply_funding_fee=False,
        pair_session_map=sessions,
        data_provider=source,
    )
    trades, _ = engine.run()
    return [(t.pair, t.entry_date, t.entry_price, t.current_amount) for t in trades]


def test_a_ladder_fills_as_market_orders_do_inside_its_ceiling():
    market = _backtest(MarketOrders(), slippage=0.002)

    assert market
    # 20 bps of modelled slippage is inside a 50 bps ceiling: the same fills.
    assert _backtest(LimitLadder(), slippage=0.002) == market


def test_a_ladder_does_not_fill_past_its_ceiling():
    # 80 bps of modelled slippage: a market order pays it, a limit at 50 bps never fills.
    assert _backtest(MarketOrders(), slippage=0.008)
    assert _backtest(LimitLadder(), slippage=0.008) == []
    assert _backtest(LimitLadder(offset_steps_bps=(10, 100)), slippage=0.008)


def test_a_backtest_reads_the_execution_its_parameters_choose():
    chosen = _chosen_holder()

    at_market = _backtest(None, slippage=0.008, strategy=chosen, params={"limit_ladder": False})
    assert at_market == _backtest(MarketOrders(), slippage=0.008)
    assert _backtest(None, slippage=0.008, strategy=chosen, params={"limit_ladder": True}) == []


def _scheduled(flip):
    class Scheduled(_chosen_holder()):
        param_schedule = [
            {
                "start": (_EPOCH + timedelta(hours=6)).isoformat(),
                "end": (_EPOCH + timedelta(hours=12)).isoformat(),
                "params": {"limit_ladder": flip},
            }
        ]

    return Scheduled


def test_a_schedule_that_would_move_the_execution_is_refused():
    # Live reads it once and quotes every cycle on that ladder; the backtest
    # would read it per window. One holds for the whole schedule.
    with pytest.raises(PortfolioTargetError, match="schedule window 0 changes the portfolio"):
        _backtest(None, slippage=0.002, strategy=_scheduled(True))
    assert _backtest(None, slippage=0.002, strategy=_scheduled(False)) == _backtest(
        MarketOrders(), slippage=0.002
    )


def test_a_backtest_refuses_a_declaration_it_cannot_read_before_it_trades():
    with pytest.raises(PortfolioTargetError, match="must be MarketOrders"):
        _backtest(LimitLadder, slippage=0.002)


def test_the_rust_portfolio_stage_resolves_a_ladder_and_refuses_schedule_changes():
    from types import SimpleNamespace

    from ohlryn.backtest.native_provider import BackendError, NativeBackend, _portfolio_execution

    provider = object.__new__(NativeBackend)
    provider._native = SimpleNamespace(native_portfolio_rebalance_enable=lambda name, params: True)
    laddered = SimpleNamespace(portfolio_rebalance_enable=True, execution=LimitLadder())

    provider._require_same_portfolio_mode("Holder", {}, laddered)
    assert _portfolio_execution(laddered) == {
        "include_unrealized": True,
        "limit_ceiling_bps": 50.0,
    }
    provider._require_same_portfolio_mode(
        "Holder", {}, SimpleNamespace(portfolio_rebalance_enable=True)
    )
    # Nor run at market for the windows a schedule would put on a ladder.
    with pytest.raises(BackendError, match="schedule window 0 changes"):
        provider._require_same_portfolio_mode("Holder", {}, object.__new__(_scheduled(True)))

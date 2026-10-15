"""History a strategy is served from before the run window."""

from __future__ import annotations

from datetime import timedelta

import pytest
from _engine_backtest import (
    _EPOCH,
    _PAIR,
    _TIMEFRAME,
    StrategyRun,
    _build,
    _RecordingStrategy,
)

from ohlryn.backtest.engine.sessions import strategy_history_start, warmup_start
from ohlryn.calendar import CalendarId
from ohlryn.strategy.capabilities import RetiredDeclarationError


def _run_asking(required_history_bars, **overrides):
    return StrategyRun(
        timeframe=overrides.pop("timeframe", _TIMEFRAME),
        pairs=overrides.pop("pairs", [_PAIR]),
        strategy_cls=overrides.pop("strategy_cls", _RecordingStrategy),
        strategy_id=overrides.pop("strategy_id", "example"),
        required_history_bars=required_history_bars,
        **overrides,
    )


def test_the_history_setting_hands_the_strategy_history_from_before_the_run():
    # Indicators need candles the run window does not contain. What matters is
    # that the strategy receives them, not that a field was assigned: the run
    # itself still begins where it says, and still trades from there. Above the
    # default so the setting, and not the default, is what reached that far.
    engine = _build(
        _RecordingStrategy,
        [100.0] * 1510,
        frame_start_offset=-1504,
        strategy_runs=[_run_asking(1500)],
    )
    _trades, equity = engine.run()
    strategy = engine.strategy_map[(_PAIR, "example")]

    assert engine.start_date == _EPOCH
    assert min(strategy.seen_first) == _EPOCH - timedelta(hours=1500)
    # The extra history is for computing on, not for trading over: the recorded
    # timeline still opens at the run's own start.
    assert equity.index[0].to_pydatetime() == _EPOCH


def test_a_setting_under_the_default_is_the_history_served():
    # A declaration is the target as stated. The candles reach back past it,
    # and the default 1000 would reach further still; neither is served.
    engine = _build(
        _RecordingStrategy,
        [100.0] * 1210,
        frame_start_offset=-1204,
        strategy_runs=[_run_asking(80)],
    )
    engine.run()
    strategy = engine.strategy_map[(_PAIR, "example")]

    assert min(strategy.seen_first) == _EPOCH - timedelta(hours=80)


def test_nothing_declared_is_served_the_default():
    run = StrategyRun(
        timeframe=_TIMEFRAME, pairs=[_PAIR], strategy_cls=_RecordingStrategy, strategy_id="example"
    )
    engine = _build(
        _RecordingStrategy,
        [100.0] * 1210,
        frame_start_offset=-1204,
        strategy_runs=[run],
    )
    engine.run()
    strategy = engine.strategy_map[(_PAIR, "example")]

    assert min(strategy.seen_first) == _EPOCH - timedelta(hours=1000)


def test_a_stated_zero_is_served_no_history_before_the_run():
    engine = _build(
        _RecordingStrategy,
        [100.0] * 1210,
        frame_start_offset=-1204,
        strategy_runs=[_run_asking(0)],
    )
    engine.run()
    strategy = engine.strategy_map[(_PAIR, "example")]

    assert min(strategy.seen_first) == _EPOCH


def test_default_warmup_accepts_a_normal_leading_shortfall():
    engine = _build(_RecordingStrategy, [100.0] * 16, frame_start_offset=-12)
    engine.run()
    strategy = engine.strategy_map[(_PAIR, "example")]

    assert min(strategy.seen_first) == _EPOCH - timedelta(hours=12)


def test_a_warmup_is_counted_in_bars_of_the_timeframe_it_runs_on():
    # A thousand bars is a thousand of the declared timeframe. Reading it as
    # a fixed duration would starve every timeframe but one.
    # Enough candles that the frame reaches past the run start at either step.
    hourly = _build(_RecordingStrategy, [100.0] * 4010, frame_start_offset=-4004)
    four_hourly = _build(
        _RecordingStrategy, [100.0] * 1010, frame_start_offset=-4004, timeframe="4h"
    )
    hourly.run()
    four_hourly.run()

    def earliest(engine):
        return min(engine.strategy_map[(_PAIR, "example")].seen_first)

    assert earliest(hourly) == _EPOCH - timedelta(hours=1000)
    assert earliest(four_hourly) == _EPOCH - timedelta(hours=4000)


def test_the_longest_warmup_in_a_run_governs_the_window():
    # One shared source serves every strategy, so the window has to satisfy the
    # hungriest of them; taking the last or the smallest starves the others.
    engine = _build(
        _RecordingStrategy,
        [100.0] * 2604,
        frame_start_offset=-2600,
        strategy_runs=[
            _run_asking(2500, pairs=["AAA/USDT"], strategy_id="hungry"),
            _run_asking(0, pairs=["BBB/USDT"], strategy_id="modest"),
        ],
    )

    engine.run()

    assert engine.start_date == _EPOCH
    modest = engine.strategy_map[("BBB/USDT", "modest")]
    # The strategy that asked for less is served the longer history too, which
    # is the consequence of one window rather than one per strategy.
    assert min(modest.seen_first) == _EPOCH - timedelta(hours=2500)


class _DeclaresItsOwnWarmup(_RecordingStrategy):
    warmup_bars = 2500


def test_a_strategy_declaring_warmup_bars_is_refused_with_where_it_moved():
    # The engine no longer reads the attribute. Running anyway would load the
    # history the settings ask for while the source reads as though 2500 bars
    # decided it -- the disagreement this refusal exists to end.
    with pytest.raises(RetiredDeclarationError, match="warmup_bars = 2500") as refused:
        _build(_DeclaresItsOwnWarmup, [100.0] * 16)

    assert "required_history_bars" in str(refused.value)


def test_a_warmup_bars_assigned_on_the_instance_is_refused_too():
    class AssignsItInItsConstructor(_RecordingStrategy):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.warmup_bars = 2500

    with pytest.raises(RetiredDeclarationError, match="warmup_bars = 2500"):
        _build(AssignsItInItsConstructor, [100.0] * 16)


@pytest.mark.parametrize("calendar_id", [calendar.value for calendar in CalendarId])
@pytest.mark.parametrize("timeframe", ["1h", "1d"])
def test_no_history_starts_at_the_run_start_on_every_calendar(calendar_id, timeframe):
    # A session calendar counts trading bars back from the start; asking for
    # none of them is the start itself, not a count it never reaches.
    assert warmup_start(_EPOCH, timeframe, 0, calendar_id) == _EPOCH


def test_one_function_says_where_a_strategy_history_begins():
    # Each timeframe counted back in trading bars of each calendar the
    # strategy trades; the deepest decides.
    start = _EPOCH
    assert strategy_history_start(start, "1h", (), 1000, {"always_open"}) == start - timedelta(
        hours=1000
    )
    regular_hours = strategy_history_start(start, "1h", (), 1000, {"us_rth"})
    assert regular_hours == warmup_start(start, "1h", 1000, "us_rth")
    assert regular_hours < start - timedelta(days=100)
    assert strategy_history_start(
        start, "1h", ("1d",), {"1h": 10, "1d": 30}, {"always_open"}
    ) == start - timedelta(days=30)
    assert strategy_history_start(start, "1h", (), 1000, {"always_open", "us_rth"}) == regular_hours


def test_a_session_run_reaches_back_in_trading_bars():
    run = StrategyRun(
        timeframe=_TIMEFRAME,
        pairs=[_PAIR],
        strategy_cls=_RecordingStrategy,
        strategy_id="example",
        required_history_bars=1000,
    )
    engine = _build(_RecordingStrategy, [100.0] * 10, session="us_rth", strategy_runs=[run])

    assert engine.history_start() == warmup_start(_EPOCH, _TIMEFRAME, 1000, "us_rth")
    assert engine.history_start() < _EPOCH - timedelta(hours=1000)

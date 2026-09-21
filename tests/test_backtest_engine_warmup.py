"""History a strategy is served from before the run window."""

from __future__ import annotations

from datetime import timedelta

from _engine_backtest import (
    _EPOCH,
    _PAIR,
    _TIMEFRAME,
    StrategyRun,
    _build,
    _LongerWarmedStrategy,
    _RecordingStrategy,
    _WarmedStrategy,
)


def _warmed_run(strategy_cls):
    """Run over candles that begin well before the run window."""
    engine = _build(strategy_cls, [100.0] * 16, frame_start_offset=-12)
    _trades, equity = engine.run()
    strategy = engine.strategy_map[(_PAIR, "example")]
    return engine, strategy, equity


def test_a_declared_warmup_hands_the_strategy_history_from_before_the_run():
    # Indicators need candles the run window does not contain. What matters is
    # that the strategy receives them, not that a field was assigned: the run
    # itself still begins where it says, and still trades from there.
    engine, strategy, equity = _warmed_run(_WarmedStrategy)

    assert engine.start_date == _EPOCH
    assert min(strategy.seen_first) == _EPOCH - timedelta(hours=12)
    # The extra history is for computing on, not for trading over: the recorded
    # timeline still opens at the run's own start.
    assert equity.index[0].to_pydatetime() == _EPOCH


def test_default_warmup_accepts_a_normal_leading_shortfall():
    _engine, strategy, _equity = _warmed_run(_RecordingStrategy)

    assert min(strategy.seen_first) == _EPOCH - timedelta(hours=12)


def test_a_warmup_is_counted_in_bars_of_the_timeframe_it_runs_on():
    # A thousand bars is a thousand of the declared timeframe. Reading it as
    # a fixed duration would starve every timeframe but one.
    # Enough candles that the frame reaches past the run start at either step.
    hourly = _build(_WarmedStrategy, [100.0] * 4010, frame_start_offset=-4004)
    four_hourly = _build(_WarmedStrategy, [100.0] * 1010, frame_start_offset=-4004, timeframe="4h")
    hourly.run()
    four_hourly.run()

    def earliest(engine):
        return min(engine.strategy_map[(_PAIR, "example")].seen_first)

    assert earliest(hourly) == _EPOCH - timedelta(hours=1000)
    assert earliest(four_hourly) == _EPOCH - timedelta(hours=4000)


def test_the_longest_warmup_in_a_run_governs_the_window(monkeypatch):
    monkeypatch.setattr(_LongerWarmedStrategy, "warmup_bars", 2500)
    # One shared source serves every strategy, so the window has to satisfy the
    # hungriest of them; taking the last or the smallest starves the others.
    engine = _build(
        _LongerWarmedStrategy,
        [100.0] * 2604,
        frame_start_offset=-2600,
        strategy_runs=[
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=["AAA/USDT"],
                strategy_cls=_LongerWarmedStrategy,
                strategy_id="hungry",
            ),
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=["BBB/USDT"],
                strategy_cls=_WarmedStrategy,
                strategy_id="modest",
            ),
        ],
    )

    engine.run()

    assert engine.start_date == _EPOCH
    modest = engine.strategy_map[("BBB/USDT", "modest")]
    # The strategy that asked for less is served the longer history too, which
    # is the consequence of one window rather than one per strategy.
    assert min(modest.seen_first) == _EPOCH - timedelta(hours=2500)

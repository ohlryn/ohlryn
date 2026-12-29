"""How configured parameters reach a strategy, and in what types."""

from __future__ import annotations

from datetime import timedelta
from typing import Annotated

import numpy as np
import pytest
from _engine_backtest import (
    _EPOCH,
    _PAIR,
    _TIMEFRAME,
    StrategyRun,
    _build,
    _EnterThenExitStrategy,
    _ScheduledStrategy,
    _WeightedStrategy,
)

from ohlryn.strategy import ScheduleEffect


def test_a_scheduled_parameter_reaches_the_strategy_while_its_interval_owns_the_clock():
    engine = _build(_ScheduledStrategy, [100.0] * 6)
    strategy = engine.strategy_map[(_PAIR, "example")]

    engine.run()

    # The interval covers 02:00-04:00, so the scheduled value has to have been
    # in effect during it and the declared value outside it. Recording on every
    # call makes an unfired schedule visible as a single-valued history.
    assert strategy.seen == {1, 2}, strategy.seen


def test_a_mapping_the_strategy_keys_by_integer_survives_a_text_keyed_document():
    # A configuration document can only spell keys as text. Assigning them as
    # they arrive leaves every lookup missing its own weights, which changes
    # position sizes with nothing raised and nothing logged.
    engine = _build(
        _WeightedStrategy,
        [100.0] * 4,
        strategy_runs=[
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=[_PAIR],
                strategy_cls=_WeightedStrategy,
                strategy_id="example",
                strategy_params={"hour_weights": {"9": 0.5, "14": 1.5}},
            )
        ],
    )

    strategy = engine.strategy_map[(_PAIR, "example")]

    assert strategy.hour_weights == {9: 0.5, 14: 1.5}
    assert strategy.hour_weights.get(9) == 0.5


def test_an_instrument_with_its_own_overrides_gets_its_own_strategy_instance():
    # Overrides layer onto the run's parameters rather than replacing them, and
    # the instruments without overrides keep sharing one instance.
    engine = _build(
        _WeightedStrategy,
        [100.0] * 4,
        strategy_runs=[
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=["AAA/USDT", "BBB/USDT"],
                strategy_cls=_WeightedStrategy,
                strategy_id="example",
                strategy_params={"custom_risk": {"AAA/USDT": 0.01}, "hour_weights": {"9": 0.5}},
                pair_params={"AAA/USDT": {"custom_risk": {"AAA/USDT": 0.05}}},
            )
        ],
    )

    overridden = engine.strategy_map[("AAA/USDT", "example")]
    plain = engine.strategy_map[("BBB/USDT", "example")]

    assert overridden is not plain
    assert overridden.custom_risk == {"AAA/USDT": 0.05}
    assert plain.custom_risk == {"AAA/USDT": 0.01}
    # The override carries the run's other parameters, narrowed the same way.
    assert overridden.hour_weights == {9: 0.5}


def test_an_instrument_keyed_mapping_keeps_its_own_keys():
    # The narrowing follows the declared default, so a mapping keyed by
    # instrument id is left exactly as configured.
    engine = _build(
        _WeightedStrategy,
        [100.0] * 4,
        strategy_runs=[
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=[_PAIR],
                strategy_cls=_WeightedStrategy,
                strategy_id="example",
                strategy_params={"custom_risk": {_PAIR: 0.02}},
            )
        ],
    )

    assert engine.strategy_map[(_PAIR, "example")].custom_risk == {_PAIR: 0.02}


class _ScheduledExitStrategy(_EnterThenExitStrategy):
    """Enter on the second candle and exit on the candle ``exit_on`` names.

    ``exit_on`` is scheduled, so which candle carries the exit signal is decided
    by whichever window owns the clock -- and outside every window, by whatever
    the run configured.
    """

    exit_on = 4
    note = 0.0
    seen: list[tuple[int, float]] = []

    async def calculate_indicators(self, pair, dataframe):
        type(self).seen.append((self.exit_on, self.note))
        return dataframe.copy()

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [int(position == self.exit_on) for position in range(len(rows))]
        return rows


def _window(start_hour: int, end_hour: int, **params) -> dict:
    return {
        "start": f"2026-01-01T{start_hour:02d}:00:00+00:00",
        "end": f"2026-01-01T{end_hour:02d}:00:00+00:00",
        "params": params,
    }


def _scheduled(windows: list[dict], **attributes) -> type:
    """One recording strategy carrying its own schedule and configured values."""

    return type(
        "_Scheduled",
        (_ScheduledExitStrategy,),
        {"seen": [], "param_schedule": windows, **attributes},
    )


def _run_scheduled(strategy_cls, candles: int = 8, **overrides):
    engine = _build(strategy_cls, [100.0] * candles, **overrides)
    return engine.run()


def test_each_analyzed_parameter_set_a_schedule_switches_between_is_built_once():
    # A window states values; what costs a pass is the distinct analyzed set
    # behind it. Two windows naming the same values share one, so a schedule
    # that returns to values it has already used pays nothing to go back.
    strategy_cls = _scheduled(
        [_window(0, 3, exit_on=5), _window(3, 6, exit_on=6), _window(6, 8, exit_on=5)]
    )

    _run_scheduled(strategy_cls)

    # The configured set, plus one for each of the two distinct scheduled ones.
    assert strategy_cls.seen == [(4, 0.0), (5, 0.0), (6, 0.0)]


def test_parameter_variants_share_raw_buffers_until_their_working_frames_write():
    class BufferSharingStrategy(_ScheduledExitStrategy):
        raw_buffers: list[np.ndarray] = []
        inherited_markers: list[bool] = []
        markers_seen_by_entry: list[tuple[int, list[int]]] = []

        async def calculate_indicators(self, pair, dataframe):
            type(self).raw_buffers.append(dataframe["close"].to_numpy(copy=False))
            type(self).inherited_markers.append("variant_marker" in dataframe)
            dataframe["variant_marker"] = self.exit_on
            return dataframe

        async def calculate_entry_trend(self, pair, dataframe):
            type(self).markers_seen_by_entry.append(
                (self.exit_on, dataframe["variant_marker"].tolist())
            )
            return dataframe

    strategy_cls = type(
        "_BufferSharing",
        (BufferSharingStrategy,),
        {
            "raw_buffers": [],
            "inherited_markers": [],
            "markers_seen_by_entry": [],
            "param_schedule": [_window(0, 4, exit_on=5), _window(4, 8, exit_on=6)],
        },
    )

    _run_scheduled(strategy_cls)

    assert len(strategy_cls.raw_buffers) == 3
    assert all(
        np.shares_memory(strategy_cls.raw_buffers[0], candidate)
        for candidate in strategy_cls.raw_buffers[1:]
    )
    assert strategy_cls.inherited_markers == [False, False, False]
    assert strategy_cls.markers_seen_by_entry == [
        (4, [4] * 8),
        (5, [5] * 8),
        (6, [6] * 8),
    ]


def test_a_scheduled_variant_must_preserve_raw_candles_before_it_is_swapped_in():
    class RawMutatingScheduledStrategy(_ScheduledExitStrategy):
        async def calculate_indicators(self, pair, dataframe):
            if self.exit_on == 5:
                dataframe.loc[:, "close"] = dataframe["close"] + 0.1
            return dataframe

    strategy_cls = type(
        "_RawMutatingScheduled",
        (RawMutatingScheduledStrategy,),
        {"param_schedule": [_window(0, 4, exit_on=5)]},
    )

    with pytest.raises(ValueError, match="preserve raw candle field close"):
        _run_scheduled(strategy_cls)


def test_the_pass_count_does_not_grow_with_the_candles_the_windows_cover():
    strategy_cls = _scheduled([_window(0, 4, exit_on=5), _window(4, 8, exit_on=6)])
    longer = _scheduled([_window(0, 4, exit_on=5), _window(4, 8, exit_on=6)])

    _run_scheduled(strategy_cls, candles=8)
    _run_scheduled(longer, candles=40)

    assert strategy_cls.seen == longer.seen == [(4, 0.0), (5, 0.0), (6, 0.0)]


def test_a_window_decides_which_candle_carries_the_signal_it_feeds():
    # Configured to exit on the fifth candle; the window in effect says the
    # third, and a fill lands on the candle after the signal.
    strategy_cls = _scheduled([_window(0, 8, exit_on=2)], exit_on=4)

    trades, _ = _run_scheduled(strategy_cls)

    assert trades[0].exit_date == _EPOCH + timedelta(hours=3)


def test_a_gap_restores_the_configured_set_but_not_the_signals_it_would_have_fired():
    """A known gap in the mechanism, pinned as it behaves rather than as it reads.

    Two windows with an uncovered stretch between them. Resolution is right --
    the cursor answers "base parameters" for 02:00 through 04:00 -- and the
    configured set is analyzed and swapped in. What does not happen is the exit
    that set carries at 04:00: the position stays open until the run ends and is
    closed there instead.

    So a schedule with a gap runs the gap on parameters that produce signals the
    run then does not act on. Correcting it moves numbers, which is a decision
    of its own; this states today's answer so that fixing it is visible here.
    """

    strategy_cls = _scheduled([_window(0, 2, exit_on=7), _window(5, 8, exit_on=7)], exit_on=4)

    trades, _ = _run_scheduled(strategy_cls)

    # The configured set was analyzed, so its exit column exists to be read.
    assert (4, 0.0) in strategy_cls.seen
    # Had it been read at 04:00 the fill would have landed at 05:00. Instead the
    # position survives to the last candle of the run.
    assert trades[0].exit_date == _EPOCH + timedelta(hours=7)


def test_past_its_last_window_a_schedule_holds_what_that_window_put_in_effect():
    # Distinguished from the gap above by covering the clock up to the exit it
    # names: holding gives candle 4, falling back to the configured 6 would not.
    strategy_cls = _scheduled([_window(0, 4, exit_on=4)], exit_on=6)

    trades, _ = _run_scheduled(strategy_cls)

    assert trades[0].exit_date == _EPOCH + timedelta(hours=5)


def test_a_boundary_reaches_every_instrument_the_strategy_trades():
    # A schedule belongs to a strategy rather than to one of its instruments,
    # so each instrument carries its own analyzed set per window.
    strategy_cls = _scheduled([_window(0, 4, exit_on=5), _window(4, 8, exit_on=6)])

    _run_scheduled(strategy_cls, pairs=["AAA/USDT", "BBB/USDT"])

    assert strategy_cls.seen == [
        (4, 0.0),
        (5, 0.0),
        (6, 0.0),
        (4, 0.0),
        (5, 0.0),
        (6, 0.0),
    ]


def test_the_key_that_excludes_a_parameter_from_rebuilding_is_undeclared():
    """The loop asks a question the public strategy contract has no word for.

    Whether a scheduled key rebuilds indicator state is decided twice on
    different vocabularies. `build_parameter_schedule` reads
    `indicator_param_keys`, which `IStrategy` declares. The variant
    precomputation reads `runtime_only_param_keys`, which it does not, so a
    strategy has to invent the name to reach it and a configuration cannot state
    it at all -- assembly refuses a parameter the class does not declare.

    Pinned rather than fixed: reconciling the two changes how many analyzed sets
    a scheduled run builds, and that is a decision of its own.
    """

    from ohlryn.strategy import IStrategy

    assert not hasattr(IStrategy, "runtime_only_param_keys")

    windows = [_window(0, 4, exit_on=4, note=1.0), _window(4, 8, exit_on=4, note=2.0)]
    # The two windows differ only in a value that changes no indicator, so what
    # the exclusion buys is visible as the number of sets that get analyzed.
    without = _scheduled(windows)
    with_exclusion = _scheduled(windows, runtime_only_param_keys=["note"])

    _run_scheduled(without)
    _run_scheduled(with_exclusion)

    assert without.seen == [(4, 0.0), (4, 1.0), (4, 2.0)]
    assert with_exclusion.seen == [(4, 0.0)]


def test_annotated_runtime_only_parameter_reuses_the_analyzed_set() -> None:
    class AnnotatedExit(_ScheduledExitStrategy):
        exit_on: Annotated[int, ScheduleEffect.RECOMPUTE_INDICATORS] = 4
        note: Annotated[float, ScheduleEffect.RUNTIME_ONLY] = 0.0

    strategy_cls = type(
        "AnnotatedScheduled",
        (AnnotatedExit,),
        {
            "seen": [],
            "param_schedule": [_window(0, 4, note=1.0), _window(4, 8, note=2.0)],
        },
    )

    _run_scheduled(strategy_cls)

    assert strategy_cls.seen == [(4, 0.0)]


def test_annotated_recompute_effect_overrides_the_legacy_runtime_only_list() -> None:
    class AnnotatedExit(_ScheduledExitStrategy):
        exit_on: Annotated[int, ScheduleEffect.RECOMPUTE_INDICATORS] = 4
        runtime_only_param_keys = ["exit_on"]

    strategy_cls = type(
        "AnnotatedRecompute",
        (AnnotatedExit,),
        {"seen": [], "param_schedule": [_window(0, 4, exit_on=5)]},
    )

    _run_scheduled(strategy_cls)

    assert strategy_cls.seen == [(4, 0.0), (5, 0.0)]


def _count_publications(monkeypatch) -> list[tuple[str, str]]:
    from ohlryn.backtest.engine.data import StrategyDataProxy

    published: list[tuple[str, str]] = []
    original = StrategyDataProxy.publish_analyzed

    def counting(self, pair, timeframe, frame):
        published.append((pair, timeframe))
        return original(self, pair, timeframe, frame)

    monkeypatch.setattr(StrategyDataProxy, "publish_analyzed", counting)
    return published


def test_a_window_that_keeps_the_analyzed_set_changes_parameters_without_republishing(
    monkeypatch,
):
    # Every window changes only a runtime value, so every window analyzes like the
    # configured set. Walk-forward schedules are this shape: a new window per
    # period, mostly the same indicator values. The frame is published when the
    # first state is selected and never again; the value still moves each window.
    windows = [_window(hour, hour + 2, note=float(hour)) for hour in range(0, 8, 2)]
    reference = _scheduled(windows, runtime_only_param_keys=["note"])
    published = _count_publications(monkeypatch)
    engine = _build(reference, [100.0] * 8)
    before_run = len(published)

    engine.run()

    # Once when the run analyzes, once when the first window is selected -- and not
    # again for the three windows after it.
    assert published[before_run:] == [(_PAIR, "1h")] * 2
    assert engine.strategy_map[(_PAIR, "example")].note == 6.0


def test_a_window_that_changes_the_analyzed_set_publishes_each_change(monkeypatch):
    # A → B → A: every real change of analyzed set is installed, including the
    # return to one installed before.
    strategy_cls = _scheduled(
        [_window(0, 3, exit_on=5), _window(3, 6, exit_on=6), _window(6, 8, exit_on=5)]
    )
    published = _count_publications(monkeypatch)
    engine = _build(strategy_cls, [100.0] * 8)
    before_run = len(published)

    engine.run()

    # Once when the run analyzes, then once per installed set: 5, 6 and 5 again.
    assert published[before_run:] == [(_PAIR, "1h")] * 4


def test_a_setup_check_refuses_what_a_run_would_without_reading_a_candle():
    accepted = _scheduled([_window(0, 4, exit_on=5)])
    _build(accepted, [100.0] * 8).check_setup()
    assert accepted.seen == []

    overlapping = _scheduled([_window(0, 4, exit_on=5), _window(2, 6, exit_on=6)])
    with pytest.raises(ValueError, match="overlap"):
        _build(overlapping, [100.0] * 8).check_setup()

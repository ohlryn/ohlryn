"""The loop's own contract: what a run does with the signals it is given."""

from __future__ import annotations

from datetime import timedelta

import pytest
from _engine_backtest import (
    _EPOCH,
    _LONG_LEG,
    _PAIR,
    _TIMEFRAME,
    _build,
    _EnterThenExitStrategy,
    _redacted_22519de132dfa21e,
    _RankingStrategy,
    _SellingStrategy,
)

from ohlryn.backtest.engine.loop import StrategyRun, _declares_own
from ohlryn.models.trade import OrderSpec, OrderType
from ohlryn.strategy import IStrategy
from ohlryn.strategy.capabilities import UnavailableCapabilityError


def test_the_loop_opens_and_closes_a_round_trip_on_its_signals():
    engine = _build(_EnterThenExitStrategy, [100.0, 100.0, 110.0, 120.0, 120.0])

    trades, equity = engine.run()

    assert len(trades) == 1
    trade = trades[0]
    assert trade.pair == _PAIR
    assert not trade.is_open
    assert trade.entry_date < trade.exit_date
    assert not equity.empty


def test_the_loop_records_one_equity_point_per_stepped_candle():
    closes = [100.0, 101.0, 102.0, 103.0, 104.0]

    _, equity = _build(_EnterThenExitStrategy, closes).run()

    # One seeded opening balance plus one record per step onto a later candle.
    assert len(equity) == len(closes)


def test_a_strategy_inheriting_the_default_is_not_treated_as_ranking():
    engine = _build(_EnterThenExitStrategy, [100.0, 100.0, 110.0, 120.0, 120.0])

    assert engine._has_ranking["example"] is False
    assert engine._has_grid["example"] is False


def test_a_strategy_declaring_its_own_candidate_ranking_is_detected():
    engine = _build(_RankingStrategy, [100.0, 100.0, 110.0, 120.0, 120.0])

    assert engine._has_ranking["example"] is True


def test_capability_detection_reads_the_declaring_class_not_one_named_base():
    # A strategy on any base inherits the contract default, so only a class
    # that declares the name itself counts as overriding it.
    assert _declares_own(_EnterThenExitStrategy, "rank_candidates") is False
    assert _declares_own(_RankingStrategy, "rank_candidates") is True
    assert _declares_own(IStrategy, "rank_candidates") is False


def test_a_cash_account_is_refused_rather_than_skipping_liquidation():
    with pytest.raises(ValueError, match="cross or isolated"):
        _build(_EnterThenExitStrategy, [100.0, 100.0], margin_mode="cash")


def test_a_missing_bar_answers_empty_rather_than_absent():
    # Callers ask `bar.empty`; answering None would invert that branch.
    engine = _build(_EnterThenExitStrategy, [100.0, 101.0, 102.0])
    proxy = engine.strategy_map[(_PAIR, "example")].dp
    proxy.load_ohlcv_data(_PAIR, _TIMEFRAME)

    bar = proxy.get_latest_bar(_PAIR, _TIMEFRAME, _EPOCH - timedelta(days=1))

    assert bar is not None
    assert bar.empty


class _LifecycleStrategy(_EnterThenExitStrategy):
    """Record what the run had told it by the time it was started."""

    started: list[object] = []

    async def bot_start(self):
        type(self).started.append(self.dp.get_latest_bar(_PAIR, _TIMEFRAME, _EPOCH))


def test_a_strategy_is_started_before_the_run_has_any_market_time_to_offer():
    # `bot_start` is the strategy's chance to set itself up, and it happens
    # before the walk. A run that had already served a candle by then would let
    # a strategy read the market outside the causal path everything else takes.
    strategy_cls = type("_Lifecycle", (_LifecycleStrategy,), {"started": []})

    _build(strategy_cls, [100.0, 100.0, 110.0, 120.0, 120.0]).run()

    assert len(strategy_cls.started) == 1
    bar = strategy_cls.started[0]
    assert bar is None or bar.empty


class _OrderPlacingStrategy(_EnterThenExitStrategy):
    """Place its entries as resting limits instead of taking the next open."""

    async def get_entry_order(self, current_time, pair, price, side, retry_count, tag):
        return OrderSpec(order_type=OrderType.LIMIT, price=price)


def test_a_run_refuses_a_strategy_needing_a_capability_it_does_not_provide():
    # A strategy that decides its own order placement is not half-run with that
    # decision dropped: nothing would report that the run ignored it.
    with pytest.raises(UnavailableCapabilityError, match="strategy.callback.orders"):
        _build(_OrderPlacingStrategy, [100.0, 100.0, 110.0])


def test_a_run_refuses_a_capability_only_the_built_strategy_reveals():
    # Named filters are handed to the instance, so a check on the class alone
    # sees nothing: what the run has to preflight is what it built.
    run = StrategyRun(
        timeframe=_TIMEFRAME,
        pairs=[_PAIR],
        strategy_cls=_EnterThenExitStrategy,
        strategy_id="example",
        filters=[("legacy", "long_enter")],
    )

    with pytest.raises(UnavailableCapabilityError, match="strategy.filters"):
        _build(_EnterThenExitStrategy, [100.0, 100.0, 110.0], strategy_runs=[run])


def test_a_run_refuses_a_capability_only_one_instruments_instance_carries():
    # An instrument with its own parameters gets its own strategy instance, and
    # a capability can reach that one alone. Checking the instance the rest of
    # the run shares would clear it on the strength of a clean sibling.
    run = StrategyRun(
        timeframe=_TIMEFRAME,
        pairs=[_PAIR, _LONG_LEG],
        strategy_cls=_EnterThenExitStrategy,
        strategy_id="example",
        pair_params={_LONG_LEG: {"required_capabilities": frozenset({"strategy.filters"})}},
    )

    with pytest.raises(UnavailableCapabilityError, match="strategy.filters"):
        _build(_EnterThenExitStrategy, [100.0, 100.0, 110.0], strategy_runs=[run])


class _StartedOrderPlacingStrategy(_OrderPlacingStrategy):
    """Record having been started, while needing what the run cannot provide."""

    started: list[bool] = []

    async def bot_start(self):
        type(self).started.append(True)


def test_a_refusal_lands_before_the_strategy_is_started():
    # Building the run is where the refusal belongs. Checking any later would
    # have started -- and so let set itself up -- a strategy the run refuses.
    strategy_cls = type("_StartedOrderPlacing", (_StartedOrderPlacingStrategy,), {"started": []})

    with pytest.raises(UnavailableCapabilityError):
        _build(strategy_cls, [100.0, 100.0, 110.0]).run()

    assert strategy_cls.started == []


class _FullyProvidedStrategy(_redacted_22519de132dfa21e):
    """Rest a ladder, rank the candidates for it, and add to what it holds."""

    position_adjustment_enable = True

    async def rank_candidates(self, current_time, candidates):
        return candidates


class _LongBreakoutEntryStrategy(_EnterThenExitStrategy):
    """Use the canonical long target as a high-breakout trigger."""

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = 0
        return rows

    async def long_entry_target(self, context, tag):
        return 110.0


class _CurrentCandleOpenTargetStrategy(_EnterThenExitStrategy):
    """Calculate the target from the callback-visible current candle open."""

    observations: list[tuple[object, str, float, float | None, int, int]] = []

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = 0
        return rows

    async def long_entry_target(self, context, tag):
        analyzed = self.dp.get_analyzed_dataframe(
            context.pair, self.timeframe, context.time
        )
        raw = self.dp.load_ohlcv_data(context.pair, self.timeframe)
        type(self).observations.append(
            (
                context.time,
                context.pair,
                context.market_price,
                context.candle_open,
                len(analyzed),
                len(raw),
            )
        )
        return None if context.candle_open is None else context.candle_open + 5.0


class _TupleLongBreakoutEntryStrategy(_LongBreakoutEntryStrategy):
    """The existing tuple form follows the same canonical long contract."""

    async def long_entry_target(self, context, tag):
        return (110.0, "generic")


class _RankedLongBreakoutEntryStrategy(_LongBreakoutEntryStrategy):
    async def rank_candidates(self, current_time, candidates):
        return candidates


class _CandidateLongBreakoutEntryStrategy(_RankedLongBreakoutEntryStrategy):
    async def long_entry_target(self, context, tag):
        from ohlryn.models.trade import EntryCandidate, PositionSide

        return EntryCandidate(
            pair=context.pair,
            strategy_id="example",
            side=PositionSide.LONG,
            entry_price=110.0,
            tag=tag,
        )


class _ShortBreakoutEntryStrategy(_SellingStrategy):
    async def short_entry_target(self, context, tag):
        return 90.0


def test_a_long_entry_target_fills_a_gap_at_the_candle_open():
    trades, _ = _build(
        _LongBreakoutEntryStrategy,
        [100.0, 100.0, 115.0],
        opens=[100.0, 100.0, 115.0],
    ).run()

    assert len(trades) == 1
    assert trades[0].entry_price == 115.0


def test_a_target_callback_reads_current_open_without_seeing_current_analyzed_candle():
    strategy_cls = type(
        "_CurrentCandleOpenTarget",
        (_CurrentCandleOpenTargetStrategy,),
        {"observations": []},
    )
    engine = _build(
        strategy_cls,
        [100.0, 100.0, 120.0],
        opens=[100.0, 100.0, 110.0],
    )
    assert not hasattr(
        engine.strategy_map[(_PAIR, "example")].dp,
        "get_current_candle_open",
    )

    trades, _ = engine.run()

    assert strategy_cls.observations == [
        (_EPOCH + timedelta(hours=2), _PAIR, 110.0, 110.0, 2, 2)
    ]
    assert len(trades) == 1
    assert trades[0].entry_price == 115.0


def test_a_long_entry_target_fills_an_intrabar_trigger_at_its_trigger():
    trades, _ = _build(
        _LongBreakoutEntryStrategy,
        [100.0, 100.0, 111.0],
        opens=[100.0, 100.0, 100.0],
    ).run()

    assert len(trades) == 1
    assert trades[0].entry_price == 110.0


def test_a_tuple_long_entry_target_uses_the_same_gap_fill():
    trades, _ = _build(
        _TupleLongBreakoutEntryStrategy,
        [100.0, 100.0, 115.0],
        opens=[100.0, 100.0, 115.0],
    ).run()

    assert len(trades) == 1
    assert trades[0].entry_price == 115.0


def test_a_ranked_long_entry_target_uses_the_same_gap_fill():
    trades, _ = _build(
        _RankedLongBreakoutEntryStrategy,
        [100.0, 100.0, 115.0],
        opens=[100.0, 100.0, 115.0],
    ).run()

    assert len(trades) == 1
    assert trades[0].entry_price == 115.0


def test_a_long_entry_candidate_uses_the_same_gap_fill():
    trades, _ = _build(
        _CandidateLongBreakoutEntryStrategy,
        [100.0, 100.0, 115.0],
        opens=[100.0, 100.0, 115.0],
    ).run()

    assert len(trades) == 1
    assert trades[0].entry_price == 115.0


def test_a_short_entry_target_fills_a_gap_at_the_candle_open():
    trades, _ = _build(
        _ShortBreakoutEntryStrategy,
        [100.0, 100.0, 85.0],
        opens=[100.0, 100.0, 85.0],
    ).run()

    assert len(trades) == 1
    assert trades[0].entry_price == 85.0


def test_a_run_accepts_a_strategy_on_the_callback_groups_it_does_provide():
    # The refusal is specific to what is unprovided. Four groups the manifest
    # marks supported at once -- entry control, the ladder, ranking and position
    # adjustment -- have to build, or preflight denies the delivered contract.
    engine = _build(_FullyProvidedStrategy, [100.0, 100.0, 110.0])

    assert engine._has_grid["example"] is True
    assert engine._has_ranking["example"] is True

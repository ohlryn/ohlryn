"""The loop's own contract: what a run does with the signals it is given."""

from __future__ import annotations

from datetime import timedelta

import pandas as pd
import pytest
from _engine_backtest import (
    _EPOCH,
    _PAIR,
    _TIMEFRAME,
    _AdjustingStrategy,
    _build,
    _BuyingStrategy,
    _EnterThenExitStrategy,
    _frame,
    _redacted_22519de132dfa21e,
    _LeveredStrategy,
    _RankingStrategy,
    _SellingStrategy,
)

from ohlryn.backtest._validation import SpecValidationError
from ohlryn.backtest.engine.loop import _declares_own
from ohlryn.backtest.spec import CostComponentSpec, CostModelSpec, FundingCostSpec, MarginSpec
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


class _AllInStrategy(_BuyingStrategy):
    """Buy with every unit of the account's cash."""

    stake = 1_000.0


def _cash(**overrides):
    """A cash account as a document states one: no maintenance margin."""

    return {"margin_mode": "cash", "maintenance_margin_rate": 0.0, **overrides}


def test_a_long_only_cash_run_is_the_unlevered_margin_run():
    # Leverage 1 and no short leave cash and margin accounting nothing to
    # disagree about, so the same strategy trades and marks the same way.
    closes = [100.0, 100.0, 110.0, 90.0, 120.0]
    costs = {"commission_rate": 0.001, "slippage_rate": 0.0005}
    margin = MarginSpec("cross", max_leverage=1, short_enabled=False)

    cash_trades, cash_equity = _build(_EnterThenExitStrategy, closes, **_cash(**costs)).run()
    cross_trades, cross_equity = _build(
        _EnterThenExitStrategy, closes, account_margin=margin, **costs
    ).run()

    assert len(cash_trades) == 1
    assert [t.to_dict() for t in cash_trades] == [t.to_dict() for t in cross_trades]
    pd.testing.assert_frame_equal(cash_equity, cross_equity)


def test_a_cash_account_holds_through_a_crash_a_margin_account_is_liquidated_on():
    # All in at 100, then a low of 0.05: what is left is worth less than the
    # entry commission, which a maintenance margin closes and cash does not.
    closes = [100.0, 100.0, 100.0, 100.0]
    crashed = _frame(closes)
    crashed.iloc[2, crashed.columns.get_loc("low")] = 0.05
    pair_frames = {_PAIR: crashed}

    costs = {"commission_rate": 0.001}
    cross_trades, _ = _build(_AllInStrategy, closes, pair_frames=pair_frames, **costs).run()
    cash_trades, _ = _build(_AllInStrategy, closes, pair_frames=pair_frames, **_cash(**costs)).run()

    assert [t.custom_data.get("exit_tag") for t in cross_trades] == ["liquidation"]
    (held,) = cash_trades
    # Held through the crash and closed only because the data ran out.
    assert held.custom_data.get("exit_tag") == "end_of_data"


def test_a_cash_account_skips_an_entry_its_cash_does_not_cover():
    trades, _ = _build(
        _AllInStrategy, [100.0, 100.0, 100.0], pairs=[_PAIR, "OTHER/USD"], **_cash()
    ).run()

    # The first entry spends every unit of cash; the second finds none left.
    assert len(trades) == 1


@pytest.mark.parametrize(
    ("strategy_cls", "refusal"),
    [(_SellingStrategy, "short_enabled"), (_LeveredStrategy, "max_leverage")],
)
def test_a_cash_account_states_its_own_permissions(strategy_cls, refusal):
    # Built without a stated account, a cash run still refuses what a cash
    # account cannot do, rather than inheriting the permissive margin default.
    engine = _build(strategy_cls, [100.0, 100.0, 100.0], **_cash())

    with pytest.raises(SpecValidationError, match=refusal):
        engine.run()


def _cost_model(*, funding: bool) -> CostModelSpec:
    return CostModelSpec(
        commission=CostComponentSpec(enabled=False, model="none", rate=0),
        slippage=CostComponentSpec(enabled=False, model="none", rate=0),
        funding=FundingCostSpec(enabled=funding),
    )


@pytest.mark.parametrize(
    "funding",
    [
        {"apply_funding_fee": True},
        {"strategy_cost_models": {"example": _cost_model(funding=True)}},
    ],
    ids=["run-wide", "the strategy's own"],
)
def test_a_cash_account_settles_no_funding(funding):
    with pytest.raises(ValueError, match="settles no funding"):
        _build(_EnterThenExitStrategy, [100.0, 100.0], **_cash(**funding))


def test_a_run_wide_funding_default_no_strategy_uses_is_not_refused():
    # Every strategy states its own model, so the run-wide flag charges nobody.
    _build(
        _EnterThenExitStrategy,
        [100.0, 100.0],
        **_cash(
            apply_funding_fee=True,
            strategy_cost_models={"example": _cost_model(funding=False)},
        ),
    )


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


class _LimitEntryStrategy(_EnterThenExitStrategy):
    """Bid under the open instead of taking it, and sell over it on the way out."""

    #: How far under the open the entry bids, as a fraction. Set per subclass so
    #: one that the candle reaches and one it does not are the same strategy
    #: differing in one number.
    discount = 0.005

    async def get_entry_order(self, current_time, pair, price, side, retry_count, tag):
        return OrderSpec(
            order_type=OrderType.LIMIT,
            price=price * (1 - self.discount),
            time_in_force_seconds=3600,
        )

    async def get_exit_order(self, current_time, trade, price, side, retry_count, tag):
        return OrderSpec(
            order_type=OrderType.LIMIT,
            price=price * (1 + self.discount),
            time_in_force_seconds=3600,
        )


def test_a_limit_the_candle_reaches_fills_at_the_level_not_at_the_open():
    trades, _ = _build(_LimitEntryStrategy, [100.0, 100.0, 110.0, 120.0, 120.0]).run()

    assert len(trades) == 1
    trade = trades[0]
    # The entry candle opens at 110 and dips to 108.9, so a bid at 109.45 trades
    # -- and it trades there rather than at the open the strategy was offered.
    assert trade.entry_price == pytest.approx(109.45)
    # The same on the way out: the exit candle opens at 120 and reaches 121.2,
    # so an offer at 120.6 is taken above the price the exit was asked at.
    assert trade.exit_price == pytest.approx(120.6)


def test_a_limit_the_candle_never_reaches_does_not_trade():
    # The one number that differs from the case above. A bid 10% under the open
    # is outside a 1% candle, so this is not an entry that filled worse -- it is
    # an entry that did not happen.
    strategy_cls = type("_DeepLimitEntry", (_LimitEntryStrategy,), {"discount": 0.10})

    trades, _ = _build(strategy_cls, [100.0, 100.0, 110.0, 120.0, 120.0]).run()

    assert trades == []


def test_how_long_a_limit_rests_is_not_a_question_a_candle_can_answer():
    """A short time in force changes nothing here, and that is the honest answer.

    Ten seconds inside an hour is a resolution this engine does not have. It
    does not model queue position, partial fills or latency either, so reading
    the field would be inventing precision rather than keeping it. The live
    driver reads it; a backtest asks the only question it can, which is whether
    the candle reached the level.
    """

    class _Impatient(_LimitEntryStrategy):
        async def get_entry_order(self, current_time, pair, price, side, retry_count, tag):
            return OrderSpec(order_type=OrderType.LIMIT, price=price * 0.995)

    patient, _ = _build(_LimitEntryStrategy, [100.0, 100.0, 110.0, 120.0, 120.0]).run()
    impatient, _ = _build(_Impatient, [100.0, 100.0, 110.0, 120.0, 120.0]).run()

    assert [trade.entry_price for trade in impatient] == pytest.approx(
        [trade.entry_price for trade in patient]
    )


def test_a_limit_that_falls_back_to_market_is_a_market_order_at_this_resolution():
    """ "Take the market if this does not fill" describes an order that always fills.

    So the candle is not asked whether it reached the level. Asking would
    answer a question the strategy did not put: it said it wanted in, and
    preferred a better price. A backtest that reported no entry would be
    reporting a plan nobody made.
    """

    class _Falling(_LimitEntryStrategy):
        async def get_entry_order(self, current_time, pair, price, side, retry_count, tag):
            # A bid far outside the candle. Left to the level, this entry never
            # happens; with the fallback, it happens at the market.
            return OrderSpec(
                order_type=OrderType.LIMIT,
                price=price * 0.10,
                time_in_force_seconds=10,
                max_retries=3,
                fallback_to_market=True,
            )

    trades, _ = _build(_Falling, [100.0, 100.0, 110.0, 120.0, 120.0]).run()

    assert len(trades) == 1
    # At the candle's working price, which is what a market order gets here --
    # not at the tenth of it the limit named.
    assert trades[0].entry_price == pytest.approx(110.0)


def test_a_forced_exit_is_not_offered_an_order_choice():
    """A stop closes the position at the stop, whatever the exit callback says.

    The exit callback is asked where the strategy decided to leave. A stop is
    the run establishing that the position cannot be held, and a limit that
    never traded would keep it open past the level that was supposed to end it.
    """

    class _Stopping(_EnterThenExitStrategy):
        async def custom_stop_loss(self, current_time, trade, current_rate, side, context):
            return current_rate * 0.999

        async def get_exit_order(self, current_time, trade, price, side, retry_count, tag):
            # Ten percent above a one percent candle: a limit no candle here
            # reaches. Were the stop asked, the position would never close.
            return OrderSpec(
                order_type=OrderType.LIMIT, price=price * 1.10, time_in_force_seconds=3600
            )

    trades, _ = _build(_Stopping, [100.0, 100.0, 110.0, 120.0, 120.0]).run()

    assert [trade.orders[-1].tag for trade in trades] == ["stop_loss"]


class _LimitAdjustingStrategy(_AdjustingStrategy):
    """Add to the position at a bid under the market rather than at the market."""

    discount = 0.005

    async def get_adjust_order(self, current_time, trade, price, side, retry_count, tag):
        return OrderSpec(
            order_type=OrderType.LIMIT,
            price=price * (1 - self.discount),
            time_in_force_seconds=3600,
        )


def test_an_addition_placed_as_a_limit_is_added_at_the_level():
    trades, _ = _build(_LimitAdjustingStrategy, [100.0, 100.0, 110.0, 120.0, 120.0]).run()

    assert len(trades) == 1
    trade = trades[0]
    assert trade.nr_of_successful_entries == 2
    # The addition is asked at 110, the price its candle is working at, and
    # that candle dips to 108.9 -- so a bid at 109.45 is taken, below the price
    # the strategy was offered, which is the whole reason for asking.
    added = next(order for order in trade.orders if order.position_effect == "add")
    assert added.price == pytest.approx(109.45)


def test_an_addition_whose_limit_the_candle_never_reaches_does_not_happen():
    strategy_cls = type("_DeepLimitAdding", (_LimitAdjustingStrategy,), {"discount": 0.10})

    trades, _ = _build(strategy_cls, [100.0, 100.0, 110.0, 120.0, 120.0]).run()

    assert len(trades) == 1
    # The position opened and was never added to. Not a worse fill: no fill.
    assert trades[0].nr_of_successful_entries == 1


class _LimitTrimmingStrategy(_AdjustingStrategy):
    """Take part of the position off at an offer above the market."""

    #: How far over the market the offer sits. At 0.5% it is inside the candle
    #: and at 2% it is outside one -- which is what tells a sell limit apart
    #: from a buy limit read at the same number, since a buy at either level
    #: would be reached by this candle's low.
    premium = 0.005

    async def adjust_trade_position(
        self, current_time, trade, current_rate, current_profit, min_stake=None, max_stake=None
    ):
        return -30.0 if trade.nr_of_successful_exits == 0 else None

    async def get_adjust_order(self, current_time, trade, price, side, retry_count, tag):
        return OrderSpec(
            order_type=OrderType.LIMIT,
            price=price * (1 + self.premium),
            time_in_force_seconds=3600,
        )


def test_a_trim_rests_above_the_market_rather_than_below_it():
    trades, _ = _build(_LimitTrimmingStrategy, [100.0, 100.0, 110.0, 120.0, 120.0]).run()

    reduced = next(order for order in trades[0].orders if order.position_effect == "reduce")
    assert reduced.price == pytest.approx(110.55)


def test_a_trim_whose_offer_the_candle_never_reaches_does_not_happen():
    # 112.2 is over this candle's high of 111.1 and well over its low of 108.9.
    # Read as the sell it is, nothing trades; read as a buy, the candle would
    # have reached it -- so this is the case that pins which way round it goes.
    strategy_cls = type("_HighTrim", (_LimitTrimmingStrategy,), {"premium": 0.02})

    trades, _ = _build(strategy_cls, [100.0, 100.0, 110.0, 120.0, 120.0]).run()

    assert [order.position_effect for order in trades[0].orders] == ["open", "close"]


class _FilteringStrategy(_EnterThenExitStrategy):
    """Define a name the contract has dropped, which nothing can provide."""

    async def apply_filters(self, *arguments, **keywords):
        return None


def test_a_run_refuses_a_strategy_needing_a_capability_it_does_not_provide():
    # A strategy carrying a declaration the package cannot honour is not
    # half-run with it dropped: nothing would report that the run ignored it.
    with pytest.raises(UnavailableCapabilityError, match="strategy.filters"):
        _build(_FilteringStrategy, [100.0, 100.0, 110.0])


class _StartedFilteringStrategy(_FilteringStrategy):
    """Record having been started, while needing what the run cannot provide."""

    started: list[bool] = []

    async def bot_start(self):
        type(self).started.append(True)


def test_a_refusal_lands_before_the_strategy_is_started():
    # Building the run is where the refusal belongs. Checking any later would
    # have started -- and so let set itself up -- a strategy the run refuses.
    strategy_cls = type("_StartedFiltering", (_StartedFilteringStrategy,), {"started": []})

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


def test_an_entry_target_is_not_asked_a_second_time_how_it_reaches_the_market():
    """A level already chosen is the strategy's order; the callback is not asked.

    This is the condition the live driver asks on too -- it offers the order
    choice only where its entry target came back without a trigger. Were either
    mode to ask on top of a chosen level, a strategy would get one answer in
    research and another in production from the same source.
    """

    class _TargetedAndLimited(_LongBreakoutEntryStrategy):
        async def long_entry_target(self, context, tag):
            # Over the candle's open of 110 and under its high of 111.1: a
            # level the price has to reach rather than one it already passed,
            # which is the case where the strategy has chosen its own order.
            return 110.5

        async def get_entry_order(self, current_time, pair, price, side, retry_count, tag):
            # A bid no candle here reaches. If this were asked, there would be
            # no entry at all rather than an entry at the breakout.
            return OrderSpec(
                order_type=OrderType.LIMIT, price=price * 0.10, time_in_force_seconds=3600
            )

    trades, _ = _build(_TargetedAndLimited, [100.0, 100.0, 110.0, 120.0, 120.0]).run()

    # The entry happened, and it happened at the target the strategy set.
    assert [trade.entry_price for trade in trades] == pytest.approx([110.5])


class _CurrentCandleOpenTargetStrategy(_EnterThenExitStrategy):
    """Calculate the target from the callback-visible current candle open."""

    observations: list[tuple[object, str, float, float | None, int, int]] = []

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = 0
        return rows

    async def long_entry_target(self, context, tag):
        analyzed = self.dp.get_analyzed_dataframe(context.pair, self.timeframe, context.time)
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

    assert strategy_cls.observations == [(_EPOCH + timedelta(hours=2), _PAIR, 110.0, 110.0, 2, 2)]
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

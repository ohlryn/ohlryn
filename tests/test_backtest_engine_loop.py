"""Contract checks for the event-driven backtest engine."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

from ohlryn.backtest.engine import Backtester, StrategyRun
from ohlryn.backtest.engine.data import HistoricalDataSource
from ohlryn.backtest.engine.loop import _declares_own
from ohlryn.strategy import IStrategy

_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)
_PAIR = "TOY/USDT"
_TIMEFRAME = "1h"


class _EnterThenExitStrategy(IStrategy):
    """Enter on the second candle and exit on the fourth."""

    can_short = False
    custom_leverage = 1

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [int(position == 1) for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [int(position == 3) for position in range(len(rows))]
        return rows

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return 100.0


class _RankingStrategy(_EnterThenExitStrategy):
    async def rank_candidates(self, current_time, candidates):
        return candidates


def _toy_frame(
    closes: list[float], start_offset: int = 0, opens: list[float] | None = None
) -> pd.DataFrame:
    dates = pd.DatetimeIndex(
        [_EPOCH + timedelta(hours=start_offset + offset) for offset in range(len(closes))]
    ).as_unit("ns")
    # Opening and closing at the same price keeps most cases simple; a case that
    # has to tell the two apart states its own opens, and the range then spans
    # both so the candle stays consistent.
    opens = list(opens) if opens is not None else list(closes)
    frame = pd.DataFrame(
        {
            "date": dates,
            "open": opens,
            "high": [max(pair) * 1.01 for pair in zip(opens, closes, strict=True)],
            "low": [min(pair) * 0.99 for pair in zip(opens, closes, strict=True)],
            "close": closes,
            "volume": [1_000.0] * len(closes),
        }
    )
    frame.index = pd.DatetimeIndex(frame["date"])
    frame.index.name = None
    return frame


class _FrameDataSource(HistoricalDataSource):
    """A data source serving one in-memory frame for every instrument.

    Every instrument therefore runs an identical price series. Tests that trade
    more than one rely on that: it makes them signal on the same candle, so what
    decides between them is the ranking and the open-position budget rather than
    a difference in their data.
    """

    def __init__(self, frame: pd.DataFrame, **kwargs) -> None:
        super().__init__(**kwargs)
        self._frame = frame

    def load_ohlcv_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        # Each instrument gets its own copy so a stage that writes a column onto
        # one cannot reach the others through a frame they all share.
        key = (pair, timeframe)
        if key not in self.dataframes:
            self.dataframes[key] = self._frame.copy()
        return super().load_ohlcv_data(pair, timeframe)


def _kwargs(strategy_cls, closes, session="always_open", pairs=None, opens=None, **overrides):
    from ohlryn.backtest.engine.market import MarketType

    # The instruments under test are whichever the runs trade, so a case that
    # supplies its own runs does not restate their pairs to get a session map.
    if pairs is None:
        runs = overrides.get("strategy_runs")
        pairs = [pair for run in runs for pair in run.pairs] if runs else [_PAIR]
    pairs = list(dict.fromkeys(pairs))
    start = _EPOCH
    end = _EPOCH + timedelta(hours=len(closes))
    session_map = dict.fromkeys(pairs, session)
    provider = _FrameDataSource(
        _toy_frame(closes, opens=opens),
        start_date=start,
        end_date=end,
        data_dir="/nonexistent",
        market_type=MarketType.CRYPTO,
        exchange="toy",
        pair_session_map=session_map,
    )
    kwargs = {
        "start_date": start,
        "end_date": end,
        "strategy_runs": [
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=pairs,
                strategy_cls=strategy_cls,
                strategy_id="toy",
            )
        ],
        "data_dir": "/nonexistent",
        "market_type": "crypto",
        "exchange": "toy",
        "initial_capital": 1_000.0,
        "commission_rate": 0.0,
        "slippage_rate": 0.0,
        "margin_mode": "cross",
        "maintenance_margin_rate": 0.01,
        "apply_funding_fee": False,
        "pair_session_map": session_map,
        "data_provider": provider,
    }
    kwargs.update(overrides)
    return kwargs


def _build(strategy_cls, closes, session="always_open", pairs=None, opens=None, **overrides):
    return Backtester(
        **_kwargs(strategy_cls, closes, session=session, pairs=pairs, opens=opens, **overrides)
    )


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

    assert engine._has_ranking["toy"] is False
    assert engine._has_grid["toy"] is False


def test_a_strategy_declaring_its_own_candidate_ranking_is_detected():
    engine = _build(_RankingStrategy, [100.0, 100.0, 110.0, 120.0, 120.0])

    assert engine._has_ranking["toy"] is True


def test_capability_detection_reads_the_declaring_class_not_one_named_base():
    # A strategy on any base inherits the contract default, so only a class
    # that declares the name itself counts as overriding it.
    assert _declares_own(_EnterThenExitStrategy, "rank_candidates") is False
    assert _declares_own(_RankingStrategy, "rank_candidates") is True
    assert _declares_own(IStrategy, "rank_candidates") is False


def test_a_cash_account_is_refused_rather_than_skipping_liquidation():
    with pytest.raises(ValueError, match="cross or isolated"):
        _build(_EnterThenExitStrategy, [100.0, 100.0], margin_mode="cash")


def test_a_session_profile_is_stated_by_the_caller_not_assumed():
    # Deriving it from the venue would put a calendar policy in the engine and
    # let an unstated pair silently trade a different timeline.
    kwargs = _kwargs(_EnterThenExitStrategy, [100.0, 100.0])
    del kwargs["pair_session_map"]

    with pytest.raises(TypeError, match="pair_session_map"):
        Backtester(**kwargs)


def test_a_pair_without_a_stated_session_profile_is_refused():
    kwargs = _kwargs(_EnterThenExitStrategy, [100.0, 100.0])
    kwargs["pair_session_map"] = {}

    with pytest.raises(ValueError, match="missing a calendar profile"):
        Backtester(**kwargs)


def test_a_missing_bar_answers_empty_rather_than_absent():
    # Callers ask `bar.empty`; answering None would invert that branch.
    engine = _build(_EnterThenExitStrategy, [100.0, 101.0, 102.0])
    proxy = engine.strategy_map[(_PAIR, "toy")].dp
    proxy.load_ohlcv_data(_PAIR, _TIMEFRAME)

    bar = proxy.get_latest_bar(_PAIR, _TIMEFRAME, _EPOCH - timedelta(days=1))

    assert bar is not None
    assert bar.empty


class _ScheduledStrategy(_EnterThenExitStrategy):
    """Switch an indicator parameter part-way through the run."""

    threshold = 1
    indicator_param_keys = ["threshold"]
    seen: set[int] = set()
    param_schedule = [
        {
            "start": "2026-01-01T02:00:00+00:00",
            "end": "2026-01-01T04:00:00+00:00",
            "params": {"threshold": 2},
        }
    ]

    async def calculate_indicators(self, pair, dataframe):
        type(self).seen = type(self).seen | {self.threshold}
        rows = dataframe.copy()
        rows["threshold_used"] = self.threshold
        return rows


def test_a_scheduled_parameter_reaches_the_strategy_while_its_interval_owns_the_clock():
    engine = _build(_ScheduledStrategy, [100.0] * 6)
    strategy = engine.strategy_map[(_PAIR, "toy")]

    engine.run()

    # The interval covers 02:00-04:00, so the scheduled value has to have been
    # in effect during it and the declared value outside it. Recording on every
    # call makes an unfired schedule visible as a single-valued history.
    assert strategy.seen == {1, 2}, strategy.seen


def test_the_candle_file_layout_is_one_convention_for_both_asset_classes():
    from pathlib import Path

    from ohlryn.backtest.engine.data import resolve_data_file

    root = Path("/data")

    assert resolve_data_file(
        "ETH/USDT:USDT", "15m", data_dir=root, exchange="binance", market_type="crypto"
    ) == root / "binance" / "futures" / "ETH_USDT_USDT-15m-futures.feather"

    assert resolve_data_file(
        "ETH/USDT", "15m", data_dir=root, exchange="binance", market_type="crypto"
    ) == root / "binance" / "ETH_USDT-15m.feather"

    assert resolve_data_file(
        "AAPL", "1d", data_dir=root, exchange="us", market_type="stocks"
    ) == root / "stocks" / "us" / "1d" / "AAPL.parquet"


def _write_candles(venue: Path, pair: str, hours: int, start_offset: int) -> None:
    frame = _toy_frame([100.0] * hours, start_offset=start_offset)
    frame = frame[["date", "open", "high", "low", "close", "volume"]]
    frame.reset_index(drop=True).to_feather(venue / f"{pair}-1h.feather")


def test_a_run_window_is_bounded_by_the_pair_that_runs_out_first(tmp_path):
    from ohlryn.backtest.engine import get_data_end_date, get_data_start_date

    venue = tmp_path / "binance"
    venue.mkdir()
    # AAA spans 00:00-05:00, BBB spans 02:00-04:00. No bound is shared, so
    # taking the wrong end of either range gives a different answer.
    _write_candles(venue, "AAA_USDT", hours=6, start_offset=0)
    _write_candles(venue, "BBB_USDT", hours=3, start_offset=2)

    pairs = ["AAA/USDT", "BBB/USDT"]
    common = {"data_dir": tmp_path, "exchange": "binance", "market_type": "crypto"}

    # The earliest instant any pair can be asked about.
    assert get_data_start_date(pairs, "1h", **common) == _EPOCH
    # BBB runs out first, so the window cannot reach AAA's later candles.
    assert get_data_end_date(pairs, "1h", **common) == _EPOCH + timedelta(hours=4)


def test_a_pair_without_a_file_does_not_narrow_the_window_it_says_nothing_about(tmp_path):
    from ohlryn.backtest.engine import get_data_start_date

    venue = tmp_path / "binance"
    venue.mkdir()
    _write_candles(venue, "AAA_USDT", hours=3, start_offset=2)

    common = {"data_dir": tmp_path, "exchange": "binance", "market_type": "crypto"}

    assert get_data_start_date(["AAA/USDT", "GHOST/USDT"], "1h", **common) == _EPOCH + timedelta(
        hours=2
    )
    # With no file at all there is no window to report.
    assert get_data_start_date(["GHOST/USDT"], "1h", **common) is None


def test_a_stated_session_profile_reaches_whatever_loads_the_candles():
    # A profile the caller states has to survive an injected source, or the run
    # trades a timeline nobody asked for.
    engine = _build(_EnterThenExitStrategy, [100.0] * 4, session="us_rth")

    assert engine.data_provider.pair_session_map == {_PAIR: "us_rth"}


def test_a_session_bound_pair_drops_its_out_of_session_candles(tmp_path):
    # The toy candles are hourly from midnight UTC, outside US regular hours, so
    # a session-bound pair keeps none of them and an always-open pair keeps all.
    from ohlryn.backtest.engine.data import HistoricalDataSource
    from ohlryn.backtest.engine.market import MarketType

    venue = tmp_path / "binance"
    venue.mkdir()
    _write_candles(venue, "AAA_USDT", hours=4, start_offset=0)

    def source(session: str) -> HistoricalDataSource:
        return HistoricalDataSource(
            start_date=_EPOCH,
            end_date=_EPOCH + timedelta(hours=8),
            data_dir=tmp_path,
            market_type=MarketType.CRYPTO,
            exchange="binance",
            pair_session_map={"AAA/USDT": session},
        )

    assert source("us_rth").load_ohlcv_data("AAA/USDT", "1h").empty
    assert not source("always_open").load_ohlcv_data("AAA/USDT", "1h").empty


class _WeightedStrategy(_EnterThenExitStrategy):
    """Size positions from a weighting the strategy keys by hour of day."""

    hour_weights: dict[int, float] = {}
    custom_risk: dict[str, float] = {}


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
                strategy_id="toy",
                strategy_params={"hour_weights": {"9": 0.5, "14": 1.5}},
            )
        ],
    )

    strategy = engine.strategy_map[(_PAIR, "toy")]

    assert strategy.hour_weights == {9: 0.5, 14: 1.5}
    assert strategy.hour_weights.get(9) == 0.5


class _redacted_22519de132dfa21e(_EnterThenExitStrategy):
    """Place one resting level below the market and never signal an entry."""

    level_price = 95.0

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = 0
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = 0
        return rows

    async def grid_entries(self, current_time, pair):
        from ohlryn.models.trade import GridEntry, PositionSide

        return [
            GridEntry(
                level=1,
                price=type(self).level_price,
                position_side=PositionSide.LONG,
                stake_amount=100.0,
            )
        ]


def test_a_grid_level_the_candle_reaches_opens_a_position_without_an_entry_signal():
    # The ladder is its own entry path: a strategy that only rests levels still
    # trades, so a run that never reaches the grid stage reports a flat account.
    # The candle opens at 92 below the level at 95 and closes back at 94, so a
    # fill at the level, at the close, or at the open are three distinct prices
    # and only the open is a resting order taking its price improvement.
    engine = _build(_redacted_22519de132dfa21e, [100.0, 100.0, 94.0, 94.0], opens=[100.0, 100.0, 92.0, 94.0])

    trades, _ = engine.run()

    assert engine._has_grid["toy"] is True
    assert len(trades) == 1
    assert trades[0].entry_price == pytest.approx(92.0)


def test_a_level_the_market_never_reaches_stays_unfilled():
    engine = _build(_redacted_22519de132dfa21e, [100.0, 100.0, 99.0, 99.0])

    trades, _ = engine.run()

    # Asserting the ladder was consulted separates "the market stayed above the
    # level" from "the grid stage never ran", which look the same from here.
    assert engine._has_grid["toy"] is True
    assert trades == []


class _AdjustingStrategy(_EnterThenExitStrategy):
    """Add to the position once, on the candle after the entry."""

    position_adjustment_enable = True
    max_position_adjustments: int | None = None

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = 0
        return rows

    async def adjust_trade_position(
        self,
        current_time,
        trade,
        current_rate,
        current_profit,
        min_stake=None,
        max_stake=None,
        **kwargs,
    ):
        if trade.nr_of_successful_entries > 1:
            return None
        return 100.0


def test_a_strategy_that_adds_to_its_position_records_a_second_entry():
    engine = _build(_AdjustingStrategy, [100.0, 100.0, 100.0, 100.0, 100.0])

    trades, _ = engine.run()

    assert len(trades) == 1
    assert trades[0].nr_of_successful_entries == 2


def test_the_entry_scale_does_not_reach_an_addition_to_an_open_position():
    # Only the opening stake is scaled. Halving the entry and then adding the
    # full requested amount is a different total from halving both, so this
    # tells the two apart rather than asserting the scale merely applied.
    unscaled, _ = _build(_AdjustingStrategy, [100.0] * 5).run()
    scaled, _ = _build(
        _AdjustingStrategy, [100.0] * 5, risk_manager=_StubRiskService(entry_scale=0.5)
    ).run()

    opening = unscaled[0].stake_amount
    addition = unscaled[0].max_stake_amount - opening

    assert scaled[0].stake_amount == pytest.approx(opening / 2)
    # Had the scale reached the addition too, the peak would be half of both.
    assert scaled[0].max_stake_amount == pytest.approx(opening / 2 + addition)


def test_an_adjustment_budget_of_zero_leaves_the_position_as_opened():
    # The cap is counted against entries and exits already recorded, so a
    # strategy that opts in but budgets nothing must not add.
    engine = _build(
        _AdjustingStrategy,
        [100.0, 100.0, 100.0, 100.0, 100.0],
        strategy_runs=[
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=[_PAIR],
                strategy_cls=_AdjustingStrategy,
                strategy_id="toy",
                strategy_params={"max_position_adjustments": 0},
            )
        ],
    )

    trades, _ = engine.run()

    assert len(trades) == 1
    assert trades[0].nr_of_successful_entries == 1


def _exit_profit_only_run(flag: bool):
    return _build(
        _EnterThenExitStrategy,
        [100.0, 100.0, 100.0, 90.0, 90.0, 90.0, 90.0],
        strategy_runs=[
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=[_PAIR],
                strategy_cls=_EnterThenExitStrategy,
                strategy_id="toy",
                strategy_params={"exit_profit_only": flag},
            )
        ],
    ).run()


def test_an_exit_signal_is_declined_while_the_position_is_under_water():
    # The signal lands on the fifth candle and the run ends on the seventh, so
    # a declined exit shows up as the position surviving to the end of the run
    # rather than as an account that never closed anything.
    declined, _ = _exit_profit_only_run(True)
    honoured, _ = _exit_profit_only_run(False)

    assert honoured[0].exit_date == _EPOCH + timedelta(hours=4)
    assert declined[0].exit_date == _EPOCH + timedelta(hours=6)


class _ShortStrategy(_EnterThenExitStrategy):
    """Sell into the second candle and never buy."""

    can_short = True

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = 0
        rows["enter_short"] = [int(position == 1) for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = 0
        rows["exit_short"] = 0
        return rows


def test_a_short_entry_is_scaled_by_the_same_service_as_a_long_one():
    # Selling and buying reach the entry through separate branches, so a scale
    # honoured on one says nothing about the other.
    closes = [100.0, 100.0, 90.0, 80.0, 80.0]
    from ohlryn.models.trade import PositionSide

    unscaled, _ = _build(_ShortStrategy, closes).run()
    halved, _ = _build(_ShortStrategy, closes, risk_manager=_StubRiskService(entry_scale=0.5)).run()

    assert unscaled[0].side is PositionSide.SHORT
    assert halved[0].stake_amount == pytest.approx(unscaled[0].stake_amount / 2)


class _CappedStrategy(_EnterThenExitStrategy):
    """Hold at most one position and prefer the last-named instrument."""

    max_open_trades = 1

    async def rank_candidates(self, current_time, candidates):
        return sorted(candidates, key=lambda candidate: candidate.pair, reverse=True)


def test_a_ranked_run_fills_its_open_position_budget_in_ranked_order():
    # Both instruments signal on the same candle, so which one trades is
    # decided by the ranking and how many by the cap.
    engine = _build(_CappedStrategy, [100.0, 100.0, 110.0, 120.0], pairs=["AAA/USDT", "BBB/USDT"])

    trades, _ = engine.run()

    assert engine._has_ranking["toy"] is True
    assert [trade.pair for trade in trades] == ["BBB/USDT"]


def test_a_ranked_entry_is_scaled_by_the_service_too():
    # The ranked branch sizes its entries separately from the signalled one.
    closes = [100.0, 100.0, 110.0, 120.0]
    unscaled, _ = _build(_CappedStrategy, closes, pairs=["AAA/USDT", "BBB/USDT"]).run()
    halved, _ = _build(
        _CappedStrategy,
        closes,
        pairs=["AAA/USDT", "BBB/USDT"],
        risk_manager=_StubRiskService(entry_scale=0.5),
    ).run()

    assert halved[0].stake_amount == pytest.approx(unscaled[0].stake_amount / 2)


def test_a_ranked_run_refusing_every_entry_stays_flat():
    trades, _ = _build(
        _CappedStrategy,
        [100.0, 100.0, 110.0, 120.0],
        pairs=["AAA/USDT", "BBB/USDT"],
        risk_manager=_StubRiskService(entry_scale=0.0),
    ).run()

    assert trades == []


def test_a_position_cap_of_two_lets_both_instruments_trade():
    # The contrast to the case above: same instruments, same candles, only the
    # budget differs, so a cap that stopped being read shows up as these two
    # agreeing.
    engine = _build(
        _CappedStrategy,
        [100.0, 100.0, 110.0, 120.0],
        strategy_runs=[
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=["AAA/USDT", "BBB/USDT"],
                strategy_cls=_CappedStrategy,
                strategy_id="toy",
                strategy_params={"max_open_trades": 2},
            )
        ],
    )

    trades, _ = engine.run()

    assert sorted(trade.pair for trade in trades) == ["AAA/USDT", "BBB/USDT"]


class _StubRiskService:
    """The smallest service the published risk contract describes."""

    def __init__(self, *, close_from=None, entry_scale=1.0):
        self._close_from = close_from
        self._entry_scale = entry_scale

    def is_defensive(self, strategy_id, current_time):
        # Strategy source asks this one; nothing in a run consults it.
        return False

    def should_close_positions(self, strategy_id, current_time):
        return self._close_from is not None and current_time >= self._close_from

    def get_entry_scale(self, strategy_id, current_time):
        return self._entry_scale


def test_an_injected_risk_service_can_flatten_a_position_mid_run():
    engine = _build(
        _EnterThenExitStrategy,
        [100.0, 100.0, 100.0, 100.0, 100.0],
        risk_manager=_StubRiskService(close_from=_EPOCH + timedelta(hours=3)),
    )

    trades, _ = engine.run()

    assert len(trades) == 1
    assert not trades[0].is_open
    assert trades[0].exit_date == _EPOCH + timedelta(hours=3)


def test_an_injected_risk_service_scales_the_stake_it_lets_through():
    unscaled, _ = _build(_EnterThenExitStrategy, [100.0, 100.0, 110.0, 120.0, 120.0]).run()
    halved, _ = _build(
        _EnterThenExitStrategy,
        [100.0, 100.0, 110.0, 120.0, 120.0],
        risk_manager=_StubRiskService(entry_scale=0.5),
    ).run()

    assert halved[0].stake_amount == pytest.approx(unscaled[0].stake_amount / 2)


def test_a_risk_service_that_refuses_every_signalled_entry_leaves_the_account_flat():
    trades, _ = _build(
        _EnterThenExitStrategy,
        [100.0, 100.0, 110.0, 120.0, 120.0],
        risk_manager=_StubRiskService(entry_scale=0.0),
    ).run()

    assert trades == []


def test_a_refusing_risk_service_does_not_hold_back_a_resting_ladder():
    # A level filling against the market is not a decision the run takes on the
    # candle, so the entry scale is not consulted there. Anyone reading the
    # refusal above as account-wide would size an unscaled ladder.
    trades, _ = _build(
        _redacted_22519de132dfa21e,
        [100.0, 100.0, 94.0, 94.0],
        opens=[100.0, 100.0, 92.0, 94.0],
        risk_manager=_StubRiskService(entry_scale=0.0),
    ).run()

    assert len(trades) == 1


def _loop_syntax_tree():
    import ast
    import inspect

    from ohlryn.backtest.engine import loop as loop_module

    return ast.parse(inspect.getsource(loop_module))


def _callbacks_the_loop_consults() -> set[str]:
    """Names read directly off the risk service the loop was handed.

    Only direct reads are visible here, which is why the companion test below
    refuses to let the service be bound to a plain name in the first place.
    """
    import ast

    return {
        node.attr
        for node in ast.walk(_loop_syntax_tree())
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "risk_manager"
    }


def test_the_published_risk_contract_names_every_callback_the_loop_consults():
    # Derived from the loop rather than restated, so a callback added there
    # without being published fails here instead of in a consumer's run.
    from ohlryn.strategy.services import RiskManager

    consulted = _callbacks_the_loop_consults()

    assert consulted, "found no risk callbacks to check"
    assert consulted <= set(vars(RiskManager))


def test_the_loop_reaches_the_risk_service_only_by_naming_it_each_time():
    # The check above can only see reads spelled against the service itself.
    # Letting the loop park it under another name would hide a callback from
    # that check without hiding it from a consumer, so forbid the aliasing.
    import ast

    aliased = [
        target.id
        for node in ast.walk(_loop_syntax_tree())
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "risk_manager"
        for target in node.targets
        if isinstance(target, ast.Name)
    ]

    assert aliased == [], aliased


def test_the_defensive_state_question_stays_published():
    # It is the one callback with no caller in this package, so nothing else
    # here would notice it being dropped -- only strategy source would.
    from ohlryn.strategy.services import RiskManager

    assert "is_defensive" in vars(RiskManager)


def _risk_service_without(omitted: str):
    """A service answering every published callback except the named one."""
    answers = {
        "is_defensive": lambda self, strategy_id, current_time: False,
        "should_close_positions": lambda self, strategy_id, current_time: True,
        "get_entry_scale": lambda self, strategy_id, current_time: 1.0,
    }
    return type("PartialRiskService", (), {k: v for k, v in answers.items() if k != omitted})()


@pytest.mark.parametrize("omitted", sorted(_callbacks_the_loop_consults()))
def test_a_service_missing_a_published_callback_fails_on_the_candle_that_needs_it(omitted):
    # The contract is load-bearing, not advisory: a service that skips one of
    # its callbacks does not degrade quietly, it stops the run.
    with pytest.raises(AttributeError, match=omitted):
        _build(
            _EnterThenExitStrategy,
            [100.0, 100.0, 110.0, 120.0, 120.0],
            risk_manager=_risk_service_without(omitted),
        ).run()


class _WeightedRunStrategy(_EnterThenExitStrategy):
    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        # Size from the share of the account this strategy may draw on, which
        # is the only place a capital weight becomes visible.
        return self.executor.get_capital(self.strategy_id)


def test_two_strategies_in_one_run_are_capped_by_their_capital_shares():
    engine = _build(
        _WeightedRunStrategy,
        [100.0, 100.0, 110.0, 120.0, 120.0],
        strategy_runs=[
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=["AAA/USDT"],
                strategy_cls=_WeightedRunStrategy,
                strategy_id="major",
                capital_weight=0.75,
            ),
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=["BBB/USDT"],
                strategy_cls=_WeightedRunStrategy,
                strategy_id="minor",
                capital_weight=0.25,
            ),
        ],
    )

    trades, _ = engine.run()

    stakes = {trade.strategy_id: trade.stake_amount for trade in trades}
    assert stakes["major"] == pytest.approx(stakes["minor"] * 3)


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
                strategy_id="toy",
                strategy_params={"custom_risk": {"AAA/USDT": 0.01}, "hour_weights": {"9": 0.5}},
                pair_params={"AAA/USDT": {"custom_risk": {"AAA/USDT": 0.05}}},
            )
        ],
    )

    overridden = engine.strategy_map[("AAA/USDT", "toy")]
    plain = engine.strategy_map[("BBB/USDT", "toy")]

    assert overridden is not plain
    assert overridden.custom_risk == {"AAA/USDT": 0.05}
    assert plain.custom_risk == {"AAA/USDT": 0.01}
    # The override carries the run's other parameters, narrowed the same way.
    assert overridden.hour_weights == {9: 0.5}


class _LeveredStrategy(_EnterThenExitStrategy):
    custom_leverage = 50

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = 0
        return rows

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return 500.0


def test_a_levered_position_is_liquidated_when_the_market_runs_through_its_margin():
    # At fifty times leverage the margin is gone by a two per cent adverse move;
    # the drop here is far past that so the check cannot be missed by a rounding
    # argument. The position has to be closed by the liquidation stage rather
    # than riding the fall down to the exit signal.
    engine = _build(_LeveredStrategy, [100.0, 100.0, 100.0, 60.0, 60.0])

    trades, _ = engine.run()

    assert len(trades) == 1
    assert not trades[0].is_open
    assert trades[0].custom_data.get("exit_tag") == "liquidation"
    assert trades[0].exit_date == _EPOCH + timedelta(hours=3)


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
                strategy_id="toy",
                strategy_params={"custom_risk": {_PAIR: 0.02}},
            )
        ],
    )

    assert engine.strategy_map[(_PAIR, "toy")].custom_risk == {_PAIR: 0.02}

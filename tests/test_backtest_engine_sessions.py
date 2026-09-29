"""Which candles a run is served: calendar profiles, windows and file layout."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from _engine_backtest import (
    _EPOCH,
    _PAIR,
    Backtester,
    HistoricalDataSource,
    _build,
    _EnterThenExitStrategy,
    _frame,
    _kwargs,
)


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


def test_the_candle_file_layout_is_one_convention_for_both_asset_classes():
    from pathlib import Path

    from ohlryn.backtest.engine.data import resolve_data_file

    root = Path("/data")

    assert (
        resolve_data_file(
            "ETH/USDT:USDT", "15m", data_dir=root, exchange="binance", market_type="crypto"
        )
        == root / "binance" / "futures" / "ETH_USDT_USDT-15m-futures.feather"
    )

    assert (
        resolve_data_file(
            "ETH/USDT", "15m", data_dir=root, exchange="binance", market_type="crypto"
        )
        == root / "binance" / "ETH_USDT-15m.feather"
    )

    assert (
        resolve_data_file("AAPL", "1d", data_dir=root, exchange="us", market_type="stocks")
        == root / "stocks" / "us" / "1d" / "AAPL.parquet"
    )


def _write_candles(venue: Path, pair: str, hours: int, start_offset: int) -> None:
    frame = _frame([100.0] * hours, start_offset=start_offset)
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


def test_a_pair_long_behind_the_rest_is_delisted_and_does_not_bound_the_end(tmp_path):
    from ohlryn.backtest.engine import get_data_end_date

    venue = tmp_path / "binance"
    venue.mkdir()
    # AAA is the newest, BBB is an hour behind it and CCC stopped two days
    # before. Only BBB may bound the end: past it BBB would read as delisted
    # when it is merely not updated yet.
    _write_candles(venue, "AAA_USDT", hours=60, start_offset=0)
    _write_candles(venue, "BBB_USDT", hours=59, start_offset=0)
    _write_candles(venue, "CCC_USDT", hours=6, start_offset=0)

    pairs = ["AAA/USDT", "BBB/USDT", "CCC/USDT"]
    common = {"data_dir": tmp_path, "exchange": "binance", "market_type": "crypto"}

    assert get_data_end_date(
        pairs, "1h", delisted_after=timedelta(days=1), **common
    ) == _EPOCH + timedelta(hours=58)
    # Unstated, every pair still bounds it.
    assert get_data_end_date(pairs, "1h", **common) == _EPOCH + timedelta(hours=5)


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
    # The candles are hourly from midnight UTC, outside US regular hours, so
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


def test_two_strategies_may_trade_their_own_calendars_in_one_run():
    """세션은 전략이 진술하고, 각 종목은 자기 것만 걷는다.

    한 run이 걷는 타임라인은 실제로 자료가 있는 순간들의 합집합이고, 그 순간에
    봉이 없는 종목은 그 step에서 건너뛴다. 그래서 서로 다른 세션의 종목이 한 run에
    공존하는 데 루프가 타임라인을 둘 들 이유가 없다. 같은 종목을 두 전략이 다른
    세션으로 거래하는 것은 여전히 모순이며 위에서 거부한다.
    """
    import asyncio
    from datetime import UTC, datetime

    from _engine_backtest import _build, _EnterThenExitStrategy, _frame

    start = datetime(2026, 1, 5, tzinfo=UTC)  # 월요일
    always, restricted = "ALWAYS/USDT", "RTH/USDT"
    closes = [100.0 + (index % 5) for index in range(120)]
    full = _frame(closes, start=start)
    # us_rth가 남기는 것과 같은 모양: 평일 장중 봉만 갖는 종목.
    session_bound = full.loc[[ts for ts in full.index if ts.weekday() < 5 and 14 <= ts.hour <= 20]]
    assert len(session_bound) < len(full)

    backtester = _build(
        _EnterThenExitStrategy,
        closes,
        pairs=[always, restricted],
        pair_frames={always: full, restricted: session_bound},
        start=start,
        pair_session_map={always: "always_open", restricted: "us_rth"},
    )
    trades, equity = asyncio.run(backtester.run_async())

    by_pair = {trade.pair: trade for trade in trades}
    assert set(by_pair) == {always, restricted}
    # 세션에 묶인 종목은 자기 세션 안에서만 거래하고, 열린 종목은 그 밖에서도 한다.
    assert 14 <= by_pair[restricted].entry_date.hour <= 20
    assert by_pair[always].entry_date.hour < 14
    # 타임라인은 합집합이라 봉이 더 많은 쪽을 따른다.
    assert len(equity) == len(full)


def test_loop_checks_each_calendar_only_once_per_instant(monkeypatch):
    from collections import Counter
    from datetime import UTC, datetime

    from _engine_backtest import StrategyRun

    from ohlryn.backtest.engine import loop
    from ohlryn.calendar import CalendarId

    always, restricted = "ALWAYS/USDT", "RTH/USDT"
    backtester = _build(
        _EnterThenExitStrategy,
        [100.0 + (index % 5) for index in range(24)],
        start=datetime(2026, 1, 5, tzinfo=UTC),
        pair_session_map={always: "always_open", restricted: "us_rth"},
        strategy_runs=[
            StrategyRun("1h", [always], _EnterThenExitStrategy, strategy_id="a"),
            StrategyRun("1h", [always], _EnterThenExitStrategy, strategy_id="b"),
            StrategyRun("1h", [restricted], _EnterThenExitStrategy, strategy_id="rth"),
        ],
    )
    calls = Counter()
    decisions = {}
    original = loop.is_order_eligible

    def counting(calendar, instant):
        calls[(calendar.id, instant)] += 1
        decision = original(calendar, instant)
        decisions.setdefault(calendar.id, set()).add(decision)
        return decision

    monkeypatch.setattr(loop, "is_order_eligible", counting)
    backtester.run()

    assert calls
    assert max(calls.values()) == 1
    assert decisions[CalendarId.US_RTH] == {False, True}


def test_one_instrument_may_be_worked_on_two_calendars_by_two_strategies():
    """한 종목을 두 전략이 서로 다른 세션으로 다루면 각자 다른 봉을 읽는다.

    공유 소스는 둘이 합의한 것만 거르므로 의견이 갈리면 가장 넓은 집합을 서빙하고,
    좁히는 일은 각 전략의 view가 한다 — 필터는 봉을 지울 수는 있어도 되살릴 수는
    없기 때문이다.
    """
    from datetime import UTC, datetime

    from _engine_backtest import StrategyRun, _build, _EnterThenExitStrategy, _frame

    start = datetime(2026, 1, 5, tzinfo=UTC)  # 월요일
    pair = "SHARED/USDT"
    closes = [100.0 + (index % 5) for index in range(120)]
    frame = _frame(closes, start=start)

    backtester = _build(
        _EnterThenExitStrategy,
        closes,
        pairs=[pair],
        pair_frames={pair: frame},
        start=start,
        pair_session_map={pair: "always_open"},
        strategy_runs=[
            StrategyRun(
                timeframe="1h",
                pairs=[pair],
                strategy_cls=_EnterThenExitStrategy,
                strategy_id="open",
            ),
            StrategyRun(
                timeframe="1h",
                pairs=[pair],
                strategy_cls=_EnterThenExitStrategy,
                strategy_id="session",
                calendar="us_rth",
            ),
        ],
    )
    assert backtester.strategy_session_map[(pair, "open")] == "always_open"
    assert backtester.strategy_session_map[(pair, "session")] == "us_rth"

    opened = backtester.strategy_map[(pair, "open")].dp.load_ohlcv_data(pair, "1h")
    restricted = backtester.strategy_map[(pair, "session")].dp.load_ohlcv_data(pair, "1h")
    assert len(restricted) < len(opened)
    assert set(restricted["date"]) < set(opened["date"])


def _quoted(traded: int, flat: int, *, volume: float = 0.0, moving: bool = False):
    import pandas as pd

    rows = traded + flat
    close = [100.0 + i for i in range(traded)] + [
        (100.0 + traded + i if moving else 90.0) for i in range(flat)
    ]
    return pd.DataFrame(
        {
            "date": pd.date_range(_EPOCH, periods=rows, freq="1h", tz="UTC"),
            "open": close,
            "high": close,
            "low": close,
            "close": close,
            "volume": [10.0] * traded + [volume] * flat,
        }
    )


@pytest.mark.parametrize(
    ("frame", "kept"),
    [
        # Settled: a day and more of one price and no volume -- cut where it traded.
        (_quoted(6, 30), 6),
        # A quiet stretch no longer than a day is an illiquid pair, not a settlement.
        (_quoted(6, 24), 30),
        # No volume but a moving price is still being quoted by someone.
        (_quoted(6, 30, moving=True), 36),
        # Volume at the end is a pair still trading, however flat before.
        (_quoted(6, 30, volume=1.0), 36),
    ],
    ids=["settled", "quiet-day", "moving", "trading"],
)
def test_only_a_long_flat_volumeless_tail_is_trimmed(frame, kept):
    from ohlryn.backtest.engine.data import trim_settled_tail

    assert len(trim_settled_tail(frame)) == kept


def test_a_settled_pair_quoted_flat_does_not_bound_the_end(tmp_path):
    from ohlryn.backtest.engine import get_data_end_date

    venue = tmp_path / "binance"
    venue.mkdir()
    _write_candles(venue, "AAA_USDT", hours=60, start_offset=0)
    _quoted(6, 50).to_feather(venue / "SETTLED_USDT-1h.feather")
    common = {"data_dir": tmp_path, "exchange": "binance", "market_type": "crypto"}

    # Its flat tail reaches hour 55, which would bound the end short of AAA's
    # 59 as a pair only four hours behind. Trimmed, it stopped at hour 5.
    assert get_data_end_date(
        ["AAA/USDT", "SETTLED/USDT"], "1h", delisted_after=timedelta(days=1), **common
    ) == _EPOCH + timedelta(hours=59)

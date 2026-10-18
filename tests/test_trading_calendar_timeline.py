"""The week the trading calendar document walks through, run through the engine.

``docs/trading-calendar.md`` shows, for each kind of configuration, which candle
a strategy decides on, when, and when that decision fills, over Thanksgiving
week 2025 and the first session after the clocks changed in March 2026. Each
timeline is rendered here, every fill from a backtest that enters on that one
candle, and must be the document's line for line in both languages.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest
from _live_driver_fixtures import PAIR, CrossoverStrategy
from test_live_strategy_driver import STRATEGY_ID, _FrameSource

from ohlryn.backtest.engine import Backtester, StrategyRun
from ohlryn.backtest.engine.market import MarketType
from ohlryn.calendar import get_calendar, is_order_eligible, session_bounds
from ohlryn.data import session_candles

NEW_YORK = ZoneInfo("America/New_York")
NYSE = get_calendar("nyse_rth")
DOCS = Path(__file__).parents[1] / "docs"

SESSION = "24-hour market, 1d + nyse_rth + session_bars_from 30m, New York time"
SUMMER = "24-hour market, 1d + nyse_rth + session_bars_from 30m, UTC"
CME = "24-hour market, 15m + cme_globex, New York time"
STOCK = "stock, 1d + us_rth or nyse_rth, New York time"
DAILY = "24-hour market, 1d + always_open, UTC"


class _EntersOnce(CrossoverStrategy):
    """Enters on the one candle dated ``target`` and holds to the end."""

    target: pd.Timestamp

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["enter_long"] = (pd.DatetimeIndex(frame["date"]) == self.target).astype(int)
        return frame

    async def calculate_exit_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["exit_long"] = 0
        return frame


def _candles(start: str, end: str, step: timedelta) -> pd.DataFrame:
    dates = pd.date_range(start, end, freq=step, tz="UTC", inclusive="left").as_unit("ns")
    closes = 100 + np.arange(len(dates)) * 0.01
    frame = pd.DataFrame(
        {
            "date": dates,
            "open": closes - 0.005,
            "high": closes + 0.2,
            "low": closes - 0.2,
            "close": closes,
            "volume": 10.0,
        }
    )
    frame.index = pd.DatetimeIndex(frame["date"])
    frame.index.name = None
    return frame


async def _fills(
    frame: pd.DataFrame,
    target: datetime,
    *,
    timeframe: str,
    calendar: str,
    stock: bool = False,
    session_bars_from: str | None = None,
    after_close_fill: str = "next_session_open",
) -> list[datetime]:
    strategy = type("Enters", (_EntersOnce,), {"target": pd.Timestamp(target)})
    start = frame.index[0].to_pydatetime() + timedelta(days=7)
    end = frame.index[-1].to_pydatetime() + timedelta(days=1)
    sessions = {PAIR: "nyse_rth" if stock else "always_open"}
    market = MarketType.STOCK if stock else MarketType.CRYPTO
    engine = Backtester(
        start,
        end,
        [
            StrategyRun(
                timeframe=timeframe,
                pairs=[PAIR],
                strategy_cls=strategy,
                strategy_id=STRATEGY_ID,
                calendar=calendar,
                session_bars_from=session_bars_from,
                after_close_fill=after_close_fill,
                required_history_bars={timeframe: 1},
            )
        ],
        data_dir="/nonexistent",
        market_type=market.value,
        exchange="example-venue",
        initial_capital=1_000.0,
        commission_rate=0.0,
        slippage_rate=0.0,
        margin_mode="cross",
        maintenance_margin_rate=0.01,
        apply_funding_fee=False,
        pair_session_map=sessions,
        data_provider=_FrameSource(
            frame,
            start_date=frame.index[0].to_pydatetime(),
            end_date=end,
            data_dir="/nonexistent",
            market_type=market,
            exchange="example-venue",
            pair_session_map=sessions,
        ),
    )
    trades, _equity = await engine.run_async()
    return [pd.Timestamp(trade.entry_date).tz_convert(UTC).to_pydatetime() for trade in trades]


def _ny(moment: datetime) -> str:
    return moment.astimezone(NEW_YORK).strftime("%a %m-%d %H:%M")


def _utc(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%a %m-%d %H:%M")


def _session(day: str) -> tuple[datetime, datetime]:
    bounds = session_bounds(get_calendar("nyse_rth"), pd.Timestamp(day).date())
    assert bounds is not None
    return bounds.opens_at.astimezone(UTC), bounds.closes_at.astimezone(UTC)


def _span(opens: datetime, closes: datetime, zone) -> str:
    """A candle as its day, its open and its close, a midnight close as 24:00."""

    first, last = opens.astimezone(zone), closes.astimezone(zone)
    until = "24:00" if last - first == timedelta(days=1) else f"{last:%H:%M}"
    return f"{first:%a %m-%d %H:%M}-{until}"


def _line(candle: str, *instants: str) -> str:
    return (f"{candle:<24}" + "".join(f"{instant:<18}" for instant in instants)).rstrip()


async def _filled_at(frame: pd.DataFrame, target: datetime, **kwargs) -> datetime:
    (filled,) = await _fills(frame, target, **kwargs)
    return filled


def _assert_documented(title: str, header: list[str], *rows: str) -> None:
    """The timeline titled ``title`` is exactly these lines, in both languages."""

    expected = [title, _line(*header), *rows]
    for name in ("trading-calendar.md", "trading-calendar.ko.md"):
        text = (DOCS / name).read_text(encoding="utf-8")
        blocks = [
            [row.rstrip() for row in body.splitlines()]
            for body in re.findall(r"```text\n(.*?)```", text, re.S)
            if body.startswith(f"{title}\n")
        ]
        assert blocks == [expected], name


THANKSGIVING_HALF_HOURS = _candles("2025-11-10", "2025-12-06", timedelta(minutes=30))
CLOSED = _line("Thu 11-27", "closed for Thanksgiving: no candle")


async def test_a_session_candle_of_a_24_hour_market() -> None:
    kwargs = {"timeframe": "1d", "calendar": "nyse_rth", "session_bars_from": "30m"}
    rows = []
    for day in ("2025-11-24", "2025-11-26", "2025-11-27", "2025-11-28"):
        if day == "2025-11-27":
            # Thanksgiving: the half hours are all there, the session is not.
            built, missing = session_candles(THANKSGIVING_HALF_HOURS, timedelta(minutes=30), NYSE)
            assert not missing
            assert pd.Timestamp(day).date() not in set(built["date"].dt.date)
            rows.append(CLOSED)
            continue
        opens, closes = _session(day)
        next_open = await _filled_at(THANKSGIVING_HALF_HOURS, opens, **kwargs)
        immediate = await _filled_at(
            THANKSGIVING_HALF_HOURS, opens, after_close_fill="immediate", **kwargs
        )
        rows.append(
            _line(_span(opens, closes, NEW_YORK), _ny(closes), _ny(next_open), _ny(immediate))
        )

    _assert_documented(SESSION, ["candle", "decided", "next_session_open", "immediate"], *rows)


async def test_a_session_candle_across_the_change_to_summer_time() -> None:
    frame = _candles("2026-02-23", "2026-03-14", timedelta(minutes=30))
    rows = []
    for day in ("2026-03-06", "2026-03-09"):
        opens, closes = _session(day)
        immediate = await _filled_at(
            frame,
            opens,
            timeframe="1d",
            calendar="nyse_rth",
            session_bars_from="30m",
            after_close_fill="immediate",
        )
        rows.append(_line(_span(opens, closes, UTC), _utc(closes), _utc(immediate)))

    _assert_documented(SUMMER, ["candle", "decided", "immediate"], *rows)


async def test_the_last_quarter_hour_before_the_cme_break() -> None:
    frame = _candles("2025-11-10", "2025-12-06", timedelta(minutes=15))
    kwargs = {"timeframe": "15m", "calendar": "cme_globex"}
    rows = []
    for day in ("2025-11-24", "2025-11-27", "2025-11-28"):
        last = datetime.fromisoformat(f"{day}T16:45").replace(tzinfo=NEW_YORK).astimezone(UTC)
        next_open = await _filled_at(frame, last, **kwargs)
        immediate = await _filled_at(frame, last, after_close_fill="immediate", **kwargs)
        closes = last + timedelta(minutes=15)
        rows.append(
            _line(_span(last, closes, NEW_YORK), _ny(closes), _ny(next_open), _ny(immediate))
        )

    _assert_documented(CME, ["candle", "decided", "next_session_open", "immediate"], *rows)


@pytest.mark.parametrize("calendar", ["us_rth", "nyse_rth"])
async def test_a_stocks_daily_candle(calendar) -> None:
    # A vendor dates a stock's daily candle at the session's date; the engine
    # moves it to the session's open, and drops a row on a day with no session.
    frame = _candles("2025-10-27", "2025-12-06", timedelta(days=1))
    rows = []
    for day in ("2025-11-24", "2025-11-26", "2025-11-27", "2025-11-28"):
        filled = await _fills(
            frame, pd.Timestamp(day, tz="UTC"), timeframe="1d", calendar=calendar, stock=True
        )
        if day == "2025-11-27":
            assert filled == []
            rows.append(CLOSED)
            continue
        opens, closes = _session(day)
        rows.append(_line(_span(opens, closes, NEW_YORK), _ny(closes), *map(_ny, filled)))

    _assert_documented(STOCK, ["candle", "decided", "fills"], *rows)


async def test_a_daily_candle_of_a_24_hour_market() -> None:
    frame = _candles("2025-11-10", "2025-12-06", timedelta(days=1))
    rows = []
    for day in ("2025-11-26", "2025-11-27", "2025-11-29"):
        opens = pd.Timestamp(day, tz="UTC").to_pydatetime()
        filled = await _filled_at(frame, opens, timeframe="1d", calendar="always_open")
        closes = opens + timedelta(days=1)
        rows.append(_line(_span(opens, closes, UTC), _utc(closes), _utc(filled)))

    _assert_documented(DAILY, ["candle", "decided", "fills"], *rows)


def test_us_rth_knows_no_holiday() -> None:
    # Thanksgiving morning and the Friday afternoon after its early close.
    for moment in ("2025-11-27T10:00", "2025-11-28T15:00"):
        at = datetime.fromisoformat(moment).replace(tzinfo=NEW_YORK)
        assert is_order_eligible(get_calendar("us_rth"), at)
        assert not is_order_eligible(NYSE, at)

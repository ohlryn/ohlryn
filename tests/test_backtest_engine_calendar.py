"""What a calendar profile does to a run.

:mod:`tests.test_calendar` pins what each profile calls open. This suite pins
the consequence: a bar survives when its half-open ``[open_time, open_time +
timeframe)`` interval overlaps an order-eligible instant, and an excluded bar
then reaches nothing at all -- no equity mark, no fill, no liquidation check.
Market sessions also gate fills in the loop; a strategy calendar narrows signal
evaluation while submitted orders keep following the market's own candles.

The candles are written to disk because that is where the profile is applied.
An injected in-memory source seeds the frame cache directly and never reaches
the filter, so a run built that way would state a profile and trade around the
clock.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest
from _engine_backtest import _build_on_disk, _frame

from ohlryn.backtest.engine.loop import _runtime_candle_frame
from ohlryn.backtest.engine.market import MarketType
from ohlryn.strategy import IStrategy

# 2026-01-05 is a Monday in EST (UTC-5); 2026-03-09 is the Monday after the
# 2026 US DST transition, in EDT (UTC-4).
_EST_MONDAY = datetime(2026, 1, 5, tzinfo=UTC)
_EDT_MONDAY = datetime(2026, 3, 9, tzinfo=UTC)

_PAIR = "EXAMPLE/USDT"


def test_stock_daily_label_runs_at_next_session_open_with_close_availability() -> None:
    frame = pd.DataFrame(
        {
            "date": pd.to_datetime(
                [
                    "2026-01-02T00:00:00Z",
                    "2026-01-03T00:00:00Z",
                    "2026-07-06T00:00:00Z",
                    "2026-11-27T00:00:00Z",
                ]
            ),
            "open": [100.0] * 4,
            "high": [101.0] * 4,
            "low": [99.0] * 4,
            "close": [100.0] * 4,
            "volume": [1.0] * 4,
        }
    )
    frame.index = pd.DatetimeIndex(frame["date"])
    runtime = _runtime_candle_frame(frame, "AAPL", "1d", {"AAPL": (MarketType.STOCK, "us")})
    assert list(runtime["source_timestamp"]) == list(frame["date"].iloc[[0, 2, 3]])
    assert list(runtime["date"]) == list(
        pd.to_datetime(
            [
                "2026-01-02T14:30:00Z",
                "2026-07-06T13:30:00Z",
                "2026-11-27T14:30:00Z",
            ]
        )
    )
    assert runtime["available_at"].iloc[-1] == pd.Timestamp("2026-11-27T18:00:00Z")


# The UTC hours of an hourly day that each profile keeps, on an EST Monday and
# on an EDT one. Every profile is exercised: an engine that only ever runs the
# always-open one cannot show that the other three exclude anything.
_OPEN_HOURS = {
    # Every instant is eligible.
    "always_open": (tuple(range(24)), tuple(range(24))),
    # 09:30-16:00 ET is 14:30-21:00 UTC under EST and 13:30-20:00 under EDT;
    # the bar before the open overlaps its first half hour.
    "us_rth": ((14, 15, 16, 17, 18, 19, 20), (13, 14, 15, 16, 17, 18, 19)),
    # The complement: the same bar also overlaps the pre-open half hour.
    "off_us_rth": ((*range(15), 21, 22, 23), (*range(14), 20, 21, 22, 23)),
    # Sunday 18:00 ET through Friday 17:00 ET, less the 17:00-18:00 ET
    # maintenance break.
    "cme_globex": ((*range(22), 23), (*range(21), 22, 23)),
}


class _FlatStrategy(IStrategy):
    """Never signal. What such a run shows is which candles it stepped."""

    can_short = False

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = 0
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = 0
        return rows


class _HourlyStrategy(_FlatStrategy):
    """Signal by wall-clock hour rather than by row position.

    A profile decides how many rows the strategy is handed, so a signal keyed
    to a row index would move when the profile changes and the run could no
    longer say which candle it meant.
    """

    entry_hour = 0
    exit_hour: int | None = None

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = (rows["date"].dt.hour == type(self).entry_hour).astype(int)
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        exit_hour = type(self).exit_hour
        rows["exit_long"] = (
            0 if exit_hour is None else (rows["date"].dt.hour == exit_hour).astype(int)
        )
        return rows

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return 100.0


def _day(start: datetime, hours: int = 24) -> pd.DataFrame:
    return _frame([100.0] * hours, start=start)


def _run(
    root: Path,
    candles: pd.DataFrame,
    profile: str,
    *,
    strategy_cls: type[IStrategy] = _FlatStrategy,
    **overrides,
):
    """Run one strategy over candles on disk under one calendar profile."""

    return _build_on_disk(strategy_cls, {_PAIR: candles}, root, session=profile, **overrides).run()


def _stepped_hours(root: Path, profile: str, start: datetime) -> tuple[int, ...]:
    """The UTC hours of the candles a day-long run actually stepped."""

    _, equity = _run(root, _day(start), profile)
    return tuple(instant.hour for instant in equity.index)


@pytest.mark.parametrize("profile", sorted(_OPEN_HOURS))
def test_a_run_steps_only_the_candles_its_profile_calls_open(tmp_path: Path, profile: str) -> None:
    assert _stepped_hours(tmp_path, profile, _EST_MONDAY) == _OPEN_HOURS[profile][0]


@pytest.mark.parametrize("profile", sorted(_OPEN_HOURS))
def test_a_profile_keeps_its_local_hours_across_the_dst_transition(
    tmp_path: Path, profile: str
) -> None:
    # The eligible instants are wall-clock local, so a run one week after the
    # transition steps a UTC hour earlier -- and the always-open profile, which
    # has no local hours to keep, does not move.
    assert _stepped_hours(tmp_path, profile, _EDT_MONDAY) == _OPEN_HOURS[profile][1]


class _AcrossTheBreakStrategy(_HourlyStrategy):
    """Buy at 19:00 UTC and signal the exit on the candle before the break."""

    entry_hour = 19
    exit_hour = 21


def test_a_signal_before_a_session_break_fills_at_the_next_session_open(
    tmp_path: Path,
) -> None:
    # Eight hourly candles from 18:00 UTC on an EST Monday. The exit signals on
    # the 21:00 candle, and the CME session breaks over the 22:00 one.
    candles = _day(_EST_MONDAY + timedelta(hours=18), 8)

    def exit_of(profile: str) -> datetime:
        trades, _ = _run(tmp_path / profile, candles, profile, strategy_cls=_AcrossTheBreakStrategy)
        return trades[0].exit_date

    # A fill lands on the candle after the signal, so what the break changes is
    # which candle that is: two hours later, not the next one on the clock.
    assert exit_of("always_open") == _EST_MONDAY + timedelta(hours=22)
    assert exit_of("cme_globex") == _EST_MONDAY + timedelta(hours=23)


class _LeveredStrategy(_HourlyStrategy):
    """Hold a levered long from 19:00 UTC until well after the break."""

    entry_hour = 19
    exit_hour = 23
    custom_leverage = 10


def _crashing_day(start: datetime, crash_hour: int) -> pd.DataFrame:
    """Seven hourly candles, one of which trades far enough down to liquidate."""

    candles = _day(start, 7)
    crashing = candles["date"].dt.hour == crash_hour
    candles.loc[crashing, "low"] = 50.0
    return candles


def _exit_tags(trades) -> list[str | None]:
    return [order.tag for trade in trades for order in trade.orders if order.tag]


def test_an_excluded_candle_evaluates_no_liquidation(tmp_path: Path) -> None:
    # Candles from 18:00 UTC, so the entry signals on the second one. 22:00 UTC
    # is 17:00 ET, inside the CME maintenance break.
    candles = _crashing_day(_EST_MONDAY + timedelta(hours=18), crash_hour=22)
    levered = {
        "strategy_cls": _LeveredStrategy,
        "margin_mode": "isolated",
        "maintenance_margin_rate": 0.005,
    }

    # Control: with every candle on the timeline the crash liquidates.
    control, _ = _run(tmp_path / "always-open", candles, "always_open", **levered)
    assert _exit_tags(control) == ["liquidation"]

    trades, equity = _run(tmp_path / "cme", candles, "cme_globex", **levered)

    # The crash candle never reaches the timeline, so nothing evaluates it and
    # the position leaves on its own signal instead.
    assert 22 not in {instant.hour for instant in equity.index}
    assert _exit_tags(trades) == []
    # Its 23:00 exit signal fills on the candle after, as any signal does.
    assert trades[0].exit_date == _EST_MONDAY + timedelta(hours=24)


def test_a_run_whose_candles_all_fall_outside_its_calendar_is_empty_not_refused(
    tmp_path: Path,
) -> None:
    # 02:00 UTC is 21:00 ET on the preceding Sunday, so no candle here overlaps
    # US regular hours.
    trades, equity = _run(tmp_path, _day(_EST_MONDAY + timedelta(hours=2), 4), "us_rth")

    # The run reports an empty timeline rather than refusing one it cannot
    # execute. Nothing in the result distinguishes this from a strategy that
    # was served its candles and signalled on none of them.
    assert not trades
    assert equity.empty

"""Runner contract for the four canonical trading-calendar profiles.

The runner filters candles into the calendar at load time, exactly like the
vector-backtester historical path: a bar survives when its half-open
``[open_time, open_time + timeframe)`` interval overlaps an order-eligible
instant. Session judgement never enters the execution loop, so an excluded
candle has no equity mark, no fill, and no liquidation evaluation.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from _toy_backtest import build_inputs, entry_and_exit_strategy

# 2026-01-05 is a Monday in EST (UTC-5); 2026-03-09 is the Monday after the
# 2026 US DST transition (EDT, UTC-4).
_EST_MONDAY = datetime(2026, 1, 5, tzinfo=UTC)
_EDT_MONDAY = datetime(2026, 3, 9, tzinfo=UTC)

# Hourly UTC open hours retained by each profile over one full EST Monday.
_EST_MONDAY_OPEN_HOURS = {
    # Every instant is eligible.
    "always_open": tuple(range(24)),
    # 09:30-16:00 ET is 14:30-21:00 UTC; the 14:00 bar overlaps the open.
    "us_rth": (14, 15, 16, 17, 18, 19, 20),
    # The complement: the 14:00 bar also overlaps the pre-open half hour.
    "off_us_rth": (*range(15), 21, 22, 23),
    # Sunday 18:00 ET through Friday 17:00 ET, minus the 17:00-18:00 ET break
    # that falls on the 22:00 UTC bar under EST.
    "cme_globex": (*range(22), 23),
}


def _rising_candles(count: int) -> list[dict[str, float]]:
    return [
        {"open": 100, "high": 102, "low": 99, "close": 101} for _ in range(count)
    ]


def _equity_hours(result) -> tuple[int, ...]:
    return tuple(
        datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00")).hour
        for record in result.artifact.equity.records
    )


def _executed_hours(root: Path, calendar_id: str, start: datetime) -> tuple[int, ...]:
    """Run one day of hourly candles and report the UTC hours that executed."""

    from ohlryn.backtest import run_backtest

    inputs = build_inputs(
        root,
        candles=_rising_candles(24),
        strategy_source=entry_and_exit_strategy(2),
        calendar_id=calendar_id,
        start=start,
    )
    return _equity_hours(run_backtest(inputs))


@pytest.mark.parametrize("calendar_id", sorted(_EST_MONDAY_OPEN_HOURS))
def test_every_profile_runs_and_executes_only_its_open_candles(
    tmp_path: Path, calendar_id: str
) -> None:
    assert (
        _executed_hours(tmp_path, calendar_id, _EST_MONDAY)
        == _EST_MONDAY_OPEN_HOURS[calendar_id]
    )


def test_the_us_open_follows_local_time_across_the_dst_transition(
    tmp_path: Path,
) -> None:
    # 09:30 ET is 14:30 UTC under EST and 13:30 UTC under EDT.
    assert _executed_hours(tmp_path / "est", "us_rth", _EST_MONDAY)[0] == 14
    assert _executed_hours(tmp_path / "edt", "us_rth", _EDT_MONDAY)[0] == 13


def test_the_cme_maintenance_break_moves_with_the_dst_transition(
    tmp_path: Path,
) -> None:
    def closed_hours(root: Path, start: datetime) -> set[int]:
        return set(range(24)) - set(_executed_hours(root, "cme_globex", start))

    # 17:00-18:00 ET is 22:00 UTC under EST and 21:00 UTC under EDT.
    assert closed_hours(tmp_path / "est", _EST_MONDAY) == {22}
    assert closed_hours(tmp_path / "edt", _EDT_MONDAY) == {21}


def test_a_signal_before_a_session_break_fills_at_the_next_session_open(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import run_backtest

    # Hourly candles from 18:00 UTC (13:00 ET) on an EST Monday. The CME
    # session breaks over the 22:00 UTC candle, so a signal on the 21:00 one
    # cannot fill until 23:00 — two hours later, not the next candle open.
    inputs = build_inputs(
        tmp_path,
        candles=_rising_candles(8),
        strategy_source=entry_and_exit_strategy(4),
        calendar_id="cme_globex",
        start=_EST_MONDAY + timedelta(hours=18),
    )

    trade = run_backtest(inputs).artifact.trades.records[0]

    assert trade["exit_signal_time"] == "2026-01-05T21:00:00.000000Z"
    assert trade["exit_time"] == "2026-01-05T23:00:00.000000Z"


def test_data_entirely_outside_the_calendar_fails_closed(tmp_path: Path) -> None:
    from ohlryn.backtest import BacktestRunError, run_backtest

    inputs = build_inputs(
        tmp_path,
        candles=_rising_candles(4),
        strategy_source=entry_and_exit_strategy(2),
        calendar_id="us_rth",
        # 02:00 UTC is 21:00 ET on the preceding Sunday.
        start=_EST_MONDAY + timedelta(hours=2),
    )

    with pytest.raises(BacktestRunError, match="no candle overlaps the us_rth calendar"):
        run_backtest(inputs)


def _liquidation_inputs(root: Path, calendar_id: str):
    """Six hourly candles whose fourth one crashes during the CME break."""

    candles = _rising_candles(6)
    candles[3] = {"open": 100, "high": 101, "low": 50, "close": 100}
    return build_inputs(
        root,
        candles=candles,
        strategy_source=entry_and_exit_strategy(3),
        calendar_id=calendar_id,
        margin_policy="isolated",
        leverage=10,
        maintenance_margin_rate=0.005,
        # 19:00 UTC is 14:00 ET, so the fourth candle opens at 17:00 ET.
        start=_EST_MONDAY + timedelta(hours=19),
    )


def test_an_excluded_candle_evaluates_no_liquidation(tmp_path: Path) -> None:
    from ohlryn.backtest import run_backtest

    # Control: with every candle on the timeline the crash liquidates.
    always_open = run_backtest(_liquidation_inputs(tmp_path / "always-open", "always_open"))
    assert always_open.artifact.trades.records[0]["exit_reason"] == "liquidation"

    result = run_backtest(_liquidation_inputs(tmp_path / "cme", "cme_globex"))

    # The same crash candle is 17:00 ET, outside the CME session, so it never
    # reaches the timeline and the position exits on its own signal instead.
    assert 22 not in _equity_hours(result)
    assert result.artifact.trades.records[0]["exit_reason"] == "signal"

"""A session-candle strategy's reference is refreshed on the candles it is built from.

One candle per NYSE session, built from 30-minute ones: a refresh that brought
only the declared daily candles up to date would replay the run on whatever
30-minute candles the host happened to hold.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta

import pandas as pd
from _bot_configs import bot

from ohlryn.timeframes import parse_timeframe

_PAIR = "BTC/USDT:USDT"
_START = datetime(2026, 6, 1, tzinfo=UTC)
_AS_OF = datetime(2026, 8, 14, 21, 0, tzinfo=UTC)


def _candles(timeframe: str, until: datetime) -> pd.DataFrame:
    """The closed candles of one price path, at either timeframe, until ``until``."""

    halves = pd.date_range(_START, until - timedelta(minutes=30), freq="30min", tz="UTC")
    closes = pd.Series(
        [100.0 + 10.0 * math.sin(index / 97.0) for index in range(len(halves))], index=halves
    )
    step = pd.Timedelta(parse_timeframe(timeframe))
    grouped = closes.groupby(closes.index.floor(step))
    frame = pd.DataFrame(
        {
            "open": grouped.first(),
            "high": grouped.max() * 1.001,
            "low": grouped.min() * 0.999,
            "close": grouped.last(),
            "volume": 1.0,
        }
    )
    frame = frame[frame.index + step <= until]
    return frame.rename_axis("date").reset_index()


def _refresh(tmp_path, monkeypatch, name: str, *, stored_halves_until: datetime):
    """Refresh into ``name`` over a store whose 30-minute candles stop early."""

    from ohlryn.acquisition.result import CandleAcquisitionResult
    from ohlryn.acquisition.store import resolve_candle_destination
    from ohlryn.application.reference import producer as reference_producer

    data_dir = tmp_path / name / "data"
    for timeframe, until in (("1d", _AS_OF), ("30m", stored_halves_until)):
        path = resolve_candle_destination(_PAIR, timeframe, data_dir=data_dir, venue="binance")
        path.parent.mkdir(parents=True, exist_ok=True)
        _candles(timeframe, until).to_feather(path)

    def coverage(pair, timeframe, *, data_dir, venue, as_of, download):
        # A download: whatever was asked for is brought up to the instant.
        path = resolve_candle_destination(pair, timeframe, data_dir=data_dir, venue=venue)
        frame = _candles(timeframe, as_of)
        frame.to_feather(path)
        return CandleAcquisitionResult(path, frame, True)

    monkeypatch.setattr(reference_producer, "ensure_candle_coverage", coverage)
    monkeypatch.setattr(
        reference_producer, "assess_reference_producer", lambda *_: ("available", None)
    )
    document = bot()
    document["venue"]["exchange"] = document["data"]["exchange"] = "binance"
    document["strategies"][0].update(
        timeframe="1d",
        calendar="nyse_rth",
        session_bars_from="30m",
        after_close_fill="immediate",
        required_history_bars=20,
    )
    strategy_id = document["strategies"][0]["id"]
    outcomes = reference_producer.refresh_bot(
        document,
        "demo",
        tmp_path / name / "reference",
        config_root=tmp_path,
        data_directory=data_dir,
        as_of=_AS_OF,
        clock=lambda: _AS_OF,
        producers={strategy_id: {"fingerprint": "f" * 64}},
    )
    stem = tmp_path / name / "reference" / strategy_id
    assert outcomes[strategy_id], stem.with_suffix(".failure.json").read_text()
    return json.loads(stem.with_suffix(".ref.json").read_text())


def test_a_session_candle_reference_is_refreshed_on_its_source_candles(tmp_path, monkeypatch):
    from ohlryn.reference import assess_reference

    stale = _refresh(tmp_path, monkeypatch, "stale", stored_halves_until=_START + timedelta(days=9))
    current = _refresh(tmp_path, monkeypatch, "current", stored_halves_until=_AS_OF)

    series = {row["timeframe"]: row for row in stale["coverage"]["series"]}
    assert set(series) == {"1d", "30m"}
    assert series["30m"]["last_close"] == _AS_OF.isoformat()
    for hours in (0, 2, 3):
        moment = _AS_OF + timedelta(hours=hours)
        assert assess_reference(stale, stale["identity"], now=moment) == ("available", None)
    assert stale["trades"]
    assert json.dumps([stale["trades"], stale["equity_curve"]], sort_keys=True) == json.dumps(
        [current["trades"], current["equity_curve"]], sort_keys=True
    )

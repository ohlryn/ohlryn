"""The flat point a reference records: where a later refresh could restart.

A flat point is a bar every strategy acts on, after which the account held no
position, and after whose next such bar it still held none with nothing filled
in between: a restart never reads its first bar's signal, so that next bar must
be one where nothing happened. These checks pin that in the engine, and what
the producer writes beside it so a later refresh can tell whether restarting
there is still sound.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest
from _bot_configs import bot
from _engine_backtest import (
    _EPOCH,
    _build,
    _BuyingStrategy,
    _EnterThenExitStrategy,
    _frame,
)

from ohlryn.backtest.engine import StrategyRun
from ohlryn.models.trade import GridEntry, PositionSide


def _flat_point(engine):
    return engine.run_checkpointed(producer_fingerprint="p", generation_id="g").flat_point


def _hour(hours: int) -> str:
    return (_EPOCH + timedelta(hours=hours)).isoformat()


class _Idle(_EnterThenExitStrategy):
    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = 0
        return rows


class _BuyingLate(_BuyingStrategy):
    """Signal on the 03:00 row, fill at 04:00 and hold to the end."""

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [int(position == 3) for position in range(len(rows))]
        return rows


class _Ladder(_Idle):
    """Rests one grid level at ``level`` on every candle it is flat."""

    level = 1.0

    async def grid_entries(self, current_time, pair):
        return [GridEntry(1, self.level, PositionSide.LONG, 100.0)]


class _FilledLadder(_Ladder):
    level = 99.5


def test_the_bar_whose_signal_opens_the_next_position_is_not_a_flat_point():
    closes = [100.0] * 7
    full = _build(_BuyingLate, closes).run_checkpointed(producer_fingerprint="p", generation_id="g")

    def restarted(hours):
        return _build(_BuyingLate, closes, start_date=_EPOCH + timedelta(hours=hours)).run()[0]

    # Flat after 03:00 too, but a restart there never reads the 03:00 signal.
    assert [trade.to_dict() for trade in restarted(3)] == []
    assert [trade.to_dict() for trade in restarted(2)] == [t.to_dict() for t in full.trades]
    assert full.flat_point == {"timestamp": _hour(2), "equity": 1_000.0}


def test_the_flat_point_is_the_latest_one_and_carries_the_realized_equity():
    engine = _build(
        _EnterThenExitStrategy,
        [100.0, 101.0, 102.0, 103.0, 104.0, 105.0],
        commission_rate=0.001,
    )
    result = engine.run_checkpointed(producer_fingerprint="p", generation_id="g")
    exited = _EPOCH + timedelta(hours=4)
    row = result.equity.loc[exited]

    (trade,) = result.trades
    assert trade.exit_date == exited
    # 05:00 is the last bar, so nothing yet says its next one stays flat.
    assert result.flat_point == {"timestamp": exited.isoformat(), "equity": row["equity"]}
    assert row["equity"] == row["capital"] != 1_000.0


def test_a_ladder_resting_while_flat_does_not_hold_the_account_open():
    # The loop asks for the ladder again on the pair's next flat candle, so it
    # carries nothing across the boundary. A level that fills is a position,
    # here from the second bar to the end.
    assert _flat_point(_build(_Ladder, [100.0] * 6)) == {"timestamp": _hour(4), "equity": 1_000.0}
    assert _flat_point(_build(_FilledLadder, [100.0] * 6)) is None


class _InAndOut(_Idle):
    """A level that fills at 05:00 and is stopped out on the same candle."""

    async def grid_entries(self, current_time, pair):
        if current_time != _EPOCH + timedelta(hours=5):
            return []
        return [GridEntry(1, 99.5, PositionSide.LONG, 100.0)]

    async def custom_stop_loss(self, current_time, trade, current_rate, side, context):
        return 99.2


def test_a_trade_opened_and_closed_before_the_next_bar_disqualifies_the_bar_before_it():
    result = _build(_InAndOut, [100.0] * 6).run_checkpointed(
        producer_fingerprint="p", generation_id="g"
    )

    (trade,) = result.trades
    assert trade.entry_date == trade.exit_date == _EPOCH + timedelta(hours=5)
    # Flat after 04:00 and after 05:00, but 05:00 traded.
    assert result.flat_point == {"timestamp": _hour(3), "equity": 1_000.0}


class _ResumableBuyer(_BuyingStrategy):
    checkpoint_state_version = 1

    def export_backtest_state(self):
        return {}

    def restore_backtest_state(self, state):
        assert state == {}


def test_a_resumed_run_sees_only_the_events_it_processed():
    first = _build(_ResumableBuyer, [100.0] * 4).run_checkpointed(
        producer_fingerprint="p", generation_id="g1"
    )
    resumed = _build(_ResumableBuyer, [100.0] * 8).run_checkpointed(
        producer_fingerprint="p",
        generation_id="g2",
        checkpoint=first.checkpoint,
        expected_generation_id="g1",
    )

    assert resumed.mode == "resume"
    assert resumed.flat_point is None


def test_only_a_bar_every_strategy_acts_on_is_a_flat_point():
    hourly, two_hourly = "AAA/USDT", "BBB/USDT"
    engine = _build(
        _Idle,
        [100.0] * 6,
        pairs=[hourly, two_hourly],
        pair_frames={two_hourly: _frame([100.0] * 3, step_hours=2)},
        strategy_runs=[
            StrategyRun(timeframe="1h", pairs=[hourly], strategy_cls=_Idle, strategy_id="a"),
            StrategyRun(timeframe="2h", pairs=[two_hourly], strategy_cls=_Idle, strategy_id="b"),
        ],
    )

    # 05:00 has only the hourly candle; 04:00 is the last bar with no next one.
    assert _flat_point(engine)["timestamp"] == _hour(2)


# -- What the producer writes beside it -------------------------------------------

_AS_OF = datetime(2026, 9, 27, 12, 30, tzinfo=UTC)
_PAIR = "BTC/USDT:USDT"


def _store(data_dir, *, closes):
    from ohlryn.acquisition.store import resolve_candle_destination

    dates = pd.date_range(
        end=_AS_OF.replace(minute=0) - pd.Timedelta(hours=1),
        periods=len(closes),
        freq="1h",
        tz="UTC",
    )
    frame = pd.DataFrame(
        {
            "date": dates,
            "open": closes,
            "high": [value * 1.001 for value in closes],
            "low": [value * 0.999 for value in closes],
            "close": closes,
            "volume": 1.0,
        }
    )
    path = resolve_candle_destination(_PAIR, "1h", data_dir=data_dir, venue="binance")
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_feather(path)
    return path, frame


def _fingerprint(data_dir, through, funded=()):
    from ohlryn.application.reference.producer import _history_fingerprint

    return _history_fingerprint(
        [_PAIR], ["1h"], list(funded), data_dir=data_dir, venue="binance", through=through
    )


def test_the_history_fingerprint_moves_only_with_rows_at_or_before_the_flat_point(tmp_path):
    from ohlryn.acquisition.series import resolve_series_destination

    path, frame = _store(tmp_path, closes=[100.0 + index for index in range(48)])
    through = frame["date"].iloc[30].to_pydatetime()
    funding = resolve_series_destination(
        _PAIR, "8h", "funding_rate", data_dir=tmp_path, venue="binance"
    )
    funding.parent.mkdir(parents=True, exist_ok=True)
    settlements = pd.DataFrame(
        {
            "date": pd.date_range(end=through, periods=3, freq="8h", tz="UTC"),
            "funding_rate": [0.0001, 0.0002, 0.0003],
        }
    )
    settlements.to_feather(funding)
    baseline = _fingerprint(tmp_path, through, funded=[_PAIR])

    later = frame.copy()
    later.loc[31:, "volume"] += 1.0
    later.to_feather(path)
    assert _fingerprint(tmp_path, through, funded=[_PAIR]) == baseline

    earlier = frame.copy()
    earlier.loc[30, "volume"] += 1.0
    earlier.to_feather(path)
    assert _fingerprint(tmp_path, through, funded=[_PAIR]) != baseline

    frame.to_feather(path)
    settlements.assign(funding_rate=[0.0001, 0.0002, 0.0004]).to_feather(funding)
    assert _fingerprint(tmp_path, through, funded=[_PAIR]) != baseline
    assert _fingerprint(tmp_path, through) != baseline
    # A pair the venue never settled funding for has no file to hash.
    funding.unlink()
    assert _fingerprint(tmp_path, through, funded=[_PAIR]) != baseline


def _refresh(tmp_path, monkeypatch, *, closes):
    from ohlryn.acquisition.result import CandleAcquisitionResult
    from ohlryn.application.reference import producer as reference_producer

    data_dir = tmp_path / "data"
    path, frame = _store(data_dir, closes=closes)

    def coverage(pair, timeframe, *, data_dir, venue, as_of, download):
        return CandleAcquisitionResult(path, frame, False)

    monkeypatch.setattr(reference_producer, "ensure_candle_coverage", coverage)
    document = bot()
    document["venue"]["exchange"] = document["data"]["exchange"] = "binance"
    strategy_id = document["strategies"][0]["id"]
    producer = {"fingerprint": "f" * 64}
    monkeypatch.setattr(
        reference_producer, "assess_reference_producer", lambda *_: ("available", None)
    )
    outcomes = reference_producer.refresh_bot(
        document,
        "demo",
        tmp_path / "reference",
        config_root=tmp_path,
        data_directory=data_dir,
        as_of=_AS_OF,
        clock=lambda: _AS_OF,
        producers={strategy_id: producer},
    )
    stem = tmp_path / "reference" / strategy_id
    assert outcomes[strategy_id], stem.with_suffix(".failure.json").read_text()
    return json.loads(stem.with_suffix(".ref.json").read_text()), data_dir


def _expected_flat_point(artifact) -> datetime:
    """Read off the result: the latest bar flat after itself and the next bar,
    with no trade entered between them."""
    held = [
        (
            datetime.fromisoformat(trade["entry_date"]),
            # Closed by the end of data: open through every processed event.
            None
            if trade["orders"][-1]["tag"] == "end_of_data"
            else datetime.fromisoformat(trade["exit_date"]),
        )
        for trade in artifact["trades"]
    ]

    def flat(moment):
        return not any(entry <= moment and (exit is None or moment < exit) for entry, exit in held)

    bars = [datetime.fromisoformat(row["timestamp"]) for row in artifact["equity_curve"]][1:]
    return max(
        bar
        for bar, after in zip(bars, bars[1:], strict=False)
        if flat(bar) and flat(after) and not any(bar < entry <= after for entry, _ in held)
    )


@pytest.mark.parametrize(
    "closes",
    [
        # Long while above a 20-candle average: a wave trades in and out of it.
        [100.0 + 10.0 * math.sin(index / 6.0) for index in range(400)],
        # Rising: one position from the first average to the end of data.
        [100.0 + index for index in range(400)],
    ],
    ids=["wave", "held-to-the-end"],
)
def test_a_refresh_records_the_engines_flat_point_with_what_restarting_there_assumes(
    tmp_path, monkeypatch, closes
):
    artifact, data_dir = _refresh(tmp_path, monkeypatch, closes=closes)
    point = artifact["refresh"]["flat_point"]
    moment = datetime.fromisoformat(point["timestamp"])

    assert artifact["trades"]
    assert moment == _expected_flat_point(artifact)
    assert point["producer_fingerprint"] == "f" * 64
    assert point["identity_fingerprint"] == artifact["identity"]["fingerprint"]
    assert point["history_fingerprint"] == _fingerprint(data_dir, moment)
    (row,) = [
        row
        for row in artifact["equity_curve"]
        if datetime.fromisoformat(row["timestamp"]) == moment
    ]
    assert row["equity"] == row["capital"] == point["equity"]


def test_a_refresh_without_a_flat_point_says_so(tmp_path, monkeypatch):
    from ohlryn.application.reference import producer as reference_producer
    from ohlryn.application.reference.checkpoint import ReferenceExecution

    monkeypatch.setattr(
        reference_producer,
        "execute_reference",
        lambda *_, **__: ReferenceExecution([], [], None, state="RESUME_SUCCESS"),
    )
    artifact, _ = _refresh(tmp_path, monkeypatch, closes=[100.0] * 400)

    assert artifact["refresh"]["flat_point"] is None

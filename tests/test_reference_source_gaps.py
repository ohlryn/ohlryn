"""A reference over candles the venue never published, through the real engine.

BNX, ICP, LIT and TLM each miss days that Binance answers for without them, so
no download fills them. The refresh records them as ``source_gaps``; these
checks are about the backtest checkpointing across them, as sampletrend's daily
refresh would, instead of replaying from 2019 every day.
"""

from __future__ import annotations

import json
import math
import shutil
from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest
from _bot_configs import _EXAMPLE, bot

from ohlryn.application.live.candidate_data import UNIVERSE_MEMBERSHIP_DOCUMENT
from ohlryn.data import parse_timeframe

_PAIRS = ("BNX/USDT:USDT", "BTC/USDT:USDT")
_PRODUCER = {"fingerprint": "f" * 64}
_START = datetime(2022, 1, 1, tzinfo=UTC)
# BNX's missing days: one alone and a run of them, as its 2022 listing has.
_HOLES = (100, *range(150, 161))

_STRATEGY = """
from ohlryn.strategy import IStrategy


class ResumableMomentum(IStrategy):
    can_short = False
    custom_leverage = 1
    checkpoint_state_version = 1
    lookback: int = 3
    stake_amount: float = 100.0

    def export_backtest_state(self):
        return {}

    def restore_backtest_state(self, state):
        assert state == {}

    async def calculate_indicators(self, pair, dataframe):
        dataframe["average"] = dataframe["close"].rolling(self.lookback).mean()
        dataframe["above"] = dataframe["close"] > dataframe["average"]
        return dataframe

    async def calculate_entry_trend(self, pair, dataframe):
        dataframe["enter_long"] = dataframe["above"].astype(int)
        return dataframe

    async def calculate_exit_trend(self, pair, dataframe):
        dataframe["exit_long"] = (~dataframe["above"]).astype(int)
        return dataframe

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return self.stake_amount
"""


@pytest.fixture
def refresh(tmp_path, monkeypatch):
    """Refresh a selector-only daily strategy ``day`` days past the first candle."""

    from ohlryn.acquisition.result import CandleAcquisitionResult
    from ohlryn.acquisition.store import find_gaps, read_stored_candles, resolve_candle_destination
    from ohlryn.application.reference import producer as reference_producer

    data_dir = tmp_path / "data"
    for shift, pair in enumerate(_PAIRS):
        closes = [100.0 + 10.0 * math.sin(day / 3.0 + shift) for day in range(400)]
        frame = pd.DataFrame(
            {
                "date": pd.date_range(_START, periods=400, freq="1D", tz="UTC"),
                "open": closes,
                "high": [value * 1.001 for value in closes],
                "low": [value * 0.999 for value in closes],
                "close": closes,
                "volume": 1.0,
            }
        )
        if pair == "BNX/USDT:USDT":
            frame = frame.drop(index=list(_HOLES)).reset_index(drop=True)
        path = resolve_candle_destination(pair, "1d", data_dir=data_dir, venue="binance")
        path.parent.mkdir(parents=True, exist_ok=True)
        frame.to_feather(path)

    def coverage(pair, timeframe, *, data_dir, venue, as_of, download):
        # The venue answered for every day; what it left out is still out.
        path = resolve_candle_destination(pair, timeframe, data_dir=data_dir, venue=venue)
        frame = read_stored_candles(path)
        step = parse_timeframe(timeframe)
        frame = frame[frame["date"] + step <= as_of].reset_index(drop=True)
        gaps = find_gaps(frame, step)
        return CandleAcquisitionResult(path, frame, False, remaining_gaps=gaps)

    monkeypatch.setattr(reference_producer, "ensure_candle_coverage", coverage)
    monkeypatch.setattr(
        reference_producer, "assess_reference_producer", lambda *_: ("available", None)
    )

    workspace = tmp_path / "workspace"
    shutil.copytree(_EXAMPLE / "workspace", workspace)
    (workspace / "strategies" / "resumable.py").write_text(_STRATEGY)
    document = bot()
    document["workspace"]["path"] = str(workspace)
    document["venue"]["exchange"] = document["data"]["exchange"] = "binance"
    strategy = document["strategies"][0]
    del strategy["instruments"]
    strategy.update(
        class_name="ResumableMomentum",
        timeframe="1d",
        required_history_bars=10,
        strategy_params={"lookback": 3, "stake_amount": 100.0},
    )
    strategy["live"]["instrument_universe"] = {
        "source": "exchange",
        "quote": "USDT",
        "contract": "perpetual",
        "status": "trading",
        "refresh_interval_seconds": 300,
    }
    config_root = tmp_path / "release" / "payload"
    config_root.mkdir(parents=True)
    (config_root / "bot.json").write_text(json.dumps(document))
    membership = config_root / UNIVERSE_MEMBERSHIP_DOCUMENT
    membership.parent.mkdir()
    membership.write_text(json.dumps({strategy["id"]: list(_PAIRS)}))

    def run(day: int, reference: str = "reference"):
        moment = _START + timedelta(days=day, minutes=30)
        results = []
        outcomes = reference_producer.refresh_bot(
            document,
            "sampletrend",
            tmp_path / reference,
            config_root=config_root,
            data_directory=data_dir,
            as_of=moment,
            clock=lambda: moment,
            producers={strategy["id"]: _PRODUCER},
            result_sink=results.append,
        )
        stem = tmp_path / reference / strategy["id"]
        assert outcomes[strategy["id"]], stem.with_suffix(".failure.json").read_text()
        (result,) = results
        return result, json.loads(stem.with_suffix(".ref.json").read_text())

    return run


def _published(artifact) -> str:
    return json.dumps(
        [artifact["trades"], artifact["equity_curve"], artifact["trade_mdd"]], sort_keys=True
    )


def test_a_daily_refresh_resumes_across_the_venues_holes(refresh):
    first, artifact = refresh(200)
    assert first.state == "FULL_SUCCESS", first.reason
    assert artifact["refresh"]["checkpoint_available"] is True
    series = {row["pair"]: row for row in artifact["coverage"]["series"]}
    assert len(series["BNX/USDT:USDT"]["source_gaps"]) == 2
    assert "source_gaps" not in series["BTC/USDT:USDT"]

    # The next daily candle continues from the checkpoint, and publishes what
    # a replay from the first candle would.
    second, resumed = refresh(201)
    full, replayed = refresh(201, reference="replayed")
    assert (second.state, second.reason) == ("RESUME_SUCCESS", "compatible_checkpoint")
    assert resumed["refresh"]["active_events"] == 1
    assert full.state == "FULL_SUCCESS"
    assert replayed["refresh"]["active_events"] > 150
    assert resumed["trades"], "the fixture must trade for the comparison to mean anything"
    assert _published(resumed) == _published(replayed)
    assert resumed["refresh"]["checkpoint_available"] is True

    # A week after the full run, the resume is checked against one again.
    weekly, audited = refresh(208)
    assert (weekly.state, weekly.reason) == ("AUDIT_SUCCESS", "weekly_parity_match")
    assert audited["refresh"]["checkpoint_available"] is True

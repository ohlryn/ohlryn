"""A reference over candles the venue never published, through the real engine.

BNX, ICP, LIT and TLM each miss days that Binance answers for without them, so
no download fills them. The refresh records them as ``source_gaps``; these
checks are about the backtest checkpointing across them, as the ranking example's daily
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
    lookback: int = 3
    stake_amount: float = 100.0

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


_PORTFOLIO = """
from datetime import UTC, datetime, timedelta

from ohlryn.models.trade import PositionSide
from ohlryn.strategy.portfolio import PortfolioWeight
from ohlryn.strategy.target import (
    IntervalSchedule,
    PortfolioData,
    PortfolioStrategy,
    TargetDecision,
)


class FortnightLeader(PortfolioStrategy):
    can_short = False
    data = PortfolioData(history_bars=5, min_history_bars=5, long_count=1)
    # Rebalancing on day 14 + 15k never opens on one of BNX's missing days,
    # where the engine has no candle to fill against.
    schedule = IntervalSchedule(datetime(2022, 1, 15, tzinfo=UTC), timedelta(days=15))

    async def compute_target(self, context):
        cycle = (context.as_of - datetime(2022, 1, 15, tzinfo=UTC)) // timedelta(days=15)
        if context.state and cycle % 3 == 1:
            return TargetDecision.keep()
        moves = {
            pair: frame["close"].iloc[-1] / frame["close"].iloc[0]
            for pair, frame in context.price_data.items()
            if len(frame)
        }
        leader = max(sorted(moves), key=moves.get)
        return TargetDecision.allocate(
            (PortfolioWeight(leader, PositionSide.LONG, 0.5),),
            cash_weight=0.5,
            state={"cycles": context.state.get("cycles", 0) + 1, "leader": leader},
        )
"""


@pytest.fixture
def refresh(tmp_path, monkeypatch):
    """Refresh a selector-only daily strategy ``day`` days past the first candle."""
    return _refresher(
        tmp_path,
        monkeypatch,
        _STRATEGY,
        "ResumableMomentum",
        {"lookback": 3, "stake_amount": 100.0},
    )


@pytest.fixture
def portfolio_refresh(tmp_path, monkeypatch):
    """The same, for a cross-sectional strategy that keeps state in its decisions."""
    return _refresher(tmp_path, monkeypatch, _PORTFOLIO, "FortnightLeader", {})


def _refresher(tmp_path, monkeypatch, source, class_name, params):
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
    (workspace / "strategies" / "resumable.py").write_text(source)
    document = bot()
    document["workspace"]["path"] = str(workspace)
    document["venue"]["exchange"] = document["data"]["exchange"] = "binance"
    strategy = document["strategies"][0]
    del strategy["instruments"]
    strategy.update(
        class_name=class_name,
        timeframe="1d",
        required_history_bars=10,
        strategy_params=params,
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
            "demo-rank",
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

    # A week on it still resumes, from the last refresh's checkpoint, and still
    # publishes what a replay would.
    later, resumed = refresh(208)
    full, replayed = refresh(208, reference="replayed-later")
    assert full.state == "FULL_SUCCESS"
    assert (later.state, later.reason) == ("RESUME_SUCCESS", "compatible_checkpoint")
    assert _published(resumed) == _published(replayed)


def test_refresh_releases_previous_performance_before_running_engine(refresh, monkeypatch):
    import gc
    import weakref

    import ohlryn.application.reference.producer as producer

    refresh(200)
    previous = []
    original_read = producer._read_reference
    original_execute = producer.execute_reference

    class ObservedArtifact(dict):
        pass

    def read(path):
        original = original_read(path)
        if original is None:
            return None
        artifact = ObservedArtifact(original)
        previous.append(weakref.ref(artifact))
        return artifact

    def execute(*args, **kwargs):
        gc.collect()
        assert previous and all(ref() is None for ref in previous)
        return original_execute(*args, **kwargs)

    monkeypatch.setattr(producer, "_read_reference", read)
    monkeypatch.setattr(producer, "execute_reference", execute)
    resumed, artifact = refresh(201)
    monkeypatch.setattr(producer, "_read_reference", original_read)
    monkeypatch.setattr(producer, "execute_reference", original_execute)
    _, full = refresh(201, reference="replayed")
    assert resumed.state == "RESUME_SUCCESS"
    assert _published(artifact) == _published(full)


def test_a_portfolio_strategy_refresh_resumes_as_a_replay_would(portfolio_refresh):
    first, artifact = portfolio_refresh(200)
    assert first.state == "FULL_SUCCESS", first.reason
    assert artifact["refresh"]["checkpoint_available"] is True, artifact["refresh"]

    second, resumed = portfolio_refresh(201)
    full, replayed = portfolio_refresh(201, reference="replayed")
    assert (second.state, second.reason) == ("RESUME_SUCCESS", "compatible_checkpoint")
    assert resumed["refresh"]["active_events"] == 1
    assert full.state == "FULL_SUCCESS"
    assert len(resumed["trades"]) > 3, "the fixture must rotate for the comparison to mean anything"
    assert _published(resumed) == _published(replayed)

    later, resumed = portfolio_refresh(208)
    full, replayed = portfolio_refresh(208, reference="replayed-later")
    assert full.state == "FULL_SUCCESS"
    assert (later.state, later.reason) == ("RESUME_SUCCESS", "compatible_checkpoint")
    assert _published(resumed) == _published(replayed)

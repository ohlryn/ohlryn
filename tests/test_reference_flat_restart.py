"""A refresh restarted from the previous one's flat point, through the real engine.

Each check refreshes one demo strategy several times over a synthetic store, as
the hourly schedule would, and compares what was published with a refresh that
replayed everything.
"""

from __future__ import annotations

import json
import math
import shutil
from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest
from _bot_configs import _EXAMPLE, bot

_PAIR = "BTC/USDT:USDT"
_PRODUCER = {"fingerprint": "f" * 64}
_START = datetime(2026, 6, 1, tzinfo=UTC)

# The demo strategy, remembering what it last analyzed. Its own state then moves
# after bot_start(), so the engine makes no checkpoint and a refresh restarts
# from a flat point instead, the path these checks are about.
_UNCHECKPOINTED = """
from momentum import MomentumStrategy


class RememberingMomentum(MomentumStrategy):
    async def calculate_indicators(self, pair, dataframe):
        self.last_analyzed = pair
        return await super().calculate_indicators(pair, dataframe)
"""


def _store(data_dir, hours: int) -> None:
    from ohlryn.acquisition.store import resolve_candle_destination

    closes = [100.0 + 10.0 * math.sin(index / 6.0) for index in range(hours)]
    frame = pd.DataFrame(
        {
            "date": pd.date_range(_START, periods=hours, freq="1h", tz="UTC"),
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


@pytest.fixture
def refresh(tmp_path, monkeypatch):
    """Refresh at ``hour`` hours past the first candle, into ``reference``."""

    from ohlryn.acquisition.result import CandleAcquisitionResult
    from ohlryn.acquisition.store import read_stored_candles, resolve_candle_destination
    from ohlryn.application.reference import producer as reference_producer

    data_dir = tmp_path / "data"
    workspace = tmp_path / "workspace"
    shutil.copytree(_EXAMPLE / "workspace", workspace)
    (workspace / "strategies" / "remembering.py").write_text(_UNCHECKPOINTED)

    def coverage(pair, timeframe, *, data_dir, venue, as_of, download):
        path = resolve_candle_destination(pair, timeframe, data_dir=data_dir, venue=venue)
        frame = read_stored_candles(path)
        return CandleAcquisitionResult(
            path, frame[frame["date"] + pd.Timedelta(timeframe) <= as_of], False
        )

    monkeypatch.setattr(reference_producer, "ensure_candle_coverage", coverage)
    monkeypatch.setattr(
        reference_producer, "assess_reference_producer", lambda *_: ("available", None)
    )

    def run(hour: int, reference: str = "reference", **strategy):
        document = bot()
        document["workspace"]["path"] = str(workspace)
        document["venue"]["exchange"] = document["data"]["exchange"] = "binance"
        document["strategies"][0].update(class_name="RememberingMomentum", **strategy)
        strategy_id = document["strategies"][0]["id"]
        moment = _START + timedelta(hours=hour, minutes=30)
        results = []
        outcomes = reference_producer.refresh_bot(
            document,
            "demo",
            tmp_path / reference,
            config_root=tmp_path,
            data_directory=data_dir,
            as_of=moment,
            clock=lambda: moment,
            producers={strategy_id: _PRODUCER},
            result_sink=results.append,
        )
        stem = tmp_path / reference / strategy_id
        assert outcomes[strategy_id], stem.with_suffix(".failure.json").read_text()
        (result,) = results
        return result, json.loads(stem.with_suffix(".ref.json").read_text())

    run.data_dir = data_dir
    run.root = tmp_path
    return run


def _published(artifact) -> str:
    return json.dumps(
        [
            artifact["trades"],
            artifact["equity_curve"],
            artifact["trade_mdd"],
            artifact["refresh"]["flat_point"],
        ],
        sort_keys=True,
    )


def test_a_restart_publishes_what_a_full_replay_would_and_is_audited_first(refresh):
    _store(refresh.data_dir, 900)
    first, _ = refresh(500)
    assert first.state == "FULL_SUCCESS"

    # Its first use runs both and publishes the full one.
    second, artifact = refresh(524)
    assert (second.state, second.reason) == ("AUDIT_SUCCESS", "flat_point_first_parity_match")
    assert second.audit["matched"] is True
    assert second.audit["resume_active_events"] < second.audit["full_active_events"]
    assert artifact["refresh"]["flat_restart_verified"] == _PRODUCER["fingerprint"]

    third, restarted = refresh(548)
    full, replayed = refresh(548, reference="replayed")
    assert third.state == "FLAT_RESUME_SUCCESS"
    assert third.reason == f"flat_point:{artifact['refresh']['flat_point']['timestamp']}"
    assert third.active_events < full.active_events
    assert len(restarted["trades"]) > len(artifact["trades"])
    assert _published(restarted) == _published(replayed)
    assert restarted["data_start"] == replayed["data_start"]

    # A week after the last full run the restart is checked against one again.
    weekly, audited = refresh(524 + 7 * 24 + 1)
    assert (weekly.state, weekly.reason) == ("AUDIT_SUCCESS", "weekly_parity_match")
    assert audited["refresh"]["flat_restart_verified"] == _PRODUCER["fingerprint"]


def test_a_warmup_shorter_than_the_indicators_is_caught_and_latched(refresh):
    # A 1500-candle average, and a warmup of the engine's 1000-candle default.
    _store(refresh.data_dir, 2100)
    params = {"strategy_params": {"lookback": 1500, "stake_amount": 100.0}}
    refresh(2000, **params)

    caught, _ = refresh(2024, **params)
    assert (caught.state, caught.reason) == (
        "AUDIT_MISMATCH_FULL",
        "flat_point_first_parity_mismatch",
    )
    policy = refresh.root / "reference" / "demo-momentum.resume-policy.json"
    assert json.loads(policy.read_text())["producer_fingerprint"] == _PRODUCER["fingerprint"]

    latched, _ = refresh(2048, **params)
    assert (latched.state, latched.reason) == ("FULL_SUCCESS", "resume_disabled:parity_mismatch")


def test_the_history_a_strategy_states_is_the_warmup_a_restart_loads(refresh):
    _store(refresh.data_dir, 2100)
    params = {
        "strategy_params": {"lookback": 1500, "stake_amount": 100.0},
        "required_history_bars": 1600,
    }
    refresh(2000, **params)

    matched, _ = refresh(2024, **params)

    assert (matched.state, matched.reason) == ("AUDIT_SUCCESS", "flat_point_first_parity_match")
    assert matched.audit["resume_warmup_events"] >= 1600


def _rewrite(refresh, change) -> None:
    path = refresh.root / "reference" / "demo-momentum.ref.json"
    artifact = json.loads(path.read_text())
    change(artifact)
    path.write_text(json.dumps(artifact))


def _touch_history(refresh) -> None:
    from ohlryn.acquisition.store import resolve_candle_destination

    path = resolve_candle_destination(_PAIR, "1h", data_dir=refresh.data_dir, venue="binance")
    frame = pd.read_feather(path)
    frame.loc[10, "volume"] = 2.0
    frame.to_feather(path)


def _drop_the_flat_points_equity(artifact) -> None:
    at = artifact["refresh"]["flat_point"]["timestamp"]
    artifact["equity_curve"] = [
        point
        for point in artifact["equity_curve"]
        if datetime.fromisoformat(point["timestamp"]) != datetime.fromisoformat(at)
    ]


def _latch(refresh) -> None:
    path = refresh.root / "reference" / "demo-momentum.resume-policy.json"
    path.write_text(json.dumps({"producer_fingerprint": _PRODUCER["fingerprint"]}))


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (_touch_history, "flat_point_history_changed"),
        (
            lambda refresh: _rewrite(refresh, lambda a: a["refresh"].pop("flat_point")),
            "flat_point_missing",
        ),
        (
            lambda refresh: _rewrite(
                refresh, lambda a: a["refresh"]["flat_point"].update(equity="x")
            ),
            "flat_point_invalid",
        ),
        (
            lambda refresh: _rewrite(
                refresh, lambda a: a["refresh"]["flat_point"].update(timestamp="yesterday")
            ),
            "flat_point_invalid",
        ),
        (
            lambda refresh: _rewrite(
                refresh, lambda a: a["refresh"]["flat_point"].update(identity_fingerprint="0")
            ),
            "flat_point_fingerprint_mismatch",
        ),
        (
            lambda refresh: _rewrite(
                refresh, lambda a: a["refresh"]["flat_point"].update(producer_fingerprint="0")
            ),
            "flat_point_fingerprint_mismatch",
        ),
        (
            lambda refresh: _rewrite(refresh, _drop_the_flat_points_equity),
            "flat_point_invalid",
        ),
        (_latch, "resume_disabled:parity_mismatch"),
    ],
    ids=[
        "history",
        "missing",
        "equity",
        "timestamp",
        "identity",
        "producer",
        "equity-curve",
        "latch",
    ],
)
def test_a_refresh_that_cannot_restart_replays_everything_and_says_why(refresh, change, reason):
    _store(refresh.data_dir, 600)
    refresh(500)
    change(refresh)

    result, artifact = refresh(524)

    assert (result.state, result.reason) == ("FULL_SUCCESS", reason)
    assert artifact["refresh"]["flat_point"] is not None


def test_a_flat_point_older_than_the_limit_replays_everything(refresh, monkeypatch):
    from ohlryn.application.reference import producer as reference_producer

    _store(refresh.data_dir, 600)
    refresh(500)
    monkeypatch.setattr(reference_producer, "FLAT_RESTART_MAX_AGE", timedelta(hours=12))

    result, _ = refresh(524)

    assert (result.state, result.reason) == ("FULL_SUCCESS", "flat_point_stale")


def test_a_flat_point_from_a_run_without_one_replays_everything(refresh):
    _store(refresh.data_dir, 600)
    refresh(500)
    _rewrite(refresh, lambda a: a["refresh"].update(flat_point=None))

    result, _ = refresh(524)

    assert (result.state, result.reason) == ("FULL_SUCCESS", "flat_point_none")


def test_common_informative_declaration_is_acquired_and_invalidates_flat_resume(refresh):
    from ohlryn.acquisition.store import resolve_candle_destination

    _store(refresh.data_dir, 900)
    first, original = refresh(500)
    assert original["refresh"]["flat_point"] is not None
    primary = resolve_candle_destination(_PAIR, "1h", data_dir=refresh.data_dir, venue="binance")
    informative = resolve_candle_destination(
        _PAIR, "4h", data_dir=refresh.data_dir, venue="binance"
    )
    pd.read_feather(primary).iloc[::4].reset_index(drop=True).to_feather(informative)
    changed, artifact = refresh(
        524, informative_timeframes=["4h"], required_history_bars={"1h": 200, "4h": 1200}
    )
    assert changed.state == "FULL_SUCCESS"
    assert {row["timeframe"] for row in artifact["coverage"]["series"]} == {"1h", "4h"}
    assert artifact["identity"]["fingerprint"] != original["identity"]["fingerprint"]
    assert artifact["refresh"]["generation_id"] != original["refresh"]["generation_id"]

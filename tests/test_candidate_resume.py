"""A candidate build checks each strategy's resume against its full run, through the real engine."""

from __future__ import annotations

import json
import math
import shutil
from pathlib import Path

import pandas as pd
import pytest
from _bot_configs import _EXAMPLE, bot

from ohlryn.application.live.candidate_resume import check_candidate_resume

# The demo strategy, remembering what it last analyzed: its own state moves
# while running, so the engine makes no checkpoint for it.
_UNCHECKPOINTED = """
from momentum import MomentumStrategy


class RememberingMomentum(MomentumStrategy):
    async def calculate_indicators(self, pair, dataframe):
        self.last_analyzed = pair
        return await super().calculate_indicators(pair, dataframe)


class ChattyMomentum(MomentumStrategy):
    async def calculate_indicators(self, pair, dataframe):
        print("analyzing", pair)
        return await super().calculate_indicators(pair, dataframe)
"""


def _candidate(tmp_path: Path, hours: int, **strategy) -> tuple[Path, Path]:
    from ohlryn.acquisition.store import resolve_candle_destination

    data = tmp_path / "data"
    closes = [100.0 + 10.0 * math.sin(index / 6.0) for index in range(hours)]
    frame = pd.DataFrame(
        {
            "date": pd.date_range("2026-06-01", periods=hours, freq="1h", tz="UTC"),
            "open": closes,
            "high": [value * 1.001 for value in closes],
            "low": [value * 0.999 for value in closes],
            "close": closes,
            "volume": 1.0,
        }
    )
    path = resolve_candle_destination("BTC/USDT:USDT", "1h", data_dir=data, venue="binance")
    path.parent.mkdir(parents=True)
    frame.to_feather(path)
    workspace = tmp_path / "workspace"
    shutil.copytree(_EXAMPLE / "workspace", workspace)
    (workspace / "strategies" / "remembering.py").write_text(_UNCHECKPOINTED)
    document = bot()
    document["workspace"]["path"] = str(workspace)
    document["venue"]["exchange"] = document["data"]["exchange"] = "binance"
    document["strategies"][0].update(strategy)
    config = tmp_path / "bot.json"
    config.write_text(json.dumps(document))
    return config, data


def test_a_resume_a_day_before_the_end_reproduces_the_full_run(tmp_path):
    config, data = _candidate(tmp_path, 900)

    assert check_candidate_resume(config, data_dir=data) == [
        {"strategy_id": "demo-momentum", "status": "matched", "resume_active_events": 24}
    ]


def test_a_daily_stock_strategy_resumes_from_a_session_close(tmp_path):
    # A daily stock row is known at its session close, so the run timeline
    # holds that close between two rows' open times, and the checkpoint a day
    # before the end lands on it. The pair's next row opening after the cursor
    # is no sign that the pair had ended.
    data = tmp_path / "data"
    days = pd.bdate_range("2025-01-02", periods=400, tz="UTC")
    closes = [100.0 + 10.0 * math.sin(index / 6.0) for index in range(len(days))]
    frame = pd.DataFrame(
        {
            "date": days,
            "open": closes,
            "high": [value * 1.01 for value in closes],
            "low": [value * 0.99 for value in closes],
            "close": closes,
            "volume": 1000,
            "adjusted_close": closes,
        }
    )
    path = data / "stocks" / "us" / "1d" / "AAA.parquet"
    path.parent.mkdir(parents=True)
    frame.to_parquet(path)
    workspace = tmp_path / "workspace"
    shutil.copytree(_EXAMPLE / "workspace", workspace)
    config = tmp_path / "bot.json"
    config.write_text(
        json.dumps(
            {
                "workspace": {"source": "external", "path": str(workspace)},
                "account": {
                    "settlement_currency": "USD",
                    "initial_cash": 10000,
                    "margin": {"policy": "cash"},
                },
                "execution_policy": {"event_order": "candle_event_order_v1"},
                "cost_model": {"commission": 0.0, "slippage": 0.0, "funding": False},
                "mark_policy": "position_worst",
                "liquidation_policy": 0,
                "data": {"exchange": "us"},
                "strategies": [
                    {
                        "id": "stock-momentum",
                        "class_name": "MomentumStrategy",
                        "instruments": [
                            {
                                "id": "AAA",
                                "currency": "AAA",
                                "settlement_currency": "USD",
                                "type": "spot",
                            }
                        ],
                        "timeframe": "1d",
                        "calendar": "nyse_rth",
                        "required_history_bars": 40,
                        "strategy_params": {"lookback": 20, "stake_amount": 100.0},
                        "capital_weight": 1.0,
                    }
                ],
            }
        )
    )

    assert check_candidate_resume(config, data_dir=data) == [
        {"strategy_id": "stock-momentum", "status": "matched", "resume_active_events": 2}
    ]


def test_a_declared_history_shorter_than_the_indicators_fails_the_build(tmp_path):
    # A 1500-candle average, resumed with 1000 candles of history.
    config, data = _candidate(
        tmp_path,
        2100,
        strategy_params={"lookback": 1500, "stake_amount": 100.0},
        required_history_bars=1000,
    )

    with pytest.raises(ValueError, match="demo-momentum: .*trades differ.*required_history_bars"):
        check_candidate_resume(config, data_dir=data)


def test_declaring_the_history_the_indicators_read_passes(tmp_path):
    config, data = _candidate(
        tmp_path,
        2100,
        strategy_params={"lookback": 1500, "stake_amount": 100.0},
        required_history_bars=1600,
    )

    (outcome,) = check_candidate_resume(config, data_dir=data)
    assert outcome["status"] == "matched"


def test_a_strategy_without_a_checkpoint_is_skipped_with_its_reason(tmp_path):
    config, data = _candidate(tmp_path, 900, class_name="RememberingMomentum")

    (outcome,) = check_candidate_resume(config, data_dir=data)
    assert outcome["status"] == "skipped"
    assert outcome["reason"].startswith("strategy_state_mutated:")


def test_a_strategy_checkpointed_only_at_its_end_is_not_passed_unchecked(tmp_path):
    # Twenty hours of candles: an end checkpoint, but no event a day before it.
    config, data = _candidate(tmp_path, 20, required_history_bars=5)

    with pytest.raises(ValueError, match="demo-momentum: checkpointed its end but not a day"):
        check_candidate_resume(config, data_dir=data)


def test_each_strategy_runs_on_its_own_as_its_reference_refreshes(tmp_path):
    # Run together, the strategy that makes no checkpoint would leave none for
    # the other either, and neither would be checked.
    config, data = _candidate(tmp_path, 900)
    document = json.loads(config.read_text())
    remembering = {
        **document["strategies"][0],
        "id": "remembering",
        "class_name": "RememberingMomentum",
        "capital_weight": 0.5,
    }
    document["strategies"][0]["capital_weight"] = 0.5
    document["strategies"].append(remembering)
    config.write_text(json.dumps(document))

    outcomes = check_candidate_resume(config, data_dir=data)
    assert [(o["strategy_id"], o["status"]) for o in outcomes] == [
        ("demo-momentum", "matched"),
        ("remembering", "skipped"),
    ]


def test_a_resume_that_cannot_restore_is_not_taken_for_a_match(tmp_path, monkeypatch):
    # It would run full instead, and two full runs always agree.
    from ohlryn.backtest.engine.checkpoint import CheckpointError, CheckpointSession

    def unrestorable(self, state):
        raise CheckpointError("executor_state_fields")

    monkeypatch.setattr(CheckpointSession, "_restore_state", unrestorable)
    config, data = _candidate(tmp_path, 900)

    with pytest.raises(ValueError, match="demo-momentum: resume did not restore"):
        check_candidate_resume(config, data_dir=data)


def test_the_command_prints_each_outcome_and_fails_on_a_mismatch(tmp_path, capsys):
    from ohlryn.cli import main

    matched, data = _candidate(tmp_path / "matched", 900)
    assert main(["candidate-resume-check", "--config", str(matched), "--data", str(data)]) == 0
    assert json.loads(capsys.readouterr().out)[0]["status"] == "matched"

    short, data = _candidate(
        tmp_path / "short",
        2100,
        strategy_params={"lookback": 1500, "stake_amount": 100.0},
        required_history_bars=1000,
    )
    assert main(["candidate-resume-check", "--config", str(short), "--data", str(data)]) == 2
    assert "trades differ" in capsys.readouterr().err

    # What a strategy prints goes to stderr, so the build can read stdout.
    chatty, data = _candidate(tmp_path / "chatty", 900, class_name="ChattyMomentum")
    assert main(["candidate-resume-check", "--config", str(chatty), "--data", str(data)]) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out)[0]["status"] == "matched"
    assert "analyzing" in printed.err

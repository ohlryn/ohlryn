"""The research CLI keeps legacy WFA inputs separate from a live schedule."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import numpy as np
import pandas as pd

from ohlryn.cli import build_parser, main
from ohlryn.config import parse_jsonc
from ohlryn.wfa.research import load_research_config, research_variant_document


def test_wfa_cli_requires_an_explicit_engine(tmp_path: Path) -> None:
    config = tmp_path / "example.json"
    args = build_parser().parse_args(["wfa", "--config", str(config), "--engine", "rust"])
    assert args.config == config
    assert args.engine == "rust"


def test_adjacent_live_schedule_does_not_override_research_candidate(tmp_path: Path) -> None:
    path = tmp_path / "example.json"
    path.write_text(
        json.dumps(
            {
                "account": {"settlement_currency": "USDT", "initial_cash": 1000},
                "data": {"exchange": "binance"},
                "strategies": [
                    {
                        "id": "example",
                        "class_name": "Example",
                        "timeframe": "15m",
                        "instruments": ["BTC/USDT:USDT"],
                        "strategy_params": {"fast": 5},
                        "parameter_schedule": {"file": "example.schedule.json"},
                        "pair_params": {"BTC/USDT:USDT": {"fast": 1}},
                        "capital_weight": 0.25,
                    }
                ],
            }
        )
    )
    (tmp_path / "example.schedule.json").write_text("[]")
    (tmp_path / "example.research.json").write_text(
        json.dumps({"wfa": {"train_days": 180, "test_days": 30, "grid": {"fast": [5, 10]}}})
    )

    config = load_research_config(path)
    variant = research_variant_document(config.document, {"fast": 10})
    strategy = variant["strategies"][0]
    assert strategy["strategy_params"]["fast"] == 10
    assert "parameter_schedule" not in strategy
    assert "pair_params" not in strategy
    assert strategy["capital_weight"] == 1.0
    assert config.grid == {"fast": [5, 10]}


def test_python_wfa_cli_runs_candidates_and_writes_an_adjacent_schedule(
    tmp_path: Path, monkeypatch
) -> None:
    example = Path(__file__).parents[1] / "examples" / "engine-backtest"
    document = parse_jsonc((example / "config.jsonc").read_text())
    document["strategies"][0]["strategy_params"] = {"stake_amount": 500.0}
    config = tmp_path / "example.json"
    config.write_text(json.dumps(document))
    config.with_name("example.research.json").write_text(
        json.dumps(
            {
                "wfa": {
                    "train_days": 2,
                    "test_days": 2,
                    "data_start": "2026-01-01",
                    "fitness": "sqn",
                    "grid": {"stake_amount": [500.0, 800.0]},
                }
            }
        )
    )
    data_dir = tmp_path / "data" / "example-venue"
    data_dir.mkdir(parents=True)
    hours = np.arange(145)
    close = 100.0 + 4.0 * np.sin(hours * 2 * np.pi / 12)
    opened = np.r_[close[0], close[:-1]]
    pd.DataFrame(
        {
            "date": pd.date_range("2026-01-01", periods=len(hours), freq="h", tz="UTC"),
            "open": opened,
            "high": np.maximum(opened, close) * 1.002,
            "low": np.minimum(opened, close) * 0.998,
            "close": close,
            "volume": 1000.0,
        }
    ).to_feather(data_dir / "EXAMPLE_USDT-1h.feather")
    results = tmp_path / "result.json"

    assert (
        main(
            [
                "wfa",
                "--config",
                str(config),
                "--engine",
                "python",
                "--data",
                str(tmp_path / "data"),
                "--workspace",
                str(example / "workspace"),
                "--results",
                str(results),
            ]
        )
        == 0
    )
    decided = json.loads(results.read_text())["windows"]
    schedule = json.loads((tmp_path / "example.schedule.json").read_text())
    assert decided
    assert schedule[0]["source"] == "prefix"
    assert schedule[0]["params"] == {}
    assert any(entry["source"] == "wfa" for entry in schedule)

    # A workspace-local policy can use the same runner without packaging an
    # entry point. The source directory is a temporary copy of the example.
    workspace = tmp_path / "workspace"
    shutil.copytree(example / "workspace", workspace)
    policy_file = workspace / "research" / "fitness.py"
    policy_file.parent.mkdir()
    policy_file.write_text(
        "from ohlryn.wfa import WindowAssessment, scored\n"
        "def score_window(candidates, context):\n"
        "    return tuple(WindowAssessment(item.run.run_id, scored(float(item.run.equity[-1]))) "
        "for item in candidates)\n"
    )
    config.with_name("example.research.json").write_text(
        json.dumps(
            {
                "wfa": {
                    "train_days": 2,
                    "test_days": 2,
                    "data_start": "2026-01-01",
                    "grid": {"stake_amount": [500.0, 800.0]},
                    "window_policy": "research/fitness.py:score_window",
                }
            }
        )
    )

    def reject_second_load(*_args, **_kwargs):
        raise AssertionError("policy source must be loaded once for hash and execution")

    monkeypatch.setattr("ohlryn.wfa.research_policy.load_window_policy", reject_second_load)
    assert (
        main(
            [
                "wfa",
                "--config",
                str(config),
                "--engine",
                "python",
                "--data",
                str(tmp_path / "data"),
                "--workspace",
                str(workspace),
                "--results",
                str(results),
            ]
        )
        == 0
    )
    assert json.loads(results.read_text())["windows"]

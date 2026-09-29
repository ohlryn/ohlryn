"""The CLI reuses finished windows and reruns only new or incomplete tails."""

from __future__ import annotations

import json
import shutil
import sys
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from ohlryn._validation import SpecValidationError
from ohlryn.backtest.artifacts import BackendIdentity
from ohlryn.config import parse_jsonc
from ohlryn.wfa import research_update
from ohlryn.wfa.research import ResearchConfig


def _window(number: int, start: str, end: str, value: float) -> dict:
    return {
        "window": number,
        "train": "2026-01-01~2026-01-11",
        "test": f"{start}~{end}",
        "is_fitness": value,
        "oos_roi": 1.0,
        "oos_mdd": 2.0,
        "oos_trades": 4,
        "best_params": {"threshold": value},
    }


def test_full_then_incremental_preserves_old_window_and_updates_adjacent_schedule(
    tmp_path: Path, monkeypatch
) -> None:
    config = tmp_path / "example.json"
    config.write_text(
        json.dumps(
            {
                "data": {"exchange": "binance"},
                "workspace": {"path": "strategies"},
                "strategies": [
                    {
                        "id": "example",
                        "class_name": "Example",
                        "timeframe": "15m",
                        "instruments": ["BTC/USDT:USDT"],
                    }
                ],
            }
        )
    )
    (tmp_path / "example.research.json").write_text(
        json.dumps(
            {
                "wfa": {
                    "train_days": 10,
                    "test_days": 10,
                    "data_start": "2026-01-01",
                    "grid": {"threshold": [0.5, 1.5]},
                }
            }
        )
    )
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = [datetime(2026, 1, 21, tzinfo=UTC)]
    monkeypatch.setattr(
        research_update, "resolve_research_data_range", lambda _config, _root: (start, end[0])
    )
    monkeypatch.setattr(
        research_update, "research_config_hash", lambda _config, _workspace, **_kwargs: "same-hash"
    )
    monkeypatch.setattr(
        research_update,
        "load_backend",
        lambda _engine: SimpleNamespace(identity=BackendIdentity("test.rust", "build-a")),
    )
    calls = []

    def fake_grid(_config, data_start, data_end, **kwargs):
        calls.append((data_start, data_end, kwargs["engine"]))
        if len(calls) == 1:
            return [_window(1, "2026-01-11", "2026-01-21", 0.5)]
        return [_window(1, "2026-01-21", "2026-01-31", 1.5)]

    monkeypatch.setitem(
        sys.modules, "ohlryn.wfa.research_run", SimpleNamespace(run_research_grid=fake_grid)
    )
    results = tmp_path / "results.json"

    first, _, schedule = research_update.update_research(
        config, engine="rust", results_path=results
    )
    assert first == "full"
    assert schedule == tmp_path / "example.schedule.json"
    assert [item["source"] for item in json.loads(schedule.read_text())] == ["prefix", "wfa"]

    end[0] = datetime(2026, 2, 1, tzinfo=UTC)
    second, _, _ = research_update.update_research(config, engine="rust", results_path=results)
    assert second == "incremental"
    assert calls == [
        (start, datetime(2026, 1, 21, tzinfo=UTC), "rust"),
        (datetime(2026, 1, 11, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC), "rust"),
    ]
    stored = json.loads(results.read_text())
    assert [window["window"] for window in stored["windows"]] == [1, 2]
    assert [window["best_params"] for window in stored["windows"]] == [
        {"threshold": 0.5},
        {"threshold": 1.5},
    ]
    assert [item["source"] for item in json.loads(schedule.read_text())] == [
        "prefix",
        "wfa",
        "wfa",
        "carry_forward",
    ]


def test_failed_schedule_replace_preserves_the_live_file(tmp_path: Path, monkeypatch) -> None:
    schedule = tmp_path / "example.schedule.json"
    schedule.write_bytes(b"previous live schedule")
    result_file = tmp_path / "results.json"
    result_file.write_bytes(b"previous research results")
    config = ResearchConfig(
        tmp_path / "example.json",
        {"strategies": [{"id": "example"}]},
        {"data_start": "2026-01-01", "test_days": 10},
        {"threshold": [0.5]},
    )
    original_replace = Path.replace

    def fail_schedule_replace(path: Path, target: Path):
        if target == schedule:
            raise OSError("cannot replace live schedule")
        return original_replace(path, target)

    monkeypatch.setattr(Path, "replace", fail_schedule_replace)
    with pytest.raises(OSError, match="cannot replace live schedule"):
        research_update._write_outputs(
            [_window(1, "2026-01-11", "2026-01-21", 0.5)],
            config,
            "hash",
            result_file,
            schedule,
            None,
        )
    assert schedule.read_bytes() == b"previous live schedule"
    assert result_file.read_bytes() == b"previous research results"
    assert not schedule.with_suffix(".tmp.json").exists()


def test_research_hash_covers_full_document_engine_and_effective_roots(tmp_path: Path) -> None:
    example = Path(__file__).parents[1] / "examples" / "engine-backtest"
    document = parse_jsonc((example / "config.jsonc").read_text())
    config = ResearchConfig(
        example / "config.jsonc",
        document,
        {"grid": {"stake_amount": [500.0]}},
        {"stake_amount": [500.0]},
    )
    workspace = example / "workspace"

    def digest(
        candidate,
        *,
        engine="rust",
        data_dir=tmp_path / "data",
        workspace_path=workspace,
        identity=BackendIdentity("test.rust", "build-a"),
        policy_digest=None,
    ):
        return research_update.research_config_hash(
            candidate,
            workspace_path,
            engine=engine,
            data_dir=data_dir,
            backend_identity=identity,
            window_policy_digest=policy_digest,
        )

    baseline = digest(config)
    for field, value in (
        ("cost_model", {"commission": 0.02}),
        ("account", {"settlement_currency": "USDT", "initial_cash": 2000}),
        ("execution_policy", {"fill_policy": "next_open"}),
        ("data", {"exchange": "different"}),
    ):
        changed = deepcopy(document)
        changed[field] = value
        assert digest(ResearchConfig(config.path, changed, config.wfa, config.grid)) != baseline
    assert digest(config, engine="python") != baseline
    assert digest(config, identity=BackendIdentity("test.rust", "build-b")) != baseline
    assert digest(config, policy_digest="b" * 64) != baseline
    assert digest(config, data_dir=tmp_path / "other-data") != baseline
    other_workspace = tmp_path / "other-workspace"
    shutil.copytree(workspace, other_workspace)
    assert digest(config, workspace_path=other_workspace) != baseline


def test_research_policy_hash_changes_when_builtin_fitness_changes(tmp_path: Path) -> None:
    (tmp_path / "research_run.py").write_text("run-v1")
    fitness = tmp_path / "fitness.py"
    fitness.write_text("fitness-v1")
    baseline = research_update._research_policy_hash(tmp_path)

    fitness.write_text("fitness-v2")
    assert research_update._research_policy_hash(tmp_path) != baseline


def test_data_range_includes_last_stored_candle_in_exclusive_oos_end(
    tmp_path: Path, monkeypatch
) -> None:
    config = ResearchConfig(
        tmp_path / "example.json",
        {
            "data": {"exchange": "binance"},
            "strategies": [{"instruments": ["BTC/USDT:USDT"], "timeframe": "15m"}],
        },
        {"data_start": "2026-01-01", "train_days": 1, "test_days": 1},
        {"fast": [5]},
    )
    last_open = datetime.fromisoformat("2026-01-03T12:00:00+00:00")
    monkeypatch.setattr(
        research_update,
        "get_data_start_date",
        lambda *_args, **_kwargs: datetime(2026, 1, 1, tzinfo=UTC),
    )
    monkeypatch.setattr(research_update, "get_data_end_date", lambda *_args, **_kwargs: last_open)

    start, exclusive_end = research_update.resolve_research_data_range(config, tmp_path)
    assert exclusive_end == datetime.fromisoformat("2026-01-03T12:15:00+00:00")
    windows = research_update.research_windows(start, exclusive_end, 1, 1)
    assert windows[-1][3] == exclusive_end
    assert exclusive_end - research_update.timedelta(milliseconds=1) > last_open
    assert all(train_end == test_start for _, train_end, test_start, _ in windows)


def test_all_no_alive_windows_never_overwrite_live_schedule(tmp_path: Path) -> None:
    schedule = tmp_path / "example.schedule.json"
    schedule.write_bytes(b"previous live schedule")
    config = ResearchConfig(
        tmp_path / "example.json",
        {"strategies": [{"id": "example"}]},
        {"data_start": "2026-01-01", "test_days": 10},
        {"threshold": [0.5]},
    )
    result_file = tmp_path / "results.json"

    with pytest.raises(SpecValidationError, match="without a selected window"):
        research_update._write_outputs([], config, "hash", result_file, schedule, None)
    assert schedule.read_bytes() == b"previous live schedule"
    assert not result_file.exists()

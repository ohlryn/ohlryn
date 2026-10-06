from __future__ import annotations

import json
from pathlib import Path

import pytest

from ohlryn.backtest import ArtifactReader
from ohlryn.cli import main
from ohlryn.config import parse_jsonc

EXAMPLE = Path(__file__).parents[1] / "examples/guide-walkthrough"


def split_configs(tmp_path):
    document = parse_jsonc((EXAMPLE / "config.jsonc").read_text())
    document["workspace"]["path"] = str(EXAMPLE / "workspace")
    paths = []
    for i, strategy in enumerate(document["strategies"]):
        path = tmp_path / f"part-{i}.json"
        path.write_text(json.dumps({**document, "strategies": [strategy]}))
        paths.append(path)
    golden = tmp_path / "golden.json"
    golden.write_text(json.dumps(document))
    return paths, golden


@pytest.mark.parametrize("repeated", [False, True])
def test_multiple_configs_execute_one_shared_portfolio_matching_manual_composition(
    tmp_path, repeated, capsys
):
    paths, golden = split_configs(tmp_path)
    flags = ["--config", str(paths[0])]
    if repeated:
        flags += ["--config"]
    flags += [str(paths[1])]
    common = [
        "--data",
        str(EXAMPLE / "data"),
        "--no-report",
        "--created-at",
        "2026-07-01T00:00:00Z",
    ]
    assert (
        main(["backtest", *flags, *common, "--output", str(tmp_path / "merged"), "--run-id", "run"])
        == 0
    )
    assert (
        main(
            [
                "backtest",
                "--config",
                str(golden),
                *common,
                "--output",
                str(tmp_path / "golden"),
                "--run-id",
                "run",
            ]
        )
        == 0
    )
    merged = ArtifactReader().read(tmp_path / "merged/run")
    explicit = ArtifactReader().read(tmp_path / "golden/run")
    assert merged.trades == explicit.trades
    assert list(merged.equity) == list(explicit.equity)
    assert merged.costs == explicit.costs
    manifests = [
        json.loads((tmp_path / name / "run/manifest.json").read_text())
        for name in ("merged", "golden")
    ]
    for key in (
        "spec_fingerprint",
        "schedule_fingerprints",
        "schedule_sources",
        "data_fingerprints",
        "strategy_fingerprints",
    ):
        assert manifests[0].get(key) == manifests[1].get(key)
    assert len(list((tmp_path / "merged").glob("*/manifest.json"))) == 1


@pytest.mark.parametrize(
    "field,value",
    [
        (
            "account",
            {
                "settlement_currency": "USDT",
                "initial_cash": 3,
                "margin": {"policy": "cross", "max_leverage": 2, "short_enabled": False},
            },
        ),
        ("data", {"exchange": "demo-venue", "start": "2025-01-01T00:00:00Z"}),
        ("workspace", {"source": "external", "path": "other"}),
    ],
)
def test_conflicting_common_fields_name_file_and_field_before_publication(
    tmp_path, field, value, capsys
):
    paths, _ = split_configs(tmp_path)
    document = json.loads(paths[1].read_text())
    document[field] = value
    paths[1].write_text(json.dumps(document))
    output = tmp_path / "runs"
    assert (
        main(
            [
                "backtest",
                "--config",
                *map(str, paths),
                "--data",
                str(EXAMPLE / "data"),
                "--output",
                str(output),
                "--no-report",
            ]
        )
        == 2
    )
    error = capsys.readouterr().err
    assert str(paths[1]) in error and field in error
    assert not output.exists()


@pytest.mark.parametrize("broken", ["duplicate", "missing", "invalid", "allocation"])
def test_bad_input_is_not_hidden_by_strategy_selection(tmp_path, broken, capsys):
    paths, _ = split_configs(tmp_path)
    if broken == "duplicate":
        paths[1].write_text(paths[0].read_text())
    elif broken == "missing":
        paths[1].unlink()
    elif broken == "invalid":
        paths[1].write_text("{broken")
    else:
        paths[1].write_text('{"allocation": {}}')
    assert (
        main(
            [
                "backtest",
                "--config",
                *map(str, paths),
                "--strategy",
                "crossover-spot",
                "--data",
                str(EXAMPLE / "data"),
                "--output",
                str(tmp_path / "runs"),
                "--no-report",
            ]
        )
        == 2
    )
    assert str(paths[1]) in capsys.readouterr().err
    assert not (tmp_path / "runs").exists()


def test_global_selection_preserves_weight_params_source_costs_and_local_schedules(tmp_path):
    from ohlryn.config import load_backtest_spec_files

    paths, _ = split_configs(tmp_path)
    for i, path in enumerate(paths):
        directory = tmp_path / f"dir{i}"
        directory.mkdir()
        document = json.loads(path.read_text())
        document["workspace"]["path"] = str(EXAMPLE / "workspace")
        strategy = document["strategies"][0]
        strategy["capital_weight"] = 0.8 if i else 1.0
        strategy["strategy_params"]["stake_amount"] = 3123 if i else 4242
        schedule = strategy.pop(
            "parameter_schedule",
            [
                {
                    "start": "2026-01-01T00:00:00Z",
                    "end": "2026-06-01T00:00:00Z",
                    "params": {"fast": 12},
                }
            ],
        )
        path = directory / "config.json"
        path.write_text(json.dumps(document))
        sidecar = directory / "config.schedule.json"
        sidecar.write_text(json.dumps(schedule))
        if i:
            document["cost_model"]["commission"] = 0.001
            document["data"]["exchange"] = "bybit"
            path.write_text(json.dumps(document))
        paths[i] = path
    spec = load_backtest_spec_files(paths)
    payloads = [s.payload for s in spec.strategies]
    assert [s["id"] for s in payloads] == ["crossover-spot", "crossover-perp"]
    assert [s["capital_weight"] for s in payloads] == [1.0, 0.8]
    assert [s["strategy_params"]["stake_amount"] for s in payloads] == [4242, 3123]
    assert payloads[1]["data"]["exchange"] == "bybit"
    assert spec.cost_model_for("crossover-perp").commission.rate == 0.001
    assert spec.cost_model_for("crossover-spot").commission.rate == 0.0006
    for i, sid in enumerate(["crossover-spot", "crossover-perp"]):
        assert spec.schedule_sources[sid]["path"] == str(
            paths[i].with_suffix(".schedule.json").resolve()
        )
        assert spec.schedule_sources[sid]["source"] == "default_file"
    selected = load_backtest_spec_files(paths, strategy_ids=["crossover-perp"])
    assert [s.payload["id"] for s in selected.strategies] == ["crossover-perp"]
    assert list(selected.schedule_sources) == ["crossover-perp"]


def test_different_project_data_and_output_roots_need_explicit_overrides(
    tmp_path, monkeypatch, capsys
):
    from ohlryn.application.root import OHLRYN_ROOT_ENV

    monkeypatch.delenv(OHLRYN_ROOT_ENV)
    paths, _ = split_configs(tmp_path)
    for i, path in enumerate(paths):
        root = tmp_path / f"project{i}"
        root.mkdir()
        (root / "ohlryn.toml").write_text(f'[paths]\nroot="{root}/storage"\ndata="data"\n')
        target = root / "config.json"
        target.write_text(path.read_text())
        paths[i] = target
    assert (
        main(
            [
                "backtest",
                "--config",
                *map(str, paths),
                "--output",
                str(tmp_path / "runs"),
                "--no-report",
            ]
        )
        == 2
    )
    assert "data root conflicts" in capsys.readouterr().err
    assert (
        main(
            [
                "backtest",
                "--config",
                *map(str, paths),
                "--data",
                str(EXAMPLE / "data"),
                "--no-report",
            ]
        )
        == 2
    )
    assert "output root conflicts" in capsys.readouterr().err
    assert (
        main(
            [
                "backtest",
                "--config",
                *map(str, paths),
                "--data",
                str(EXAMPLE / "data"),
                "--output",
                str(tmp_path / "runs"),
                "--no-report",
            ]
        )
        == 0
    )


def test_runtime_config_refusal_still_names_input_files_before_publication(tmp_path, capsys):
    paths, _ = split_configs(tmp_path)
    document = json.loads(paths[1].read_text())
    del document["strategies"][0]["class_name"]
    paths[1].write_text(json.dumps(document))
    assert (
        main(
            [
                "backtest",
                "--config",
                *map(str, paths),
                "--data",
                str(EXAMPLE / "data"),
                "--output",
                str(tmp_path / "runs"),
                "--no-report",
            ]
        )
        == 2
    )
    error = capsys.readouterr().err
    assert str(paths[1]) in error and "class_name" in error
    assert not (tmp_path / "runs").exists()

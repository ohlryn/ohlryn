"""Query-time generic reporting from immutable run artifacts."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest


def _copy_v1_artifact(tmp_path: Path) -> Path:
    source = Path(__file__).parents[1] / "examples" / "event-driven-toy" / "expected"
    target = tmp_path / "public-toy-run"
    shutil.copytree(source, target)
    return target


def test_v1_raw_artifact_rebuilds_minimal_generic_summary_without_report_input(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import (
        ArtifactReader,
        DatasetState,
        build_generic_summary,
    )

    artifact_path = _copy_v1_artifact(tmp_path)
    reader = ArtifactReader()
    baseline = reader.read(artifact_path)

    legacy_report_path = artifact_path / "report.json"
    legacy_report = json.loads(legacy_report_path.read_text(encoding="utf-8"))
    legacy_report.update(
        {
            "final_cash": -999,
            "net_profit": -999,
            "trade_count": 999,
        }
    )
    legacy_report_path.write_text(json.dumps(legacy_report), encoding="utf-8")

    model = reader.read(artifact_path)
    summary = build_generic_summary(model)

    assert model.source.artifact_content_fingerprint == (
        baseline.source.artifact_content_fingerprint
    )
    assert model.source.reporting_currency == "USDT"
    assert summary.report_schema_version == 1
    assert summary.definition_id == "generic-summary"
    assert summary.definition_version == 1
    assert summary.metrics["period_start"].value == "2026-01-01T00:00:00.000000Z"
    assert summary.metrics["period_end"].value == "2026-01-01T03:00:00.000000Z"
    assert summary.metrics["roi"].value == 2.6775
    assert summary.metrics["roi"].unit == "percent"
    assert summary.metrics["mtm_mdd"].value == 0.0
    assert summary.metrics["trade_count"].value == 1
    assert summary.metrics["cost_total"].state is DatasetState.UNAVAILABLE
    assert summary.metrics["liquidation_count"].state is DatasetState.UNAVAILABLE


def test_generic_summary_serialization_is_deterministic_and_preserves_availability(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import ArtifactReader, build_generic_summary

    model = ArtifactReader().read(_copy_v1_artifact(tmp_path))

    first = build_generic_summary(model).canonical_json_bytes()
    second = build_generic_summary(model).canonical_json_bytes()
    payload = json.loads(first)
    golden = (
        Path(__file__).parents[1]
        / "examples"
        / "event-driven-toy"
        / "expected-generic-summary-v1.json"
    ).read_bytes()

    assert first == second == golden
    assert first.endswith(b"\n")
    assert payload["report_definition"] == {
        "id": "generic-summary",
        "version": 1,
    }
    assert payload["source"] == {
        "artifact_schema_version": 1,
        "run_id": "public-toy-run",
        "artifact_content_fingerprint": model.source.artifact_content_fingerprint,
        "manifest_fingerprint": model.source.manifest_fingerprint,
        "engine_version": "0.0.1a0",
        "build_version": "docs-example",
        "reporting_currency": "USDT",
    }
    assert payload["metrics"]["mtm_mdd"] == {
        "state": "present",
        "unit": "percent",
        "value": 0.0,
    }
    assert payload["metrics"]["cost_total"] == {
        "reason": "v1-cost-ledger-unavailable",
        "state": "unavailable",
    }


def test_v1_empty_trade_dataset_is_present_zero_not_unavailable(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader, DatasetState, build_generic_summary

    artifact_path = _copy_v1_artifact(tmp_path)
    (artifact_path / "trades.json").write_text("[]\n", encoding="utf-8")

    model = ArtifactReader().read(artifact_path)
    summary = build_generic_summary(model)

    assert model.trades_availability.state is DatasetState.PRESENT
    assert summary.metrics["trade_count"].state is DatasetState.PRESENT
    assert summary.metrics["trade_count"].value == 0


def test_generic_summary_mtm_mdd_is_signed_from_running_peak(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader, build_generic_summary

    artifact_path = _copy_v1_artifact(tmp_path)
    equity_path = artifact_path / "equity.json"
    equity = json.loads(equity_path.read_text(encoding="utf-8"))
    for point, value in zip(equity, (1000, 1200, 900, 1100), strict=True):
        point["equity"] = value
    equity_path.write_text(json.dumps(equity), encoding="utf-8")

    summary = build_generic_summary(ArtifactReader().read(artifact_path))

    assert summary.metrics["roi"].value == 10.0
    assert summary.metrics["mtm_mdd"].value == -25.0


def test_artifact_reader_rejects_unknown_exact_schema_version(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    artifact_path = tmp_path / "future-artifact"
    artifact_path.mkdir()
    (artifact_path / "manifest.json").write_text(
        '{"schema_version":2}\n',
        encoding="utf-8",
    )

    with pytest.raises(
        SpecValidationError,
        match="unsupported run artifact schema_version: 2",
    ):
        ArtifactReader().read(artifact_path)


def test_artifact_reader_rejects_tampered_spec_fingerprint(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    artifact_path = _copy_v1_artifact(tmp_path)
    manifest_path = artifact_path / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["spec_fingerprint"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(SpecValidationError, match="spec_fingerprint"):
        ArtifactReader().read(artifact_path)


def test_artifact_reader_rejects_invalid_v1_manifest_semantics(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    artifact_path = _copy_v1_artifact(tmp_path)
    manifest_path = artifact_path / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["created_at"] = "not-a-timestamp"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(SpecValidationError, match="created_at"):
        ArtifactReader().read(artifact_path)


def test_artifact_reader_strict_parses_legacy_report_without_using_its_values(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    artifact_path = _copy_v1_artifact(tmp_path)
    (artifact_path / "report.json").write_text(
        '{"trade_count":1,"trade_count":2}\n',
        encoding="utf-8",
    )

    with pytest.raises(SpecValidationError, match="duplicate JSON key"):
        ArtifactReader().read(artifact_path)


def test_artifact_reader_rejects_v1_payload_outside_writer_resource_bounds(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import (
        MAX_INTEGER_DIGITS,
        ArtifactReader,
        SpecValidationError,
    )

    artifact_path = _copy_v1_artifact(tmp_path)
    oversized_integer = "1" + ("0" * MAX_INTEGER_DIGITS)
    (artifact_path / "report.json").write_text(
        f'{{"oversized_integer":{oversized_integer}}}\n',
        encoding="utf-8",
    )

    with pytest.raises(SpecValidationError, match="digits"):
        ArtifactReader().read(artifact_path)

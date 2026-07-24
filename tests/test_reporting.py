"""Query-time generic reporting from immutable run artifacts."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import pytest


def _copy_v1_artifact(tmp_path: Path) -> Path:
    source = Path(__file__).parents[1] / "examples" / "event-driven-toy" / "expected"
    target = tmp_path / "public-toy-run"
    shutil.copytree(source, target)
    return target


def _rewrite_manifest(artifact_path: Path, mutate) -> None:
    from ohlryn.backtest.artifacts import _compute_artifact_content_fingerprint

    manifest_path = artifact_path / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    mutate(manifest)
    manifest["artifact_content_fingerprint"] = (
        _compute_artifact_content_fingerprint(manifest)
    )
    manifest_path.write_text(
        json.dumps(
            manifest,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        + "\n",
        encoding="utf-8",
    )


def _rewrite_dataset(
    artifact_path: Path,
    name: str,
    records: list[dict[str, object]],
) -> None:
    payload = b"".join(
        (
            json.dumps(
                record,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
            + "\n"
        ).encode("utf-8")
        for record in records
    )
    (artifact_path / "data" / f"{name}.jsonl").write_bytes(payload)

    def update(manifest):
        manifest["datasets"][name]["sha256"] = hashlib.sha256(payload).hexdigest()
        manifest["datasets"][name]["row_count"] = len(records)

    _rewrite_manifest(artifact_path, update)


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
    model = reader.read(artifact_path)
    summary = build_generic_summary(model)

    assert not (artifact_path / "report.json").exists()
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
    _rewrite_dataset(artifact_path, "trades", [])

    model = ArtifactReader().read(artifact_path)
    summary = build_generic_summary(model)

    assert model.trades_availability.state is DatasetState.PRESENT
    assert summary.metrics["trade_count"].state is DatasetState.PRESENT
    assert summary.metrics["trade_count"].value == 0


def test_generic_summary_mtm_mdd_is_signed_from_running_peak(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader, build_generic_summary

    artifact_path = _copy_v1_artifact(tmp_path)
    equity_path = artifact_path / "data" / "equity.jsonl"
    equity = [json.loads(line) for line in equity_path.read_text().splitlines()]
    for point, value in zip(equity, (1000, 1200, 900, 1100), strict=True):
        point["equity"] = value
    _rewrite_dataset(artifact_path, "equity", equity)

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
    _rewrite_manifest(
        artifact_path,
        lambda manifest: manifest.__setitem__("spec_fingerprint", "0" * 64),
    )

    with pytest.raises(SpecValidationError, match="spec_fingerprint"):
        ArtifactReader().read(artifact_path)


def test_artifact_reader_rejects_invalid_v1_manifest_semantics(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    artifact_path = _copy_v1_artifact(tmp_path)
    _rewrite_manifest(
        artifact_path,
        lambda manifest: manifest.__setitem__("created_at", "not-a-timestamp"),
    )

    with pytest.raises(SpecValidationError, match="created_at"):
        ArtifactReader().read(artifact_path)


def test_artifact_reader_rejects_unindexed_derived_report(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    artifact_path = _copy_v1_artifact(tmp_path)
    (artifact_path / "report.json").write_text('{"trade_count":999}\n', encoding="utf-8")

    with pytest.raises(SpecValidationError, match="unexpected entries"):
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
    payload = (
        '{"trade_id":"public-toy-run:trade:00000001",'
        f'"oversized_integer":{oversized_integer}}}\n'
    ).encode()
    (artifact_path / "data" / "trades.jsonl").write_bytes(payload)

    def update(manifest):
        manifest["datasets"]["trades"]["sha256"] = hashlib.sha256(payload).hexdigest()
        manifest["datasets"]["trades"]["row_count"] = 1

    _rewrite_manifest(artifact_path, update)

    with pytest.raises(SpecValidationError, match="digits"):
        ArtifactReader().read(artifact_path)


def test_artifact_reader_rejects_raw_dataset_hash_corruption(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    artifact_path = _copy_v1_artifact(tmp_path)
    trades_path = artifact_path / "data" / "trades.jsonl"
    trades_path.write_bytes(trades_path.read_bytes().replace(b"26.775", b"999.0"))

    with pytest.raises(SpecValidationError, match="SHA-256 mismatch"):
        ArtifactReader().read(artifact_path)


@pytest.mark.parametrize("name", ["trades", "equity"])
def test_artifact_reader_requires_core_datasets_to_be_present(
    tmp_path: Path,
    name: str,
) -> None:
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    artifact_path = _copy_v1_artifact(tmp_path)
    (artifact_path / "data" / f"{name}.jsonl").unlink()

    def mark_unavailable(manifest):
        manifest["datasets"][name] = {
            "availability": "unavailable",
            "reason": "producer-did-not-create-dataset",
        }

    _rewrite_manifest(artifact_path, mark_unavailable)

    with pytest.raises(SpecValidationError, match=f"{name} dataset must be present"):
        ArtifactReader().read(artifact_path)


def test_artifact_reader_applies_writer_resource_bounds_to_manifest(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import MAX_INTEGER_DIGITS, ArtifactReader, SpecValidationError

    artifact_path = _copy_v1_artifact(tmp_path)
    oversized_seed = 10**MAX_INTEGER_DIGITS
    _rewrite_manifest(
        artifact_path,
        lambda manifest: manifest.__setitem__("seed", oversized_seed),
    )

    with pytest.raises(SpecValidationError, match="digits"):
        ArtifactReader().read(artifact_path)


def test_artifact_reader_wraps_host_json_integer_parser_limit(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    artifact_path = _copy_v1_artifact(tmp_path)
    manifest_path = artifact_path / "manifest.json"
    manifest_path.write_bytes(
        manifest_path.read_bytes().replace(b'"seed":7', b'"seed":' + (b"1" * 5000))
    )

    with pytest.raises(SpecValidationError, match="strict JSON"):
        ArtifactReader().read(artifact_path)

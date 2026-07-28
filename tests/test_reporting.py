"""Query-time generic reporting from immutable run artifacts."""

from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from ohlryn.backtest import DatasetAvailability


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


def _present_dataset(
    artifact_path: Path,
    name: str,
    records: list[dict[str, object]],
) -> None:
    """Promote a non-present v1 dataset to a present, indexed one."""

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
        manifest["datasets"][name] = {
            "availability": "present",
            "path": f"data/{name}.jsonl",
            "media_type": "application/x-ndjson",
            "record_schema_version": 1,
            "sha256": hashlib.sha256(payload).hexdigest(),
            "row_count": len(records),
            "ordering_key": "event_id",
        }

    _rewrite_manifest(artifact_path, update)


def test_registry_serializes_every_definition_in_canonical_id_order(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import REPORT_DEFINITIONS, ArtifactReader

    model = ArtifactReader().read(_copy_v1_artifact(tmp_path))

    reports = REPORT_DEFINITIONS.build_all(model)
    identifiers = [report.definition_id for report in reports]

    assert identifiers == sorted(identifiers)
    assert identifiers == list(REPORT_DEFINITIONS.definition_ids())
    assert "generic-summary" in identifiers
    assert "trade-quality" in identifiers
    assert all(report.source == model.source for report in reports)


def test_registry_refuses_duplicate_and_unknown_definitions() -> None:
    from ohlryn.backtest import (
        ReportDefinition,
        ReportDefinitionRegistry,
        SpecValidationError,
    )

    registry = ReportDefinitionRegistry()
    definition = ReportDefinition("only", 1, lambda model: {})
    registry.register(definition)

    with pytest.raises(SpecValidationError, match="duplicate report definition: only"):
        registry.register(definition)
    with pytest.raises(SpecValidationError, match="unknown report definition: 'missing'"):
        registry.get("missing")


def test_registry_rejects_a_foreign_model_before_building(tmp_path: Path) -> None:
    from ohlryn.backtest import REPORT_DEFINITIONS, SpecValidationError

    with pytest.raises(SpecValidationError, match="exact CanonicalReportModel"):
        REPORT_DEFINITIONS.build("generic-summary", object())


def test_generic_summary_reports_a_present_cost_ledger_and_liquidation_stream(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import ArtifactReader, DatasetState, build_generic_summary

    artifact_path = _copy_v1_artifact(tmp_path)
    _present_dataset(
        artifact_path,
        "costs",
        [
            {
                "event_id": "cost-001",
                "timestamp": "2026-01-01T01:00:00.000000Z",
                "component": "commission",
                "amount": 0.099,
            },
            {
                "event_id": "cost-002",
                "timestamp": "2026-01-01T03:00:00.000000Z",
                "component": "commission",
                "amount": 0.126,
            },
        ],
    )
    _present_dataset(
        artifact_path,
        "liquidations",
        [
            {
                "event_id": "liq-001",
                "timestamp": "2026-01-01T02:00:00.000000Z",
                "position_id": "position-001",
                "instrument_id": "TOY-USDT",
            }
        ],
    )

    model = ArtifactReader().read(artifact_path)
    summary = build_generic_summary(model)

    assert [record.event_id for record in model.costs] == ["cost-001", "cost-002"]
    assert model.liquidations[0].instrument_id == "TOY-USDT"
    assert summary.metrics["cost_total"].state is DatasetState.PRESENT
    assert summary.metrics["cost_total"].value == 0.225
    assert summary.metrics["cost_total"].unit == "amount"
    assert summary.metrics["liquidation_count"].value == 1


def test_generic_summary_carries_the_dataset_reason_when_costs_are_absent(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import ArtifactReader, DatasetState, build_generic_summary

    artifact_path = _copy_v1_artifact(tmp_path)
    _rewrite_manifest(
        artifact_path,
        lambda manifest: manifest["datasets"].__setitem__(
            "liquidations",
            {"availability": "not_applicable", "reason": "cash-account"},
        ),
    )

    summary = build_generic_summary(ArtifactReader().read(artifact_path))

    assert summary.metrics["liquidation_count"].state is DatasetState.NOT_APPLICABLE
    assert summary.metrics["liquidation_count"].reason == "cash-account"
    assert summary.metrics["cost_total"].reason == "v1-cost-ledger-unavailable"


def test_present_empty_cost_ledger_is_a_zero_total_not_an_absent_metric(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import ArtifactReader, DatasetState, build_generic_summary

    artifact_path = _copy_v1_artifact(tmp_path)
    _present_dataset(artifact_path, "costs", [])

    summary = build_generic_summary(ArtifactReader().read(artifact_path))

    assert summary.metrics["cost_total"].state is DatasetState.PRESENT
    assert summary.metrics["cost_total"].value == 0.0


def test_trade_quality_projects_realized_trade_statistics(tmp_path: Path) -> None:
    from ohlryn.backtest import REPORT_DEFINITIONS, ArtifactReader

    artifact_path = _copy_v1_artifact(tmp_path)
    trades_path = artifact_path / "data" / "trades.jsonl"
    template = json.loads(trades_path.read_text())
    winner = {
        **template,
        "trade_id": "public-toy-run:trade:00000001",
        "side": "long",
        "gross_pnl": 27.0,
        "net_pnl": 26.775,
    }
    loser = {
        **template,
        "trade_id": "public-toy-run:trade:00000002",
        "side": "short",
        "entry_time": "2026-01-01T02:00:00.000000Z",
        "exit_time": "2026-01-01T03:00:00.000000Z",
        "gross_pnl": -9.0,
        "net_pnl": -9.775,
    }
    _rewrite_dataset(artifact_path, "trades", [winner, loser])

    report = REPORT_DEFINITIONS.build(
        "trade-quality",
        ArtifactReader().read(artifact_path),
    )
    metrics = report.metrics

    assert report.definition_version == 1
    assert metrics["trade_count"].value == 2
    assert metrics["win_rate"].value == 50.0
    assert metrics["net_pnl_total"].value == 17.0
    assert metrics["winning_pnl_total"].value == 26.775
    assert metrics["losing_pnl_total"].value == 9.775
    assert metrics["profit_factor"].value == pytest.approx(26.775 / 9.775)
    assert metrics["trade_cost_total"].value == 1.0
    assert metrics["long_trade_count"].value == 1
    assert metrics["short_trade_count"].value == 1
    assert metrics["market_in_time"].value == pytest.approx(66.6666666667)


def test_trade_quality_marks_profit_factor_absent_without_losing_trades(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import REPORT_DEFINITIONS, ArtifactReader, DatasetState

    model = ArtifactReader().read(_copy_v1_artifact(tmp_path))

    metrics = REPORT_DEFINITIONS.build("trade-quality", model).metrics

    assert metrics["profit_factor"].state is DatasetState.UNAVAILABLE
    assert metrics["profit_factor"].reason == "no-losing-trades"
    assert metrics["win_rate"].value == 100.0


def test_trade_quality_carries_absent_trade_dataset_into_every_metric(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import REPORT_DEFINITIONS, ArtifactReader, DatasetState

    artifact_path = _copy_v1_artifact(tmp_path)
    _rewrite_dataset(artifact_path, "trades", [])
    model = ArtifactReader().read(artifact_path)
    absent = replace(model, trades=(), trades_availability=DatasetAvailability(
        DatasetState.UNAVAILABLE, "producer-did-not-create-dataset"
    ))

    metrics = REPORT_DEFINITIONS.build("trade-quality", absent).metrics

    assert metrics
    assert all(metric.state is DatasetState.UNAVAILABLE for metric in metrics.values())
    assert all(
        metric.reason == "producer-did-not-create-dataset" for metric in metrics.values()
    )


@pytest.mark.parametrize(
    ("record", "message"),
    [
        (
            {
                "event_id": "cost-001",
                "timestamp": "2026-01-01T01:00:00.000000Z",
                "component": "bribe",
                "amount": 1,
            },
            "component must be commission, slippage, or funding",
        ),
        (
            {
                "event_id": "cost-001",
                "timestamp": "2026-01-01T01:00:00.000000Z",
                "component": "slippage",
                "amount": -1,
            },
            "slippage amount must be non-negative",
        ),
        (
            {
                "event_id": "cost-001",
                "timestamp": "2026-01-01T01:00:00.000000Z",
                "component": "commission",
            },
            "amount must be a finite number",
        ),
        (
            {
                "event_id": "cost-001",
                "timestamp": "not-a-timestamp",
                "component": "commission",
                "amount": 1,
            },
            "timestamp",
        ),
    ],
)
def test_cost_ledger_reader_fails_closed_on_invalid_records(
    tmp_path: Path,
    record: dict[str, object],
    message: str,
) -> None:
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    artifact_path = _copy_v1_artifact(tmp_path)
    _present_dataset(artifact_path, "costs", [record])

    with pytest.raises(SpecValidationError, match=message):
        ArtifactReader().read(artifact_path)


def test_liquidation_reader_rejects_an_invalid_timestamp(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    artifact_path = _copy_v1_artifact(tmp_path)
    _present_dataset(
        artifact_path,
        "liquidations",
        [{"event_id": "liq-001", "timestamp": "not-a-timestamp"}],
    )

    with pytest.raises(SpecValidationError, match="timestamp"):
        ArtifactReader().read(artifact_path)


def test_liquidation_records_tolerate_absent_optional_attribution(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader, build_generic_summary

    artifact_path = _copy_v1_artifact(tmp_path)
    _present_dataset(
        artifact_path,
        "liquidations",
        [{"event_id": "liq-001", "timestamp": "2026-01-01T02:00:00.000000Z"}],
    )

    model = ArtifactReader().read(artifact_path)

    assert model.liquidations[0].position_id is None
    assert model.liquidations[0].instrument_id is None
    assert build_generic_summary(model).metrics["liquidation_count"].value == 1


def test_present_empty_liquidation_stream_is_a_zero_count(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader, DatasetState, build_generic_summary

    artifact_path = _copy_v1_artifact(tmp_path)
    _present_dataset(artifact_path, "liquidations", [])

    summary = build_generic_summary(ArtifactReader().read(artifact_path))

    assert summary.metrics["liquidation_count"].state is DatasetState.PRESENT
    assert summary.metrics["liquidation_count"].value == 0


def test_market_in_time_clips_trades_to_the_observed_equity_period(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import REPORT_DEFINITIONS, ArtifactReader

    artifact_path = _copy_v1_artifact(tmp_path)
    trades_path = artifact_path / "data" / "trades.jsonl"
    template = json.loads(trades_path.read_text())
    overhanging = {
        **template,
        "entry_time": "2025-12-31T00:00:00.000000Z",
        "exit_time": "2026-01-02T00:00:00.000000Z",
    }
    _rewrite_dataset(artifact_path, "trades", [overhanging])

    metrics = REPORT_DEFINITIONS.build(
        "trade-quality",
        ArtifactReader().read(artifact_path),
    ).metrics

    assert metrics["market_in_time"].value == 100.0


def test_trade_quality_marks_win_rate_absent_without_scored_trades(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import REPORT_DEFINITIONS, ArtifactReader, DatasetState

    artifact_path = _copy_v1_artifact(tmp_path)
    _rewrite_dataset(artifact_path, "trades", [])

    metrics = REPORT_DEFINITIONS.build(
        "trade-quality",
        ArtifactReader().read(artifact_path),
    ).metrics

    assert metrics["trade_count"].value == 0
    assert metrics["win_rate"].state is DatasetState.UNAVAILABLE
    assert metrics["win_rate"].reason == "no-scored-trades"
    assert metrics["market_in_time"].value == 0.0


def test_registry_rejects_a_definition_that_breaks_the_metric_contract(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import (
        ArtifactReader,
        ReportDefinition,
        ReportDefinitionRegistry,
        SpecValidationError,
    )

    model = ArtifactReader().read(_copy_v1_artifact(tmp_path))
    registry = ReportDefinitionRegistry()
    registry.register(ReportDefinition("bad", 1, lambda _model: {"roi": "12%"}))

    with pytest.raises(SpecValidationError, match="must be an exact ReportMetric"):
        registry.build("bad", model)


def test_artifact_reader_rejects_a_manifest_that_is_not_an_object(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    artifact_path = tmp_path / "array-manifest"
    artifact_path.mkdir()
    (artifact_path / "manifest.json").write_text("[]\n", encoding="utf-8")

    with pytest.raises(SpecValidationError, match="run artifact manifest must be an object"):
        ArtifactReader().read(artifact_path)

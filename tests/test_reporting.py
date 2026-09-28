"""Query-time generic reporting from immutable run artifacts."""

from __future__ import annotations

import hashlib
import json
import shutil
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ohlryn.backtest import (
    CanonicalReportModel,
    CostRecord,
    DatasetAvailability,
    DatasetState,
    EquityPoint,
    GenericReport,
    ReportMetric,
    ReportSourceIdentity,
    TradeResult,
)

_EPOCH = datetime(2024, 1, 1, tzinfo=UTC)


def _synthetic_source() -> ReportSourceIdentity:
    return ReportSourceIdentity(
        run_id="synthetic-run",
        artifact_content_fingerprint="a" * 64,
        manifest_fingerprint="b" * 64,
        engine_version="test",
        reporting_currency="USDT",
    )


def _trade(
    identifier: str,
    *,
    gross_pnl: float | None = 0.0,
    net_pnl: float | None = None,
    side: str = "long",
    instrument_id: str | None = "TOY-USDT",
    strategy_id: str | None = "example",
    opened_at: datetime | None = _EPOCH,
    closed_at: datetime | None = None,
    quantity: float | None = 1.0,
    initial_quantity: float | None = None,
    initial_entry_price: float | None = None,
    initial_stop_loss: float | None = None,
) -> TradeResult:
    return TradeResult(
        trade_id=identifier,
        identity_kind="synthetic",
        strategy_id=strategy_id,
        instrument_id=instrument_id,
        side=side,
        opened_at=opened_at,
        closed_at=closed_at if closed_at is not None else opened_at,
        quantity=quantity,
        gross_pnl=gross_pnl,
        net_pnl=gross_pnl if net_pnl is None else net_pnl,
        initial_quantity=quantity if initial_quantity is None else initial_quantity,
        initial_entry_price=initial_entry_price,
        initial_stop_loss=initial_stop_loss,
    )


def _synthetic_model(
    equity: tuple[tuple[datetime, float], ...],
    trades: tuple[TradeResult, ...] = (),
    *,
    costs_availability: DatasetAvailability | None = None,
    costs: tuple[CostRecord, ...] = (),
    equity_points: tuple[EquityPoint, ...] | None = None,
) -> CanonicalReportModel:
    present = DatasetAvailability(DatasetState.PRESENT)
    return CanonicalReportModel(
        source=_synthetic_source(),
        equity=equity_points
        if equity_points is not None
        else tuple(EquityPoint(timestamp=timestamp, equity=value) for timestamp, value in equity),
        trades=trades,
        equity_availability=present,
        trades_availability=present,
        costs_availability=costs_availability
        or DatasetAvailability(DatasetState.UNAVAILABLE, "no-ledger"),
        liquidations_availability=DatasetAvailability(
            DatasetState.UNAVAILABLE,
            "no-liquidation-stream",
        ),
        costs=costs,
    )


def _daily_equity(*values: float) -> tuple[tuple[datetime, float], ...]:
    return tuple((_EPOCH + timedelta(days=offset), value) for offset, value in enumerate(values))


def _marked_equity(
    *marks: tuple[float, float | None, float | None],
) -> tuple[EquityPoint, ...]:
    """One daily mark per entry, as (close, worst intrabar, realized)."""

    return tuple(
        EquityPoint(
            timestamp=_EPOCH + timedelta(days=offset),
            equity=close,
            min_equity=worst,
            realized_equity=realized,
        )
        for offset, (close, worst, realized) in enumerate(marks)
    )


def _metrics(
    model: CanonicalReportModel,
    definition_id: str,
) -> Mapping[str, ReportMetric]:
    from ohlryn.backtest import REPORT_DEFINITIONS

    return REPORT_DEFINITIONS.build(definition_id, model).metrics


def _report_with(
    model: CanonicalReportModel,
    metrics: Mapping[str, ReportMetric],
) -> GenericReport:
    """Wrap hand-built metrics in an envelope, to exercise serialization alone."""

    return GenericReport(
        definition_id="synthetic",
        definition_version=1,
        source=model.source,
        metrics=metrics,
    )


def _copy_v1_artifact(tmp_path: Path) -> Path:
    source = Path(__file__).parents[1] / "examples" / "sample-run" / "expected"
    target = tmp_path / "published-run"
    shutil.copytree(source, target)
    return target


def _rewrite_manifest(artifact_path: Path, mutate) -> None:
    from ohlryn.backtest.artifacts import _compute_artifact_content_fingerprint

    manifest_path = artifact_path / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    mutate(manifest)
    manifest["artifact_content_fingerprint"] = _compute_artifact_content_fingerprint(manifest)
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


def _read_dataset(artifact_path: Path, name: str) -> list[dict[str, object]]:
    if name == "equity":
        from ohlryn.backtest.artifact_equity import decode_equity_parquet

        manifest = json.loads((artifact_path / "manifest.json").read_bytes())
        columns = decode_equity_parquet(
            (artifact_path / "data" / "equity.parquet").read_bytes(),
            row_count=manifest["datasets"]["equity"]["row_count"],
        )
        return [dict(record) for record in columns.records]
    from ohlryn.backtest.artifact_records import decode_records_parquet

    manifest = json.loads((artifact_path / "manifest.json").read_bytes())
    return decode_records_parquet(
        (artifact_path / "data" / f"{name}.parquet").read_bytes(),
        row_count=manifest["datasets"][name]["row_count"],
        label=name,
    )


def _records_payload(name: str, records: list[dict[str, object]]) -> bytes:
    """Encode dataset records the way the writer stores them."""

    from ohlryn.backtest.artifact_records import encode_records_parquet
    from ohlryn.backtest.artifacts import _ORDERING_KEYS

    return encode_records_parquet(records, ordering_key=_ORDERING_KEYS[name])


def _equity_payload(records: list[dict[str, object]]) -> bytes:
    """Encode equity records the way the writer stores them."""

    import numpy as np

    from ohlryn.backtest import ArtifactEquityColumns
    from ohlryn.backtest.artifact_equity import encode_equity_parquet

    def column(key: str):
        if not any(key in record for record in records):
            return None
        return np.array([record[key] for record in records], dtype=np.float64)

    return encode_equity_parquet(
        ArtifactEquityColumns(
            timestamps=np.array(
                [str(record["timestamp"]).removesuffix("Z") for record in records],
                dtype="datetime64[us]",
            ),
            equity=np.array([record["equity"] for record in records], dtype=np.float64),
            min_equity=column("min_equity"),
            realized_equity=column("realized_equity"),
        )
    )


def _rewrite_dataset(
    artifact_path: Path,
    name: str,
    records: list[dict[str, object]],
) -> None:
    if name == "equity":
        payload = _equity_payload(records)
        (artifact_path / "data" / "equity.parquet").write_bytes(payload)

        def update_equity(manifest):
            manifest["datasets"][name]["sha256"] = hashlib.sha256(payload).hexdigest()
            manifest["datasets"][name]["row_count"] = len(records)

        _rewrite_manifest(artifact_path, update_equity)
        return
    payload = _records_payload(name, records)
    (artifact_path / "data" / f"{name}.parquet").write_bytes(payload)

    def update(manifest):
        manifest["datasets"][name]["sha256"] = hashlib.sha256(payload).hexdigest()
        manifest["datasets"][name]["row_count"] = len(records)

    _rewrite_manifest(artifact_path, update)


def _absent_dataset(artifact_path: Path, name: str, reason: str) -> None:
    """Take one dataset out of an artifact the way a producer that had none would.

    The runner publishes every dataset it produces, so an absent one has to be
    written back out here: the file leaves together with its descriptor, because
    the layout check holds the two to each other.
    """

    (artifact_path / "data" / f"{name}.parquet").unlink()
    _rewrite_manifest(
        artifact_path,
        lambda manifest: manifest["datasets"].__setitem__(
            name, {"availability": "unavailable", "reason": reason}
        ),
    )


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
    assert summary.definition_id == "generic-summary"
    assert summary.definition_version == 1
    assert summary.metrics["period_start"].value == "2026-01-01T00:00:00.000000Z"
    assert summary.metrics["period_end"].value == "2026-01-01T03:00:00.000000Z"
    assert summary.metrics["roi"].value == 2.6775
    assert summary.metrics["roi"].unit == "percent"
    assert summary.metrics["mtm_mdd"].value == 0.0
    assert summary.metrics["trade_count"].value == 1
    # The runner publishes both streams it produces, so a raw artifact carries
    # its own cost ledger; a run that liquidated nothing still says so.
    assert summary.metrics["cost_total"].state is DatasetState.PRESENT
    assert summary.metrics["cost_total"].value == 0.225
    assert summary.metrics["liquidation_count"].state is DatasetState.PRESENT
    assert summary.metrics["liquidation_count"].value == 0


def test_generic_summary_serialization_is_deterministic_and_preserves_availability(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import ArtifactReader, build_generic_summary

    model = ArtifactReader().read(_copy_v1_artifact(tmp_path))

    first = build_generic_summary(model).canonical_json_bytes()
    second = build_generic_summary(model).canonical_json_bytes()
    payload = json.loads(first)
    golden = (
        Path(__file__).parents[1] / "examples" / "sample-run" / "expected-generic-summary-v1.json"
    ).read_bytes()

    assert first == second == golden
    assert first.endswith(b"\n")
    assert payload["report_definition"] == {
        "id": "generic-summary",
        "version": 1,
    }
    assert payload["source"] == {
        "run_id": "public-toy-run",
        "artifact_content_fingerprint": model.source.artifact_content_fingerprint,
        "manifest_fingerprint": model.source.manifest_fingerprint,
        "engine_version": "0.0.1a0",
        "reporting_currency": "USDT",
    }
    assert payload["metrics"]["mtm_mdd"] == {
        "state": "present",
        "unit": "percent",
        "value": 0.0,
    }
    assert payload["metrics"]["cost_total"] == {
        "state": "present",
        "unit": "amount",
        "value": 0.225,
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
    equity = _read_dataset(artifact_path, "equity")
    for point, value in zip(equity, (1000, 1200, 900, 1100), strict=True):
        # The intrabar bound has to move with the close mark it bounds; leaving
        # the fixture's own values behind would claim a worst price above the
        # close, which the equity contract refuses.
        point["equity"] = point["min_equity"] = point["realized_equity"] = value
    _rewrite_dataset(artifact_path, "equity", equity)

    summary = build_generic_summary(ArtifactReader().read(artifact_path))

    assert summary.metrics["roi"].value == 10.0
    assert summary.metrics["mtm_mdd"].value == -25.0


def test_an_artifact_written_with_the_old_format_versions_reads_and_verifies(
    tmp_path: Path,
) -> None:
    """A published artifact is immutable, so the versions it was written with stay.

    The committed sample predates the versions being dropped: its manifest
    carries ``schema_version`` and every present dataset ``record_schema_version``.
    Its content fingerprint was computed over those keys, and it still verifies
    because the reader recomputes it over the stored manifest as written.
    """

    from ohlryn.backtest import ArtifactReader

    artifact_path = _copy_v1_artifact(tmp_path)
    manifest = json.loads((artifact_path / "manifest.json").read_bytes())
    assert manifest["schema_version"] == 1
    assert all(
        descriptor["record_schema_version"] == 1
        for descriptor in manifest["datasets"].values()
        if descriptor["availability"] == "present"
    )

    model = ArtifactReader().read(artifact_path)

    assert model.source.artifact_content_fingerprint == manifest["artifact_content_fingerprint"]
    assert [trade.trade_id for trade in model.trades]


def test_the_old_format_versions_are_ignored_whatever_their_value(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader

    baseline = ArtifactReader().read(_copy_v1_artifact(tmp_path / "baseline"))

    def renumber(manifest) -> None:
        manifest["schema_version"] = 2
        for descriptor in manifest["datasets"].values():
            if "record_schema_version" in descriptor:
                descriptor["record_schema_version"] = "anything"

    renumbered = _copy_v1_artifact(tmp_path / "renumbered")
    _rewrite_manifest(renumbered, renumber)

    def strip(manifest) -> None:
        del manifest["schema_version"]
        for descriptor in manifest["datasets"].values():
            descriptor.pop("record_schema_version", None)

    stripped = _copy_v1_artifact(tmp_path / "stripped")
    _rewrite_manifest(stripped, strip)

    for path in (renumbered, stripped):
        model = ArtifactReader().read(path)
        assert model.trades == baseline.trades
        assert model.equity_columns().equity.tolist() == (baseline.equity_columns().equity.tolist())


def test_the_old_version_field_is_still_covered_by_the_content_fingerprint(
    tmp_path: Path,
) -> None:
    """Ignoring its value must not mean an old manifest can be edited unnoticed."""

    from ohlryn.backtest import ArtifactReader, SpecValidationError

    artifact_path = _copy_v1_artifact(tmp_path)
    manifest_path = artifact_path / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest["schema_version"] = 2
    manifest_path.write_bytes(
        (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode()
    )

    with pytest.raises(SpecValidationError, match="content fingerprint does not match"):
        ArtifactReader().read(artifact_path)


def test_an_unknown_root_key_is_still_refused(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    artifact_path = _copy_v1_artifact(tmp_path)
    _rewrite_manifest(artifact_path, lambda m: m.__setitem__("format_version", 1))

    with pytest.raises(SpecValidationError, match="complete and closed"):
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
    payload = _records_payload(
        "trades",
        [
            {
                "trade_id": "public-toy-run:trade:00000001",
                "oversized_integer": int(oversized_integer),
            }
        ],
    )
    (artifact_path / "data" / "trades.parquet").write_bytes(payload)

    def update(manifest):
        manifest["datasets"]["trades"]["sha256"] = hashlib.sha256(payload).hexdigest()
        manifest["datasets"]["trades"]["row_count"] = 1

    _rewrite_manifest(artifact_path, update)

    with pytest.raises(SpecValidationError, match="digits"):
        ArtifactReader().read(artifact_path)


def test_artifact_reader_rejects_raw_dataset_hash_corruption(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    artifact_path = _copy_v1_artifact(tmp_path)
    trades_path = artifact_path / "data" / "trades.parquet"
    payload = bytearray(trades_path.read_bytes())
    payload[len(payload) // 2] ^= 0xFF
    trades_path.write_bytes(bytes(payload))

    with pytest.raises(SpecValidationError, match="SHA-256 mismatch"):
        ArtifactReader().read(artifact_path)


@pytest.mark.parametrize(
    ("name", "path"), [("trades", "trades.parquet"), ("equity", "equity.parquet")]
)
def test_artifact_reader_requires_core_datasets_to_be_present(
    tmp_path: Path,
    name: str,
    path: str,
) -> None:
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    artifact_path = _copy_v1_artifact(tmp_path)
    (artifact_path / "data" / path).unlink()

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
        manifest_path.read_bytes().replace(b'"row_count":1', b'"row_count":' + (b"1" * 5000))
    )

    with pytest.raises(SpecValidationError, match="strict JSON"):
        ArtifactReader().read(artifact_path)


def _present_dataset(
    artifact_path: Path,
    name: str,
    records: list[dict[str, object]],
) -> None:
    """Promote a non-present v1 dataset to a present, indexed one."""

    payload = _records_payload(name, records)
    (artifact_path / "data" / f"{name}.parquet").write_bytes(payload)

    def update(manifest):
        manifest["datasets"][name] = {
            "availability": "present",
            "path": f"data/{name}.parquet",
            "media_type": "application/vnd.apache.parquet",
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
    (artifact_path / "data" / "liquidations.parquet").unlink()
    _rewrite_manifest(
        artifact_path,
        lambda manifest: manifest["datasets"].__setitem__(
            "liquidations",
            {"availability": "not_applicable", "reason": "cash-account"},
        ),
    )
    _absent_dataset(artifact_path, "costs", "v1-cost-ledger-unavailable")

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
    (template,) = _read_dataset(artifact_path, "trades")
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
    absent = replace(
        model,
        trades=(),
        trades_availability=DatasetAvailability(
            DatasetState.UNAVAILABLE, "producer-did-not-create-dataset"
        ),
    )

    metrics = REPORT_DEFINITIONS.build("trade-quality", absent).metrics

    assert metrics
    assert all(metric.state is DatasetState.UNAVAILABLE for metric in metrics.values())
    assert all(metric.reason == "producer-did-not-create-dataset" for metric in metrics.values())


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
    (template,) = _read_dataset(artifact_path, "trades")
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


def test_metric_envelope_carries_a_structured_value_deterministically() -> None:
    from ohlryn.backtest import DatasetState, ReportMetric

    metric = ReportMetric(
        DatasetState.PRESENT,
        value={"b": {"trade_count": 2}, "a": {"trade_count": 1}},
        unit="count",
    )
    report = _synthetic_model(_daily_equity(1000.0, 1000.0))

    first = _report_with(report, {"grouped": metric}).canonical_json_bytes()
    second = _report_with(report, {"grouped": metric}).canonical_json_bytes()
    payload = json.loads(first)

    assert first == second
    assert list(payload["metrics"]["grouped"]["value"]) == ["a", "b"]
    assert payload["metrics"]["grouped"]["value"]["a"] == {"trade_count": 1}


def test_metric_envelope_detaches_a_structured_value_from_its_caller() -> None:
    from ohlryn.backtest import DatasetState, ReportMetric

    mutable = {"BTC": {"trade_count": 1}}
    metric = ReportMetric(DatasetState.PRESENT, value=mutable)

    mutable["BTC"]["trade_count"] = 999
    mutable["ETH"] = {"trade_count": 5}

    assert metric.value == {"BTC": {"trade_count": 1}}
    with pytest.raises(TypeError):
        metric.value["BTC"] = {"trade_count": 0}


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ({"pnl": float("inf")}, "must be finite"),
        ({"pnl": float("nan")}, "must be finite"),
        ({1: 2}, "keys must be exact strings"),
        ({"nested": object()}, "must be strict JSON"),
    ],
)
def test_metric_envelope_rejects_a_structured_value_it_cannot_serialize(
    value: dict,
    message: str,
) -> None:
    from ohlryn.backtest import DatasetState, ReportMetric, SpecValidationError

    with pytest.raises(SpecValidationError, match=message):
        ReportMetric(DatasetState.PRESENT, value=value)


def test_metric_envelope_rejects_a_cyclic_structured_value() -> None:
    from ohlryn.backtest import DatasetState, ReportMetric, SpecValidationError

    cyclic: dict[str, object] = {}
    cyclic["self"] = cyclic

    with pytest.raises(SpecValidationError, match="cyclic"):
        ReportMetric(DatasetState.PRESENT, value=cyclic)


def test_growth_profile_annualizes_the_observed_equity_path() -> None:
    model = _synthetic_model(((_EPOCH, 1000.0), (_EPOCH + timedelta(days=365, hours=12), 1200.0)))

    metrics = _metrics(model, "growth-profile")

    years = (365 + 12 / 24) / 365.25
    assert metrics["cagr"].unit == "percent"
    assert metrics["cagr"].value == pytest.approx((1.2 ** (1 / years) - 1) * 100)


def test_growth_profile_reports_a_wiped_out_account_as_a_total_loss() -> None:
    model = _synthetic_model(_daily_equity(1000.0, 400.0, 0.0, 0.0))

    metrics = _metrics(model, "growth-profile")

    assert metrics["cagr"].value == -100.0
    # Equity that stayed at zero did not move, so the flat tail is 0%, not
    # an undefined ratio.
    assert [item["return"] for item in metrics["monthly_returns"].value] == [-100.0]


def test_growth_profile_declines_an_equity_path_that_leaves_zero() -> None:
    model = _synthetic_model(_daily_equity(1000.0, 0.0, 500.0))

    metrics = _metrics(model, "growth-profile")

    assert all(metric.state is DatasetState.UNAVAILABLE for metric in metrics.values())
    assert all(metric.reason == "equity-recovers-from-zero" for metric in metrics.values())


def test_growth_profile_declines_growth_it_cannot_represent() -> None:
    model = _synthetic_model(
        ((_EPOCH, 100.0), (_EPOCH + timedelta(hours=1), 200.0)),
    )

    metrics = _metrics(model, "growth-profile")

    assert metrics["cagr"].state is DatasetState.UNAVAILABLE
    assert metrics["cagr"].reason == "growth-exceeds-representable-range"
    assert metrics["max_underwater_days"].value == 0.0


def test_growth_profile_declines_a_non_positive_opening_mark() -> None:
    model = _synthetic_model(_daily_equity(0.0, 100.0))

    metrics = _metrics(model, "growth-profile")

    assert all(metric.state is DatasetState.UNAVAILABLE for metric in metrics.values())
    assert all(metric.reason == "non-positive-first-equity" for metric in metrics.values())


def test_growth_profile_fills_months_with_no_observation() -> None:
    model = _synthetic_model(
        (
            (datetime(2024, 1, 15, tzinfo=UTC), 100.0),
            (datetime(2024, 4, 20, tzinfo=UTC), 110.0),
        )
    )

    monthly = _metrics(model, "growth-profile")["monthly_returns"].value

    assert [item["period"] for item in monthly] == [
        "2024-01",
        "2024-02",
        "2024-03",
        "2024-04",
    ]
    assert [item["return"] for item in monthly] == [0.0, 0.0, 0.0, 10.0]


def test_growth_profile_compounds_years_from_the_months_it_reports() -> None:
    model = _synthetic_model(
        (
            (datetime(2023, 12, 31, tzinfo=UTC), 100.0),
            (datetime(2024, 1, 31, tzinfo=UTC), 110.0),
            (datetime(2024, 12, 31, tzinfo=UTC), 121.0),
        )
    )

    metrics = _metrics(model, "growth-profile")
    yearly = {item["period"]: item["return"] for item in metrics["yearly_returns"].value}

    # Growth from the December mark to the January mark is attributed to
    # January, so the opening year reports no growth and 2024 compounds both
    # ten-percent months rather than measuring 121/100 across the boundary.
    assert yearly["2023"] == 0.0
    assert yearly["2024"] == pytest.approx(21.0)


def test_growth_profile_counts_a_recovery_that_never_came() -> None:
    model = _synthetic_model(_daily_equity(100.0, 90.0, 95.0))

    metrics = _metrics(model, "growth-profile")

    assert metrics["max_underwater_days"].value == 2.0
    assert metrics["max_underwater_days"].unit == "days"


def test_growth_profile_treats_a_near_exact_recovery_as_a_new_peak() -> None:
    recovered = _synthetic_model(_daily_equity(100.0, 90.0, 100.0 * (1 - 5e-10), 90.0))

    metrics = _metrics(recovered, "growth-profile")

    # Without the peak tolerance the accumulated shortfall would report one
    # unbroken three-day stretch instead of two one-day ones.
    assert metrics["max_underwater_days"].value == 1.0


def test_gross_trade_quality_scores_trades_against_their_entry_capital() -> None:
    model = _synthetic_model(
        _daily_equity(1000.0, 2000.0),
        (
            _trade("t1", gross_pnl=100.0, opened_at=_EPOCH),
            _trade("t2", gross_pnl=-200.0, opened_at=_EPOCH + timedelta(days=1)),
        ),
    )

    metrics = _metrics(model, "gross-trade-quality")

    assert metrics["entry_scored_trade_count"].value == 2
    assert metrics["win_rate"].value == 50.0
    assert metrics["avg_trade_return"].value == pytest.approx(0.0)


def test_gross_trade_quality_uses_the_last_mark_before_an_off_grid_entry() -> None:
    model = _synthetic_model(
        _daily_equity(1000.0, 2000.0),
        (_trade("t1", gross_pnl=100.0, opened_at=_EPOCH + timedelta(hours=12)),),
    )

    metrics = _metrics(model, "gross-trade-quality")

    assert metrics["avg_trade_return"].value == pytest.approx(10.0)


def test_gross_trade_quality_scores_a_trade_that_predates_the_marks() -> None:
    model = _synthetic_model(
        _daily_equity(1000.0, 2000.0),
        (_trade("t1", gross_pnl=100.0, opened_at=_EPOCH - timedelta(days=5)),),
    )

    metrics = _metrics(model, "gross-trade-quality")

    assert metrics["entry_scored_trade_count"].value == 1
    assert metrics["avg_trade_return"].value == pytest.approx(10.0)


def test_gross_trade_quality_drops_a_trade_opened_against_no_capital() -> None:
    model = _synthetic_model(
        _daily_equity(1000.0, 0.0),
        (_trade("t1", gross_pnl=50.0, opened_at=_EPOCH + timedelta(days=1)),),
    )

    metrics = _metrics(model, "gross-trade-quality")

    assert metrics["entry_scored_trade_count"].value == 0
    assert metrics["win_rate"].state is DatasetState.UNAVAILABLE
    assert metrics["win_rate"].reason == "no-trade-scored-against-entry-equity"


def test_gross_and_net_trade_quality_disagree_on_a_fee_flipped_trade() -> None:
    model = _synthetic_model(
        _daily_equity(1000.0, 1000.0),
        (_trade("t1", gross_pnl=1.0, net_pnl=-0.5),),
    )

    assert _metrics(model, "gross-trade-quality")["win_rate"].value == 100.0
    assert _metrics(model, "trade-quality")["win_rate"].value == 0.0


def test_gross_attribution_breaks_results_down_by_instrument() -> None:
    model = _synthetic_model(
        _daily_equity(1000.0, 1000.0),
        (
            _trade("t1", gross_pnl=30.0, instrument_id="BTC-USDT", side="long"),
            _trade("t2", gross_pnl=-10.0, instrument_id="BTC-USDT", side="short"),
            _trade("t3", gross_pnl=5.0, instrument_id="ETH-USDT", side="long"),
        ),
    )

    stats = _metrics(model, "gross-attribution")["instrument_stats"].value

    assert list(stats) == ["BTC-USDT", "ETH-USDT"]
    assert stats["BTC-USDT"] == {
        "trade_count": 2,
        "win_rate": 50.0,
        "gross_pnl_total": 20.0,
        "winning_pnl_total": 30.0,
        "losing_pnl_total": 10.0,
        "profit_factor": 3.0,
        "long_trade_count": 1,
        "short_trade_count": 1,
        "long_pnl_total": 30.0,
        "short_pnl_total": -10.0,
    }
    # A group with no losing trade has no profit factor, and a structured value
    # has no state to say so with.
    assert stats["ETH-USDT"]["profit_factor"] is None


def test_gross_attribution_declines_a_breakdown_with_nothing_to_break_down() -> None:
    model = _synthetic_model(
        _daily_equity(1000.0, 1000.0),
        (
            _trade("t1", gross_pnl=1.0, instrument_id="BTC-USDT", strategy_id="one"),
            _trade("t2", gross_pnl=2.0, instrument_id="BTC-USDT", strategy_id=None),
        ),
    )

    metrics = _metrics(model, "gross-attribution")

    assert metrics["instrument_stats"].state is DatasetState.UNAVAILABLE
    assert metrics["instrument_stats"].reason == "fewer-than-two-instruments"
    assert metrics["strategy_stats"].reason == "fewer-than-two-strategies"


def test_statistical_validation_bootstraps_a_reproducible_interval() -> None:
    trades = tuple(
        _trade(
            f"t{index}",
            gross_pnl=(10.0 if index % 3 else -6.0),
            closed_at=_EPOCH + timedelta(days=index),
        )
        for index in range(1, 20)
    )
    model = _synthetic_model(
        ((_EPOCH, 1000.0), (_EPOCH + timedelta(days=400), 1100.0)),
        trades,
    )

    first = _metrics(model, "statistical-validation")["cagr_ci"]
    second = _metrics(model, "statistical-validation")["cagr_ci"]

    assert first.value == second.value
    assert first.unit == "percent"
    # Pinned literally, because the seed, the resample count, the confidence
    # level, the gross basis, the close ordering, and the whole-day span are all
    # part of version 1. Any of them drifting moves these three numbers, and
    # nothing else in this repo would notice.
    assert first.value == {
        "ci_lower": 2.6367892349,
        "ci_upper": 14.6835220171,
        "point_estimate": 8.5494662071,
    }


def _two_trade_interval_model(span: timedelta) -> object:
    """One winner closing last and one loser closing first, over a given span."""

    winner = _trade(
        "winner",
        gross_pnl=500.0,
        opened_at=_EPOCH,
        closed_at=_EPOCH + timedelta(days=300),
    )
    loser = _trade(
        "loser",
        gross_pnl=-200.0,
        opened_at=_EPOCH + timedelta(days=10),
        closed_at=_EPOCH + timedelta(days=20),
    )
    return _synthetic_model(((_EPOCH, 1000.0), (_EPOCH + span, 1300.0)), (winner, loser))


def test_statistical_validation_scores_trades_in_closing_order() -> None:
    model = _two_trade_interval_model(timedelta(days=400))

    interval = _metrics(model, "statistical-validation")["cagr_ci"].value

    # The winner opens first but closes last, so ordering by open would size the
    # loser against untouched capital and widen the interval. The point estimate
    # cannot tell the two apart — a product does not care about order — so only
    # the resampled bounds pin this.
    assert interval == {
        "ci_lower": -33.4699134014,
        "ci_upper": 142.7006605883,
        "point_estimate": 27.070437028,
    }


def test_statistical_validation_annualizes_over_whole_days_only() -> None:
    exact = _metrics(_two_trade_interval_model(timedelta(days=30)), "statistical-validation")
    with_remainder = _metrics(
        _two_trade_interval_model(timedelta(days=30, hours=23)),
        "statistical-validation",
    )

    # Twenty-three extra hours do not lengthen the window. Annualizing over the
    # fractional span instead would report roughly 2111% rather than 2339%.
    assert exact["cagr_ci"].value == with_remainder["cagr_ci"].value
    assert exact["cagr_ci"].value["point_estimate"] == 2339.2724702104


def test_statistical_validation_resumes_scoring_after_capital_recovers() -> None:
    trades = (
        _trade("wipeout", gross_pnl=-1500.0, closed_at=_EPOCH + timedelta(days=1)),
        _trade("recovery", gross_pnl=2000.0, closed_at=_EPOCH + timedelta(days=2)),
        _trade("after", gross_pnl=100.0, closed_at=_EPOCH + timedelta(days=3)),
    )
    model = _synthetic_model(
        ((_EPOCH, 1000.0), (_EPOCH + timedelta(days=400), 600.0)),
        trades,
    )

    interval = _metrics(model, "statistical-validation")["cagr_ci"].value

    # Capital goes to -500 after the first trade, so the second is unscored, but
    # the accumulation continues and the third trade faces 1500. Two returns
    # survive: -1.5 and 0.0666…, whose product is negative, so every resample
    # that draws the loser compounds to a total loss.
    assert interval["point_estimate"] == -100.0
    assert interval["ci_lower"] == -100.0


def test_statistical_validation_declines_a_window_under_one_day() -> None:
    model = _synthetic_model(
        ((_EPOCH, 1000.0), (_EPOCH + timedelta(hours=3), 1100.0)),
        (_trade("t1", gross_pnl=10.0),),
    )

    metric = _metrics(model, "statistical-validation")["cagr_ci"]

    assert metric.state is DatasetState.UNAVAILABLE
    assert metric.reason == "observation-window-spans-no-whole-day"


def test_statistical_validation_declines_a_run_with_no_scored_trades() -> None:
    model = _synthetic_model(((_EPOCH, 1000.0), (_EPOCH + timedelta(days=30), 1100.0)))

    metric = _metrics(model, "statistical-validation")["cagr_ci"]

    assert metric.state is DatasetState.UNAVAILABLE
    assert metric.reason == "no-trade-scored-against-running-capital"


def test_cost_breakdown_splits_the_ledger_by_component(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader

    artifact_path = _copy_v1_artifact(tmp_path)
    _present_dataset(
        artifact_path,
        "costs",
        [
            {
                "event_id": "cost-001",
                "timestamp": "2026-01-01T01:00:00.000000Z",
                "component": "commission",
                "amount": 0.5,
            },
            {
                "event_id": "cost-002",
                "timestamp": "2026-01-01T02:00:00.000000Z",
                "component": "funding",
                "amount": -0.25,
            },
        ],
    )

    metrics = _metrics(ArtifactReader().read(artifact_path), "cost-breakdown")

    assert metrics["commission_cost_total"].value == 0.5
    assert metrics["funding_cost_total"].value == -0.25
    assert metrics["slippage_cost_total"].value == 0.0


def test_cost_breakdown_carries_an_absent_ledger_into_every_component() -> None:
    model = _synthetic_model(
        _daily_equity(1000.0, 1000.0),
        costs_availability=DatasetAvailability(
            DatasetState.NOT_APPLICABLE,
            "cash-account",
        ),
    )

    metrics = _metrics(model, "cost-breakdown")

    assert metrics
    assert all(metric.state is DatasetState.NOT_APPLICABLE for metric in metrics.values())
    assert all(metric.reason == "cash-account" for metric in metrics.values())


def test_reader_projects_the_optional_equity_observations(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader

    artifact_path = _copy_v1_artifact(tmp_path)
    equity = _read_dataset(artifact_path, "equity")
    for record in equity:
        record["min_equity"] = record["equity"] - 5
        record["realized_equity"] = record["equity"] - 1
    _rewrite_dataset(artifact_path, "equity", equity)

    model = ArtifactReader().read(artifact_path)

    assert [point.min_equity for point in model.equity] == [
        record["min_equity"] for record in equity
    ]
    assert [point.realized_equity for point in model.equity] == [
        record["realized_equity"] for record in equity
    ]


def test_reader_reads_an_artifact_written_before_the_optional_observations(
    tmp_path: Path,
) -> None:
    """An artifact already on disk stays readable; the missing marks read as absent."""

    from ohlryn.backtest import ArtifactReader

    artifact_path = _copy_v1_artifact(tmp_path)
    _rewrite_dataset(
        artifact_path,
        "equity",
        [
            {"timestamp": record["timestamp"], "equity": record["equity"]}
            for record in _read_dataset(artifact_path, "equity")
        ],
    )
    _rewrite_dataset(
        artifact_path,
        "trades",
        [
            {
                key: value
                for key, value in record.items()
                if not key.startswith("initial_") and key != "entry_execution_price"
            }
            for record in _read_dataset(artifact_path, "trades")
        ],
    )

    model = ArtifactReader().read(artifact_path)

    assert all(point.min_equity is None for point in model.equity)
    assert all(point.realized_equity is None for point in model.equity)
    assert all(trade.initial_stop_loss is None for trade in model.trades)
    assert all(trade.initial_quantity is None for trade in model.trades)
    assert all(trade.initial_entry_price is None for trade in model.trades)
    assert all(trade.entry_execution_price is None for trade in model.trades)
    assert _metrics(model, "drawdown-profile")["intrabar_mdd"].reason == (
        "intrabar-equity-not-recorded"
    )


def test_the_committed_artifact_reaches_the_new_definitions(tmp_path: Path) -> None:
    """End to end on the committed fixture: a real run of this repo wrote these bytes.

    Pins what the definitions report over it today, including the two readings
    that are honest but currently degenerate on it: the intrabar decline equals
    the mark-to-market one because the observation loop marks at closes only,
    and the risk-adjusted result declines because the example run is three hours
    long and annualizing that would multiply its edge by nearly three thousand.
    """

    from ohlryn.backtest import ArtifactReader

    model = ArtifactReader().read(_copy_v1_artifact(tmp_path))
    drawdown = _metrics(model, "drawdown-profile")

    # Banked capital dipped by the entry commission while the position was open,
    # which the marked path never shows because the mark was already in profit.
    assert drawdown["realized_mdd"].value == -0.0099
    assert drawdown["intrabar_mdd"].value == _metrics(model, "generic-summary")["mtm_mdd"].value
    assert (
        _metrics(model, "gross-r-multiple")["annualized_r_multiple"].reason
        == "observation-window-spans-no-whole-day"
    )


def test_reader_projects_the_trade_risk_fields(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader

    artifact_path = _copy_v1_artifact(tmp_path)
    trades = _read_dataset(artifact_path, "trades")
    for record in trades:
        record["initial_stop_loss"] = 9.5
    _rewrite_dataset(artifact_path, "trades", trades)

    model = ArtifactReader().read(artifact_path)

    assert [trade.initial_stop_loss for trade in model.trades] == [9.5]
    assert [trade.initial_quantity for trade in model.trades] == [
        record["initial_quantity"] for record in trades
    ]
    assert [trade.initial_entry_price for trade in model.trades] == [
        record["initial_entry_price"] for record in trades
    ]
    assert [trade.entry_execution_price for trade in model.trades] == [
        record["entry_execution_price"] for record in trades
    ]


def test_drawdown_profile_measures_the_dip_the_close_marks_never_showed() -> None:
    """The reading intrabar bounds exist for: a wick a close-only path hides."""

    model = _synthetic_model(
        (),
        equity_points=_marked_equity(
            (1000.0, 1000.0, 1000.0),
            (1000.0, 800.0, 1000.0),
            (1100.0, 1100.0, 1100.0),
        ),
    )

    metrics = _metrics(model, "drawdown-profile")

    assert metrics["intrabar_mdd"].value == -20.0
    assert metrics["intrabar_mdd"].unit == "percent"
    # The close-marked path never declined at all, which is exactly why the
    # intrabar reading is worth persisting.
    assert _metrics(model, "generic-summary")["mtm_mdd"].value == 0.0


def test_drawdown_profile_peaks_the_intrabar_reading_on_the_close_marks() -> None:
    """A high the account only passed through does not set a running peak."""

    model = _synthetic_model(
        (),
        equity_points=_marked_equity(
            (1000.0, 1000.0, 1000.0),
            (1200.0, 1100.0, 1200.0),
            (900.0, 900.0, 900.0),
        ),
    )

    metrics = _metrics(model, "drawdown-profile")

    # The account closed at 1200, so that is the high it fell from: 900/1200.
    # Running the peak over the intrabar lows instead would put it at 1100 and
    # report a shallower -18.18%, understating a decline that did happen.
    assert metrics["intrabar_mdd"].value == -25.0


def test_drawdown_profile_measures_realized_capital_against_its_own_peak() -> None:
    model = _synthetic_model(
        (),
        equity_points=_marked_equity(
            (1000.0, 1000.0, 1000.0),
            # A losing open position drags the marked account down while the
            # banked capital has not moved.
            (700.0, 700.0, 1000.0),
            (1200.0, 1200.0, 1200.0),
            (1100.0, 1100.0, 1080.0),
        ),
    )

    metrics = _metrics(model, "drawdown-profile")

    assert metrics["realized_mdd"].value == -10.0
    assert _metrics(model, "generic-summary")["mtm_mdd"].value == -30.0


def test_drawdown_profile_declines_only_the_observation_it_is_missing() -> None:
    model = _synthetic_model(
        (),
        equity_points=_marked_equity(
            (1000.0, 900.0, None),
            (1100.0, 1050.0, None),
        ),
    )

    metrics = _metrics(model, "drawdown-profile")

    assert metrics["intrabar_mdd"].state is DatasetState.PRESENT
    assert metrics["realized_mdd"].state is DatasetState.UNAVAILABLE
    assert metrics["realized_mdd"].reason == "realized-equity-not-recorded"


def test_drawdown_profile_declines_a_partly_marked_series() -> None:
    """One missing observation declines the metric rather than splicing bases."""

    model = _synthetic_model(
        (),
        equity_points=_marked_equity(
            (1000.0, 900.0, 1000.0),
            (1100.0, None, 1100.0),
        ),
    )

    metrics = _metrics(model, "drawdown-profile")

    assert metrics["intrabar_mdd"].reason == "intrabar-equity-not-recorded"
    assert metrics["realized_mdd"].state is DatasetState.PRESENT


def test_drawdown_profile_declines_a_non_positive_opening_level() -> None:
    model = _synthetic_model(
        (),
        equity_points=_marked_equity((0.0, 0.0, 0.0), (100.0, 100.0, 100.0)),
    )

    metrics = _metrics(model, "drawdown-profile")

    assert metrics["intrabar_mdd"].reason == "non-positive-first-equity"
    assert metrics["realized_mdd"].reason == "non-positive-first-realized-equity"


def test_drawdown_profile_carries_an_absent_equity_dataset() -> None:
    model = replace(
        _synthetic_model(_daily_equity(1000.0, 1100.0)),
        equity_availability=DatasetAvailability(
            DatasetState.UNAVAILABLE,
            "producer-wrote-no-dataset",
        ),
    )

    metrics = _metrics(model, "drawdown-profile")

    assert metrics
    assert all(metric.reason == "producer-wrote-no-dataset" for metric in metrics.values())


def test_gross_r_multiple_scores_trades_against_their_declared_risk() -> None:
    model = _synthetic_model(
        _daily_equity(*([1000.0] * 10 + [1100.0])),
        (
            # Risk 2 x |100 - 95| = 10, made 20 -> +2R.
            _trade(
                "t1",
                gross_pnl=20.0,
                quantity=2.0,
                initial_entry_price=100.0,
                initial_stop_loss=95.0,
            ),
            # Risk 1 x |55 - 50| = 5, lost exactly its stop distance -> -1R.
            _trade(
                "t2",
                gross_pnl=-5.0,
                quantity=1.0,
                initial_entry_price=50.0,
                initial_stop_loss=55.0,
                opened_at=_EPOCH + timedelta(days=1),
            ),
        ),
    )

    metrics = _metrics(model, "gross-r-multiple")

    assert metrics["scored_trade_count"].value == 2
    # Mean 0.5R over 2 trades in 10 days, annualized at 365 days: 0.5 x 73.
    assert metrics["annualized_r_multiple"].value == pytest.approx(36.5)
    assert metrics["annualized_r_multiple"].unit == "r_multiple_per_year"


def test_gross_r_multiple_ignores_what_the_position_grew_into() -> None:
    """Risk is priced at entry, so the round trip's own size cannot move it."""

    def model_with(quantity: float) -> CanonicalReportModel:
        return _synthetic_model(
            _daily_equity(*([1000.0] * 10 + [1100.0])),
            (
                _trade(
                    "t1",
                    gross_pnl=20.0,
                    # A position that scaled in ends larger, and one that partly
                    # closed ends smaller, than it opened.
                    quantity=quantity,
                    initial_quantity=2.0,
                    initial_entry_price=100.0,
                    initial_stop_loss=95.0,
                ),
            ),
        )

    scaled_in = _metrics(model_with(20.0), "gross-r-multiple")
    partly_closed = _metrics(model_with(0.5), "gross-r-multiple")

    # Risk 2 x |100 - 95| = 10, made 20 -> +2R, once in 10 days.
    assert scaled_in["annualized_r_multiple"].value == pytest.approx(2.0 * 36.5)
    assert partly_closed["annualized_r_multiple"].value == scaled_in["annualized_r_multiple"].value


def test_gross_r_multiple_scores_a_declared_stop_it_cannot_price_at_zero() -> None:
    """A stated risk with no size behind it is unknown, not another trade's risk."""

    model = _synthetic_model(
        _daily_equity(*([1000.0] * 10 + [1100.0])),
        (
            _trade(
                "t1",
                gross_pnl=20.0,
                initial_quantity=2.0,
                initial_entry_price=100.0,
                initial_stop_loss=95.0,
            ),
            _trade(
                "t2",
                gross_pnl=90.0,
                initial_quantity=None,
                initial_entry_price=None,
                initial_stop_loss=95.0,
                opened_at=_EPOCH + timedelta(days=1),
            ),
        ),
    )

    metrics = _metrics(model, "gross-r-multiple")

    # t1 scores +2R, t2 scores 0R: mean 1R over 2 trades in 10 days. Borrowing
    # t1's risk for t2 would have credited it with +9R instead.
    assert metrics["annualized_r_multiple"].value == pytest.approx(1.0 * 73.0)


def test_gross_r_multiple_scores_a_stopless_trade_against_the_typical_risk() -> None:
    model = _synthetic_model(
        _daily_equity(*([1000.0] * 10 + [1100.0])),
        (
            _trade(
                "t1",
                gross_pnl=20.0,
                quantity=2.0,
                initial_entry_price=100.0,
                initial_stop_loss=95.0,
            ),
            _trade(
                "t2",
                gross_pnl=-5.0,
                quantity=1.0,
                initial_entry_price=50.0,
                initial_stop_loss=55.0,
                opened_at=_EPOCH + timedelta(days=1),
            ),
            # No stop of its own: scored against the mean declared risk, 7.5.
            _trade("t3", gross_pnl=15.0, opened_at=_EPOCH + timedelta(days=2)),
        ),
    )

    metrics = _metrics(model, "gross-r-multiple")

    # (2 - 1 + 2) / 3 = 1R per trade, 3 trades in 10 days -> 109.5 per year.
    assert metrics["annualized_r_multiple"].value == pytest.approx(109.5)


def test_gross_r_multiple_falls_back_to_the_loss_the_run_averaged() -> None:
    """With no stop anywhere, the only unit of risk left is the realized one."""

    model = _synthetic_model(
        _daily_equity(*([1000.0] * 10 + [1050.0])),
        (
            _trade("t1", gross_pnl=100.0),
            _trade("t2", gross_pnl=-50.0, opened_at=_EPOCH + timedelta(days=1)),
        ),
    )

    metrics = _metrics(model, "gross-r-multiple")

    # Returns against the capital before each trade: 100/1000 and -50/1100.
    # The average loss is 50/1100, so the winner scores 2.2R and the loser -1R.
    assert metrics["annualized_r_multiple"].value == pytest.approx(0.6 * 73)


def test_gross_r_multiple_scores_a_run_that_never_lost_at_zero() -> None:
    model = _synthetic_model(
        _daily_equity(*([1000.0] * 10 + [1100.0])),
        (_trade("t1", gross_pnl=100.0),),
    )

    metrics = _metrics(model, "gross-r-multiple")

    # No losing trade means no realized unit of risk. Reporting an enormous R
    # instead would read as edge where there is only a missing denominator.
    assert metrics["annualized_r_multiple"].value == 0.0


def test_gross_r_multiple_declines_a_run_whose_capital_reaches_zero() -> None:
    model = _synthetic_model(
        _daily_equity(*([1000.0] * 10 + [0.0])),
        (
            _trade("t1", gross_pnl=-1000.0),
            _trade("t2", gross_pnl=5.0, opened_at=_EPOCH + timedelta(days=1)),
        ),
    )

    metrics = _metrics(model, "gross-r-multiple")

    assert metrics["annualized_r_multiple"].reason == "running-capital-reaches-zero"


def test_gross_r_multiple_declines_a_window_under_one_day() -> None:
    model = _synthetic_model(
        ((_EPOCH, 1000.0), (_EPOCH + timedelta(hours=6), 1100.0)),
        (
            _trade(
                "t1",
                gross_pnl=100.0,
                quantity=1.0,
                initial_entry_price=100.0,
                initial_stop_loss=90.0,
            ),
        ),
    )

    metrics = _metrics(model, "gross-r-multiple")

    assert metrics["scored_trade_count"].value == 1
    assert metrics["annualized_r_multiple"].reason == "observation-window-spans-no-whole-day"


def test_gross_r_multiple_declines_a_run_with_no_scored_trade() -> None:
    model = _synthetic_model(_daily_equity(*([1000.0] * 10 + [1100.0])))

    metrics = _metrics(model, "gross-r-multiple")

    assert metrics["scored_trade_count"].value == 0
    assert metrics["annualized_r_multiple"].reason == "no-scored-trades"


def test_gross_r_multiple_publishes_the_distribution_it_annualizes() -> None:
    model = _synthetic_model(
        _daily_equity(*([1000.0] * 10 + [1100.0])),
        (
            # Risk 2 x |100 - 95| = 10, made 20 -> +2R.
            _trade(
                "t1",
                gross_pnl=20.0,
                quantity=2.0,
                initial_entry_price=100.0,
                initial_stop_loss=95.0,
            ),
            # Risk 1 x |55 - 50| = 5, lost its stop distance -> -1R.
            _trade(
                "t2",
                gross_pnl=-5.0,
                quantity=1.0,
                initial_entry_price=50.0,
                initial_stop_loss=55.0,
                opened_at=_EPOCH + timedelta(days=1),
            ),
        ),
    )

    metrics = _metrics(model, "gross-r-multiple")

    # The annualized figure is a mean times a frequency, and both were already
    # computed to reach it. Publishing them turns one number into a
    # distribution a caller can read the spread of.
    assert metrics["mean_r_multiple"].value == pytest.approx(0.5)
    assert metrics["annual_trade_frequency"].value == pytest.approx(2 / 10 * 365)
    assert metrics["trade_r_multiples"].value == (
        {"trade_id": "t1", "r_multiple": 2.0},
        {"trade_id": "t2", "r_multiple": -1.0},
    )
    # Sample standard deviation of {2, -1}: the spread of the two around 0.5 is
    # 1.5 each, and dividing by one degree of freedom leaves 1.5 x sqrt(2).
    assert metrics["r_multiple_std_dev"].value == pytest.approx(1.5 * 2**0.5)
    assert metrics["r_multiple_signal_to_noise"].value == pytest.approx(0.5 / (1.5 * 2**0.5))


def test_gross_r_multiple_needs_two_trades_to_report_a_spread() -> None:
    model = _synthetic_model(
        _daily_equity(*([1000.0] * 10 + [1100.0])),
        (
            _trade(
                "only",
                gross_pnl=20.0,
                quantity=2.0,
                initial_entry_price=100.0,
                initial_stop_loss=95.0,
            ),
        ),
    )

    metrics = _metrics(model, "gross-r-multiple")

    # One observation has no spread around its own mean. The mean itself is
    # still a fact about the run, so only the two metrics that need a second
    # trade decline.
    assert metrics["mean_r_multiple"].value == pytest.approx(2.0)
    assert metrics["r_multiple_std_dev"].reason == "fewer-than-two-scored-trades"
    assert metrics["r_multiple_signal_to_noise"].reason == "fewer-than-two-scored-trades"


def test_gross_r_multiple_declines_a_ratio_over_an_unvarying_distribution() -> None:
    model = _synthetic_model(
        _daily_equity(*([1000.0] * 10 + [1100.0])),
        tuple(
            _trade(
                f"t{index}",
                gross_pnl=20.0,
                quantity=2.0,
                initial_entry_price=100.0,
                initial_stop_loss=95.0,
                opened_at=_EPOCH + timedelta(days=index),
            )
            for index in range(3)
        ),
    )

    metrics = _metrics(model, "gross-r-multiple")

    # Every trade scored the same R, so the spread is zero and the ratio has no
    # denominator. Reporting it as zero would say the run had no signal, which
    # is the opposite of what an unvarying distribution shows.
    assert metrics["r_multiple_std_dev"].value == 0.0
    assert metrics["r_multiple_signal_to_noise"].reason == "r-multiples-do-not-vary"


def test_gross_r_multiple_reports_a_distribution_over_a_window_under_one_day() -> None:
    model = _synthetic_model(
        ((_EPOCH, 1000.0), (_EPOCH + timedelta(hours=6), 1100.0)),
        (
            _trade(
                "t1",
                gross_pnl=100.0,
                quantity=1.0,
                initial_entry_price=100.0,
                initial_stop_loss=90.0,
            ),
        ),
    )

    metrics = _metrics(model, "gross-r-multiple")

    # Only annualizing needs a whole day. The R the trade scored does not, and
    # declining it alongside would hide a result the caller could have had.
    assert metrics["mean_r_multiple"].value == pytest.approx(10.0)
    assert metrics["annual_trade_frequency"].reason == "observation-window-spans-no-whole-day"
    assert metrics["annualized_r_multiple"].reason == "observation-window-spans-no-whole-day"


def test_gross_r_multiple_declines_the_whole_distribution_without_a_unit_of_risk() -> None:
    model = _synthetic_model(
        _daily_equity(*([1000.0] * 10 + [0.0])),
        (
            _trade("t1", gross_pnl=-1000.0),
            _trade("t2", gross_pnl=5.0, opened_at=_EPOCH + timedelta(days=1)),
        ),
    )

    metrics = _metrics(model, "gross-r-multiple")

    for name in (
        "mean_r_multiple",
        "r_multiple_std_dev",
        "r_multiple_signal_to_noise",
        "trade_r_multiples",
        "annualized_r_multiple",
    ):
        assert metrics[name].reason == "running-capital-reaches-zero"
    # The frequency is a property of the window and the count, so it survives.
    assert metrics["annual_trade_frequency"].value == pytest.approx(2 / 10 * 365)


def test_gross_r_multiple_scores_before_costs() -> None:
    """The `gross-` in the ID: commission does not move the risk-adjusted result."""

    def model_with(net_pnl: float) -> CanonicalReportModel:
        return _synthetic_model(
            _daily_equity(*([1000.0] * 10 + [1100.0])),
            (
                _trade(
                    "t1",
                    gross_pnl=10.0,
                    net_pnl=net_pnl,
                    quantity=1.0,
                    initial_entry_price=100.0,
                    initial_stop_loss=90.0,
                ),
            ),
        )

    costed = _metrics(model_with(-1.0), "gross-r-multiple")
    free = _metrics(model_with(10.0), "gross-r-multiple")

    assert costed["annualized_r_multiple"].value == free["annualized_r_multiple"].value
    assert costed["annualized_r_multiple"].value == pytest.approx(1.0 * 36.5)


def test_gross_r_multiple_scores_a_zero_risk_trade_at_zero() -> None:
    """A stop sitting on the entry risked nothing, so it earned no R."""

    model = _synthetic_model(
        _daily_equity(*([1000.0] * 10 + [1100.0])),
        (
            _trade(
                "t1",
                gross_pnl=50.0,
                quantity=1.0,
                initial_entry_price=100.0,
                initial_stop_loss=100.0,
            ),
        ),
    )

    metrics = _metrics(model, "gross-r-multiple")

    assert metrics["annualized_r_multiple"].value == 0.0


# Which declared dataset availabilities each definition consults, and whether an
# absent one takes down the whole metric set or only the metrics that read it. A
# definition must decline for its own inputs and stay quiet about a dataset it
# never touches — a report that goes silent over an unrelated missing stream
# hides results the caller could have had.
#
# `generic-summary` never consults the trade or equity availability, only the
# ledger and liquidation ones. The v1 layout requires trades and equity to be
# present, so it projects those records directly. The consequence is that a
# hand-built model declaring an absent trade dataset still reports
# `trade_count = 0`, which reads as "traded nothing" rather than "unknown".
# That predates this slice and its output is pinned by the golden file, so it
# is recorded here rather than changed.
_DECLINES_EVERY_METRIC = "all"
_DECLINES_THE_METRICS_THAT_READ_IT = "some"
_DEFINITION_INPUTS = {
    "generic-summary": {
        "costs_availability": _DECLINES_THE_METRICS_THAT_READ_IT,
        "trades_availability": _DECLINES_THE_METRICS_THAT_READ_IT,
    },
    "trade-quality": {"trades_availability": _DECLINES_EVERY_METRIC},
    "growth-profile": {"equity_availability": _DECLINES_EVERY_METRIC},
    "gross-trade-quality": {
        "trades_availability": _DECLINES_EVERY_METRIC,
        "equity_availability": _DECLINES_EVERY_METRIC,
    },
    "gross-attribution": {"trades_availability": _DECLINES_EVERY_METRIC},
    "statistical-validation": {
        "trades_availability": _DECLINES_EVERY_METRIC,
        "equity_availability": _DECLINES_EVERY_METRIC,
    },
    "cost-breakdown": {"costs_availability": _DECLINES_EVERY_METRIC},
    "drawdown-profile": {"equity_availability": _DECLINES_EVERY_METRIC},
    "gross-r-multiple": {
        "trades_availability": _DECLINES_EVERY_METRIC,
        "equity_availability": _DECLINES_EVERY_METRIC,
    },
}
_AVAILABILITY_FIELDS = (
    "trades_availability",
    "equity_availability",
    "costs_availability",
)


@pytest.mark.parametrize(
    ("definition_id", "field"),
    [
        (definition_id, field)
        for definition_id in _DEFINITION_INPUTS
        for field in _AVAILABILITY_FIELDS
    ],
)
def test_each_definition_declines_exactly_the_datasets_it_reads(
    definition_id: str,
    field: str,
) -> None:
    base = _synthetic_model(
        _daily_equity(1000.0, 1100.0),
        (_trade("t1", gross_pnl=10.0),),
        costs_availability=DatasetAvailability(DatasetState.PRESENT),
    )
    absent = DatasetAvailability(DatasetState.UNAVAILABLE, "producer-wrote-no-dataset")

    metrics = _metrics(replace(base, **{field: absent}), definition_id)
    declined = [
        metric for metric in metrics.values() if metric.reason == "producer-wrote-no-dataset"
    ]

    # Guard against a vacuous `all()`: a definition that returned nothing would
    # otherwise satisfy every assertion below.
    assert metrics
    reach = _DEFINITION_INPUTS[definition_id].get(field)
    if reach == _DECLINES_EVERY_METRIC:
        assert len(declined) == len(metrics)
        assert all(metric.state is DatasetState.UNAVAILABLE for metric in declined)
    elif reach == _DECLINES_THE_METRICS_THAT_READ_IT:
        assert 0 < len(declined) < len(metrics)
    else:
        assert not declined


def test_growth_profile_declines_a_compound_it_cannot_represent() -> None:
    # Both marks are representable, but the growth between them is not: the
    # month's factor is 1e600. The definition's stated policy is to say why a
    # value is missing rather than serialize an infinity, and the envelope
    # rejects one anyway.
    model = _synthetic_model(((_EPOCH, 1e-300), (_EPOCH + timedelta(days=1), 1e300)))

    metrics = _metrics(model, "growth-profile")

    assert all(metric.state is DatasetState.UNAVAILABLE for metric in metrics.values())
    assert all(metric.reason == "growth-exceeds-representable-range" for metric in metrics.values())


def _sequenced_model(*pnls: float) -> CanonicalReportModel:
    """Trades opening one day apart, so the running capital walk has an order."""

    return _synthetic_model(
        _daily_equity(*([1000.0] * (len(pnls) + 2))),
        tuple(
            _trade(f"t{index}", gross_pnl=pnl, opened_at=_EPOCH + timedelta(days=index))
            for index, pnl in enumerate(pnls)
        ),
    )


def test_running_capital_quality_scores_against_the_capital_that_sized_each_trade() -> None:
    metrics = _metrics(_sequenced_model(100.0, -110.0), "gross-running-capital-quality")

    # The first trade faces 1000 and returns 10%. The second faces 1100 -- the
    # capital the first one built -- and returns -10%. Scoring both against the
    # opening 1000 would report -11% for the second.
    assert metrics["avg_winning_return"].value == pytest.approx(10.0)
    assert metrics["avg_losing_return"].value == pytest.approx(10.0)
    assert metrics["avg_trade_return"].value == pytest.approx(0.0)
    assert metrics["win_rate"].value == pytest.approx(50.0)
    assert metrics["reward_to_risk_ratio"].value == pytest.approx(1.0)
    assert metrics["profit_factor"].value == pytest.approx(1.0)


def test_running_capital_quality_walks_trades_in_the_order_they_opened() -> None:
    """The bootstrap walks the same capital in closing order; this one does not."""

    early_winner = _trade(
        "winner", gross_pnl=500.0, opened_at=_EPOCH, closed_at=_EPOCH + timedelta(days=300)
    )
    later_loser = _trade(
        "loser",
        gross_pnl=-100.0,
        opened_at=_EPOCH + timedelta(days=10),
        closed_at=_EPOCH + timedelta(days=20),
    )
    model = _synthetic_model(_daily_equity(*([1000.0] * 400)), (early_winner, later_loser))

    metrics = _metrics(model, "gross-running-capital-quality")

    # Opening order puts the winner first, so the loser faces 1500 and returns
    # -6.66%. Closing order would put the loser first, against 1000, at -10%.
    assert metrics["avg_losing_return"].value == pytest.approx(100 / 15)


def test_running_capital_quality_counts_the_longest_run_of_non_winners() -> None:
    metrics = _metrics(
        _sequenced_model(100.0, -10.0, -10.0, -10.0, 50.0, -10.0),
        "gross-running-capital-quality",
    )

    assert metrics["max_consecutive_losses"].value == 3
    assert metrics["max_consecutive_losses"].unit == "count"


def test_running_capital_quality_declines_ratios_without_a_losing_trade() -> None:
    metrics = _metrics(_sequenced_model(100.0, 50.0), "gross-running-capital-quality")

    # A run that never lost has no denominator for either ratio. Both are
    # narrowed by the consumer, not answered with a zero here.
    assert metrics["profit_factor"].reason == "no-losing-trades"
    assert metrics["reward_to_risk_ratio"].reason == "no-losing-trades"
    assert metrics["avg_losing_return"].reason == "no-losing-trades"
    assert metrics["win_rate"].value == pytest.approx(100.0)
    assert metrics["max_consecutive_losses"].value == 0


def test_running_capital_quality_declines_averages_without_a_winning_trade() -> None:
    metrics = _metrics(_sequenced_model(-100.0, -50.0), "gross-running-capital-quality")

    assert metrics["avg_winning_return"].reason == "no-winning-trades"
    assert metrics["reward_to_risk_ratio"].reason == "no-winning-trades"
    assert metrics["profit_factor"].value == 0.0
    assert metrics["win_rate"].value == 0.0


def test_running_capital_quality_declines_a_run_whose_capital_reaches_zero() -> None:
    metrics = _metrics(_sequenced_model(-1000.0, 25.0), "gross-running-capital-quality")

    # The second trade faces exactly nothing, so its return is not a number.
    # Every metric here is built from those returns.
    for name in (
        "win_rate",
        "avg_trade_return",
        "avg_winning_return",
        "avg_losing_return",
        "reward_to_risk_ratio",
        "profit_factor",
        "max_consecutive_losses",
    ):
        assert metrics[name].reason == "running-capital-reaches-zero"


def test_running_capital_quality_declines_a_run_with_no_scored_trade() -> None:
    metrics = _metrics(_sequenced_model(), "gross-running-capital-quality")

    assert metrics["win_rate"].reason == "no-scored-trades"


def test_running_capital_quality_orders_simultaneous_entries_by_identity() -> None:
    """Two trades opening at the same instant still face a defined capital."""

    def model_with(order: tuple[str, ...]) -> CanonicalReportModel:
        by_id = {
            "a": _trade("a", gross_pnl=100.0, opened_at=_EPOCH),
            "b": _trade("b", gross_pnl=-100.0, opened_at=_EPOCH),
        }
        return _synthetic_model(
            _daily_equity(1000.0, 1000.0, 1000.0), tuple(by_id[key] for key in order)
        )

    forward = _metrics(model_with(("a", "b")), "gross-running-capital-quality")
    reversed_ = _metrics(model_with(("b", "a")), "gross-running-capital-quality")

    # Whichever order the projection happened to hand them over, "a" is walked
    # first, so it faces 1000 and "b" faces 1100. A consumer that sorts on the
    # timestamp alone leaves this to its sort's stability and can report either.
    assert forward["avg_winning_return"].value == pytest.approx(10.0)
    assert forward["avg_losing_return"].value == pytest.approx(100 / 11)
    assert forward["avg_trade_return"].value == reversed_["avg_trade_return"].value


def _two_year_equity() -> tuple[EquityPoint, ...]:
    """Daily closes straddling a year boundary, marked three ways."""

    marks = (
        # 2024: rises to 1200, falls to 900.
        (_EPOCH, 1000.0, 1000.0, 1000.0),
        (_EPOCH + timedelta(days=1), 1200.0, 1150.0, 1100.0),
        (_EPOCH + timedelta(days=2), 900.0, 800.0, 1050.0),
        # 2025: opens lower, recovers.
        (datetime(2025, 1, 1, tzinfo=UTC), 950.0, 940.0, 1000.0),
        (datetime(2025, 1, 2, tzinfo=UTC), 1100.0, 1090.0, 1150.0),
    )
    return tuple(
        EquityPoint(timestamp=stamp, equity=close, min_equity=worst, realized_equity=realized)
        for stamp, close, worst, realized in marks
    )


def test_annual_drawdown_profile_measures_each_year_on_its_own_marks() -> None:
    model = _synthetic_model((), equity_points=_two_year_equity())

    metrics = _metrics(model, "annual-drawdown-profile")

    # 2024 compounds +20% then -25%, so the close-marked path peaks at 1.2 and
    # ends at 0.9 -- a 25% decline. 2025 opens with the carried-in change from
    # the last 2024 close (+5.55%) and only rises after, so it never declines.
    assert metrics["annual_mtm_drawdown"].value == (
        {"period": "2024", "drawdown": -25.0},
        {"period": "2025", "drawdown": 0.0},
    )
    # The worst intrabar mark is measured against the year's own running peak of
    # closes: 800 against 1200 in 2024, and 940 against 950 in 2025.
    assert metrics["annual_intrabar_drawdown"].value == (
        {"period": "2024", "drawdown": round((800 / 1200 - 1) * 100, 10)},
        {"period": "2025", "drawdown": round((940 / 950 - 1) * 100, 10)},
    )
    # Banked capital peaked at 1100 inside 2024 and ended the year at 1050.
    assert metrics["annual_realized_drawdown"].value[0] == {
        "period": "2024",
        "drawdown": round((1050 / 1100 - 1) * 100, 10),
    }


def test_annual_drawdown_profile_declines_a_mark_its_producer_never_wrote() -> None:
    model = _synthetic_model(
        (),
        equity_points=tuple(
            EquityPoint(timestamp=point.timestamp, equity=point.equity)
            for point in _two_year_equity()
        ),
    )

    metrics = _metrics(model, "annual-drawdown-profile")

    assert metrics["annual_mtm_drawdown"].state is DatasetState.PRESENT
    assert metrics["annual_intrabar_drawdown"].reason == "intrabar-equity-not-recorded"
    assert metrics["annual_realized_drawdown"].reason == "realized-equity-not-recorded"


def test_annual_drawdown_profile_says_nothing_of_a_year_that_opens_at_nothing() -> None:
    model = _synthetic_model(
        (),
        equity_points=(
            EquityPoint(timestamp=_EPOCH, equity=1000.0),
            EquityPoint(timestamp=_EPOCH + timedelta(days=1), equity=500.0),
            EquityPoint(timestamp=datetime(2025, 1, 1, tzinfo=UTC), equity=0.0),
            EquityPoint(timestamp=datetime(2025, 1, 2, tzinfo=UTC), equity=0.0),
        ),
    )

    metrics = _metrics(model, "annual-drawdown-profile")

    # 2025 opens by losing everything, so its compounded path starts at zero and
    # never has a peak to fall from. Availability stays per metric, so the year
    # that cannot be answered is a null inside the series rather than a state of
    # its own -- and reporting it as `0` would say the year lost nothing.
    assert metrics["annual_mtm_drawdown"].value == (
        {"period": "2024", "drawdown": -50.0},
        {"period": "2025", "drawdown": None},
    )


def test_gross_annual_attribution_groups_trades_by_the_year_they_opened() -> None:
    trades = (
        _trade(
            "a",
            gross_pnl=10.0,
            side="long",
            opened_at=_EPOCH,
            closed_at=datetime(2025, 6, 1, tzinfo=UTC),
        ),
        _trade("b", gross_pnl=-5.0, side="long", opened_at=_EPOCH + timedelta(days=1)),
        _trade("c", gross_pnl=20.0, side="short", opened_at=datetime(2025, 2, 1, tzinfo=UTC)),
    )
    model = _synthetic_model((), trades, equity_points=_two_year_equity())

    stats = _metrics(model, "gross-annual-attribution")["annual_stats"].value

    # The first trade closed in 2025 but opened in 2024, and it is counted where
    # the risk was taken.
    assert stats["2024"] == {
        "trade_count": 2,
        "long_trade_count": 2,
        "short_trade_count": 0,
        "win_rate": 50.0,
        "long_win_rate": 50.0,
        "short_win_rate": None,
    }
    assert stats["2025"]["short_trade_count"] == 1
    assert stats["2025"]["short_win_rate"] == 100.0
    # A year with no short trade has no short win rate, which is a null inside
    # the group rather than a zero that would read as "every short lost".
    assert stats["2024"]["short_win_rate"] is None


def test_gross_annual_attribution_declines_without_a_scored_trade() -> None:
    model = _synthetic_model((), (), equity_points=_two_year_equity())

    metric = _metrics(model, "gross-annual-attribution")["annual_stats"]

    assert metric.state is DatasetState.UNAVAILABLE
    assert metric.reason == "no-scored-trades"


def test_gross_r_multiple_keys_each_score_to_its_own_trade_on_either_basis() -> None:
    """The fallback basis walks in opening order; the published pairing must not."""

    model = _synthetic_model(
        _daily_equity(*([1000.0] * 10 + [1200.0])),
        (
            # Handed over late-first, and with no stop anywhere, so the average
            # loss basis reorders internally.
            _trade("late", gross_pnl=-100.0, opened_at=_EPOCH + timedelta(days=5)),
            _trade("early", gross_pnl=300.0, opened_at=_EPOCH),
        ),
    )

    scores = {
        entry["trade_id"]: entry["r_multiple"]
        for entry in _metrics(model, "gross-r-multiple")["trade_r_multiples"].value
    }

    # "early" made money and "late" lost it. Pairing positionally against the
    # walk's own order would publish the winner's R under the loser's id.
    assert scores["early"] > 0
    assert scores["late"] < 0


def test_gross_r_multiple_prefers_the_window_when_both_terms_are_missing() -> None:
    model = _synthetic_model(
        ((_EPOCH, 1000.0), (_EPOCH + timedelta(hours=6), 0.0)),
        (
            _trade("t1", gross_pnl=-1000.0),
            _trade("t2", gross_pnl=5.0, opened_at=_EPOCH + timedelta(hours=1)),
        ),
    )

    metrics = _metrics(model, "gross-r-multiple")

    # The run spans less than a day *and* walks its capital to zero. The window
    # is the reason this metric gave before the distribution existed, and a
    # consumer branching on the other one renders a different number.
    assert metrics["annualized_r_multiple"].reason == "observation-window-spans-no-whole-day"
    assert metrics["mean_r_multiple"].reason == "running-capital-reaches-zero"


def test_annual_drawdown_profile_declines_a_year_measured_from_below_zero() -> None:
    model = _synthetic_model(
        (),
        equity_points=(
            EquityPoint(timestamp=_EPOCH, equity=100.0, realized_equity=-100.0),
            EquityPoint(timestamp=_EPOCH + timedelta(days=1), equity=100.0, realized_equity=-200.0),
        ),
    )

    metrics = _metrics(model, "annual-drawdown-profile")

    # Banked capital fell from -100 to -200. Dividing by a negative base flips
    # the sign, so the fall would register as a gain and the year would report
    # no decline at all -- a zero that reads as "lost nothing". The whole-run
    # `drawdown-profile` declines this same input rather than answering it.
    assert metrics["annual_realized_drawdown"].value == ({"period": "2024", "drawdown": None},)


def test_running_capital_quality_states_a_zero_factor_for_a_run_that_did_neither() -> None:
    metrics = _metrics(_sequenced_model(0.0, 0.0), "gross-running-capital-quality")

    # Nothing won and nothing lost. Unlike the run that only won, this ratio is
    # nothing over nothing, and zero is what that arithmetic says.
    assert metrics["profit_factor"].value == 0.0
    assert metrics["win_rate"].value == 0.0


def test_running_capital_quality_does_not_let_a_flat_trade_break_a_streak() -> None:
    metrics = _metrics(_sequenced_model(-10.0, 0.0, -10.0, 100.0), "gross-running-capital-quality")

    # The flat trade did not win, so it belongs to the run of non-winners it
    # sits in rather than splitting it into two runs of one.
    assert metrics["max_consecutive_losses"].value == 3


def test_running_capital_quality_declines_without_an_equity_dataset() -> None:
    model = _synthetic_model(_daily_equity(1000.0, 1100.0), (_trade("t1", gross_pnl=10.0),))
    without_equity = replace(
        model,
        equity=(),
        equity_availability=DatasetAvailability(DatasetState.UNAVAILABLE, "no-equity-stream"),
    )

    metric = _metrics(without_equity, "gross-running-capital-quality")["win_rate"]

    # The walk starts from the first equity mark, so an absent stream has to be
    # declined rather than indexed into.
    assert metric.state is DatasetState.UNAVAILABLE
    assert metric.reason == "no-equity-stream"


def test_gross_annual_attribution_counts_a_breakeven_trade_as_no_win() -> None:
    trades = (
        _trade("flat", gross_pnl=0.0, opened_at=_EPOCH),
        _trade("winner", gross_pnl=10.0, opened_at=_EPOCH + timedelta(days=1)),
    )
    model = _synthetic_model((), trades, equity_points=_two_year_equity())

    stats = _metrics(model, "gross-annual-attribution")["annual_stats"].value

    # A trade that returned exactly nothing did not win.
    assert stats["2024"]["win_rate"] == 50.0


def test_gross_annual_attribution_orders_years_however_the_trades_arrive() -> None:
    trades = (
        _trade("later", gross_pnl=10.0, opened_at=datetime(2025, 3, 1, tzinfo=UTC)),
        _trade("earlier", gross_pnl=10.0, opened_at=_EPOCH),
    )
    model = _synthetic_model((), trades, equity_points=_two_year_equity())

    stats = _metrics(model, "gross-annual-attribution")["annual_stats"].value

    # The grouping is wire-visible, so it cannot depend on the order the
    # projection happened to hand the trades over.
    assert list(stats) == ["2024", "2025"]


def test_running_capital_quality_counts_a_streak_that_reversal_would_shorten() -> None:
    metrics = _metrics(
        _sequenced_model(-10.0, -10.0, 100.0, -10.0), "gross-running-capital-quality"
    )

    # Two losses, a win, one more loss. Walked backwards the longest run would
    # be one, so this pins that the returns keep the order the capital was
    # walked in rather than whichever order they were collected.
    assert metrics["max_consecutive_losses"].value == 2


def test_gross_r_multiple_selects_losers_by_result_not_by_return() -> None:
    # No stop anywhere, so the run is scored against the loss it averaged. The
    # first trade takes capital negative, so the second one's loss divides by a
    # negative base and comes out as a positive return.
    metrics = _metrics(_sequenced_model(-1500.0, -100.0, 50.0), "gross-r-multiple")

    scores = {
        entry["trade_id"]: entry["r_multiple"] for entry in metrics["trade_r_multiples"].value
    }

    # Returns are -1.5, +0.2 and -0.083. Averaging the two trades that lost
    # money gives a unit of 0.65; averaging the two with negative returns would
    # give 0.7917 and score the first trade at -1.89R instead.
    assert scores["t0"] == pytest.approx(-1.5 / 0.65)
    assert scores["t1"] == pytest.approx(0.2 / 0.65)


def test_annual_drawdown_profile_measures_a_year_after_a_negative_one() -> None:
    model = _synthetic_model(
        (),
        equity_points=(
            EquityPoint(timestamp=_EPOCH, equity=100.0, realized_equity=-100.0),
            EquityPoint(timestamp=_EPOCH + timedelta(days=1), equity=100.0, realized_equity=-200.0),
            EquityPoint(
                timestamp=datetime(2025, 1, 1, tzinfo=UTC), equity=100.0, realized_equity=100.0
            ),
            EquityPoint(
                timestamp=datetime(2025, 1, 2, tzinfo=UTC), equity=100.0, realized_equity=50.0
            ),
        ),
    )

    metrics = _metrics(model, "annual-drawdown-profile")

    # 2024 compounded off its own negative base and is lost. 2025 only carried
    # one in, and dropping the carry rebases the year on its own path, which is
    # measurable. Declining 2025 too would lose an answer the run actually has.
    assert metrics["annual_realized_drawdown"].value == (
        {"period": "2024", "drawdown": None},
        {"period": "2025", "drawdown": -50.0},
    )


def test_annual_drawdown_profile_says_nothing_of_a_year_never_above_zero() -> None:
    model = _synthetic_model(
        (),
        equity_points=(
            EquityPoint(timestamp=_EPOCH, equity=0.0, min_equity=-5.0),
            EquityPoint(timestamp=_EPOCH + timedelta(days=1), equity=0.0, min_equity=-10.0),
        ),
    )

    metrics = _metrics(model, "annual-drawdown-profile")

    # The closes never rose above zero, so there is no peak the intrabar marks
    # could be measured against.
    assert metrics["annual_intrabar_drawdown"].value == ({"period": "2024", "drawdown": None},)


def test_gross_annual_attribution_carries_no_unit() -> None:
    model = _synthetic_model(
        (),
        (_trade("t1", gross_pnl=10.0),),
        equity_points=_two_year_equity(),
    )

    # The entries mix counts and percentages, so labelling the group with one of
    # them would be wrong for the other -- as in `gross-attribution`.
    assert _metrics(model, "gross-annual-attribution")["annual_stats"].unit is None


def test_the_reader_still_reads_an_artifact_written_before_orders_existed(
    tmp_path: Path,
) -> None:
    from ohlryn.backtest import ArtifactReader

    artifact_path = _copy_v1_artifact(tmp_path)
    manifest = json.loads((artifact_path / "manifest.json").read_bytes())
    assert "orders" not in manifest["datasets"]

    model = ArtifactReader().read(artifact_path)

    # A published artifact is immutable, so one written before this stream was
    # indexed has to keep reading. Its silence is not an empty order stream.
    assert model.orders_availability.state is DatasetState.UNAVAILABLE
    assert model.orders_availability.reason == "dataset-not-indexed"
    assert model.orders == ()


def test_the_reader_refuses_a_dataset_it_does_not_know(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    artifact_path = _copy_v1_artifact(tmp_path)

    def add_unknown(manifest: dict) -> None:
        manifest["datasets"]["speculation"] = {
            "availability": "unavailable",
            "reason": "invented",
        }

    _rewrite_manifest(artifact_path, add_unknown)

    # A misspelled or invented dataset name must not read as a stream nobody
    # wrote, for the reason the equity record keys are closed.
    with pytest.raises(SpecValidationError, match="datasets must be known"):
        ArtifactReader().read(artifact_path)


def test_the_reader_accepts_a_run_artifact_with_a_build_attestation(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader

    artifact_path = _copy_v1_artifact(tmp_path)
    _rewrite_manifest(
        artifact_path,
        lambda manifest: manifest.__setitem__(
            "build_attestation",
            {"capsule_digest": "c" * 64, "git_ref": "a" * 40, "wheel_sha256": "d" * 64},
        ),
    )

    # Reading it at all is the assertion: an artifact holding this new optional
    # key must not be refused as incomplete or unclosed.
    ArtifactReader().read(artifact_path)


def test_the_reader_refuses_a_build_attestation_missing_a_field(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader, SpecValidationError

    artifact_path = _copy_v1_artifact(tmp_path)
    _rewrite_manifest(
        artifact_path,
        lambda manifest: manifest.__setitem__(
            "build_attestation", {"capsule_digest": "c" * 64, "git_ref": "a" * 40}
        ),
    )

    with pytest.raises(SpecValidationError, match="capsule_digest, git_ref"):
        ArtifactReader().read(artifact_path)


def test_the_reader_projects_the_order_stream(tmp_path: Path) -> None:
    from ohlryn.backtest import ArtifactReader

    artifact_path = _copy_v1_artifact(tmp_path)
    _present_dataset(
        artifact_path,
        "orders",
        [
            {
                "event_id": "order-001",
                "trade_id": "toy-run:trade:00000000",
                "timestamp": "2026-01-01T01:00:00.000000Z",
                "effect": "open",
                "requested_price": 100.0,
                "fill_price": 100.5,
                "quantity": 2.0,
                "realized_pnl": 0.0,
            },
            {
                "event_id": "order-002",
                "trade_id": "toy-run:trade:00000000",
                "timestamp": "2026-01-01T02:00:00.000000Z",
                "effect": "close",
                "requested_price": 110.0,
                "fill_price": 109.5,
                "quantity": 2.0,
                "realized_pnl": 18.0,
            },
        ],
    )

    model = ArtifactReader().read(artifact_path)

    assert model.orders_availability.state is DatasetState.PRESENT
    assert len(model.orders) == 2
    assert model.orders[1].effect == "close"
    assert model.orders[1].realized_pnl == 18.0
    # The fill is what the position was actually valued at; the request is what
    # was asked for, and the two differ by whatever the run charged in slippage.
    assert model.orders[0].requested_price == 100.0
    assert model.orders[0].fill_price == 100.5


def test_an_unstated_dataset_is_unavailable_rather_than_empty() -> None:
    """A producer that said nothing and one that produced nothing differ.

    Every metric set here distinguishes the two, so a projection that flattened
    them would turn "this run charged no costs" into "nobody looked".
    """

    from ohlryn.backtest.reporting import ReportSourceIdentity, build_report_model

    model = build_report_model(
        ReportSourceIdentity.unpublished("projected", reporting_currency="USDT"),
        trades=[],
        equity=[{"timestamp": "2026-01-01T00:00:00Z", "equity": 1000.0}],
        costs=[],
    )

    assert model.trades_availability.state is DatasetState.PRESENT
    assert model.costs_availability.state is DatasetState.PRESENT
    assert model.liquidations_availability.state is DatasetState.UNAVAILABLE
    assert model.orders_availability.state is DatasetState.UNAVAILABLE
    assert model.liquidations == ()

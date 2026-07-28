"""Typed query-time reporting over immutable run artifacts."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any

from ohlryn.backtest.accounting import CostComponent
from ohlryn.backtest.artifacts import (
    ArtifactDataset,
    ArtifactDatasetState,
    RunManifest,
    _compute_artifact_content_fingerprint,
    _freeze_record_sequence,
    _freeze_root_mapping,
    _thaw_json,
    _validate_dataset_records,
)
from ohlryn.backtest.spec import SpecValidationError

GENERIC_REPORT_SCHEMA_VERSION = 1
GENERIC_SUMMARY_DEFINITION_ID = "generic-summary"
GENERIC_SUMMARY_DEFINITION_VERSION = 1
_DATASET_NAMES = ("trades", "equity", "costs", "liquidations")
_COST_COMPONENTS = frozenset(component.value for component in CostComponent)
_V1_MANIFEST_KEYS = {
    "artifact_content_fingerprint",
    "build_version",
    "created_at",
    "data_fingerprints",
    "engine_version",
    "funding_fingerprints",
    "run_id",
    "schema_version",
    "seed",
    "spec",
    "spec_fingerprint",
    "strategy_fingerprints",
    "datasets",
}


class DatasetState(StrEnum):
    """Availability of one canonical dataset or projected metric."""

    PRESENT = "present"
    NOT_APPLICABLE = "not_applicable"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class DatasetAvailability:
    """Explicitly distinguish an empty dataset from one that was never produced."""

    state: DatasetState
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class ReportSourceIdentity:
    """Artifact identity and report-relevant run context."""

    artifact_schema_version: int
    run_id: str
    artifact_content_fingerprint: str
    manifest_fingerprint: str
    engine_version: str
    build_version: str
    reporting_currency: str


@dataclass(frozen=True, slots=True)
class EquityPoint:
    """One ordered mark-to-market equity observation."""

    timestamp: datetime
    equity: int | float


@dataclass(frozen=True, slots=True)
class TradeResult:
    """Typed v1-compatible trade projection with a stable query identity."""

    trade_id: str
    identity_kind: str
    strategy_id: str | None
    instrument_id: str | None
    side: str | None
    opened_at: datetime | None
    closed_at: datetime | None
    quantity: int | float | None
    gross_pnl: int | float | None
    net_pnl: int | float | None


@dataclass(frozen=True, slots=True)
class CostRecord:
    """One canonical cost application projected from the artifact cost ledger."""

    event_id: str
    timestamp: datetime
    component: str
    amount: int | float


@dataclass(frozen=True, slots=True)
class LiquidationRecord:
    """One canonical forced close projected from the artifact liquidation stream."""

    event_id: str
    timestamp: datetime
    position_id: str | None
    instrument_id: str | None


@dataclass(frozen=True, slots=True)
class CanonicalReportModel:
    """Immutable typed view constructed from canonical artifact inputs."""

    source: ReportSourceIdentity
    equity: tuple[EquityPoint, ...]
    trades: tuple[TradeResult, ...]
    equity_availability: DatasetAvailability
    trades_availability: DatasetAvailability
    costs_availability: DatasetAvailability
    liquidations_availability: DatasetAvailability
    costs: tuple[CostRecord, ...] = ()
    liquidations: tuple[LiquidationRecord, ...] = ()


@dataclass(frozen=True, slots=True)
class ReportMetric:
    """One versioned metric with explicit availability and unit."""

    state: DatasetState
    value: str | int | float | None = None
    unit: str | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class GenericReport:
    """Versioned generic report projection."""

    report_schema_version: int
    definition_id: str
    definition_version: int
    source: ReportSourceIdentity
    metrics: Mapping[str, ReportMetric]

    def __post_init__(self) -> None:
        object.__setattr__(self, "metrics", MappingProxyType(dict(self.metrics)))

    def canonical_json_bytes(self) -> bytes:
        """Serialize the report as deterministic, strict JSON."""

        metrics: dict[str, dict[str, str | int | float]] = {}
        for name, metric in self.metrics.items():
            payload: dict[str, str | int | float] = {"state": metric.state}
            if metric.value is not None:
                payload["value"] = metric.value
            if metric.unit is not None:
                payload["unit"] = metric.unit
            if metric.reason is not None:
                payload["reason"] = metric.reason
            metrics[name] = payload

        return _canonical_json_bytes(
            {
                "report_schema_version": self.report_schema_version,
                "report_definition": {
                    "id": self.definition_id,
                    "version": self.definition_version,
                },
                "source": {
                    "artifact_schema_version": self.source.artifact_schema_version,
                    "run_id": self.source.run_id,
                    "artifact_content_fingerprint": (
                        self.source.artifact_content_fingerprint
                    ),
                    "manifest_fingerprint": self.source.manifest_fingerprint,
                    "engine_version": self.source.engine_version,
                    "build_version": self.source.build_version,
                    "reporting_currency": self.source.reporting_currency,
                },
                "metrics": metrics,
            }
        )


class ArtifactReader:
    """Strict version-dispatched reader for immutable local run artifacts."""

    def read(self, artifact_path: str | Path) -> CanonicalReportModel:
        path = Path(artifact_path)
        if path.is_symlink() or not path.is_dir():
            raise SpecValidationError("run artifact path must be a non-symlink directory")

        manifest_bytes = _read_regular_file(path / "manifest.json")
        manifest = _freeze_root_mapping(
            _require_mapping(
                _strict_json_loads(manifest_bytes, "run artifact manifest"),
                "run artifact manifest",
            ),
            "run artifact manifest",
        )
        schema_version = manifest.get("schema_version")
        if type(schema_version) is not int:
            raise SpecValidationError("run artifact schema_version must be an exact integer")
        if schema_version != 1:
            raise SpecValidationError(
                f"unsupported run artifact schema_version: {schema_version}"
            )
        return _read_v1(path, manifest_bytes, manifest)


@dataclass(frozen=True, slots=True)
class ReportDefinition:
    """One named, versioned metric set computed from the canonical report model."""

    definition_id: str
    definition_version: int
    build_metrics: Callable[[CanonicalReportModel], Mapping[str, ReportMetric]]


class ReportDefinitionRegistry:
    """Look up report definitions by name and project them in a canonical order.

    Reporting extends along the metric-set axis, not the output-format axis.
    A caller adds a new way to report by registering another definition; the
    serialization envelope and the availability vocabulary stay fixed. Ordering
    is by definition ID rather than registration order so that serializing
    several reports is deterministic no matter how the registry was populated.
    """

    def __init__(self) -> None:
        self._definitions: dict[str, ReportDefinition] = {}

    def register(self, definition: ReportDefinition) -> None:
        """Add one definition, refusing to silently replace an existing name."""

        if type(definition) is not ReportDefinition:
            raise SpecValidationError(
                "report registry requires an exact ReportDefinition"
            )
        if definition.definition_id in self._definitions:
            raise SpecValidationError(
                f"duplicate report definition: {definition.definition_id}"
            )
        self._definitions[definition.definition_id] = definition

    def get(self, definition_id: str) -> ReportDefinition:
        """Return one registered definition or fail closed on an unknown name."""

        try:
            return self._definitions[definition_id]
        except KeyError as exc:
            raise SpecValidationError(
                f"unknown report definition: {definition_id!r}"
            ) from exc

    def definition_ids(self) -> tuple[str, ...]:
        """Return every registered definition ID in canonical order."""

        return tuple(sorted(self._definitions))

    def build(self, definition_id: str, model: CanonicalReportModel) -> GenericReport:
        """Project one registered definition over a validated canonical model."""

        definition = self.get(definition_id)
        if type(model) is not CanonicalReportModel:
            raise SpecValidationError(
                "report input must be an exact CanonicalReportModel"
            )
        return GenericReport(
            report_schema_version=GENERIC_REPORT_SCHEMA_VERSION,
            definition_id=definition.definition_id,
            definition_version=definition.definition_version,
            source=model.source,
            metrics=_require_metric_mapping(
                definition.build_metrics(model),
                definition.definition_id,
            ),
        )

    def build_all(self, model: CanonicalReportModel) -> tuple[GenericReport, ...]:
        """Project every registered definition in canonical definition-ID order."""

        return tuple(
            self.build(definition_id, model) for definition_id in self.definition_ids()
        )


def _require_metric_mapping(
    value: object,
    definition_id: str,
) -> Mapping[str, ReportMetric]:
    """Hold a registered definition to the metric contract before it is serialized."""

    if not isinstance(value, Mapping):
        raise SpecValidationError(
            f"report definition {definition_id!r} must produce a metric mapping"
        )
    for name, metric in value.items():
        if type(name) is not str or not name:
            raise SpecValidationError(
                f"report definition {definition_id!r} metric names must be non-empty strings"
            )
        if type(metric) is not ReportMetric:
            raise SpecValidationError(
                f"report definition {definition_id!r} metric {name!r} "
                "must be an exact ReportMetric"
            )
    return value


def build_generic_summary(model: CanonicalReportModel) -> GenericReport:
    """Project the minimal generic-summary-v1 metric set from raw typed inputs."""

    return REPORT_DEFINITIONS.build(GENERIC_SUMMARY_DEFINITION_ID, model)


def _build_generic_summary_metrics(
    model: CanonicalReportModel,
) -> Mapping[str, ReportMetric]:
    if not model.equity:
        raise SpecValidationError("generic summary requires at least one equity point")

    first = model.equity[0]
    last = model.equity[-1]
    if first.equity <= 0:
        raise SpecValidationError(
            "generic summary requires a positive first equity observation"
        )
    roi = _round_metric(((last.equity / first.equity) - 1) * 100)
    peak = float(first.equity)
    minimum_drawdown = 0.0
    for point in model.equity:
        value = float(point.equity)
        peak = max(peak, value)
        minimum_drawdown = min(minimum_drawdown, ((value / peak) - 1) * 100)

    return {
        "period_start": _available(_format_utc(first.timestamp), "utc_timestamp"),
        "period_end": _available(_format_utc(last.timestamp), "utc_timestamp"),
        "roi": _available(roi, "percent"),
        "mtm_mdd": _available(_round_metric(minimum_drawdown), "percent"),
        "trade_count": _available(len(model.trades), "count"),
        "cost_total": _from_dataset(
            model.costs_availability,
            lambda: _round_metric(sum(record.amount for record in model.costs)),
            "amount",
        ),
        "liquidation_count": _from_dataset(
            model.liquidations_availability,
            lambda: len(model.liquidations),
            "count",
        ),
    }


def _read_v1(
    path: Path,
    manifest_bytes: bytes,
    manifest: Mapping[str, Any],
) -> CanonicalReportModel:
    from ohlryn.config import load_backtest_spec

    if set(manifest) != _V1_MANIFEST_KEYS:
        raise SpecValidationError("run artifact v1 manifest must be complete and closed")
    content_fingerprint = _require_string(
        manifest["artifact_content_fingerprint"],
        "run artifact content fingerprint",
    )
    if content_fingerprint != _compute_artifact_content_fingerprint(manifest):
        raise SpecValidationError("run artifact content fingerprint does not match manifest")

    run_id = _require_string(manifest["run_id"], "run artifact run_id")
    created_at = _parse_utc(manifest["created_at"], "run artifact created_at")
    engine_version = _require_string(
        manifest["engine_version"],
        "run artifact engine_version",
    )
    build_version = _require_string(
        manifest["build_version"],
        "run artifact build_version",
    )
    spec_payload = _require_mapping(manifest["spec"], "run artifact spec")
    spec = load_backtest_spec(
        _canonical_json_bytes(_thaw_json(spec_payload)).decode("utf-8")
    )
    seed = manifest["seed"]
    if seed is not None and type(seed) is not int:
        raise SpecValidationError("run artifact seed must be an exact integer or null")
    validated_manifest = RunManifest(
        run_id=run_id,
        created_at=created_at,
        build_version=build_version,
        spec=spec,
        strategy_fingerprints=_require_mapping(
            manifest["strategy_fingerprints"],
            "run artifact strategy_fingerprints",
        ),
        data_fingerprints=_require_mapping(
            manifest["data_fingerprints"],
            "run artifact data_fingerprints",
        ),
        funding_fingerprints=_require_mapping(
            manifest["funding_fingerprints"],
            "run artifact funding_fingerprints",
        ),
        seed=seed,
    )
    if manifest["spec_fingerprint"] != validated_manifest.spec_fingerprint:
        raise SpecValidationError("run artifact spec_fingerprint does not match spec")

    descriptors = _require_mapping(manifest["datasets"], "run artifact datasets")
    if set(descriptors) != set(_DATASET_NAMES):
        raise SpecValidationError("run artifact v1 datasets must be complete and closed")
    _validate_v1_layout(path, descriptors)

    payloads: dict[str, list[Any]] = {}
    availability: dict[str, DatasetAvailability] = {}
    for name in _DATASET_NAMES:
        descriptor = _require_mapping(
            descriptors[name],
            f"run artifact {name} descriptor",
        )
        state = _read_dataset_state(descriptor, name)
        if state is ArtifactDatasetState.PRESENT:
            payloads[name] = _read_present_dataset(path, name, descriptor)
            availability[name] = DatasetAvailability(DatasetState.PRESENT)
        else:
            reason = _require_string(
                descriptor["reason"],
                f"run artifact {name} reason",
            )
            validated_dataset = ArtifactDataset(state, reason=reason)
            availability[name] = DatasetAvailability(
                DatasetState(state.value),
                validated_dataset.reason,
            )

    for name in ("trades", "equity"):
        if availability[name].state is not DatasetState.PRESENT:
            raise SpecValidationError(
                f"run artifact v1 {name} dataset must be present"
            )

    source = ReportSourceIdentity(
        artifact_schema_version=1,
        run_id=run_id,
        artifact_content_fingerprint=content_fingerprint,
        manifest_fingerprint=hashlib.sha256(manifest_bytes).hexdigest(),
        engine_version=engine_version,
        build_version=build_version,
        reporting_currency=spec.account.settlement_currency,
    )
    equity = _read_v1_equity(payloads["equity"])
    trades = _read_v1_trades(payloads["trades"])
    return CanonicalReportModel(
        source=source,
        equity=equity,
        trades=trades,
        equity_availability=availability["equity"],
        trades_availability=availability["trades"],
        costs_availability=availability["costs"],
        liquidations_availability=availability["liquidations"],
        costs=_read_v1_costs(payloads.get("costs", [])),
        liquidations=_read_v1_liquidations(payloads.get("liquidations", [])),
    )


def _validate_v1_layout(
    artifact_path: Path,
    descriptors: Mapping[str, Any],
) -> None:
    if {entry.name for entry in artifact_path.iterdir()} != {"manifest.json", "data"}:
        raise SpecValidationError("run artifact v1 layout contains unexpected entries")
    data_path = artifact_path / "data"
    if data_path.is_symlink() or not data_path.is_dir():
        raise SpecValidationError("run artifact v1 data path must be a non-symlink directory")
    expected_files = {
        f"{name}.jsonl"
        for name in _DATASET_NAMES
        if isinstance(descriptors[name], Mapping)
        and descriptors[name].get("availability") == "present"
    }
    entries = tuple(data_path.iterdir())
    if {entry.name for entry in entries} != expected_files:
        raise SpecValidationError("run artifact v1 layout does not match content index")
    if any(entry.is_symlink() or not entry.is_file() for entry in entries):
        raise SpecValidationError("run artifact v1 layout requires regular dataset files")


def _read_dataset_state(
    descriptor: Mapping[str, Any],
    name: str,
) -> ArtifactDatasetState:
    raw_state = descriptor.get("availability")
    try:
        state = ArtifactDatasetState(raw_state)
    except (TypeError, ValueError) as exc:
        raise SpecValidationError(
            f"run artifact {name} availability is invalid"
        ) from exc
    if state is ArtifactDatasetState.PRESENT:
        expected = {
            "availability",
            "path",
            "media_type",
            "record_schema_version",
            "sha256",
            "row_count",
            "ordering_key",
        }
    else:
        expected = {"availability", "reason"}
    if set(descriptor) != expected:
        raise SpecValidationError(
            f"run artifact {name} descriptor must be complete and closed"
        )
    return state


def _read_present_dataset(
    artifact_path: Path,
    name: str,
    descriptor: Mapping[str, Any],
) -> list[Any]:
    expected_path = f"data/{name}.jsonl"
    if descriptor["path"] != expected_path:
        raise SpecValidationError(f"run artifact {name} path is not canonical")
    if descriptor["media_type"] != "application/x-ndjson":
        raise SpecValidationError(f"run artifact {name} media_type is unsupported")
    if type(descriptor["record_schema_version"]) is not int:
        raise SpecValidationError(
            f"run artifact {name} record_schema_version must be an exact integer"
        )
    if descriptor["record_schema_version"] != 1:
        raise SpecValidationError(
            f"unsupported run artifact {name} record_schema_version"
        )
    payload = _read_regular_file(artifact_path / expected_path)
    if descriptor["sha256"] != hashlib.sha256(payload).hexdigest():
        raise SpecValidationError(f"run artifact {name} SHA-256 mismatch")
    records = _strict_jsonl_loads(payload, f"run artifact {name}")
    if type(descriptor["row_count"]) is not int or descriptor["row_count"] != len(records):
        raise SpecValidationError(f"run artifact {name} row_count mismatch")
    expected_ordering_key = {
        "trades": "trade_id",
        "equity": "timestamp",
        "costs": "event_id",
        "liquidations": "event_id",
    }[name]
    if descriptor["ordering_key"] != expected_ordering_key:
        raise SpecValidationError(f"run artifact {name} ordering_key mismatch")
    validated = _freeze_record_sequence(records, f"run artifact {name}")
    _validate_dataset_records(name, validated)
    return list(validated)


def _strict_jsonl_loads(payload: bytes, label: str) -> list[Any]:
    if not payload:
        return []
    if not payload.endswith(b"\n"):
        raise SpecValidationError(f"{label} JSONL must end with a newline")
    records: list[Any] = []
    for index, line in enumerate(payload.splitlines(keepends=True)):
        if line == b"\n":
            raise SpecValidationError(f"{label} JSONL must not contain blank lines")
        records.append(_strict_json_loads(line, f"{label} item {index}"))
    return records


def _read_v1_equity(payload: list[Any]) -> tuple[EquityPoint, ...]:
    if not payload:
        raise SpecValidationError("run artifact v1 equity must not be empty")
    points: list[EquityPoint] = []
    previous: datetime | None = None
    for index, value in enumerate(payload):
        record = _require_mapping(value, f"run artifact equity item {index}")
        if set(record) != {"timestamp", "equity"}:
            raise SpecValidationError("run artifact v1 equity items must be complete and closed")
        timestamp = _parse_utc(record["timestamp"], f"run artifact equity item {index} timestamp")
        equity = _require_finite_number(
            record["equity"],
            f"run artifact equity item {index} equity",
        )
        if equity < 0:
            raise SpecValidationError(
                f"run artifact equity item {index} equity must be non-negative"
            )
        if previous is not None and timestamp <= previous:
            raise SpecValidationError("run artifact v1 equity timestamps must be strictly ordered")
        points.append(EquityPoint(timestamp, equity))
        previous = timestamp
    return tuple(points)


def _read_v1_trades(
    payload: list[Any],
) -> tuple[TradeResult, ...]:
    trades: list[TradeResult] = []
    previous_id: str | None = None
    for index, value in enumerate(payload):
        record = _require_mapping(value, f"run artifact trades item {index}")
        trade_id = _require_string(record.get("trade_id"), "trade trade_id")
        if previous_id is not None and trade_id <= previous_id:
            raise SpecValidationError(
                "run artifact v1 trade IDs must be strictly ordered"
            )
        previous_id = trade_id
        trades.append(
            TradeResult(
                trade_id=trade_id,
                identity_kind="canonical",
                strategy_id=_optional_string(record.get("strategy_id")),
                instrument_id=_optional_string(record.get("instrument_id")),
                side=_optional_string(record.get("side")),
                opened_at=_optional_utc(record.get("entry_time"), "trade entry_time"),
                closed_at=_optional_utc(record.get("exit_time"), "trade exit_time"),
                quantity=_optional_number(record.get("quantity"), "trade quantity"),
                gross_pnl=_optional_number(record.get("gross_pnl"), "trade gross_pnl"),
                net_pnl=_optional_number(record.get("net_pnl"), "trade net_pnl"),
            )
        )
    return tuple(trades)


def _read_v1_costs(payload: list[Any]) -> tuple[CostRecord, ...]:
    """Project the canonical cost ledger, mirroring the accounting cost event."""

    records: list[CostRecord] = []
    for index, value in enumerate(payload):
        label = f"run artifact costs item {index}"
        record = _require_mapping(value, label)
        component = _require_string(record.get("component"), f"{label} component")
        if component not in _COST_COMPONENTS:
            raise SpecValidationError(
                f"{label} component must be commission, slippage, or funding"
            )
        amount = _require_finite_number(record.get("amount"), f"{label} amount")
        if component == "slippage" and amount < 0:
            raise SpecValidationError(f"{label} slippage amount must be non-negative")
        records.append(
            CostRecord(
                event_id=_require_string(record.get("event_id"), f"{label} event_id"),
                timestamp=_parse_utc(record.get("timestamp"), f"{label} timestamp"),
                component=component,
                amount=amount,
            )
        )
    return tuple(records)


def _read_v1_liquidations(payload: list[Any]) -> tuple[LiquidationRecord, ...]:
    """Project the canonical forced-close stream, mirroring the risk liquidation event."""

    records: list[LiquidationRecord] = []
    for index, value in enumerate(payload):
        label = f"run artifact liquidations item {index}"
        record = _require_mapping(value, label)
        records.append(
            LiquidationRecord(
                event_id=_require_string(record.get("event_id"), f"{label} event_id"),
                timestamp=_parse_utc(record.get("timestamp"), f"{label} timestamp"),
                position_id=_optional_string(record.get("position_id")),
                instrument_id=_optional_string(record.get("instrument_id")),
            )
        )
    return tuple(records)


def _read_regular_file(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise SpecValidationError(f"run artifact requires regular file: {path.name}")
    try:
        return path.read_bytes()
    except OSError as exc:
        raise SpecValidationError(f"cannot read run artifact file: {path.name}") from exc


def _strict_json_loads(payload: bytes, label: str) -> object:
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SpecValidationError(f"{label} must be UTF-8") from exc

    def reject_constant(value: str) -> None:
        raise SpecValidationError(f"{label} contains non-finite number: {value}")

    def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise SpecValidationError(f"{label} contains duplicate JSON key: {key}")
            result[key] = value
        return result

    try:
        return json.loads(
            text,
            object_pairs_hook=unique_object,
            parse_constant=reject_constant,
        )
    except SpecValidationError:
        raise
    except (json.JSONDecodeError, UnicodeError, ValueError) as exc:
        raise SpecValidationError(f"{label} must be strict JSON") from exc


def _canonical_json_bytes(value: object) -> bytes:
    return (
        json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        + "\n"
    ).encode("utf-8")


def _parse_utc(value: object, label: str) -> datetime:
    text = _require_string(value, label)
    if not text.endswith("Z"):
        raise SpecValidationError(f"{label} must end in Z")
    try:
        parsed = datetime.fromisoformat(text[:-1] + "+00:00")
    except ValueError as exc:
        raise SpecValidationError(f"{label} must be a valid UTC timestamp") from exc
    if parsed.tzinfo != UTC:
        raise SpecValidationError(f"{label} must be UTC")
    return parsed


def _format_utc(value: datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _require_mapping(value: object, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or not all(type(key) is str for key in value):
        raise SpecValidationError(f"{label} must be an object")
    return value


def _require_list(value: object, label: str) -> list[Any]:
    if type(value) is not list:
        raise SpecValidationError(f"{label} must be an array")
    return value


def _require_string(value: object, label: str) -> str:
    if type(value) is not str or not value.strip():
        raise SpecValidationError(f"{label} must be a non-empty string")
    return value


def _optional_string(value: object) -> str | None:
    if value is None:
        return None
    return _require_string(value, "trade string field")


def _optional_utc(value: object, label: str) -> datetime | None:
    return None if value is None else _parse_utc(value, label)


def _optional_number(value: object, label: str) -> int | float | None:
    return None if value is None else _require_finite_number(value, label)


def _require_finite_number(value: object, label: str) -> int | float:
    if type(value) not in {int, float} or not math.isfinite(value):
        raise SpecValidationError(f"{label} must be a finite number")
    return value


def _require_positive_number(value: object, label: str) -> int | float:
    number = _require_finite_number(value, label)
    if number <= 0:
        raise SpecValidationError(f"{label} must be greater than zero")
    return number


def _round_metric(value: float) -> float:
    return round(float(value), 10)


def _available(value: str | int | float, unit: str) -> ReportMetric:
    return ReportMetric(DatasetState.PRESENT, value=value, unit=unit)


def _unavailable(reason: str) -> ReportMetric:
    return ReportMetric(DatasetState.UNAVAILABLE, reason=reason)


def _from_dataset(
    availability: DatasetAvailability,
    value: Callable[[], int | float],
    unit: str,
) -> ReportMetric:
    """Carry a dataset's own availability into the metric it would have produced."""

    if availability.state is DatasetState.PRESENT:
        return _available(value(), unit)
    return ReportMetric(availability.state, reason=availability.reason)


def _build_trade_quality_metrics(
    model: CanonicalReportModel,
) -> Mapping[str, ReportMetric]:
    availability = model.trades_availability
    if availability.state is not DatasetState.PRESENT:
        absent = ReportMetric(availability.state, reason=availability.reason)
        return dict.fromkeys(_TRADE_QUALITY_METRIC_NAMES, absent)

    trades = model.trades
    scored = tuple(trade for trade in trades if trade.net_pnl is not None)
    winning_total = sum(trade.net_pnl for trade in scored if trade.net_pnl > 0)
    losing_total = -sum(trade.net_pnl for trade in scored if trade.net_pnl < 0)
    wins = sum(1 for trade in scored if trade.net_pnl > 0)
    if scored:
        win_rate = _available(_round_metric(wins / len(scored) * 100), "percent")
    else:
        win_rate = _unavailable("no-scored-trades")
    costed = tuple(
        trade
        for trade in trades
        if trade.gross_pnl is not None and trade.net_pnl is not None
    )

    if losing_total > 0:
        profit_factor = _available(_round_metric(winning_total / losing_total), "ratio")
    else:
        profit_factor = _unavailable("no-losing-trades")

    return {
        "trade_count": _available(len(trades), "count"),
        "scored_trade_count": _available(len(scored), "count"),
        "win_rate": win_rate,
        "net_pnl_total": _available(
            _round_metric(sum(trade.net_pnl for trade in scored)),
            "amount",
        ),
        "winning_pnl_total": _available(_round_metric(winning_total), "amount"),
        "losing_pnl_total": _available(_round_metric(losing_total), "amount"),
        "profit_factor": profit_factor,
        "trade_cost_total": _available(
            _round_metric(sum(trade.gross_pnl - trade.net_pnl for trade in costed)),
            "amount",
        ),
        "long_trade_count": _available(
            sum(1 for trade in trades if trade.side == "long"),
            "count",
        ),
        "short_trade_count": _available(
            sum(1 for trade in trades if trade.side == "short"),
            "count",
        ),
        "market_in_time": _market_in_time(model),
    }


def _market_in_time(model: CanonicalReportModel) -> ReportMetric:
    """Share of the observed equity period covered by at least one open trade.

    Trade intervals are clipped to the equity window before they are merged.
    A trade may open before or close after the observed marks, and an unclipped
    interval would then report more time in the market than the period contains.
    """

    if len(model.equity) < 2:
        return _unavailable("equity-period-has-no-duration")
    window_start = model.equity[0].timestamp
    window_end = model.equity[-1].timestamp
    span = (window_end - window_start).total_seconds()

    intervals = sorted(
        (max(trade.opened_at, window_start), min(trade.closed_at, window_end))
        for trade in model.trades
        if trade.opened_at is not None
        and trade.closed_at is not None
        and trade.opened_at < window_end
        and trade.closed_at > window_start
    )
    intervals = [(start, end) for start, end in intervals if end > start]
    covered = 0.0
    current_start: datetime | None = None
    current_end: datetime | None = None
    for start, end in intervals:
        if current_end is not None and start <= current_end:
            current_end = max(current_end, end)
            continue
        if current_end is not None and current_start is not None:
            covered += (current_end - current_start).total_seconds()
        current_start, current_end = start, end
    if current_end is not None and current_start is not None:
        covered += (current_end - current_start).total_seconds()
    return _available(_round_metric(covered / span * 100), "percent")


TRADE_QUALITY_DEFINITION_ID = "trade-quality"
TRADE_QUALITY_DEFINITION_VERSION = 1
_TRADE_QUALITY_METRIC_NAMES = (
    "trade_count",
    "scored_trade_count",
    "win_rate",
    "net_pnl_total",
    "winning_pnl_total",
    "losing_pnl_total",
    "profit_factor",
    "trade_cost_total",
    "long_trade_count",
    "short_trade_count",
    "market_in_time",
)

REPORT_DEFINITIONS = ReportDefinitionRegistry()
REPORT_DEFINITIONS.register(
    ReportDefinition(
        definition_id=GENERIC_SUMMARY_DEFINITION_ID,
        definition_version=GENERIC_SUMMARY_DEFINITION_VERSION,
        build_metrics=_build_generic_summary_metrics,
    )
)
REPORT_DEFINITIONS.register(
    ReportDefinition(
        definition_id=TRADE_QUALITY_DEFINITION_ID,
        definition_version=TRADE_QUALITY_DEFINITION_VERSION,
        build_metrics=_build_trade_quality_metrics,
    )
)


__all__ = [
    "GENERIC_REPORT_SCHEMA_VERSION",
    "GENERIC_SUMMARY_DEFINITION_ID",
    "GENERIC_SUMMARY_DEFINITION_VERSION",
    "REPORT_DEFINITIONS",
    "TRADE_QUALITY_DEFINITION_ID",
    "TRADE_QUALITY_DEFINITION_VERSION",
    "ArtifactReader",
    "CanonicalReportModel",
    "CostRecord",
    "DatasetAvailability",
    "DatasetState",
    "EquityPoint",
    "GenericReport",
    "LiquidationRecord",
    "ReportDefinition",
    "ReportDefinitionRegistry",
    "ReportMetric",
    "ReportSourceIdentity",
    "TradeResult",
    "build_generic_summary",
]

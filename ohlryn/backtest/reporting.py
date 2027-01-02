"""Typed query-time reporting over immutable run artifacts."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast, overload

import numpy as np
import numpy.typing as npt

from ohlryn.backtest.accounting import CostComponent
from ohlryn.backtest.artifact_equity import (
    EQUITY_PARQUET_MEDIA_TYPE,
    ArtifactEquityColumns,
    decode_equity_parquet,
    equity_parquet_byte_bound,
)
from ohlryn.backtest.artifact_records import decode_records_parquet
from ohlryn.backtest.artifacts import (
    _DATASET_PATHS,
    _ORDERING_KEYS,
    _PARQUET_MEDIA_TYPE,
    ArtifactDataset,
    ArtifactDatasetState,
    BackendIdentity,
    BuildAttestation,
    _compute_artifact_content_fingerprint,
    _freeze_json,
    _freeze_price_inputs,
    _freeze_record_sequence,
    _freeze_root_mapping,
    _thaw_json,
    _validate_dataset_records,
)
from ohlryn.backtest.spec import SpecValidationError, spec_canonical_json_bytes

# The reader's own vocabulary, deliberately not the writer's: this is the set of
# names it knows how to project, and an artifact may legitimately index fewer.
# The ordering keys below are imported instead, because those are one v1 fact
# that both sides must agree on rather than two independent positions.
_DATASET_NAMES = ("trades", "equity", "orders", "costs", "liquidations")
# The canonical layout requires these two; the rest are streams a producer
# may or may not keep.
_REQUIRED_DATASET_NAMES = ("trades", "equity")
# A dataset the index never mentions. Distinct from a producer declaring it
# unavailable, which is a statement about the run rather than about the
# vocabulary the artifact was written against.
_NOT_INDEXED_REASON = "dataset-not-indexed"
_COST_COMPONENTS = frozenset(component.value for component in CostComponent)
_V1_MANIFEST_KEYS = {
    "artifact_content_fingerprint",
    "created_at",
    "data_fingerprints",
    "engine_version",
    "run_id",
    "schedule_fingerprints",
    "spec",
    "spec_fingerprint",
    "reporting_currency",
    "strategy_fingerprints",
    "datasets",
}
# Provenance for an optional input axis, so the writer omits it entirely rather
# than emitting it empty. That is what keeps a run which never opened the axis
# byte-identical to the same run before it existed, and it is why this key is
# optional here instead of joining the closed set above.
_V1_OPTIONAL_MANIFEST_KEYS = {
    "series_fingerprints",
    "price_inputs",
    "chart_frames",
    "backend",
    "build_attestation",
    "schedule_sources",
    "input_sources",
    "missing_sessions",
}
# Artifacts written before the format versions were dropped carry
# ``schema_version`` at the root and ``record_schema_version`` on each present
# dataset, both always 1. Neither ever decided how a file was read, so an old
# artifact may still carry them and their values are not read. They stay part
# of the stored manifest, so the content fingerprint over it still verifies.
_IGNORED_MANIFEST_KEYS = {"schema_version"}
_IGNORED_DESCRIPTOR_KEYS = {"record_schema_version"}
_BUILD_ATTESTATION_KEYS = {"capsule_digest", "git_ref", "wheel_sha256"}
# A bound on the equity rows one artifact may declare, so the size bound derived
# from the count stays a bound. A billion observations is centuries of
# one-second marks.
_MAX_EQUITY_ROWS = 1_000_000_000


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

    run_id: str
    artifact_content_fingerprint: str
    manifest_fingerprint: str
    engine_version: str
    reporting_currency: str
    backend: BackendIdentity | None = None
    account_trade_mdd: bool = False

    @classmethod
    def unpublished(
        cls, run_id: str, *, reporting_currency: str, account_trade_mdd: bool = False
    ) -> ReportSourceIdentity:
        """Identify a run that was never written to a store.

        Its fingerprints are empty because there is no artifact to attest, and
        empty is the one value a digest can never take -- so a report built on
        this cannot be mistaken for a report built on a published run.
        """

        return cls(
            run_id=run_id,
            artifact_content_fingerprint="",
            manifest_fingerprint="",
            engine_version="",
            reporting_currency=reporting_currency,
            account_trade_mdd=account_trade_mdd,
        )

    @property
    def published(self) -> bool:
        return bool(self.artifact_content_fingerprint)


@dataclass(frozen=True, slots=True)
class EquityPoint:
    """One ordered equity observation, marked up to three ways.

    ``equity`` is the close-marked account and is always present. The other two
    are optional because a producer may not track them: ``min_equity`` is the
    account at the worst mark supplied for the observation, and
    ``realized_equity`` is the account with every open mark removed. `None`
    means the producer said nothing, which is not the same as zero.

    A producer that marks at closes only supplies no separate worst mark, so its
    ``min_equity`` equals ``equity``. That is the account's worst value under
    close-only marking, not a claim about prices between closes.
    """

    timestamp: datetime
    equity: int | float
    min_equity: int | float | None = None
    realized_equity: int | float | None = None


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)
_NO_OFFSET = timedelta(0)


@dataclass(frozen=True, slots=True, eq=False)
class EquityColumns(Sequence[EquityPoint]):
    """The equity stream as parallel columns instead of one object per observation.

    The same observations ``EquityPoint`` states, laid out the way a producer
    that already holds arrays keeps them: a year of fifteen-minute marks is some
    thirty-five thousand points, and building an object for each only for a
    metric to read one number back out of it is most of what reporting on such
    a run costs.

    ``timestamps`` are UTC instants as ``datetime64[us]``. ``equity`` is the
    close-marked account; ``min_equity`` and ``realized_equity`` are the two
    optional marks and are ``None`` when the producer did not track them. A
    column states every observation or none, which is the only granularity a
    metric can use: every metric that reads an optional mark declines when a
    single observation lacks it.

    Construction copies each column and freezes the copy, so the model cannot
    change under a report built from it. Every value must be finite -- the
    artifact reader holds a written stream to the same rule, and a metric has
    no honest answer over a mark that is not a number. Ordering is the
    producer's to guarantee, exactly as it is for a sequence of points.

    Iterating or indexing yields ``EquityPoint`` values with UTC timestamps, so
    a consumer written against the point sequence keeps working; it only pays
    per observation for what the columns were built to avoid.
    """

    timestamps: npt.NDArray[np.datetime64]
    equity: npt.NDArray[np.float64]
    min_equity: npt.NDArray[np.float64] | None = None
    realized_equity: npt.NDArray[np.float64] | None = None

    def __post_init__(self) -> None:
        timestamps = _timestamp_column(self.timestamps)
        object.__setattr__(self, "timestamps", timestamps)
        object.__setattr__(self, "equity", _mark_column(self.equity, "equity", timestamps.size))
        for name in ("min_equity", "realized_equity"):
            column = getattr(self, name)
            if column is not None:
                object.__setattr__(self, name, _mark_column(column, name, timestamps.size))

    @classmethod
    def from_points(cls, points: Sequence[EquityPoint]) -> EquityColumns:
        """Lay a sequence of points out as columns.

        An optional mark missing from any observation becomes an absent column,
        which is how every metric already reads it. Timestamps must be UTC --
        aware, with no offset -- because a column holds instants and a point
        on another clock would be labelled by a calendar the metrics do not
        use.
        """

        if isinstance(points, EquityColumns):
            return points
        stamps = [point.timestamp for point in points]
        if {stamp.tzinfo for stamp in stamps} - {UTC} and not all(
            stamp.utcoffset() == _NO_OFFSET for stamp in stamps
        ):
            raise SpecValidationError("equity columns require UTC timestamps")
        instants = np.array([(stamp - _EPOCH) // _MICROSECOND for stamp in stamps], dtype=np.int64)
        min_equity = [point.min_equity for point in points]
        realized_equity = [point.realized_equity for point in points]
        return cls(
            timestamps=instants.view("datetime64[us]"),
            equity=np.array([point.equity for point in points], dtype=np.float64),
            min_equity=None if None in min_equity else np.array(min_equity, dtype=np.float64),
            realized_equity=(
                None if None in realized_equity else np.array(realized_equity, dtype=np.float64)
            ),
        )

    @classmethod
    def from_artifact(cls, columns: ArtifactEquityColumns) -> EquityColumns:
        """The stored equity stream as a report reads it."""

        if type(columns) is not ArtifactEquityColumns:
            raise SpecValidationError("equity columns project an exact ArtifactEquityColumns")
        return cls(
            timestamps=columns.timestamps,
            equity=columns.equity,
            min_equity=columns.min_equity,
            realized_equity=columns.realized_equity,
        )

    def __reduce__(self) -> tuple[type[EquityColumns], tuple[object, ...]]:
        # Rebuilt through the constructor so the copy crossing a process
        # boundary is frozen again: an array's read-only flag is not pickled.
        return (
            type(self),
            (self.timestamps, self.equity, self.min_equity, self.realized_equity),
        )

    def __len__(self) -> int:
        return int(self.timestamps.size)

    @overload
    def __getitem__(self, index: int) -> EquityPoint: ...

    @overload
    def __getitem__(self, index: slice) -> tuple[EquityPoint, ...]: ...

    def __getitem__(self, index: int | slice) -> EquityPoint | tuple[EquityPoint, ...]:
        if isinstance(index, slice):
            return tuple(self[position] for position in range(*index.indices(len(self))))
        return self._point(range(len(self))[index])

    def __iter__(self) -> Iterator[EquityPoint]:
        return (self._point(position) for position in range(len(self)))

    def _point(self, position: int) -> EquityPoint:
        return EquityPoint(
            timestamp=_EPOCH + int(self.timestamps.view(np.int64)[position]) * _MICROSECOND,
            equity=float(self.equity[position]),
            min_equity=None if self.min_equity is None else float(self.min_equity[position]),
            realized_equity=(
                None if self.realized_equity is None else float(self.realized_equity[position])
            ),
        )


def _timestamp_column(value: object) -> npt.NDArray[np.datetime64]:
    if not isinstance(value, np.ndarray) or value.ndim != 1:
        raise SpecValidationError("equity timestamps must be a one-dimensional datetime64 array")
    if not np.issubdtype(value.dtype, np.datetime64):
        raise SpecValidationError("equity timestamps must be a one-dimensional datetime64 array")
    column = value.astype("datetime64[us]")
    if np.isnat(column).any():
        raise SpecValidationError("equity timestamps must not contain NaT")
    # A finer unit is accepted only when it loses nothing: a point carries
    # microseconds, and truncating here would move an observation silently.
    if (column.astype(value.dtype) != value).any():
        raise SpecValidationError("equity timestamps must be whole microseconds")
    column.setflags(write=False)
    return column


def _mark_column(value: object, name: str, size: int) -> npt.NDArray[np.float64]:
    try:
        column = np.array(value, dtype=np.float64)
    except (TypeError, ValueError) as exc:
        raise SpecValidationError(f"equity column {name} must be numeric") from exc
    if column.ndim != 1 or column.size != size:
        raise SpecValidationError(f"equity column {name} must have one value per timestamp")
    if not np.isfinite(column).all():
        raise SpecValidationError(f"equity column {name} must be finite")
    column.setflags(write=False)
    return column


@dataclass(frozen=True, slots=True)
class TradeResult:
    """Typed v1-compatible trade projection with a stable query identity.

    The three ``initial_`` fields are one coherent triple describing what the
    position risked when it was opened: the size and price it opened at, and the
    stop it opened with. They are deliberately separate from ``quantity``, which
    describes the round trip as a whole — a position that scaled in or partly
    closed ends with a different size and a different average price than it
    opened with, and pricing an opening stop against a closing size measures a
    risk nobody took.

    All three are optional: a trade may have been opened without a declared
    stop, and an artifact written before they existed carries none of them.

    ``entry_execution_price`` is the average cost the position was carrying when
    it closed, which is the basis its results were priced against. A scale-in
    moves it and a partial exit leaves it alone, so it is not the entry notional
    divided by ``quantity`` once a trade did both.
    """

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
    initial_quantity: int | float | None = None
    initial_entry_price: int | float | None = None
    initial_stop_loss: int | float | None = None
    entry_execution_price: int | float | None = None
    funding: int | float | None = None


@dataclass(frozen=True, slots=True)
class OrderRecord:
    """One fill that built or unwound a position, as the run executed it.

    The trade dataset states a round trip; this states the fills it was made of,
    which is what a report needs to ask anything about how a position was
    entered or unwound rather than only how it ended.

    ``requested_price`` is what the order asked for and ``fill_price`` is what
    it got: the two differ by whatever the run charged in slippage, and both are
    kept because a report about execution quality needs the pair, not either
    alone. ``realized_pnl`` is what this fill banked, priced against the average
    the position held at that moment -- summed over a trade's fills it is that
    trade's gross result exactly.
    """

    event_id: str
    trade_id: str | None
    timestamp: datetime
    effect: str | None
    requested_price: int | float | None
    fill_price: int | float | None
    quantity: int | float | None
    realized_pnl: int | float | None
    commission: int | float | None = None
    slippage: int | float | None = None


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
class ReportBenchmark:
    """One caller-supplied comparison return carried into presentation.

    A benchmark is not derivable from a run artifact's result ledgers: its
    market path and weighting policy are separate inputs. Keeping that value on
    the report model lets a renderer remain model-only without pretending the
    engine observed prices the artifact does not contain.
    """

    benchmark_id: str
    label: str
    return_percent: int | float

    def __post_init__(self) -> None:
        _require_string(self.benchmark_id, "report benchmark id")
        _require_string(self.label, "report benchmark label")
        _require_finite_number(self.return_percent, "report benchmark return")


@dataclass(frozen=True, slots=True)
class CanonicalReportModel:
    """Immutable typed view constructed from canonical artifact inputs.

    ``equity`` is either a tuple of points or the same stream as columns. The
    artifact reader produces columns, as does any producer that holds arrays;
    points remain for a caller that states the stream as records. Report
    definitions read both through ``equity_columns``.
    """

    source: ReportSourceIdentity
    equity: tuple[EquityPoint, ...] | EquityColumns
    trades: tuple[TradeResult, ...]
    equity_availability: DatasetAvailability
    trades_availability: DatasetAvailability
    costs_availability: DatasetAvailability
    liquidations_availability: DatasetAvailability
    costs: tuple[CostRecord, ...] = ()
    liquidations: tuple[LiquidationRecord, ...] = ()
    orders_availability: DatasetAvailability = field(
        default_factory=lambda: DatasetAvailability(
            DatasetState.UNAVAILABLE,
            _NOT_INDEXED_REASON,
        )
    )
    orders: tuple[OrderRecord, ...] = ()
    benchmark: ReportBenchmark | None = None
    _equity_columns: EquityColumns | None = field(
        default=None, init=False, repr=False, compare=False
    )

    def equity_columns(self) -> EquityColumns:
        """The equity stream as columns, laid out at most once per model.

        Every definition that walks the whole stream reads it here, so a model
        of points pays for the layout once no matter how many reports it feeds.
        """

        if isinstance(self.equity, EquityColumns):
            return self.equity
        if self._equity_columns is None:
            object.__setattr__(self, "_equity_columns", EquityColumns.from_points(self.equity))
        return cast(EquityColumns, self._equity_columns)


ReportMetricValue = str | int | float | bool | Mapping[str, Any] | Sequence[Any] | None


@dataclass(frozen=True, slots=True)
class ReportMetric:
    """One versioned metric with explicit availability and unit.

    A metric value is a scalar or a structured value: an ordered series of
    period observations, or a mapping keyed by instrument or strategy. Time
    series and grouped breakdowns cannot be said at all under a scalar-only
    contract, and encoding them into a string would move parsing into every
    consumer. Availability stays per metric — a grouped value carries one
    state for the whole group rather than a state per entry, so the
    three-state vocabulary does not get nested and re-interpreted.

    Construction freezes and validates the value with the same strict-JSON
    walk the artifact writer uses, so a structured value cannot be mutated
    after the fact and cannot carry a cycle, a non-finite number, an
    unbounded integer, or a non-string key into serialization.
    """

    state: DatasetState
    value: ReportMetricValue = None
    unit: str | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "value",
            _freeze_json(self.value, "report metric value"),
        )


@dataclass(frozen=True, slots=True)
class GenericReport:
    """Versioned generic report projection."""

    definition_id: str
    definition_version: int
    source: ReportSourceIdentity
    metrics: Mapping[str, ReportMetric]

    def __post_init__(self) -> None:
        object.__setattr__(self, "metrics", MappingProxyType(dict(self.metrics)))

    def canonical_json_bytes(self) -> bytes:
        """Serialize the report as deterministic, strict JSON."""

        metrics: dict[str, dict[str, Any]] = {}
        for name, metric in self.metrics.items():
            payload: dict[str, Any] = {"state": metric.state}
            if metric.value is not None:
                # Frozen values are read-only proxies and tuples, which the JSON
                # encoder does not accept; thaw them back to plain containers.
                payload["value"] = _thaw_json(metric.value)
            if metric.unit is not None:
                payload["unit"] = metric.unit
            if metric.reason is not None:
                payload["reason"] = metric.reason
            metrics[name] = payload

        return canonical_json_bytes(
            {
                "report_definition": {
                    "id": self.definition_id,
                    "version": self.definition_version,
                },
                "source": {
                    "run_id": self.source.run_id,
                    "artifact_content_fingerprint": (self.source.artifact_content_fingerprint),
                    "manifest_fingerprint": self.source.manifest_fingerprint,
                    "engine_version": self.source.engine_version,
                    "reporting_currency": self.source.reporting_currency,
                    **(
                        {
                            "backend": {
                                "name": self.source.backend.name,
                                "version": self.source.backend.version,
                            }
                        }
                        if self.source.backend is not None
                        else {}
                    ),
                },
                "metrics": metrics,
            }
        )


class ArtifactReader:
    """Strict reader for immutable local run artifacts."""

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
            raise SpecValidationError("report registry requires an exact ReportDefinition")
        if definition.definition_id in self._definitions:
            raise SpecValidationError(f"duplicate report definition: {definition.definition_id}")
        self._definitions[definition.definition_id] = definition

    def get(self, definition_id: str) -> ReportDefinition:
        """Return one registered definition or fail closed on an unknown name."""

        try:
            return self._definitions[definition_id]
        except KeyError as exc:
            raise SpecValidationError(f"unknown report definition: {definition_id!r}") from exc

    def definition_ids(self) -> tuple[str, ...]:
        """Return every registered definition ID in canonical order."""

        return tuple(sorted(self._definitions))

    def build(self, definition_id: str, model: CanonicalReportModel) -> GenericReport:
        """Project one registered definition over a validated canonical model."""

        definition = self.get(definition_id)
        if type(model) is not CanonicalReportModel:
            raise SpecValidationError("report input must be an exact CanonicalReportModel")
        return GenericReport(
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

        return tuple(self.build(definition_id, model) for definition_id in self.definition_ids())


def _require_metric_mapping(
    value: object,
    definition_id: str,
) -> Mapping[str, ReportMetric]:
    """Hold a registered definition to the metric contract before it is serialized.

    The exact-type check on each metric is what covers structured values too:
    an exact ``ReportMetric`` has already frozen and validated its value at
    construction, so this does not walk the value again.
    """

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
                f"report definition {definition_id!r} metric {name!r} must be an exact ReportMetric"
            )
    return value


def _read_v1(
    path: Path,
    manifest_bytes: bytes,
    manifest: Mapping[str, Any],
) -> CanonicalReportModel:
    if set(manifest) - _V1_OPTIONAL_MANIFEST_KEYS - _IGNORED_MANIFEST_KEYS != _V1_MANIFEST_KEYS:
        raise SpecValidationError("run artifact v1 manifest must be complete and closed")
    content_fingerprint = _require_string(
        manifest["artifact_content_fingerprint"],
        "run artifact content fingerprint",
    )
    if content_fingerprint != _compute_artifact_content_fingerprint(manifest):
        raise SpecValidationError("run artifact content fingerprint does not match manifest")

    run_id = _require_string(manifest["run_id"], "run artifact run_id")
    _parse_utc(manifest["created_at"], "run artifact created_at")
    engine_version = _require_string(
        manifest["engine_version"],
        "run artifact engine_version",
    )
    if "price_inputs" in manifest:
        _freeze_price_inputs(manifest["price_inputs"])
    backend_identity = None
    if "backend" in manifest:
        backend = _require_mapping(manifest["backend"], "run artifact backend")
        if set(backend) != {"name", "version"}:
            raise SpecValidationError("run artifact backend must contain name and version")
        backend_identity = BackendIdentity(backend["name"], backend["version"])
    if "build_attestation" in manifest:
        attestation = _require_mapping(
            manifest["build_attestation"], "run artifact build_attestation"
        )
        if set(attestation) != _BUILD_ATTESTATION_KEYS:
            raise SpecValidationError(
                "run artifact build_attestation must contain capsule_digest, git_ref "
                "and wheel_sha256"
            )
        BuildAttestation(
            capsule_digest=attestation["capsule_digest"],
            git_ref=attestation["git_ref"],
            wheel_sha256=attestation["wheel_sha256"],
        )
    # Checked against the stored bytes rather than against a revived object.
    #
    # This used to do `BacktestSpec(**payload)` -- "whatever ran, it was a
    # candle run" -- and an allocation artifact died on the first key. The
    # revival existed only to recompute the fingerprint, and the fingerprint is
    # a function of the payload alone (`spec_canonical_json_bytes`), so the same
    # check is available without knowing which engine wrote this. No
    # discriminator, no registry, no builder: the reader stopped needing to know.
    #
    # Nothing else is lost. Line 474 already recomputed the content fingerprint
    # over this whole manifest, so these bytes are proven unchanged since they
    # were written -- and they were validated then. Re-running write-time
    # validation over bytes that cannot have moved checks nothing new.
    spec_payload = _require_mapping(manifest["spec"], "run artifact spec")
    stored_spec_fingerprint = _require_string(
        manifest["spec_fingerprint"], "run artifact spec_fingerprint"
    )
    recomputed = hashlib.sha256(spec_canonical_json_bytes(_thaw_json(spec_payload))).hexdigest()
    if stored_spec_fingerprint != recomputed:
        raise SpecValidationError("run artifact spec_fingerprint does not match spec")
    _require_mapping(manifest["strategy_fingerprints"], "run artifact strategy_fingerprints")
    _require_mapping(manifest["data_fingerprints"], "run artifact data_fingerprints")

    descriptors = _require_mapping(manifest["datasets"], "run artifact datasets")
    # Unknown names are refused for the reason the equity record keys are
    # closed: a misspelling must not read as a stream nobody wrote. Known names
    # may be missing, so an artifact published before a stream was indexed keeps
    # reading -- a published artifact is immutable and cannot be rewritten.
    if not set(descriptors) <= set(_DATASET_NAMES):
        raise SpecValidationError("run artifact v1 datasets must be known")
    if not set(_REQUIRED_DATASET_NAMES) <= set(descriptors):
        raise SpecValidationError("run artifact v1 datasets must index trades and equity")
    from ohlryn.backtest.report_chart_data import validate_chart_descriptors

    charts = validate_chart_descriptors(manifest.get("chart_frames", []))
    _validate_v1_layout(path, descriptors, {Path(chart["path"]).name for chart in charts})
    for chart in charts:
        chart_path = path / chart["path"]
        bound = max(2_000_000, chart["row_count"] * (len(chart["fields"]) + 1) * 32 + 2_000_000)
        if (
            chart_path.stat().st_size > bound
            or hashlib.sha256(_read_regular_file(chart_path)).hexdigest() != chart["sha256"]
        ):
            raise SpecValidationError("chart frame does not match its canonical receipt")

    payloads: dict[str, list[Any]] = {}
    equity: ArtifactEquityColumns | None = None
    availability: dict[str, DatasetAvailability] = {}
    for name in _DATASET_NAMES:
        if name not in descriptors:
            availability[name] = DatasetAvailability(
                DatasetState.UNAVAILABLE,
                _NOT_INDEXED_REASON,
            )
            continue
        descriptor = _require_mapping(
            descriptors[name],
            f"run artifact {name} descriptor",
        )
        state = _read_dataset_state(descriptor, name)
        if state is ArtifactDatasetState.PRESENT:
            if name == "equity":
                equity = _read_equity(path, descriptor)
            else:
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
            raise SpecValidationError(f"run artifact v1 {name} dataset must be present")

    source = ReportSourceIdentity(
        run_id=run_id,
        artifact_content_fingerprint=content_fingerprint,
        manifest_fingerprint=hashlib.sha256(manifest_bytes).hexdigest(),
        engine_version=engine_version,
        backend=backend_identity,
        reporting_currency=_require_string(
            manifest["reporting_currency"], "run artifact reporting_currency"
        ),
        account_trade_mdd=(
            isinstance(spec_payload.get("account"), Mapping)
            and spec_payload["account"].get("fx_conversion") is not None
        ),
    )
    assert equity is not None
    trades = _read_v1_trades(payloads["trades"])
    return CanonicalReportModel(
        source=source,
        equity=EquityColumns.from_artifact(equity),
        trades=trades,
        equity_availability=availability["equity"],
        trades_availability=availability["trades"],
        costs_availability=availability["costs"],
        liquidations_availability=availability["liquidations"],
        costs=_read_v1_costs(payloads.get("costs", [])),
        liquidations=_read_v1_liquidations(payloads.get("liquidations", [])),
        orders_availability=availability["orders"],
        orders=_read_v1_orders(payloads.get("orders", [])),
    )


def _validate_v1_layout(
    artifact_path: Path,
    descriptors: Mapping[str, Any],
    chart_files: set[str] | None = None,
) -> None:
    if {entry.name for entry in artifact_path.iterdir()} != {"manifest.json", "data"}:
        raise SpecValidationError("run artifact v1 layout contains unexpected entries")
    data_path = artifact_path / "data"
    if data_path.is_symlink() or not data_path.is_dir():
        raise SpecValidationError("run artifact v1 data path must be a non-symlink directory")
    # Every descriptor, not every known name: the caller has already refused
    # names this reader does not know, and a known name may be absent.
    expected_files = {
        _DATASET_PATHS[name].removeprefix("data/")
        for name, descriptor in descriptors.items()
        if isinstance(descriptor, Mapping) and descriptor.get("availability") == "present"
    }
    expected_files.update(chart_files or ())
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
        state = ArtifactDatasetState(cast(str, raw_state))
    except (TypeError, ValueError) as exc:
        raise SpecValidationError(f"run artifact {name} availability is invalid") from exc
    if state is ArtifactDatasetState.PRESENT:
        expected = {
            "availability",
            "path",
            "media_type",
            "sha256",
            "row_count",
            "ordering_key",
        }
    else:
        expected = {"availability", "reason"}
    if set(descriptor) - _IGNORED_DESCRIPTOR_KEYS != expected:
        raise SpecValidationError(f"run artifact {name} descriptor must be complete and closed")
    return state


def _read_present_dataset(
    artifact_path: Path,
    name: str,
    descriptor: Mapping[str, Any],
) -> list[Any]:
    expected_path = _DATASET_PATHS[name]
    if descriptor["path"] != expected_path:
        raise SpecValidationError(f"run artifact {name} path is not canonical")
    if descriptor["media_type"] != _PARQUET_MEDIA_TYPE:
        raise SpecValidationError(f"run artifact {name} media_type is unsupported")
    row_count = descriptor["row_count"]
    if type(row_count) is not int or row_count < 0:
        raise SpecValidationError(f"run artifact {name} row_count mismatch")
    payload = _read_regular_file(artifact_path / expected_path)
    if descriptor["sha256"] != hashlib.sha256(payload).hexdigest():
        raise SpecValidationError(f"run artifact {name} SHA-256 mismatch")
    records = decode_records_parquet(payload, row_count=row_count, label=f"run artifact {name}")
    expected_ordering_key = _ORDERING_KEYS[name]
    if descriptor["ordering_key"] != expected_ordering_key:
        raise SpecValidationError(f"run artifact {name} ordering_key mismatch")
    validated = _freeze_record_sequence(records, f"run artifact {name}")
    _validate_dataset_records(name, validated)
    return list(validated)


def _read_equity(artifact_path: Path, descriptor: Mapping[str, Any]) -> ArtifactEquityColumns:
    """Read the equity dataset, checking the index before the file.

    The descriptor is held to exactly what the writer states. The file's size
    is bounded by its declared row count before a byte of it is read, its
    SHA-256 is checked before it is decoded, and decoding re-checks every
    observation against the record contract.
    """

    expected_path = _DATASET_PATHS["equity"]
    if descriptor["path"] != expected_path:
        raise SpecValidationError("run artifact equity path is not canonical")
    if descriptor["media_type"] != EQUITY_PARQUET_MEDIA_TYPE:
        raise SpecValidationError("run artifact equity media_type is unsupported")
    if descriptor["ordering_key"] != _ORDERING_KEYS["equity"]:
        raise SpecValidationError("run artifact equity ordering_key mismatch")
    row_count = descriptor["row_count"]
    if type(row_count) is not int or not 0 < row_count <= _MAX_EQUITY_ROWS:
        raise SpecValidationError("run artifact equity row_count must be a positive integer")
    file_path = artifact_path / expected_path
    if file_path.is_symlink() or not file_path.is_file():
        raise SpecValidationError(f"run artifact requires regular file: {file_path.name}")
    if file_path.stat().st_size > equity_parquet_byte_bound(row_count):
        raise SpecValidationError("run artifact equity file exceeds its size bound")
    payload = _read_regular_file(file_path)
    if descriptor["sha256"] != hashlib.sha256(payload).hexdigest():
        raise SpecValidationError("run artifact equity SHA-256 mismatch")
    return decode_equity_parquet(payload, row_count=row_count)


def build_report_model(
    source: ReportSourceIdentity,
    *,
    trades: list[Any],
    equity: list[Any] | EquityColumns,
    costs: list[Any] | None = None,
    liquidations: list[Any] | None = None,
    orders: list[Any] | None = None,
) -> CanonicalReportModel:
    """Read canonical v1 dataset records that were never written to a store.

    A run whose results are only needed to be *compared* -- one candidate among
    thousands in a search -- has no reason to become an artifact first. Reading
    the same records the writer would have emitted, through the same mappers the
    reader uses, is what keeps that shortcut from becoming a second projection
    that could disagree with the published one on the same run.

    A dataset left unstated is unavailable rather than empty. The two are not
    the same answer, and every metric set here distinguishes them.

    Args:
        source: what this model is a view of. A run that was not published has
            nothing to attest, which `ReportSourceIdentity.unpublished` says.
        trades: canonical v1 trade records.
        equity: the equity stream as ``EquityColumns``, or as equity record
            mappings. Neither is re-checked against the record contract
            beyond what ``EquityColumns`` checks itself -- ordering and signs
            are the producer's to guarantee; a stream that has to be held to
            the full contract is published and read back.
        costs: canonical v1 cost records, or `None` if none were produced.
        liquidations: canonical v1 liquidation records, or `None`.
        orders: canonical v1 order records, or `None`.
    """

    present = DatasetAvailability(DatasetState.PRESENT)
    if isinstance(equity, EquityColumns) and not len(equity):
        raise SpecValidationError("run artifact v1 equity must not be empty")

    def availability(records: list[Any] | None, name: str) -> DatasetAvailability:
        if records is None:
            return DatasetAvailability(DatasetState.UNAVAILABLE, f"{name} were not projected")
        return present

    return CanonicalReportModel(
        source=source,
        equity=equity if isinstance(equity, EquityColumns) else _read_v1_equity(equity),
        trades=_read_v1_trades(trades),
        equity_availability=present,
        trades_availability=present,
        costs_availability=availability(costs, "costs"),
        liquidations_availability=availability(liquidations, "liquidations"),
        costs=_read_v1_costs(costs or []),
        liquidations=_read_v1_liquidations(liquidations or []),
        orders_availability=availability(orders, "orders"),
        orders=_read_v1_orders(orders or []),
    )


def _read_v1_equity(payload: list[Any]) -> tuple[EquityPoint, ...]:
    """Project equity record mappings handed to ``build_report_model`` as points.

    The records are parsed, not held to the record contract; that contract
    lives with ``ArtifactEquityColumns``, which a published stream passes.

    The optional observations are absent, not zero, when a producer never wrote
    them: an older artifact marked no intrabar range and banked no separately
    tracked capital, and a metric that reads a missing field as `0` would report
    a total drawdown out of thin air.
    """

    if not payload:
        raise SpecValidationError("run artifact v1 equity must not be empty")
    points: list[EquityPoint] = []
    for index, value in enumerate(payload):
        record = _require_mapping(value, f"run artifact equity item {index}")
        points.append(
            EquityPoint(
                timestamp=_parse_utc(
                    record["timestamp"],
                    f"run artifact equity item {index} timestamp",
                ),
                equity=record["equity"],
                min_equity=record.get("min_equity"),
                realized_equity=record.get("realized_equity"),
            )
        )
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
            raise SpecValidationError("run artifact v1 trade IDs must be strictly ordered")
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
                initial_quantity=_optional_number(
                    record.get("initial_quantity"),
                    "trade initial_quantity",
                ),
                initial_entry_price=_optional_number(
                    record.get("initial_entry_price"),
                    "trade initial_entry_price",
                ),
                initial_stop_loss=_optional_number(
                    record.get("initial_stop_loss"),
                    "trade initial_stop_loss",
                ),
                entry_execution_price=_optional_number(
                    record.get("entry_execution_price"),
                    "trade entry_execution_price",
                ),
                funding=_optional_number(record.get("funding"), "trade funding"),
            )
        )
    return tuple(trades)


def _read_v1_orders(payload: list[Any]) -> tuple[OrderRecord, ...]:
    orders: list[OrderRecord] = []
    previous_id: str | None = None
    for index, value in enumerate(payload):
        record = _require_mapping(value, f"run artifact orders item {index}")
        event_id = _require_string(record.get("event_id"), "order event_id")
        if previous_id is not None and event_id <= previous_id:
            raise SpecValidationError("run artifact v1 order event IDs must be strictly ordered")
        previous_id = event_id
        orders.append(
            OrderRecord(
                event_id=event_id,
                trade_id=_optional_string(record.get("trade_id")),
                timestamp=_parse_utc(record.get("timestamp"), "order timestamp"),
                effect=_optional_string(record.get("effect")),
                requested_price=_optional_number(
                    record.get("requested_price"),
                    "order requested_price",
                ),
                fill_price=_optional_number(record.get("fill_price"), "order fill_price"),
                quantity=_optional_number(record.get("quantity"), "order quantity"),
                realized_pnl=_optional_number(
                    record.get("realized_pnl"),
                    "order realized_pnl",
                ),
                commission=_optional_number(
                    record.get("commission", record.get("account_commission")),
                    "order commission",
                ),
                slippage=_optional_number(record.get("slippage"), "order slippage"),
            )
        )
    return tuple(orders)


def _read_v1_costs(payload: list[Any]) -> tuple[CostRecord, ...]:
    """Project the canonical cost ledger, mirroring the accounting cost event."""

    records: list[CostRecord] = []
    for index, value in enumerate(payload):
        label = f"run artifact costs item {index}"
        record = _require_mapping(value, label)
        component = _require_string(record.get("component"), f"{label} component")
        if component not in _COST_COMPONENTS:
            raise SpecValidationError(f"{label} component must be commission, slippage, or funding")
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


def canonical_json_bytes(value: object) -> bytes:
    """The one strict-JSON byte form this package fingerprints and compares.

    Sorted keys and no incidental whitespace make the bytes a function of the
    value rather than of how it was built, which is what lets a digest of them
    mean anything. A second spelling of "canonical" would give two digests for
    one document.
    """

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


def _require_mapping(value: object, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or not all(type(key) is str for key in value):
        raise SpecValidationError(f"{label} must be an object")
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
    if type(value) not in {int, float}:
        raise SpecValidationError(f"{label} must be a finite number")
    number = cast(int | float, value)
    if not math.isfinite(number):
        raise SpecValidationError(f"{label} must be a finite number")
    return number


def _require_positive_number(value: object, label: str) -> int | float:
    number = _require_finite_number(value, label)
    if number <= 0:
        raise SpecValidationError(f"{label} must be greater than zero")
    return number


__all__ = [
    "ArtifactReader",
    "CanonicalReportModel",
    "CostRecord",
    "DatasetAvailability",
    "DatasetState",
    "EquityColumns",
    "EquityPoint",
    "GenericReport",
    "LiquidationRecord",
    "ReportBenchmark",
    "ReportDefinition",
    "ReportDefinitionRegistry",
    "ReportMetric",
    "ReportMetricValue",
    "ReportSourceIdentity",
    "TradeResult",
]

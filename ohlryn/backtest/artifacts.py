"""Immutable run provenance, strict serialization, and accumulating local storage."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import stat
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast

from ohlryn import __version__
from ohlryn.backtest._validation import (
    SpecValidationError,
    _require_bounded_integer,
    _require_exact_utf8_string,
    _require_nesting_depth,
    _require_stable_key,
    require_utc_datetime,
)
from ohlryn.backtest.artifact_equity import (
    EQUITY_PARQUET_MEDIA_TYPE,
    ArtifactEquityColumns,
    encode_equity_parquet,
)
from ohlryn.backtest.artifact_records import encode_records_parquet
from ohlryn.backtest.spec import RunSpec, SpecProvenance

if TYPE_CHECKING:
    from ohlryn.backtest.report_chart_data import ChartData

_RUN_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_FINGERPRINT_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
_GIT_REF_PATTERN = re.compile(r"[0-9a-f]{40}\Z")
#: Set by a Q1 capsule launcher (``ohlryn/deployment/_host.py``) before the
#: engine ever imports; absent when the process runs outside a materialized
#: release, which is exactly when this run cannot carry a build attestation.
_CAPSULE_DIGEST_ENV = "OHLRYN_RUNTIME_CAPSULE_DIGEST"
_GIT_REF_ENV = "OHLRYN_RUNTIME_GIT_REF"
_WHEEL_SHA256_ENV = "OHLRYN_RUNTIME_WHEEL_SHA256"
_DATASET_NAMES = ("trades", "equity", "orders", "costs", "liquidations")
# The datasets carried as records; equity is carried as columns.
_RECORD_DATASET_NAMES = tuple(name for name in _DATASET_NAMES if name != "equity")
# Every dataset is one Parquet file: equity from its columns, the others from
# their records.
_DATASET_PATHS = {name: f"data/{name}.parquet" for name in _DATASET_NAMES}
_PARQUET_MEDIA_TYPE = EQUITY_PARQUET_MEDIA_TYPE
_ORDERING_KEYS = {
    "trades": "trade_id",
    "equity": "timestamp",
    "orders": "event_id",
    "costs": "event_id",
    "liquidations": "event_id",
}
_CONTENT_FINGERPRINT_DOMAIN = b"ohlryn.run-artifact.v1\0"
_LOCK_FILENAME = ".ohlryn-run-artifacts.lock"

try:
    import fcntl
except ImportError:  # pragma: no cover - exercised only on unsupported platforms.
    fcntl = None  # type: ignore[assignment]


@dataclass(frozen=True)
class BackendIdentity:
    """Implementation that executed a run, separate from Ohlryn's format version."""

    name: str
    version: str

    def __post_init__(self) -> None:
        _require_nonempty_exact_string(self.name, "backend name")
        _require_nonempty_exact_string(self.version, "backend version")


@dataclass(frozen=True)
class BuildAttestation:
    """Exact engine identity a Q1 capsule launcher pinned this process to.

    A package version string is a label a maintainer chose, not a build: two
    engines tagged the same version can differ in every byte. This is the
    identity the launcher verified against the sealed capsule -- the Git
    commit, the exact wheel bytes, and the capsule digest that also covers the
    dependency graph -- so a live order gate can require the same exact build
    rather than the same label.
    """

    capsule_digest: str
    git_ref: str
    wheel_sha256: str

    def __post_init__(self) -> None:
        if not (
            isinstance(self.capsule_digest, str)
            and _FINGERPRINT_PATTERN.fullmatch(self.capsule_digest)
        ):
            raise SpecValidationError(
                "build attestation capsule_digest must be a sha256 hex digest"
            )
        if not (isinstance(self.git_ref, str) and _GIT_REF_PATTERN.fullmatch(self.git_ref)):
            raise SpecValidationError("build attestation git_ref must be a 40-hex git commit")
        if not (
            isinstance(self.wheel_sha256, str) and _FINGERPRINT_PATTERN.fullmatch(self.wheel_sha256)
        ):
            raise SpecValidationError("build attestation wheel_sha256 must be a sha256 hex digest")


def current_build_attestation() -> BuildAttestation | None:
    """Return this process's build attestation, or ``None`` outside a capsule.

    All three variables come from the same launcher write
    (``ohlryn/deployment/_host.py:_launch``), so a process either has all of
    them or none. Any other combination means something between the launcher
    and this call tampered with, cleared, or partially forwarded the
    environment, which is refused rather than treated as "no attestation".
    """

    env_names = (_CAPSULE_DIGEST_ENV, _GIT_REF_ENV, _WHEEL_SHA256_ENV)
    values = {name: os.environ.get(name) for name in env_names}
    present = {name: value for name, value in values.items() if value}
    if not present:
        return None
    if len(present) != len(values):
        missing = ", ".join(sorted(set(values) - set(present)))
        raise SpecValidationError(
            f"process carries a partial build attestation environment; missing {missing}"
        )
    return BuildAttestation(
        capsule_digest=values[_CAPSULE_DIGEST_ENV] or "",
        git_ref=values[_GIT_REF_ENV] or "",
        wheel_sha256=values[_WHEEL_SHA256_ENV] or "",
    )


@dataclass(frozen=True)
class RunManifest:
    """Complete immutable provenance required to reproduce one backtest run."""

    run_id: str
    created_at: datetime
    spec: RunSpec
    strategy_fingerprints: Mapping[str, str]
    data_fingerprints: Mapping[str, str]
    # A strategy that runs on a parameter schedule takes its values from a
    # document the config only references by name, so the reference alone would
    # attest a run whose parameters it cannot reconstruct. Only scheduled
    # strategies appear here; an unscheduled run carries an empty mapping.
    schedule_fingerprints: Mapping[str, str] = field(default_factory=dict)
    # The file location is provenance, while schedule_fingerprints identify the
    # values actually used. This optional receipt leaves older manifests valid.
    schedule_sources: Mapping[str, Mapping[str, str | None]] = field(default_factory=dict)
    # Non-price series are an optional axis, so only a run that declared one
    # carries provenance for it. The serialized manifest omits the field
    # entirely when this is empty, which is what keeps a run that never opened
    # the axis byte-identical to the same run before the axis existed.
    series_fingerprints: Mapping[str, str] = field(default_factory=dict)
    # Native input declarations needed to reconstruct the producer digest without
    # importing strategy code. Omitted for historical and Python artifacts.
    price_inputs: Sequence[Mapping[str, Any]] = field(default_factory=tuple, kw_only=True)
    # Which source layers a source-layered view was read from, keyed by
    # "SYMBOL:segment": each layer's path, sha256 and the rows it contributed,
    # what filling layers disagreed about, and how the bars were adjusted.
    # Omitted for a run that named no sources, which keeps it byte-identical.
    input_sources: Mapping[str, Any] = field(default_factory=dict, kw_only=True)
    # The sessions an instrument's session candles were not built for, because
    # the finer candles they come from were incomplete there: instrument id ->
    # ISO session dates. Omitted when none were, which keeps a run byte-identical.
    missing_sessions: Mapping[str, Sequence[str]] = field(default_factory=dict, kw_only=True)
    # Absence preserves the v1 built-in Python representation byte for byte.
    # External producers must name themselves; this field is content-hashed.
    backend: BackendIdentity | None = None
    # Absent for a run that never executed inside a materialized capsule --
    # today's ordinary `ohlryn backtest` and compatibility-mode deploys. Present
    # only when a Q1 launcher pinned this process to one exact build.
    build_attestation: BuildAttestation | None = None
    engine_version: str = field(init=False, default=__version__)
    spec_fingerprint: str = field(init=False)
    reporting_currency: str = field(init=False)

    def __post_init__(self) -> None:
        if self.backend is not None and type(self.backend) is not BackendIdentity:
            raise SpecValidationError("run manifest backend must be a BackendIdentity")
        if (
            self.build_attestation is not None
            and type(self.build_attestation) is not BuildAttestation
        ):
            raise SpecValidationError("run manifest build_attestation must be a BuildAttestation")
        run_id = _require_run_id(self.run_id)
        created_at = require_utc_datetime(self.created_at, "run manifest created_at")
        spec = _copy_spec(self.spec)
        strategy_fingerprints = _copy_fingerprint_mapping(
            self.strategy_fingerprints,
            "run manifest strategy_fingerprints",
            require_nonempty=True,
        )
        data_fingerprints = _copy_fingerprint_mapping(
            self.data_fingerprints,
            "run manifest data_fingerprints",
        )
        schedule_fingerprints = _copy_fingerprint_mapping(
            self.schedule_fingerprints,
            "run manifest schedule_fingerprints",
        )
        schedule_sources = _freeze_json(self.schedule_sources, "run manifest schedule_sources")
        if not isinstance(schedule_sources, Mapping):
            raise SpecValidationError("run manifest schedule_sources must be an object")
        if not set(schedule_sources) <= set(schedule_fingerprints):
            raise SpecValidationError(
                "run manifest schedule_sources keys must name scheduled strategies"
            )
        for source in schedule_sources.values():
            if not isinstance(source, Mapping) or set(source) != {"source", "path", "content_hash"}:
                raise SpecValidationError(
                    "run manifest schedule source must contain source, path and content_hash"
                )
            if source["source"] not in {"inline", "default_file", "file"}:
                raise SpecValidationError("run manifest schedule source is unknown")
            if source["path"] is not None and type(source["path"]) is not str:
                raise SpecValidationError("run manifest schedule source path must be text or null")
            digest = source["content_hash"]
            if (
                type(digest) is not str
                or len(digest) != 64
                or any(c not in "0123456789abcdef" for c in digest)
            ):
                raise SpecValidationError(
                    "run manifest schedule source content_hash must be sha256"
                )
        series_fingerprints = _copy_fingerprint_mapping(
            self.series_fingerprints,
            "run manifest series_fingerprints",
        )
        price_inputs = _freeze_price_inputs(self.price_inputs)
        input_sources = _freeze_json(self.input_sources, "run manifest input_sources")
        if not isinstance(input_sources, Mapping):
            raise SpecValidationError("run manifest input_sources must be an object")
        missing_sessions = _freeze_json(self.missing_sessions, "run manifest missing_sessions")
        if not isinstance(missing_sessions, Mapping) or any(
            not isinstance(dates, tuple) or not all(isinstance(day, str) for day in dates)
            for dates in missing_sessions.values()
        ):
            raise SpecValidationError(
                "run manifest missing_sessions must map instruments to session dates"
            )
        _validate_provenance_coverage(
            spec,
            strategy_fingerprints,
            data_fingerprints,
            schedule_fingerprints,
        )

        object.__setattr__(self, "run_id", run_id)
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "spec", spec)
        object.__setattr__(self, "strategy_fingerprints", strategy_fingerprints)
        object.__setattr__(self, "data_fingerprints", data_fingerprints)
        object.__setattr__(self, "schedule_fingerprints", schedule_fingerprints)
        object.__setattr__(self, "schedule_sources", schedule_sources)
        object.__setattr__(self, "series_fingerprints", series_fingerprints)
        object.__setattr__(self, "price_inputs", price_inputs)
        object.__setattr__(self, "input_sources", input_sources)
        object.__setattr__(self, "missing_sessions", missing_sessions)
        object.__setattr__(self, "spec_fingerprint", spec.fingerprint())
        # Asked of the spec once, here, and written into the artifact. The
        # reader used to reach into `spec.account.settlement_currency` for it,
        # which is only there on a candle spec -- so it had to revive the spec
        # as a `BacktestSpec` to reach it, and an allocation run could not be
        # read at all. Recorded as a fact instead of derived by a reader that
        # would have to know which engine wrote this.
        object.__setattr__(self, "reporting_currency", spec.reporting_currency)

    @property
    def spec_snapshot(self) -> Mapping[str, Any]:
        """Return a fresh detached immutable canonical config snapshot."""

        return self.spec.snapshot()


class ArtifactDatasetState(StrEnum):
    """Persisted availability of one canonical raw dataset."""

    PRESENT = "present"
    NOT_APPLICABLE = "not_applicable"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class ArtifactDataset:
    """Detached raw records plus explicit persisted availability."""

    state: ArtifactDatasetState
    records: tuple[Mapping[str, Any], ...] = ()
    reason: str | None = None

    def __post_init__(self) -> None:
        if type(self.state) is not ArtifactDatasetState:
            raise SpecValidationError(
                "artifact dataset state must be an exact ArtifactDatasetState"
            )
        records = _freeze_record_sequence(self.records, "artifact dataset records")
        if self.state is ArtifactDatasetState.PRESENT:
            if self.reason is not None:
                raise SpecValidationError("present artifact dataset must not have a reason")
        else:
            if records:
                raise SpecValidationError("non-present artifact dataset must not contain records")
            reason = _require_nonempty_exact_string(
                self.reason,
                "non-present artifact dataset reason",
            )
            object.__setattr__(self, "reason", reason)
        object.__setattr__(self, "records", records)

    @classmethod
    def present(cls, records: Sequence[Mapping[str, Any]]) -> ArtifactDataset:
        # Pass records through untouched: coercing here would turn a mapping or
        # a string into a silently valid record sequence and defeat the array
        # check that __post_init__ is responsible for.
        return cls(
            ArtifactDatasetState.PRESENT,
            cast(tuple[Mapping[str, Any], ...], records),
        )

    @classmethod
    def not_applicable(cls, reason: str) -> ArtifactDataset:
        return cls(ArtifactDatasetState.NOT_APPLICABLE, reason=reason)

    @classmethod
    def unavailable(cls, reason: str) -> ArtifactDataset:
        return cls(ArtifactDatasetState.UNAVAILABLE, reason=reason)


@dataclass(frozen=True)
class RunArtifact:
    """One detached manifest plus canonical raw datasets.

    ``equity`` is always present and never empty, so it is not an
    ``ArtifactDataset`` but the stream itself, as ``ArtifactEquityColumns``.
    Every other dataset is an ``ArtifactDataset``, so the availability
    vocabulary applies uniformly: a present but empty dataset stays distinct
    from one that was never produced. ``trades`` must be present because the
    canonical layout requires it; the others may declare why they are absent.
    """

    manifest: RunManifest
    trades: ArtifactDataset
    equity: ArtifactEquityColumns
    costs: ArtifactDataset = field(
        default_factory=lambda: ArtifactDataset.unavailable("v1-cost-ledger-unavailable")
    )
    liquidations: ArtifactDataset = field(
        default_factory=lambda: ArtifactDataset.unavailable("v1-liquidation-events-unavailable")
    )
    orders: ArtifactDataset = field(
        default_factory=lambda: ArtifactDataset.unavailable("v1-order-stream-unavailable")
    )

    report_charts: Sequence[ChartData] = field(default_factory=tuple, kw_only=True)

    def __post_init__(self) -> None:
        if type(self.manifest) is not RunManifest:
            raise SpecValidationError("run artifact manifest must be an exact RunManifest")
        object.__setattr__(self, "manifest", _copy_manifest(self.manifest))
        # Validated in full at construction and immutable since.
        if type(self.equity) is not ArtifactEquityColumns:
            raise SpecValidationError("run artifact equity must be an exact ArtifactEquityColumns")
        for name in _RECORD_DATASET_NAMES:
            dataset = getattr(self, name)
            if type(dataset) is not ArtifactDataset:
                raise SpecValidationError(f"run artifact {name} must be an exact ArtifactDataset")
            # The exact-type check above guarantees an already-frozen dataset,
            # so validate in place rather than paying another deep-freeze pass
            # over every record on each publish.
            if dataset.state is ArtifactDatasetState.PRESENT:
                _validate_dataset_records(name, dataset.records)
        if self.trades.state is not ArtifactDatasetState.PRESENT:
            raise SpecValidationError("run artifact trades dataset must be present")
        from ohlryn.backtest.report_chart_data import ChartData

        charts = tuple(self.report_charts)
        for chart in charts:
            if type(chart) is not ChartData:
                raise SpecValidationError("run artifact chart must be exact ChartData")
            if (
                chart.strategy_id not in self.manifest.strategy_fingerprints
                or chart.pair not in self.manifest.data_fingerprints
            ):
                raise SpecValidationError("chart frame has no canonical strategy/input receipt")
        object.__setattr__(self, "report_charts", charts)

    def serialized_files(self) -> Mapping[str, bytes]:
        """Return the canonical manifest and raw dataset payloads."""

        manifest_payload = {
            "run_id": self.manifest.run_id,
            "created_at": _format_utc(self.manifest.created_at),
            "engine_version": self.manifest.engine_version,
            "spec": _thaw_json(self.manifest.spec_snapshot),
            "spec_fingerprint": self.manifest.spec_fingerprint,
            "reporting_currency": self.manifest.reporting_currency,
            "strategy_fingerprints": _thaw_json(self.manifest.strategy_fingerprints),
            "data_fingerprints": _thaw_json(self.manifest.data_fingerprints),
            "schedule_fingerprints": _thaw_json(self.manifest.schedule_fingerprints),
            **(
                {"schedule_sources": _thaw_json(self.manifest.schedule_sources)}
                if self.manifest.schedule_sources
                else {}
            ),
            **(
                {
                    "backend": {
                        "name": self.manifest.backend.name,
                        "version": self.manifest.backend.version,
                    }
                }
                if self.manifest.backend is not None
                else {}
            ),
            **(
                {"price_inputs": _thaw_json(self.manifest.price_inputs)}
                if self.manifest.price_inputs
                else {}
            ),
            **(
                {"series_fingerprints": _thaw_json(self.manifest.series_fingerprints)}
                if self.manifest.series_fingerprints
                else {}
            ),
            **(
                {"input_sources": _thaw_json(self.manifest.input_sources)}
                if self.manifest.input_sources
                else {}
            ),
            **(
                {"missing_sessions": _thaw_json(self.manifest.missing_sessions)}
                if self.manifest.missing_sessions
                else {}
            ),
            **(
                {
                    "build_attestation": {
                        "capsule_digest": self.manifest.build_attestation.capsule_digest,
                        "git_ref": self.manifest.build_attestation.git_ref,
                        "wheel_sha256": self.manifest.build_attestation.wheel_sha256,
                    }
                }
                if self.manifest.build_attestation is not None
                else {}
            ),
        }
        files: dict[str, bytes] = {}
        descriptors: dict[str, dict[str, object]] = {}
        for name in _DATASET_NAMES:
            if name == "equity":
                payload = encode_equity_parquet(self.equity)
                files[_DATASET_PATHS[name]] = payload
                descriptors[name] = _present_descriptor(
                    name, _PARQUET_MEDIA_TYPE, payload, len(self.equity)
                )
                continue
            dataset: ArtifactDataset = getattr(self, name)
            if dataset.state is ArtifactDatasetState.PRESENT:
                payload = encode_records_parquet(dataset.records, ordering_key=_ORDERING_KEYS[name])
                files[_DATASET_PATHS[name]] = payload
                descriptors[name] = _present_descriptor(
                    name, _PARQUET_MEDIA_TYPE, payload, len(dataset.records)
                )
            else:
                descriptors[name] = {
                    "availability": dataset.state,
                    "reason": dataset.reason,
                }
        if self.report_charts:
            chart_descriptors = []
            for chart in self.report_charts:
                payload = chart.encoded()
                descriptor = chart.descriptor(payload)
                if descriptor["path"] in files:
                    raise SpecValidationError("duplicate chart frame")
                files[descriptor["path"]] = payload
                chart_descriptors.append(descriptor)
            manifest_payload["chart_frames"] = chart_descriptors
        manifest_payload["datasets"] = descriptors
        manifest_payload["artifact_content_fingerprint"] = _compute_artifact_content_fingerprint(
            manifest_payload
        )
        return MappingProxyType(
            {
                "manifest.json": _strict_json_bytes(manifest_payload),
                **files,
            }
        )


def _present_descriptor(
    name: str, media_type: str, payload: bytes, row_count: int
) -> dict[str, object]:
    return {
        "availability": ArtifactDatasetState.PRESENT,
        "path": _DATASET_PATHS[name],
        "media_type": media_type,
        "sha256": hashlib.sha256(payload).hexdigest(),
        "row_count": row_count,
        "ordering_key": _ORDERING_KEYS[name],
    }


class LocalRunArtifactStore:
    """Atomically publish immutable run directories for cooperating POSIX writers."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(root)

    def write(self, artifact: RunArtifact) -> Path:
        """Write one new run directory and return its final path without overwriting."""

        if type(artifact) is not RunArtifact:
            raise SpecValidationError("local run artifact store requires an exact RunArtifact")
        # Rebuilt so a subclass cannot smuggle state past validation. Every
        # dataset is carried by name: listing them here positionally once
        # dropped a stream the caller had published, and the artifact still
        # looked valid without it.
        artifact = RunArtifact(
            artifact.manifest,
            **{name: getattr(artifact, name) for name in _DATASET_NAMES},
            report_charts=artifact.report_charts,
        )
        files = artifact.serialized_files()
        root = self.root
        root_fd = _open_store_root(root)
        temp_name: str | None = None
        temp_fd: int | None = None
        try:
            temp_name, temp_fd = _create_temp_directory(root_fd, artifact.manifest.run_id)
            _write_artifact_tree(temp_fd, files)
            os.fsync(temp_fd)
            os.close(temp_fd)
            temp_fd = None
            with _exclusive_store_reservation(root_fd):
                if _entry_exists(root_fd, artifact.manifest.run_id):
                    raise FileExistsError(
                        f"run artifact already exists: {root / artifact.manifest.run_id}"
                    )
                _publish_directory(root_fd, temp_name, artifact.manifest.run_id)
                temp_name = None
        except BaseException:
            if temp_fd is not None:
                os.close(temp_fd)
            if temp_name is not None:
                _cleanup_temp_directory(root_fd, temp_name)
            raise
        finally:
            os.close(root_fd)
        return root / artifact.manifest.run_id


def _copy_manifest(value: RunManifest) -> RunManifest:
    return RunManifest(
        run_id=value.run_id,
        created_at=value.created_at,
        spec=value.spec,
        strategy_fingerprints=value.strategy_fingerprints,
        data_fingerprints=value.data_fingerprints,
        schedule_fingerprints=value.schedule_fingerprints,
        schedule_sources=value.schedule_sources,
        series_fingerprints=value.series_fingerprints,
        price_inputs=value.price_inputs,
        input_sources=value.input_sources,
        missing_sessions=value.missing_sessions,
        backend=value.backend,
        build_attestation=value.build_attestation,
    )


def _copy_spec(value: object) -> RunSpec:
    """Detach whatever spec this manifest attests, whichever engine produced it.

    It used to be `type(value) is not BacktestSpec`, which was true of every
    run there was. An allocation run is also a run -- it has a strategy, a
    universe, a period and a result worth attesting -- and it has no
    `BacktestSpec` to offer. What the manifest actually needs from a spec is
    the four things `RunSpec` declares, so that is what is asked for.

    **This is structural now, and a name check alone would not be enough.**
    `isinstance` against a `runtime_checkable` Protocol only asks whether four
    attributes exist, so on its own it would admit any object carrying those
    names and store whatever its `copy()` happened to return. Two further
    checks are what make the gate mean something: the copy has to be the same
    type as the original, which is the round trip the artifact depends on, and
    `provenance()` has to answer with the declared record rather than with
    whatever it likes -- otherwise `_validate_provenance_coverage` fails later
    on an attribute it cannot find, naming the wrong problem.

    What ultimately attests the run is not this gate but that coverage check:
    it holds the spec's declared ids against what the engine actually
    fingerprinted. This function only guarantees it has something to ask.
    """

    if not isinstance(value, RunSpec):
        raise SpecValidationError(
            "run manifest spec must answer fingerprint, snapshot, copy and provenance"
        )
    if not isinstance(value.provenance(), SpecProvenance):
        raise SpecValidationError("run manifest spec must declare provenance as SpecProvenance")
    copied = value.copy()
    if type(copied) is not type(value):
        raise SpecValidationError(
            f"run manifest spec copy must be the same type as the spec: "
            f"{type(value).__name__} copied to {type(copied).__name__}"
        )
    return copied


def _validate_provenance_coverage(
    spec: RunSpec,
    strategy_fingerprints: Mapping[str, str],
    data_fingerprints: Mapping[str, str],
    schedule_fingerprints: Mapping[str, str],
) -> None:
    provenance = spec.provenance()
    strategy_ids: list[str] = []
    for strategy_id in provenance.strategy_ids:
        checked = _require_stable_key(strategy_id, "strategy payload id")
        if checked in strategy_ids:
            raise SpecValidationError(f"duplicate strategy id: {checked}")
        strategy_ids.append(checked)
    if set(strategy_fingerprints) != set(strategy_ids):
        raise SpecValidationError(
            "run manifest strategy_fingerprints keys must exactly match strategy ids"
        )

    instrument_ids = set(provenance.data_ids)
    if set(data_fingerprints) != instrument_ids:
        raise SpecValidationError(
            "run manifest data_fingerprints keys must exactly match instrument ids"
        )
    # Only some strategies carry a schedule, so this is a subset rather than an
    # exact match; every key still has to name a strategy this run declared.
    if not set(schedule_fingerprints) <= set(strategy_ids):
        raise SpecValidationError(
            "run manifest schedule_fingerprints keys must name declared strategies"
        )


def _freeze_price_inputs(value: object) -> tuple[Mapping[str, Any], ...]:
    """Validate the optional native read declaration, then detach/freeze it."""
    from ohlryn.timeframes import parse_timeframe

    inputs = _freeze_json(value, "run manifest price_inputs")
    if not isinstance(inputs, tuple):
        raise SpecValidationError("run manifest price_inputs must be an array")
    seen: set[tuple[str, str]] = set()
    for entry in inputs:
        required = {"strategy_id", "instrument_ids", "resampled_timeframes", "auxiliary_series"}
        if not isinstance(entry, Mapping) or set(entry) - {"window"} != required:
            raise SpecValidationError("run manifest price input has invalid declaration fields")
        _require_nonempty_exact_string(entry["strategy_id"], "price input strategy_id")
        for name in ("instrument_ids", "resampled_timeframes", "auxiliary_series"):
            values = entry[name]
            if not isinstance(values, tuple):
                raise SpecValidationError(f"price input {name} must be an array")
            for item in values:
                _require_nonempty_exact_string(item, f"price input {name}")
                if name == "resampled_timeframes":
                    parse_timeframe(item)
            if len(set(values)) != len(values):
                raise SpecValidationError(f"price input {name} contains duplicates")
        for pair in entry["instrument_ids"]:
            key = (entry["strategy_id"], pair)
            if key in seen:
                raise SpecValidationError("price input repeats a strategy/instrument")
            seen.add(key)
        if "window" in entry:
            window = entry["window"]
            if not isinstance(window, Mapping) or set(window) != {"start", "end", "history_start"}:
                raise SpecValidationError("price input window is invalid")
            moments = {}
            for name, timestamp in window.items():
                _require_nonempty_exact_string(timestamp, "price input window timestamp")
                moments[name] = require_utc_datetime(
                    datetime.fromisoformat(timestamp), "price input window"
                )
            if not moments["history_start"] <= moments["start"] <= moments["end"]:
                raise SpecValidationError("price input window is not ordered")
    return cast(tuple[Mapping[str, Any], ...], inputs)


def _copy_fingerprint_mapping(
    value: object,
    label: str,
    *,
    require_nonempty: bool = False,
) -> Mapping[str, str]:
    if not isinstance(value, Mapping):
        raise SpecValidationError(f"{label} must be an object")
    copied: dict[str, str] = {}
    for key, fingerprint in value.items():
        canonical_key = _require_stable_key(key, f"{label} key")
        if canonical_key in copied:
            raise SpecValidationError(f"{label} contains duplicate key: {canonical_key}")
        if type(fingerprint) is not str or not _FINGERPRINT_PATTERN.fullmatch(fingerprint):
            raise SpecValidationError(f"{label} values must be lowercase SHA-256 fingerprints")
        copied[canonical_key] = fingerprint
    if require_nonempty and not copied:
        raise SpecValidationError(f"{label} must contain at least one fingerprint")
    return MappingProxyType(dict(sorted(copied.items())))


def _freeze_root_mapping(value: object, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise SpecValidationError(f"{label} must be an object")
    frozen = _freeze_json(value, label)
    if not isinstance(frozen, Mapping):
        raise AssertionError("frozen root mapping must remain a mapping")
    return frozen


def _freeze_record_sequence(value: object, label: str) -> tuple[Mapping[str, Any], ...]:
    if not isinstance(value, (list, tuple)):
        raise SpecValidationError(f"{label} must be an array")
    _require_nesting_depth(1)
    active: set[int] = set()
    _enter_json_container(value, active, label)
    try:
        records = []
        for index, record in enumerate(value):
            if not isinstance(record, Mapping):
                raise SpecValidationError(f"{label} item {index} must be an object")
            frozen = _freeze_json(record, f"{label} item {index}", active, 1)
            if not isinstance(frozen, Mapping):
                raise AssertionError("frozen record must remain a mapping")
            records.append(frozen)
        return tuple(records)
    finally:
        active.remove(id(value))


def _validate_dataset_records(
    name: str,
    records: Sequence[Mapping[str, Any]],
) -> None:
    ordering_key = _ORDERING_KEYS[name]
    previous: str | None = None
    for index, record in enumerate(records):
        value = _require_stable_key(
            record.get(ordering_key),
            f"run artifact {name} record {index} {ordering_key}",
        )
        if previous is not None and value <= previous:
            raise SpecValidationError(
                f"run artifact {name} records require strictly increasing {ordering_key}"
            )
        previous = value


def _freeze_json(
    value: object,
    label: str,
    active_containers: set[int] | None = None,
    parent_depth: int = 0,
) -> object:
    active = active_containers if active_containers is not None else set()
    if isinstance(value, Mapping):
        depth = parent_depth + 1
        _require_nesting_depth(depth)
        _enter_json_container(value, active, label)
        try:
            result: dict[str, object] = {}
            for key, item in value.items():
                if type(key) is not str:
                    raise SpecValidationError(f"{label} JSON object keys must be exact strings")
                key = _require_exact_utf8_string(key, f"{label} JSON object key")
                if key in result:
                    raise SpecValidationError(f"{label} contains duplicate JSON key: {key}")
                result[key] = _freeze_json(item, label, active, depth)
            return MappingProxyType(result)
        finally:
            active.remove(id(value))
    if isinstance(value, (list, tuple)):
        depth = parent_depth + 1
        _require_nesting_depth(depth)
        _enter_json_container(value, active, label)
        try:
            return tuple(_freeze_json(item, label, active, depth) for item in value)
        finally:
            active.remove(id(value))
    if type(value) is int:
        return _require_bounded_integer(value, f"{label} JSON integer")
    if type(value) is float:
        if not math.isfinite(value):
            raise SpecValidationError(f"{label} JSON numbers must be finite")
        return value
    if type(value) is str:
        return _require_exact_utf8_string(value, f"{label} JSON string value")
    if value is None or type(value) is bool:
        return value
    raise SpecValidationError(
        f"{label} values must be strict JSON null, bool, string, number, object, or array"
    )


def _enter_json_container(value: object, active: set[int], label: str) -> None:
    identity = id(value)
    if identity in active:
        raise SpecValidationError(f"{label} contains a cyclic JSON container")
    active.add(identity)


def _thaw_json(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _thaw_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw_json(item) for item in value]
    return value


def _strict_json_bytes(value: object) -> bytes:
    plain = _thaw_json(value)
    try:
        return (
            json.dumps(
                plain,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            ).encode("utf-8")
            + b"\n"
        )
    except (TypeError, ValueError, UnicodeEncodeError, RecursionError) as exc:
        raise SpecValidationError("run artifact JSON serialization failed") from exc


def _compute_artifact_content_fingerprint(manifest: Mapping[str, Any]) -> str:
    payload = dict(manifest)
    payload.pop("artifact_content_fingerprint", None)
    digest = hashlib.sha256()
    digest.update(_CONTENT_FINGERPRINT_DOMAIN)
    digest.update(_strict_json_bytes(payload))
    return digest.hexdigest()


def _format_utc(value: datetime) -> str:
    return (
        f"{value.year:04d}-{value.month:02d}-{value.day:02d}T"
        f"{value.hour:02d}:{value.minute:02d}:{value.second:02d}."
        f"{value.microsecond:06d}Z"
    )


def _require_run_id(value: object) -> str:
    if type(value) is not str or value in {".", ".."} or not _RUN_ID_PATTERN.fullmatch(value):
        raise SpecValidationError(
            "run manifest run_id must be 1-128 safe ASCII letters, digits, dot, underscore, "
            "or hyphen and must not be dot or dot-dot"
        )
    return value


def _require_nonempty_exact_string(value: object, label: str) -> str:
    try:
        return _require_exact_utf8_string(
            value,
            label,
            nonempty=True,
            trimmed=True,
            control_free=True,
        )
    except SpecValidationError as exc:
        if (
            type(value) is not str
            or not value
            or (isinstance(value, str) and value != value.strip())
        ):
            raise SpecValidationError(f"{label} must be a non-empty exact trimmed string") from exc
        raise


def _open_store_root(root: Path) -> int:
    dir_fd_functions = {os.mkdir, os.open, os.rename, os.rmdir, os.stat, os.unlink}
    if (
        os.name != "posix"
        or fcntl is None
        or not hasattr(os, "O_DIRECTORY")
        or not hasattr(os, "O_NOFOLLOW")
        or not dir_fd_functions.issubset(os.supports_dir_fd)
        or os.stat not in os.supports_follow_symlinks
    ):
        raise RuntimeError("LocalRunArtifactStore requires POSIX directory-FD and flock support")
    root.mkdir(parents=True, exist_ok=True)
    try:
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        if root.is_symlink():
            raise SpecValidationError(
                "local run artifact store root must not be a symlink"
            ) from exc
        raise
    try:
        if not stat.S_ISDIR(os.fstat(root_fd).st_mode):
            raise NotADirectoryError(root)
    except BaseException:
        os.close(root_fd)
        raise
    return root_fd


def _create_temp_directory(root_fd: int, run_id: str) -> tuple[str, int]:
    for _ in range(100):
        name = f".{run_id}.tmp-{secrets.token_hex(8)}"
        try:
            os.mkdir(name, mode=0o700, dir_fd=root_fd)
        except FileExistsError:
            continue
        try:
            directory_fd = os.open(
                name,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=root_fd,
            )
        except BaseException:
            os.rmdir(name, dir_fd=root_fd)
            raise
        return name, directory_fd
    raise FileExistsError("could not reserve a unique run artifact staging directory")


def _write_bytes(directory_fd: int, filename: str, data: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    file_fd = os.open(filename, flags, 0o600, dir_fd=directory_fd)
    try:
        with os.fdopen(file_fd, "wb", closefd=False) as handle:
            handle.write(data)
            handle.flush()
        os.fsync(file_fd)
    finally:
        os.close(file_fd)


def _write_artifact_tree(directory_fd: int, files: Mapping[str, bytes]) -> None:
    os.mkdir("data", mode=0o700, dir_fd=directory_fd)
    data_fd = os.open(
        "data",
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
        dir_fd=directory_fd,
    )
    try:
        for path, payload in files.items():
            if path.startswith("data/"):
                _write_bytes(data_fd, path.removeprefix("data/"), payload)
        os.fsync(data_fd)
    finally:
        os.close(data_fd)
    _write_bytes(directory_fd, "manifest.json", files["manifest.json"])


@contextmanager
def _exclusive_store_reservation(root_fd: int):
    lock_fd = _open_reservation_file(root_fd)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(lock_fd)


def _open_reservation_file(root_fd: int) -> int:
    create_flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    open_flags = os.O_RDWR | os.O_NOFOLLOW
    for _ in range(100):
        try:
            return os.open(_LOCK_FILENAME, create_flags, 0o600, dir_fd=root_fd)
        except FileExistsError:
            try:
                return os.open(_LOCK_FILENAME, open_flags, dir_fd=root_fd)
            except FileNotFoundError:
                continue
    raise FileNotFoundError("could not open the run artifact store reservation file")


def _entry_exists(root_fd: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=root_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _publish_directory(root_fd: int, source: str, target: str) -> None:
    os.rename(source, target, src_dir_fd=root_fd, dst_dir_fd=root_fd)


def _cleanup_temp_directory(root_fd: int, temp_name: str) -> None:
    try:
        temp_fd = os.open(
            temp_name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=root_fd,
        )
    except FileNotFoundError:
        return
    try:
        try:
            os.unlink("manifest.json", dir_fd=temp_fd)
        except FileNotFoundError:
            pass
        try:
            data_fd = os.open(
                "data",
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=temp_fd,
            )
        except FileNotFoundError:
            data_fd = None
        if data_fd is not None:
            try:
                for path in _DATASET_PATHS.values():
                    try:
                        os.unlink(path.removeprefix("data/"), dir_fd=data_fd)
                    except FileNotFoundError:
                        pass
            finally:
                os.close(data_fd)
            os.rmdir("data", dir_fd=temp_fd)
    finally:
        os.close(temp_fd)
    os.rmdir(temp_name, dir_fd=root_fd)


__all__ = [
    "ArtifactDataset",
    "ArtifactDatasetState",
    "ArtifactEquityColumns",
    "LocalRunArtifactStore",
    "RunArtifact",
    "RunManifest",
]

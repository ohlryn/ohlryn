"""Immutable run provenance, strict serialization, and accumulating local storage."""

from __future__ import annotations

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
from pathlib import Path
from types import MappingProxyType
from typing import Any

import ohlryn.backtest.randomness as _randomness
from ohlryn import __version__
from ohlryn.backtest._validation import (
    SpecValidationError,
    _require_bounded_integer,
    _require_exact_utf8_string,
    _require_nesting_depth,
    _require_stable_key,
    require_utc_datetime,
)
from ohlryn.backtest.spec import BacktestSpec

RUN_ARTIFACT_SCHEMA_VERSION = 1
_RUN_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_FINGERPRINT_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
_ARTIFACT_FILENAMES = ("manifest.json", "report.json", "trades.json", "equity.json")
_LOCK_FILENAME = ".ohlryn-run-artifacts.lock"

try:
    import fcntl
except ImportError:  # pragma: no cover - exercised only on unsupported platforms.
    fcntl = None  # type: ignore[assignment]


@dataclass(frozen=True)
class RunManifest:
    """Complete immutable provenance required to reproduce one backtest run."""

    run_id: str
    created_at: datetime
    build_version: str
    spec: BacktestSpec
    strategy_fingerprints: Mapping[str, str]
    data_fingerprints: Mapping[str, str]
    funding_fingerprints: Mapping[str, str]
    seed: int | None = None
    schema_version: int = field(init=False, default=RUN_ARTIFACT_SCHEMA_VERSION)
    engine_version: str = field(init=False, default=__version__)
    spec_fingerprint: str = field(init=False)

    def __post_init__(self) -> None:
        run_id = _require_run_id(self.run_id)
        created_at = require_utc_datetime(self.created_at, "run manifest created_at")
        build_version = _require_nonempty_exact_string(
            self.build_version,
            "run manifest build_version",
        )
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
        funding_fingerprints = _copy_fingerprint_mapping(
            self.funding_fingerprints,
            "run manifest funding_fingerprints",
        )
        _validate_provenance_coverage(
            spec,
            strategy_fingerprints,
            data_fingerprints,
            funding_fingerprints,
        )
        seed = _randomness.resolve_seed(self.seed)

        object.__setattr__(self, "run_id", run_id)
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "build_version", build_version)
        object.__setattr__(self, "spec", spec)
        object.__setattr__(self, "strategy_fingerprints", strategy_fingerprints)
        object.__setattr__(self, "data_fingerprints", data_fingerprints)
        object.__setattr__(self, "funding_fingerprints", funding_fingerprints)
        object.__setattr__(self, "seed", seed)
        object.__setattr__(self, "spec_fingerprint", spec.fingerprint())

    @property
    def spec_snapshot(self) -> Mapping[str, Any]:
        """Return a fresh detached immutable canonical config snapshot."""

        return self.spec.snapshot()


@dataclass(frozen=True)
class RunArtifact:
    """One detached manifest plus strict report, trade, and equity payloads."""

    manifest: RunManifest
    report: Mapping[str, Any]
    trades: Sequence[Mapping[str, Any]]
    equity: Sequence[Mapping[str, Any]]

    def __post_init__(self) -> None:
        if type(self.manifest) is not RunManifest:
            raise SpecValidationError("run artifact manifest must be an exact RunManifest")
        object.__setattr__(self, "manifest", _copy_manifest(self.manifest))
        object.__setattr__(self, "report", _freeze_root_mapping(self.report, "run report"))
        object.__setattr__(self, "trades", _freeze_record_sequence(self.trades, "run trades"))
        object.__setattr__(self, "equity", _freeze_record_sequence(self.equity, "run equity"))

    def serialized_files(self) -> Mapping[str, bytes]:
        """Return the four exact newline-terminated artifact file payloads."""

        manifest_payload = {
            "schema_version": self.manifest.schema_version,
            "run_id": self.manifest.run_id,
            "created_at": _format_utc(self.manifest.created_at),
            "engine_version": self.manifest.engine_version,
            "build_version": self.manifest.build_version,
            "spec": _thaw_json(self.manifest.spec_snapshot),
            "spec_fingerprint": self.manifest.spec_fingerprint,
            "strategy_fingerprints": _thaw_json(self.manifest.strategy_fingerprints),
            "data_fingerprints": _thaw_json(self.manifest.data_fingerprints),
            "funding_fingerprints": _thaw_json(self.manifest.funding_fingerprints),
            "seed": self.manifest.seed,
        }
        files = {
            "manifest.json": _strict_json_bytes(manifest_payload),
            "report.json": _strict_json_bytes(self.report),
            "trades.json": _strict_json_bytes(self.trades),
            "equity.json": _strict_json_bytes(self.equity),
        }
        return MappingProxyType(files)


class LocalRunArtifactStore:
    """Atomically publish immutable run directories for cooperating POSIX writers."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(root)

    def write(self, artifact: RunArtifact) -> Path:
        """Write one new run directory and return its final path without overwriting."""

        if type(artifact) is not RunArtifact:
            raise SpecValidationError("local run artifact store requires an exact RunArtifact")
        artifact = RunArtifact(
            artifact.manifest,
            artifact.report,
            artifact.trades,
            artifact.equity,
        )
        files = artifact.serialized_files()
        root = self.root
        root_fd = _open_store_root(root)
        temp_name: str | None = None
        temp_fd: int | None = None
        try:
            temp_name, temp_fd = _create_temp_directory(root_fd, artifact.manifest.run_id)
            for filename in _ARTIFACT_FILENAMES:
                _write_bytes(temp_fd, filename, files[filename])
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
        build_version=value.build_version,
        spec=value.spec,
        strategy_fingerprints=value.strategy_fingerprints,
        data_fingerprints=value.data_fingerprints,
        funding_fingerprints=value.funding_fingerprints,
        seed=value.seed,
    )


def _copy_spec(value: object) -> BacktestSpec:
    if type(value) is not BacktestSpec:
        raise SpecValidationError("run manifest spec must be an exact BacktestSpec")
    return value.copy()


def _validate_provenance_coverage(
    spec: BacktestSpec,
    strategy_fingerprints: Mapping[str, str],
    data_fingerprints: Mapping[str, str],
    funding_fingerprints: Mapping[str, str],
) -> None:
    strategy_ids: list[str] = []
    for strategy in spec.strategies:
        strategy_id = _require_stable_key(strategy.payload.get("id"), "strategy payload id")
        if strategy_id in strategy_ids:
            raise SpecValidationError(f"duplicate strategy id: {strategy_id}")
        strategy_ids.append(strategy_id)
    if set(strategy_fingerprints) != set(strategy_ids):
        raise SpecValidationError(
            "run manifest strategy_fingerprints keys must exactly match strategy ids"
        )

    instrument_ids = {instrument.id for instrument in spec.instruments}
    if set(data_fingerprints) != instrument_ids:
        raise SpecValidationError(
            "run manifest data_fingerprints keys must exactly match instrument ids"
        )
    if funding_fingerprints:
        raise SpecValidationError(
            "run manifest funding_fingerprints must be empty while funding has no external series"
        )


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
        for filename in _ARTIFACT_FILENAMES:
            try:
                os.unlink(filename, dir_fd=temp_fd)
            except FileNotFoundError:
                pass
    finally:
        os.close(temp_fd)
    os.rmdir(temp_name, dir_fd=root_fd)


__all__ = [
    "RUN_ARTIFACT_SCHEMA_VERSION",
    "LocalRunArtifactStore",
    "RunArtifact",
    "RunManifest",
]

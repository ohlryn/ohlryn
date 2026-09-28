"""Run a resolved candle specification through a trusted execution provider.

Providers return immutable canonical data. This module owns selection, request
identity, validation and publication, so providers never parse configuration,
choose output paths or redefine reports. See docs/backtest-backends.md.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Protocol, cast

from ohlryn import __version__
from ohlryn.backtest._validation import SpecValidationError, require_utc_datetime
from ohlryn.backtest.artifacts import (
    BackendIdentity,
    LocalRunArtifactStore,
    RunArtifact,
    _require_run_id,
)
from ohlryn.backtest.spec import AccountSpec, BacktestSpec

ENTRY_POINT_GROUP = "ohlryn.backtest.backends.v1"
PYTHON_IDENTITY = BackendIdentity("ohlryn.python", __version__)


class BackendError(ValueError):
    """A provider refusal with a stable code and an actionable message.

    Providers should use ``unsupported_spec`` for unsupported strategy/catalog
    or simulation features, and ``execution_failed`` for a failed native run.
    The host additionally uses unavailable, ambiguous, load_failed,
    invalid_result and publication_failed codes. No error retries in Python.
    """

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


@dataclass(frozen=True)
class BacktestRequest:
    """Resolved canonical inputs and publication identity; no output authority.

    ``data_dir`` and ``workspace_path`` are absolute effective locations.
    Providers consume ``spec`` directly and must refuse unsupported semantics.
    ``run_id`` and ``created_at`` must be echoed in the returned manifest.
    """

    spec: BacktestSpec
    data_dir: Path
    workspace_path: Path
    run_id: str
    created_at: datetime


class BacktestBackend(Protocol):
    @property
    def identity(self) -> BackendIdentity: ...

    def run(self, request: BacktestRequest) -> RunArtifact: ...


@dataclass(frozen=True)
class BacktestPublication:
    artifact: RunArtifact
    artifact_path: Path


class PythonBackend:
    identity = PYTHON_IDENTITY

    def run(self, request: BacktestRequest) -> RunArtifact:
        from ohlryn.backtest.engine.artifact import build_engine_artifact
        from ohlryn.backtest.engine.assembly import build_engine

        engine = build_engine(
            request.spec,
            config_root=Path.cwd(),
            data_dir=request.data_dir,
            workspace_path=request.workspace_path,
        )
        engine.run()
        return build_engine_artifact(
            engine,
            spec=request.spec,
            run_id=request.run_id,
            created_at=request.created_at,
        )


def load_backend(name: str) -> BacktestBackend:
    """Load exactly one selected installed factory; never discover strategies.

    Built-in Python is reserved and needs no entry-point scan. Other names are
    factories registered in the versioned group, including a future ``rust``.
    """
    if name == "python":
        return PythonBackend()
    try:
        matches = tuple(metadata.entry_points(group=ENTRY_POINT_GROUP, name=name))
    except Exception as exc:
        raise BackendError("load_failed", f"cannot discover engine {name!r}: {exc}") from exc
    if not matches:
        raise BackendError("unavailable", f"backtest engine {name!r} is not installed")
    if len(matches) != 1:
        raise BackendError("ambiguous", f"multiple providers register engine {name!r}")
    try:
        backend = matches[0].load()()
        if type(backend.identity) is not BackendIdentity or not callable(backend.run):
            raise TypeError("provider must expose BackendIdentity and run(request)")
        if backend.identity.name == PYTHON_IDENTITY.name:
            raise TypeError("the built-in Python identity is reserved")
    except Exception as exc:
        raise BackendError("load_failed", f"cannot load engine {name!r}: {exc}") from exc
    return cast(BacktestBackend, backend)


def run_backtest(
    spec: BacktestSpec,
    *,
    config_root: Path,
    output_root: Path,
    engine: str = "python",
    data_dir: Path | None = None,
    workspace_path: Path | None = None,
    run_id: str | None = None,
    created_at: datetime | None = None,
) -> BacktestPublication:
    """Resolve locations once, execute once, validate, then publish atomically."""
    from ohlryn.backtest.inputs import resolve_location

    if engine != "python" and cast(AccountSpec, spec.account).fx_conversion is not None:
        raise BackendError(
            "unsupported_spec",
            "FX conversion requires the python backtest engine; the selected provider "
            "does not declare the account-currency execution contract",
        )

    request = BacktestRequest(
        spec=spec.copy(),
        data_dir=resolve_location(config_root, spec.data.get("dir", "."), data_dir, "data dir"),
        workspace_path=resolve_location(
            config_root,
            spec.workspace.get("path", "."),
            workspace_path,
            "workspace path",
        ),
        run_id=_require_run_id(run_id if run_id is not None else f"run-{secrets.token_hex(16)}"),
        created_at=require_utc_datetime(
            created_at if created_at is not None else datetime.now(UTC),
            "created_at",
        ),
    )
    backend = load_backend(engine)
    identity = backend.identity
    try:
        artifact = backend.run(request)
    except BackendError:
        raise
    except Exception as exc:
        if engine == "python":
            raise  # Preserve the existing Python diagnostic and defect boundary.
        raise BackendError("execution_failed", f"engine {engine!r} failed: {exc}") from exc
    if type(artifact) is not RunArtifact:
        raise BackendError("invalid_result", "provider must return a canonical RunArtifact")
    manifest = artifact.manifest
    if (
        manifest.spec_fingerprint != request.spec.fingerprint()
        or manifest.run_id != request.run_id
        or manifest.created_at != request.created_at
    ):
        raise BackendError("invalid_result", "provider returned a different run or specification")
    expected_identity = None if engine == "python" else identity
    if manifest.backend != expected_identity:
        raise BackendError("invalid_result", "artifact backend differs from the selected provider")
    try:
        path = LocalRunArtifactStore(output_root).write(artifact)
    except (OSError, SpecValidationError, RuntimeError) as exc:
        raise BackendError("publication_failed", f"could not publish run artifact: {exc}") from exc
    return BacktestPublication(artifact, path)

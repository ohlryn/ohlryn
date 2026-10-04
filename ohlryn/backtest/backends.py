"""Run a resolved candle specification through a trusted execution provider.

Providers return immutable canonical data. This module owns selection, request
identity, validation and publication, so providers never parse configuration,
choose output paths or redefine reports. See docs/backtest-backends.md.
"""

from __future__ import annotations

import hashlib
import json
import math
import secrets
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Protocol, cast

import numpy as np

from ohlryn import __version__
from ohlryn.backtest._validation import SpecValidationError, require_utc_datetime
from ohlryn.backtest.artifacts import (
    BackendIdentity,
    LocalRunArtifactStore,
    RunArtifact,
    _require_run_id,
    current_build_attestation,
)
from ohlryn.backtest.spec import AccountSpec, BacktestSpec

ENTRY_POINT_GROUP = "ohlryn.backtest.backends.v1"
PYTHON_IDENTITY = BackendIdentity("ohlryn.python", __version__)

# The candle-loop rules this engine implements. ``ohlryn_engine::ENGINE_CONTRACT``
# in crates/ohlryn-engine names the same rules; both rise together, only when
# the Python parity fixture changes, never with a package version. The record
# in crates/ohlryn-engine/tests/fixtures/engine_contract.json holds them to that.
ENGINE_CONTRACT = 1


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

    @property
    def engine_contract(self) -> int:
        """``ohlryn_engine::ENGINE_CONTRACT`` of the crate the provider was built with."""
        ...

    def run(self, request: BacktestRequest) -> RunArtifact: ...


@dataclass(frozen=True)
class BacktestPublication:
    artifact: RunArtifact
    artifact_path: Path


@dataclass(frozen=True)
class CandidateTrade:
    """Trade fields needed to score a research candidate, before artifact projection."""

    pair: str
    opened_at: datetime
    pnl: float
    pnl_pct: float


@dataclass(frozen=True)
class CandidateRun:
    """One unpublished candidate result from a shared native input batch.

    An artifact needs orders, funding, and input fingerprints that the native
    variant kernel does not return. WFA scores these raw fields directly so a
    provider need not resolve or execute every candidate a second time.
    """

    spec_fingerprint: str
    run_id: str
    backend: BackendIdentity
    trades: Sequence[CandidateTrade]
    equity: Sequence[float]
    equity_timestamps: np.ndarray | None = None
    min_equity: Sequence[float] | np.ndarray | None = None


def candidate_run_id(
    base_fingerprint: str, base_run_id: str, index: int, variant: Mapping[str, object]
) -> str:
    """Bind a candidate to its ordered canonical values without a full variant spec."""

    try:
        canonical = json.dumps(
            [base_fingerprint, base_run_id, index, variant],
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise BackendError("unsupported_spec", f"invalid native research variant: {exc}") from exc
    return f"wfa-{hashlib.sha256(canonical).hexdigest()}"


def run_research_batch(
    base_request: BacktestRequest,
    variants: Sequence[Mapping[str, object]],
    *,
    backend: BacktestBackend,
) -> tuple[CandidateRun, ...]:
    """Validate an ordered native batch without publishing candidate artifacts."""

    if not variants:
        raise BackendError("unsupported_spec", "native research batch requires candidates")
    runner = getattr(backend, "run_batch", None)
    if not callable(runner):
        raise BackendError("unsupported_spec", "selected provider has no native research batch")
    try:
        outcomes = tuple(runner(base_request, tuple(variants)))
    except BackendError:
        raise
    except Exception as exc:
        raise BackendError("execution_failed", f"native research batch failed: {exc}") from exc
    if len(outcomes) != len(variants):
        raise BackendError(
            "invalid_result", "native research batch returned a different candidate count"
        )
    fingerprint = base_request.spec.fingerprint()
    for index, (variant, outcome) in enumerate(zip(variants, outcomes, strict=True)):
        if type(outcome) is not CandidateRun:
            raise BackendError(
                "invalid_result", "native research batch must return CandidateRun values"
            )
        if (
            outcome.spec_fingerprint != fingerprint
            or outcome.run_id != candidate_run_id(fingerprint, base_request.run_id, index, variant)
            or outcome.backend != backend.identity
        ):
            raise BackendError(
                "invalid_result", "native research batch returned a different run or specification"
            )
        if len(outcome.equity) == 0 or not bool(
            np.isfinite(np.asarray(outcome.equity, dtype=float)).all()
        ):
            raise BackendError("invalid_result", "native research batch returned invalid equity")
        if outcome.equity_timestamps is not None:
            stamps = np.asarray(outcome.equity_timestamps)
            if (
                stamps.ndim != 1
                or len(stamps) != len(outcome.equity)
                or not np.issubdtype(stamps.dtype, np.datetime64)
                or bool(np.isnat(stamps).any())
            ):
                raise BackendError(
                    "invalid_result", "native research batch returned invalid equity timestamps"
                )
        if outcome.min_equity is not None:
            worst = np.asarray(outcome.min_equity, dtype=float)
            if (
                worst.ndim != 1
                or len(worst) != len(outcome.equity)
                or not bool(np.isfinite(worst).all())
            ):
                raise BackendError(
                    "invalid_result", "native research batch returned invalid min equity"
                )
        if any(
            type(trade) is not CandidateTrade
            or not trade.pair
            or trade.opened_at.tzinfo is None
            or not math.isfinite(trade.pnl)
            or not math.isfinite(trade.pnl_pct)
            for trade in outcome.trades
        ):
            raise BackendError("invalid_result", "native research batch returned invalid trades")
    return outcomes


class PythonBackend:
    identity = PYTHON_IDENTITY
    engine_contract = ENGINE_CONTRACT

    def __init__(self, progress_callback: Callable[[int, int, str], None] | None = None) -> None:
        self.progress_callback = progress_callback

    def run(self, request: BacktestRequest) -> RunArtifact:
        from ohlryn.backtest.engine.artifact import build_engine_artifact
        from ohlryn.backtest.engine.assembly import build_engine

        engine = build_engine(
            request.spec,
            config_root=Path.cwd(),
            data_dir=request.data_dir,
            workspace_path=request.workspace_path,
        )
        engine.run(progress_callback=self.progress_callback)
        if self.progress_callback is not None:
            self.progress_callback(0, 0, "Building run artifact")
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
        _require_engine_contract(backend)
    except Exception as exc:
        raise BackendError("load_failed", f"cannot load engine {name!r}: {exc}") from exc
    return cast(BacktestBackend, backend)


def _require_engine_contract(backend: object) -> None:
    """Admit only a provider whose candle loop follows this engine's rules.

    The provider runs this process's spec, manifest and artifact contract on
    the loop it linked, so a loop under other rules is a different engine even
    when every check after it passes. Exact equality is the whole rule: no
    range of contracts is declared compatible.
    """
    declared = getattr(backend, "engine_contract", None)
    if declared is None:
        raise TypeError(
            f"provider declares no engine_contract; this Ohlryn loads only providers "
            f"built with ohlryn-engine contract {ENGINE_CONTRACT}"
        )
    if type(declared) is not int or declared != ENGINE_CONTRACT:
        raise TypeError(
            f"provider was built with ohlryn-engine contract {declared!r} and this Ohlryn "
            f"loads only contract {ENGINE_CONTRACT}; rebuild the provider against an "
            f"ohlryn-engine with ENGINE_CONTRACT = {ENGINE_CONTRACT}"
        )


def _with_host_build(artifact: RunArtifact) -> RunArtifact:
    """Which capsule a run executed in is this process's fact, not the provider's.

    The built-in engine stamps it while projecting its artifact; an external
    provider may leave it out, and the host fills it in. A provider that
    states one must state this process's own.
    """
    host = current_build_attestation()
    attested = artifact.manifest.build_attestation
    if attested is None and host is not None:
        return replace(artifact, manifest=replace(artifact.manifest, build_attestation=host))
    if attested is not None and attested != host:
        raise BackendError("invalid_result", "provider attested a build this process is not")
    return artifact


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
    progress_callback: Callable[[int, int, str], None] | None = None,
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
    if isinstance(backend, PythonBackend):
        backend.progress_callback = progress_callback
    identity = backend.identity
    try:
        if progress_callback is not None:
            progress_callback(0, 0, "Preparing backtest")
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
    if expected_identity is not None:
        artifact = _with_host_build(artifact)
    try:
        if progress_callback is not None:
            progress_callback(0, 0, "Publishing run artifact")
        path = LocalRunArtifactStore(output_root).write(artifact)
    except (OSError, SpecValidationError, RuntimeError) as exc:
        raise BackendError("publication_failed", f"could not publish run artifact: {exc}") from exc
    if progress_callback is not None:
        progress_callback(1, 1, "Backtest complete")
    return BacktestPublication(artifact, path)

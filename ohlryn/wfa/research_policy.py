"""Generic candidate-set scoring seam for the research WFA CLI.

The existing FitnessFunction remains one canonical report at a time. An
installed WindowPolicy can compare all runs in a training window, while Ohlryn
still owns candidate execution, result validation, winner selection and the
schedule. No strategy-specific comparison is built into this module.
"""

from __future__ import annotations

import hashlib
import importlib.util
import math
import sys
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from importlib import metadata
from pathlib import Path
from typing import Any, Protocol

import numpy as np

from ohlryn._validation import SpecValidationError
from ohlryn.backtest.backends import CandidateRun
from ohlryn.backtest.reporting import (
    CanonicalReportModel,
    DatasetAvailability,
    DatasetState,
    EquityColumns,
    ReportSourceIdentity,
    TradeResult,
)
from ohlryn.wfa.fitness import FitnessObservation, FitnessScore, resolve_standard_fitness

WINDOW_POLICY_ENTRY_POINT_GROUP = "ohlryn.wfa.window_policies.v1"
_GENERIC_OPTIONS = frozenset(
    {"train_days", "test_days", "data_start", "grid", "fitness", "derived_params"}
)


@dataclass(frozen=True, slots=True)
class WindowCandidate:
    params: Mapping[str, Any]
    run: CandidateRun


@dataclass(frozen=True, slots=True)
class WindowContext:
    start: datetime
    end: datetime
    data_dir: Path
    workspace_path: Path
    document: Mapping[str, Any]
    options: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class WindowAssessment:
    run_id: str
    score: FitnessScore
    eligible: bool = True
    rejection_reason: str | None = None


class WindowPolicy(Protocol):
    """An installed policy scores the ordered candidate set once per window."""

    @property
    def implementation_digest(self) -> str: ...

    def __call__(
        self, candidates: Sequence[WindowCandidate], context: WindowContext
    ) -> Sequence[WindowAssessment]: ...


@dataclass(frozen=True, slots=True)
class _FileWindowPolicy:
    function: Any
    implementation_digest: str

    def __call__(
        self, candidates: Sequence[WindowCandidate], context: WindowContext
    ) -> Sequence[WindowAssessment]:
        return self.function(candidates, context)


def _load_workspace_file_policy(reference: str, workspace_path: Path | None) -> WindowPolicy:
    relative, symbol = reference.rsplit(":", 1)
    candidate = Path(relative)
    if (
        workspace_path is None
        or candidate.is_absolute()
        or ".." in candidate.parts
        or candidate.suffix != ".py"
        or not symbol.isidentifier()
    ):
        raise SpecValidationError(
            "WFA file window_policy must be a relative workspace .py path and callable name"
        )
    root = Path(workspace_path).resolve()
    path = (root / candidate).resolve()
    if not path.is_relative_to(root):
        raise SpecValidationError("WFA file window_policy escapes the workspace root")
    if not path.is_file():
        raise SpecValidationError(f"WFA file window_policy {relative!r} does not exist")
    source = path.read_bytes()
    module_name = f"_ohlryn_wfa_policy_{hashlib.sha256(str(path).encode() + source).hexdigest()}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise SpecValidationError(f"cannot load WFA file window_policy {relative!r}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        # Execute exactly the bytes used for the digest. The standard source
        # loader may reuse a same-size, same-mtime .pyc after a quick edit.
        exec(compile(source, str(path), "exec"), module.__dict__)
    except Exception as exc:
        sys.modules.pop(module_name, None)
        raise SpecValidationError(
            f"cannot load WFA file window_policy {relative!r}: {exc}"
        ) from exc
    function = getattr(module, symbol, None)
    if not callable(function):
        raise SpecValidationError(f"WFA file window_policy {reference!r} is not callable")
    declared = getattr(function, "implementation_digest", None)
    if declared is not None:
        _require_digest(declared, reference)
    digest = hashlib.sha256(source + (declared or "").encode()).hexdigest()
    return _FileWindowPolicy(function, digest)


def _require_digest(value: object, name: str) -> str:
    if type(value) is not str or len(value) != 64:
        raise SpecValidationError(
            f"WFA window_policy {name!r} needs a SHA-256 implementation_digest"
        )
    try:
        int(value, 16)
    except ValueError as exc:
        raise SpecValidationError(
            f"WFA window_policy {name!r} has an invalid implementation_digest"
        ) from exc
    return value


def load_window_policy(name: object, *, workspace_path: Path | None = None) -> WindowPolicy:
    """Load an installed entry point or a trusted file below the workspace root."""

    if type(name) is not str or not name:
        raise SpecValidationError("WFA window_policy must name an installed policy")
    if ":" in name:
        return _load_workspace_file_policy(name, workspace_path)
    matches = tuple(metadata.entry_points(group=WINDOW_POLICY_ENTRY_POINT_GROUP, name=name))
    if len(matches) != 1:
        qualifier = "not installed" if not matches else "ambiguous"
        raise SpecValidationError(f"WFA window_policy {name!r} is {qualifier}")
    try:
        policy = matches[0].load()
    except Exception as exc:
        raise SpecValidationError(f"cannot load WFA window_policy {name!r}: {exc}") from exc
    digest = getattr(policy, "implementation_digest", None)
    if not callable(policy):
        raise SpecValidationError(f"WFA window_policy {name!r} must be callable")
    _require_digest(digest, name)
    return policy


def validate_policy_selector(options: Mapping[str, Any]) -> str | None:
    """Return an explicit plugin selector or validate the built-in fitness name."""

    if "fitness" in options and "window_policy" in options:
        raise SpecValidationError("WFA fitness and window_policy cannot both be declared")
    if "window_policy" in options:
        name = options["window_policy"]
        if type(name) is not str or not name:
            raise SpecValidationError("WFA window_policy must name an installed policy")
        return name
    unknown = set(options) - _GENERIC_OPTIONS
    if unknown:
        raise SpecValidationError(
            f"standard WFA fitness does not accept policy-specific option {sorted(unknown)[0]!r}"
        )
    resolve_standard_fitness(options.get("fitness", "sqn"))
    return None


def _report_for_candidate(run: CandidateRun, context: WindowContext) -> CanonicalReportModel:
    if run.equity_timestamps is None:
        raise SpecValidationError("standard WFA fitness requires candidate equity timestamps")
    account = context.document.get("account", {})
    currency = account.get("settlement_currency") if isinstance(account, Mapping) else None
    if type(currency) is not str or not currency:
        raise SpecValidationError("standard WFA fitness requires account settlement_currency")
    available = DatasetAvailability(DatasetState.PRESENT)
    unavailable = DatasetAvailability(DatasetState.UNAVAILABLE, "not projected by WFA batch")
    return CanonicalReportModel(
        source=ReportSourceIdentity.unpublished(run.run_id, reporting_currency=currency),
        equity=EquityColumns(
            timestamps=np.asarray(run.equity_timestamps),
            equity=np.asarray(run.equity, dtype=float),
            min_equity=(
                None if run.min_equity is None else np.asarray(run.min_equity, dtype=float)
            ),
        ),
        trades=tuple(
            TradeResult(
                trade_id=f"wfa-{index}",
                identity_kind="trade_id",
                strategy_id=None,
                instrument_id=trade.pair,
                side=None,
                opened_at=trade.opened_at,
                closed_at=None,
                quantity=None,
                gross_pnl=None,
                net_pnl=trade.pnl,
            )
            for index, trade in enumerate(run.trades)
        ),
        equity_availability=available,
        trades_availability=available,
        costs_availability=unavailable,
        liquidations_availability=unavailable,
    )


def score_window(
    candidates: Sequence[WindowCandidate],
    context: WindowContext,
    *,
    policy: WindowPolicy | None = None,
) -> tuple[WindowAssessment, ...]:
    """Score one training window and reject malformed plugin outcomes."""

    selector = validate_policy_selector(context.options)
    if selector is None:
        if policy is not None:
            raise SpecValidationError("standard WFA fitness does not accept a window policy")
        function = resolve_standard_fitness(context.options.get("fitness", "sqn"))
        standard = tuple(
            function(FitnessObservation(_report_for_candidate(candidate.run, context)))
            for candidate in candidates
        )
        outcomes = tuple(
            WindowAssessment(
                candidate.run.run_id,
                result,
                eligible=result.scored,
                rejection_reason=result.reason,
            )
            for candidate, result in zip(candidates, standard, strict=True)
        )
    else:
        selected = (
            policy
            if policy is not None
            else load_window_policy(selector, workspace_path=context.workspace_path)
        )
        # A policy may be user code. Keep its changes to document/options/grid
        # values from leaking into later windows or the selected schedule.
        policy_candidates = tuple(
            WindowCandidate(deepcopy(candidate.params), candidate.run) for candidate in candidates
        )
        policy_context = WindowContext(
            start=context.start,
            end=context.end,
            data_dir=context.data_dir,
            workspace_path=context.workspace_path,
            document=deepcopy(context.document),
            options=deepcopy(context.options),
        )
        try:
            outcomes = tuple(selected(policy_candidates, policy_context))
        except Exception as exc:
            raise SpecValidationError(f"WFA window_policy {selector!r} failed: {exc}") from exc
    if len(outcomes) != len(candidates):
        raise SpecValidationError("WFA policy result count differs from candidate count")
    for candidate, outcome in zip(candidates, outcomes, strict=True):
        if type(outcome) is not WindowAssessment or outcome.run_id != candidate.run.run_id:
            raise SpecValidationError("WFA policy result order or run identity differs")
        if type(outcome.score) is not FitnessScore or type(outcome.eligible) is not bool:
            raise SpecValidationError("WFA policy result needs a fitness score and eligibility")
        if outcome.score.value is not None:
            try:
                finite = type(outcome.score.value) is not bool and math.isfinite(
                    outcome.score.value
                )
            except (TypeError, ValueError):
                finite = False
            if not finite:
                raise SpecValidationError("WFA policy score must be a finite number")
        if outcome.eligible:
            if outcome.rejection_reason is not None or outcome.score.value is None:
                raise SpecValidationError("eligible WFA candidate needs a scored value")
        elif type(outcome.rejection_reason) is not str or not outcome.rejection_reason:
            raise SpecValidationError("ineligible WFA candidate needs a rejection reason")
    return outcomes


__all__ = [
    "WINDOW_POLICY_ENTRY_POINT_GROUP",
    "WindowAssessment",
    "WindowCandidate",
    "WindowContext",
    "WindowPolicy",
    "load_window_policy",
    "score_window",
    "validate_policy_selector",
]

"""Vector-compatible WFA research input, kept separate from execution schedules."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from ohlryn._validation import SpecValidationError
from ohlryn.config import parse_jsonc


@dataclass(frozen=True)
class ResearchConfig:
    path: Path
    document: dict[str, Any]
    wfa: dict[str, Any]
    grid: dict[str, list[Any]]


def load_research_config(path: Path) -> ResearchConfig:
    """Read the raw canonical document and its adjacent research sidecar.

    Normal backtests resolve an adjacent schedule automatically. A search must
    instead run fixed candidate values, so it reads the document before that
    resolution and drops any explicit schedule in each research variant.
    """

    path = Path(path).resolve()
    document = parse_jsonc(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict) or not isinstance(document.get("strategies"), list):
        raise SpecValidationError("WFA config must be a canonical strategy document")
    if len(document["strategies"]) != 1:
        raise SpecValidationError("WFA research requires exactly one strategy")
    sidecar = path.with_name(f"{path.stem}.research.json")
    research = parse_jsonc(sidecar.read_text(encoding="utf-8"))
    if not isinstance(research, dict) or not isinstance(research.get("wfa"), dict):
        raise SpecValidationError(f"{sidecar} must declare a wfa object")
    wfa = research["wfa"]
    if not isinstance(wfa.get("grid"), dict) or not wfa["grid"]:
        raise SpecValidationError("WFA research grid must contain parameter values")
    for field in ("train_days", "test_days"):
        if type(wfa.get(field)) is not int or wfa[field] < 1:
            raise SpecValidationError(f"WFA {field} must be a positive integer")
    from ohlryn.wfa.research_policy import validate_policy_selector

    validate_policy_selector(wfa)
    return ResearchConfig(path, document, wfa, expand_research_grid(wfa["grid"]))


def expand_research_grid(grid: Mapping[str, Any]) -> dict[str, list[Any]]:
    """Expand inclusive range entries like Vector's active research sidecars."""

    expanded: dict[str, list[Any]] = {}
    for name, specification in grid.items():
        if isinstance(specification, list):
            values = list(specification)
        elif isinstance(specification, dict) and set(specification) == {"start", "end", "step"}:
            start, end, step = (specification[field] for field in ("start", "end", "step"))
            if any(type(value) not in (int, float) for value in (start, end, step)) or step <= 0:
                raise SpecValidationError(f"WFA grid {name!r} has an invalid range")
            values = [round(float(value), 6) for value in np.arange(start, end + step / 2, step)]
        else:
            raise SpecValidationError(f"WFA grid {name!r} must be a list or inclusive range")
        if not values:
            raise SpecValidationError(f"WFA grid {name!r} has no values")
        expanded[name] = values
    return expanded


def research_variant_document(
    document: Mapping[str, Any], params: Mapping[str, Any]
) -> dict[str, Any]:
    """Make one unscheduled, unweighted candidate from the canonical document."""

    variant = copy.deepcopy(dict(document))
    strategies = variant.get("strategies")
    if not isinstance(strategies, list) or len(strategies) != 1:
        raise SpecValidationError("WFA research requires exactly one strategy")
    strategy = strategies[0]
    strategy.pop("parameter_schedule", None)
    strategy.pop("pair_params", None)
    strategy["capital_weight"] = 1.0
    strategy["strategy_params"] = {**(strategy.get("strategy_params") or {}), **params}
    return variant

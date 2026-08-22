"""What a walk-forward search is allowed to try.

A search space names two kinds of value. ``grid`` names the parameters being
searched and the values each may take; ``fixed`` names the ones held constant
across every candidate. Expanding the two gives the candidate list, and that
list is the same list every time: keys are visited in sorted order and each
key's values in the order the document declared them.

Nothing here derives one parameter from another. A strategy that wants a value
computed from another value computes it, and says so in its
``parameter_contracts``; a search that computed it instead would be a second
place the same rule lives, free to disagree with the first.

The candidate order matters beyond reproducibility. Selection breaks a tie on
the candidate's own canonical form, so two runs of the same search settle a tie
the same way even though nothing about the tie itself distinguishes them.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from itertools import product
from types import MappingProxyType

from ohlryn._validation import (
    SpecValidationError,
    _require_finite_number,
    _require_mapping,
    _require_sequence,
)

# A parameter schedule carries numbers and booleans, so a search that could
# choose anything else would be searching for values no schedule could state.
ParameterValue = int | float | bool


@dataclass(frozen=True, slots=True, eq=False)
class ParameterCombination:
    """One candidate: every parameter the run needs, searched and fixed alike.

    A candidate *is* its canonical form: two that name the same values are the
    same candidate however each was built, and one can be put in a set or keyed
    on. Leaving that to the default would compare the mapping the candidate
    happens to hold, which is not hashable and would make a candidate usable
    only as far as a list.
    """

    values: Mapping[str, ParameterValue]

    def __post_init__(self) -> None:
        object.__setattr__(self, "values", MappingProxyType(dict(sorted(self.values.items()))))

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ParameterCombination):
            return NotImplemented
        return self.canonical == other.canonical

    def __hash__(self) -> int:
        return hash(self.canonical)

    @property
    def canonical(self) -> tuple[tuple[str, str, ParameterValue], ...]:
        """The candidate as an orderable form, for settling a tie.

        Two candidates differ in at least one value, so this is a total order
        over any set of candidates the same space produced. Without it a tie on
        fitness would be settled by whichever candidate the iteration reached
        first, and the answer would depend on how the search was scheduled.

        The type travels with the value because the space keeps `1`, `True` and
        `1.0` apart and Python does not. Comparing on the value alone would call
        three candidates one, and the order would stop being total exactly where
        it is needed.
        """

        return tuple((name, type(value).__name__, value) for name, value in self.values.items())


@dataclass(frozen=True, slots=True)
class ParameterSpaceSpec:
    """The searched parameters and the ones held constant."""

    grid: Mapping[str, Sequence[ParameterValue]]
    fixed: Mapping[str, ParameterValue] = field(default_factory=dict)

    def __post_init__(self) -> None:
        grid = _require_mapping(self.grid, "walk-forward grid")
        if not grid:
            raise SpecValidationError("walk-forward grid must name at least one parameter")
        expanded: dict[str, tuple[ParameterValue, ...]] = {}
        for name in sorted(grid):
            _require_parameter_name(name, "walk-forward grid")
            values = _require_sequence(grid[name], f"walk-forward grid {name}")
            if not values:
                raise SpecValidationError(f"walk-forward grid {name} must offer at least one value")
            checked = tuple(
                _require_parameter_value(value, f"walk-forward grid {name} value")
                for value in values
            )
            # Two spellings of one value would run the same candidate twice and
            # let it win a tie against itself.
            if len({_identity(value) for value in checked}) != len(checked):
                raise SpecValidationError(f"walk-forward grid {name} repeats a value")
            expanded[name] = checked
        object.__setattr__(self, "grid", MappingProxyType(expanded))

        fixed = _require_mapping(self.fixed, "walk-forward fixed")
        held: dict[str, ParameterValue] = {}
        for name in sorted(fixed):
            _require_parameter_name(name, "walk-forward fixed")
            held[name] = _require_parameter_value(fixed[name], f"walk-forward fixed {name}")
        object.__setattr__(self, "fixed", MappingProxyType(held))

        overlapping = sorted(set(expanded) & set(held))
        if overlapping:
            # Held and searched are answers to the same question, and a name
            # that is both leaves which answer wins to the merge order.
            raise SpecValidationError(
                f"walk-forward parameter {overlapping[0]} is both searched and fixed"
            )

    @property
    def combination_count(self) -> int:
        """How many candidates the space holds, without building them.

        A search costs one run per candidate per window, so this is the number
        that decides whether a space is worth starting. It is available without
        expanding the space because expanding a space too large to run is the
        one thing a caller asking the question cannot afford.
        """

        return math.prod(len(values) for values in self.grid.values())


def expand(spec: ParameterSpaceSpec) -> tuple[ParameterCombination, ...]:
    """Every candidate the space names, in one fixed order."""

    names = tuple(spec.grid)
    # The two mappings share no key -- the spec refuses a name that is both --
    # so the merge order below decides nothing and is not load-bearing.
    return tuple(
        ParameterCombination(values={**spec.fixed, **dict(zip(names, chosen, strict=True))})
        for chosen in product(*(spec.grid[name] for name in names))
    )


def _identity(value: ParameterValue) -> tuple[type, ParameterValue]:
    # `1` and `True` are equal and `1` and `1.0` are equal, so equality alone
    # would call two values one and drop a candidate the document asked for.
    return type(value), value


def _require_parameter_name(value: object, label: str) -> str:
    if type(value) is not str or not value.strip():
        raise SpecValidationError(f"{label} parameter names must be non-blank strings")
    return value


def _require_parameter_value(value: object, label: str) -> ParameterValue:
    # bool is an int in Python, so the boolean case is settled first.
    if type(value) is bool:
        return value
    if type(value) in (int, float):
        return _require_finite_number(value, label)
    raise SpecValidationError(f"{label} must be a number or a boolean")


__all__ = [
    "ParameterCombination",
    "ParameterSpaceSpec",
    "ParameterValue",
    "expand",
]

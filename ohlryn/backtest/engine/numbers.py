"""Numeric narrowing at the boundary with the canonical contracts.

Prices and quantities that reach the loop come out of pandas and numpy, so
``np.float64`` is common. The canonical validators require an exact builtin
type (``type(value) is float``), which ``np.float64`` fails even though it is a
``float`` subclass and passes ``isinstance``. Every site that hands a number to
a canonical function narrows it here first.
"""

from __future__ import annotations

import numbers
from dataclasses import dataclass
from typing import Any


def exact_number(value: Any) -> Any:
    """Narrow to the builtin type the canonical contracts require.

    The value itself is never changed -- NaN and inf pass straight through so
    the canonical validator rejects them. Non-numbers pass through too, and
    ``bool`` is returned before the integral branch on purpose: ``bool`` is a
    ``numbers.Integral``, so the wrong order would silently turn ``True`` into
    ``1``.
    """

    if type(value) is float or type(value) is int:
        return value
    if isinstance(value, bool):
        return value
    if isinstance(value, numbers.Integral):
        return int(value)
    if isinstance(value, numbers.Real):
        return float(value)
    return value


__all__ = ["exact_number"]


# A resumable next ID, unlike itertools.count's interpreter-specific pickle state.


@dataclass
class EventSequence:
    value: int = 1

    def __next__(self) -> int:
        value = self.value
        self.value += 1
        return value

"""Quantity arithmetic that keeps a venue's lot steps whole.

In floats 0.011 - 0.001 is 0.009999999999999998, which a venue floors to one
lot fewer than was filled. Every difference taken between two quantities the
venue stated -- a cumulative fill and the one before it, a position and what
is already reserved against it -- goes through here instead.
"""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal


def quantity_difference(minuend: float, subtrahend: float) -> float:
    """``minuend - subtrahend`` as the decimal quantities they were written as."""

    return float(Decimal(str(minuend)) - Decimal(str(subtrahend)))


def quantity_total(quantities: Iterable[float]) -> float:
    """The sum of quantities, without float residue between lots."""

    return float(sum((Decimal(str(quantity)) for quantity in quantities), Decimal(0)))

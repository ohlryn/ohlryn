"""Entry-target normalization for the strategy entry callbacks.

``long_entry_target`` and ``short_entry_target`` may answer with a bare price,
a ``(price, tag)`` pair, or ``None`` to decline. The loop needs one shape.
"""

from dataclasses import dataclass
from typing import Any


@dataclass
class EntryTarget:
    target_price: float
    tag: str | None = None

    @classmethod
    def from_result(cls, result: Any, default_tag: str | None = None) -> "EntryTarget | None":
        if result is None:
            return None
        if isinstance(result, (float, int)):
            return cls(target_price=float(result), tag=default_tag)
        if isinstance(result, tuple):
            return cls(target_price=float(result[0]), tag=result[1])
        return None


__all__ = ["EntryTarget"]

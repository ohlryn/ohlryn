"""Credential values whose default string forms cannot disclose their contents."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class Secret:
    """A secret value that is revealed only at an explicit transport boundary."""

    _value: str = field(repr=False)

    def __repr__(self) -> str:
        return "Secret(<redacted>)"

    __str__ = __repr__

    def reveal(self) -> str:
        """Return the raw value for signing or authenticated transport."""

        return self._value


__all__ = ["Secret"]

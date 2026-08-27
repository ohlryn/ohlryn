"""Configured runtime registration; request data never becomes a filesystem path."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

from ohlryn.application.live.observation import LiveObservationReader

_RUNTIME_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


class RuntimeRegistry:
    """Readers fixed when the server is assembled."""

    __slots__ = ("_readers",)

    def __init__(self, runtimes: Mapping[str, Path]) -> None:
        readers: dict[str, LiveObservationReader] = {}
        for runtime_id, path in runtimes.items():
            if not _RUNTIME_ID.fullmatch(runtime_id):
                raise ValueError(
                    "runtime id must be 1-64 ASCII letters, digits, underscores, or hyphens"
                )
            readers[runtime_id] = LiveObservationReader(Path(path).resolve())
        if not readers:
            raise ValueError("at least one runtime must be registered")
        self._readers = readers

    def get(self, runtime_id: str) -> LiveObservationReader | None:
        return self._readers.get(runtime_id)

    def ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._readers))


__all__ = ["RuntimeRegistry"]

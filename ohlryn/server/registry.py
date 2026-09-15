"""One bot runtime fixed when its observation server is assembled."""

from __future__ import annotations

import re
from pathlib import Path

from ohlryn.application.live.observation import LiveObservationReader, LiveObservationSource

_RUNTIME_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


class RegisteredRuntime:
    """The only runtime owned by one isolated observation server process."""

    __slots__ = ("id", "path", "reader")

    def __init__(
        self,
        runtime_id: str,
        path: Path,
        observations: LiveObservationSource | None = None,
    ) -> None:
        if not _RUNTIME_ID.fullmatch(runtime_id):
            raise ValueError(
                "runtime id must be 1-64 ASCII letters, digits, underscores, or hyphens"
            )
        self.id = runtime_id
        self.path = Path(path).resolve()
        # A server hosted by the run itself is handed the run's own reader. The
        # file reader is what is left when nobody offers one, which is every
        # deployment that watches a runtime from outside the process writing it.
        self.reader: LiveObservationSource = observations or LiveObservationReader(self.path)


__all__ = ["RegisteredRuntime"]

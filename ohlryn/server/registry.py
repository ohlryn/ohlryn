"""One bot runtime fixed when its observation server is assembled."""

from __future__ import annotations

import re
from pathlib import Path

from ohlryn.application.live.monitoring import RuntimeMonitorSource
from ohlryn.application.live.observation import LiveObservationSource

_RUNTIME_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


class RegisteredRuntime:
    """The only runtime owned by one isolated observation server process."""

    __slots__ = ("id", "market", "path", "reader")

    def __init__(
        self,
        runtime_id: str,
        path: Path,
        observations: LiveObservationSource,
        market: RuntimeMonitorSource,
    ) -> None:
        if not _RUNTIME_ID.fullmatch(runtime_id):
            raise ValueError(
                "runtime id must be 1-64 ASCII letters, digits, underscores, or hyphens"
            )
        self.id = runtime_id
        self.path = Path(path).resolve()
        # Both come from the run itself. There is no reader of last resort: a
        # server that could fall back to files would answer for a runtime it
        # does not host, and it would answer it stale.
        self.reader = observations
        self.market = market


__all__ = ["RegisteredRuntime"]

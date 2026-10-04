"""Assembling the observation API the way a live run does.

`create_app` takes the run's own observation and market sources and has no
reader of last resort, so a test that wants an endpoint has to stand something
where the run would be. These are the smallest such things: a recorder the test
drives directly, and a market holder that answers exactly what it was given.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from ohlryn.application.live.monitoring import RuntimeMonitorSnapshot, not_recorded
from ohlryn.application.live.observation import (
    Availability,
    ObservationValue,
    RuntimeObservationReader,
    RuntimeObservationRecorder,
)
from ohlryn.server import create_app


class HeldMarket:
    """One captured market snapshot, or the honest absence of one."""

    def __init__(self, snapshot: RuntimeMonitorSnapshot | None = None) -> None:
        self._snapshot = snapshot

    async def read(self) -> ObservationValue[RuntimeMonitorSnapshot]:
        if self._snapshot is None:
            return not_recorded()
        return ObservationValue(Availability.AVAILABLE, self._snapshot)


def hosted_app(
    runtime_id: str,
    runtime_path: Path,
    *,
    recorder: RuntimeObservationRecorder | None = None,
    orders: Callable[[], tuple[Any, ...] | None] = lambda: None,
    market: RuntimeMonitorSnapshot | None = None,
    **options: Any,
):
    """The app as a run hosting it would assemble it."""

    runtime = Path(runtime_path)
    recorded = recorder or RuntimeObservationRecorder(run_id="not-started")
    return create_app(
        runtime_id,
        runtime,
        observations=RuntimeObservationReader(
            runtime, recorded=recorded.observation, orders=orders
        ),
        market=HeldMarket(market),
        **options,
    )


__all__ = ["HeldMarket", "hosted_app"]


def basic(username="operator", password="fixture:password"):
    """An HTTP Basic ``Authorization`` header."""

    import base64

    encoded = base64.b64encode(f"{username}:{password}".encode()).decode()
    return {"Authorization": f"Basic {encoded}"}

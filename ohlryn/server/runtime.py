"""The one runtime this server answers for, fixed when the server is assembled."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from ohlryn.application.live.monitoring import RuntimeMonitorSource
from ohlryn.application.live.observation import LiveObservationSource

_RUNTIME_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

# How the console reads the run's operator document: a callable that answers
# it, or one that builds it when asked and is awaited. The run builds it on
# request; a host holding one already made can hand over a plain callable.
OperatorDocumentSource = Callable[
    [], Mapping[str, Any] | Awaitable[Mapping[str, Any] | None] | None
]


class ServedRuntime:
    """The only runtime one isolated observation server process answers for.

    Named for what happens: this server serves this runtime. It was
    `RegisteredRuntime`, which named a registration step -- and there is none,
    nor a registry of several. A name that carries a mechanism the code does not
    have sends the next reader looking for it.

    Everything the server may ask that run, in one place. It held half of it --
    the observation and market sources -- while the rest travelled as loose
    arguments beside it, through `create_app` and on into the console routes. So
    the type that exists to say "this is the run we answer for" did not actually
    hold the run, and a caller could hand over three of four pieces without
    anything noticing.
    """

    __slots__ = ("analyzed_rows", "current", "id", "manual_market", "market", "path", "reader")

    def __init__(
        self,
        runtime_id: str,
        path: Path,
        observations: LiveObservationSource,
        market: RuntimeMonitorSource,
        *,
        current: OperatorDocumentSource | None = None,
        analyzed_rows: Callable[..., list[dict[str, Any]] | None] | None = None,
        manual_market: Any = None,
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
        # The run's operator document, built when asked, and its own answer for
        # one instrument's analysed candles. Only the console routes read these, and
        # only a deployment that serves a screen supplies them -- which is why
        # they are optional here and required there.
        self.current = current
        self.analyzed_rows = analyzed_rows
        # The run's answers about any instrument for the operator's own trading
        # screen: search, quote, candles. Asked only while that screen is open.
        self.manual_market = manual_market


__all__ = ["OperatorDocumentSource", "ServedRuntime"]

"""The ASGI server that hosts this API, shaped for the run to attach and cancel.

This lived in the deployment that embedded the engine, on the reasoning that an
HTTP transport is the embedder's choice. Reading what it actually decides says
otherwise: signal handlers off because *the run* installs its own, the shield on
cancellation because *the run's* unwind must not leave a socket bound, the
websocket implementation named because *this API's* `/ws` route runs over it,
access logging off because *the trading loop and this API* share one log file.
Four facts about the engine, held one repository away from it.

The engine also ships the screen that reads this API, so "whoever chose to
expose one" is the engine now. What stays outside is which port to bind and
which environment variable holds a credential -- those a deployment decides, and
they arrive as arguments.

`AttachedService` remains a protocol: a host that would rather run hypercorn
writes its own and attaches that instead.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress

from fastapi import FastAPI


class ApiService:
    """An HTTP transport shaped as something the live run can attach and cancel."""

    def __init__(self, app: FastAPI, *, host: str, port: int) -> None:
        import uvicorn

        # `install_signal_handlers` is off because the run already installed its
        # own. Letting uvicorn replace them would mean SIGTERM stopped the web
        # server and left the trading loop running with nobody watching it.
        #
        # The websocket implementation is named rather than auto-detected: `auto`
        # picks `websockets.legacy`, which is deprecated and prints a warning on
        # import. The screen's live updates run over this, so the choice is
        # worth stating instead of inheriting.
        #
        # Access logging is off. The trading loop and this API share one log
        # file, and a poll every few seconds from the screen drowns the trade
        # and warning lines it takes to diagnose an incident in noise that a
        # reverse proxy or a dedicated handler should own instead.
        self._config = uvicorn.Config(
            app, host=host, port=port, log_config=None, ws="websockets-sansio", access_log=False
        )
        self._server = uvicorn.Server(self._config)
        self._server.install_signal_handlers = lambda: None  # type: ignore[attr-defined]

    async def serve(self) -> None:
        """Accept requests until the run that hosts this is unwound."""

        running = asyncio.create_task(self._server.serve())
        try:
            # Shielded so the cancellation that ends the run does not tear
            # uvicorn down where it stands. Cancelling it mid-loop leaves the
            # listening socket open until the object is collected, and the next
            # start then fails on an address still in use -- a restart that
            # cannot rebind its own port looks like a port conflict with
            # something else entirely.
            await asyncio.shield(running)
        except asyncio.CancelledError:
            self._server.should_exit = True
            with suppress(asyncio.CancelledError):
                await running
            raise


__all__ = ["ApiService"]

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
import socket
from contextlib import suppress

from fastapi import FastAPI


class ApiService:
    """An HTTP transport shaped as something the live run can attach and cancel."""

    def __init__(self, app: FastAPI, *, host: str, port: int) -> None:
        import uvicorn

        self._host = host
        self._port = port
        # Opened here, before the run this attaches to has started. A deployment
        # that stated a screen and cannot serve one is a deployment that did not
        # happen, and the only useful moment to say so is before the first tick:
        # left to uvicorn, the address is claimed after the loop is already
        # trading, and what a deployment gets is a bot nobody can watch, running,
        # with one line in a log whose only reader is the screen that is down.
        #
        # "Trade without a screen" is already sayable -- a bot entry with no
        # `serving` block does exactly that -- so the two intents stay distinct
        # instead of one quietly becoming the other.
        self._socket = self._bind()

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

        running = asyncio.create_task(self._accept())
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

    def close(self) -> None:
        """Release the address, for a service that was built and never served."""

        self._socket.close()

    def _bind(self) -> socket.socket:
        """Claim the address now, and say plainly what stopped it if nothing can.

        Mirrors what uvicorn would do for itself -- same family selection, same
        ``SO_REUSEADDR`` so a restart is not refused by the previous process's
        ``TIME_WAIT`` -- and keeps the socket, which is then handed over rather
        than opened twice. Holding it from here also closes the window a probe
        would have left: the address is checked by taking it.
        """

        from ohlryn.application.live.errors import LiveApplicationError

        family = socket.AF_INET6 if ":" in self._host else socket.AF_INET
        opened = socket.socket(family=family)
        opened.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            opened.bind((self._host, self._port))
            # Linux allows a second SO_REUSEADDR bind until the first socket listens.
            opened.listen()
        except OSError as refused:
            opened.close()
            raise LiveApplicationError(
                f"the API could not take {self._host}:{self._port}: {refused}"
            ) from refused
        opened.set_inheritable(True)
        return opened

    async def _accept(self) -> None:
        """Serve on the address already held, and refuse rather than exit the process.

        uvicorn ends itself with ``sys.exit(1)`` when its own startup fails. That
        is a ``SystemExit``, which is a ``BaseException``: asyncio re-raises it
        into the loop instead of storing it on the task, so the run's supervision
        -- which is built to report a service that failed -- never sees it, and
        what an operator gets is an asyncio teardown traceback and a
        dangling-task warning about the trading loop.

        The address is already ours by now, so what is left here is whatever else
        a startup can refuse. It still becomes an exception this run can hold.
        """

        from ohlryn.application.live.errors import LiveApplicationError

        try:
            await self._server.serve(sockets=[self._socket])
        except SystemExit as exit_requested:
            raise LiveApplicationError(
                f"the API stopped itself while starting on {self._host}:{self._port}; "
                "the reason is the line logged just before this"
            ) from exit_requested
        finally:
            self._socket.close()


__all__ = ["ApiService"]

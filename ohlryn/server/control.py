"""Explicit Basic-authorized transport to the separate durable command inbox."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import suppress

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from ohlryn.application.live.control import CommandConflict, ControlStore, parse_command
from ohlryn.live.trace import TraceStage, trace_current, traced
from ohlryn.server.operator_auth import require_operator

logger = logging.getLogger(__name__)


def install_control_routes(
    app: FastAPI,
    store: ControlStore,
    *,
    username: str,
    password: str,
    allowed_origins: tuple[str, ...],
    commands: Callable[[str], Awaitable[None]] | None = None,
) -> None:
    """Accept operator commands and carry each out, or refuse it, in the same request.

    ``commands`` is the bot's own order interface in this process: given a
    command just written to the inbox, it carries it out now or refuses it
    with the reason. Without it -- an API serving no running bot -- an order
    command is refused at once. A pause or resume needs no bot and is applied
    here either way. The inbox is the record of what was asked and answered,
    not a queue a tick reads later.
    """

    @app.post("/api/v1/commands", dependencies=[Depends(require_operator)])
    @traced(TraceStage.API_COMMAND)
    async def submit_command(request: Request) -> JSONResponse:
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > 1_048_576:
                return JSONResponse(status_code=413, content={"detail": "command body too large"})
        try:
            document = json.loads(body)
            if len(body) > 16_384 and (
                not isinstance(document, dict)
                or document.get("action") not in {"import_capital_baseline", "import_cost_evidence"}
            ):
                return JSONResponse(status_code=413, content={"detail": "command body too large"})
            command = parse_command(document)
        except (ValueError, UnicodeDecodeError):
            if len(body) > 16_384:
                return JSONResponse(status_code=413, content={"detail": "command body too large"})
            return JSONResponse(status_code=422, content={"detail": "invalid command"})
        try:
            receipt, created = store.accept(command)
        except CommandConflict:
            return JSONResponse(status_code=409, content={"detail": "request_id payload conflict"})
        request_id = command["request_id"]
        # Written first, then carried out or refused from the inbox -- a repeat
        # of the same request_id reaches here too, and carries out a command a
        # busy inbox left queued the first time.
        try:
            if command["action"] in {"start", "stop"}:
                store.drain_lifecycle()
            elif commands is None:
                store.refuse(
                    request_id, "bot_not_running", "No bot is running here; nothing was sent."
                )
            else:
                await commands(request_id)
        except sqlite3.Error:
            # Left queued, whole, unless it was already done and only a later
            # step failed: the receipt read below says which.
            logger.warning(
                "command %s could not be carried out on arrival; submit it again with the "
                "same request_id",
                request_id,
                exc_info=True,
            )
        with suppress(sqlite3.Error):
            receipt = store.get(request_id) or receipt
        attributes = trace_current(TraceStage.API_COMMAND)
        if attributes is not None and receipt["status"] in {
            "queued",
            "executing",
            "completed",
            "rejected",
            "uncertain",
        }:
            attributes["ohlryn.command.status"] = receipt["status"]
        return JSONResponse(status_code=202 if created else 200, content=receipt)

    @app.get("/api/v1/commands/{request_id}")
    async def get_command(request_id: str) -> JSONResponse:
        receipt = store.get(request_id)
        if receipt is None:
            return JSONResponse(status_code=404, content={"detail": "command not found"})
        return JSONResponse(content=receipt)

    @app.get("/api/v1/control/status")
    async def get_control_status() -> dict:
        return store.status()

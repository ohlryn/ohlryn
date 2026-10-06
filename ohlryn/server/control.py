"""Explicit Basic-authorized transport to the separate durable command inbox."""

from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import suppress

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from ohlryn.application.live.control import CommandConflict, ControlStore, parse_command
from ohlryn.server.operator_auth import require_operator

logger = logging.getLogger(__name__)


def install_control_routes(
    app: FastAPI,
    store: ControlStore,
    *,
    username: str,
    password: str,
    allowed_origins: tuple[str, ...],
) -> None:
    @app.post("/api/v1/commands", dependencies=[Depends(require_operator)])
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
        if command["action"] in {"start", "stop"}:
            # Written first, then carried out from the inbox: as durable as a
            # queued command, without waiting for the run's next tick. An order
            # command still waits for a tick, which holds the context it needs.
            try:
                store.drain_lifecycle()
                receipt = store.get(command["request_id"]) or receipt
            except sqlite3.Error:
                # Left queued, whole, unless this one was already done and only
                # the look for another failed: the receipt is read again to say
                # which. Either way the run's next tick carries out what is left.
                logger.warning(
                    "pause or resume could not all be carried out on arrival; the run's next "
                    "tick will carry out what is left",
                    exc_info=True,
                )
                with suppress(sqlite3.Error):
                    receipt = store.get(command["request_id"]) or receipt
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

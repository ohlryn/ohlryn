"""Explicit Basic-authorized transport to the separate durable command inbox."""

from __future__ import annotations

import json

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from ohlryn.application.live.control import CommandConflict, ControlStore, parse_command
from ohlryn.server.operator_auth import require_operator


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

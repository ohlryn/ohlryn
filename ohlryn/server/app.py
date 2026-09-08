"""FastAPI transport over the application-owned live observation reader."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from ohlryn.application.live.diagnostics import LiveDiagnosticsReader
from ohlryn.application.live.monitoring import RuntimeMonitorReader
from ohlryn.application.live.performance import LivePerformanceReader
from ohlryn.server.auth import (
    MONITOR_WS_PROTOCOL,
    bearer_token,
    token_matches,
    validate_access_token,
    websocket_is_authorized,
)
from ohlryn.server.dto import (
    DiagnosticsDTO,
    ObservationValueDTO,
    PerformanceDTO,
    RuntimeMonitorDTO,
    SnapshotDTO,
    SnapshotMessageDTO,
    delta_between,
)
from ohlryn.server.registry import RegisteredRuntime


def _validated_browser_origins(origins: Iterable[str]) -> tuple[str, ...]:
    validated: list[str] = []
    for origin in origins:
        parts = urlsplit(origin)
        try:
            port = parts.port
        except ValueError as error:
            raise ValueError("allowed browser origin must be an HTTP(S) origin") from error
        if (
            origin != origin.strip()
            or parts.scheme.casefold() not in {"http", "https"}
            or parts.hostname is None
            or parts.username is not None
            or parts.password is not None
            or parts.path
            or parts.query
            or parts.fragment
        ):
            raise ValueError("allowed browser origin must be an HTTP(S) origin")
        host = parts.hostname.casefold()
        if ":" in host:
            host = f"[{host}]"
        default_port = 80 if parts.scheme.casefold() == "http" else 443
        authority = host if port in {None, default_port} else f"{host}:{port}"
        normalized = f"{parts.scheme.casefold()}://{authority}"
        if normalized not in validated:
            validated.append(normalized)
    return tuple(validated)


def _websocket_origin_is_allowed(
    origin: str | None,
    host: str | None,
    request_scheme: str,
    allowed_origins: tuple[str, ...],
) -> bool:
    if origin is None:
        return True
    try:
        normalized = _validated_browser_origins([origin])[0]
    except (ValueError, IndexError):
        return False
    if normalized in allowed_origins:
        return True
    if host is None:
        return False
    try:
        origin_parts = urlsplit(normalized)
        host_parts = urlsplit(f"//{host}")
        origin_port = origin_parts.port or (80 if origin_parts.scheme == "http" else 443)
        request_origin_scheme = "https" if request_scheme in {"https", "wss"} else "http"
        host_port = host_parts.port or (80 if request_origin_scheme == "http" else 443)
    except ValueError:
        return False
    return (
        origin_parts.hostname is not None
        and host_parts.hostname is not None
        and origin_parts.scheme == request_origin_scheme
        and origin_parts.hostname.casefold() == host_parts.hostname.casefold()
        and origin_port == host_port
    )


def create_app(
    runtime_id: str,
    runtime_path: Path,
    *,
    poll_interval_seconds: float = 1.0,
    access_token: str | None = None,
    allowed_origins: Iterable[str] = (),
) -> FastAPI:
    """Create a read-only API for one bot runtime fixed at assembly time."""

    if not math.isfinite(poll_interval_seconds) or poll_interval_seconds <= 0:
        raise ValueError("poll interval must be positive")
    if access_token is not None:
        validate_access_token(access_token)
    browser_origins = _validated_browser_origins(allowed_origins)
    runtime = RegisteredRuntime(runtime_id, runtime_path)
    app = FastAPI(title="Ohlryn observation API", version="1")
    app.state.registered_runtime = runtime
    app.state.poll_interval_seconds = poll_interval_seconds
    app.state.monitor_auth_enabled = access_token is not None

    @app.middleware("http")
    async def authenticate_monitor(request: Request, call_next):
        if (
            access_token is not None
            and request.url.path.startswith("/api/v1/")
            and not token_matches(bearer_token(request.headers.get("authorization")), access_token)
        ):
            return JSONResponse(
                status_code=401,
                content={"detail": "authentication required"},
                headers={"WWW-Authenticate": "Bearer"},
            )
        return await call_next(request)

    if browser_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(browser_origins),
            allow_methods=["GET"],
            allow_headers=["Authorization"],
        )

    @app.get("/api/v1/snapshot", response_model=SnapshotDTO)
    async def get_snapshot() -> SnapshotDTO:
        return SnapshotDTO.from_observation(runtime.id, await runtime.reader.snapshot())

    @app.get(
        "/api/v1/performance",
        response_model=ObservationValueDTO[PerformanceDTO],
    )
    async def get_performance() -> ObservationValueDTO[PerformanceDTO]:
        return ObservationValueDTO[PerformanceDTO].model_validate(
            await LivePerformanceReader(runtime.path).read()
        )

    @app.get(
        "/api/v1/diagnostics",
        response_model=ObservationValueDTO[DiagnosticsDTO],
    )
    async def get_diagnostics(
        limit: int = Query(default=200, ge=1, le=1_000),
        cursor: str | None = Query(default=None, pattern=r"^(0|[1-9]\d*)$"),
        level: str | None = Query(default=None, pattern=r"^(info|warning|critical)$"),
    ) -> ObservationValueDTO[DiagnosticsDTO]:
        return ObservationValueDTO[DiagnosticsDTO].model_validate(
            await LiveDiagnosticsReader(runtime.path).read(
                limit=limit,
                cursor=cursor,
                severity=level,
            )
        )

    @app.get(
        "/api/v1/market",
        response_model=ObservationValueDTO[RuntimeMonitorDTO],
    )
    async def get_market() -> ObservationValueDTO[RuntimeMonitorDTO]:
        return ObservationValueDTO[RuntimeMonitorDTO].model_validate(
            await RuntimeMonitorReader(runtime.path).read()
        )

    @app.websocket("/api/v1/ws")
    async def observe_runtime(websocket: WebSocket) -> None:
        protocols = websocket.scope.get("subprotocols", [])
        if access_token is not None and not websocket_is_authorized(protocols, access_token):
            await websocket.close(code=4401, reason="authentication required")
            return
        if not _websocket_origin_is_allowed(
            websocket.headers.get("origin"),
            websocket.headers.get("host"),
            websocket.scope.get("scheme", "ws"),
            browser_origins,
        ):
            await websocket.close(code=4403, reason="origin not allowed")
            return
        selected_protocol = MONITOR_WS_PROTOCOL if MONITOR_WS_PROTOCOL in protocols else None
        await websocket.accept(subprotocol=selected_protocol)
        try:
            previous = SnapshotDTO.from_observation(runtime.id, await runtime.reader.snapshot())
            await websocket.send_json(SnapshotMessageDTO(snapshot=previous).model_dump(mode="json"))
            while True:
                try:
                    message = await asyncio.wait_for(
                        websocket.receive(), timeout=poll_interval_seconds
                    )
                except TimeoutError:
                    message = None
                if message is not None:
                    if message["type"] == "websocket.disconnect":
                        return
                    continue
                current = SnapshotDTO.from_observation(runtime.id, await runtime.reader.snapshot())
                if current.revision == previous.revision:
                    continue
                delta = delta_between(previous, current)
                payload = delta.model_dump(mode="json")
                payload["changes"] = {
                    name: value for name, value in payload["changes"].items() if value is not None
                }
                await websocket.send_json(payload)
                previous = current
        except WebSocketDisconnect:
            return

    return app


__all__ = ["create_app"]

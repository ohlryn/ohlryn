"""FastAPI transport over the application-owned live observation reader."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from ohlryn.application.live.control import ControlStore
from ohlryn.application.live.monitoring import RuntimeMonitorSource
from ohlryn.application.live.observation import LiveObservationSource
from ohlryn.application.live.performance import LivePerformanceReader
from ohlryn.server.auth import (
    MONITOR_WS_PROTOCOL,
    basic_is_authorized,
    bearer_token,
    token_matches,
    validate_access_token,
    validate_basic_credentials,
    websocket_is_authorized,
)
from ohlryn.server.control import install_control_routes
from ohlryn.server.dto import (
    ObservationValueDTO,
    PerformanceDTO,
    RuntimeMonitorDTO,
    SnapshotDTO,
    SnapshotMessageDTO,
    delta_between,
)
from ohlryn.server.operator_auth import OperatorAuthorization
from ohlryn.server.runtime import OperatorDocumentSource, ServedRuntime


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
    observations: LiveObservationSource,
    market: RuntimeMonitorSource,
    poll_interval_seconds: float = 1.0,
    access_token: str | None = None,
    basic_username: str | None = None,
    basic_password: str | None = None,
    allowed_origins: Iterable[str] = (),
    operator_writes_enabled: bool = False,
    bot_config: Path | None = None,
    live_config: Path | None = None,
    workspace: Path | None = None,
    reference_directory: Path | None = None,
    current: OperatorDocumentSource | None = None,
    analyzed_rows: Callable[..., list[dict[str, Any]] | None] | None = None,
) -> FastAPI:
    """Create an observation API, with separately opted-in operator commands.

    `observations` and `market` are how the run that hosts this server hands
    over its own state, and both are required. They used to be optional, and
    what filled the gap was a reader that parsed what a previous tick had
    written -- a fallback nobody chose, which is how a deployment that never
    passed them spent a year answering from files and calling a third of its
    own requests `runtime-updating`. A missing argument is now a refusal at
    assembly rather than a slow answer in production.

    `bot_config` is what turns the Web UI's own read routes on: naming the
    run's config document is what those routes need. `live_config` is its other
    half when the run was given one -- those routes re-read the documents, so a
    bot whose venue and runtime are stated separately needs both named or the
    screen refuses for the very split the deployment chose and what a deployment that
    does not serve a screen has no reason to have. Left out, the app is the
    engine's observation API and nothing else. `workspace`, `reference_directory`
    and `current` are the rest of what those routes read -- the strategy sources
    on disk, the risk references beside them, and the run's operator document,
    which it builds when asked. `analyzed_rows` is the one the run answers on demand:
    a chart's window of one instrument's analysed candles, which the run holds
    and does not publish. It is required wherever `bot_config` is, because a
    chart drawn without it loses its indicators and says nothing about it.
    """

    if not math.isfinite(poll_interval_seconds) or poll_interval_seconds <= 0:
        raise ValueError("poll interval must be positive")
    if access_token is not None:
        validate_access_token(access_token)
    validate_basic_credentials(basic_username, basic_password)
    if type(operator_writes_enabled) is not bool:
        raise ValueError("operator_writes_enabled must be boolean")
    if bot_config is not None and analyzed_rows is None:
        # The same rule `observations` and `market` are under, for the same
        # reason. Naming a config is saying this deployment serves the screen,
        # and every run that serves one can answer for its own analysed rows --
        # so the absence is always a wiring mistake, never a configuration.
        #
        # Left to degrade, it degrades quietly and in the one place hardest to
        # attribute: charts keep drawing, from the canonical candles, with the
        # indicator overlay simply gone. Refusing here costs the caller one
        # argument; the alternative costs someone an afternoon.
        raise ValueError(
            "serving the Web UI requires analyzed_rows: pass the run's own accessor "
            "(LiveApplication.analyzed_rows), or leave bot_config out to serve only "
            "the observation API"
        )
    # Basic credentials are the operator's identity, so having them is what
    # makes an operator. A separate opt-in flag would have to be true on every
    # deployment that logs in at all -- the existing UI signs in with the same
    # pair to read -- and a switch that is always on is a switch that can only
    # be wrong. The Bearer token stays read-only, which is the distinction that
    # does work.
    #
    # Writes asked for outright still have to name who is asking. Inferring an
    # operator from a deployment that never stated one would open a surface
    # nobody can be held to.
    if operator_writes_enabled and basic_username is None:
        raise ValueError("operator writes require explicit Basic credentials")
    writes_enabled = operator_writes_enabled or basic_username is not None
    authentication_enabled = access_token is not None or basic_username is not None
    challenges = []
    if basic_username is not None:
        challenges.append('Basic realm="ohlryn", charset="UTF-8"')
    if access_token is not None:
        challenges.append("Bearer")
    browser_origins = _validated_browser_origins(allowed_origins)
    runtime = ServedRuntime(
        runtime_id,
        runtime_path,
        observations,
        market,
        current=current,
        analyzed_rows=analyzed_rows,
    )
    app = FastAPI(title="Ohlryn observation API", version="1")
    app.state.served_runtime = runtime
    app.state.poll_interval_seconds = poll_interval_seconds
    app.state.monitor_auth_enabled = authentication_enabled
    if writes_enabled:
        assert basic_username is not None and basic_password is not None
        app.state.operator_authorization = OperatorAuthorization(
            basic_username, basic_password, browser_origins
        )

    @app.middleware("http")
    async def authenticate_monitor(request: Request, call_next):
        if (
            authentication_enabled
            and request.url.path.startswith("/api/v1/")
            and not (
                (
                    access_token is not None
                    and token_matches(
                        bearer_token(request.headers.get("authorization")), access_token
                    )
                )
                or basic_is_authorized(
                    request.headers.get("authorization"), basic_username, basic_password
                )
            )
        ):
            return JSONResponse(
                status_code=401,
                content={"detail": "authentication required"},
                headers={"WWW-Authenticate": ", ".join(challenges)},
            )
        return await call_next(request)

    if browser_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(browser_origins),
            allow_methods=["GET", "POST", "DELETE"] if writes_enabled else ["GET"],
            allow_headers=["Authorization", "Content-Type"],
        )

    if basic_username is not None:
        assert basic_password is not None
        install_control_routes(
            app,
            ControlStore(runtime.path),
            username=basic_username,
            password=basic_password,
            allowed_origins=browser_origins,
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
        "/api/v1/market",
        response_model=ObservationValueDTO[RuntimeMonitorDTO],
    )
    async def get_market() -> ObservationValueDTO[RuntimeMonitorDTO]:
        return ObservationValueDTO[RuntimeMonitorDTO].model_validate(await runtime.market.read())

    @app.websocket("/api/v1/ws")
    async def observe_runtime(websocket: WebSocket) -> None:
        protocols = websocket.scope.get("subprotocols", [])
        if authentication_enabled and not (
            (access_token is not None and websocket_is_authorized(protocols, access_token))
            or basic_is_authorized(
                websocket.headers.get("authorization"), basic_username, basic_password
            )
        ):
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

    if bot_config is not None:
        # Included on this app rather than beside it so the authentication
        # middleware above covers these routes too. It matches on `/api/v1/`,
        # which is where the Web UI's routes live, and a second app mounted
        # next to this one would be reachable without credentials.
        #
        # Imported here rather than at module scope: these routes read a live
        # run's config, trade store and risk references, and a deployment that
        # serves no screen should not pay for loading them.
        from ohlryn.server.console import create_router

        app.include_router(
            create_router(
                bot_config,
                registered=runtime,
                workspace=workspace,
                reference_directory=reference_directory,
                live_path=live_config,
            )
        )

    return app


__all__ = ["create_app"]

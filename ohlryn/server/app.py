"""FastAPI transport over the application-owned live observation reader."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse

from ohlryn.application.live.control import ControlStore
from ohlryn.application.live.monitoring import RuntimeMonitorSource
from ohlryn.application.live.observation import LiveObservationSource
from ohlryn.application.live.performance import LivePerformanceReader
from ohlryn.live.trace import TraceStage, traced
from ohlryn.server.auth import (
    basic_is_authorized,
    bearer_token,
    token_matches,
    validate_access_token,
    validate_basic_credentials,
)
from ohlryn.server.control import install_control_routes
from ohlryn.server.dto import ObservationValueDTO, PerformanceDTO, SnapshotDTO
from ohlryn.server.operator_auth import OperatorAuthorization
from ohlryn.server.runtime import OperatorDocumentSource, ServedRuntime
from ohlryn.server.trace import ApiTraceMiddleware

#: Below this a body is compressed on the loop rather than in a worker thread,
#: where the hop would cost more than the compression. It is also Starlette's
#: size below which an answer goes out uncompressed, but only for one sent in
#: a single piece -- and the authentication middleware here hands every body
#: on in pieces, which Starlette compresses whatever their size.
_COMPRESS_MINIMUM_SIZE = 1024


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


def create_app(
    runtime_id: str,
    runtime_path: Path,
    *,
    observations: LiveObservationSource,
    market: RuntimeMonitorSource,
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
    operator_commands: Callable[[str], Awaitable[None]] | None = None,
    manual_market: Any = None,
) -> FastAPI:
    """Create an observation API, with separately opted-in operator commands.

    `observations` and `market` are how the run that hosts this server hands
    over its own state, and both are required. They used to be optional, and
    what filled the gap was a reader that parsed what a previous tick had
    written -- a fallback nobody chose, which is how a deployment that never
    passed them spent a year answering from files and calling a third of its
    own requests `runtime-updating`. A missing argument is now a refusal at
    assembly rather than a slow answer in production. `market` -- the account
    and the quotes one tick observed -- is read by the Web UI's routes; it is
    not served on its own.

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
    `operator_commands` is the run's own order interface, which carries out an
    accepted operator command in the request or refuses it; without it an order
    command is refused, since nothing here could carry it out.
    """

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
        manual_market=manual_market,
    )
    app = FastAPI(title="Ohlryn observation API", version="1")
    app.state.served_runtime = runtime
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

    # Outermost, so what it compresses is what every other layer has finished
    # with, CORS headers included. A page of analysed candles is close to a
    # megabyte of JSON and this app runs on the trading tick's loop, so every
    # body worth compressing goes to a worker thread rather than only those
    # past Starlette's default 128KiB -- at level 6, zlib's default, which on
    # candles is within a few percent of 9's size at a third of its time.
    app.add_middleware(
        GZipMiddleware,
        minimum_size=_COMPRESS_MINIMUM_SIZE,
        compresslevel=6,
        thread_minimum_size=_COMPRESS_MINIMUM_SIZE,
    )

    if basic_username is not None:
        assert basic_password is not None
        install_control_routes(
            app,
            ControlStore(runtime.path),
            username=basic_username,
            password=basic_password,
            allowed_origins=browser_origins,
            commands=operator_commands,
        )

    @app.get("/api/v1/snapshot", response_model=SnapshotDTO)
    @traced(TraceStage.API_SNAPSHOT)
    async def get_snapshot() -> SnapshotDTO:
        return SnapshotDTO.from_observation(runtime.id, await runtime.reader.snapshot())

    @app.get(
        "/api/v1/performance",
        response_model=ObservationValueDTO[PerformanceDTO],
    )
    @traced(TraceStage.API_PERFORMANCE)
    async def get_performance() -> ObservationValueDTO[PerformanceDTO]:
        return ObservationValueDTO[PerformanceDTO].model_validate(
            await LivePerformanceReader(runtime.path).read()
        )

    console_routes = []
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

        console = create_router(
            bot_config,
            registered=runtime,
            workspace=workspace,
            reference_directory=reference_directory,
            live_path=live_config,
        )
        app.include_router(console)
        console_routes = console.routes

    app.add_middleware(ApiTraceMiddleware, routes=lambda: [*app.routes, *console_routes])
    return app


__all__ = ["create_app"]

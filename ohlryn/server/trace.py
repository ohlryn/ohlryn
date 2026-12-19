"""Record API responses at the ASGI boundary using declared route templates."""

from collections.abc import Callable, Sequence

from starlette.routing import BaseRoute, Match
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ohlryn.live.trace import TraceStage, trace_span

_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})


class ApiTraceMiddleware:
    def __init__(self, app: ASGIApp, *, routes: Callable[[], Sequence[BaseRoute]]) -> None:
        self.app = app
        self.routes = routes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/api/v1/"):
            await self.app(scope, receive, send)
            return

        with trace_span(TraceStage.HTTP_REQUEST, root=True) as attributes:
            method = scope["method"]
            attributes["http.request.method"] = method if method in _METHODS else "_OTHER"

            async def capture(message: Message) -> None:
                if message["type"] == "http.response.start":
                    status = message["status"]
                    attributes["http.response.status_code"] = status
                    if status >= 500:
                        attributes["error.type"] = str(status)
                await send(message)

            try:
                await self.app(scope, receive, capture)
            except Exception:
                if "http.response.status_code" not in attributes:
                    attributes["http.response.status_code"] = 500
                    attributes["http.response.started"] = 0
                raise
            finally:
                route = scope.get("route")
                if getattr(route, "path", None) is None:
                    # Authentication and CORS can answer before routing. Use the
                    # declared routes there too, never the incoming path.
                    route = next(
                        (route for route in self.routes() if route.matches(scope)[0] is Match.FULL),
                        None,
                    )
                if (path := getattr(route, "path", None)) is not None:
                    attributes["http.route"] = path

"""Reusable explicit operator authorization for application-owned addon routes."""

from __future__ import annotations

from dataclasses import dataclass, field

from fastapi import HTTPException, Request

from ohlryn.server.auth import basic_is_authorized


@dataclass(frozen=True, repr=False)
class OperatorAuthorization:
    username: str = field(repr=False)
    password: str = field(repr=False)
    allowed_origins: tuple[str, ...] = ()

    def authorize(self, request: Request) -> None:
        if not basic_is_authorized(
            request.headers.get("authorization"), self.username, self.password
        ):
            raise HTTPException(status_code=403, detail="operator authentication required")
        origin = request.headers.get("origin")
        if origin is not None and origin not in self.allowed_origins:
            raise HTTPException(status_code=403, detail="origin not allowed")
        has_body = (
            request.headers.get("content-length", "0") != "0"
            or "transfer-encoding" in request.headers
        )
        if request.method == "POST" or has_body:
            content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
            if content_type != "application/json":
                raise HTTPException(status_code=415, detail="application/json required")


async def require_operator(request: Request) -> None:
    """FastAPI dependency; Basic credentials alone never grant this capability."""
    policy = getattr(request.app.state, "operator_authorization", None)
    if not isinstance(policy, OperatorAuthorization):
        raise HTTPException(status_code=403, detail="operator writes are disabled")
    policy.authorize(request)

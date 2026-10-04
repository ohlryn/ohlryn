"""Deterministic Bybit V5 responses with no network or real credentials."""

from __future__ import annotations

import json
from typing import Any

from ohlryn.live import BybitFuturesClient, Secret


class FakeResponse:
    def __init__(
        self,
        payload: Any,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self._payload = payload
        self.status = status
        self.headers = headers or {}

    @property
    def ok(self) -> bool:
        return self.status < 400

    async def read(self) -> bytes:
        return json.dumps(self._payload, separators=(",", ":")).encode()

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None


class FakeSession:
    def __init__(self, responses: list[FakeResponse]) -> None:
        self._responses = list(responses)
        self.requests: list[dict[str, Any]] = []
        self.closed = False

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        self.requests.append({"method": method, "url": url, **kwargs})
        if not self._responses:
            raise AssertionError(f"unexpected extra request: {method} {url}")
        return self._responses.pop(0)

    async def close(self) -> None:
        self.closed = True


class FakeSyncResponse:
    def __init__(self, payload: Any, *, status: int = 200) -> None:
        self._payload = payload
        self.status_code = status
        self.history: tuple[()] = ()

    @property
    def ok(self) -> bool:
        return self.status_code < 400

    @property
    def content(self) -> bytes:
        return json.dumps(self._payload, separators=(",", ":")).encode()

    @property
    def text(self) -> str:
        return self.content.decode()


class FakeSyncSession:
    def __init__(self, responses: list[FakeSyncResponse]) -> None:
        self._responses = list(responses)
        self.requests: list[dict[str, Any]] = []
        self.closed = False

    def request(self, method: str, url: str, **kwargs: Any) -> FakeSyncResponse:
        self.requests.append({"method": method, "url": url, **kwargs})
        if not self._responses:
            raise AssertionError(f"unexpected extra request: {method} {url}")
        return self._responses.pop(0)

    def close(self) -> None:
        self.closed = True


def secret_pair() -> tuple[Secret, Secret]:
    return Secret("test-key"), Secret("test-secret")


def client_with(*responses: FakeResponse) -> tuple[BybitFuturesClient, FakeSession]:
    """A Bybit client whose transport answers with ``responses``, in order."""

    api_key, secret_key = secret_pair()
    client = BybitFuturesClient(api_key=api_key, secret_key=secret_key)
    session = FakeSession(list(responses))
    client.async_session = session
    return client, session


def ok(result: dict) -> FakeResponse:
    return FakeResponse({"retCode": 0, "retMsg": "OK", "result": result})

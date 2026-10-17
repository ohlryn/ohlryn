"""The monitor compresses its answers, and does it off the loop the trading tick runs on."""

import json
import threading

import httpx
import pytest
from _hosted_observation import hosted_app

#: About the shape of a page of candles -- keys repeated on every row, which is
#: what gzip shrinks twelve-fold -- and well under Starlette's own 128KiB
#: threshold for compressing in a worker thread, which this app lowers.
_ROWS = [
    {"time": 1_700_000_000 + 900 * n, "open": 100.5 + n, "close": 101.25 + n, "indicators": {}}
    for n in range(300)
]
_TOKEN = "monitor-access-token-for-tests-32"


def _app(tmp_path, seen: dict | None = None):
    app = hosted_app("canary", tmp_path / "runtime", access_token=_TOKEN)

    @app.get("/api/v1/rows")
    async def rows():
        if seen is not None:
            seen["handler"] = threading.get_ident()
        return _ROWS

    return app


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": f"Bearer {_TOKEN}"},
    )


@pytest.mark.asyncio
async def test_a_large_answer_is_gzipped_for_a_client_that_accepts_it(tmp_path):
    """gzip을 받는 클라이언트에는 큰 응답을 압축해서 보내고, 풀면 원래 JSON이다."""

    async with _client(_app(tmp_path)) as client:
        response = await client.get("/api/v1/rows", headers={"Accept-Encoding": "gzip"})
        plain = await client.get("/api/v1/rows", headers={"Accept-Encoding": "identity"})

    assert response.status_code == 200
    assert response.headers["content-encoding"] == "gzip"
    assert "Accept-Encoding" in response.headers["vary"]
    raw = len(json.dumps(_ROWS, separators=(",", ":")).encode())
    async with _client(_app(tmp_path)) as client:
        async with client.stream(
            "GET", "/api/v1/rows", headers={"Accept-Encoding": "gzip"}
        ) as streamed:
            sent = len(b"".join([chunk async for chunk in streamed.aiter_raw()]))
    assert sent * 5 < raw
    assert response.json() == _ROWS
    assert "content-encoding" not in plain.headers
    assert plain.json() == _ROWS


@pytest.mark.asyncio
async def test_compression_runs_off_the_loop(tmp_path, monkeypatch):
    """압축은 루프 스레드가 아니라 worker 스레드에서 돈다 — 그 루프가 거래 tick도 돌린다.

    Starlette는 128KiB 이상만 스레드로 보낸다. 그 아래 응답도 루프에서 압축하지 않는지 본다.
    """

    from starlette.middleware.gzip import GZipResponder

    seen: dict = {"compress": []}
    original = GZipResponder._compress_body

    def recording(self, body, more_body):
        if body:
            seen["compress"].append(threading.get_ident())
        return original(self, body, more_body)

    monkeypatch.setattr(GZipResponder, "_compress_body", recording)
    async with _client(_app(tmp_path, seen)) as client:
        response = await client.get("/api/v1/rows", headers={"Accept-Encoding": "gzip"})

    assert response.headers["content-encoding"] == "gzip"
    assert seen["handler"] == threading.get_ident()
    assert seen["compress"]
    assert seen["handler"] not in seen["compress"]


@pytest.mark.asyncio
async def test_an_unauthenticated_request_is_still_refused_plainly(tmp_path):
    """압축 계층이 바깥에 있어도 인증 거부는 그대로 보인다."""

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app(tmp_path)), base_url="http://test"
    ) as client:
        denied = await client.get("/api/v1/rows", headers={"Accept-Encoding": "gzip"})

    assert denied.status_code == 401
    assert denied.json() == {"detail": "authentication required"}

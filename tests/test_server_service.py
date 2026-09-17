"""The ASGI server this package ships, and what its two odd choices buy.

Both are about the run rather than about HTTP: the signal handlers it declines
to install, and the shield that lets a cancelled run release its port. A test
that only checked "it answers" would pass with either of them wrong.
"""

from __future__ import annotations

import asyncio
import socket
from contextlib import suppress

import httpx
from fastapi import FastAPI

from ohlryn.server import ApiService


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _app() -> FastAPI:
    app = FastAPI()

    @app.get("/ping")
    async def ping() -> dict[str, bool]:
        return {"ok": True}

    return app


async def _answered(port: int) -> bool:
    for _ in range(100):
        await asyncio.sleep(0.05)
        try:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
                if (await client.get("/ping", timeout=1.0)).status_code == 200:
                    return True
        except httpx.HTTPError:
            continue
    return False


async def test_the_attached_service_binds_and_answers() -> None:
    port = _free_port()
    service = ApiService(_app(), host="127.0.0.1", port=port)
    serving = asyncio.create_task(service.serve())
    try:
        assert await _answered(port)
    finally:
        serving.cancel()
        with suppress(asyncio.CancelledError):
            await serving


async def test_a_cancelled_run_leaves_the_port_free_for_the_next_one() -> None:
    """이것이 shield 가 사는 이유다.

    취소가 uvicorn 을 제자리에서 무너뜨리면 리스닝 소켓이 객체가 수거될 때까지
    남고, 다음 기동이 "주소가 이미 쓰이는 중" 으로 실패한다 -- 재시작이 자기
    포트에 다시 붙지 못하는 것은 남의 프로세스와의 포트 충돌처럼 보인다.
    """

    port = _free_port()
    first = ApiService(_app(), host="127.0.0.1", port=port)
    serving = asyncio.create_task(first.serve())
    assert await _answered(port)

    serving.cancel()
    with suppress(asyncio.CancelledError):
        await serving

    # 같은 포트로 다시 뜬다. 소켓이 남아 있었다면 여기서 실패한다.
    second = ApiService(_app(), host="127.0.0.1", port=port)
    again = asyncio.create_task(second.serve())
    try:
        assert await _answered(port)
    finally:
        again.cancel()
        with suppress(asyncio.CancelledError):
            await again

"""What the transport does when it cannot do its job.

The happy path is exercised wherever a run is assembled. What is here is the one
failure a first deployment actually hits -- a port something else on the host
already holds -- and the property that makes it useful: it is found *before* the
run starts trading, not after.
"""

from __future__ import annotations

import asyncio
import socket

import pytest
from fastapi import FastAPI

from ohlryn.application.live.errors import LiveApplicationError
from ohlryn.server.service import ApiService


@pytest.fixture
def taken() -> int:
    """A port held by something else, which is what a busy host looks like."""

    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    holder.bind(("127.0.0.1", 0))
    holder.listen(1)
    try:
        yield holder.getsockname()[1]
    finally:
        holder.close()


def test_a_port_it_cannot_take_is_refused_before_anything_is_served(taken: int) -> None:
    """주소를 못 잡으면 만들어지지도 않는다.

    이것이 이 설계의 요점이다. 서비스를 세우는 것은 실행이 시작되기 전이므로,
    여기서 거절하면 첫 틱 전에 거절된다. uvicorn 에 맡기면 주소는 루프가 이미
    거래하고 있을 때 잡히고, 배포가 받는 것은 아무도 볼 수 없는 채로 도는 봇이다.
    """

    with pytest.raises(LiveApplicationError) as refused:
        ApiService(FastAPI(), host="127.0.0.1", port=taken)

    assert f"127.0.0.1:{taken}" in str(refused.value)
    assert "in use" in str(refused.value).lower()


def test_the_address_is_held_from_the_moment_it_is_checked() -> None:
    """확인하는 방법이 잡는 것이다 -- 물어보고 나중에 잡으면 그 사이가 창이 된다."""

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    service = ApiService(FastAPI(), host="127.0.0.1", port=port)
    try:
        # 이미 우리 것이므로 같은 주소를 다시 잡으려는 쪽이 거절당한다.
        with pytest.raises(LiveApplicationError):
            ApiService(FastAPI(), host="127.0.0.1", port=port)
    finally:
        service.close()


def test_a_service_built_and_never_served_gives_the_address_back() -> None:
    """실행이 다른 이유로 거절되면 그 주소가 남아 있을 이유가 없다.

    첫 서비스의 참조를 계속 들고 있는 것이 이 테스트의 요점이다. 놓아 버리면
    가비지 컬렉터가 소켓을 닫아 주므로, `close()` 가 아무것도 하지 않아도 두
    번째 bind 가 성공한다 -- 성질이 아니라 CPython 의 refcount 를 시험하게 된다.
    """

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    first = ApiService(FastAPI(), host="127.0.0.1", port=port)
    first.close()

    # `first` 가 아직 살아 있는 채로. 닫힌 것이 close() 때문이어야 성공한다.
    second = ApiService(FastAPI(), host="127.0.0.1", port=port)
    second.close()
    assert first is not None


async def test_a_startup_that_ends_itself_is_an_exception_asyncio_will_hold() -> None:
    """uvicorn 은 startup 이 실패하면 sys.exit(1) 을 부른다 -- BaseException 이다.

    그러면 asyncio 가 태스크에 담지 않고 루프로 다시 던지므로, 실패한 서비스를
    보고하도록 지어진 실행의 감독이 그것을 보지 못한다. 태스크에 담기는 것이
    요점이다.
    """

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    service = ApiService(FastAPI(), host="127.0.0.1", port=port)

    async def refuse_to_start(*_args, **_kwargs):
        raise SystemExit(1)

    service._server.serve = refuse_to_start  # type: ignore[method-assign]
    task = asyncio.create_task(service.serve())

    await asyncio.wait([task], timeout=10)

    assert task.done() and not task.cancelled()
    assert isinstance(task.exception(), LiveApplicationError)

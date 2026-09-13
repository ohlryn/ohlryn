"""What a run does for a service that lives inside it, and what it hands that service.

A deployment that wants one process rather than two puts its HTTP transport
here: attached to the run, started under the acquired runtime directory, taken
down before it is released. These tests pin the three things such a service
depends on -- that it is actually started, that it does not outlive the run, and
that the observation it reads is a whole tick that stays whole while it is read.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from test_live_runner import _enabled_config

from ohlryn.application.live.composition import compose_live_run
from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.errors import LiveApplicationError
from ohlryn.application.live.runner import LiveApplication
from ohlryn.live import SystemClock


@pytest.fixture(autouse=True)
def _demo_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "demo-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "demo-secret")


def _application(tmp_path: Path) -> LiveApplication:
    config = _enabled_config(tmp_path)
    return LiveApplication(compose_live_run(load_live_run_config(config)), clock=SystemClock())


class _Recorder:
    """A service that records that it ran and whether it was cancelled."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancelled = False

    async def serve(self) -> None:
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


async def test_an_attached_service_runs_beside_the_loop_and_stops_with_it(
    tmp_path: Path,
) -> None:
    """서비스는 run이 도는 동안 살아 있고 run이 끝나면 함께 내려간다."""

    application = _application(tmp_path)
    service = _Recorder()
    application.attach(service)

    summary = await application.run(max_ticks=1)

    assert summary.ticks == 1
    assert service.started.is_set()
    assert service.cancelled


async def test_a_service_that_fails_is_reported_rather_than_swallowed(tmp_path: Path) -> None:
    """시작하자마자 죽은 endpoint는 조용한 endpoint와 구분되어야 한다."""

    class Failing:
        async def serve(self) -> None:
            raise RuntimeError("the transport could not bind")

    application = _application(tmp_path)
    application.attach(Failing())

    with pytest.raises(RuntimeError, match="could not bind"):
        await application.run(max_ticks=1)


async def test_one_failing_service_does_not_stop_the_others(tmp_path: Path) -> None:
    """한 서비스의 실패가 다른 서비스를 대신 죽이지 않는다."""

    class Failing:
        async def serve(self) -> None:
            raise RuntimeError("the transport could not bind")

    application = _application(tmp_path)
    survivor = _Recorder()
    application.attach(survivor)
    application.attach(Failing())

    with pytest.raises(RuntimeError):
        await application.run(max_ticks=1)

    assert survivor.started.is_set()


async def test_attaching_after_the_run_started_is_refused(tmp_path: Path) -> None:
    """이미 시작한 run에 붙이면 시작되지 않은 채 조용히 남는다 — 거부한다."""

    application = _application(tmp_path)

    class Attaching:
        async def serve(self) -> None:
            await asyncio.Event().wait()

    await application.run(max_ticks=1)

    with pytest.raises(LiveApplicationError, match="before the run starts"):
        application.attach(Attaching())


async def test_current_is_none_until_a_tick_has_completed(tmp_path: Path) -> None:
    """한 tick도 못 끝낸 프로세스의 정직한 답은 빈 문서가 아니라 None이다."""

    application = _application(tmp_path)
    observed: list[object] = []

    class Peeking:
        async def serve(self) -> None:
            observed.append(application.current)
            await asyncio.Event().wait()

    application.attach(Peeking())

    await application.run(max_ticks=1)

    assert observed == [None]
    assert application.current is not None


async def test_a_held_observation_stays_whole_when_the_next_tick_publishes(
    tmp_path: Path,
) -> None:
    """읽는 쪽이 든 참조는 다음 tick이 발행돼도 그 tick의 답으로 남는다.

    교체이지 수정이 아니라는 것이 in-memory 읽기 seam의 안전성 근거 전부다.
    느린 핸들러가 직렬화하는 도중 tick이 같은 mapping을 고치면 응답 하나에
    서로 다른 두 tick이 섞인다. 여기서는 tick 경계마다 참조와 그 시점의 복사본을
    함께 잡아, 이후 tick이 앞선 참조를 건드리지 않았음을 확인한다.
    """

    application = _application(tmp_path)
    held: list[tuple[object, dict]] = []
    publish = application._publish_operator

    async def capture(context):
        await publish(context)
        document = application.current
        assert document is not None
        # The copy is taken the moment the reference is: whatever a later tick
        # does, this is what a reader holding it was reading.
        held.append((document, dict(document)))

    application._publish_operator = capture  # type: ignore[method-assign]

    summary = await application.run(max_ticks=2)

    assert summary.ticks == 2
    assert len(held) == 2
    assert held[0][0] is not held[1][0]
    for document, copied in held:
        assert dict(document) == copied
    assert application.current is held[-1][0]

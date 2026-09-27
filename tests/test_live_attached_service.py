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


async def test_the_run_answers_for_itself_while_a_tick_is_in_flight(tmp_path: Path) -> None:
    """실제 run에서, tick이 도는 중에 물어도 섹션이 비지 않는다."""

    from ohlryn.application.live.observation import Availability, ProcessStatus

    application = _application(tmp_path)
    during: list[object] = []
    tick = application._tick

    async def capture(coordinator, safety, context, now):
        # `_tick` runs between `tick_started` and `tick_completed` -- the window
        # the observation used to be blanked for.
        during.append(await application.observations.snapshot())
        await tick(coordinator, safety, context, now)

    application._tick = capture  # type: ignore[method-assign]

    await application.run(max_ticks=1)

    assert len(during) == 1
    beside = during[0]
    assert beside.process.value is not None
    assert beside.process.value.status is ProcessStatus.UPDATING
    assert beside.orders.availability is Availability.AVAILABLE
    assert beside.evidence.availability is Availability.AVAILABLE

    stopped = await application.observations.snapshot()
    assert stopped.process.value is not None
    assert stopped.process.value.status is ProcessStatus.STOPPED
    assert stopped.orders.availability is Availability.AVAILABLE
    assert stopped.strategies.availability is Availability.AVAILABLE


async def test_asking_before_the_run_starts_is_answered_not_refused(tmp_path: Path) -> None:
    """붙은 transport가 run보다 먼저 물어도 예외가 아니라 '아직 없다'가 온다.

    서비스는 runtime 디렉터리를 쥔 뒤, 그러나 첫 tick보다 먼저 시작한다. 그
    구간에서 물어도 답이 있어야 하고, 아예 run 이전이라면 그 답은 '아직
    관측된 것이 없다'이지 빈 스냅샷이 아니다.
    """

    from ohlryn.application.live.observation import (
        Availability,
        AvailabilityReason,
        ProcessStatus,
    )

    application = _application(tmp_path)

    before = await application.observations.snapshot()
    assert before.revision.startswith("unavailable:observation-not-recorded")
    for section in (before.process, before.orders, before.strategies, before.evidence):
        assert section.availability is Availability.UNKNOWN
        assert section.reason is AvailabilityReason.OBSERVATION_NOT_RECORDED
        assert section.value is None

    opening: list[object] = []

    class Peeking:
        async def serve(self) -> None:
            opening.append(await application.observations.snapshot())
            await asyncio.Event().wait()

    application.attach(Peeking())

    await application.run(max_ticks=1)

    assert len(opening) == 1
    snapshot = opening[0]
    # How far the run had got before this task was first scheduled is the event
    # loop's business, and the start-up path no longer awaits any I/O to hand it
    # a turn. So the moment is not pinned here -- what is pinned is that the run
    # answered for itself at whatever moment it was: a live lifecycle rather
    # than "no observation", every section an answer rather than a refusal, and
    # no empty list standing in for a section with no source yet. The moments
    # that do decide those values are pinned where they are deterministic, in
    # the test below and in the in-process observation tests.
    assert snapshot.process.value is not None
    assert snapshot.process.value.status in {
        ProcessStatus.STARTING,
        ProcessStatus.RUNNING,
        ProcessStatus.UPDATING,
    }
    for section in (snapshot.process, snapshot.orders, snapshot.strategies, snapshot.evidence):
        assert section.availability is not Availability.UNAVAILABLE
        assert section.reason is not AvailabilityReason.OBSERVATION_NOT_RECORDED
    assert snapshot.orders.value is None or snapshot.orders.value == ()


async def test_orders_stay_unknown_until_the_run_reads_back_what_was_resting(
    tmp_path: Path,
) -> None:
    """복구 전 빈 주문 목록은 「없다」가 아니라 「아직 모른다」다.

    coordinator는 생성 직후 비어 있고, 지난 실행이 남긴 주문은 그 뒤에야 읽힌다.
    그 사이를 available·빈 목록으로 답하면, 재시작을 지켜보는 운영자는 바로 그
    재시작의 이유인 주문들이 사라졌다 돌아오는 것을 보게 된다.
    """

    from ohlryn.application.live.observation import Availability, AvailabilityReason

    application = _application(tmp_path)
    recover = application._recover
    during: list[object] = []

    async def capture(coordinator, venue, **kwargs):
        during.append(await application.observations.snapshot())
        await recover(coordinator, venue, **kwargs)

    application._recover = capture  # type: ignore[method-assign]

    await application.run(max_ticks=1)

    assert len(during) == 1
    assert during[0].orders.availability is Availability.UNKNOWN
    assert during[0].orders.reason is AvailabilityReason.EXECUTION_NOT_OPENED


async def test_the_api_a_host_assembles_answers_from_the_run_it_is_attached_to(
    tmp_path: Path,
) -> None:
    """배포가 실제로 하는 배선. run 이 자기 관측·시장 source 를 API 에 넘긴다.

    `create_app` 은 둘 다 필수로 받는다. 예전에는 빠뜨려도 조용히 파일 리더로
    떨어졌고, 그래서 한 배포가 내내 파일을 읽으면서 자기 요청의 3 분의 1 을
    `runtime-updating` 으로 거절하고 있었다. 이제는 조립할 때 거절한다.
    """

    from fastapi.testclient import TestClient

    from ohlryn.server import create_app

    application = _application(tmp_path)
    app = create_app(
        "canary",
        tmp_path / "runtime",
        observations=application.observations,
        market=application.market,
    )
    application.attach(_Recorder())

    await application.run(max_ticks=1)

    client = TestClient(app)
    snapshot = client.get("/api/v1/snapshot")
    market = client.get("/api/v1/market")

    assert snapshot.status_code == market.status_code == 200
    assert snapshot.json()["process"]["value"]["ticks"] == 1
    assert snapshot.json()["orders"]["availability"] == "available"
    assert market.json()["availability"] == "available"
    assert market.json()["value"]["strategies"]["availability"] == "available"


async def test_an_api_assembled_without_the_run_is_refused_rather_than_served(
    tmp_path: Path,
) -> None:
    """조용한 폴백이 없다는 것을 조립 시점에서 확인한다."""

    import pytest as _pytest

    from ohlryn.server import create_app

    with _pytest.raises(TypeError, match="observations"):
        create_app("canary", tmp_path / "runtime")  # type: ignore[call-arg]


async def test_the_run_slices_analysed_candles_for_a_chart_when_the_chart_asks(
    tmp_path: Path,
) -> None:
    """차트가 무는 창은 발행 문서가 아니라 그때 프레임에서 잘린다.

    발행 문서는 종목마다 분석의 모양(열과 as_of)만 싣는다. 내용을 미리 풀어
    담으면 보유분 전체 -- `max(5000, budget + 500)`봉 -- 를 종목마다 행별 dict로
    들고 있어야 하고, 정작 요청은 한 종목의 한 구간만 묻는다.
    """

    application = _application(tmp_path)
    sliced = []
    publish = application._publish_operator

    async def capture(context):
        await publish(context)
        document = application.current
        assert document is not None
        observed = document["strategies"][0]
        instrument = observed["instruments"][0]
        sliced.append(
            (
                observed["strategy_id"],
                instrument,
                application.analyzed_rows(
                    observed["strategy_id"], instrument["instrument_id"], limit=2
                ),
            )
        )

    application._publish_operator = capture  # type: ignore[method-assign]

    await application.run(max_ticks=1)

    strategy_id, instrument, rows = sliced[-1]
    assert "rows" not in instrument
    assert instrument["columns"]
    assert rows is not None
    assert 0 < len(rows) <= 2
    assert set(instrument["columns"]) <= set(rows[-1])
    # 없는 전략·없는 종목은 빈 창이 아니라 「이 run 의 것이 아니다」다. 소비자는
    # 그때 지표 없는 정본 캔들로 물러서므로, 두 답이 섞이면 차트의 출처가
    # 조용히 달라진다.
    assert application.analyzed_rows("not-composed", instrument["instrument_id"]) is None
    assert application.analyzed_rows(strategy_id, "ETH/USDT:USDT") is None


async def test_the_chart_a_deployment_serves_is_drawn_from_the_run_it_lives_in(
    tmp_path: Path,
) -> None:
    """한 프로세스가 자기 관측과 자기 화면을 함께 답한다 — 같은 run 에서.

    화면의 캔들 라우트는 발행 문서에서 행을 읽던 것이었고 그 행은 문서에서
    빠졌다. 여기서 고정하는 것은 그 자리를 run 의 접근자가 실제로 메운다는
    것이다 — 흉내 낸 접근자가 아니라, 배포가 넘기는 바로 그것으로.
    """

    from urllib.parse import quote

    from fastapi.testclient import TestClient

    from ohlryn.server import create_app

    config = _enabled_config(tmp_path)
    resolved = load_live_run_config(config)
    application = LiveApplication(compose_live_run(resolved), clock=SystemClock())

    await application.run(max_ticks=1)

    document = application.current
    assert document is not None
    observed = document["strategies"][0]
    instrument = observed["instruments"][0]
    assert "rows" not in instrument

    app = create_app(
        "canary",
        resolved.runtime.directory,
        observations=application.observations,
        market=application.market,
        bot_config=config,
        workspace=resolved.workspace,
        current=lambda: application.current,
        analyzed_rows=application.analyzed_rows,
    )
    client = TestClient(app)
    pair = quote(instrument["instrument_id"], safe="")
    candles = client.get(f"/api/v1/console/{pair}/candles?limit=3")

    assert candles.status_code == 200, candles.text
    drawn = candles.json()
    assert 0 < len(drawn) <= 3
    # 정본 캔들 폴백과 구별되는 지점. 폴백은 `signals` 를 빈 dict 로 내려보낸다
    # -- 원장의 봉에는 전략이 무엇을 판정했는지가 없기 때문이다. 네 판정이 값과
    # 함께 도착했다는 것은 이 창이 run 의 분석에서 왔다는 뜻이다.
    assert set(drawn[-1]["signals"]) == {
        "enter_long",
        "enter_short",
        "exit_long",
        "exit_short",
    }
    assert drawn[-1]["signals"]["enter_long"] is True
    # 이 예제 전략은 chart 를 선언하지 않는다. 선언한 이름만 오버레이로 실린다.
    assert drawn[-1]["indicators"] == {}
    assert [row["time"] for row in drawn] == sorted(row["time"] for row in drawn)

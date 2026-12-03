"""The one queue every piece of live work goes through.

What is pinned: a timer fires at its moment and not before, an event is due
at once, the most urgent due task runs first, grouped timers run as one
call, a posted key coalesces, a task that raises does not end the queue, and
a caller waiting on a task is answered -- or told the run stopped.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from ohlryn.application.live.schedule import LiveScheduler, Priority

T0 = datetime(2026, 10, 13, 12, 0, tzinfo=UTC)


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now_at = now

    def now(self) -> datetime:
        return self.now_at


def _scheduler() -> tuple[LiveScheduler, _Clock]:
    clock = _Clock(T0)
    return LiveScheduler(clock.now), clock


def _recorder(log: list, name: str):
    async def run(now, payloads):
        log.append((name, now, payloads))

    return run


async def test_a_timer_fires_at_its_moment_and_not_before() -> None:
    scheduler, clock = _scheduler()
    log: list = []
    scheduler.at(
        "a", T0 + timedelta(seconds=5), _recorder(log, "a"), priority=Priority.DECISION, label="a"
    )

    assert await scheduler.run_due(T0 + timedelta(seconds=4)) == 0
    assert log == []
    assert await scheduler.run_due(T0 + timedelta(seconds=5)) == 1
    assert log == [("a", T0 + timedelta(seconds=5), (None,))]
    # Fired once: the timer is gone.
    assert scheduler.timer_at("a") is None
    assert await scheduler.run_due(T0 + timedelta(seconds=6)) == 0


async def test_the_most_urgent_due_task_runs_first_whatever_was_set_first() -> None:
    scheduler, _ = _scheduler()
    log: list = []
    scheduler.at("decide", T0, _recorder(log, "decide"), priority=Priority.DECISION, label="d")
    scheduler.at(
        "maintain", T0, _recorder(log, "maintain"), priority=Priority.MAINTENANCE, label="m"
    )
    scheduler.post("event", _recorder(log, "event"), priority=Priority.EVENT, label="e")
    scheduler.at("protect", T0, _recorder(log, "protect"), priority=Priority.PROTECT, label="p")

    await scheduler.run_due(T0)

    assert [entry[0] for entry in log] == ["protect", "event", "decide", "maintain"]


async def test_timers_sharing_a_group_due_together_run_as_one_call() -> None:
    scheduler, _ = _scheduler()
    log: list = []
    for name in ("first", "second"):
        scheduler.at(
            ("candle", name),
            T0,
            _recorder(log, "candle"),
            priority=Priority.DECISION,
            label="candle",
            payload=name,
            group="candle",
        )
    scheduler.at(
        ("candle", "later"),
        T0 + timedelta(seconds=1),
        _recorder(log, "candle"),
        priority=Priority.DECISION,
        label="candle",
        payload="later",
        group="candle",
    )

    assert await scheduler.run_due(T0) == 1

    assert log == [("candle", T0, ("first", "second"))]
    assert scheduler.timer_at(("candle", "later")) == T0 + timedelta(seconds=1)


async def test_a_posted_key_is_queued_once_until_it_runs() -> None:
    scheduler, _ = _scheduler()
    log: list = []

    assert scheduler.post("prices", _recorder(log, "prices"), priority=Priority.PROTECT, label="p")
    assert not scheduler.post(
        "prices", _recorder(log, "prices"), priority=Priority.PROTECT, label="p"
    )
    assert await scheduler.run_due(T0) == 1
    assert scheduler.post("prices", _recorder(log, "prices"), priority=Priority.PROTECT, label="p")
    assert await scheduler.run_due(T0) == 1

    assert len(log) == 2


async def test_a_timer_registered_again_under_its_key_replaces_the_first() -> None:
    scheduler, _ = _scheduler()
    log: list = []
    scheduler.at("a", T0, _recorder(log, "early"), priority=Priority.DECISION, label="a")
    scheduler.at(
        "a",
        T0 + timedelta(seconds=9),
        _recorder(log, "late"),
        priority=Priority.DECISION,
        label="a",
    )

    assert await scheduler.run_due(T0) == 0
    assert scheduler.next_due_at() == T0 + timedelta(seconds=9)


async def test_a_task_that_raises_is_reported_and_the_queue_goes_on() -> None:
    scheduler, _ = _scheduler()
    log: list = []
    failures: list[str] = []
    scheduler.on_failure(lambda error, label: failures.append(label))

    async def broken(now, payloads):
        raise RuntimeError("no")

    scheduler.at("broken", T0, broken, priority=Priority.PROTECT, label="broken")
    scheduler.at("next", T0, _recorder(log, "next"), priority=Priority.DECISION, label="next")

    assert await scheduler.run_due(T0) == 2

    assert failures == ["broken"]
    assert [entry[0] for entry in log] == ["next"]
    assert scheduler.stats()["failed"] == 1


async def test_a_caller_waiting_on_a_task_is_answered_when_it_ran() -> None:
    scheduler, _ = _scheduler()
    stopping = asyncio.Event()
    serving = asyncio.create_task(scheduler.serve(stopping))
    await asyncio.sleep(0)
    log: list = []

    await scheduler.run_now("op", _recorder(log, "op"), priority=Priority.EVENT, label="op")

    assert [entry[0] for entry in log] == ["op"]
    stopping.set()
    await serving


async def test_a_caller_waiting_on_a_task_sees_its_failure() -> None:
    scheduler, _ = _scheduler()
    stopping = asyncio.Event()
    serving = asyncio.create_task(scheduler.serve(stopping))
    await asyncio.sleep(0)

    async def broken(now, payloads):
        raise ValueError("refused")

    with pytest.raises(ValueError, match="refused"):
        await scheduler.run_now("op", broken, priority=Priority.EVENT, label="op")

    stopping.set()
    await serving


async def test_with_nobody_serving_a_waiting_caller_is_answered_at_once() -> None:
    """A check that drives the run by hand still gets its command carried out."""

    scheduler, _ = _scheduler()
    log: list = []

    await scheduler.run_now("op", _recorder(log, "op"), priority=Priority.EVENT, label="op")

    assert [entry[0] for entry in log] == ["op"]


async def test_shutdown_fails_whoever_is_still_waiting() -> None:
    scheduler, _ = _scheduler()
    stopping = asyncio.Event()
    running = asyncio.Event()
    release = asyncio.Event()
    submitting = asyncio.Event()

    async def slow(now, payloads):
        running.set()
        await release.wait()

    async def submit():
        submitting.set()
        await scheduler.run_now("op", _recorder([], "op"), priority=Priority.EVENT, label="op")

    scheduler.post("slow", slow, priority=Priority.PROTECT, label="slow")
    serving = asyncio.create_task(scheduler.serve(stopping))
    try:
        await running.wait()
        waiting = asyncio.create_task(submit())
        # submit queues the work before yielding at run_now's pending future.
        await submitting.wait()
        scheduler.shutdown()
        with pytest.raises(RuntimeError, match="stopped"):
            await waiting
    finally:
        stopping.set()
        release.set()
        await serving


async def _until(predicate, *, seconds: float = 5.0) -> None:
    """Wait for the serving loop to have done something, however loaded the machine is."""

    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while not predicate():
        assert loop.time() < deadline, "the serving loop did not get there"
        await asyncio.sleep(0.005)


async def test_the_serving_loop_sleeps_until_the_next_moment_and_wakes_for_an_event() -> None:
    scheduler, clock = _scheduler()
    stopping = asyncio.Event()
    log: list = []
    scheduler.at(
        "far",
        T0 + timedelta(hours=1),
        _recorder(log, "far"),
        priority=Priority.DECISION,
        label="far",
    )
    serving = asyncio.create_task(scheduler.serve(stopping))
    await asyncio.sleep(0.05)
    assert log == [], "nothing is due for an hour"

    scheduler.post("now", _recorder(log, "now"), priority=Priority.EVENT, label="now")
    await _until(lambda: len(log) == 1)
    assert [entry[0] for entry in log] == ["now"]

    # A clock moved by hand says so.
    clock.now_at = T0 + timedelta(hours=1)
    scheduler.wake()
    await _until(lambda: len(log) == 2)
    assert [entry[0] for entry in log] == ["now", "far"]

    stopping.set()
    await serving


async def test_the_stats_say_how_late_and_how_long() -> None:
    scheduler, _ = _scheduler()

    async def slowish(now, payloads):
        await asyncio.sleep(0.01)

    scheduler.at("s", T0, slowish, priority=Priority.DECISION, label="slowish")
    await scheduler.run_due(T0 + timedelta(seconds=2))

    stats = scheduler.stats()
    assert stats["ran"] == 1
    assert stats["by_label"]["slowish"]["late_seconds"] == 2.0
    assert stats["by_label"]["slowish"]["took_seconds"] > 0
    assert stats["longest_label"] == "slowish"


def test_a_naive_moment_is_refused() -> None:
    scheduler, _ = _scheduler()
    with pytest.raises(ValueError, match="timezone"):
        scheduler.at(
            "a", datetime(2026, 1, 1), _recorder([], "a"), priority=Priority.DECISION, label="a"
        )

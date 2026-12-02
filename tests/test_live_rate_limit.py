"""Not asking the venue faster than it agreed to answer.

A rate limiter is easy to write and easy to write wrongly: the failure is not
an exception but a ban, and it arrives under exactly the load that makes it
expensive. So the window's edges are pinned rather than assumed.
"""

from __future__ import annotations

import asyncio
import threading

import pytest

from ohlryn.live import AsyncRateLimiter
from ohlryn.live.exchange.rate_limit import (
    AsyncRequestAdmission,
    CallRecord,
    LowPriorityRequestDeferred,
    UsedWeightAdmission,
)


async def test_calls_within_the_limit_are_not_delayed() -> None:
    limiter = AsyncRateLimiter(max_calls=3, period=60.0)

    started = asyncio.get_running_loop().time()
    for _ in range(3):
        await limiter.acquire()

    assert asyncio.get_running_loop().time() - started < 0.5


async def test_the_call_over_the_limit_waits_for_the_window_to_move() -> None:
    """The fourth call in a three-call window has to wait for the first to age out."""

    limiter = AsyncRateLimiter(max_calls=3, period=0.2)
    for _ in range(3):
        await limiter.acquire()

    started = asyncio.get_running_loop().time()
    await limiter.acquire()
    waited = asyncio.get_running_loop().time() - started

    assert waited >= 0.1


async def test_the_window_slides_rather_than_resetting() -> None:
    """Calls that have aged out stop counting, so throughput resumes."""

    limiter = AsyncRateLimiter(max_calls=2, period=0.1)
    await limiter.acquire()
    await limiter.acquire()
    await asyncio.sleep(0.15)

    started = asyncio.get_running_loop().time()
    await limiter.acquire()

    assert asyncio.get_running_loop().time() - started < 0.05


async def test_concurrent_callers_are_counted_together() -> None:
    """One caller per coroutine still shares one venue-side limit."""

    limiter = AsyncRateLimiter(max_calls=2, period=0.2)

    started = asyncio.get_running_loop().time()
    await asyncio.gather(*(limiter.acquire() for _ in range(4)))
    elapsed = asyncio.get_running_loop().time() - started

    # Four calls through a two-per-window limit cannot all be immediate.
    assert elapsed >= 0.1


class _WouldWait(Exception):
    """Raised where a limiter would sleep: the caller was not admitted now."""


class _FixedClock:
    """A clock that stands still, and whose wait means the caller was turned away."""

    def time(self) -> float:
        return 1_000.0

    async def sleep(self, seconds: float) -> None:
        raise _WouldWait


class _ClaimSchedule:
    """Holds each caller at its claim until no other caller can still find a slot.

    Every caller is somewhere: not yet at the record, queued on the record's
    lock, about to claim (it found a slot free), or finished. A caller about to
    claim waits until every other one is queued on the lock, about to claim
    too, or finished -- never merely not there yet. Behind a lock shared across
    the callers, the others queue on it and the claim goes ahead. Without one,
    nothing stops the others reaching the check before this claim lands, so
    they all find the same free slots, on any schedule. No timeout decides
    either way.
    """

    _SETTLED = frozenset({"queued", "claiming", "finished"})

    def __init__(self, callers: int) -> None:
        self._callers = callers
        self._where: dict[int, str] = {}
        self._changed = threading.Condition()

    def mark(self, where: str) -> None:
        with self._changed:
            self._where[threading.get_ident()] = where
            self._changed.notify_all()

    def hold_claim(self) -> None:
        me = threading.get_ident()
        with self._changed:
            self._where[me] = "claiming"
            self._changed.notify_all()
            self._changed.wait_for(
                lambda: (
                    len(self._where) == self._callers
                    and all(
                        where in self._SETTLED for who, where in self._where.items() if who != me
                    )
                )
            )


class _ScheduledLock:
    """The record's lock, telling the schedule when a caller queues on it."""

    def __init__(self, schedule: _ClaimSchedule) -> None:
        self._lock = threading.Lock()
        self._schedule = schedule

    def __enter__(self) -> None:
        self._schedule.mark("queued")
        self._lock.acquire()
        self._schedule.mark("checking")

    def __exit__(self, *exc: object) -> None:
        # Past its check and claim: nothing it does from here takes a slot.
        self._schedule.mark("finished")
        self._lock.release()


class _ScheduledTimes(list[float]):
    """A record of call times whose every claim waits on the schedule first."""

    def __init__(self, schedule: _ClaimSchedule) -> None:
        super().__init__()
        self._schedule = schedule

    def append(self, value: float) -> None:
        self._schedule.hold_claim()
        super().append(value)


@pytest.mark.parametrize("method", ["acquire", "try_acquire"])
@pytest.mark.parametrize(("budget", "callers"), [(2, 4), (1, 2)])
def test_limiters_sharing_a_record_never_admit_past_it_across_threads_and_loops(
    method: str, budget: int, callers: int
) -> None:
    """A budget shared by limiters in other threads, each on its own event loop.

    A reference refresh can build its KIS clients in more than one thread at
    once. Each has its own limiter on the key's one record, and the account
    meters them together: two live calls a second, one on paper.
    """

    schedule = _ClaimSchedule(callers)
    record = CallRecord()
    record.times = _ScheduledTimes(schedule)
    record.lock = _ScheduledLock(schedule)  # type: ignore[assignment]
    clock = _FixedClock()
    admitted: list[bool] = []

    async def call(limiter: AsyncRateLimiter) -> bool:
        if method == "try_acquire":
            return await limiter.try_acquire()
        try:
            await limiter.acquire()
        except _WouldWait:
            return False
        return True

    def caller() -> None:
        limiter = AsyncRateLimiter(max_calls=budget, period=1.0, clock=clock, record=record)
        result = asyncio.run(call(limiter))
        schedule.mark("finished")
        admitted.append(result)

    threads = [threading.Thread(target=caller, daemon=True) for _ in range(callers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        # Only so a broken limiter fails the test rather than hanging it.
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads)

    assert sorted(admitted) == [False] * (callers - budget) + [True] * budget
    assert record.times == [1_000.0] * budget


async def test_high_priority_request_overtakes_queued_cost_request() -> None:
    """A queued ledger read yields the next connector slot to order recovery."""

    admission = AsyncRequestAdmission()
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    order: list[str] = []

    async def occupy() -> None:
        async with admission.slot(low_priority=True):
            first_entered.set()
            await release_first.wait()

    async def enter(name: str, *, low_priority: bool) -> None:
        async with admission.slot(low_priority=low_priority):
            order.append(name)

    occupying = asyncio.create_task(occupy())
    await first_entered.wait()
    cost = asyncio.create_task(enter("cost", low_priority=True))
    await asyncio.sleep(0)
    recovery = asyncio.create_task(enter("recovery", low_priority=False))
    await asyncio.sleep(0)

    release_first.set()
    await asyncio.gather(occupying, cost, recovery)

    assert order == ["recovery", "cost"]


async def test_normal_request_is_never_blocked_by_an_in_flight_cost_request() -> None:
    admission = AsyncRequestAdmission()
    cost_entered = asyncio.Event()
    release_cost = asyncio.Event()
    recovery_entered = asyncio.Event()

    async def cost() -> None:
        async with admission.slot(low_priority=True):
            cost_entered.set()
            await release_cost.wait()

    async def recovery() -> None:
        async with admission.slot():
            recovery_entered.set()

    cost_task = asyncio.create_task(cost())
    await cost_entered.wait()
    recovery_task = asyncio.create_task(recovery())
    await asyncio.wait_for(recovery_entered.wait(), timeout=0.1)
    release_cost.set()
    await asyncio.gather(cost_task, recovery_task)


async def test_cost_request_defers_before_network_when_recovery_is_already_active() -> None:
    admission = AsyncRequestAdmission()
    recovery_entered = asyncio.Event()
    release_recovery = asyncio.Event()

    async def recovery() -> None:
        async with admission.slot():
            recovery_entered.set()
            await release_recovery.wait()

    recovery_task = asyncio.create_task(recovery())
    await recovery_entered.wait()
    with pytest.raises(LowPriorityRequestDeferred):
        async with admission.slot(low_priority=True):
            raise AssertionError("a deferred cost request must not reach the network")
    release_recovery.set()
    await recovery_task


class _SteppedClock:
    """A pacing clock that only moves when something waits on it."""

    def __init__(self, now: float) -> None:
        self.now = now
        self.slept: list[float] = []

    def time(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


async def test_a_weight_admission_with_nothing_observed_sends_at_once() -> None:
    clock = _SteppedClock(1_000.0)
    admission = UsedWeightAdmission(ceiling=1_920, window=60.0, clock=clock)

    await admission.admit()

    assert clock.slept == []


async def test_a_weight_under_the_ceiling_does_not_hold_anything_back() -> None:
    clock = _SteppedClock(1_200.5)
    admission = UsedWeightAdmission(ceiling=1_920, window=60.0, clock=clock)
    admission.observe(1_919, sent_at=1_200.0)

    for _ in range(20):
        await admission.admit()

    assert clock.slept == []


async def test_a_spent_window_waits_for_the_next_one_and_no_longer() -> None:
    """Binance resets an IP's weight on the minute, so that is all there is to wait."""

    clock = _SteppedClock(1_210.0)
    admission = UsedWeightAdmission(ceiling=1_920, window=60.0, clock=clock)
    admission.observe(1_920, sent_at=1_209.0)

    await admission.admit()

    assert clock.slept == [pytest.approx(50.0)]


async def test_a_reading_from_the_window_before_does_not_hold_back_this_one() -> None:
    """A request sent before the boundary was counted in the minute it was sent in.

    Filed under the minute its answer arrived in instead, a busy minute's last
    count would stop the first candle read after the boundary -- which, for a
    15-minute candle, is the read the decision is waiting on.
    """

    clock = _SteppedClock(1_260.05)
    admission = UsedWeightAdmission(ceiling=1_920, window=60.0, clock=clock)
    admission.observe(2_300, sent_at=1_259.99)

    await admission.admit()

    assert clock.slept == []


async def test_answers_arriving_out_of_order_keep_the_highest_count() -> None:
    clock = _SteppedClock(1_230.0)
    admission = UsedWeightAdmission(ceiling=1_920, window=60.0, clock=clock)
    admission.observe(1_950, sent_at=1_229.0)
    admission.observe(1_900, sent_at=1_228.0)

    await admission.admit()

    assert clock.slept == [pytest.approx(30.0)]

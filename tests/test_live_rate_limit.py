"""Not asking the venue faster than it agreed to answer.

A rate limiter is easy to write and easy to write wrongly: the failure is not
an exception but a ban, and it arrives under exactly the load that makes it
expensive. So the window's edges are pinned rather than assumed.
"""

from __future__ import annotations

import asyncio

import pytest

from ohlryn.live import AsyncRateLimiter
from ohlryn.live.exchange.rate_limit import AsyncRequestAdmission, LowPriorityRequestDeferred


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

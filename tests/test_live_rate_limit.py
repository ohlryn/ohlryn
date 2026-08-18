"""Not asking the venue faster than it agreed to answer.

A rate limiter is easy to write and easy to write wrongly: the failure is not
an exception but a ban, and it arrives under exactly the load that makes it
expensive. So the window's edges are pinned rather than assumed.
"""

from __future__ import annotations

import asyncio

from ohlryn.live import AsyncRateLimiter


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

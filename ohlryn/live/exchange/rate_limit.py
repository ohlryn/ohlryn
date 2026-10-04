"""A client-side ceiling on how often an endpoint family is called.

This is a sliding window rather than a token bucket: it remembers when the last
``max_calls`` calls went out and waits until the oldest leaves the window. The
limit itself is a fact the exchange publishes, so a connector reads it from the
venue and configures this rather than choosing a number.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Protocol

logger = logging.getLogger(__name__)


class LowPriorityRequestDeferred(RuntimeError):
    """A background request yielded before reaching the network."""


class PacingClock(Protocol):
    """What a pacing decision reads and waits on: the time, and a way to let it pass.

    Separate from the execution coordinator's clock, which only reports *now*:
    pacing also has to wait, and a test that waits on the real clock spends
    real seconds proving nothing more than a clock that skips ahead would.
    """

    def time(self) -> float: ...

    async def sleep(self, seconds: float) -> None: ...


class SystemPacingClock:
    """The wall clock, and the event loop's sleep."""

    def time(self) -> float:
        return time.time()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


SYSTEM_PACING_CLOCK = SystemPacingClock()


class AsyncRateLimiter:
    """Admits at most ``max_calls`` acquisitions per ``period`` seconds."""

    def __init__(self, max_calls: int, period: float, *, clock: PacingClock | None = None) -> None:
        self.max_calls = max_calls
        self.period = period
        self.calls: list[float] = []
        self._lock = asyncio.Lock()
        self._clock = clock or SYSTEM_PACING_CLOCK

    async def acquire(self) -> None:
        """Return when a call may go out, sleeping if the window is full."""

        async with self._lock:
            now = self._clock.time()
            self.calls = [t for t in self.calls if now - t < self.period]

            if len(self.calls) >= self.max_calls:
                sleep_time = self.calls[0] + self.period - now
                if sleep_time > 0:
                    logger.warning(
                        "rate limit reached (%d/%d), sleeping %.2fs",
                        len(self.calls),
                        self.max_calls,
                        sleep_time,
                    )
                    await self._clock.sleep(sleep_time)
                now = self._clock.time()
                self.calls = [t for t in self.calls if now - t < self.period]

            self.calls.append(self._clock.time())

    async def try_acquire(self) -> bool:
        """Claim a slot if one is free right now, and never sleep for one.

        :meth:`acquire` waits out a full window, which is the right answer for
        a caller that wants the call to happen. It is the wrong answer for the
        trading loop: a tick that sleeps out a busy second has missed the
        candle it was awake for. Such a caller asks this instead and goes
        without the reading rather than without the tick.
        """

        async with self._lock:
            now = self._clock.time()
            self.calls = [t for t in self.calls if now - t < self.period]
            if len(self.calls) >= self.max_calls:
                return False
            self.calls.append(now)
            return True


class AsyncRequestAdmission:
    """Serialize connector requests while giving account recovery first claim.

    A request already on the wire is never interrupted.  At the next boundary,
    however, a queued normal-priority request is admitted before background
    ledger reads.  The policy is connector-local so every caller shares the
    same view of contention without introducing a separate retry loop.
    """

    def __init__(self) -> None:
        self._condition = asyncio.Condition()
        self._low_active = False
        self._normal_active = 0

    @asynccontextmanager
    async def slot(self, *, low_priority: bool = False) -> AsyncIterator[None]:
        if low_priority:
            async with self._condition:
                await self._condition.wait_for(lambda: not self._low_active)
                if self._normal_active:
                    raise LowPriorityRequestDeferred
                self._low_active = True
        else:
            async with self._condition:
                # Order and account recovery never wait for a background
                # request that is already on the wire.
                self._normal_active += 1
                self._condition.notify_all()

        try:
            yield
        finally:
            async with self._condition:
                if low_priority:
                    self._low_active = False
                else:
                    self._normal_active -= 1
                self._condition.notify_all()


__all__ = [
    "SYSTEM_PACING_CLOCK",
    "AsyncRateLimiter",
    "AsyncRequestAdmission",
    "LowPriorityRequestDeferred",
    "PacingClock",
    "SystemPacingClock",
]

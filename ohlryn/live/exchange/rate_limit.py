"""A client-side ceiling on how often an endpoint family is called.

This is a sliding window rather than a token bucket: it remembers when the last
``max_calls`` calls went out and waits until the oldest leaves the window. The
limit itself is a fact the exchange publishes, so a connector reads it from the
venue and configures this rather than choosing a number.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Protocol

from ohlryn.live.trace import TraceStage, trace_span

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


class CallRecord:
    """When calls on one budget went out, and the one lock that guards the record.

    Limiters handed the same record draw on one budget, wherever they run: in
    other threads, on other event loops. Their check of what is left and their
    claim of a slot are one step under this lock -- a lock held per limiter
    would let two of them both see the last slot free and both take it.
    """

    def __init__(self) -> None:
        self.times: list[float] = []
        self.lock = threading.Lock()


class AsyncRateLimiter:
    """Admits at most ``max_calls`` acquisitions per ``period`` seconds."""

    def __init__(
        self,
        max_calls: int,
        period: float,
        *,
        clock: PacingClock | None = None,
        record: CallRecord | None = None,
    ) -> None:
        self.max_calls = max_calls
        self.period = period
        # Two limiters handed the same record draw on one budget: each sees
        # the other's calls, which is how a budget outlives the client that
        # held it.
        self.record = CallRecord() if record is None else record
        self._clock = clock or SYSTEM_PACING_CLOCK

    def _claim(self) -> tuple[float, int] | None:
        """Take a slot if one is free, else say how long until the oldest frees.

        Returns ``None`` once a slot is taken, otherwise the wait and how many
        calls fill the window. Only this is under the record's lock: a caller
        that has to wait does so outside it, so a wait never holds up another
        limiter's check.
        """

        with self.record.lock:
            now = self._clock.time()
            times = self.record.times
            times[:] = [t for t in times if now - t < self.period]
            if len(times) < self.max_calls:
                times.append(now)
                return None
            return times[0] + self.period - now, len(times)

    async def acquire(self) -> None:
        """Return when a call may go out, sleeping if the window is full."""

        # Checked again after the wait rather than assumed free: a limiter
        # sharing this record may have taken the slot.
        while (full := self._claim()) is not None:
            wait, used = full
            logger.warning("rate limit reached (%d/%d), sleeping %.2fs", used, self.max_calls, wait)
            with trace_span(TraceStage.EXCHANGE_WAIT):
                await self._clock.sleep(wait)

    async def try_acquire(self) -> bool:
        """Claim a slot if one is free right now, and never sleep for one.

        :meth:`acquire` waits out a full window, which is the right answer for
        a caller that wants the call to happen. It is the wrong answer for the
        trading loop: a tick that sleeps out a busy second has missed the
        candle it was awake for. Such a caller asks this instead and goes
        without the reading rather than without the tick.
        """

        return self._claim() is None


class UsedWeightAdmission:
    """Holds a request back only while the venue says this window is nearly spent.

    For a venue that answers every request with how much of a fixed window's
    request weight the caller's IP has used. A count fixed in advance has to
    assume the worst request and every other caller on the IP at once, and so
    waits when nothing is close to a limit; the venue's own count is what is
    actually left.

    A reading is filed under the window its request was *sent* in. The venue
    counted it no later than that, so the worst a reading straddling the
    boundary can do is undercount the new window -- whereas filing it by
    arrival would carry a spent window's count into a fresh one and hold the
    first request after the boundary for a whole window.

    Nothing observed in the current window admits at once. The venue's refusal
    (429, or a ban) remains the backstop, and is handled by the caller.
    """

    def __init__(self, *, ceiling: int, window: float, clock: PacingClock | None = None) -> None:
        if ceiling <= 0 or window <= 0:
            raise ValueError("a weight admission needs a positive ceiling and window")
        self.ceiling = ceiling
        self.window = window
        self._clock = clock or SYSTEM_PACING_CLOCK
        self._observed_window: int | None = None
        self._used = 0

    def now(self) -> float:
        """The clock this admission reads, for stamping when a request was sent."""

        return self._clock.time()

    def observe(self, used: int, *, sent_at: float) -> None:
        """Record the venue's count from the answer to a request sent at ``sent_at``."""

        window = int(sent_at // self.window)
        if self._observed_window is None or window > self._observed_window:
            self._observed_window, self._used = window, used
        elif window == self._observed_window:
            self._used = max(self._used, used)

    async def admit(self) -> None:
        """Return when a request may go out, waiting out the window if it is spent."""

        while True:
            now = self._clock.time()
            window = int(now // self.window)
            if window != self._observed_window or self._used < self.ceiling:
                return
            remaining = (window + 1) * self.window - now
            logger.warning(
                "venue request weight %d of this window reached the %d ceiling, "
                "waiting %.2fs for the next one",
                self._used,
                self.ceiling,
                remaining,
            )
            with trace_span(TraceStage.EXCHANGE_WAIT):
                await self._clock.sleep(remaining)

    def try_acquire(self, weight: int) -> bool:
        """Reserve headroom now without making background work sleep."""

        window = int(self.now() // self.window)
        if window != self._observed_window:
            self._observed_window, self._used = window, 0
        if self._used + weight > self.ceiling:
            return False
        self._used += weight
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
        with trace_span(TraceStage.EXCHANGE_WAIT):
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
    "CallRecord",
    "LowPriorityRequestDeferred",
    "PacingClock",
    "SystemPacingClock",
    "UsedWeightAdmission",
]

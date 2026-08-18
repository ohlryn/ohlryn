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

logger = logging.getLogger(__name__)


class AsyncRateLimiter:
    """Admits at most ``max_calls`` acquisitions per ``period`` seconds."""

    def __init__(self, max_calls: int, period: float) -> None:
        self.max_calls = max_calls
        self.period = period
        self.calls: list[float] = []
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        """Return when a call may go out, sleeping if the window is full."""

        async with self._lock:
            now = time.time()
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
                    await asyncio.sleep(sleep_time)
                now = time.time()
                self.calls = [t for t in self.calls if now - t < self.period]

            self.calls.append(time.time())


__all__ = ["AsyncRateLimiter"]

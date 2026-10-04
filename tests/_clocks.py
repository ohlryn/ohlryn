"""Clocks a test can let time pass on without waiting for it."""

from __future__ import annotations

import asyncio


class InstantClock:
    """A `PacingClock` whose time moves only when something sleeps, and at once.

    A rate limit or a backoff still decides exactly what it would on the wall
    clock -- how long to wait, and what is allowed after -- but the wait itself
    costs nothing. ``slept`` records every wait, for a test that wants to say
    one happened.
    """

    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.now = start
        self.slept: list[float] = []

    def time(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += max(0.0, seconds)
        await asyncio.sleep(0)

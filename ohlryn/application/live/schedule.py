"""The one queue every piece of live work goes through, and the timers that feed it.

A live run used to wake every few seconds and ask, in one fixed order, whether
anything needed doing. Nothing needs that cadence: everything with a moment of
its own -- a candle closing, a lead window opening, an order's deadline, a
refused entry's retry, an audit -- knows that moment in advance, and everything
without one -- a pushed price, a fill, an operator's command -- arrives as an
event. So the run sleeps until the earliest of those and does exactly that.

What a periodic tick did give was order: one tick ran reconciliation, safety,
decisions and submissions in a line, so no two of them touched the coordinator
or the ledger at once. This keeps that by putting every timer and every event
through one worker. A task runs to its end; the next one chosen is the most
urgent of what is due, so a stop that has to be enforced is never queued
behind a decision -- and a task that is due waits for at most the one task
already running.

Deciding stays concurrent *inside* a task: strategies due at the same moment
read and decide side by side and submit one at a time, as they did in a tick.
Only the tasks are serial.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Hashable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import IntEnum
from typing import Any

from ohlryn.live.trace import TraceStage, trace_span

logger = logging.getLogger("ohlryn.live")


_WORK_LABELS = frozenset(
    {
        "Manual protection reassessment",
        "account audit",
        "account quantity",
        "candle close",
        "lead entry",
        "manual levels",
        "monitor",
        "operator command",
        "order deadlines",
        "order update",
        "portfolio resume",
        "portfolio retry",
        "price watch",
        "protection after fill",
        "protection retry",
        "safety convergence",
        "settled submission",
        "stream reconnection",
        "sweep",
        "universe refresh",
    }
)


class Priority(IntEnum):
    """Which of two due tasks runs first. Lower runs first.

    ``PROTECT`` takes risk off or keeps it off: a stop the price has reached,
    a safety halt to converge on, the protection of a position that just
    filled. ``EVENT`` settles what happened: an order's update, its deadline,
    an operator's command. ``DECISION`` is a strategy being asked. The rest is
    bookkeeping that nobody is waiting on.
    """

    PROTECT = 0
    EVENT = 1
    DECISION = 2
    MAINTENANCE = 3


#: What a task is given: the moment it started, and -- for a grouped timer --
#: the payloads of every timer of that group that was due with it.
Run = Callable[[datetime, tuple[Any, ...]], Awaitable[None]]


@dataclass(slots=True)
class _Timer:
    key: Hashable
    when: datetime
    priority: Priority
    run: Run
    label: str
    payload: Any = None
    #: Timers sharing a group and due together run as one call, so strategies
    #: whose candles close at the same instant are asked side by side.
    group: str | None = None


@dataclass(slots=True)
class _Event:
    key: Hashable
    priority: Priority
    run: Run
    label: str
    sequence: int
    payload: Any = None
    future: asyncio.Future[None] | None = None


@dataclass(frozen=True, slots=True)
class ScheduledWork:
    """One registered timer, as a reader beside the run sees it."""

    key: Hashable
    when: datetime
    priority: Priority
    label: str


@dataclass(slots=True)
class _Stats:
    ran: int = 0
    #: How long the longest task so far took, in seconds.
    longest_seconds: float = 0.0
    longest_label: str | None = None
    failed: int = 0
    #: Per label: how many ran, and how late past its moment the latest one
    #: started. A reader of these sees whether timers fire when they say.
    by_label: dict[str, dict[str, Any]] = field(default_factory=dict)


class LiveScheduler:
    """Timers and events, run one at a time, most urgent first.

    Keys make registration idempotent: a timer registered again under its key
    replaces the first, and an event posted while the same key is still
    waiting is not queued twice. That is what lets a price stream post
    "prices moved" on every message and have the run look once.

    The clock is injected so a check can move it; ``run_due`` runs whatever is
    due at the moment it is given, and ``serve`` is the loop that sleeps until
    the next moment on the real clock.
    """

    def __init__(self, clock: Callable[[], datetime]) -> None:
        self._clock = clock
        self._timers: dict[Hashable, _Timer] = {}
        self._events: dict[Hashable, _Event] = {}
        self._sequence = 0
        self._wake: asyncio.Event | None = None
        self._running: _Timer | _Event | None = None
        self._serving = False
        self._stats = _Stats()
        #: Whether a task that raises ends the run. Off: a task's failure is
        #: logged and the run goes on, as one strategy's failure left a tick.
        self._on_failure: Callable[[BaseException, str], None] | None = None
        self._on_success: Callable[[str], None] | None = None

    # ---- registration ----------------------------------------------------

    def at(
        self,
        key: Hashable,
        when: datetime,
        run: Run,
        *,
        priority: Priority,
        label: str,
        payload: Any = None,
        group: str | None = None,
    ) -> None:
        """Run ``run`` at ``when``, replacing any timer already under ``key``."""

        if when.tzinfo is None or when.utcoffset() is None:
            raise ValueError("a timer needs a timezone-aware moment")
        self._timers[key] = _Timer(key, when, priority, run, label, payload, group)
        self._kick()

    def cancel(self, key: Hashable) -> bool:
        """Forget a timer or a waiting event, saying whether there was one."""

        found = self._timers.pop(key, None) is not None
        event = self._events.pop(key, None)
        if event is not None and event.future is not None and not event.future.done():
            event.future.cancel()
        return found or event is not None

    def post(
        self,
        key: Hashable,
        run: Run,
        *,
        priority: Priority,
        label: str,
        payload: Any = None,
    ) -> bool:
        """Queue ``run`` now, unless the same key is already waiting its turn.

        Safe to call from anywhere on the loop -- a stream handler, a fill
        projection under the coordinator's lock -- because it only records
        the request; the worker runs it.
        """

        if key in self._events:
            return False
        self._sequence += 1
        self._events[key] = _Event(key, priority, run, label, self._sequence, payload)
        self._kick()
        return True

    async def run_now(
        self,
        key: Hashable,
        run: Run,
        *,
        priority: Priority,
        label: str,
        payload: Any = None,
    ) -> None:
        """Queue ``run`` and wait for it to have run.

        For a caller that needs the answer -- an operator's command carried
        out in the request that accepted it. The task still goes through the
        queue, so it never runs beside a decision; what the caller waits for
        is its turn, which is at most one running task away.
        """

        loop = asyncio.get_running_loop()
        future: asyncio.Future[None] = loop.create_future()
        self._sequence += 1
        event = _Event(key, priority, run, label, self._sequence, payload, future)
        if key in self._events:
            # Keyed events coalesce; a caller waiting on one wants its own run.
            key = (key, self._sequence)
            event.key = key
        if not self._serving:
            # Nobody is working the queue -- a check driving the run by hand
            # -- so the caller's turn is now. Still one task at a time: the
            # queue's own loop is not running beside this.
            await self._run(event, self._clock())
            if not future.done():
                return
            await future
            return
        self._events[key] = event
        self._kick()
        await future

    # ---- reading ---------------------------------------------------------

    def timer_at(self, key: Hashable) -> datetime | None:
        timer = self._timers.get(key)
        return None if timer is None else timer.when

    def timers(self) -> tuple[ScheduledWork, ...]:
        return tuple(
            ScheduledWork(timer.key, timer.when, timer.priority, timer.label)
            for timer in sorted(self._timers.values(), key=lambda timer: timer.when)
        )

    def next_due_at(self) -> datetime | None:
        """The earliest moment a timer is set for; ``None`` with no timers."""

        if not self._timers:
            return None
        return min(timer.when for timer in self._timers.values())

    @property
    def has_events(self) -> bool:
        return bool(self._events)

    @property
    def running(self) -> str | None:
        """The label of the task running now, for a reader beside the run."""

        return None if self._running is None else self._running.label

    def stats(self) -> Mapping[str, Any]:
        stats = self._stats
        return {
            "ran": stats.ran,
            "failed": stats.failed,
            "longest_seconds": stats.longest_seconds,
            "longest_label": stats.longest_label,
            "by_label": {label: dict(row) for label, row in stats.by_label.items()},
        }

    # ---- running ---------------------------------------------------------

    def on_failure(self, handler: Callable[[BaseException, str], None] | None) -> None:
        self._on_failure = handler

    def on_success(self, handler: Callable[[str], None] | None) -> None:
        self._on_success = handler

    async def run_due(self, now: datetime | None = None) -> int:
        """Run everything due, one task at a time, most urgent first.

        Re-chosen after every task: a task may register the next timer or
        post an event, and what is due is read again before the next pick.
        Returns how many tasks ran.
        """

        ran = 0
        while True:
            moment = self._clock() if now is None else now
            picked = self._pick(moment)
            if picked is None:
                return ran
            await self._run(picked, moment)
            ran += 1

    async def serve(self, stopping: asyncio.Event, *, until_idle: bool = False) -> None:
        """Sleep until the next moment or event, run what is due, repeat.

        ``until_idle`` returns once nothing is due and no event is waiting --
        a bounded smoke run, which does the work the start scheduled for now
        and leaves.
        """

        wake = self._wake_event()
        self._serving = True
        try:
            await self._serve(stopping, wake, until_idle)
        finally:
            self._serving = False

    async def _serve(self, stopping: asyncio.Event, wake: asyncio.Event, until_idle: bool) -> None:
        while not stopping.is_set():
            await self.run_due()
            if until_idle:
                return
            delay = self._delay_until_next()
            if delay == 0.0:
                continue
            waiters = [asyncio.ensure_future(stopping.wait()), asyncio.ensure_future(wake.wait())]
            try:
                await asyncio.wait(waiters, timeout=delay, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for waiter in waiters:
                    waiter.cancel()
                await asyncio.gather(*waiters, return_exceptions=True)
            wake.clear()

    def shutdown(self) -> None:
        """Fail whoever is still waiting on a queued task: the run has stopped."""

        for event in tuple(self._events.values()):
            if event.future is not None and not event.future.done():
                event.future.set_exception(RuntimeError("the live run stopped before this ran"))
        self._events.clear()

    def _delay_until_next(self) -> float | None:
        if self._events:
            return 0.0
        when = self.next_due_at()
        if when is None:
            return None
        return max((when - self._clock()).total_seconds(), 0.0)

    def _pick(self, now: datetime) -> _Timer | list[_Timer] | _Event | None:
        due_timers = [timer for timer in self._timers.values() if timer.when <= now]
        candidates: list[tuple[tuple[int, int, float], _Timer | _Event]] = [
            ((timer.priority, 0, timer.when.timestamp()), timer) for timer in due_timers
        ]
        candidates.extend(
            ((event.priority, 1, float(event.sequence)), event) for event in self._events.values()
        )
        if not candidates:
            return None
        _, chosen = min(candidates, key=lambda item: item[0])
        if isinstance(chosen, _Event):
            del self._events[chosen.key]
            return chosen
        if chosen.group is None:
            del self._timers[chosen.key]
            return chosen
        grouped = [
            timer
            for timer in due_timers
            if timer.group == chosen.group and timer.priority is chosen.priority
        ]
        for timer in grouped:
            del self._timers[timer.key]
        return grouped

    async def _run(self, picked: _Timer | list[_Timer] | _Event, now: datetime) -> None:
        loop = asyncio.get_running_loop()
        if isinstance(picked, list):
            first = picked[0]
            label = first.label
            payloads = tuple(timer.payload for timer in picked)
            run = first.run
            late = max((now - timer.when).total_seconds() for timer in picked)
            self._running = first
        else:
            label = picked.label
            payloads = (picked.payload,)
            run = picked.run
            late = (now - picked.when).total_seconds() if isinstance(picked, _Timer) else 0.0
            self._running = picked
        started = loop.time()
        try:
            with trace_span(TraceStage.SCHEDULED_WORK, root=True) as trace:
                trace["ohlryn.scheduler.priority"] = (
                    picked[0].priority.name if isinstance(picked, list) else picked.priority.name
                )
                trace["ohlryn.scheduler.work"] = label if label in _WORK_LABELS else "other"
                trace["ohlryn.scheduler.late_ns"] = int(late * 1_000_000_000)
                await run(now, payloads)
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            self._stats.failed += 1
            if isinstance(picked, _Event) and picked.future is not None:
                if not picked.future.done():
                    picked.future.set_exception(exc)
                self._running = None
                return
            if self._on_failure is not None:
                self._on_failure(exc, label)
            else:
                logger.exception("live task %s failed", label)
            if not isinstance(exc, Exception):
                raise
        else:
            if self._on_success is not None:
                self._on_success(label)
            if isinstance(picked, _Event) and picked.future is not None:
                if not picked.future.done():
                    picked.future.set_result(None)
        finally:
            took = loop.time() - started
            self._record(label, took, late)
            self._running = None

    def _record(self, label: str, took: float, late: float) -> None:
        stats = self._stats
        stats.ran += 1
        if took > stats.longest_seconds:
            stats.longest_seconds = took
            stats.longest_label = label
        row = stats.by_label.setdefault(label, {"ran": 0, "late_seconds": 0.0, "took_seconds": 0.0})
        row["ran"] += 1
        row["late_seconds"] = late
        row["took_seconds"] = took

    def wake(self) -> None:
        """Have the serving loop look again now.

        For a clock that is moved by hand: the loop sleeps until the earliest
        moment as the clock told it, and a clock that jumps has to say so.
        """

        self._kick()

    def _wake_event(self) -> asyncio.Event:
        if self._wake is None:
            self._wake = asyncio.Event()
        return self._wake

    def _kick(self) -> None:
        if self._wake is not None:
            self._wake.set()


__all__ = ["LiveScheduler", "Priority", "ScheduledWork"]

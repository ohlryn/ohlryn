from __future__ import annotations

import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from ohlryn.application.live.notify import ALERT_OWNED

logger = logging.getLogger("ohlryn.live.health")

PRICE_DELAY = timedelta(seconds=60)
POLLED_PRICE_DELAY = PRICE_DELAY + timedelta(seconds=10)
SETTLING_GRACE = timedelta(seconds=10)
PROBLEMS_SHOWN = 5


@dataclass(slots=True)
class Problem:
    kind: str
    subject: str
    level: int
    since: datetime
    latest: datetime
    count: int = 1
    causes: set[str] = field(default_factory=set)

    @property
    def name(self) -> str:
        return f"{self.kind} | {self.subject}"

    def summary(self, now: datetime) -> str:
        repeated = f" x{self.count}" if self.count > 1 else ""
        return f"{self.kind}: {self.subject} {_seconds(now - self.since)}{repeated}"


@dataclass(frozen=True, slots=True)
class Observation:
    text: str
    confirmed: bool = True


class RuntimeHealth:
    def __init__(self) -> None:
        self._problems: dict[tuple[str, str], Problem] = {}
        self._suspected: dict[tuple[str, str], datetime] = {}
        self._minute: datetime | None = None

    def report(
        self,
        kind: str,
        subject: str,
        *,
        now: datetime,
        level: int,
        cause: str = "",
        detail: str = "",
        already_logged: bool = False,
    ) -> None:
        problem = self._problems.get((kind, subject))
        if problem is None:
            problem = Problem(kind, subject, level, now, now, causes={cause})
            self._problems[kind, subject] = problem
        else:
            problem.count += 1
            problem.latest = now
            if level <= problem.level and cause in problem.causes:
                return
            problem.level = max(problem.level, level)
            problem.causes.add(cause)
        if not already_logged:
            self._say(level, " | ".join(filter(None, (problem.name, cause, detail))))

    def hold(
        self,
        kind: str,
        subject: str,
        *,
        now: datetime,
        level: int,
        cause: str = "",
        detail: str = "",
        grace: timedelta = timedelta(0),
    ) -> None:
        problem = self._problems.get((kind, subject))
        if problem is None:
            suspected = self._suspected.setdefault((kind, subject), now)
            if now - suspected < grace:
                return
            self.report(kind, subject, now=now, level=level, cause=cause, detail=detail)
        elif level > problem.level or cause not in problem.causes:
            self.report(kind, subject, now=now, level=level, cause=cause, detail=detail)

    def recover(self, kind: str, subject: str, evidence: str, *, now: datetime) -> None:
        self._suspected.pop((kind, subject), None)
        self._end("recovered", kind, subject, evidence, now)

    def withdraw(self, kind: str, subject: str, reason: str, *, now: datetime) -> None:
        self._suspected.pop((kind, subject), None)
        self._end("closed", kind, subject, reason, now)

    def _end(self, verb: str, kind: str, subject: str, evidence: str, now: datetime) -> None:
        problem = self._problems.pop((kind, subject), None)
        if problem is None:
            return
        level = logging.getLevelName(problem.level)
        self._say(
            logging.INFO,
            f"{verb} | {problem.name} | {evidence} | {level} for "
            f"{_seconds(now - problem.since)} | {len(self._problems)} unresolved",
        )

    def problems(self, kind: str) -> tuple[Problem, ...]:
        return tuple(problem for problem in self._problems.values() if problem.kind == kind)

    def is_open(self, kind: str, subject: str) -> bool:
        return (kind, subject) in self._problems

    def recover_missing(
        self, kind: str, present: Collection[str], evidence: str, *, now: datetime
    ) -> None:
        for suspected_kind, subject in tuple(self._suspected):
            if suspected_kind == kind and subject not in present:
                del self._suspected[suspected_kind, subject]
        for problem in self.problems(kind):
            if problem.subject not in present:
                self.recover(kind, problem.subject, evidence, now=now)

    def summarize(self, now: datetime, observations: Sequence[Observation]) -> None:
        minute = now.replace(second=0, microsecond=0)
        if self._minute is None:
            self._minute = minute
        if minute == self._minute:
            return
        self._minute = minute
        ranked = sorted(self._problems.values(), key=lambda item: (-item.level, item.since))
        shown = [problem.summary(now) for problem in ranked[:PROBLEMS_SHOWN]]
        if len(ranked) > len(shown):
            shown.append(f"+{len(ranked) - len(shown)} more")
        unconfirmed = any(not observation.confirmed for observation in observations)
        level = max(
            logging.WARNING if unconfirmed else logging.INFO,
            ranked[0].level if ranked else logging.INFO,
        )
        facts = (observation.text for observation in observations)
        self._say(level, " | ".join(("status", f"{len(ranked)} unresolved", *shown, *facts)))

    @staticmethod
    def _say(level: int, message: str) -> None:
        logger.log(level, "%s", " ".join(message.split()), extra={ALERT_OWNED: True})


class PriceHealth:
    KIND = "prices delayed"

    def __init__(self, health: RuntimeHealth) -> None:
        self._health = health
        self._needed_since: dict[str, datetime] = {}

    def observe(
        self,
        required: Mapping[str, datetime | None],
        waiting: Collection[str],
        now: datetime,
        *,
        polled: Collection[str] = (),
    ) -> Observation:
        self._needed_since = {symbol: self._needed_since.get(symbol, now) for symbol in required}
        for problem in self._health.problems(self.KIND):
            if problem.subject not in required and problem.subject not in waiting:
                self._health.withdraw(
                    self.KIND, problem.subject, "its price is no longer watched", now=now
                )
        current = 0
        for symbol, received in sorted(required.items()):
            allowed = POLLED_PRICE_DELAY if symbol in polled else PRICE_DELAY
            if received is not None and now - received <= allowed:
                current += 1
                self._health.recover(self.KIND, symbol, "prices received again", now=now)
            elif (
                now - max(self._needed_since[symbol], received or self._needed_since[symbol])
                > allowed
            ):
                last = "none since start" if received is None else f"{received:%H:%M:%S} UTC"
                self._health.hold(
                    self.KIND,
                    symbol,
                    now=now,
                    level=logging.WARNING,
                    detail=f"last received {last}",
                )
        if not required:
            reason = "market closed" if waiting else "nothing watched"
            return Observation(f"prices waiting ({reason})")
        if current == len(required):
            return Observation(f"prices ok ({current})")
        return Observation(
            f"prices incomplete ({current}/{len(required)} current)", confirmed=False
        )


def _seconds(elapsed: timedelta) -> str:
    return f"{max(0, int(elapsed.total_seconds()))}s"

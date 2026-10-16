"""Operator progress for the fixed sequence of candidate deployment steps."""

from __future__ import annotations

import shutil
import sys
import time
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Event, RLock, Thread
from typing import Any, TextIO

from ohlryn.application.live.candidate_progress import duration, failure_lines, strip_control
from ohlryn.application.live.operator_summary import count
from ohlryn.application.live.rollout import (
    ACTIVATE_LABEL,
    CONFIRM_ACTIVE_LABEL,
    STARTUP_SETTLE_SECONDS,
    VERIFY_STARTED_LABEL,
    DeployPlan,
    Step,
)


@dataclass(frozen=True)
class _Phase:
    name: str
    start: int
    end: int


def _phases(steps: Sequence[Step]) -> tuple[_Phase, ...]:
    """Use rollout's ordered safety boundaries; fall back if a plan differs."""
    labels = [step.label for step in steps]
    # A reapply confirms the active candidate where a deploy activates one.
    reapply = any(label.startswith(CONFIRM_ACTIVE_LABEL) for label in labels)
    gate, ship, check, restart_label = (
        (
            CONFIRM_ACTIVE_LABEL,
            "Ship environment",
            "Check and confirm",
            "restart the bot on its active release",
        )
        if reapply
        else (
            ACTIVATE_LABEL,
            "Ship release",
            "Check and activate",
            "restart the bot on the new release",
        )
    )
    try:
        doctor = labels.index("assemble the new release without running it")
        activate = next(i for i, label in enumerate(labels) if label.startswith(gate))
        restart = labels.index(restart_label)
    except (ValueError, StopIteration):
        return (_Phase("Apply candidate", 0, len(steps)),)
    if not (0 < doctor < activate and activate + 1 < restart < len(steps)):
        return (_Phase("Apply candidate", 0, len(steps)),)
    return (
        _Phase(ship, 0, doctor),
        _Phase(check, doctor, activate + 1),
        _Phase("Install services", activate + 1, restart),
        _Phase("Restart and verify", restart, len(steps)),
    )


class DeployProgress:
    def __init__(
        self,
        steps: Sequence[Step],
        *,
        stream: TextIO | None = None,
        tty: bool | None = None,
        verbose: bool = False,
    ):
        self.stream = stream if stream is not None else sys.stderr
        self.tty = self.stream.isatty() if tty is None else tty
        self.phases = _phases(steps)
        self.total = len(steps)
        self.current_phase = -1
        self.current_step = 0
        self.current_label = ""
        self.started = 0.0
        self.last_update = 0.0
        self.active_line = False
        self.verbose = verbose
        self.begun = time.monotonic()
        self._lock = RLock()

    def total_elapsed(self) -> str:
        return duration(time.monotonic() - self.begun)

    def _clear_active(self) -> None:
        if self.tty and self.active_line:
            print("\r\x1b[2K", end="", file=self.stream)
            self.active_line = False

    def _phase_number(self, index: int) -> int:
        return next(i for i, phase in enumerate(self.phases) if phase.start <= index < phase.end)

    def _elapsed(self) -> int:
        return int(time.monotonic() - self.started)

    def _render(self) -> None:
        phase = self.phases[self.current_phase]
        message = (
            f"[{self.current_phase + 1}/{len(self.phases)}] {phase.name}: "
            f"step {self.current_step}/{self.total} · {self.current_label} · {self._elapsed()}s"
        )
        if self.tty:
            self._clear_active()
            width = max(4, shutil.get_terminal_size((100, 24)).columns - 1)
            clean = strip_control(message)
            print("\r" + clean[:width], end="", file=self.stream, flush=True)
            self.active_line = True
        else:
            print(message, file=self.stream, flush=True)
        self.last_update = time.monotonic()

    def _complete_phase(self) -> None:
        phase = self.phases[self.current_phase]
        self._clear_active()
        print(
            f"[{self.current_phase + 1}/{len(self.phases)}] {phase.name} "
            f"Done · {phase.end - phase.start} steps · {self._elapsed()}s",
            file=self.stream,
            flush=True,
        )

    def step(self, index: int, label: str) -> None:
        """Index is zero-based and names the next command about to run."""
        with self._lock:
            phase_number = self._phase_number(index)
            if phase_number != self.current_phase:
                if self.current_phase >= 0:
                    self._complete_phase()
                self.current_phase = phase_number
                self.started = time.monotonic()
                if not self.tty:
                    phase = self.phases[phase_number]
                    print(
                        f"[{phase_number + 1}/{len(self.phases)}] {phase.name} Running",
                        file=self.stream,
                        flush=True,
                    )
                    self.last_update = time.monotonic()
            self.current_step = index + 1
            self.current_label = label
            if self.tty:
                self._render()

    def step_done(self, index: int, label: str, seconds: float) -> None:
        """With --verbose, keep each finished step and how long it took."""
        if not self.verbose:
            return
        with self._lock:
            self._clear_active()
            print(
                f"  {index:>3}/{self.total} {label} · {seconds:.1f}s", file=self.stream, flush=True
            )
            self.last_update = time.monotonic()

    def tick(self) -> None:
        with self._lock:
            interval = 1 if self.tty else 15
            if self.current_phase >= 0 and time.monotonic() - self.last_update >= interval:
                self._render()

    @contextmanager
    def watch(self):
        done = Event()

        def pulse() -> None:
            while not done.wait(1):
                self.tick()

        thread = Thread(target=pulse, daemon=True)
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join()

    def finish(self) -> None:
        with self._lock:
            if self.current_phase >= 0:
                self._complete_phase()
                self.current_phase = -1

    def fail(
        self,
        index: int,
        label: str,
        reason: str,
        *,
        impact: str,
        next_steps: Sequence[str],
    ) -> None:
        """The failed step, then its cause, what it left running, and what to do.

        ``reason`` may hold several lines -- the step's last few -- and each
        stays its own line rather than being run together.
        """
        with self._lock:
            self._clear_active()
            phase = self.phases[self.current_phase]
            lines = failure_lines(
                f"Failed in [{self.current_phase + 1}/{len(self.phases)}] {phase.name} "
                f"at step {index}/{self.total}: {label}",
                reason,
                impact=impact,
                next_steps=next_steps,
            )
            print("\n".join(lines), file=self.stream, flush=True)
            self.current_phase = -1


#: How a deploy names each kind of startup warning it reads back.
STARTUP_WARNING_TITLES = {
    "unowned_venue_orders": "Venue orders this run does not own",
    "position_disagreement": "Ledger and venue disagree",
    "other": "Other warnings and errors",
}


def startup_warning_lines(warnings: Sequence[Mapping[str, str]]) -> list[str]:
    """What the restarted bot warned about while it started, grouped by kind.

    The two that explain a stuck account -- orders the run will never act on,
    and a ledger the venue does not agree with -- come first and under their
    own names, so they are not read past among the rest.
    """

    if not warnings:
        return ["Startup warnings: none"]
    lines = [f"Startup warnings ({count(len(warnings))}):"]
    for kind, title in STARTUP_WARNING_TITLES.items():
        found = [warning["line"] for warning in warnings if warning["kind"] == kind]
        if found:
            lines.append(f"  {title}:")
            lines.extend(f"    {line}" for line in found)
    return lines


def deploy_summary_lines(
    plan: DeployPlan,
    receipt: Mapping[str, Any],
    *,
    previous_candidate: str | None,
    elapsed: str,
    way_back: str,
) -> list[str]:
    """The finished deploy at a glance: what changed, how the bot started, where time went.

    Read from the receipt this deploy just completed, so it says what ran,
    not what was planned.
    """

    new = (plan.candidate_digest or str(plan.release))[:12]
    if plan.reapply:
        head = f"Reapplied: {plan.bot} -> {new} (registry unchanged) · {elapsed}"
        started = f"restarted on its active release and stayed up {STARTUP_SETTLE_SECONDS}s"
    else:
        before = previous_candidate[:12] if previous_candidate else "(first deployment)"
        head = f"Deployment complete: {plan.bot} {before} -> {new} · {elapsed}"
        started = f"finished starting on the new release and stayed up {STARTUP_SETTLE_SECONDS}s"
    checked = any(
        step["label"] == VERIFY_STARTED_LABEL for step in receipt.get("completed_steps", [])
    )
    lines = [head, f"  Bot: {started if checked else 'start not checked by this plan'}"]
    warnings = receipt.get("startup_warnings") or []
    if warnings:
        kinds = "; ".join(
            f"{title}: {count(found)}"
            for kind, title in STARTUP_WARNING_TITLES.items()
            if (found := sum(warning["kind"] == kind for warning in warnings))
        )
        lines.append(f"  Startup warnings: {count(len(warnings))}, listed above ({kinds})")
    else:
        lines.append("  Startup warnings: none")
    steps = sorted(receipt.get("completed_steps", []), key=lambda step: -step["seconds"])[:3]
    if steps:
        width = max(len(f"{step['seconds']:.1f}") for step in steps)
        lines.append("  Slowest steps:")
        lines.extend(f"    {step['seconds']:>{width}.1f}s  {step['label']}" for step in steps)
    lines.append(f"  To undo: {way_back}")
    return lines

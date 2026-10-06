"""Operator progress for the fixed sequence of candidate deployment steps."""

from __future__ import annotations

import re
import shutil
import sys
import time
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Event, RLock, Thread
from typing import TextIO

from ohlryn.application.live.rollout import Step


@dataclass(frozen=True)
class _Phase:
    name: str
    start: int
    end: int


def _phases(steps: Sequence[Step]) -> tuple[_Phase, ...]:
    """Use rollout's ordered safety boundaries; fall back if a plan differs."""
    labels = [step.label for step in steps]
    # A reapply confirms the active candidate where a deploy activates one.
    reapply = any(label.startswith("confirm the candidate is still active") for label in labels)
    gate, ship, check, restart_label = (
        (
            "confirm the candidate is still active",
            "Ship environment",
            "Check and confirm",
            "restart the bot on its active release",
        )
        if reapply
        else (
            "activate the candidate",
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
        self, steps: Sequence[Step], *, stream: TextIO | None = None, tty: bool | None = None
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
        self._lock = RLock()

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
            clean = re.sub(r"\x1b\[[0-9;]*[A-Za-z]|[\x00-\x1f\x7f]", " ", message)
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

    def fail(self, index: int, label: str, reason: str) -> None:
        with self._lock:
            self._clear_active()
            phase = self.phases[self.current_phase]
            clean_reason = re.sub(r"\x1b\[[0-9;]*[A-Za-z]|[\x00-\x1f\x7f]", " ", reason)
            print(
                f"Failed in [{self.current_phase + 1}/{len(self.phases)}] {phase.name} "
                f"at step {index}/{self.total} ({label}): {clean_reason[:500]}",
                file=self.stream,
                flush=True,
            )
            self.current_phase = -1

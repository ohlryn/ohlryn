"""Private candidate progress transport and compact operator display."""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import sys
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from threading import Event, RLock, Thread
from typing import Any, TextIO

STAGES = (
    "Prepare capsules",
    "Check local inputs",
    "Run local backtest",
    "Verify target",
    "Seal candidate",
)
EVENT_PREFIX = "ohlryn-progress:"


def emit_event(**event: object) -> None:
    """Write a private JSON Lines event only inside an enclosing candidate build."""
    if os.environ.get("OHLRYN_PROGRESS") == "jsonl":
        print(EVENT_PREFIX + json.dumps(event, separators=(",", ":")), file=sys.stderr, flush=True)


class CandidateProgress:
    def __init__(
        self,
        bot: str,
        *,
        stream: TextIO | None = None,
        tty: bool | None = None,
        verbose: bool = False,
    ):
        self.stream = stream if stream is not None else sys.stderr
        self.tty = self.stream.isatty() if tty is None else tty
        self.verbose = verbose
        self.stage = 0
        self.started = 0.0
        self.last_print = 0.0
        self.last_bucket = -1
        self.last_detail = ""
        self.last_activity = ""
        self.active_rows = 0
        self._lock = RLock()
        self.counts: dict[str, int] = {}
        print(f"Building candidate: {bot}", file=self.stream, flush=True)

    def _write(self, message: str, *, active: bool = False, detail: str = "") -> None:
        with self._lock:
            if self.tty and self.active_rows:
                print("\r\x1b[2K", end="", file=self.stream)
                for _ in range(self.active_rows - 1):
                    print("\x1b[1A\r\x1b[2K", end="", file=self.stream)
            if self.tty and active:
                width = max(4, shutil.get_terminal_size((100, 24)).columns - 1)
                clean = re.sub(r"\x1b\[[0-9;]*[A-Za-z]|[\x00-\x1f\x7f]", " ", detail)
                print(
                    "\r" + message[:width] + "\n  " + clean[: max(0, width - 2)],
                    end="",
                    file=self.stream,
                    flush=True,
                )
                self.active_rows = 2
            else:
                print(message, file=self.stream, flush=True)
                self.active_rows = 0
            self.last_print = time.monotonic()

    @contextmanager
    def watch(self):
        """Show a heartbeat through slow capsule work as well as child commands."""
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

    def _line(self, number: int, detail: str) -> str:
        elapsed = int(time.monotonic() - self.started) if self.started else 0
        return f"[{number}/5] {STAGES[number - 1]:<21} {detail} · elapsed {elapsed}s"

    def start(self, number: int, detail: str) -> None:
        with self._lock:
            self.stage = number
            self.started = time.monotonic()
            self.last_bucket = -1
            self.last_detail = detail
            self.last_activity = ""
            self.counts = {}
            self._write(self._line(number, "Running"), active=self.tty, detail=detail)

    def event(self, event: Mapping[str, Any]) -> None:
        status = str(event.get("status", "running"))
        activity = str(event.get("activity", ""))
        current, total = event.get("current"), event.get("total")
        if status in {"existing", "updated", "unchanged"}:
            self.counts[status] = self.counts.get(status, 0) + 1
        if self.verbose and activity:
            self._write(f"  {event.get('location', 'local')}: {activity} · {status}")
        portion = ""
        if isinstance(current, int) and isinstance(total, int) and total > 0:
            portion = f"{int(100 * current / total)}% · "
        detail = f"{portion}{activity}" if activity else status
        if status in {"existing", "updated", "unchanged"} and self.counts:
            detail = f"{current}/{total} files · " + ", ".join(
                f"{count} {name}" for name, count in self.counts.items()
            )
        if self.tty:
            self.last_detail = detail
            self._write(self._line(self.stage, "Running"), active=True, detail=detail)
            return
        bucket = (
            int(10 * current / total)
            if isinstance(current, int) and isinstance(total, int) and total > 0
            else -1
        )
        now = time.monotonic()
        previous_detail = self.last_detail
        self.last_detail = detail
        if (
            (status == "step" and detail != previous_detail)
            or (event.get("stage") == "backtest" and activity != self.last_activity)
            or bucket > self.last_bucket
            or now - self.last_print >= 15
        ):
            self.last_activity = activity
            self.last_bucket = bucket
            self._write(self._line(self.stage, detail))

    def tick(self) -> None:
        with self._lock:
            if self.stage and time.monotonic() - self.last_print >= 15:
                self._write(
                    self._line(self.stage, "Running" if self.tty else self.last_detail),
                    active=self.tty,
                    detail=self.last_detail,
                )

    def log(self, line: str) -> None:
        """Show a child's latest diagnostic only while its stage is active."""
        if not self.stage:
            return
        detail = re.sub(r"\x1b\[[0-9;]*[A-Za-z]|[\x00-\x1f\x7f]", " ", line).strip()
        if self.verbose and detail:
            self._write("  " + detail)
            if self.tty:
                self._write(self._line(self.stage, "Running"), active=True, detail=self.last_detail)
            return
        if not self.tty:
            return
        if detail and time.monotonic() - self.last_print >= 0.1:
            self.last_detail = detail
            self._write(self._line(self.stage, "Running"), active=True, detail=detail)

    def done(self, number: int, detail: str) -> None:
        with self._lock:
            self._write(self._line(number, f"Done · {detail}"))
            self.stage = 0

    def fail(self, number: int, location: str, reason: str) -> None:
        with self._lock:
            self._write(f"Failed at [{number}/5] {STAGES[number - 1]}: {location}: {reason}")
            self._write("Candidate was not sealed; not deployed.")
            self.stage = 0


def run_streamed(
    argv: Sequence[str],
    progress: Callable[[dict[str, Any]], None],
    *,
    heartbeat: Callable[[], None] | None = None,
    log: Callable[[str], None] | None = None,
    env: Mapping[str, str] | None = None,
    verbose: bool = False,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Drain both pipes concurrently; keep stdout's one JSON result intact."""
    process = subprocess.Popen(
        argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace", env=env
    )
    assert process.stdout is not None and process.stderr is not None
    child_stdout = process.stdout
    child_stderr = process.stderr
    lines: queue.Queue[str | None] = queue.Queue()
    stdout: list[str] = []

    def read_stderr() -> None:
        try:
            for line in child_stderr:
                lines.put(line)
        finally:
            lines.put(None)

    def read_stdout() -> None:
        stdout.append(child_stdout.read())

    stderr_thread = Thread(target=read_stderr, daemon=True)
    stdout_thread = Thread(target=read_stdout, daemon=True)
    stderr_thread.start()
    stdout_thread.start()
    errors: deque[str] = deque(maxlen=20)
    deadline = time.monotonic() + timeout if timeout is not None else None
    while True:
        if deadline is not None and time.monotonic() >= deadline:
            process.kill()
            process.wait()
            assert timeout is not None
            raise subprocess.TimeoutExpired(argv, timeout)
        wait_seconds = 1.0 if deadline is None else min(1.0, max(0.0, deadline - time.monotonic()))
        try:
            line = lines.get(timeout=wait_seconds)
        except queue.Empty:
            if heartbeat is not None:
                heartbeat()
            continue
        if line is None:
            break
        if line.startswith(EVENT_PREFIX):
            try:
                event = json.loads(line[len(EVENT_PREFIX) :])
            except json.JSONDecodeError:
                errors.append(line.strip())
            else:
                if isinstance(event, dict):
                    progress(event)
            continue
        errors.append(line.strip())
        if log is not None:
            log(line)
        elif verbose:
            print("  " + line.rstrip(), file=sys.stderr, flush=True)
    try:
        remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
        returncode = process.wait(timeout=remaining)
        remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
        stdout_thread.join(timeout=remaining)
        if stdout_thread.is_alive():
            assert timeout is not None
            raise subprocess.TimeoutExpired(argv, timeout)
    except subprocess.TimeoutExpired:
        if process.poll() is None:
            process.kill()
            process.wait()
        raise
    output = "".join(stdout)
    if returncode:
        reason = next((line for line in reversed(errors) if line), f"process exited {returncode}")
        raise subprocess.CalledProcessError(returncode, argv, output=output, stderr=reason)
    return subprocess.CompletedProcess(argv, returncode, output, "\n".join(errors))

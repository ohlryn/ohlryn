"""One terminal writer for download workers, with bounded transient rows."""

from __future__ import annotations

import logging
import os
import sys
import time
from collections import Counter
from typing import Any

from rich.console import Console, Group
from rich.live import Live
from rich.text import Text

from ohlryn.acquisition.control import worker_output


class _WorkerOutput:
    """Forward main-thread output; queue scoped worker writes for the renderer."""

    def __init__(self, stream: Any, *, error: bool) -> None:
        self.stream, self.error = stream, error

    def write(self, text: str) -> int:
        if not worker_output(text, error=self.error):
            return self.stream.write(text)
        return len(text)

    def flush(self) -> None:
        self.stream.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self.stream, name)


class DownloadProgress:
    def __init__(self, jobs: list[Any], workers: int, *, console: Console | None = None) -> None:
        self.jobs, self.workers = jobs, workers
        self.out, self.err = sys.stdout, sys.stderr
        self.console = console or Console(file=self.out)
        self.tty = self.console.is_terminal and not self.console.is_dumb_terminal
        self.since = time.monotonic()
        self.active: dict[int, tuple[str, float]] = {}
        self.states: dict[int, str] = {}
        self.messages: dict[int, list[tuple[str, bool]]] = {}
        self.last: tuple[int, str] | None = None
        self.fragments: dict[tuple[int, bool], str] = {}
        self.last_wait: dict[int, str] = {}
        self.logs: list[tuple[str, bool]] = []
        self.interrupted = False
        self.live: Live | None = None
        self.logger = logging.getLogger()
        self.handler_states: dict[logging.Logger, list[logging.Handler]] = {}
        self.logging_events: list[tuple[str, bool]] = []

    def __enter__(self) -> DownloadProgress:
        owner = self

        class QueueLogs(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                message = self.format(record) + "\n"
                if not worker_output(message, error=True):
                    owner.logging_events.append((message.rstrip(), True))

        # Capture terminal handlers (including a RichHandler holding another
        # Console) along acquisition's logger ancestry, while preserving file
        # and diagnostic sinks. An ancestor handler otherwise bypasses stdout
        # redirection and may even point at a stream from a prior invocation.
        def is_console(item: logging.Handler) -> bool:
            if isinstance(item, logging.FileHandler):
                return False
            stream = getattr(item, "stream", None)
            if (
                hasattr(item, "console")
                or stream in (self.out, self.err)
                or getattr(stream, "closed", False)
            ):
                return True
            if stream is None:
                return False
            try:
                return bool(stream.isatty())
            except (AttributeError, OSError, ValueError):
                return False

        targets = [
            self.logger,
            logging.getLogger("ohlryn"),
            logging.getLogger("ohlryn.acquisition"),
        ]
        targets.extend(
            item
            for name, item in logging.Logger.manager.loggerDict.copy().items()
            if name.startswith("ohlryn.acquisition.") and isinstance(item, logging.Logger)
        )
        levels = [item.level for logger in targets for item in logger.handlers if is_console(item)]
        for logger in targets:
            self.handler_states[logger] = logger.handlers
            logger.handlers = [item for item in logger.handlers if not is_console(item)]
            if logger is self.logger or not logger.propagate:
                handler = QueueLogs()
                handler.setLevel(min(levels, default=logging.WARNING))
                handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
                logger.handlers.append(handler)
        sys.stdout = _WorkerOutput(self.out, error=False)  # type: ignore[assignment]
        sys.stderr = _WorkerOutput(self.err, error=True)  # type: ignore[assignment]
        if self.tty:
            # Alternate screen restores the caller's screen even after resize,
            # instead of clearing a stale number of previously wrapped rows.
            self.live = Live(
                self.render(),
                console=self.console,
                screen=True,
                transient=True,
                auto_refresh=False,
                redirect_stdout=False,
                redirect_stderr=False,
                vertical_overflow="crop",
            )
            self.live.start(refresh=True)
        else:
            self._print(f"download: {len(self.jobs)} jobs, workers={self.workers}")
        return self

    def _print(self, message: str, error: bool = False) -> None:
        print(message, file=self.err if error else self.out, flush=True)

    def started(self, identifier: int) -> None:
        self.active[identifier] = ("starting", time.monotonic())
        if not self.tty:
            self._print(f"started: {self.jobs[identifier].label}")
        self.refresh()

    def event(self, identifier: int, phase: str, detail: str) -> None:
        if phase in {"stdout", "stderr"}:
            key = (identifier, phase == "stderr")
            text = self.fragments.get(key, "") + detail
            while "\n" in text:
                line, text = text.split("\n", 1)
                self._log(line, key[1])
            self.fragments[key] = text
        elif identifier in self.active and not self.interrupted:
            self.active[identifier] = (phase, self.active[identifier][1])
            if (
                not self.tty
                and phase in {"retry", "rate", "network", "shared"}
                and self.last_wait.get(identifier) != phase
            ):
                self.last_wait[identifier] = phase
                self._print(f"waiting: {self.jobs[identifier].label}: {phase}")

    def _log(self, message: str, error: bool) -> None:
        if not message:
            return
        if self.tty:
            self.logs.append((message, error))
            self.console.print(Text(message))
        else:
            self._print(message, error)

    def finished(self, identifier: int, state: str, messages: list[tuple[str, bool]]) -> None:
        self.active.pop(identifier, None)
        self.states[identifier] = state
        self.last = (identifier, state)
        for key in [(identifier, False), (identifier, True)]:
            text = self.fragments.pop(key, "")
            if text:
                self._log(text, key[1])
        self.messages[identifier] = messages
        if not self.tty:
            self._print(f"completed: {self.jobs[identifier].label} [{state}]")
            for message, error in messages:
                self._print(message, error)

    def render(self) -> Group:
        try:
            size = os.get_terminal_size(self.out.fileno())
        except (AttributeError, OSError, ValueError):
            width, height = self.console.width, self.console.height
        else:
            width, height = size.columns, size.lines
            # Use the actual pane, even if COLUMNS/LINES environment is stale.
            self.console.width, self.console.height = width, height
        counts = Counter(self.states.values())
        elapsed = time.monotonic() - self.since
        lines = [
            Text(
                f"download {len(self.states)}/{len(self.jobs)} "
                f"ok={counts['success']} skip={counts['skip']} fail={counts['failed']} "
                f"elapsed={elapsed:.0f}s",
            )
        ]
        spinner = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"[int(elapsed * 8) % 10]
        names = {
            "starting": "start",
            "network": "network",
            "processing": "data",
            "rate": "rate wait",
            "retry": "retry wait",
            "shared": "shared wait",
        }
        reserved = 3 if self.last is not None else 2
        for identifier, (phase, since) in list(self.active.items())[: max(0, height - reserved)]:
            age = time.monotonic() - since
            label = self.jobs[identifier].label.replace("\n", " ").replace("\r", " ")
            if self.jobs[identifier].kind == "candles":
                name, timeframe = label.rsplit(" ", 1)
                label = f"{timeframe} {name}"
            lines.append(Text(f"{spinner} {names.get(phase, phase)} {age:.0f}s {label}"))
        if self.last is not None and height >= 2:
            identifier, state = self.last
            label = self.jobs[identifier].label.replace("\n", " ").replace("\r", " ")
            lines.append(Text(f"last {state}: {label}"))
        for line in lines:
            line.no_wrap = True
            line.truncate(max(1, width), overflow="ellipsis")
        return Group(*lines)

    def refresh(self) -> None:
        while self.logging_events:
            message, error = self.logging_events.pop(0)
            self._log(message, error)
        if self.live is not None:
            self.live.update(self.render(), refresh=True)

    def cancelled(self) -> None:
        self.interrupted = True
        self.active = {
            identifier: ("stopping", since) for identifier, (_, since) in self.active.items()
        }
        for identifier in range(len(self.jobs)):
            if identifier not in self.states:
                self.states[identifier] = "cancelled"

    def __exit__(self, *_exc: object) -> None:
        try:
            if self.live is not None:
                self.live.stop()
        finally:
            for logger, handlers in self.handler_states.items():
                logger.handlers = handlers
            sys.stdout, sys.stderr = self.out, self.err
        if self.tty:
            for message, error in self.logs:
                self._print(message, error)
            for identifier in sorted(self.messages):
                self._print(f"completed: {self.jobs[identifier].label} [{self.states[identifier]}]")
                for message, error in self.messages[identifier]:
                    self._print(message, error)
        counts = Counter(self.states.values())
        self._print(
            f"download summary: {len(self.states)}/{len(self.jobs)} jobs; "
            f"success={counts['success']} skip={counts['skip']} failed={counts['failed']} "
            f"cancelled={counts['cancelled']}; elapsed={time.monotonic() - self.since:.1f}s",
        )

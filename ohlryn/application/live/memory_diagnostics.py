"""Where a live process's memory goes, on request, without touching its trading.

A bot that grows from a few hundred MB to twice that in its first minutes and
then stays flat is not leaking in the usual sense, and ``ps`` cannot say what the
extra was: the growth is a pile of small-object arenas, and an arena has no
owner. :mod:`tracemalloc` is the tool that names owners, and it has to be
running *before* the allocations it is asked about. That is why this is an
opt-in the operator sets in the environment file and restarts into, and not
something to attach to a process that is already misbehaving.

**Turning it on.** One line in the bot's environment file, then a restart:
``OHLRYN_MEMORY_DIAGNOSTICS=1`` for the defaults, or a comma-separated
``frames=<1..100>,interval=<seconds, at least 10>``. Reports go to the
``ohlryn.live.memory`` logger. Tracing slows every allocation and the report
keeps two snapshots alive, so it is for a beta bot, not a production one.

**Off means absent.** Nothing here is imported unless the variable is set, so a
bot without it does not even load :mod:`tracemalloc`; the runner checks the
variable before importing this module.

**Never on the trading path.** A snapshot is taken on a thread of its own and
every failure inside it is a warning, because a diagnostic that could stop a bot
is worse than the thing it was started to find. The one cost it cannot hide is
the GIL: ``tracemalloc.take_snapshot`` is C code that holds it for the whole
copy, so the event loop stalls for that long no matter which thread asked. The
log says how long that was, separately from the analysis that follows it, which
shares the GIL politely.

**Paths, line numbers and sizes only.** No value, no order, no symbol reaches the
log -- :mod:`tracemalloc` does not know them, and nothing here goes looking.
"""

from __future__ import annotations

import logging
import threading
import time
import tracemalloc
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ohlryn.application.live.errors import LiveConfigError

logger = logging.getLogger("ohlryn.live.memory")

#: Frames :mod:`tracemalloc` keeps per allocation. Deeper means a longer call
#: path in the report and a bigger table behind it.
DEFAULT_FRAMES = 10
MAX_FRAMES = 100

#: Fifteen minutes: one bar of the bots this was written for, and long enough
#: that a snapshot's pause is rare against the trading it interrupts.
DEFAULT_INTERVAL_SECONDS = 900.0
#: Below this a snapshot would be most of what the process does.
MIN_INTERVAL_SECONDS = 10.0

#: Rows in each ranking, and how many of the largest allocators also get the
#: call path that led to them.
TOP_ROWS = 20
TOP_TRACEBACKS = 5

_TRUTHY = frozenset({"1", "on", "true", "yes"})
_FALSY = frozenset({"0", "off", "false", "no"})
_MiB = 1024 * 1024


@dataclass(frozen=True, slots=True)
class MemoryDiagnosticsSettings:
    frames: int = DEFAULT_FRAMES
    interval_seconds: float = DEFAULT_INTERVAL_SECONDS


def parse_settings(value: str | None, *, variable: str) -> MemoryDiagnosticsSettings | None:
    """Read the environment variable, or ``None`` for the diagnostics being off.

    ``1`` turns it on with the defaults. ``frames=25,interval=300`` turns it on
    with those two changed; a bare ``1`` among them is accepted and means
    nothing more. Anything else is refused before the run opens a venue -- an
    operator who typed ``intervall=300`` should hear that now, not find three
    hours later that the log they were waiting for was never going to come.
    """

    if value is None or not value.strip():
        return None
    frames = DEFAULT_FRAMES
    interval = DEFAULT_INTERVAL_SECONDS
    enabled = False
    for token in (part.strip().lower() for part in value.split(",")):
        if token in _TRUTHY:
            enabled = True
        elif token in _FALSY:
            return None
        elif token.startswith("frames="):
            frames = _bounded_int(token, variable, low=1, high=MAX_FRAMES)
            enabled = True
        elif token.startswith("interval="):
            interval = float(_bounded_int(token, variable, low=int(MIN_INTERVAL_SECONDS)))
            enabled = True
        else:
            raise LiveConfigError(
                f"{variable} does not understand {token!r}: use 1, or a comma-separated "
                f"list of frames=<1..{MAX_FRAMES}> and interval=<seconds, at least "
                f"{int(MIN_INTERVAL_SECONDS)}>"
            )
    return MemoryDiagnosticsSettings(frames=frames, interval_seconds=interval) if enabled else None


def _bounded_int(token: str, variable: str, *, low: int, high: int | None = None) -> int:
    name, _, raw = token.partition("=")
    try:
        number = int(raw)
    except ValueError:
        number = low - 1
    if number < low or (high is not None and number > high):
        bounds = f"at least {low}" if high is None else f"{low}..{high}"
        raise LiveConfigError(f"{variable}: {name} must be a whole number, {bounds} (got {raw!r})")
    return number


@dataclass(frozen=True, slots=True)
class ProcessMemory:
    rss_bytes: int | None
    peak_rss_bytes: int | None


def read_process_memory() -> ProcessMemory:
    """``VmRSS`` and ``VmHWM`` from ``/proc``, or nothing off Linux.

    Not substituted with something else elsewhere: an RSS from a different
    source would sit in the log beside a Linux server's and invite a
    comparison it cannot bear.
    """

    try:
        text = Path("/proc/self/status").read_text(encoding="ascii", errors="replace")
    except OSError:
        return ProcessMemory(None, None)
    found: dict[str, int] = {}
    for line in text.splitlines():
        name, _, rest = line.partition(":")
        if name in ("VmRSS", "VmHWM"):
            fields = rest.split()
            if fields and fields[0].isdigit():
                found[name] = int(fields[0]) * 1024
    return ProcessMemory(found.get("VmRSS"), found.get("VmHWM"))


class MemoryDiagnostics:
    """Starts :mod:`tracemalloc`, then reports on it at ready and on an interval."""

    def __init__(
        self,
        settings: MemoryDiagnosticsSettings,
        *,
        read_memory: Callable[[], ProcessMemory] = read_process_memory,
        take_snapshot: Callable[[], tracemalloc.Snapshot] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._read_memory = read_memory
        self._take_snapshot = take_snapshot or (lambda: tracemalloc.take_snapshot())
        self._monotonic = monotonic
        self._stopped = threading.Event()
        self._thread: threading.Thread | None = None
        self._started_tracing = False
        self._baseline: tracemalloc.Snapshot | None = None
        self._previous: tracemalloc.Snapshot | None = None
        self._count = 0

    @classmethod
    def from_environment(cls, value: str | None, *, variable: str) -> MemoryDiagnostics | None:
        """The diagnostics the variable asks for, already tracing, or ``None``."""

        settings = parse_settings(value, variable=variable)
        if settings is None:
            return None
        diagnostics = cls(settings)
        diagnostics.begin()
        return diagnostics

    def begin(self) -> None:
        """Start tracing. Everything allocated before this is invisible to it."""

        if not tracemalloc.is_tracing():
            tracemalloc.start(self._settings.frames)
            self._started_tracing = True

    def start_snapshots(self) -> None:
        """Begin reporting on a thread of its own; call once the run is ready."""

        if self._thread is not None:
            return
        # A daemon: a snapshot of a large heap cannot be interrupted, and a
        # process that has finished trading should not wait on one to exit.
        self._thread = threading.Thread(
            target=self.run, args=(self._stopped.wait,), name="memory-diagnostics", daemon=True
        )
        self._thread.start()

    def stop(self, *, timeout: float = 5.0) -> None:
        """Stop reporting, and tracing too if this started it and is idle."""

        self._stopped.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
            if thread.is_alive():
                return
        if self._started_tracing and tracemalloc.is_tracing():
            tracemalloc.stop()
            self._started_tracing = False

    def run(self, wait: Callable[[float], bool]) -> None:
        """The reporting loop. ``wait`` returns true when it is time to stop.

        Injected so a test can drive it with no clock at all: it is the thread's
        ``Event.wait`` in the process and a counter in a test.
        """

        # Said here and not when tracing began: that is before the run has a log.
        logger.info(
            "memory diagnostics: %d frames per allocation, a snapshot at ready and then every %d s",
            tracemalloc.get_traceback_limit(),
            int(self._settings.interval_seconds),
        )
        self.capture("ready")
        while not wait(self._settings.interval_seconds):
            self.capture("interval")

    def capture(self, label: str) -> None:
        """One snapshot, logged. Never raises: this must not reach a trading loop."""

        try:
            self._capture(label)
        except Exception:  # a diagnostic must not become a fault
            logger.warning("memory diagnostics snapshot %r failed", label, exc_info=True)

    def _capture(self, label: str) -> None:
        began = self._monotonic()
        snapshot = self._take_snapshot()
        taken = self._monotonic()
        current, peak = tracemalloc.get_traced_memory()
        process = self._read_memory()
        previous = self._previous
        baseline = self._baseline

        lines: list[str] = []
        if previous is not None:
            lines += _growth("since the previous snapshot", snapshot, previous)
        if baseline is not None and baseline is not previous:
            lines += _growth("since ready", snapshot, baseline)
        lines += _largest(snapshot)
        analysed = self._monotonic()

        self._count += 1
        self._previous = snapshot
        if self._baseline is None:
            self._baseline = snapshot
        logger.info(
            "memory snapshot #%d (%s): rss=%s hwm=%s traced=%s traced_peak=%s; "
            "snapshot %.2f s holding the GIL, analysis %.2f s",
            self._count,
            label,
            _mib(process.rss_bytes),
            _mib(process.peak_rss_bytes),
            _mib(current),
            _mib(peak),
            taken - began,
            analysed - taken,
        )
        for line in lines:
            logger.info("memory #%d %s", self._count, line)


def _mib(size: int | None) -> str:
    return "n/a" if size is None else f"{size / _MiB:.1f} MiB"


def _signed_mib(size: int) -> str:
    return f"{size / _MiB:+.2f} MiB"


def _short(path: str) -> str:
    marker = "site-packages/"
    _, found, tail = path.partition(marker)
    return tail if found else path


def _own(stat: tracemalloc.Statistic | tracemalloc.StatisticDiff) -> bool:
    """Whether an allocation site is this tool's own bookkeeping or unattributed."""

    filename = stat.traceback[-1].filename
    return filename in ("<unknown>", tracemalloc.__file__, __file__)


def _growth(title: str, current: tracemalloc.Snapshot, older: tracemalloc.Snapshot) -> list[str]:
    grown = [
        diff
        for diff in current.compare_to(older, "lineno")
        if diff.size_diff > 0 and not _own(diff)
    ][:TOP_ROWS]
    lines = [f"growth {title}, top {TOP_ROWS} by line:"]
    for diff in grown:
        frame = diff.traceback[0]
        lines.append(
            f"  {_signed_mib(diff.size_diff)} ({diff.count_diff:+d} blocks) now "
            f"{_mib(diff.size)}  {_short(frame.filename)}:{frame.lineno}"
        )
    if not grown:
        lines.append("  nothing grew")
    return lines


def _largest(snapshot: tracemalloc.Snapshot) -> list[str]:
    """The biggest holders by allocation call path, the top few with the path.

    A traceback is oldest frame first, so the allocation site is the last one;
    the headline shows that, and the call path below it reads caller to callee.
    """

    top = [stat for stat in snapshot.statistics("traceback") if not _own(stat)][:TOP_ROWS]
    lines = [f"largest now, top {TOP_ROWS} by call path (top {TOP_TRACEBACKS} with path):"]
    for rank, stat in enumerate(top, start=1):
        site = stat.traceback[-1]
        lines.append(
            f"  {rank}. {_mib(stat.size)} in {stat.count} blocks  "
            f"{_short(site.filename)}:{site.lineno}"
        )
        if rank <= TOP_TRACEBACKS:
            lines.extend(f"       {_short(f.filename)}:{f.lineno}" for f in stat.traceback)
    return lines

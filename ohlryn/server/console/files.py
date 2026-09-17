"""Bounded read-only source and canonical event-log views for the old UI."""

import ast
import json
import re
from pathlib import Path

_LOG_LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}


_LEVEL_IN_LINE = re.compile(r"\[(DEBUG|INFO|WARNING|ERROR|CRITICAL)\]")


def runtime_logs(path: Path, *, limit: int, cursor: int, level: str | None):
    """Serve the run's own log file from a byte offset.

    The cursor is a byte offset because that is what a growing text file can
    answer cheaply and exactly. Rotation is the one thing that invalidates it:
    at midnight the file restarts and the old offset points past the end of a
    shorter file. That reads as "the log went backwards", so a cursor beyond
    the end restarts from the beginning of the current file rather than
    returning nothing -- a reader that silently stopped receiving lines is
    worse than one that repeats a screenful.
    """

    minimum_level = _LOG_LEVELS[level.upper()] if level else 0
    size = path.stat().st_size
    if cursor > size:
        cursor = 0
    with path.open("rb") as source:
        if cursor:
            source.seek(cursor)
        else:
            # A first request tails a bounded window rather than the whole file:
            # a month of retention is not what a screen is asking for.
            source.seek(max(0, size - 2 * 1024 * 1024))
            if source.tell():
                source.readline()
        start = source.tell()
        raw = source.read()
    # Counted from what was actually read, not from the size seen a moment
    # earlier: the writer is appending while this runs, and a cursor that
    # claimed bytes this read did not return would skip them.
    next_cursor = start + len(raw)
    if raw and not raw.endswith(b"\n"):
        # The last line is still being written. Leaving it for the next request
        # is what keeps one record from arriving as two.
        partial = raw.rsplit(b"\n", 1)[-1]
        raw = raw[: len(raw) - len(partial)]
        next_cursor -= len(partial)
    lines = raw.decode("utf-8", errors="replace").splitlines()
    displayed: list[str] = []
    for line in lines:
        found = _LEVEL_IN_LINE.search(line)
        if found is None:
            # A traceback's own lines carry no level. They belong to the record
            # above them, so they are kept only when that record was kept.
            if displayed:
                displayed.append(line)
            continue
        if _LOG_LEVELS[found.group(1)] < minimum_level:
            continue
        displayed.append(line)
    return {
        "lines": displayed[-limit:],
        "cursor": next_cursor,
        "cursor_kind": "byte_offset",
        "truncated": False,
        "file_name": path.name,
    }


def event_logs(path: Path, *, limit: int, cursor: int, level: str | None):
    minimum_level = _LOG_LEVELS[level.upper()] if level else 0
    with path.open("rb") as source:
        source.seek(0, 2)
        size = source.tell()
        if cursor > size:
            raise ValueError("event-log-truncated; restart the log cursor")
        if not cursor:
            # Initial request tails a bounded window, never the entire event history.
            start = max(0, size - 2 * 1024 * 1024)
            source.seek(start)
            if start:
                source.readline()
            raw = source.read(size - source.tell())
            lines = raw.splitlines(keepends=True)
            if lines and not lines[-1].endswith(b"\n"):
                size -= len(lines.pop())
            lines = lines[-limit:]
            next_cursor = size
        else:
            source.seek(cursor)
            lines = []
            next_cursor = cursor
            for _ in range(limit):
                line = source.readline(1024 * 1024)
                if not line:
                    break
                if not line.endswith(b"\n"):
                    break
                lines.append(line)
                next_cursor = source.tell()
    displayed = []
    for line in lines:
        event = json.loads(line)
        severity = str(event["severity"]).upper()
        if _LOG_LEVELS[severity] < minimum_level:
            continue
        # Exclude arbitrary error messages and private venue/strategy payloads.
        displayed.append(
            f"{event['occurred_at']} [{severity}] {event['kind']} "
            f"{event['symbol']} strategy={event.get('strategy_id')} event={event['event_id']}"
        )
    return {
        "lines": displayed,
        "cursor": next_cursor,
        "cursor_kind": "byte_offset",
        "file_name": "events.jsonl (execution events)",
    }


def strategy_sources(config):
    """Read class declarations without importing plugins or executing user code."""
    if config.workspace is None:
        raise ValueError("strategy-workspace-not-configured")
    root = config.workspace.resolve()
    wanted = {s.class_name for s in config.strategies}
    found = {}
    for path in sorted(root.rglob("*.py")):
        resolved = path.resolve()
        if not resolved.is_relative_to(root) or path.stat().st_size > 2 * 1024 * 1024:
            continue
        text = path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name in wanted:
                if node.name in found:
                    raise ValueError("ambiguous-strategy-source")
                charts = None
                for item in node.body:
                    if isinstance(item, ast.Assign) and any(
                        isinstance(t, ast.Name) and t.id == "charts" for t in item.targets
                    ):
                        try:
                            value = ast.literal_eval(item.value)
                            if isinstance(value, dict):
                                charts = value
                        except (ValueError, TypeError):
                            pass
                found[node.name] = (str(path.relative_to(root)), text, charts)
    result = []
    for strategy in config.strategies:
        if strategy.class_name not in found:
            raise ValueError("strategy-source-not-found")
        path, source, charts = found[strategy.class_name]
        result.append(
            {
                "config_path": str(strategy.path),
                "strategy_id": strategy.strategy_id,
                "config_content": {
                    "strategy_name": strategy.class_name,
                    "timeframe": strategy.requirements.primary_timeframe,
                    "pairs": list(strategy.instrument_ids),
                    "strategy_params": dict(strategy.params),
                    "capital_weight": strategy.capital_weight,
                },
                "strategy_name": strategy.class_name,
                "strategy_file": path,
                "strategy_source": source,
                "chart_config": charts,
                "availability": {"chart_indicators": "unavailable"},
            }
        )
    return result

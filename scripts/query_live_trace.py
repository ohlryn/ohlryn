#!/usr/bin/env python3
"""Read one runtime's local trace JSONL without importing the trading application."""

from __future__ import annotations

import argparse
import gzip
import json
import math
import re
import sys
import zlib
from collections import defaultdict, deque
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

Record = dict[str, Any]
_ORDER = "ohlryn.order.key"
_POSITION = "ohlryn.position.key"
_IDENTITIES = (_ORDER, _POSITION)
_HTTP = "http.server.request"


_ROLLUP_COUNTS = ("count", "sum_ns", "max_ns", "max_late_ns")
_CLOSED_NAME = re.compile(r"(trace\.jsonl\.(\d{4}-\d{2}-\d{2})(?:\.\d{4,})?)(\.gz)?")
_DAY_NS = 86_400 * 1_000_000_000


class TraceSource:
    def __init__(self, source: Path) -> None:
        self._source = source
        self.skipped: dict[Path, int] = {}
        self.damaged: dict[Path, str] = {}

    def files(self, since: int | None, until: int | None) -> list[Path]:
        if not self._source.is_dir():
            return [self._source]
        closed: dict[str, tuple[str, Path]] = {}
        for path in sorted(self._source.glob("trace.jsonl.*")):
            named = _CLOSED_NAME.fullmatch(path.name)
            if named is not None:
                closed.setdefault(named[1], (named[2], path))
        files = [
            path
            for _, (day, path) in sorted(closed.items())
            if self._may_overlap(day, path, since, until)
        ]
        active = self._source / "trace.jsonl"
        if active.exists():
            files.append(active)
        elif not closed:
            raise ValueError("the runtime directory has no trace.jsonl files")
        return files

    @staticmethod
    def _may_overlap(day: str, path: Path, since: int | None, until: int | None) -> bool:
        if until is not None and utc_ns(f"{day}T00:00:00+00:00") - _DAY_NS >= until:
            return False
        try:
            return since is None or path.stat().st_mtime_ns + _DAY_NS >= since
        except FileNotFoundError:
            return True

    def rows(self, since: int | None = None, until: int | None = None) -> Iterator[Record]:
        for path in self.files(since, until):
            self.skipped[path] = 0
            try:
                with self._open(path) as stream:
                    for line in stream:
                        row = parse(line)
                        if row is None:
                            self.skipped[path] += 1
                        else:
                            yield row
            except (EOFError, zlib.error, gzip.BadGzipFile) as damage:
                self.damaged[path] = str(damage)

    @staticmethod
    def _open(path: Path) -> IO[bytes]:
        try:
            if path.suffix == ".gz":
                return gzip.open(path, "rb")
            return path.open("rb")
        except FileNotFoundError:
            return gzip.open(path.with_name(path.name + ".gz"), "rb")

    def report(self, duplicates: int) -> None:
        if skipped := sum(self.skipped.values()):
            print(f"Skipped {skipped} invalid JSONL records.", file=sys.stderr)
        for path, damage in self.damaged.items():
            print(f"{path.name} is damaged after its readable records: {damage}", file=sys.stderr)
        if duplicates:
            print(f"Ignored {duplicates} duplicate records.", file=sys.stderr)


def parse(line: bytes) -> Record | None:
    try:
        row = json.loads(line)
    except (ValueError, UnicodeError):
        return None
    if not isinstance(row, dict):
        return None
    return row if (is_rollup(row) if row.get("kind") == "rollup" else is_span(row)) else None


def is_span(row: Record) -> bool:
    return (
        all(isinstance(row.get(key), str) for key in ("trace_id", "span_id", "stage"))
        and row.get("outcome") in ("ok", "error", "cancelled")
        and type(row.get("timestamp_ns")) is int
        and type(row.get("duration_ns")) is int
        and row["duration_ns"] >= 0
        and isinstance(row.get("attributes", {}), dict)
    )


def is_rollup(row: Record) -> bool:
    if (
        row.get("version") != 1
        or not all(isinstance(row.get(key), str) for key in ("run_id", "minute_utc", "work"))
        or not all(type(row.get(key)) is int and row[key] >= 0 for key in _ROLLUP_COUNTS)
    ):
        return False
    try:
        utc_ns(row["minute_utc"])
    except argparse.ArgumentTypeError:
        return False
    return True


def completed_ns(row: Record) -> int:
    return utc_ns(row["minute_utc"]) if row.get("kind") == "rollup" else row["timestamp_ns"]


def distinct(rows: Iterable[Record]) -> tuple[list[Record], int]:
    kept: dict[object, Record] = {}
    total = 0
    for row in rows:
        total += 1
        if row.get("kind") == "rollup":
            key: object = tuple(sorted(row.items()))
        else:
            key = (row["trace_id"], row["span_id"])
        kept.setdefault(key, row)
    return list(kept.values()), total - len(kept)


def identities_of(row: Record) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    attrs = row.get("attributes", {})
    named = {(field, attrs[field]) for field in _IDENTITIES if isinstance(attrs.get(field), str)}
    audited = attrs.get("ohlryn.position.keys")
    listed = {
        (_POSITION, value)
        for value in (audited if isinstance(audited, list) else ())
        if isinstance(value, str)
    }
    return named, named | listed


def related_traces(
    rows: Iterable[Record], *, trace_id: str | None, order_key: str | None
) -> set[str]:
    followed: dict[str, set[tuple[str, str]]] = defaultdict(set)
    holders: dict[tuple[str, str], set[str]] = defaultdict(set)
    for row in rows:
        if row.get("kind") == "rollup":
            continue
        named, mentioned = identities_of(row)
        if named:
            followed[row["trace_id"]] |= named
        for identity in mentioned:
            holders[identity].add(row["trace_id"])
    pending = set() if trace_id is None else {trace_id}
    if order_key is not None:
        pending |= holders.get((_ORDER, order_key), set())
    found: set[str] = set()
    while pending:
        trace = pending.pop()
        found.add(trace)
        for identity in followed.get(trace, ()):
            pending |= holders[identity] - found
    return found


def related_records(
    rows: list[Record], *, trace_id: str | None, order_key: str | None
) -> list[Record]:
    """Follow order/position keys and show the ancestors and children of matching spans."""
    span_rows = {row["span_id"]: row for row in rows}
    children: dict[str, list[str]] = defaultdict(list)
    identities: dict[tuple[str, str], list[str]] = defaultdict(list)
    selected = []
    for row in rows:
        span_id = row["span_id"]
        parent = row.get("parent_span_id")
        if isinstance(parent, str):
            children[parent].append(span_id)
        attrs = row.get("attributes", {})
        for field in _IDENTITIES:
            value = attrs.get(field)
            if isinstance(value, str):
                identities[field, value].append(span_id)
        audited = attrs.get("ohlryn.position.keys")
        if isinstance(audited, list):
            for value in audited:
                if isinstance(value, str):
                    identities[_POSITION, value].append(span_id)
        if trace_id is not None and row["trace_id"] == trace_id:
            selected.append(span_id)
    if order_key is not None:
        selected.extend(identities[_ORDER, order_key])

    pending = deque(selected)
    included: set[str] = set()
    resolved: set[tuple[str, str]] = set()
    while pending:
        span_id = pending.popleft()
        if span_id in included:
            continue
        included.add(span_id)
        row = span_rows[span_id]
        pending.extend(children[span_id])
        attrs = row.get("attributes", {})
        for field in _IDENTITIES:
            value = attrs.get(field)
            if isinstance(value, str) and (field, value) not in resolved:
                resolved.add((field, value))
                pending.extend(identities[field, value])

    # Include timing context from enclosing spans without taking unrelated siblings.
    context = set(included)
    for span_id in included:
        ancestor = span_rows[span_id].get("parent_span_id")
        while isinstance(ancestor, str) and ancestor in span_rows and ancestor not in context:
            context.add(ancestor)
            ancestor = span_rows[ancestor].get("parent_span_id")
    return [row for row in rows if row["span_id"] in context]


def unique_records(rows: list[Record]) -> list[Record]:
    unique = {}
    for row in rows:
        attrs = row.get("attributes", {})
        event = attrs.get("ohlryn.event.key") or attrs.get("ohlryn.fill.event_key")
        key = (row["stage"], event) if isinstance(event, str) else ("span", row["span_id"])
        unique.setdefault(key, row)
    return list(unique.values())


def summarize(rows: list[Record]) -> list[Record]:
    routes: dict[tuple[str, str], list[Record]] = defaultdict(list)
    for row in rows:
        if row["stage"] != _HTTP:
            continue
        attrs = row.get("attributes", {})
        routes[
            attrs.get("http.request.method", "_OTHER"), attrs.get("http.route", "<unmatched>")
        ].append(row)

    summary = []
    for (method, route), requests in sorted(routes.items()):
        durations = sorted(row["duration_ns"] for row in requests)
        errors = sum(
            row["outcome"] in {"error", "cancelled"}
            or row.get("attributes", {}).get("http.response.status_code", 0) >= 400
            for row in requests
        )
        summary.append(
            {
                "method": method,
                "route": route,
                "requests": len(requests),
                "errors": errors,
                "error_rate": errors / len(requests),
                "p50_ms": durations[math.ceil(len(durations) * 0.50) - 1] / 1_000_000,
                "p95_ms": durations[math.ceil(len(durations) * 0.95) - 1] / 1_000_000,
            }
        )
    return summary


def utc_ns(value: str) -> int:
    try:
        moment = datetime.fromisoformat(value)
        if moment.utcoffset() is None:
            raise ValueError
        delta = moment.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("use an ISO 8601 timestamp with a timezone") from exc
    return ((delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds) * 1_000


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="one runtime directory or one JSONL file")
    parser.add_argument("--since", type=utc_ns, help="include completions from this ISO 8601 time")
    parser.add_argument("--until", type=utc_ns, help="exclude completions at or after this time")
    parser.add_argument("--route", help="declared API route template, such as /api/v1/snapshot")
    parser.add_argument("--error-type", help="exact error.type, such as 503 or timeout")
    identity = parser.add_mutually_exclusive_group()
    identity.add_argument("--trace-id")
    identity.add_argument("--order-key", help="pseudonymous order key from a trace row")
    parser.add_argument(
        "--summary", action="store_true", help="emit grouped HTTP counts and latency"
    )
    parser.add_argument(
        "--rollups", action="store_true", help="emit per-minute counts of routine work"
    )
    args = parser.parse_args()
    if args.since is not None and args.until is not None and args.since >= args.until:
        parser.error("--since must precede --until")
    if args.rollups and (
        args.summary or args.route or args.error_type or args.trace_id or args.order_key
    ):
        parser.error("--rollups accepts only --since and --until")

    def selected(row: Record) -> bool:
        completed = completed_ns(row)
        return (
            (row.get("kind") == "rollup") is args.rollups
            and (args.since is None or completed >= args.since)
            and (args.until is None or completed < args.until)
            and (args.error_type is None or row.get("error.type") == args.error_type)
            and (args.route is None or row.get("attributes", {}).get("http.route") == args.route)
        )

    source = TraceSource(args.source)
    try:
        if args.trace_id or args.order_key:
            traces = related_traces(source.rows(), trace_id=args.trace_id, order_key=args.order_key)
            rows, duplicates = distinct(
                row for row in source.rows() if row.get("trace_id") in traces
            )
            rows = related_records(rows, trace_id=args.trace_id, order_key=args.order_key)
            rows = [row for row in rows if selected(row)]
        else:
            rows, duplicates = distinct(
                row
                for row in source.rows(args.since, args.until)
                if selected(row) and (not args.summary or row["stage"] == _HTTP)
            )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    source.report(duplicates)

    if args.rollups:
        for row in sorted(rows, key=lambda item: (item["minute_utc"], item["work"])):
            print(json.dumps(row))
        return
    rows = unique_records(rows)
    if args.summary:
        print(json.dumps(summarize(rows), indent=2))
    else:
        for row in sorted(rows, key=lambda item: item.get("started_at_ns", item["timestamp_ns"])):
            print(json.dumps(row))


if __name__ == "__main__":
    main()

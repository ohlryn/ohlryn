#!/usr/bin/env python3
"""Read one runtime's local trace JSONL without importing the trading application."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import defaultdict, deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

Record = dict[str, Any]
_ORDER = "ohlryn.order.key"
_POSITION = "ohlryn.position.key"
_IDENTITIES = (_ORDER, _POSITION)
_HTTP = "http.server.request"


def read_records(source: Path) -> list[Record]:
    if source.is_dir():
        files = sorted(
            path
            for path in source.glob("trace.jsonl.*")
            if re.fullmatch(r"trace\.jsonl\.\d{4}-\d{2}-\d{2}", path.name)
        )
        active = source / "trace.jsonl"
        if active.exists():
            files.append(active)
        if not files:
            raise ValueError("the runtime directory has no trace.jsonl files")
    else:
        files = [source]

    records = []
    skipped = 0
    for path in files:
        with path.open("rb") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except (ValueError, UnicodeError):
                    skipped += 1
                    continue
                if (
                    not isinstance(row, dict)
                    or not all(
                        isinstance(row.get(key), str) for key in ("trace_id", "span_id", "stage")
                    )
                    or row.get("outcome") not in ("ok", "error", "cancelled")
                    or type(row.get("timestamp_ns")) is not int
                    or type(row.get("duration_ns")) is not int
                    or row["duration_ns"] < 0
                    or not isinstance(row.get("attributes", {}), dict)
                ):
                    skipped += 1
                    continue
                records.append(row)
    if skipped:
        print(f"Skipped {skipped} invalid JSONL records.", file=sys.stderr)
    return records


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
    args = parser.parse_args()
    if args.since is not None and args.until is not None and args.since >= args.until:
        parser.error("--since must precede --until")
    try:
        rows = read_records(args.source)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    if args.trace_id or args.order_key:
        rows = related_records(rows, trace_id=args.trace_id, order_key=args.order_key)
    rows = unique_records(
        [
            row
            for row in rows
            if (args.since is None or row["timestamp_ns"] >= args.since)
            and (args.until is None or row["timestamp_ns"] < args.until)
            and (args.error_type is None or row.get("error.type") == args.error_type)
            and (args.route is None or row.get("attributes", {}).get("http.route") == args.route)
        ]
    )
    if args.summary:
        print(json.dumps(summarize(rows), indent=2))
    else:
        for row in sorted(rows, key=lambda item: item.get("started_at_ns", item["timestamp_ns"])):
            print(json.dumps(row))


if __name__ == "__main__":
    main()

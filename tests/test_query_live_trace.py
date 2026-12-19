"""Exercise the offline query as an operator runs it from a checkout."""

import json
import subprocess
import sys
from pathlib import Path

_SCRIPT = Path(__file__).parents[1] / "scripts" / "query_live_trace.py"
_NOW = 1_797_638_400_000_000_000


def _row(trace, span, stage, *, offset=0, duration_ms=1, parent=None, **attributes):
    return {
        "trace_id": trace,
        "span_id": span,
        "parent_span_id": parent,
        "stage": stage,
        "timestamp_ns": _NOW + offset * 1_000_000_000,
        "duration_ns": duration_ms * 1_000_000,
        "outcome": "ok",
        "attributes": attributes,
    }


def _query(directory, *args):
    return subprocess.run(
        [sys.executable, str(_SCRIPT), str(directory), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def test_offline_query_groups_http_and_deduplicates_one_trade_across_rotation(tmp_path):
    fill = {
        "ohlryn.order.key": "entry-key",
        "ohlryn.event.key": "fill-key",
        "ohlryn.event.kind": "fill_applied",
    }
    route = {"http.route": "/api/v1/snapshot", "http.request.method": "GET"}
    first = _row("request-a", "http-a", "http.server.request", **route)
    second = _row(
        "request-b",
        "http-b",
        "http.server.request",
        duration_ms=41,
        **route,
        **{"http.response.status_code": 503},
    )
    second["error.type"] = "503"
    history = [
        first,
        _row("decision", "plan", "order.planned", **{"ohlryn.order.key": "entry-key"}),
        _row("delivery", "fill", "order.event", **fill),
        _row(
            "delivery",
            "projected",
            "position.fill_projected",
            **{"ohlryn.order.key": "entry-key", "ohlryn.position.key": "position-a"},
        ),
    ]
    active = [
        second,
        _row("recovery", "replay", "order.event", offset=5, **fill),
        _row(
            "scheduler", "protect", "position.protection", **{"ohlryn.position.key": "position-a"}
        ),
        _row(
            "scheduler",
            "protector",
            "order.connector",
            parent="protect",
            **{"ohlryn.order.key": "protector-key"},
        ),
        _row(
            "audit",
            "audit-span",
            "position.audit",
            **{"ohlryn.position.keys": ["position-a", "position-b"]},
        ),
        _row("audit", "reconcile", "position.reconciliation", parent="audit-span"),
        _row("other", "unrelated", "position.protection", **{"ohlryn.position.key": "position-b"}),
    ]
    for path, rows in (
        (tmp_path / "trace.jsonl.2026-12-18", history),
        (tmp_path / "trace.jsonl", active),
    ):
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    with (tmp_path / "trace.jsonl").open("a", encoding="utf-8") as stream:
        stream.write('{"partial":')

    result = _query(tmp_path, "--route", "/api/v1/snapshot", "--summary")
    assert json.loads(result.stdout) == [
        {
            "method": "GET",
            "route": "/api/v1/snapshot",
            "requests": 2,
            "errors": 1,
            "error_rate": 0.5,
            "p50_ms": 1.0,
            "p95_ms": 41.0,
        }
    ]
    assert "Skipped 1" in result.stderr

    filtered = _query(tmp_path, "--error-type", "503", "--since", "2026-12-19T00:00:00Z")
    assert json.loads(filtered.stdout)["span_id"] == "http-b"
    for selector in (("--trace-id", "decision"), ("--order-key", "entry-key")):
        selected = [json.loads(line) for line in _query(tmp_path, *selector).stdout.splitlines()]
        assert {row["span_id"] for row in selected} == {
            "plan",
            "fill",
            "projected",
            "protect",
            "protector",
            "audit-span",
            "reconcile",
        }

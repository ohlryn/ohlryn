"""Small, human-readable projection of a stored candidate run summary."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

_KEY_METRICS = (
    ("Return", "generic-summary", "roi"),
    ("CAGR", "growth-profile", "cagr"),
    ("MDD", "generic-summary", "mtm_mdd"),
    ("Trades", "generic-summary", "trade_count"),
)


def _number(value: object) -> str:
    """Two decimals for a measured value; a count stays whole."""

    return f"{value:.2f}" if isinstance(value, float) else str(value)


def _period_line(period: object) -> str | None:
    if not (
        isinstance(period, dict)
        and isinstance(period.get("start"), str)
        and isinstance(period.get("end"), str)
    ):
        return None
    start, end = period["start"], period["end"]
    try:
        days = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()
    except ValueError:
        return f"Period: {start} to {end}"
    return f"Period: {start[:10]} to {end[:10]} ({round(days / 86400)} days)"


def compact_performance_lines(summary: Mapping[str, Any] | None, *, indent: str = "") -> list[str]:
    """Read only report values already stored by the backtest.

    The run verified the candidate; its numbers say what that run produced
    over its own period, not what the strategy will earn, and the lines say
    so where they are read.
    """
    if summary is None or not isinstance(summary.get("reports"), list):
        return [f"{indent}Performance: unavailable (no saved run summary)"]
    lines: list[str] = []
    period = _period_line(summary.get("period"))
    if period is not None:
        lines.append(f"{indent}{period}")
    reports = {
        report.get("definition_id"): report.get("metrics", {})
        for report in summary["reports"]
        if isinstance(report, dict)
    }
    values = []
    for label, definition, name in _KEY_METRICS:
        metric = reports.get(definition, {}).get(name)
        if not isinstance(metric, dict):
            if name != "roi":  # Older runs did not store it; nothing to say.
                values.append(f"{label} n/a")
        elif metric.get("state") != "present":
            reason = metric.get("reason")
            values.append(f"{label} n/a ({reason})" if reason else f"{label} n/a")
        else:
            value = metric.get("value")
            unit = metric.get("unit")
            if unit in {"percent", "%"}:
                suffix = "%"
            elif unit in {"count", None, ""}:
                suffix = ""
            else:
                suffix = f" {unit}"
            values.append(f"{label} {_number(value)}{suffix}")
    lines.append(f"{indent}Performance: " + "  |  ".join(values))
    lines.append(f"{indent}(a verification run over this period, not a performance evaluation)")
    return lines


def data_relation_line(
    local: Mapping[str, Any], server: Mapping[str, Any], *, indent: str = ""
) -> str:
    """Say whether the local and server data fingerprints differing matters.

    Each side prepares and refreshes its own copy, so the two fingerprints
    usually differ once either has new bars; the backtest read only the local
    one. Different file sets are another matter: the two sides did not
    prepare the same inputs.
    """

    def files(inputs: Mapping[str, Any]) -> dict[str, Any]:
        value = inputs.get("files")
        return value if isinstance(value, dict) else {}

    local_files, server_files = files(local), files(server)
    names = local_files.keys() | server_files.keys()
    one_sided = len(local_files.keys() ^ server_files.keys())
    differing = sum(
        local_files[name] != server_files[name] for name in local_files.keys() & server_files.keys()
    )
    if one_sided:
        return (
            f"{indent}Check: {one_sided} of {len(names)} files exist on only one side; "
            "local and server did not prepare the same inputs"
        )
    if differing:
        return (
            f"{indent}Normal: {differing} of {len(names)} files differ; each side refreshes "
            "its own copy, and the backtest read only the local data"
        )
    return f"{indent}Same files and contents on both sides"


def full_performance_lines(summary: Mapping[str, Any], *, indent: str = "  ") -> list[str]:
    """Expose the unabridged saved projection in verbose CLI output."""
    lines: list[str] = []
    for report in summary.get("reports", []):
        lines.append(f"{indent}report {report['definition_id']} v{report['definition_version']}")
        for name, metric in sorted(report["metrics"].items()):
            unit = f" {metric['unit']}" if metric.get("unit") else ""
            if metric.get("state") == "present":
                lines.append(f"{indent}  {name}: {metric['value']}{unit}")
            else:
                lines.append(f"{indent}  {name}: {metric['state']} ({metric.get('reason')})")
    return lines

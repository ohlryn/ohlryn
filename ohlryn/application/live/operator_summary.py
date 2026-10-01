"""Small, human-readable projection of a stored candidate run summary."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

_KEY_METRICS = (
    ("CAGR", "growth-profile", "cagr"),
    ("MDD", "generic-summary", "mtm_mdd"),
    ("Trades", "generic-summary", "trade_count"),
)


def compact_performance_lines(summary: Mapping[str, Any] | None, *, indent: str = "") -> list[str]:
    """Read only report values already stored by the backtest."""
    if summary is None or not isinstance(summary.get("reports"), list):
        return [f"{indent}Performance: unavailable (no saved run summary)"]
    period = summary.get("period")
    lines: list[str] = []
    if (
        isinstance(period, dict)
        and isinstance(period.get("start"), str)
        and isinstance(period.get("end"), str)
    ):
        lines.append(f"{indent}Period: {period['start']} to {period['end']}")
    reports = {
        report.get("definition_id"): report.get("metrics", {})
        for report in summary["reports"]
        if isinstance(report, dict)
    }
    values = []
    for label, definition, name in _KEY_METRICS:
        metric = reports.get(definition, {}).get(name)
        if not isinstance(metric, dict):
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
            values.append(f"{label} {value}{suffix}")
    lines.append(f"{indent}Performance: " + "  |  ".join(values))
    return lines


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

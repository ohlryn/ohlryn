"""Small, human-readable projection of stored candidate evidence.

Every number an operator reads in ``build-candidate`` and ``deploy`` output is
written by the functions here, so a count, a percentage, a digest or a moment
reads the same way wherever it appears.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

_KEY_METRICS = (
    ("Return", "generic-summary", "roi"),
    ("CAGR", "growth-profile", "cagr"),
    ("MDD", "generic-summary", "mtm_mdd"),
    ("Trades", "generic-summary", "trade_count"),
)

#: A return at or above this many percent reads as the ending equity multiple.
#: Seven digits of percentage are not read at a glance; "20,742x" is.
MULTIPLE_FROM_PERCENT = 1_000.0

MULTIPLE_NOTE = "Return Nx: ending equity is N times the starting equity (at 1,000% or more)"


NO_BACKTEST_LINE = "Verification backtest: none; this candidate was sealed without one"
NO_BACKTEST_CELL = "(none; sealed without a backtest)"


def count(value: int) -> str:
    """A whole number with thousands separated."""

    return f"{value:,}"


def percent(value: float) -> str:
    """Two decimals and thousands separated."""

    return f"{value:,.2f}%"


def total_return(value: float) -> str:
    """A period return in percent, or as a multiple of equity once it is huge."""

    if value < MULTIPLE_FROM_PERCENT:
        return percent(value)
    multiple = 1 + value / 100
    return f"{multiple:,.1f}x" if multiple < 100 else f"{multiple:,.0f}x"


def short_digest(digest: str | None, *, verbose: bool = False) -> str | None:
    """Twelve characters to read by; the whole digest with --verbose."""

    return digest if verbose or digest is None else digest[:12]


def moment(text: str) -> str:
    """An ISO timestamp to the minute, in UTC and saying so."""

    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if parsed.tzinfo is None:
        return parsed.strftime("%Y-%m-%d %H:%M")
    return parsed.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def period_bounds(summary: Mapping[str, Any] | None) -> tuple[datetime, datetime] | None:
    period = summary.get("period") if summary else None
    if not (
        isinstance(period, dict)
        and isinstance(period.get("start"), str)
        and isinstance(period.get("end"), str)
    ):
        return None
    try:
        return datetime.fromisoformat(period["start"]), datetime.fromisoformat(period["end"])
    except ValueError:
        return None


def _days(start: datetime, end: datetime) -> int:
    return round((end - start).total_seconds() / 86400)


def _metric(summary: Mapping[str, Any], definition: str, name: str) -> object:
    for report in summary.get("reports", []):
        if isinstance(report, dict) and report.get("definition_id") == definition:
            metrics = report.get("metrics")
            return metrics.get(name) if isinstance(metrics, dict) else None
    return None


def _cells(summary: Mapping[str, Any] | str | None) -> tuple[list[str], list[str]]:
    """One row of the table, and why any metric in it is missing."""

    if isinstance(summary, str):
        return [summary, "", "", "", "", ""], []
    if summary is None or not isinstance(summary.get("reports"), list):
        return ["(no saved run summary)", "", "", "", "", ""], []
    bounds = period_bounds(summary)
    if bounds is None:
        row = ["n/a", "n/a"]
    else:
        start, end = bounds
        row = [f"{start:%Y-%m-%d} -> {end:%Y-%m-%d}", count(_days(start, end))]
    reasons: list[str] = []
    for label, definition, name in (_KEY_METRICS[3], *_KEY_METRICS[:3]):
        metric = _metric(summary, definition, name)
        if not isinstance(metric, dict):
            row.append("n/a")  # Older runs did not store it; nothing to say.
        elif metric.get("state") != "present" or not isinstance(metric.get("value"), int | float):
            row.append("n/a")
            if metric.get("reason"):
                reasons.append(f"{label} n/a: {metric['reason']}")
        elif name == "trade_count":
            row.append(count(int(metric["value"])))
        elif name == "roi":
            row.append(total_return(float(metric["value"])))
        else:
            row.append(percent(float(metric["value"])))
    return row, reasons


_HEADER = ("Period", "Days", "Trades", "Return", "CAGR", "MDD")


def performance_table(
    rows: Sequence[tuple[str | None, Mapping[str, Any] | str | None]], *, indent: str = "  "
) -> list[str]:
    """Saved runs side by side: period, days, trades, return, CAGR and MDD.

    Each row is ``(label, summary)``, with words in place of a summary that does
    not exist; a single unlabelled row drops the label column. Only values the
    backtest stored are read -- they say what each run produced over its own
    period, not what the strategy will earn.
    """

    labelled = any(label is not None for label, _summary in rows)
    table = [(["Candidate"] if labelled else []) + list(_HEADER)]
    notes: list[str] = []
    for label, summary in rows:
        cells, reasons = _cells(summary)
        table.append(([label or ""] if labelled else []) + cells)
        notes.extend(f"{label}: {reason}" if label else reason for reason in reasons)
    left = 2 if labelled else 1  # Label and period read left to right.
    widths = [max(len(row[column]) for row in table) for column in range(len(table[0]))]
    lines = []
    for row in table:
        cells = [
            cell.ljust(width) if column < left else cell.rjust(width)
            for column, (cell, width) in enumerate(zip(row, widths, strict=True))
        ]
        lines.append(indent + "  ".join(cells).rstrip())
    if any(cell.endswith("x") for row in table[1:] for cell in row[-3:-2]):
        notes.append(MULTIPLE_NOTE)
    return lines + [indent + note for note in notes]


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
            f"{indent}Check: {count(one_sided)} of {count(len(names))} files exist on only one "
            "side; local and server did not prepare the same inputs"
        )
    if differing:
        return (
            f"{indent}Normal: {count(differing)} of {count(len(names))} files differ; each side "
            "refreshes its own copy, and the backtest read only the local data"
        )
    return f"{indent}Same files and contents on both sides"


def server_data_sentence(server_data: Mapping[str, Any]) -> str:
    files = server_data["files"]
    downloaded, sent = len(server_data["downloaded"]), len(server_data["sent"])
    excluded = sum(status == "excluded" for status in files.values())
    window_only = sum(status == "backtest-window" for status in files.values())
    noun = "file" if len(files) == 1 else "files"
    parts = [f"server market data checked: {count(len(files))} {noun}"]
    if not downloaded and not sent:
        parts.append("nothing added")
    if downloaded:
        parts.append(f"{count(downloaded)} completed by server download")
    if sent:
        parts.append(f"{count(sent)} sent from local")
    if window_only:
        parts.append(f"{count(window_only)} known to cover only what the build read locally")
    if excluded:
        parts.append(f"{count(excluded)} excluded")
    return "; ".join(parts)


def data_needs_a_look(local: Mapping[str, Any], server: Mapping[str, Any]) -> bool:
    """Whether the two sides prepared different file sets -- the one case to show."""

    return data_relation_line(local, server).startswith("Check:")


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

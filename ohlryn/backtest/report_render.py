"""Text renderings of a finished run.

A renderer answers "how did it do" in one shape. The shape is a presentation
decision and not a domain one, so it lives apart from the definitions that
compute the numbers: swapping how a run reads must never be able to change what
it measured.

Each renderer takes the canonical report model and the metric sets the caller
asked for by name, and yields lines. Yielding rather than printing is what lets
the same renderer serve a terminal, a test, and a file without knowing which.
Registering one under a name in `RENDERERS` is the whole extension point.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from ohlryn.backtest.report_model import CanonicalReportModel

# The definitions registry reaches for numeric kernels, and this module is
# imported to build the CLI parser. Keeping that import inside the calls is what
# lets `ohlryn --help` answer without loading a backtest's worth of machinery.

__all__ = [
    "RENDERERS",
    "DEFAULT_RENDERER",
    "SUMMARY_REPORTS",
    "ReportRenderer",
    "renderer_names",
    "render",
    "plain_value",
]

# What the summary is drawn from. Between them these cover the question a
# backtest is run to ask: what it returned, how it traded, how it grew and how
# far it fell.
SUMMARY_REPORTS: tuple[str, ...] = (
    "generic-summary",
    "trade-quality",
    "growth-profile",
    "drawdown-profile",
)

DEFAULT_RENDERER = "vector"


class ReportRenderer(Protocol):
    """Draws a finished run, given the sets the caller named."""

    def __call__(self, model: CanonicalReportModel, requested: Sequence[str]) -> Iterator[str]: ...


def renderer_names() -> tuple[str, ...]:
    return tuple(sorted(RENDERERS))


def render(name: str, model: CanonicalReportModel, requested: Sequence[str]) -> Iterator[str]:
    """Draw the run with the named renderer."""

    if name not in RENDERERS:
        raise KeyError(f"unknown renderer {name!r}; known: {', '.join(renderer_names())}")
    return RENDERERS[name](model, requested)


# --- vector -----------------------------------------------------------------
# The layout vector-backtester prints, because that is the one its readers
# already know how to scan. On the left is what the strategy earned, on the
# right what it risked, and the year-by-month grid below is where a bad month is
# found by looking rather than by reading down a list.

_SUMMARY_LEFT: tuple[tuple[str, str], ...] = (
    ("ROI", "roi"),
    ("CAGR", "cagr"),
    ("Win Rate", "win_rate"),
    ("Market In Time", "market_in_time"),
)
_SUMMARY_RIGHT: tuple[tuple[str, str], ...] = (
    ("MDD", "mtm_mdd"),
    ("Trade MDD", "realized_mdd"),
    ("Calmar", "calmar"),
    ("Underwater", "max_underwater_days"),
    ("Trades", "trade_count"),
)
# Percent-suffixed in vector's renderer; the rest carry their own suffix or none.
_PERCENT_METRICS = frozenset(
    {"roi", "cagr", "win_rate", "market_in_time", "mtm_mdd", "realized_mdd"}
)
_LABEL_WIDTH = 14
_VALUE_WIDTH = 12
_COLUMN_WIDTH = 28
_TABLE_WIDTH = 125


def render_vector(model: CanonicalReportModel, requested: Sequence[str]) -> Iterator[str]:
    """The summary, then any set the caller named in full beneath it.

    The summary is the answer; the registered sets carry dozens of numbers each,
    and printing all of them is how the few that matter get lost.
    """

    from ohlryn.backtest.report_definitions import REPORT_DEFINITIONS

    pool: dict[str, object] = {}
    for definition_id in SUMMARY_REPORTS:
        for name, metric in REPORT_DEFINITIONS.build(definition_id, model).metrics.items():
            pool.setdefault(name, metric)

    yield from _summary(pool, model)
    yield from _named_sets(model, requested)


def _summary(pool: dict[str, object], model: CanonicalReportModel) -> Iterator[str]:
    """Draws nothing at all when none of these metrics were measurable.

    What the run paid is reported with the summary rather than on its own: a
    cost with no result beside it is a number without the question it answers.
    """

    values: dict[str, float | int] = {}
    for name, metric in pool.items():
        value = _scalar(metric)
        if value is not None:
            values[name] = value
    calmar = _calmar(values)
    if calmar is not None:
        values["calmar"] = calmar

    left = [line for label, name in _SUMMARY_LEFT if (line := _cell_line(label, name, values))]
    right = [line for label, name in _SUMMARY_RIGHT if (line := _cell_line(label, name, values))]
    monthly = _period_rows(pool.get("monthly_returns"))
    if not left and not right and not monthly:
        return

    yield ""
    period = _period(pool)
    if period is not None:
        yield f"Time Range: {period[0]} ~ {period[1]}"
    for index in range(max(len(left), len(right))):
        cell = left[index] if index < len(left) else ""
        pair = right[index] if index < len(right) else ""
        yield f"{cell.ljust(_COLUMN_WIDTH) if cell else ' ' * _COLUMN_WIDTH} │ {pair}".rstrip()

    costs = _cost_line(model)
    if costs is not None:
        yield f"  {costs}"

    if monthly:
        yield from _returns_grid(monthly, _period_rows(pool.get("yearly_returns")) or {})


def _period(pool: dict[str, object]) -> tuple[str, str] | None:
    start, end = pool.get("period_start"), pool.get("period_end")
    if start is None or end is None:
        return None
    if str(start.state) != "present" or str(end.state) != "present":  # type: ignore[attr-defined]
        return None
    return str(start.value), str(end.value)  # type: ignore[attr-defined]


def _scalar(metric: object) -> float | int | None:
    """A metric's number, or None when there is nothing to draw."""

    if str(metric.state) != "present":  # type: ignore[attr-defined]
        return None
    value = metric.value  # type: ignore[attr-defined]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _calmar(values: dict[str, float | int]) -> float | None:
    """CAGR carried per unit of realized drawdown, as vector derives it."""

    cagr, drawdown = values.get("cagr"), values.get("realized_mdd")
    if cagr is None or not drawdown:
        return None
    return round(cagr / abs(drawdown), 2)


def _cell_line(label: str, name: str, values: dict[str, float | int]) -> str:
    """One `label   value` cell, or empty when the run has nothing to say.

    A zero here is vector's signal that the metric never applied to this run --
    no trades scored, nothing underwater -- and it draws nothing rather than a
    zero that reads like a measurement. Win rate is exempt: a strategy that won
    nothing has a real zero.
    """

    value = values.get(name)
    if value is None or (value == 0 and name != "win_rate"):
        return ""
    return f"  {label:<{_LABEL_WIDTH}}{_suffixed(name, value).rjust(_VALUE_WIDTH)}"


def _suffixed(name: str, value: float | int) -> str:
    if name == "max_underwater_days":
        return f"{value:.0f}d"
    if name in _PERCENT_METRICS:
        return f"{number(value)}%"
    return number(value)


def _cost_line(model: CanonicalReportModel) -> str | None:
    """What the run paid to trade, split the way the cost records are kept."""

    totals: dict[str, float] = {}
    for record in getattr(model, "costs", ()) or ():
        component = str(getattr(record, "component", ""))
        totals[component] = totals.get(component, 0.0) + float(record.amount)
    charged = {name: total for name, total in totals.items() if total}
    if not charged:
        return None
    parts = [f"{name.title()}: {-total:+.1f}" for name, total in sorted(charged.items())]
    parts.append(f"P&L Impact: {-sum(charged.values()):+.1f}")
    return " │ ".join(parts)


def _returns_grid(monthly: dict[str, float], yearly: dict[str, float]) -> Iterator[str]:
    """The year-by-month grid, in vector-backtester's fixed-width layout."""

    years: dict[str, dict[str, float]] = {}
    for period, value in monthly.items():
        year, _, month = period.partition("-")
        years.setdefault(year, {})[month] = value

    yield ""
    yield "월간 수익률"
    yield "-" * _TABLE_WIDTH
    header = "      |" + "  총합  |"
    for number_ in range(1, 13):
        header += f"  {number_:02d}월  |"
    yield header
    yield "-" * _TABLE_WIDTH
    for year in sorted(years):
        row = f"{year}년|" + _grid_cell(yearly.get(year))
        for number_ in range(1, 13):
            row += _grid_cell(years[year].get(f"{number_:02d}"))
        yield row
        yield "-" * _TABLE_WIDTH


def _grid_cell(value: float | None) -> str:
    """One fixed-width cell, blank when the period has no observation."""

    if value is None:
        return " " * 8 + "|"
    text = f"{number(value)}%"
    padding = max(8 - len(text), 0)
    left = padding // 2
    return " " * left + text + " " * (padding - left) + "|"


# --- plain ------------------------------------------------------------------


def render_plain(model: CanonicalReportModel, requested: Sequence[str]) -> Iterator[str]:
    """Every metric of every named set, one per line.

    Nothing is derived, ranked or left out here, which is what makes it the
    renderer to reach for when the question is what a set actually measures.
    """

    yield from _named_sets(model, requested or SUMMARY_REPORTS)


def _named_sets(model: CanonicalReportModel, requested: Sequence[str]) -> Iterator[str]:
    from ohlryn.backtest.report_definitions import REPORT_DEFINITIONS

    for definition_id in requested:
        report = REPORT_DEFINITIONS.build(definition_id, model)
        yield ""
        yield f"{report.definition_id} ({report.source.reporting_currency})"
        yield from _metric_lines(report.metrics)


def _metric_lines(metrics: Mapping[str, object]) -> Iterator[str]:
    scalars = {name: metric for name, metric in metrics.items() if _structured(metric) is None}
    if scalars:
        width = max(len(name) for name in scalars)
        for name, metric in scalars.items():
            yield f"  {name.ljust(width)}  {_metric_text(metric)}"

    for name, metric in metrics.items():
        structured = _structured(metric)
        if structured is None:
            continue
        yield ""
        yield f"  {name}"
        yield from _table(structured)


def _metric_text(metric: object) -> str:
    """Render one metric, keeping the availability rather than flattening it.

    An unavailable metric printed as a number -- or as a blank -- reads as a
    measurement the run supports. It does not, and the reason says which kind of
    absence it is.
    """

    state = str(metric.state)  # type: ignore[attr-defined]
    if state != "present":
        reason = getattr(metric, "reason", None)
        return f"{state}" + (f" ({reason})" if reason else "")
    value = plain_value(metric.value)  # type: ignore[attr-defined]
    unit = getattr(metric, "unit", None)
    if isinstance(value, (dict, list)):
        return f"{len(value)} entries"
    # `count` and `utc_timestamp` are legible from the value; `amount` is in the
    # reporting currency the header already names.
    silent = {"count", "utc_timestamp", "amount"}
    return number(value) + (f" {unit}" if unit and unit not in silent else "")


def _structured(metric: object) -> object | None:
    """A metric's value when it needs more than one line, else None."""

    if str(metric.state) != "present":  # type: ignore[attr-defined]
        return None
    value = metric.value  # type: ignore[attr-defined]
    if isinstance(value, Mapping):
        return value
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return value
    return None


def _period_rows(metric: object | None) -> dict[str, float] | None:
    """A period series read as `{period: value}`, or None if it is not one."""

    if metric is None or str(metric.state) != "present":  # type: ignore[attr-defined]
        return None
    value = metric.value  # type: ignore[attr-defined]
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return None
    rows: dict[str, float] = {}
    for item in value:
        if not isinstance(item, Mapping) or "period" not in item:
            return None
        rest = [item[key] for key in item if key != "period"]
        if len(rest) != 1 or not isinstance(rest[0], (int, float)):
            return None
        rows[str(item["period"])] = float(rest[0])
    return rows


def _table(value: object) -> Iterator[str]:
    """A grouped mapping as a table, a period series as one row each."""

    if isinstance(value, Mapping):
        columns: list[str] = []
        for entry in value.values():
            if isinstance(entry, Mapping):
                columns += [key for key in entry if key not in columns]
        if not columns:
            for key, entry in value.items():
                yield f"    {key}  {number(entry)}"
            return
        key_width = max(len(str(key)) for key in value)
        widths = {
            column: max(
                len(column),
                *(
                    len(number(entry.get(column) if isinstance(entry, Mapping) else None))
                    for entry in value.values()
                ),
            )
            for column in columns
        }
        head = "".join(f"  {column:>{widths[column]}}" for column in columns)
        yield "    " + " " * key_width + head
        for key, entry in value.items():
            row = "    " + str(key).ljust(key_width)
            for column in columns:
                cell = entry.get(column) if isinstance(entry, Mapping) else None
                row += "  " + number(cell).rjust(widths[column])
            yield row
        return

    assert isinstance(value, Sequence)
    for item in value:
        if isinstance(item, Mapping) and "period" in item:
            rest = {key: item[key] for key in item if key != "period"}
            body = ", ".join(f"{key} {number(rest[key])}" for key in sorted(rest))
            yield f"    {item['period']}  {body}"
        else:
            yield f"    {number(item)}"


# --- shared -----------------------------------------------------------------


def number(value: object) -> str:
    """Round for the width of a terminal column.

    Canonical values carry ten decimal places and this drops most of them, which
    is the split the reporting contract draws: the value stays exact in the
    artifact and in `ohlryn report`, and rounding belongs to whoever displays it.
    """

    if value is None:
        return "-"
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, int):
        return str(value)
    return str(round(value, 2))


def plain_value(value: object) -> object:
    """Detach a metric value onto plain JSON containers.

    A metric value is a scalar or a structured one -- an ordered series of period
    observations, or a mapping keyed by instrument or strategy -- and the
    structured ones arrive as immutable views a serializer cannot write.
    """

    if isinstance(value, Mapping):
        return {str(key): plain_value(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return [plain_value(item) for item in value]
    return value


RENDERERS: Mapping[str, ReportRenderer] = {
    "vector": render_vector,
    "plain": render_plain,
}

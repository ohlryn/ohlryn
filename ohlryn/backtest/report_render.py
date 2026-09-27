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

import re
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Protocol

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)

if TYPE_CHECKING:
    from ohlryn.backtest.reporting import CanonicalReportModel, EquityColumns

# The definitions registry reaches for numeric kernels, and this module is
# imported to build the CLI parser. Keeping that import inside the calls is what
# lets `ohlryn --help` answer without loading a backtest's worth of machinery.

__all__ = [
    "RENDERERS",
    "DEFAULT_RENDERER",
    "SUMMARY_REPORTS",
    "ReportRenderer",
    "disable_colors",
    "renderer_names",
    "render",
    "render_statistical_validation",
    "render_summary_grid",
    "render_yearly_report_table",
    "plain_value",
]

RESET = "\033[0m"
BOLD = "\033[1m"
GREEN = "\033[32m"
LIGHT_GREEN = "\033[92m"
RED = "\033[31m"
LIGHT_RED = "\033[91m"
YELLOW = "\033[33m"
ORANGE = "\033[38;5;208m"
BLUE = "\033[34m"
CYAN = "\033[36m"
HEADER = BOLD + BLUE

# What the summary is drawn from. Between them these cover the question a
# backtest is run to ask: what it returned, how it traded, how it grew and how
# far it fell.
SUMMARY_REPORTS: tuple[str, ...] = (
    "generic-summary",
    "trade-quality",
    "growth-profile",
    "drawdown-profile",
)

DEFAULT_RENDERER = "summary-grid"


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


# --- summary grid ------------------------------------------------------------
# On the left is what the strategy earned, on the right what it risked, and the
# year-by-month grid below is where a bad month is found by looking rather than
# by reading down a list.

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
# Percent-suffixed in the summary grid; the rest carry their own suffix or none.
_PERCENT_METRICS = frozenset(
    {"roi", "cagr", "win_rate", "market_in_time", "mtm_mdd", "realized_mdd"}
)
_LABEL_WIDTH = 14
_VALUE_WIDTH = 12
_COLUMN_WIDTH = 28
_GRID_LABEL_WIDTH = 6
_GRID_CELL_WIDTH = 8
_GRID_PERIODS = 13
_TABLE_WIDTH = (_GRID_LABEL_WIDTH + 1) + _GRID_PERIODS * (_GRID_CELL_WIDTH + 1)


def render_summary_grid(model: CanonicalReportModel, requested: Sequence[str]) -> Iterator[str]:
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


def disable_colors() -> None:
    """Disable ANSI decoration for renderers used in plain terminal output."""

    global RESET, BOLD, GREEN, LIGHT_GREEN, RED, LIGHT_RED, YELLOW, ORANGE, BLUE, CYAN, HEADER
    (
        RESET,
        BOLD,
        GREEN,
        LIGHT_GREEN,
        RED,
        LIGHT_RED,
        YELLOW,
        ORANGE,
        BLUE,
        CYAN,
        HEADER,
    ) = ("",) * 11


def render_statistical_validation(model: CanonicalReportModel) -> Iterator[str]:
    """Draw significance checks and an optional model-supplied benchmark."""

    from ohlryn.backtest.report_definitions import REPORT_DEFINITIONS
    from ohlryn.validation import binomial_test_p_value

    total = len(model.trades)
    columns = model.equity_columns()
    wins = 0
    for trade in model.trades:
        if trade.opened_at is None or trade.gross_pnl is None or not len(columns):
            continue
        entry_equity = float(columns.equity[_mark_at_or_before(columns, trade.opened_at)])
        if entry_equity == 0:
            continue
        displayed_return = round(float(trade.gross_pnl) / entry_equity * 100, 2)
        wins += displayed_return > 0

    yield ""
    yield f"{HEADER}통계적 검증{RESET}"
    if total:
        raw_p_value = binomial_test_p_value(wins, total, 0.5)
        p_value = round(raw_p_value, 6)
        significant = raw_p_value < 0.05
        label = f"{GREEN}유의{RESET}" if significant else f"{RED}비유의{RESET}"
        hint = "승률이 우연이 아님" if significant else "거래 수 부족 또는 엣지 미약"
        yield (
            f"  Win Rate 검정: {wins / total:.1%} vs H₀=50%  p={p_value:.4f}  [{label}] — {hint}"
        )
    else:
        yield f"  Win Rate 검정: {YELLOW}거래 없음{RESET}"

    interval = REPORT_DEFINITIONS.build("statistical-validation", model).metrics["cagr_ci"]
    ci = interval.value if str(interval.state) == "present" else None
    if isinstance(ci, Mapping) and (ci["point_estimate"] != 0.0 or ci["ci_lower"] != 0.0):
        lower = float(ci["ci_lower"])
        color = GREEN if lower > 0 else (YELLOW if lower > -10 else RED)
        hint = "순서 무관 양의 수익" if lower > 0 else "운 좋은 순서에 의존 가능성"
        yield (
            f"  CAGR 95% CI:   [{color}{lower:.1f}%{RESET}"
            f" ~ {color}{float(ci['ci_upper']):.1f}%{RESET}]"
            f"  점추정: {float(ci['point_estimate']):.1f}% — {hint}"
        )
    else:
        yield f"  CAGR 95% CI:   {YELLOW}거래 없음{RESET}"

    if model.benchmark is not None:
        summary = REPORT_DEFINITIONS.build("generic-summary", model).metrics
        roi_value = _scalar(summary["roi"])
        if roi_value is None:
            raise ValueError("canonical benchmark comparison requires ROI")
        roi = float(roi_value)
        benchmark = float(model.benchmark.return_percent)
        alpha = roi - benchmark
        alpha_color = GREEN if alpha > 0 else RED
        benchmark_color = GREEN if benchmark > 0 else RED
        hint = "시장 대비 초과 수익" if alpha > 0 else "시장 대비 열등"
        yield (
            f"  {model.benchmark.label}:    {benchmark_color}{benchmark:.1f}%{RESET}"
            f"  Alpha: {alpha_color}{alpha:+.1f}%{RESET} — {hint}"
        )


def render_yearly_report_table(model: CanonicalReportModel) -> Iterator[str]:
    """Draw the annual return, drawdown, and trade-attribution table."""

    rows = _yearly_rows(model)
    if not rows:
        yield "No yearly data available."
        return

    headers = (
        "Year",
        "Annual(%)",
        "Long(%)",
        "Short(%)",
        "MDD(%)",
        "L.MDD(%)",
        "T.MDD(%)",
        "Trades",
        "Win(%)",
        "L.Trades",
        "L.Win(%)",
        "S.Trades",
        "S.Win(%)",
    )
    keys = (
        "year",
        "annual_return",
        "long_return",
        "short_return",
        "mdd",
        "lowest_mdd",
        "trade_mdd",
        "total_trades",
        "win_rate",
        "long_trades",
        "long_win_rate",
        "short_trades",
        "short_win_rate",
    )
    widths = [max(len(header), 6) for header in headers]
    colored_rows: list[list[str]] = []
    for year, data in sorted(rows.items()):
        row = [year] + [_color_yearly_value(key, data[key]) for key in keys[1:]]
        colored_rows.append(row)
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], _display_length(cell))

    separator = "+" + "+".join("-" * (width + 1) for width in widths) + "+"
    yield ""
    yield f"{HEADER}연간 수익률{RESET}"
    yield separator
    yield (
        "|"
        + "|".join(
            f"{HEADER}{header:^{widths[index] + 1}}{RESET}" for index, header in enumerate(headers)
        )
        + "|"
    )
    yield separator
    for row in colored_rows:
        yield (
            "|"
            + "|".join(
                _pad_colored(cell, widths[index] + 1, "center" if index == 0 else "right")
                for index, cell in enumerate(row)
            )
            + "|"
        )
    yield separator


def _yearly_rows(model: CanonicalReportModel) -> dict[str, dict[str, float | int]]:
    from ohlryn.backtest.report_definitions import REPORT_DEFINITIONS

    growth = REPORT_DEFINITIONS.build("growth-profile", model).metrics["yearly_returns"]
    yearly_returns = _period_rows(growth) or {}
    rows = {period: _empty_yearly_row(round(value, 2)) for period, value in yearly_returns.items()}

    drawdowns = REPORT_DEFINITIONS.build("annual-drawdown-profile", model).metrics
    intrabar_fallback: dict[str, float] | None = None
    for metric_name, row_name in (
        ("annual_mtm_drawdown", "mdd"),
        ("annual_intrabar_drawdown", "lowest_mdd"),
        ("annual_realized_drawdown", "trade_mdd"),
    ):
        metric = drawdowns[metric_name]
        if str(metric.state) != "present":
            continue
        values = metric.value
        if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
            raise ValueError("canonical annual drawdown is not a period series")
        for item in values:
            if not isinstance(item, Mapping):
                raise ValueError("canonical annual drawdown row is not a mapping")
            year = str(item["period"])
            value = item["drawdown"]
            if value is None:
                if row_name == "lowest_mdd":
                    if intrabar_fallback is None:
                        intrabar_fallback = _unmeasurable_intrabar_drawdowns(model)
                    value = intrabar_fallback.get(year, float("nan"))
                else:
                    value = float("nan")
            rows.setdefault(year, _empty_yearly_row())[row_name] = round(float(value), 2)

    annual = REPORT_DEFINITIONS.build("gross-annual-attribution", model).metrics["annual_stats"]
    if str(annual.state) == "present":
        annual_value = annual.value
        if not isinstance(annual_value, Mapping):
            raise ValueError("canonical annual attribution is not grouped")
        for year, stats in annual_value.items():
            if not isinstance(stats, Mapping):
                raise ValueError("canonical annual attribution row is not a mapping")
            row = rows.setdefault(str(year), _empty_yearly_row())
            row.update(
                total_trades=int(stats["trade_count"]),
                long_trades=int(stats["long_trade_count"]),
                short_trades=int(stats["short_trade_count"]),
                win_rate=round(float(stats["win_rate"]), 2),
                long_win_rate=(
                    0.0
                    if stats["long_win_rate"] is None
                    else round(float(stats["long_win_rate"]), 2)
                ),
                short_win_rate=(
                    0.0
                    if stats["short_win_rate"] is None
                    else round(float(stats["short_win_rate"]), 2)
                ),
            )

    for year, returns in _annual_order_returns(model).items():
        rows.setdefault(year, _empty_yearly_row()).update(
            {name: round(value, 2) for name, value in returns.items()}
        )
    return rows


def _empty_yearly_row(annual_return: float = 0.0) -> dict[str, float | int]:
    return {
        "annual_return": annual_return,
        "long_return": 0.0,
        "short_return": 0.0,
        "mdd": 0.0,
        "lowest_mdd": 0.0,
        "trade_mdd": 0.0,
        "total_trades": 0,
        "win_rate": 0.0,
        "long_trades": 0,
        "short_trades": 0,
        "long_win_rate": 0.0,
        "short_win_rate": 0.0,
    }


def _annual_order_returns(model: CanonicalReportModel) -> dict[str, dict[str, float]]:
    trades = {trade.trade_id: trade for trade in model.trades}
    columns = model.equity_columns()
    entry_equity: dict[str, float] = {}
    result: dict[str, dict[str, float]] = {}
    for order in model.orders:
        if order.effect not in {"reduce", "close"}:
            continue
        trade = trades.get(order.trade_id or "")
        if (
            trade is None
            or trade.opened_at is None
            or trade.side not in {"long", "short"}
            or trade.entry_execution_price is None
            or order.requested_price is None
            or order.quantity is None
        ):
            raise ValueError("canonical order attribution is missing a required field")
        if trade.trade_id not in entry_equity:
            index = _mark_at_or_before(columns, trade.opened_at)
            entry_equity[trade.trade_id] = float(columns.equity[index])
        side = 1 if trade.side == "long" else -1
        pnl = (
            (float(order.requested_price) - float(trade.entry_execution_price))
            * float(order.quantity)
            * side
        )
        year = str(order.timestamp.year)
        totals = result.setdefault(year, {"long_return": 0.0, "short_return": 0.0})
        totals[f"{trade.side}_return"] += pnl / entry_equity[trade.trade_id] * 100
    return result


def _mark_at_or_before(columns: EquityColumns, moment: datetime) -> int:
    """The last observation at or before ``moment``, or the first if none is."""

    import numpy as np

    instant = np.datetime64((moment - _EPOCH) // _MICROSECOND, "us")
    return max(0, int(np.searchsorted(columns.timestamps, instant, side="right")) - 1)


def _unmeasurable_intrabar_drawdowns(model: CanonicalReportModel) -> dict[str, float]:
    import numpy as np

    columns = model.equity_columns()
    assert columns.min_equity is not None
    years = columns.timestamps.astype("datetime64[Y]").astype(np.int64) + 1970
    starts = np.flatnonzero(np.r_[True, years[1:] != years[:-1]])
    result: dict[str, float] = {}
    for start, stop in zip(starts, [*starts[1:], len(years)], strict=True):
        # The running peak and each decline from it, per year, in the same
        # float arithmetic a per-observation walk performs.
        peak = np.maximum.accumulate(columns.equity[start:stop])
        mark = columns.min_equity[start:stop]
        with np.errstate(divide="ignore", invalid="ignore"):
            decline = np.where(
                peak == 0,
                np.where(mark == 0, np.nan, np.copysign(np.inf, mark)),
                (mark - peak) / peak,
            )
        declines = decline[~np.isnan(decline)]
        result[str(int(years[start]))] = (
            round(float(declines.min()) * 100, 2) if declines.size else float("nan")
        )
    return result


_ANSI_ESCAPE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


def _display_length(text: str) -> int:
    return len(_ANSI_ESCAPE.sub("", text))


def _pad_colored(text: str, width: int, align: str = "left") -> str:
    padding = width - _display_length(text)
    if padding <= 0:
        return text
    if align == "right":
        return " " * padding + text
    if align == "center":
        left = padding // 2
        return " " * left + text + " " * (padding - left)
    return text + " " * padding


def _color_yearly_value(key: str, value: float | int) -> str:
    if key in {"annual_return", "long_return", "short_return"}:
        if value > 100:
            color = BOLD + LIGHT_GREEN
        elif value > 50:
            color = GREEN
        elif value > 0:
            color = YELLOW
        elif value > -30:
            color = LIGHT_RED
        else:
            color = RED
        return color + f"{value:.1f}%" + RESET
    if key in {"mdd", "trade_mdd", "lowest_mdd"}:
        if value > -10:
            color = GREEN
        elif value > -20:
            color = YELLOW
        elif value > -30:
            color = ORANGE
        else:
            color = RED
        return color + f"{value:.1f}%" + RESET
    if key in {"win_rate", "long_win_rate", "short_win_rate"}:
        if value > 70:
            color = BOLD + LIGHT_GREEN
        elif value > 50:
            color = GREEN
        elif value > 30:
            color = YELLOW
        else:
            color = RED
        return color + f"{value:.1f}%" + RESET
    return CYAN + str(value) + RESET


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
    """CAGR carried per unit of realized drawdown."""

    cagr, drawdown = values.get("cagr"), values.get("realized_mdd")
    if cagr is None or not drawdown:
        return None
    return round(cagr / abs(drawdown), 2)


def _cell_line(label: str, name: str, values: dict[str, float | int]) -> str:
    """One `label   value` cell, or empty when the run has nothing to say.

    A zero here signals that the metric never applied to this run --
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
    """The year-by-month grid in a fixed-width, locale-neutral layout."""

    years: dict[str, dict[str, float]] = {}
    for period, value in monthly.items():
        year, _, month = period.partition("-")
        years.setdefault(year, {})[month] = value

    yield ""
    yield "Monthly Returns"
    yield "-" * _TABLE_WIDTH
    labels = ("Total", *(f"{number_:02d}" for number_ in range(1, 13)))
    header = " " * _GRID_LABEL_WIDTH + "|"
    header += "".join(f"{label:^{_GRID_CELL_WIDTH}}|" for label in labels)
    yield header
    yield "-" * _TABLE_WIDTH
    for year in sorted(years):
        row = f"{year:<{_GRID_LABEL_WIDTH}}|" + _grid_cell(yearly.get(year))
        for number_ in range(1, 13):
            row += _grid_cell(years[year].get(f"{number_:02d}"))
        yield row
        yield "-" * _TABLE_WIDTH


def _grid_cell(value: float | None) -> str:
    """One fixed-width cell, blank when the period has no observation."""

    if value is None:
        return " " * _GRID_CELL_WIDTH + "|"
    text = f"{number(value)}%"
    padding = max(_GRID_CELL_WIDTH - len(text), 0)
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
    "summary-grid": render_summary_grid,
    "plain": render_plain,
}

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

import math
import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Protocol

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)

if TYPE_CHECKING:
    from ohlryn.backtest.report_definitions import NetTradeStats
    from ohlryn.backtest.reporting import CanonicalReportModel, EquityColumns, TradeResult

# The definitions registry reaches for numeric kernels, and this module is
# imported to build the CLI parser. Keeping that import inside the calls is what
# lets `ohlryn --help` answer without loading a backtest's worth of machinery.

__all__ = [
    "RENDERERS",
    "BACKTEST_RENDERER",
    "colors_disabled",
    "DEFAULT_RENDERER",
    "SUMMARY_REPORTS",
    "ReportRenderer",
    "disable_colors",
    "renderer_names",
    "render",
    "render_backtest_report",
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
# What a candle backtest prints when the caller names no renderer: the whole report a
# strategy is judged by. An allocation run keeps `DEFAULT_RENDERER`.
BACKTEST_RENDERER = "backtest-report"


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


_COLOR_NAMES = (
    "RESET",
    "BOLD",
    "GREEN",
    "LIGHT_GREEN",
    "RED",
    "LIGHT_RED",
    "YELLOW",
    "ORANGE",
    "BLUE",
    "CYAN",
    "HEADER",
)


@contextmanager
def colors_disabled() -> Iterator[None]:
    """Draw without ANSI decoration for the duration, then restore what was set."""

    saved = {name: globals()[name] for name in _COLOR_NAMES}
    disable_colors()
    try:
        yield
    finally:
        globals().update(saved)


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

    from ohlryn.backtest.report_definitions import REPORT_DEFINITIONS, _running_capital_returns
    from ohlryn.validation import binomial_test_p_value

    results = [trade.net_pnl for trade in model.trades if trade.net_pnl is not None]
    total = len(results)
    wins = sum(pnl > 0 for pnl in results)

    yield ""
    yield f"{HEADER}Statistical checks{RESET}"
    if total:
        p_value = binomial_test_p_value(wins, total, 0.5)
        if p_value >= 0.05:
            label, hint = f"{YELLOW}not significant{RESET}", "too few trades or a weak edge"
        elif wins * 2 < total:
            label, hint = f"{RED}below 50%{RESET}", "evidence of a lower win rate"
        else:
            label, hint = f"{GREEN}above 50%{RESET}", "evidence of a higher win rate"
        yield (
            f"  Win Rate test: {wins / total:.1%} vs H₀=50%  p={p_value:.4f}  [{label}] — {hint}"
        )
    else:
        yield f"  Win Rate test: {YELLOW}no scored trades{RESET}"

    interval = REPORT_DEFINITIONS.build("statistical-validation", model).metrics["cagr_ci"]
    ci = interval.value if str(interval.state) == "present" else None
    if isinstance(ci, Mapping):
        lower, upper = float(ci["ci_lower"]), float(ci["ci_upper"])
        sample_size = len(_running_capital_returns(model))
        if sample_size < 6:
            count = f"{sample_size} {'trade' if sample_size == 1 else 'trades'}"
            color = YELLOW
            hint = f"only {count}"
            if sample_size > 1 and round(lower, 1) > 0:
                hint = f"above zero, but {hint}"
        elif lower > 0:
            color, hint = GREEN, "bootstrap interval above zero"
        elif upper < 0:
            color, hint = RED, "bootstrap interval below zero"
        else:
            color, hint = YELLOW, "bootstrap interval includes zero"
        yield (
            f"  CAGR 95% CI:   [{color}{lower:.1f}%{RESET}"
            f" ~ {color}{upper:.1f}%{RESET}]"
            f"  point estimate: {float(ci['point_estimate']):.1f}% — {hint}"
        )
    else:
        yield f"  CAGR 95% CI:   {YELLOW}unavailable{RESET}"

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
        hint = "outperformed the benchmark" if alpha > 0 else "underperformed the benchmark"
        if alpha == 0:
            hint = "matched the benchmark"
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
    yield f"{HEADER}Yearly returns{RESET}"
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

    trades_by_year: dict[str, list[TradeResult]] = {}
    for trade in model.trades:
        if trade.closed_at is not None:
            trades_by_year.setdefault(str(trade.closed_at.year), []).append(trade)
    for year, trades in trades_by_year.items():
        row = rows.setdefault(year, _empty_yearly_row())
        row["total_trades"] = len(trades)
        row["win_rate"] = _closed_trade_win_rate(trades)
        for side in ("long", "short"):
            side_trades = [trade for trade in trades if trade.side == side]
            row[f"{side}_trades"] = len(side_trades)
            row[f"{side}_win_rate"] = _closed_trade_win_rate(side_trades)

    for year, returns in _annual_order_returns(model).items():
        rows.setdefault(year, _empty_yearly_row()).update(
            {name: round(value, 2) for name, value in returns.items()}
        )
    return rows


def _closed_trade_win_rate(trades: Sequence[TradeResult]) -> float:
    return sum((trade.net_pnl or 0) > 0 for trade in trades) / len(trades) * 100 if trades else 0.0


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

    from ohlryn.backtest.report_definitions import calmar_ratio

    values: dict[str, float | int] = {}
    for name, metric in pool.items():
        value = _scalar(metric)
        if value is not None:
            values[name] = value
    calmar = calmar_ratio(values.get("cagr"), values.get("mtm_mdd"))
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


def _cell_line(label: str, name: str, values: dict[str, float | int]) -> str:
    value = values.get(name)
    if value is None or (value == 0 and name not in {"win_rate", "calmar"}):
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


_MONTH_LABELS = (
    "Total",
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)


def _returns_grid(monthly: dict[str, float], yearly: dict[str, float]) -> Iterator[str]:
    """The year-by-month grid in a fixed-width, locale-neutral layout."""

    years: dict[str, dict[str, float]] = {}
    for period, value in monthly.items():
        year, _, month = period.partition("-")
        years.setdefault(year, {})[month] = value

    yield ""
    yield "Monthly Returns"
    yield "-" * _TABLE_WIDTH
    header = " " * _GRID_LABEL_WIDTH + "|"
    header += "".join(f"{label:^{_GRID_CELL_WIDTH}}|" for label in _MONTH_LABELS)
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


# --- backtest report ---------------------------------------------------------
# The report a candle strategy is judged by, in one fixed order: the summary with
# its cost line, the statistical checks, the year table, the per-instrument and
# per-strategy tables when there is more than one, and the month grid last.
#
_REPORT_LEFT: tuple[tuple[str, str], ...] = (
    ("ROI", "roi"),
    ("CAGR", "cagr"),
    ("R Multiple", "annualized_r_multiple"),
    ("Win Rate", "win_rate"),
    ("Market In Time", "market_in_time"),
)
_REPORT_RIGHT: tuple[tuple[str, str], ...] = (
    ("MDD", "mtm_mdd"),
    ("Trade MDD", "realized_mdd"),
    ("Calmar", "calmar"),
    ("Underwater", "max_underwater_days"),
    ("Trades", "trade_count"),
)
# (definition, metric) each summary cell reads, and the decimals it is stored with.
_REPORT_SOURCES: dict[str, tuple[str, str, int]] = {
    "roi": ("generic-summary", "roi", 2),
    "mtm_mdd": ("generic-summary", "mtm_mdd", 2),
    "trade_count": ("generic-summary", "trade_count", 0),
    "market_in_time": ("trade-quality", "market_in_time", 2),
    "cagr": ("growth-profile", "cagr", 2),
    "max_underwater_days": ("growth-profile", "max_underwater_days", 1),
    "win_rate": ("trade-quality", "win_rate", 2),
    "realized_mdd": ("drawdown-profile", "realized_mdd", 2),
    "annualized_r_multiple": ("gross-r-multiple", "annualized_r_multiple", 2),
}
_REPORT_PERCENT = frozenset(
    {"roi", "cagr", "win_rate", "market_in_time", "mtm_mdd", "realized_mdd"}
)
_MONTH_TABLE_WIDTH = 125
_MONTH_CELL_WIDTH = 8
_GROUP_TABLE_LIMIT = 30
_GROUP_HEADERS = ("Trades", "Win(%)", "PnL", "PF", "Long PnL", "Short PnL", "L.Trades", "S.Trades")


def render_backtest_report(model: CanonicalReportModel, requested: Sequence[str]) -> Iterator[str]:
    """The full report of a candle backtest, then any set the caller named."""

    from ohlryn.backtest.report_definitions import (
        REPORT_DEFINITIONS,
        net_trade_groups,
        net_trade_stats,
    )

    built: dict[str, Mapping[str, object]] = {}

    def metric(definition_id: str, name: str) -> object:
        if definition_id not in built:
            built[definition_id] = REPORT_DEFINITIONS.build(definition_id, model).metrics
        return built[definition_id][name]

    yield from _report_summary(model, metric)
    yield from render_statistical_validation(model)
    yield from render_yearly_report_table(model)
    totals = net_trade_stats(model.trades)
    yield from _group_table(
        "By pair, after costs",
        "Pair",
        net_trade_groups(model.trades, "instrument_id"),
        totals,
        8,
        _GROUP_TABLE_LIMIT,
    )
    yield from _group_table(
        "By strategy, after costs",
        "Strategy",
        net_trade_groups(model.trades, "strategy_id"),
        totals,
        10,
        None,
    )
    growth = REPORT_DEFINITIONS.build("growth-profile", model).metrics
    yield from _month_table(
        _stored_periods(growth["monthly_returns"]), _stored_periods(growth["yearly_returns"])
    )
    yield from _named_sets(model, requested)


# Reasons a metric gives for a value that is infinite rather than missing: growth too
# large for a double, or R measured against capital that reached zero. The report
# states those as `inf`, as the stored comparison has always done.
_UNBOUNDED_REASONS = frozenset(
    {"growth-exceeds-representable-range", "running-capital-reaches-zero"}
)


def _stored(metric: object, decimals: int) -> float | int | None:
    """A present metric as it is stored for comparison, `inf` when it is unbounded, else None."""

    value = _scalar(metric)
    if value is None:
        if getattr(metric, "reason", None) in _UNBOUNDED_REASONS:
            return math.inf
        return None
    return int(value) if decimals == 0 else round(float(value), decimals)


def _report_summary(model: CanonicalReportModel, metric) -> Iterator[str]:  # type: ignore[no-untyped-def]
    from ohlryn.backtest.report_definitions import calmar_ratio

    values: dict[str, float | int] = {}
    for name, (definition_id, source, decimals) in _REPORT_SOURCES.items():
        value = _stored(metric(definition_id, source), decimals)
        if value is not None:
            values[name] = value
    calmar = calmar_ratio(
        _scalar(metric("growth-profile", "cagr")),
        _scalar(metric("generic-summary", "mtm_mdd")),
    )
    if calmar is not None:
        values["calmar"] = round(calmar, 2)

    columns = model.equity_columns()
    if len(columns):
        first, last = (
            _EPOCH + _MICROSECOND * int(stamp.astype("datetime64[us]").astype("int64"))
            for stamp in (columns.timestamps[0], columns.timestamps[-1])
        )
        yield f"Time Range: {first} ~ {last}"
    left = [line for label, name in _REPORT_LEFT if (line := _report_cell(label, name, values))]
    right = [line for label, name in _REPORT_RIGHT if (line := _report_cell(label, name, values))]
    separator = f" {BLUE}│{RESET} "
    for index in range(max(len(left), len(right))):
        cell = left[index] if index < len(left) else ""
        pair = right[index] if index < len(right) else ""
        padded = _pad_colored(cell, _COLUMN_WIDTH) if cell else " " * _COLUMN_WIDTH
        yield f"{padded}{separator}{pair}"

    costs = (
        ("Commission", _scalar(metric("cost-breakdown", "commission_cost_total"))),
        ("Slippage", _scalar(metric("cost-breakdown", "slippage_cost_total"))),
        ("Funding", _scalar(metric("cost-breakdown", "funding_cost_total"))),
    )
    charged = [(name, amount) for name, amount in costs if amount]
    if charged:
        parts = [f"{name}: {-amount:+.1f}" for name, amount in charged]
        parts.append(f"P&L Impact: {-sum(amount for _, amount in charged):+.1f}")
        yield "  " + " │ ".join(parts)


def _report_cell(label: str, name: str, values: dict[str, float | int]) -> str:
    value = values.get(name)
    if name == "win_rate" and value is None:
        return f"  {label:<{_LABEL_WIDTH}}{'—':>{_VALUE_WIDTH}}"
    if value is None or (value == 0 and name not in {"win_rate", "calmar"}):
        return ""
    value_text = _pad_colored(_report_value(name, value), _VALUE_WIDTH, "right")
    return f"  {label:<{_LABEL_WIDTH}}{value_text}"


def _report_value(name: str, value: float | int) -> str:
    if name in {"roi", "cagr", "win_rate"}:
        color = BOLD + LIGHT_GREEN if value > 100 else (GREEN if value > 0 else RED)
    elif name in {"mtm_mdd", "realized_mdd"}:
        color = GREEN if value > -10 else YELLOW if value > -20 else ORANGE if value > -30 else RED
    elif name == "calmar":
        color = GREEN if value > 1.0 else YELLOW if value > 0.5 else RED
    elif name == "max_underwater_days":
        color = GREEN if value < 180 else YELLOW if value < 365 else RED
    else:
        color = CYAN
    if name in _REPORT_PERCENT:
        return f"{color}{value}%{RESET}"
    if name == "annualized_r_multiple":
        return f"{color}{value}R{RESET}"
    if name == "max_underwater_days":
        return f"{color}{value:.0f}d{RESET}"
    return f"{color}{value}{RESET}"


def _stored_periods(metric: object) -> list[tuple[str, float]]:
    if str(metric.state) != "present":  # type: ignore[attr-defined]
        return []
    return [
        (str(entry["period"]), round(float(entry["return"]), 2))
        for entry in metric.value  # type: ignore[attr-defined]
    ]


def _month_table(
    monthly: list[tuple[str, float]], yearly: list[tuple[str, float]]
) -> Iterator[str]:
    """The year-by-month grid: the year's return first, then each month's."""

    years: dict[str, dict[str, float]] = {}
    for period, value in monthly:
        year, _, month_label = period.partition("-")
        years.setdefault(year, {})[month_label] = value
    yield ""
    yield f"{HEADER}Monthly returns{RESET}"
    yield "-" * _MONTH_TABLE_WIDTH
    header = "      |" + "".join(f"{label:^{_MONTH_CELL_WIDTH}}|" for label in _MONTH_LABELS)
    yield f"{HEADER}{header}{RESET}"
    yield "-" * _MONTH_TABLE_WIDTH
    annual_returns = dict(yearly)
    for year in sorted(years):
        row = f"{year:<6}|"
        annual = annual_returns.get(year)
        cell = _year_cell(annual) if annual is not None else ""
        row += f"{_pad_colored(cell, _MONTH_CELL_WIDTH, 'center')}|"
        for month in range(1, 13):
            value_ = years[year].get(f"{month:02d}")
            if value_ is None:
                row += " " * _MONTH_CELL_WIDTH + "|"
            else:
                row += f"{_pad_colored(_month_cell(value_), _MONTH_CELL_WIDTH, 'center')}|"
        yield row
        yield "-" * _MONTH_TABLE_WIDTH


def _year_cell(value: float) -> str:
    color = (
        BOLD + LIGHT_GREEN
        if value > 100
        else GREEN
        if value > 50
        else YELLOW
        if value > 0
        else LIGHT_RED
        if value > -30
        else RED
    )
    return f"{color}{value}%{RESET}"


def _month_cell(value: float) -> str:
    if value > 25:
        color = BOLD + LIGHT_GREEN
    elif value > 10:
        color = GREEN
    elif value > 0:
        color = YELLOW
    elif value == 0:
        color = BLUE
    elif value > -10:
        color = LIGHT_RED
    else:
        color = RED
    return f"{color}{value}%{RESET}"


def _group_table(
    title: str,
    label: str,
    groups: Mapping[str, NetTradeStats],
    totals: NetTradeStats,
    min_width: int,
    limit: int | None,
) -> Iterator[str]:
    """One row per instrument or strategy and a Total row, when there are at least two groups."""

    if len(groups) < 2:
        return
    if limit is not None and len(groups) > limit:
        yield ""
        yield f"{HEADER}{title}{RESET} ({len(groups)} pairs — individual rows omitted)"
        return

    rows = [[name, *_group_cells(stats)] for name, stats in sorted(groups.items())]
    total = [BOLD + "Total" + RESET, *_group_cells(totals)]
    headers = (label, *_GROUP_HEADERS)
    widths = [max(len(header), min_width) for header in headers]
    for row in (*rows, total):
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], _display_length(cell))
    separator = "+" + "+".join("-" * (width + 1) for width in widths) + "+"

    def line(cells: list[str]) -> str:
        return "|" + "".join(
            f"{_pad_colored(cell, widths[index] + 1, 'left' if index == 0 else 'right')}|"
            for index, cell in enumerate(cells)
        )

    yield ""
    yield f"{HEADER}{title}{RESET}"
    yield separator
    yield "|" + "".join(
        f"{HEADER}{header:^{widths[index] + 1}}{RESET}|" for index, header in enumerate(headers)
    )
    yield separator
    for row in rows:
        yield line(row)
    yield separator
    yield line(total)
    yield separator


def _group_cells(stats: NetTradeStats) -> list[str]:
    trades = stats["trade_count"]
    win_rate, profit_factor = stats["win_rate"], stats["profit_factor"]
    if profit_factor is None:
        factor_text = "no loss" if trades else "—"
    else:
        color = GREEN if profit_factor >= 1.5 else YELLOW if profit_factor >= 1.0 else RED
        factor_text = f"{color}{profit_factor:.2f}{RESET}"
    return [
        CYAN + str(trades) + RESET,
        _group_win_rate(win_rate) if win_rate is not None else "—",
        _pnl_amount(stats["pnl"]),
        factor_text,
        _pnl_amount(stats["long_pnl"]),
        _pnl_amount(stats["short_pnl"]),
        CYAN + str(stats["long_trade_count"]) + RESET,
        CYAN + str(stats["short_trade_count"]) + RESET,
    ]


def _group_win_rate(value: float) -> str:
    color = (
        BOLD + LIGHT_GREEN if value > 70 else GREEN if value > 50 else YELLOW if value > 30 else RED
    )
    return color + f"{value:.1f}%" + RESET


def _pnl_amount(value: float) -> str:
    text = f"{'+' if value >= 0 else ''}{value:,.1f}"
    color = GREEN if value > 0 else RED if value < 0 else YELLOW
    return color + text + RESET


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
    "backtest-report": render_backtest_report,
    "summary-grid": render_summary_grid,
    "plain": render_plain,
}

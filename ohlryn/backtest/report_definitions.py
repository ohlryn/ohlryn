"""Named, versioned metric sets projected from the canonical report model.

Reporting extends along the metric-set axis, not the output-format axis, so
this module is where a new way to report is added: register another
``ReportDefinition``. The serialization envelope, the availability vocabulary,
and every already-registered definition stay untouched.

Two accounting bases coexist on purpose. ``trade-quality`` scores a trade by
``net_pnl``, after the cost ledger has been applied. The ``gross-`` definitions
score it by ``gross_pnl``, before commission and funding. Both are ordinary
reporting choices rather than a house view, so both belong here — but the basis
is part of the definition ID, because picking the wrong one silently reports
different numbers on the same run.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime
from typing import Literal, TypedDict, cast

import numpy as np
import numpy.typing as npt

from ohlryn.backtest.reporting import (
    _EPOCH,
    _MICROSECOND,
    CanonicalReportModel,
    DatasetAvailability,
    DatasetState,
    EquityColumns,
    EquityPoint,
    GenericReport,
    ReportDefinition,
    ReportDefinitionRegistry,
    ReportMetric,
    ReportMetricValue,
    TradeResult,
)
from ohlryn.backtest.spec import SpecValidationError

GENERIC_SUMMARY_DEFINITION_ID = "generic-summary"
GENERIC_SUMMARY_DEFINITION_VERSION = 1
TRADE_QUALITY_DEFINITION_ID = "trade-quality"
TRADE_QUALITY_DEFINITION_VERSION = 1
GROWTH_PROFILE_DEFINITION_ID = "growth-profile"
GROWTH_PROFILE_DEFINITION_VERSION = 1
GROSS_TRADE_QUALITY_DEFINITION_ID = "gross-trade-quality"
GROSS_TRADE_QUALITY_DEFINITION_VERSION = 1
GROSS_ATTRIBUTION_DEFINITION_ID = "gross-attribution"
GROSS_ATTRIBUTION_DEFINITION_VERSION = 1
STATISTICAL_VALIDATION_DEFINITION_ID = "statistical-validation"
STATISTICAL_VALIDATION_DEFINITION_VERSION = 1
COST_BREAKDOWN_DEFINITION_ID = "cost-breakdown"
COST_BREAKDOWN_DEFINITION_VERSION = 1
DRAWDOWN_PROFILE_DEFINITION_ID = "drawdown-profile"
DRAWDOWN_PROFILE_DEFINITION_VERSION = 1
ANNUAL_DRAWDOWN_PROFILE_DEFINITION_ID = "annual-drawdown-profile"
ANNUAL_DRAWDOWN_PROFILE_DEFINITION_VERSION = 1
GROSS_ANNUAL_ATTRIBUTION_DEFINITION_ID = "gross-annual-attribution"
GROSS_ANNUAL_ATTRIBUTION_DEFINITION_VERSION = 1
GROSS_RUNNING_CAPITAL_QUALITY_DEFINITION_ID = "gross-running-capital-quality"
GROSS_RUNNING_CAPITAL_QUALITY_DEFINITION_VERSION = 1
GROSS_R_MULTIPLE_DEFINITION_ID = "gross-r-multiple"
# Version 2 reports the distribution behind the annualized figure. The metric
# set is part of what a definition promises, so widening it is a bump even
# though every version 1 metric keeps its arithmetic and its value.
GROSS_R_MULTIPLE_DEFINITION_VERSION = 2

_DAYS_PER_YEAR = 365.25
_SECONDS_PER_DAY = 86400.0

# Trade frequency is annualized over plain calendar years, while compound growth
# uses the 365.25 above. The discrepancy is deliberate and load-bearing: it is
# the arithmetic the consumer of `annualized_r_multiple` already reports, and
# unifying the two constants would move that number for every run.
_CALENDAR_DAYS_PER_YEAR = 365.0

# An annualized log growth above this cannot be exponentiated in IEEE-754
# double precision. A short observation window reaches it easily, and the
# canonical envelope holds only finite numbers, so the metric says why the
# value is missing rather than inventing an infinity.
_MAX_ANNUALIZED_LOG_GROWTH = 700.0

# A new running high is recognized within this relative tolerance. Floating
# point accumulation can leave a recovery a few ulps short of its own prior
# peak, and counting that instant as underwater would stretch the reported
# recovery period for a run that did recover.
_PEAK_RECOGNITION_TOLERANCE = 1e-9

# Fixed by `statistical-validation` version 1. Changing the seed, the resample
# count, or the confidence level changes every reported interval, so it is a
# definition version bump rather than a caller-supplied option.
_CAGR_BOOTSTRAP_SEED = 42
_CAGR_BOOTSTRAP_RESAMPLES = 1000
_CAGR_BOOTSTRAP_CONFIDENCE = 0.95

# Reasons a metric set declines. These are wire-visible contract that consumers
# branch on, so they are named once rather than repeated as literals.
_EMPTY_EQUITY_REASON = "equity-period-is-empty"
_UNREPRESENTABLE_GROWTH_REASON = "growth-exceeds-representable-range"
_NO_ENTRY_SCORED_REASON = "no-trade-scored-against-entry-equity"
_NO_RUNNING_SCORED_REASON = "no-trade-scored-against-running-capital"
_NO_WHOLE_DAY_REASON = "observation-window-spans-no-whole-day"
_NO_INTRABAR_MARK_REASON = "intrabar-equity-not-recorded"
_NO_REALIZED_EQUITY_REASON = "realized-equity-not-recorded"
_NON_POSITIVE_FIRST_EQUITY_REASON = "non-positive-first-equity"
_NON_POSITIVE_FIRST_REALIZED_REASON = "non-positive-first-realized-equity"
_ZERO_RUNNING_CAPITAL_REASON = "running-capital-reaches-zero"
_NO_SCORED_TRADES_REASON = "no-scored-trades"
_NO_WINNING_TRADES_REASON = "no-winning-trades"
_NO_LOSING_TRADES_REASON = "no-losing-trades"
# A spread needs a second observation, and a ratio over it needs that
# spread to be non-zero.
_TOO_FEW_FOR_SPREAD_REASON = "fewer-than-two-scored-trades"
_UNVARYING_R_MULTIPLES_REASON = "r-multiples-do-not-vary"


def _round_metric(value: float) -> float:
    return round(float(value), 10)


def calmar_ratio(cagr: float | None, mtm_mdd: float | None) -> float | None:
    return cagr / abs(mtm_mdd) if cagr is not None and mtm_mdd else None


class NetTradeStats(TypedDict):
    trade_count: int
    win_rate: float | None
    pnl: float
    profit_factor: float | None
    long_pnl: float
    short_pnl: float
    long_trade_count: int
    short_trade_count: int


def net_trade_stats(trades: Sequence[TradeResult]) -> NetTradeStats:
    scored = [(trade.side, trade.net_pnl) for trade in trades if trade.net_pnl is not None]
    wins = [pnl for _, pnl in scored if pnl > 0]
    losses = -sum(pnl for _, pnl in scored if pnl < 0)
    longs = [pnl for side, pnl in scored if side == "long"]
    shorts = [pnl for side, pnl in scored if side == "short"]
    return {
        "trade_count": len(scored),
        "win_rate": len(wins) / len(scored) * 100 if scored else None,
        "pnl": sum(pnl for _, pnl in scored),
        "profit_factor": sum(wins) / losses if losses else None,
        "long_pnl": sum(longs),
        "short_pnl": sum(shorts),
        "long_trade_count": len(longs),
        "short_trade_count": len(shorts),
    }


def net_trade_groups(
    trades: Sequence[TradeResult], field: Literal["instrument_id", "strategy_id"]
) -> dict[str, NetTradeStats]:
    groups: dict[str, list[TradeResult]] = {}
    for trade in trades:
        group = getattr(trade, field)
        if group is not None:
            groups.setdefault(group, []).append(trade)
    return {group: net_trade_stats(members) for group, members in groups.items()}


def _format_utc(value: datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _available(value: ReportMetricValue, unit: str | None = None) -> ReportMetric:
    return ReportMetric(DatasetState.PRESENT, value=value, unit=unit)


def _unavailable(reason: str) -> ReportMetric:
    return ReportMetric(DatasetState.UNAVAILABLE, reason=reason)


def _absent(availability: DatasetAvailability) -> ReportMetric:
    """Carry a dataset's own availability, and its reason, into one metric."""

    return ReportMetric(availability.state, reason=availability.reason)


def _from_dataset(
    availability: DatasetAvailability,
    value: Callable[[], int | float],
    unit: str,
) -> ReportMetric:
    """Carry a dataset's own availability into the metric it would have produced."""

    if availability.state is DatasetState.PRESENT:
        return _available(value(), unit)
    return _absent(availability)


def _absent_metrics(
    names: Sequence[str],
    availability: DatasetAvailability,
) -> Mapping[str, ReportMetric]:
    """Carry one absent dataset into every metric a definition would have produced."""

    return dict.fromkeys(names, _absent(availability))


def _declined(names: Sequence[str], reason: str) -> Mapping[str, ReportMetric]:
    """Decline a whole metric set for a reason of the definition's own."""

    return _absent_metrics(
        names,
        DatasetAvailability(DatasetState.UNAVAILABLE, reason),
    )


def _declined_inputs(
    model: CanonicalReportModel,
    names: Sequence[str],
    *fields: str,
) -> Mapping[str, ReportMetric] | None:
    """Decline a whole metric set when one dataset it reads is absent.

    Returns `None` when every named input is present, so a caller reads as
    "decline, or else compute". Each definition passes only the datasets it
    actually reads: a report that goes quiet over an unrelated missing stream
    would hide results the caller could have had.
    """

    for field in fields:
        availability: DatasetAvailability = getattr(model, field)
        if availability.state is not DatasetState.PRESENT:
            return _absent_metrics(names, availability)
    if not model.equity and "equity_availability" in fields:
        return _absent_metrics(
            names,
            DatasetAvailability(DatasetState.UNAVAILABLE, _EMPTY_EQUITY_REASON),
        )
    return None


def build_generic_summary(model: CanonicalReportModel) -> GenericReport:
    """Project the minimal generic-summary-v1 metric set from raw typed inputs."""

    return REPORT_DEFINITIONS.build(GENERIC_SUMMARY_DEFINITION_ID, model)


def _build_generic_summary_metrics(
    model: CanonicalReportModel,
) -> Mapping[str, ReportMetric]:
    if not model.equity:
        raise SpecValidationError("generic summary requires at least one equity point")

    first = model.equity[0]
    last = model.equity[-1]
    if first.equity <= 0:
        raise SpecValidationError("generic summary requires a positive first equity observation")
    roi = _round_metric(((last.equity / first.equity) - 1) * 100)
    equity = model.equity_columns().equity
    with np.errstate(over="ignore"):
        drawdowns = ((equity / np.maximum.accumulate(equity)) - 1) * 100
    minimum_drawdown = min(0.0, float(drawdowns.min()))

    return {
        "period_start": _available(_format_utc(first.timestamp), "utc_timestamp"),
        "period_end": _available(_format_utc(last.timestamp), "utc_timestamp"),
        "roi": _available(roi, "percent"),
        "mtm_mdd": _available(_round_metric(minimum_drawdown), "percent"),
        # Carried from the dataset like every other count here. A producer that
        # declares no trade ledger -- an allocation run closes no round trip --
        # would otherwise be summarised as having made zero trades while
        # `trade-quality` says the axis does not apply, and one report cannot
        # answer the same question two ways.
        "trade_count": _from_dataset(
            model.trades_availability,
            lambda: len(model.trades),
            "count",
        ),
        "cost_total": _from_dataset(
            model.costs_availability,
            lambda: _round_metric(sum(record.amount for record in model.costs)),
            "amount",
        ),
        "liquidation_count": _from_dataset(
            model.liquidations_availability,
            lambda: len(model.liquidations),
            "count",
        ),
    }


_TRADE_QUALITY_METRIC_NAMES = (
    "trade_count",
    "scored_trade_count",
    "win_rate",
    "net_pnl_total",
    "winning_pnl_total",
    "losing_pnl_total",
    "profit_factor",
    "trade_cost_total",
    "long_trade_count",
    "short_trade_count",
    "market_in_time",
)


def _build_trade_quality_metrics(
    model: CanonicalReportModel,
) -> Mapping[str, ReportMetric]:
    availability = model.trades_availability
    if availability.state is not DatasetState.PRESENT:
        return _absent_metrics(_TRADE_QUALITY_METRIC_NAMES, availability)

    trades = model.trades
    scored = tuple(trade for trade in trades if trade.net_pnl is not None)
    winning_total = sum(
        cast(int | float, trade.net_pnl) for trade in scored if cast(int | float, trade.net_pnl) > 0
    )
    losing_total = -sum(
        cast(int | float, trade.net_pnl) for trade in scored if cast(int | float, trade.net_pnl) < 0
    )
    wins = sum(1 for trade in scored if cast(int | float, trade.net_pnl) > 0)
    if scored:
        win_rate = _available(_round_metric(wins / len(scored) * 100), "percent")
    else:
        win_rate = _unavailable(_NO_SCORED_TRADES_REASON)
    costed = tuple(
        trade for trade in trades if trade.gross_pnl is not None and trade.net_pnl is not None
    )

    if losing_total > 0:
        profit_factor = _available(_round_metric(winning_total / losing_total), "ratio")
    else:
        profit_factor = _unavailable(_NO_LOSING_TRADES_REASON)

    return {
        "trade_count": _available(len(trades), "count"),
        "scored_trade_count": _available(len(scored), "count"),
        "win_rate": win_rate,
        "net_pnl_total": _available(
            _round_metric(sum(cast(int | float, trade.net_pnl) for trade in scored)),
            "amount",
        ),
        "winning_pnl_total": _available(_round_metric(winning_total), "amount"),
        "losing_pnl_total": _available(_round_metric(losing_total), "amount"),
        "profit_factor": profit_factor,
        "trade_cost_total": _available(
            _round_metric(
                sum(
                    cast(int | float, trade.gross_pnl) - cast(int | float, trade.net_pnl)
                    for trade in costed
                )
            ),
            "amount",
        ),
        "long_trade_count": _available(
            sum(1 for trade in trades if trade.side == "long"),
            "count",
        ),
        "short_trade_count": _available(
            sum(1 for trade in trades if trade.side == "short"),
            "count",
        ),
        "market_in_time": _market_in_time(model),
    }


def _market_in_time(model: CanonicalReportModel) -> ReportMetric:
    """Share of the observed equity period covered by at least one open trade.

    Trade intervals are clipped to the equity window before they are merged.
    A trade may open before or close after the observed marks, and an unclipped
    interval would then report more time in the market than the period contains.
    """

    if len(model.equity) < 2:
        return _unavailable("equity-period-has-no-duration")
    window_start = model.equity[0].timestamp
    window_end = model.equity[-1].timestamp
    span = (window_end - window_start).total_seconds()

    intervals = sorted(
        (max(trade.opened_at, window_start), min(trade.closed_at, window_end))
        for trade in model.trades
        if trade.opened_at is not None
        and trade.closed_at is not None
        and trade.opened_at < window_end
        and trade.closed_at > window_start
    )
    intervals = [(start, end) for start, end in intervals if end > start]
    covered = 0.0
    current_start: datetime | None = None
    current_end: datetime | None = None
    for start, end in intervals:
        if current_end is not None and start <= current_end:
            current_end = max(current_end, end)
            continue
        if current_end is not None and current_start is not None:
            covered += (current_end - current_start).total_seconds()
        current_start, current_end = start, end
    if current_end is not None and current_start is not None:
        covered += (current_end - current_start).total_seconds()
    return _available(_round_metric(covered / span * 100), "percent")


_GROWTH_PROFILE_METRIC_NAMES = (
    "cagr",
    "max_underwater_days",
    "monthly_returns",
    "yearly_returns",
)


def _build_growth_profile_metrics(
    model: CanonicalReportModel,
) -> Mapping[str, ReportMetric]:
    declined = _declined_inputs(
        model,
        _GROWTH_PROFILE_METRIC_NAMES,
        "equity_availability",
    )
    if declined is not None:
        return declined
    equity = model.equity
    if equity[0].equity <= 0:
        # Every metric here divides by an equity level. A non-positive opening
        # mark makes the whole growth path meaningless rather than merely
        # imprecise, so the definition declines instead of reporting a ratio
        # against zero.
        return _declined(_GROWTH_PROFILE_METRIC_NAMES, _NON_POSITIVE_FIRST_EQUITY_REASON)

    columns = model.equity_columns()
    monthly = _monthly_growth(columns)
    if monthly is None:
        # Growth out of a wiped-out account has no finite factor, so every
        # metric here would be built on one undefined step. Nothing in this
        # engine can fund a trade from zero equity, so this is a corrupt or
        # foreign equity path rather than a run worth reporting on.
        return _declined(_GROWTH_PROFILE_METRIC_NAMES, "equity-recovers-from-zero")
    yearly = _compound_by_year(monthly)
    if not all(math.isfinite(value) for _, value in (*monthly, *yearly)):
        # Same policy as `cagr` below: the envelope holds finite numbers, so an
        # unrepresentable compound says why it is missing instead of
        # serializing an infinity.
        return _declined(_GROWTH_PROFILE_METRIC_NAMES, _UNREPRESENTABLE_GROWTH_REASON)
    return {
        "cagr": _cagr(equity),
        "max_underwater_days": _max_underwater_days(columns),
        "monthly_returns": _period_returns(
            (f"{year:04d}-{month:02d}", value) for (year, month), value in monthly
        ),
        "yearly_returns": _period_returns((f"{year:04d}", value) for year, value in yearly),
    }


def _period_returns(labelled: Iterable[tuple[str, float]]) -> ReportMetric:
    """One ordered series of labelled period returns, as percentages."""

    return _available(
        tuple({"period": label, "return": _round_metric(value * 100)} for label, value in labelled),
        "percent",
    )


# Shared by growth-profile and statistical-validation, which deliberately
# annualize over different forms of the same span.
def _observation_window(equity: Sequence[EquityPoint]) -> tuple[int, float]:
    """Return the observed span as whole days and as days including the remainder.

    Both forms are reported on: the compound growth rate annualizes over the
    fractional span, while the bootstrap interval annualizes over whole days
    only. Sub-second remainder is dropped from the fractional form, so a run
    whose marks are not exactly on the second reports the same span either way.

    Assumes the equity path is ordered, which the artifact reader enforces.
    """

    span = equity[-1].timestamp - equity[0].timestamp
    return span.days, span.days + span.seconds / _SECONDS_PER_DAY


def _cagr(equity: Sequence[EquityPoint]) -> ReportMetric:
    """Compound annual growth of the mark-to-market equity path.

    Total growth is the last mark over the first. Telescoping the per-mark
    returns instead would be the same quantity up to rounding, and measurably
    is: over paths of up to fifty thousand marks the two forms drift by at most
    a few parts in 1e14, which no reported precision can see. The endpoints are
    the definition; the product is an implementation of it.
    """

    _, observed_days = _observation_window(equity)
    years = observed_days / _DAYS_PER_YEAR
    total_return = equity[-1].equity / equity[0].equity
    if total_return <= 0:
        # The account was wiped out. Annualizing a total loss is still a total
        # loss, and the logarithm below has nothing to say about it.
        return _available(-100.0, "percent")
    if years <= 0:
        return _available(0.0, "percent")
    log_growth = math.log(total_return) / years
    if log_growth > _MAX_ANNUALIZED_LOG_GROWTH:
        return _unavailable(_UNREPRESENTABLE_GROWTH_REASON)
    return _available(_round_metric((math.exp(log_growth) - 1) * 100), "percent")


def _max_underwater_days(equity: EquityColumns) -> ReportMetric:
    """Longest stretch that never recovered the running high, in days.

    A run that ends below its own peak counts the unrecovered tail, because the
    recovery that would have closed the stretch never happened.

    Each mark is measured from the latest mark at or before it that stood at
    its running high. The first mark always does, so every mark has one.
    """

    values = equity.equity
    peaks = np.maximum.accumulate(values)
    with np.errstate(over="ignore"):
        recognized = (values - peaks) / peaks >= -_PEAK_RECOGNITION_TOLERANCE
    positions = np.arange(values.size)
    last_peak = np.maximum.accumulate(np.where(recognized, positions, 0))
    instants = equity.timestamps.view(np.int64)
    underwater = _elapsed_seconds(instants - instants[last_peak]) / _SECONDS_PER_DAY
    return _available(_round_metric(max(0.0, float(underwater.max()))), "days")


def _elapsed_seconds(microseconds: npt.NDArray[np.int64]) -> npt.NDArray[np.float64]:
    """Seconds in each microsecond count, rounded as ``timedelta.total_seconds`` rounds.

    Both divide the exact count by a million once. Converting the count to a
    float first is exact below 2**53 microseconds -- some 285 years -- so only
    a longer span needs the integer division.
    """

    if microseconds.size and int(np.abs(microseconds).max()) >= 2**53:
        return np.array([count / 1_000_000 for count in microseconds.tolist()])
    return microseconds / 1_000_000


def _monthly_growth(
    equity: EquityColumns,
) -> tuple[tuple[tuple[int, int], float], ...] | None:
    """Compound each calendar month's mark-to-mark returns, gaps included.

    A month with no observation is a flat month, not a missing one: the account
    simply did not move where nobody looked. Returning it as `0` keeps the
    series contiguous so that compounding it into a year needs no gap handling.

    Each step belongs to the month of the mark it ends at, and a month's steps
    compound in the order they were observed. Floating-point products depend
    on their order, so the month's factor is a running product rather than a
    reduction free to regroup it.

    Returns `None` when one step has no finite growth factor, which is only
    possible when equity leaves zero.
    """

    values = equity.equity
    previous, current = values[:-1], values[1:]
    if np.any((previous == 0) & (current != 0)):
        return None
    with np.errstate(over="ignore", invalid="ignore"):
        # A previous mark of zero is a flat step: an account that stayed wiped
        # out did not move, so the step is a flat 0% rather than a ratio that
        # does not exist. Its ratio of 1 compounds as exactly nothing.
        ratios = np.divide(current, previous, out=np.ones_like(current), where=previous != 0)
        # `1 + (r - 1)` is not `r` in binary floating point — the two can
        # differ in the last bit, and the reported return is `r - 1`. This
        # slice is verified against a consumer that computes the return first
        # and compounds `1 + return`, so the round trip through the return is
        # load-bearing, not redundant.
        steps = 1.0 + (ratios - 1.0)
        months = _month_indices(equity)
        # Grouped by a stable sort, which keeps each month's steps in the order
        # they were observed even where the marks themselves are not ordered.
        order = np.argsort(months[1:], kind="stable")
        step_months = months[1:][order]
        starts = np.flatnonzero(np.diff(step_months, prepend=step_months[:1] - 1))
        factors = {
            int(step_months[start]): float(np.multiply.accumulate(group)[-1])
            for start, group in zip(starts, np.split(steps[order], starts[1:]), strict=False)
            if group.size
        }

    first, last = _year_month(int(months[0])), _year_month(int(months[-1]))
    return tuple(
        (month, factors.get(_month_index(month), 1.0) - 1.0)
        for month in _calendar_months(first, last)
    )


def _month_indices(equity: EquityColumns) -> npt.NDArray[np.int64]:
    """Calendar month of each mark, counted from January 1970."""

    return equity.timestamps.astype("datetime64[M]").view(np.int64)


def _year_month(index: int) -> tuple[int, int]:
    year, month = divmod(index, 12)
    return 1970 + year, month + 1


def _month_index(month: tuple[int, int]) -> int:
    return (month[0] - 1970) * 12 + month[1] - 1


def _calendar_months(
    first: tuple[int, int],
    last: tuple[int, int],
) -> Iterable[tuple[int, int]]:
    """Walk every month from one to the other inclusive, assuming first <= last.

    Ordered marks make that hold; the artifact reader enforces the ordering.
    """

    year, month = first
    while (year, month) <= last:
        yield year, month
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)


def _compound_by_year(
    monthly: Sequence[tuple[tuple[int, int], float]],
) -> tuple[tuple[int, float], ...]:
    """Compound the monthly series into calendar years.

    The yearly figure compounds the reported months rather than recomputing
    from the raw marks. The two differ once a month boundary falls between two
    observations, and a year that disagrees with the months it is made of is
    not a report anybody can reconcile.
    """

    factors: dict[int, float] = {}
    for (year, _month), value in monthly:
        factors[year] = factors.get(year, 1.0) * (1.0 + value)
    return tuple((year, factors[year] - 1.0) for year in sorted(factors))


_GROSS_TRADE_QUALITY_METRIC_NAMES = (
    "entry_scored_trade_count",
    "win_rate",
    "avg_trade_return",
)


def _build_gross_trade_quality_metrics(
    model: CanonicalReportModel,
) -> Mapping[str, ReportMetric]:
    """Score trades on gross PnL against the equity standing at entry.

    This is the accounting basis a caller wants when a win is "the position
    made money" rather than "the position made money after the desk took its
    cut". `trade-quality` answers the other question; neither is a correction
    of the other. The two also differ in their denominator: `trade-quality`
    scores every trade carrying a net result, this one only trades that opened
    against non-zero equity.
    """

    declined = _declined_inputs(
        model,
        _GROSS_TRADE_QUALITY_METRIC_NAMES,
        "trades_availability",
        "equity_availability",
    )
    if declined is not None:
        return declined

    returns = tuple(_entry_equity_returns(model))
    if not returns:
        absent = _unavailable(_NO_ENTRY_SCORED_REASON)
        return {
            "entry_scored_trade_count": _available(0, "count"),
            "win_rate": absent,
            "avg_trade_return": absent,
        }
    wins = sum(1 for value in returns if value > 0)
    return {
        "entry_scored_trade_count": _available(len(returns), "count"),
        "win_rate": _available(_round_metric(wins / len(returns) * 100), "percent"),
        "avg_trade_return": _available(
            _round_metric(sum(returns) / len(returns) * 100),
            "percent",
        ),
    }


def _entry_equity_returns(model: CanonicalReportModel) -> Iterable[float]:
    """Yield each trade's gross PnL as a share of the equity it opened against.

    A trade opened against zero equity is dropped rather than reported: its
    return is undefined, and admitting it as a zero would move both the average
    and the win rate toward a trade nobody could have taken.
    """

    equity = model.equity_columns()
    marks_at = _marks_at_or_before(equity)
    for trade in model.trades:
        if trade.gross_pnl is None or trade.opened_at is None:
            continue
        # Equity as of the entry: the mark at or before it, else the opening
        # mark. A trade may open before the first observed mark — in a warmup
        # window, or when the marks start late. Attributing it to the opening
        # capital keeps it scored instead of silently dropping it.
        index = marks_at((trade.opened_at - _EPOCH) // _MICROSECOND) - 1
        entry_equity = float(equity.equity[max(index, 0)])
        if entry_equity == 0:
            continue
        yield trade.gross_pnl / entry_equity


def _marks_at_or_before(equity: EquityColumns) -> Callable[[int], int]:
    """Count the marks at or before an instant, the way a bisection counts them.

    The binary search assumes ordered marks, which the artifact reader
    enforces. A projection that skips the reader owes the caller that ordering,
    and over marks it did not order a bisection still lands somewhere definite:
    the report keeps that answer rather than a different one from another
    search, so only ordered marks take the array search.
    """

    instants = equity.timestamps.view(np.int64)
    if bool(np.all(instants[1:] >= instants[:-1])):
        return lambda instant: int(np.searchsorted(instants, instant, side="right"))
    ordered_as_given = instants.tolist()
    return lambda instant: bisect_right(ordered_as_given, instant)


_GROSS_ATTRIBUTION_METRIC_NAMES = ("instrument_stats", "strategy_stats")


def _build_gross_attribution_metrics(
    model: CanonicalReportModel,
) -> Mapping[str, ReportMetric]:
    """Break gross trade results down by instrument and by strategy.

    Each breakdown is one metric whose value is keyed by group, so a group is
    an entry in a value rather than a metric of its own. That keeps the
    availability vocabulary at the metric level: whether the breakdown could be
    produced at all is one question, and it is asked once.
    """

    declined = _declined_inputs(
        model,
        _GROSS_ATTRIBUTION_METRIC_NAMES,
        "trades_availability",
    )
    if declined is not None:
        return declined

    return {
        "instrument_stats": _attribution(
            model.trades,
            lambda trade: trade.instrument_id,
            "fewer-than-two-instruments",
        ),
        "strategy_stats": _attribution(
            model.trades,
            lambda trade: trade.strategy_id,
            "fewer-than-two-strategies",
        ),
    }


def _attribution(
    trades: Sequence[TradeResult],
    key: Callable[[TradeResult], str | None],
    too_few_groups_reason: str,
) -> ReportMetric:
    """Group scored trades by one attribution key, or decline too few groups.

    A one-group breakdown restates the whole-run figures under a different
    heading, so it is declined rather than emitted: a reader who sees a
    breakdown is entitled to assume there was something to break down.
    """

    grouped: dict[str, list[TradeResult]] = {}
    for trade in trades:
        group = key(trade)
        if group is None or trade.gross_pnl is None:
            continue
        grouped.setdefault(group, []).append(trade)
    if len(grouped) < 2:
        return _unavailable(too_few_groups_reason)
    # No unit: the entries mix counts, amounts, percentages, and a ratio.
    return _available({group: _group_stats(grouped[group]) for group in sorted(grouped)})


def _group_stats(trades: Sequence[TradeResult]) -> Mapping[str, object]:
    """One attribution group's gross result, in the same shape for every group."""

    winning = sum(
        cast(int | float, trade.gross_pnl)
        for trade in trades
        if cast(int | float, trade.gross_pnl) > 0
    )
    losing = -sum(
        cast(int | float, trade.gross_pnl)
        for trade in trades
        if cast(int | float, trade.gross_pnl) < 0
    )
    wins = sum(1 for trade in trades if cast(int | float, trade.gross_pnl) > 0)
    longs = tuple(trade for trade in trades if trade.side == "long")
    shorts = tuple(trade for trade in trades if trade.side == "short")
    return {
        "trade_count": len(trades),
        "win_rate": _round_metric(wins / len(trades) * 100),
        "gross_pnl_total": _round_metric(
            sum(cast(int | float, trade.gross_pnl) for trade in trades)
        ),
        "winning_pnl_total": _round_metric(winning),
        "losing_pnl_total": _round_metric(losing),
        # Divided from the unrounded sums, then rounded once — the same shape
        # `trade-quality` uses. Dividing the rounded totals would give a ratio
        # that disagrees with the two numbers printed beside it.
        #
        # A group without a losing trade has no profit factor. Inside a
        # structured value there is no state to carry that, so the undefined
        # ratio is null — the one JSON value that is not a number pretending
        # to be an answer.
        "profit_factor": _round_metric(winning / losing) if losing > 0 else None,
        "long_trade_count": len(longs),
        "short_trade_count": len(shorts),
        "long_pnl_total": _round_metric(sum(cast(int | float, trade.gross_pnl) for trade in longs)),
        "short_pnl_total": _round_metric(
            sum(cast(int | float, trade.gross_pnl) for trade in shorts)
        ),
    }


_STATISTICAL_VALIDATION_METRIC_NAMES = ("cagr_ci",)


def _build_statistical_validation_metrics(
    model: CanonicalReportModel,
) -> Mapping[str, ReportMetric]:
    declined = _declined_inputs(
        model,
        _STATISTICAL_VALIDATION_METRIC_NAMES,
        "trades_availability",
        "equity_availability",
    )
    if declined is not None:
        return declined
    return {"cagr_ci": _cagr_confidence_interval(model)}


def _cagr_confidence_interval(model: CanonicalReportModel) -> ReportMetric:
    """Bootstrap the growth rate over resampled trade returns.

    Resampling trade returns rather than absolute PnL asks whether the run's
    growth survives a different ordering of the same trades, independent of how
    much capital happened to be behind them. Version 1 fixes the seed, the
    resample count, and the confidence level, so a given model always yields
    the same interval.
    """

    whole_days, _ = _observation_window(model.equity)
    if whole_days <= 0:
        return _unavailable(_NO_WHOLE_DAY_REASON)
    returns = _running_capital_returns(model)
    if not returns:
        return _unavailable(_NO_RUNNING_SCORED_REASON)

    years = whole_days / _DAYS_PER_YEAR
    samples = np.asarray(returns, dtype=float)
    generator = np.random.default_rng(seed=_CAGR_BOOTSTRAP_SEED)
    lower_percentile = (1 - _CAGR_BOOTSTRAP_CONFIDENCE) / 2 * 100
    upper_percentile = (1 + _CAGR_BOOTSTRAP_CONFIDENCE) / 2 * 100

    # Compounding a resampled path can overflow to infinity when the window is
    # short. That is a representable-range failure, reported as one below,
    # rather than a warning worth raising here.
    with np.errstate(over="ignore", invalid="ignore"):
        point_estimate = _compound_growth(samples, years)
        draws = np.empty(_CAGR_BOOTSTRAP_RESAMPLES)
        # Drawn one resample at a time on purpose. Asking the generator for the
        # whole (resamples x trades) block at once consumes its stream in a
        # different order, which would move every reported interval — the fixed
        # seed only means something alongside a fixed draw sequence.
        for index in range(_CAGR_BOOTSTRAP_RESAMPLES):
            draws[index] = _compound_growth(
                generator.choice(samples, size=samples.size, replace=True),
                years,
            )
        interval = (
            float(np.percentile(draws, lower_percentile)),
            float(np.percentile(draws, upper_percentile)),
        )

    estimates = (interval[0], interval[1], float(point_estimate))
    if not all(math.isfinite(value) for value in estimates):
        return _unavailable("bootstrap-growth-exceeds-representable-range")
    lower, upper, point = (_round_metric(value * 100) for value in estimates)
    return _available(
        {"ci_lower": lower, "ci_upper": upper, "point_estimate": point},
        "percent",
    )


def _compound_growth(returns: np.ndarray, years: float) -> float:
    final_ratio = np.prod(1.0 + returns)
    if final_ratio <= 0:
        # A resampled path that wipes the account out annualizes to a total
        # loss, the same reading `_cagr` gives the observed path.
        return -1.0
    return final_ratio ** (1.0 / years) - 1.0


def _running_capital_returns(model: CanonicalReportModel) -> list[float]:
    """Each trade's gross PnL against the capital standing before it.

    Capital starts at the opening equity mark and accumulates each trade's
    result. Trades are ordered by close, because that is when their result
    joined the capital the next trade was sized against.

    This is a different basis from `_entry_equity_returns`, which reads the
    observed equity mark at entry. This one reconstructs capital from trade
    results alone, so it is unaffected by unrealized marks.

    Capital keeps accumulating even after it goes non-positive, while only
    trades that faced positive capital are scored. A run that dips underwater
    and recovers therefore resumes scoring — dropping the accumulation instead
    would misstate the capital every later trade faced.
    """

    scored = [
        trade
        for trade in model.trades
        if trade.gross_pnl is not None
        and (trade.closed_at is not None or trade.opened_at is not None)
    ]
    ordered = sorted(
        scored,
        key=lambda trade: cast(datetime, trade.closed_at or trade.opened_at),
    )
    capital = float(model.equity[0].equity)
    returns: list[float] = []
    for trade in ordered:
        if capital > 0:
            returns.append(cast(int | float, trade.gross_pnl) / capital)
        capital += cast(int | float, trade.gross_pnl)
    return returns


_DRAWDOWN_PROFILE_METRIC_NAMES = ("intrabar_mdd", "realized_mdd")


def _build_drawdown_profile_metrics(
    model: CanonicalReportModel,
) -> Mapping[str, ReportMetric]:
    """Measure the same run's worst decline against two other marks of it.

    `generic-summary` already reports the close-marked drawdown. These two ask
    the question against marks that answer different worries: `intrabar_mdd`
    against the worst price reached *inside* each observation, which is what a
    stop or a margin call would have seen, and `realized_mdd` against banked
    capital only, which is what the account actually lost rather than what it
    was briefly worth.

    Both peaks run over the same series being marked down, except that
    `intrabar_mdd` peaks on the close marks: a running high is set by a level
    the account actually closed at, not by a wick it passed through.

    Each metric answers for its own input, so a producer that records intrabar
    bounds but not realized capital still gets the one it can support.
    """

    declined = _declined_inputs(
        model,
        _DRAWDOWN_PROFILE_METRIC_NAMES,
        "equity_availability",
    )
    if declined is not None:
        return declined
    equity = model.equity_columns()
    # FX runs define the displayed Trade MDD on the shared account's equity
    # path. Legacy single-currency reports retain their banked-capital metric.
    realized = equity.equity if model.source.account_trade_mdd else equity.realized_equity
    return {
        "intrabar_mdd": _marked_drawdown(
            peaks=equity.equity,
            marks=equity.min_equity,
            missing_reason=_NO_INTRABAR_MARK_REASON,
            non_positive_peak_reason=_NON_POSITIVE_FIRST_EQUITY_REASON,
        ),
        "realized_mdd": _marked_drawdown(
            peaks=realized,
            marks=realized,
            missing_reason=_NO_REALIZED_EQUITY_REASON,
            non_positive_peak_reason=_NON_POSITIVE_FIRST_REALIZED_REASON,
        ),
    }


def _marked_drawdown(
    *,
    peaks: npt.NDArray[np.float64] | None,
    marks: npt.NDArray[np.float64] | None,
    missing_reason: str,
    non_positive_peak_reason: str,
) -> ReportMetric:
    """Worst signed decline of one marked series below the running peak of another.

    A single missing observation declines the whole metric -- a column that
    lacks one is absent. Skipping it instead would splice two different marking
    bases into one series and report the deepest point of a curve that was
    never observed.

    Assumes at least one observation, which every caller reaches through
    `_declined_inputs` and its empty-equity check.
    """

    if peaks is None or marks is None:
        return _unavailable(missing_reason)
    if peaks[0] <= 0:
        # The running peak never falls below the first observation, so a
        # non-positive opening level is the one case where the ratio below has
        # no denominator to divide by.
        return _unavailable(non_positive_peak_reason)
    with np.errstate(over="ignore"):
        drawdowns = ((marks / np.maximum.accumulate(peaks)) - 1) * 100
    return _available(_round_metric(float(drawdowns.min())), "percent")


_ANNUAL_DRAWDOWN_PROFILE_METRIC_NAMES = (
    "annual_mtm_drawdown",
    "annual_intrabar_drawdown",
    "annual_realized_drawdown",
)


def _build_annual_drawdown_profile_metrics(
    model: CanonicalReportModel,
) -> Mapping[str, ReportMetric]:
    """Break the run's declines down by the calendar year they happened in.

    `generic-summary` and `drawdown-profile` answer for the whole observation.
    A run that lost a third of itself once and then compounded quietly for two
    years reports the same worst decline as one that loses a third every year,
    and only a per-year view tells them apart.

    Each mark declines for its own input, as in `drawdown-profile`: a producer
    that records intrabar bounds but not banked capital still gets the one it
    can support.
    """

    declined = _declined_inputs(
        model,
        _ANNUAL_DRAWDOWN_PROFILE_METRIC_NAMES,
        "equity_availability",
    )
    if declined is not None:
        return declined
    equity = model.equity_columns()
    years = [str(year) for year in (_month_indices(equity) // 12 + 1970).tolist()]
    return {
        "annual_mtm_drawdown": _annual_compounded_drawdown(
            years,
            equity.equity,
            _EMPTY_EQUITY_REASON,
        ),
        "annual_intrabar_drawdown": _annual_marked_drawdown(years, equity),
        "annual_realized_drawdown": _annual_compounded_drawdown(
            years,
            equity.equity if model.source.account_trade_mdd else equity.realized_equity,
            _NO_REALIZED_EQUITY_REASON,
        ),
    }


def _annual_compounded_drawdown(
    years: Sequence[str],
    marks: npt.NDArray[np.float64] | None,
    missing_reason: str,
) -> ReportMetric:
    """Worst decline inside each year, off a path compounded within that year.

    The change into a year's first observation is measured from the last
    observation of the year before. That carry is almost always inert: the
    year's path is rebased to 1 and a drawdown is a ratio, so scaling the whole
    year by a constant cannot move it. What it does buy is the one case where
    the scale is zero -- a year that opens by losing everything has no peak to
    fall from and is reported as unanswerable, where dropping the carry would
    report it as a year that declined by nothing.

    The straddling fall itself lands in neither year. Measuring it would mean
    seeding each year's peak from the year before, which is a different question
    -- how far below an older high the account sat -- and one the whole-run
    `drawdown-profile` already answers.

    A year is declined when its own path compounds off a negative base, because
    the sign inverts there and a fall would register as a gain. The whole-run
    profile is stricter in one way and looser in another: it declines the entire
    metric when the *first* mark is non-positive, and otherwise answers a series
    that goes negative later. Per year, only the year that does so is lost.
    """

    if marks is None:
        return _unavailable(missing_reason)
    by_year: dict[str, list[float]] = {}
    unmeasurable: set[str] = set()
    previous: float | None = None
    previous_year: str | None = None
    for year, current in zip(years, marks.tolist(), strict=True):
        if previous is None or previous == 0.0:
            change = 0.0
        elif previous < 0:
            # Dividing by a negative base inverts the sign, so a fall would
            # compound as a gain. Across a boundary that only costs the carry,
            # which rebases the year at 1 -- the year's own path is still its
            # own and stays measurable. Within a year it costs the answer.
            change = 0.0
            if year == previous_year:
                unmeasurable.add(year)
        else:
            change = (current - previous) / previous
        by_year.setdefault(year, []).append(change)
        previous = current
        previous_year = year
    # Sorted rather than left in encounter order. The reader hands over
    # chronological marks, so this changes nothing for an artifact; a projection
    # that skips the reader owes that ordering, and this series is wire-visible
    # either way.
    return _period_drawdowns(
        (year, None if year in unmeasurable else _worst_compounded_decline(changes))
        for year, changes in sorted(by_year.items())
    )


def _worst_compounded_decline(changes: Sequence[float]) -> float | None:
    """Compound the year's changes and measure the deepest fall off its peak."""

    wealth = 1.0
    peak: float | None = None
    worst = 0.0
    answered = False
    for change in changes:
        wealth *= 1 + change
        peak = wealth if peak is None else max(peak, wealth)
        if peak == 0:
            # The path spent the year at nothing, so there is no peak to
            # measure a fall from.
            continue
        answered = True
        worst = min(worst, (wealth - peak) / peak)
    return worst if answered else None


def _annual_marked_drawdown(years: Sequence[str], equity: EquityColumns) -> ReportMetric:
    """Worst intrabar mark of each year, against that year's running peak of closes.

    The peak restarts each year rather than carrying, because this asks how far
    the account fell inside the year, not how far below an older high it sat.
    """

    if equity.min_equity is None:
        return _unavailable(_NO_INTRABAR_MARK_REASON)
    by_year: dict[str, list[tuple[float, float]]] = {}
    for year, close, marked in zip(
        years, equity.equity.tolist(), equity.min_equity.tolist(), strict=True
    ):
        by_year.setdefault(year, []).append((close, marked))
    return _period_drawdowns(
        (year, _worst_marked_decline(observations))
        for year, observations in sorted(by_year.items())
    )


def _worst_marked_decline(observations: Sequence[tuple[float, float]]) -> float | None:
    """Worst mark of one year against that year's running peak of closes.

    A year whose closes never rose above zero has no peak to measure against,
    and `None` says so rather than reporting that it declined by nothing.
    """

    peak = 0.0
    worst = 0.0
    answered = False
    for close, marked in observations:
        peak = max(peak, close)
        if peak <= 0:
            continue
        answered = True
        worst = min(worst, (marked - peak) / peak)
    return worst if answered else None


def _period_drawdowns(labelled: Iterable[tuple[str, float | None]]) -> ReportMetric:
    """One ordered series of labelled declines, as percentages.

    A year that cannot be answered is `null` rather than a state of its own:
    availability stays per metric, so the vocabulary is never nested.
    """

    return _available(
        tuple(
            {
                "period": label,
                "drawdown": None if value is None else _round_metric(value * 100),
            }
            for label, value in labelled
        ),
        "percent",
    )


_GROSS_ANNUAL_ATTRIBUTION_METRIC_NAMES = ("annual_stats",)


def _build_gross_annual_attribution_metrics(
    model: CanonicalReportModel,
) -> Mapping[str, ReportMetric]:
    """Break gross trade results down by the year the position was opened.

    Attributing to the opening year puts a trade where the risk was taken, so a
    position held across a boundary counts once rather than being split by when
    it happened to close.
    """

    declined = _declined_inputs(
        model,
        _GROSS_ANNUAL_ATTRIBUTION_METRIC_NAMES,
        "trades_availability",
    )
    if declined is not None:
        return declined

    by_year: dict[str, list[TradeResult]] = {}
    for trade in model.trades:
        if trade.gross_pnl is None or trade.opened_at is None:
            continue
        by_year.setdefault(str(trade.opened_at.year), []).append(trade)
    if not by_year:
        return _declined(_GROSS_ANNUAL_ATTRIBUTION_METRIC_NAMES, _NO_SCORED_TRADES_REASON)
    # No unit: the entries mix counts and percentages, as in `gross-attribution`.
    return {
        "annual_stats": _available(
            {year: _annual_trade_stats(trades) for year, trades in sorted(by_year.items())}
        )
    }


def _annual_trade_stats(trades: Sequence[TradeResult]) -> Mapping[str, object]:
    """Counts and win rates for one year, split by the side each trade took."""

    def win_rate(group: Sequence[TradeResult]) -> float | None:
        # A side nobody traded has no rate. Reporting zero would read as "every
        # one of them lost", which is a different claim from "there were none".
        if not group:
            return None
        winners = sum(1 for trade in group if cast(int | float, trade.gross_pnl) > 0)
        return _round_metric(winners / len(group) * 100)

    longs = [trade for trade in trades if trade.side == "long"]
    shorts = [trade for trade in trades if trade.side == "short"]
    return {
        "trade_count": len(trades),
        "long_trade_count": len(longs),
        "short_trade_count": len(shorts),
        "win_rate": win_rate(trades),
        "long_win_rate": win_rate(longs),
        "short_win_rate": win_rate(shorts),
    }


_GROSS_RUNNING_CAPITAL_QUALITY_METRIC_NAMES = (
    "win_rate",
    "avg_trade_return",
    "avg_winning_return",
    "avg_losing_return",
    "reward_to_risk_ratio",
    "profit_factor",
    "max_consecutive_losses",
)


def _build_gross_running_capital_quality_metrics(
    model: CanonicalReportModel,
) -> Mapping[str, ReportMetric]:
    """Score trades against the capital the run had built when each one opened.

    `gross-trade-quality` measures a trade against the equity observed at its
    entry, which includes whatever open positions were worth at that moment.
    This one reconstructs capital from realized results alone, walked in the
    order trades opened, and asks what share of it each trade returned. The two
    answer different questions -- what the account was worth, and what the run
    had actually banked -- and they give different numbers on the same trades,
    so the denominator is part of the ID.

    Walking in opening order is what makes the denominator the capital that
    sized the trade. `statistical-validation` walks the same capital in closing
    order, because a bootstrap asks what the run realized, not what it committed.
    """

    declined = _declined_inputs(
        model,
        _GROSS_RUNNING_CAPITAL_QUALITY_METRIC_NAMES,
        "trades_availability",
        "equity_availability",
    )
    if declined is not None:
        return declined

    returns = _opening_order_returns(model)
    if returns is None:
        return _declined(
            _GROSS_RUNNING_CAPITAL_QUALITY_METRIC_NAMES,
            _ZERO_RUNNING_CAPITAL_REASON,
        )
    if not returns:
        return _declined(
            _GROSS_RUNNING_CAPITAL_QUALITY_METRIC_NAMES,
            _NO_SCORED_TRADES_REASON,
        )

    winning = tuple(value for value in returns if value > 0)
    losing = tuple(value for value in returns if value < 0)
    average_win = sum(winning) / len(winning) if winning else None
    # Reported as a magnitude: "the average loss was 2%" reads as a size, and
    # the ratios below divide by it.
    average_loss = abs(sum(losing) / len(losing)) if losing else None

    return {
        "win_rate": _available(_round_metric(len(winning) / len(returns) * 100), "percent"),
        "avg_trade_return": _available(
            _round_metric(sum(returns) / len(returns) * 100),
            "percent",
        ),
        "avg_winning_return": _percent_or_unavailable(average_win, _NO_WINNING_TRADES_REASON),
        "avg_losing_return": _percent_or_unavailable(average_loss, _NO_LOSING_TRADES_REASON),
        "reward_to_risk_ratio": _reward_to_risk(average_win, average_loss),
        "profit_factor": _running_capital_profit_factor(winning, losing),
        "max_consecutive_losses": _available(_longest_losing_streak(returns), "count"),
    }


def _running_capital_profit_factor(
    winning: Sequence[float],
    losing: Sequence[float],
) -> ReportMetric:
    """What the winners returned per unit the losers cost.

    No losing trade leaves the ratio without a denominator. A run that also
    never won divides nothing by nothing, and zero is what that arithmetic
    says -- unlike the run that only won, where zero would be a lie.
    """

    if losing:
        return _available(_round_metric(abs(sum(winning) / sum(losing))), "ratio")
    if winning:
        return _unavailable(_NO_LOSING_TRADES_REASON)
    return _available(0.0, "ratio")


def _percent_or_unavailable(value: float | None, reason: str) -> ReportMetric:
    if value is None:
        return _unavailable(reason)
    return _available(_round_metric(value * 100), "percent")


def _reward_to_risk(average_win: float | None, average_loss: float | None) -> ReportMetric:
    """How much the typical winner returned per unit the typical loser cost."""

    if average_win is None:
        return _unavailable(_NO_WINNING_TRADES_REASON)
    if average_loss is None or average_loss == 0:
        return _unavailable(_NO_LOSING_TRADES_REASON)
    return _available(_round_metric(average_win / average_loss), "ratio")


def _opening_order_returns(model: CanonicalReportModel) -> list[float] | None:
    """Each trade's result over the realized capital standing when it opened.

    Kept in the order the walk visited them. The losing streak below counts
    adjacent trades, so any reordering changes which of them are neighbours --
    except a straight reversal, which leaves every run's length intact and is
    indistinguishable here.
    """

    scored = [
        trade
        for trade in model.trades
        if trade.gross_pnl is not None and trade.opened_at is not None
    ]
    walked = entry_order_capital_returns(
        scored, float(model.equity[0].equity), result_of=_gross_result
    )
    if walked is None:
        return None
    return [value for _position, value in walked]


def _longest_losing_streak(returns: Sequence[float]) -> int:
    """The longest unbroken run of trades that did not return anything.

    A trade that returned exactly nothing breaks no streak and starts none
    either -- it did not win, so it belongs to whatever run of non-winners it
    sits in.
    """

    longest = 0
    current = 0
    for value in returns:
        current = 0 if value > 0 else current + 1
        longest = max(longest, current)
    return longest


_GROSS_R_MULTIPLE_METRIC_NAMES = (
    "scored_trade_count",
    "trade_r_multiples",
    "mean_r_multiple",
    "r_multiple_std_dev",
    "r_multiple_signal_to_noise",
    "annual_trade_frequency",
    "annualized_r_multiple",
)


def _build_gross_r_multiple_metrics(
    model: CanonicalReportModel,
) -> Mapping[str, ReportMetric]:
    """Score every trade in units of its own risk, and describe the distribution.

    One R is what a trade stood to lose: its size times the distance from entry
    to the stop it was opened with. Scoring in R rather than in currency makes a
    small careful trade and a large reckless one comparable, and annualizing by
    the observed trade frequency turns per-trade edge into a yearly figure.

    The annualized number is a mean times a frequency, and both terms plus the
    per-trade scores are reported alongside it. A single annual figure cannot
    say whether it came from a steady edge or from one outlier, and a caller
    that had to re-derive the spread would be reimplementing the scoring.

    Results are gross, before commission and funding, matching the other
    `gross-` definitions — the ID says so because picking the wrong basis
    silently reports a different number.
    """

    declined = _declined_inputs(
        model,
        _GROSS_R_MULTIPLE_METRIC_NAMES,
        "trades_availability",
        "equity_availability",
    )
    if declined is not None:
        return declined

    # A trade with no result cannot be scored, and one with no entry time
    # cannot be placed on the capital path the fallback basis walks.
    scored = tuple(
        trade
        for trade in model.trades
        if trade.gross_pnl is not None and trade.opened_at is not None
    )
    # Each metric declines for its own reason. A window under a day stops the
    # annualizing but not the scoring, and a run whose capital reaches zero
    # stops the scoring but not the frequency -- collapsing them into one
    # decline would hide results the caller could have had.
    whole_days, _ = _observation_window(model.equity)
    if not scored:
        frequency: ReportMetric = _unavailable(_NO_SCORED_TRADES_REASON)
        multiples: list[float] | None = None
        absent_distribution_reason = _NO_SCORED_TRADES_REASON
    else:
        multiples = _r_multiples(scored, float(model.equity[0].equity))
        # Scoring only fails once the reconstructed capital reaches zero; every
        # other way of having nothing to score was already handled above.
        absent_distribution_reason = _ZERO_RUNNING_CAPITAL_REASON
        frequency = (
            # Annualizing over a window shorter than a day would multiply the
            # observed edge by an arbitrarily large frequency.
            _unavailable(_NO_WHOLE_DAY_REASON)
            if whole_days <= 0
            else _available(
                _round_metric(len(scored) / whole_days * _CALENDAR_DAYS_PER_YEAR),
                "trades_per_year",
            )
        )

    distribution = _r_multiple_distribution(scored, multiples, absent_distribution_reason)
    return {
        "scored_trade_count": _available(len(scored), "count"),
        **distribution,
        "annual_trade_frequency": frequency,
        "annualized_r_multiple": _annualized_r_multiple(
            distribution["mean_r_multiple"],
            frequency,
        ),
    }


def _r_multiple_distribution(
    scored: Sequence[TradeResult],
    multiples: list[float] | None,
    absent_reason: str,
) -> Mapping[str, ReportMetric]:
    """Describe the scored R distribution: the scores, their centre and spread."""

    names = (
        "trade_r_multiples",
        "mean_r_multiple",
        "r_multiple_std_dev",
        "r_multiple_signal_to_noise",
    )
    if multiples is None:
        return _declined(names, absent_reason)

    mean = sum(multiples) / len(multiples)
    if len(multiples) < 2:
        spread: ReportMetric = _unavailable(_TOO_FEW_FOR_SPREAD_REASON)
        ratio: ReportMetric = _unavailable(_TOO_FEW_FOR_SPREAD_REASON)
    else:
        # One degree of freedom is spent on the mean these deviations are taken
        # from, so the run's own trades are treated as a sample of what the
        # strategy does rather than as the whole population.
        variance = sum((value - mean) ** 2 for value in multiples) / (len(multiples) - 1)
        deviation = math.sqrt(variance)
        spread = _available(_round_metric(deviation), "r_multiple")
        ratio = (
            _available(_round_metric(mean / deviation), "ratio")
            if deviation > 0
            # A distribution with no spread has no denominator. Answering zero
            # would report the absence of signal, which is the opposite of what
            # trades that all scored alike show.
            else _unavailable(_UNVARYING_R_MULTIPLES_REASON)
        )
    return {
        "trade_r_multiples": _available(
            tuple(
                {"trade_id": trade.trade_id, "r_multiple": _round_metric(value)}
                for trade, value in zip(scored, multiples, strict=True)
            ),
            "r_multiple",
        ),
        "mean_r_multiple": _available(_round_metric(mean), "r_multiple"),
        "r_multiple_std_dev": spread,
        "r_multiple_signal_to_noise": ratio,
    }


def _annualized_r_multiple(
    mean: ReportMetric,
    frequency: ReportMetric,
) -> ReportMetric:
    """Turn per-trade edge into a yearly figure, or say which term was missing.

    The frequency is asked first. When a run both spans less than a day and
    walks its capital to zero, the window is the answer this metric gave before
    the distribution existed, and consumers branch on it -- reporting the
    capital instead would move a rendered value under an unchanged metric name.
    """

    for term in (frequency, mean):
        if term.state is not DatasetState.PRESENT:
            return _absent(DatasetAvailability(term.state, term.reason))
    return _available(
        _round_metric(cast(float, mean.value) * cast(float, frequency.value)),
        "r_multiple_per_year",
    )


def _declared_risk(trade: TradeResult) -> float | None:
    """What the trade stood to lose if its opening stop had filled.

    Every term is anchored at entry. Pricing the opening stop against the round
    trip's `quantity` would measure a position that never existed: a trade that
    scaled in ends larger than it opened, and one that partly closed ends
    smaller while its result still covers the whole exposure.

    `None` means the trade declared no stop. A trade that declared one but did
    not persist the size or price to price it scores no risk at all rather than
    borrowing another trade's, because the risk it stated is unknown here. Such a
    trade still counts as a declared basis, so it lowers the substitute risk that
    stopless trades in the same run borrow — a case no producer of this model can
    currently reach, since both persist all three terms whenever a stop exists.
    """

    if trade.initial_stop_loss is None:
        return None
    if trade.initial_quantity is None or trade.initial_entry_price is None:
        return 0.0
    return trade.initial_quantity * abs(trade.initial_entry_price - trade.initial_stop_loss)


def _r_multiples(
    trades: Sequence[TradeResult],
    initial_equity: float,
) -> list[float] | None:
    """Express each trade's result in units of risk, by whichever basis exists.

    A run whose trades declared stops is scored against that declared risk.
    A run with no stop anywhere has no risk stated in advance, so the only unit
    left is the loss the run actually averaged — a basis reconstructed after the
    fact, which measures consistency rather than intent. Returns `None` when
    even that is undefined.
    """

    risks = tuple(_declared_risk(trade) for trade in trades)
    declared = tuple(risk for risk in risks if risk is not None)
    if not declared:
        return _average_loss_multiples(trades, initial_equity)
    # A trade opened without a stop, in a run where others had one, is scored
    # against what those typically risked. Treating it as zero-R instead would
    # credit or blame it for a risk nobody took.
    substitute = sum(declared) / len(declared)
    multiples: list[float] = []
    for trade, risk in zip(trades, risks, strict=True):
        effective = substitute if risk is None else risk
        multiples.append(cast(int | float, trade.gross_pnl) / effective if effective > 0 else 0.0)
    return multiples


def _average_loss_multiples(
    trades: Sequence[TradeResult],
    initial_equity: float,
) -> list[float] | None:
    """Score each trade's return against the average losing return of the run.

    Returns are taken against the capital standing before each trade, walked in
    entry order — the capital that sized it. A run that never lost has no loss
    to measure against, and neither does one whose losses averaged out to
    nothing; both score every trade at zero R rather than dividing by nothing.

    The result is ordered like the trades handed in, not like the walk. Callers
    pair these scores back onto their trades positionally, and returning the
    walk's own order would publish each score under whichever trade happened to
    sit at that index.
    """

    walked = entry_order_capital_returns(trades, initial_equity, result_of=_gross_result)
    if walked is None:
        return None
    # Losing trades are selected by their result, not by their return: against
    # negative capital a loss produces a positive return, and calling that a
    # win would flip the sign of the unit of risk.
    losing = tuple(
        value for position, value in walked if cast(int | float, trades[position].gross_pnl) < 0
    )
    average_loss = abs(sum(losing) / len(losing)) if losing else 0.0
    # Paired back by position rather than by `trade_id`. Two records sharing an
    # id would collapse into one score and publish it under both, which is the
    # mislabeling this ordering exists to prevent.
    scores = [0.0] * len(trades)
    for position, value in walked:
        scores[position] = value / average_loss if average_loss else 0.0
    return scores


def entry_order_capital_returns(
    trades: Sequence[TradeResult],
    initial_capital: float,
    *,
    result_of: Callable[[TradeResult], int | float],
) -> list[tuple[int, float]] | None:
    """Walk realized capital in opening order, yielding each trade's return.

    Each entry carries the trade's position in the sequence handed in, so a
    caller can pair the walk's results back onto its own order without relying
    on trade identity being unique.

    Returns `None` once that capital reaches zero: every later trade would be
    scored against nothing, and there is no share of nothing to report.

    Trades that opened at the same instant are ordered by identity, so the
    capital each one faced is a property of the run rather than of how the
    projection happened to sort. A consumer that sorts on the entry time alone
    leaves ties to its sort's stability, so a run with simultaneous entries is
    where the two can disagree.

    ``result_of`` names which result the walk prices and compounds. The walk is
    one definition and the result is not: the `gross-` metric sets read the PnL
    before the cost ledger, while a caller that has to answer for costs reads
    the one after it. Passing the selector rather than fixing it here is what
    keeps those two from becoming two walks that could drift apart. The caller
    guarantees the trades it hands in carry the result it asks for.
    """

    order = sorted(
        range(len(trades)),
        key=lambda position: (trades[position].opened_at, trades[position].trade_id),
    )
    capital = initial_capital
    walked: list[tuple[int, float]] = []
    for position in order:
        if capital == 0:
            return None
        result = result_of(trades[position])
        walked.append((position, result / capital))
        capital += result
    return walked


def _gross_result(trade: TradeResult) -> int | float:
    return cast(int | float, trade.gross_pnl)


_COST_BREAKDOWN_COMPONENTS: tuple[tuple[str, str], ...] = (
    ("commission_cost_total", "commission"),
    ("slippage_cost_total", "slippage"),
    ("funding_cost_total", "funding"),
)


def _cost_component_total(model: CanonicalReportModel, component: str) -> float:
    return _round_metric(
        sum(record.amount for record in model.costs if record.component == component)
    )


def _cost_component_metric(model: CanonicalReportModel, component: str) -> Callable[[], float]:
    return lambda: _cost_component_total(model, component)


def _build_cost_breakdown_metrics(
    model: CanonicalReportModel,
) -> Mapping[str, ReportMetric]:
    """Split the cost ledger by component, from indexed records only.

    Every metric carries the ledger's own availability, so a run without a
    ledger reports absent components rather than zero cost — which would
    otherwise read as a run that traded for free.
    """

    return {
        name: _from_dataset(
            model.costs_availability,
            _cost_component_metric(model, component),
            "amount",
        )
        for name, component in _COST_BREAKDOWN_COMPONENTS
    }


REPORT_DEFINITIONS = ReportDefinitionRegistry()
REPORT_DEFINITIONS.register(
    ReportDefinition(
        definition_id=GENERIC_SUMMARY_DEFINITION_ID,
        definition_version=GENERIC_SUMMARY_DEFINITION_VERSION,
        build_metrics=_build_generic_summary_metrics,
    )
)
REPORT_DEFINITIONS.register(
    ReportDefinition(
        definition_id=TRADE_QUALITY_DEFINITION_ID,
        definition_version=TRADE_QUALITY_DEFINITION_VERSION,
        build_metrics=_build_trade_quality_metrics,
    )
)
REPORT_DEFINITIONS.register(
    ReportDefinition(
        definition_id=GROWTH_PROFILE_DEFINITION_ID,
        definition_version=GROWTH_PROFILE_DEFINITION_VERSION,
        build_metrics=_build_growth_profile_metrics,
    )
)
REPORT_DEFINITIONS.register(
    ReportDefinition(
        definition_id=GROSS_TRADE_QUALITY_DEFINITION_ID,
        definition_version=GROSS_TRADE_QUALITY_DEFINITION_VERSION,
        build_metrics=_build_gross_trade_quality_metrics,
    )
)
REPORT_DEFINITIONS.register(
    ReportDefinition(
        definition_id=GROSS_ATTRIBUTION_DEFINITION_ID,
        definition_version=GROSS_ATTRIBUTION_DEFINITION_VERSION,
        build_metrics=_build_gross_attribution_metrics,
    )
)
REPORT_DEFINITIONS.register(
    ReportDefinition(
        definition_id=STATISTICAL_VALIDATION_DEFINITION_ID,
        definition_version=STATISTICAL_VALIDATION_DEFINITION_VERSION,
        build_metrics=_build_statistical_validation_metrics,
    )
)
REPORT_DEFINITIONS.register(
    ReportDefinition(
        definition_id=COST_BREAKDOWN_DEFINITION_ID,
        definition_version=COST_BREAKDOWN_DEFINITION_VERSION,
        build_metrics=_build_cost_breakdown_metrics,
    )
)
REPORT_DEFINITIONS.register(
    ReportDefinition(
        definition_id=DRAWDOWN_PROFILE_DEFINITION_ID,
        definition_version=DRAWDOWN_PROFILE_DEFINITION_VERSION,
        build_metrics=_build_drawdown_profile_metrics,
    )
)
REPORT_DEFINITIONS.register(
    ReportDefinition(
        definition_id=GROSS_R_MULTIPLE_DEFINITION_ID,
        definition_version=GROSS_R_MULTIPLE_DEFINITION_VERSION,
        build_metrics=_build_gross_r_multiple_metrics,
    )
)
REPORT_DEFINITIONS.register(
    ReportDefinition(
        definition_id=GROSS_RUNNING_CAPITAL_QUALITY_DEFINITION_ID,
        definition_version=GROSS_RUNNING_CAPITAL_QUALITY_DEFINITION_VERSION,
        build_metrics=_build_gross_running_capital_quality_metrics,
    )
)
REPORT_DEFINITIONS.register(
    ReportDefinition(
        definition_id=ANNUAL_DRAWDOWN_PROFILE_DEFINITION_ID,
        definition_version=ANNUAL_DRAWDOWN_PROFILE_DEFINITION_VERSION,
        build_metrics=_build_annual_drawdown_profile_metrics,
    )
)
REPORT_DEFINITIONS.register(
    ReportDefinition(
        definition_id=GROSS_ANNUAL_ATTRIBUTION_DEFINITION_ID,
        definition_version=GROSS_ANNUAL_ATTRIBUTION_DEFINITION_VERSION,
        build_metrics=_build_gross_annual_attribution_metrics,
    )
)


__all__ = [
    "entry_order_capital_returns",
    "ANNUAL_DRAWDOWN_PROFILE_DEFINITION_ID",
    "ANNUAL_DRAWDOWN_PROFILE_DEFINITION_VERSION",
    "COST_BREAKDOWN_DEFINITION_ID",
    "COST_BREAKDOWN_DEFINITION_VERSION",
    "DRAWDOWN_PROFILE_DEFINITION_ID",
    "DRAWDOWN_PROFILE_DEFINITION_VERSION",
    "GENERIC_SUMMARY_DEFINITION_ID",
    "GENERIC_SUMMARY_DEFINITION_VERSION",
    "GROSS_ATTRIBUTION_DEFINITION_ID",
    "GROSS_ATTRIBUTION_DEFINITION_VERSION",
    "GROSS_ANNUAL_ATTRIBUTION_DEFINITION_ID",
    "GROSS_ANNUAL_ATTRIBUTION_DEFINITION_VERSION",
    "GROSS_R_MULTIPLE_DEFINITION_ID",
    "GROSS_R_MULTIPLE_DEFINITION_VERSION",
    "GROSS_RUNNING_CAPITAL_QUALITY_DEFINITION_ID",
    "GROSS_RUNNING_CAPITAL_QUALITY_DEFINITION_VERSION",
    "GROSS_TRADE_QUALITY_DEFINITION_ID",
    "GROSS_TRADE_QUALITY_DEFINITION_VERSION",
    "GROWTH_PROFILE_DEFINITION_ID",
    "GROWTH_PROFILE_DEFINITION_VERSION",
    "REPORT_DEFINITIONS",
    "STATISTICAL_VALIDATION_DEFINITION_ID",
    "STATISTICAL_VALIDATION_DEFINITION_VERSION",
    "TRADE_QUALITY_DEFINITION_ID",
    "TRADE_QUALITY_DEFINITION_VERSION",
    "build_generic_summary",
]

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
from typing import cast

import numpy as np

from ohlryn.backtest.reporting import (
    CanonicalReportModel,
    DatasetAvailability,
    DatasetState,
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
GROSS_R_MULTIPLE_DEFINITION_ID = "gross-r-multiple"
GROSS_R_MULTIPLE_DEFINITION_VERSION = 1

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


def _round_metric(value: float) -> float:
    return round(float(value), 10)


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
        raise SpecValidationError(
            "generic summary requires a positive first equity observation"
        )
    roi = _round_metric(((last.equity / first.equity) - 1) * 100)
    peak = float(first.equity)
    minimum_drawdown = 0.0
    for point in model.equity:
        value = float(point.equity)
        peak = max(peak, value)
        minimum_drawdown = min(minimum_drawdown, ((value / peak) - 1) * 100)

    return {
        "period_start": _available(_format_utc(first.timestamp), "utc_timestamp"),
        "period_end": _available(_format_utc(last.timestamp), "utc_timestamp"),
        "roi": _available(roi, "percent"),
        "mtm_mdd": _available(_round_metric(minimum_drawdown), "percent"),
        "trade_count": _available(len(model.trades), "count"),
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
        cast(int | float, trade.net_pnl)
        for trade in scored
        if cast(int | float, trade.net_pnl) > 0
    )
    losing_total = -sum(
        cast(int | float, trade.net_pnl)
        for trade in scored
        if cast(int | float, trade.net_pnl) < 0
    )
    wins = sum(1 for trade in scored if cast(int | float, trade.net_pnl) > 0)
    if scored:
        win_rate = _available(_round_metric(wins / len(scored) * 100), "percent")
    else:
        win_rate = _unavailable(_NO_SCORED_TRADES_REASON)
    costed = tuple(
        trade
        for trade in trades
        if trade.gross_pnl is not None and trade.net_pnl is not None
    )

    if losing_total > 0:
        profit_factor = _available(_round_metric(winning_total / losing_total), "ratio")
    else:
        profit_factor = _unavailable("no-losing-trades")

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

    monthly = _monthly_growth(equity)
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
        "max_underwater_days": _max_underwater_days(equity),
        "monthly_returns": _period_returns(
            (f"{year:04d}-{month:02d}", value) for (year, month), value in monthly
        ),
        "yearly_returns": _period_returns(
            (f"{year:04d}", value) for year, value in yearly
        ),
    }


def _period_returns(labelled: Iterable[tuple[str, float]]) -> ReportMetric:
    """One ordered series of labelled period returns, as percentages."""

    return _available(
        tuple(
            {"period": label, "return": _round_metric(value * 100)}
            for label, value in labelled
        ),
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


def _max_underwater_days(equity: Sequence[EquityPoint]) -> ReportMetric:
    """Longest stretch that never recovered the running high, in days.

    A run that ends below its own peak counts the unrecovered tail, because the
    recovery that would have closed the stretch never happened.
    """

    peak = float(equity[0].equity)
    peak_time = equity[0].timestamp
    longest = 0.0
    for point in equity:
        value = float(point.equity)
        peak = max(peak, value)
        if (value - peak) / peak >= -_PEAK_RECOGNITION_TOLERANCE:
            peak_time = point.timestamp
        longest = max(
            longest,
            (point.timestamp - peak_time).total_seconds() / _SECONDS_PER_DAY,
        )
    return _available(_round_metric(longest), "days")


def _monthly_growth(
    equity: Sequence[EquityPoint],
) -> tuple[tuple[tuple[int, int], float], ...] | None:
    """Compound each calendar month's mark-to-mark returns, gaps included.

    A month with no observation is a flat month, not a missing one: the account
    simply did not move where nobody looked. Returning it as `0` keeps the
    series contiguous so that compounding it into a year needs no gap handling.

    Returns `None` when one step has no finite growth factor, which is only
    possible when equity leaves zero.
    """

    factors: dict[tuple[int, int], float] = {}
    previous: float | None = None
    for point in equity:
        month = (point.timestamp.year, point.timestamp.month)
        factors.setdefault(month, 1.0)
        if previous == 0 and point.equity != 0:
            return None
        # A previous mark of zero falls through: an account that stayed wiped
        # out did not move, so the step is a flat 0% rather than a ratio that
        # does not exist.
        if previous:
            # `1 + (r - 1)` is not `r` in binary floating point — the two can
            # differ in the last bit, and the reported return is `r - 1`. This
            # slice is verified against a consumer that computes the return
            # first and compounds `1 + return`, so the round trip through the
            # return is load-bearing, not redundant.
            factors[month] *= 1.0 + ((point.equity / previous) - 1.0)
        previous = float(point.equity)

    first = (equity[0].timestamp.year, equity[0].timestamp.month)
    last = (equity[-1].timestamp.year, equity[-1].timestamp.month)
    return tuple(
        (month, factors.get(month, 1.0) - 1.0)
        for month in _calendar_months(first, last)
    )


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

    timestamps = [point.timestamp for point in model.equity]
    for trade in model.trades:
        if trade.gross_pnl is None or trade.opened_at is None:
            continue
        entry_equity = _equity_at(model.equity, timestamps, trade.opened_at)
        if entry_equity == 0:
            continue
        yield trade.gross_pnl / entry_equity


def _equity_at(
    equity: Sequence[EquityPoint],
    timestamps: Sequence[datetime],
    moment: datetime,
) -> float:
    """Equity as of one moment: the mark at or before it, else the opening mark.

    A trade may open before the first observed mark — in a warmup window, or
    when the marks start late. Attributing it to the opening capital keeps it
    scored instead of silently dropping it.

    The binary search assumes ordered marks, which the artifact reader
    enforces. A projection that skips the reader owes the caller that ordering.
    """

    index = bisect_right(timestamps, moment) - 1
    return float(equity[index].equity if index >= 0 else equity[0].equity)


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
    return _available(
        {group: _group_stats(grouped[group]) for group in sorted(grouped)}
    )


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
        "long_pnl_total": _round_metric(
            sum(cast(int | float, trade.gross_pnl) for trade in longs)
        ),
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
    equity = model.equity
    realized = [point.realized_equity for point in equity]
    return {
        "intrabar_mdd": _marked_drawdown(
            peaks=[point.equity for point in equity],
            marks=[point.min_equity for point in equity],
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
    peaks: Sequence[int | float | None],
    marks: Sequence[int | float | None],
    missing_reason: str,
    non_positive_peak_reason: str,
) -> ReportMetric:
    """Worst signed decline of one marked series below the running peak of another.

    A single missing observation declines the whole metric. Skipping it instead
    would splice two different marking bases into one series and report the
    deepest point of a curve that was never observed.

    Assumes at least one observation, which every caller reaches through
    `_declined_inputs` and its empty-equity check.
    """

    if any(value is None for value in (*peaks, *marks)):
        return _unavailable(missing_reason)
    first_peak = cast(int | float, peaks[0])
    if first_peak <= 0:
        # The running peak never falls below the first observation, so a
        # non-positive opening level is the one case where the ratio below has
        # no denominator to divide by.
        return _unavailable(non_positive_peak_reason)
    peak = float(first_peak)
    worst = ((float(cast(int | float, marks[0])) / peak) - 1) * 100
    for peak_value, mark in zip(peaks[1:], marks[1:], strict=True):
        peak = max(peak, float(cast(int | float, peak_value)))
        worst = min(worst, ((float(cast(int | float, mark)) / peak) - 1) * 100)
    return _available(_round_metric(worst), "percent")


_GROSS_R_MULTIPLE_METRIC_NAMES = ("scored_trade_count", "annualized_r_multiple")


def _build_gross_r_multiple_metrics(
    model: CanonicalReportModel,
) -> Mapping[str, ReportMetric]:
    """Annualize the average trade result expressed in units of its own risk.

    One R is what a trade stood to lose: its size times the distance from entry
    to the stop it was opened with. Scoring in R rather than in currency makes a
    small careful trade and a large reckless one comparable, and annualizing by
    the observed trade frequency turns per-trade edge into a yearly figure.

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
    count = _available(len(scored), "count")

    def declined_annualization(reason: str) -> Mapping[str, ReportMetric]:
        """Keep the count that was computable and decline only the annual figure."""

        return {
            "scored_trade_count": count,
            "annualized_r_multiple": _unavailable(reason),
        }

    if not scored:
        return declined_annualization(_NO_SCORED_TRADES_REASON)
    whole_days, _ = _observation_window(model.equity)
    if whole_days <= 0:
        # Annualizing over a window shorter than a day would multiply the
        # observed edge by an arbitrarily large frequency.
        return declined_annualization(_NO_WHOLE_DAY_REASON)
    multiples = _r_multiples(scored, float(model.equity[0].equity))
    if multiples is None:
        return declined_annualization(_ZERO_RUNNING_CAPITAL_REASON)

    mean_r = sum(multiples) / len(multiples)
    trades_per_year = len(scored) / whole_days * _CALENDAR_DAYS_PER_YEAR
    return {
        "scored_trade_count": count,
        "annualized_r_multiple": _available(
            _round_metric(mean_r * trades_per_year),
            "r_multiple_per_year",
        ),
    }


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
    return trade.initial_quantity * abs(
        trade.initial_entry_price - trade.initial_stop_loss
    )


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
    """

    # Trades that opened at the same instant are ordered by identity, so the
    # capital each one faced is a property of the run rather than of how the
    # projection happened to sort. The consumer this basis matches sorts by entry
    # time alone and leaves ties unspecified, so a run with simultaneous entries
    # is where the two can disagree.
    ordered = sorted(trades, key=lambda trade: (trade.opened_at, trade.trade_id))
    capital = initial_equity
    returns: list[float] = []
    for trade in ordered:
        if capital == 0:
            # Every later trade would be scored against no capital at all.
            return None
        returns.append(cast(int | float, trade.gross_pnl) / capital)
        capital += cast(int | float, trade.gross_pnl)
    # Losing trades are selected by their result, not by their return: against
    # negative capital a loss produces a positive return, and calling that a
    # win would flip the sign of the unit of risk.
    losing = tuple(
        value
        for trade, value in zip(ordered, returns, strict=True)
        if cast(int | float, trade.gross_pnl) < 0
    )
    if not losing:
        return [0.0] * len(returns)
    average_loss = abs(sum(losing) / len(losing))
    if average_loss == 0:
        return [0.0] * len(returns)
    return [value / average_loss for value in returns]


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


__all__ = [
    "COST_BREAKDOWN_DEFINITION_ID",
    "COST_BREAKDOWN_DEFINITION_VERSION",
    "DRAWDOWN_PROFILE_DEFINITION_ID",
    "DRAWDOWN_PROFILE_DEFINITION_VERSION",
    "GENERIC_SUMMARY_DEFINITION_ID",
    "GENERIC_SUMMARY_DEFINITION_VERSION",
    "GROSS_ATTRIBUTION_DEFINITION_ID",
    "GROSS_ATTRIBUTION_DEFINITION_VERSION",
    "GROSS_R_MULTIPLE_DEFINITION_ID",
    "GROSS_R_MULTIPLE_DEFINITION_VERSION",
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

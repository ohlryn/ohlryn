"""Equity handed over as columns, and the metrics computed over whole columns.

The metrics that walk the whole equity stream compute over arrays. What they
promise is the value the per-observation walk gave, to the bit: a definition
version fixes arithmetic, not just meaning. So the reference walks below are
the ones the definitions ran before, kept verbatim as the oracle, and random
paths are held to them exactly -- no tolerance anywhere in this file.
"""

from __future__ import annotations

import math
import pickle
import random
from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from ohlryn.backtest import (
    REPORT_DEFINITIONS,
    CanonicalReportModel,
    DatasetAvailability,
    DatasetState,
    EquityColumns,
    EquityPoint,
    ReportSourceIdentity,
    SpecValidationError,
    TradeResult,
)
from ohlryn.backtest.report_definitions import _elapsed_seconds, _monthly_growth

_PRESENT = DatasetAvailability(DatasetState.PRESENT)
_START = datetime(2023, 11, 27, 5, 30, tzinfo=UTC)


def _model(
    equity: tuple[EquityPoint, ...] | EquityColumns,
    trades: tuple[TradeResult, ...] = (),
) -> CanonicalReportModel:
    return CanonicalReportModel(
        source=ReportSourceIdentity.unpublished("columns", reporting_currency="USDT"),
        equity=equity,
        trades=trades,
        equity_availability=_PRESENT,
        trades_availability=_PRESENT,
        costs_availability=_PRESENT,
        liquidations_availability=_PRESENT,
    )


def _as_columns(points: Sequence[EquityPoint]) -> EquityColumns:
    """The columns a producer holding arrays would hand over for these points."""

    def optional(values: list[float | None]) -> np.ndarray | None:
        return None if None in values else np.array(values, dtype=float)

    return EquityColumns(
        timestamps=np.array(
            [point.timestamp.replace(tzinfo=None) for point in points], dtype="datetime64[us]"
        ),
        equity=np.array([point.equity for point in points], dtype=float),
        min_equity=optional([point.min_equity for point in points]),
        realized_equity=optional([point.realized_equity for point in points]),
    )


def _random_points(rng: random.Random) -> tuple[EquityPoint, ...]:
    """An equity path with the shapes the metrics branch on.

    Flat stretches and recoveries a few ulps short of the peak exercise the
    peak recognition tolerance; zeros and negative marks exercise the wiped-out
    branches; gaps of weeks leave calendar months with no observation at all.
    Some paths are whole numbers, some start before 1970, and some arrive out
    of order: the reader refuses that, but a model built without it does not,
    and the metrics must answer it exactly as the walk did.
    """

    size = rng.choice([1, 2, 3, 8, 60, 700])
    start = _START if rng.random() < 0.9 else datetime(1969, 12, 3, tzinfo=UTC)
    moment = start + timedelta(days=rng.randint(0, 400), microseconds=rng.randint(0, 999_999))
    value = rng.choice([1.0, 1000.0, 12345.678, 1e-9])
    realized = value
    wipes = rng.random() < 0.15
    negative = rng.random() < 0.1
    whole = rng.random() < 0.1
    points = []
    for index in range(size):
        if index:
            moment += timedelta(
                seconds=rng.choice([0, 1, 900, 3600, 86_400, 86_400 * 40]),
                microseconds=rng.choice([0, 0, rng.randint(1, 999_999)]),
            )
            kind = rng.random()
            if kind < 0.2:
                pass
            elif kind < 0.35:
                value *= 1 + rng.choice([1e-16, -1e-16, -1e-12, 1e-12])
            else:
                value = max(0.0, value * (1 + rng.gauss(0, 0.03)))
            if wipes and rng.random() < 0.05:
                value = rng.choice([0.0, 0.0, 3.0])
            if negative and rng.random() < 0.1:
                value = -value
            realized += rng.gauss(0, abs(value) * 0.01) if rng.random() < 0.3 else 0.0
        equity: int | float = round(value) if whole else value
        points.append(
            EquityPoint(
                timestamp=moment,
                equity=equity,
                min_equity=equity - abs(rng.gauss(0, abs(value) * 0.01)),
                realized_equity=realized,
            )
        )
    if rng.random() < 0.2:
        rng.shuffle(points)
    return tuple(points)


def _random_trades(rng: random.Random, points: Sequence[EquityPoint]) -> tuple[TradeResult, ...]:
    first = min(point.timestamp for point in points)
    last = max(point.timestamp for point in points)
    zones = [UTC, timezone(timedelta(hours=9)), timezone(-timedelta(hours=5, minutes=30))]
    zones.append(ZoneInfo("America/New_York"))
    trades = []
    for number in range(rng.choice([0, 1, 12])):
        opened = first + (last - first) * rng.random() - timedelta(days=rng.choice([0, 0, 2]))
        # The instant is what places a trade among the marks, whatever clock
        # the producer spelled it on.
        opened = opened.astimezone(rng.choice(zones))
        gross = rng.gauss(0, 20)
        trades.append(
            TradeResult(
                trade_id=f"{number:08d}",
                identity_kind="synthetic",
                strategy_id="example",
                instrument_id="TOY-USDT",
                side="long",
                opened_at=opened,
                closed_at=opened + timedelta(hours=rng.randint(0, 48)),
                quantity=1.0,
                gross_pnl=gross,
                net_pnl=gross,
            )
        )
    return tuple(trades)


# The per-observation walks the definitions ran before they computed over
# columns, verbatim apart from their names and the rounding the metric applies.


def _reference_mtm_mdd(equity: Sequence[EquityPoint]) -> float:
    peak = float(equity[0].equity)
    minimum_drawdown = 0.0
    for point in equity:
        value = float(point.equity)
        peak = max(peak, value)
        minimum_drawdown = min(minimum_drawdown, ((value / peak) - 1) * 100)
    return round(minimum_drawdown, 10)


def _reference_max_underwater_days(equity: Sequence[EquityPoint]) -> float:
    peak = float(equity[0].equity)
    peak_time = equity[0].timestamp
    longest = 0.0
    for point in equity:
        value = float(point.equity)
        peak = max(peak, value)
        if (value - peak) / peak >= -1e-9:
            peak_time = point.timestamp
        longest = max(longest, (point.timestamp - peak_time).total_seconds() / 86400.0)
    return round(longest, 10)


def _reference_monthly_growth(equity: Sequence[EquityPoint]) -> list[dict[str, object]] | None:
    factors: dict[tuple[int, int], float] = {}
    previous: float | None = None
    for point in equity:
        month = (point.timestamp.year, point.timestamp.month)
        factors.setdefault(month, 1.0)
        if previous == 0 and point.equity != 0:
            return None
        if previous:
            factors[month] *= 1.0 + ((point.equity / previous) - 1.0)
        previous = float(point.equity)
    year, month = equity[0].timestamp.year, equity[0].timestamp.month
    last = (equity[-1].timestamp.year, equity[-1].timestamp.month)
    series = []
    while (year, month) <= last:
        series.append(
            {
                "period": f"{year:04d}-{month:02d}",
                "return": round((factors.get((year, month), 1.0) - 1.0) * 100, 10),
            }
        )
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return series


def _reference_marked_drawdown(peaks: Sequence[float], marks: Sequence[float]) -> float | None:
    if peaks[0] <= 0:
        return None
    peak = float(peaks[0])
    worst = ((float(marks[0]) / peak) - 1) * 100
    for peak_value, mark in zip(peaks[1:], marks[1:], strict=True):
        peak = max(peak, float(peak_value))
        worst = min(worst, ((float(mark) / peak) - 1) * 100)
    return round(worst, 10)


def _reference_entry_returns(
    equity: Sequence[EquityPoint], trades: Sequence[TradeResult]
) -> list[float]:
    timestamps = [point.timestamp for point in equity]
    returns = []
    for trade in trades:
        assert trade.gross_pnl is not None and trade.opened_at is not None
        index = bisect_right(timestamps, trade.opened_at) - 1
        entry = float(equity[index].equity if index >= 0 else equity[0].equity)
        if entry != 0:
            returns.append(trade.gross_pnl / entry)
    return returns


def _metric(model: CanonicalReportModel, definition_id: str, name: str) -> object:
    metric = REPORT_DEFINITIONS.build(definition_id, model).metrics[name]
    return metric.value if metric.state is DatasetState.PRESENT else metric.reason


@pytest.mark.parametrize("seed", range(200))
def test_whole_stream_metrics_match_the_per_observation_walk_bit_for_bit(seed: int) -> None:
    rng = random.Random(seed)
    points = _random_points(rng)
    trades = _random_trades(rng, points)
    model = _model(points, trades)

    if points[0].equity > 0:
        assert _metric(model, "generic-summary", "mtm_mdd") == _reference_mtm_mdd(points)
        monthly = _reference_monthly_growth(points)
        if monthly is None:
            assert _metric(model, "growth-profile", "monthly_returns") == (
                "equity-recovers-from-zero"
            )
        elif all(math.isfinite(entry["return"]) for entry in monthly):  # type: ignore[arg-type]
            assert _metric(model, "growth-profile", "monthly_returns") == tuple(monthly)
            assert _metric(
                model, "growth-profile", "max_underwater_days"
            ) == _reference_max_underwater_days(points)

    intrabar = _reference_marked_drawdown(
        [point.equity for point in points], [point.min_equity or 0.0 for point in points]
    )
    realized_values = [point.realized_equity or 0.0 for point in points]
    realized = _reference_marked_drawdown(realized_values, realized_values)
    assert _metric(model, "drawdown-profile", "intrabar_mdd") == (
        "non-positive-first-equity" if intrabar is None else intrabar
    )
    assert _metric(model, "drawdown-profile", "realized_mdd") == (
        "non-positive-first-realized-equity" if realized is None else realized
    )

    returns = _reference_entry_returns(points, trades)
    if returns:
        assert _metric(model, "gross-trade-quality", "avg_trade_return") == round(
            sum(returns) / len(returns) * 100, 10
        )


@pytest.mark.parametrize("seed", range(200))
def test_columns_and_points_report_the_same_bytes_for_every_definition(seed: int) -> None:
    rng = random.Random(seed)
    points = _random_points(rng)
    trades = _random_trades(rng, points)

    from_points = _model(points, trades)
    from_columns = _model(_as_columns(points), trades)

    for definition_id in REPORT_DEFINITIONS.definition_ids():
        assert _outcome(definition_id, from_columns) == _outcome(definition_id, from_points)


def _outcome(definition_id: str, model: CanonicalReportModel) -> bytes | str:
    """A report's bytes, or how it failed: the two inputs must agree on both.

    Some random paths reach a definition's own refusals -- a window with no
    duration, a ratio past the finite range -- and those are part of what the
    definition says about the path.
    """

    try:
        return REPORT_DEFINITIONS.build(definition_id, model).canonical_json_bytes()
    except (ArithmeticError, SpecValidationError) as exc:
        return f"{type(exc).__name__}: {exc}"


def _reference_monthly_factors(
    equity: Sequence[EquityPoint],
) -> tuple[tuple[tuple[int, int], float], ...] | None:
    """The walk's monthly growth before the metric rounds it."""

    factors: dict[tuple[int, int], float] = {}
    previous: float | None = None
    for point in equity:
        month = (point.timestamp.year, point.timestamp.month)
        factors.setdefault(month, 1.0)
        if previous == 0 and point.equity != 0:
            return None
        if previous:
            factors[month] *= 1.0 + ((point.equity / previous) - 1.0)
        previous = float(point.equity)
    months = []
    year, month = equity[0].timestamp.year, equity[0].timestamp.month
    last = (equity[-1].timestamp.year, equity[-1].timestamp.month)
    while (year, month) <= last:
        months.append(((year, month), factors.get((year, month), 1.0) - 1.0))
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return tuple(months)


@pytest.mark.parametrize("seed", range(200))
def test_monthly_growth_is_the_walks_product_before_any_rounding(seed: int) -> None:
    # The reported returns are rounded to ten places, which hides a last-bit
    # difference in all but the rare value that sits on a rounding boundary.
    # Bit identity is a claim about the unrounded product, so it is held there.
    points = _random_points(random.Random(seed))
    ordered = tuple(sorted(points, key=lambda point: point.timestamp))
    shuffled = list(points)
    random.Random(seed).shuffle(shuffled)

    for path in (points, ordered, tuple(shuffled)):
        assert _monthly_growth(EquityColumns.from_points(path)) == _reference_monthly_factors(path)


def test_elapsed_seconds_round_exactly_as_timedelta_does() -> None:
    # Spans below 2**53 microseconds take the float division; one longer span
    # anywhere sends the whole column through the integer one. Both must round
    # as `total_seconds` does.
    rng = random.Random(11)
    short = [0, 1, -1, 999_999, 2**53 - 1] + [rng.randint(-(10**15), 10**15) for _ in range(2000)]
    long = [2**53, 2**53 + 1, -(2**53) - 3] + [rng.randint(-(2**62), 2**62) for _ in range(500)]

    for chunk in (short, long):
        computed = _elapsed_seconds(np.array(chunk, dtype=np.int64)).tolist()
        expected = [timedelta(microseconds=count).total_seconds() for count in chunk]
        assert computed == expected


def test_a_month_compounds_its_steps_in_observed_order() -> None:
    # Three steps whose product depends on grouping: (a*b)*c and a*(b*c)
    # differ in the last bit. A reduction free to regroup would drift.
    factors = [1.1, 1.3, 0.7000000000000001]
    assert (factors[0] * factors[1]) * factors[2] != factors[0] * (factors[1] * factors[2])
    values = [1.0]
    for factor in factors:
        values.append(values[-1] * factor)
    points = tuple(
        EquityPoint(_START + timedelta(hours=index), value) for index, value in enumerate(values)
    )

    assert _metric(_model(points), "growth-profile", "monthly_returns") == tuple(
        _reference_monthly_growth(points) or ()
    )


def test_a_month_straddling_unordered_marks_keeps_each_months_own_order() -> None:
    # The metrics assume ordered marks, but a projection that skips the reader
    # owes that ordering itself. Whatever it hands over, a month's steps still
    # compound in the order they were observed, as the walk compounded them.
    stamps = [_START, _START + timedelta(days=40), _START + timedelta(hours=1)]
    stamps += [_START + timedelta(days=41), _START + timedelta(hours=2)]
    points = tuple(
        EquityPoint(stamp, value)
        for stamp, value in zip(stamps, [1.0, 1.1, 1.3, 0.7, 1.2], strict=True)
    )

    assert _metric(_model(points), "growth-profile", "monthly_returns") == tuple(
        _reference_monthly_growth(points) or ()
    )


def test_underwater_time_is_measured_from_the_latest_mark_at_the_high() -> None:
    days = [0, 1, 5, 6, 30, 31]
    values = [100.0, 90.0, 100.0, 80.0, 95.0, 100.0 * (1 - 1e-12)]
    points = tuple(
        EquityPoint(_START + timedelta(days=day), value)
        for day, value in zip(days, values, strict=True)
    )

    # Back at the high on day 5 and below it until day 31, whose mark is within
    # the recognition tolerance of the high: the longest stretch runs from day 5
    # to day 30, the last mark before the recovery.
    assert _metric(_model(points), "growth-profile", "max_underwater_days") == 25.0
    assert _reference_max_underwater_days(points) == 25.0


def test_intrabar_drawdown_peaks_on_closes_not_on_the_marks() -> None:
    points = (
        EquityPoint(_START, 100.0, min_equity=100.0),
        EquityPoint(_START + timedelta(hours=1), 120.0, min_equity=60.0),
        EquityPoint(_START + timedelta(hours=2), 110.0, min_equity=108.0),
    )

    # Against the close peak of 120 the worst mark is 60, a 50% fall. Peaking
    # on the marks instead would measure 60 against 100.
    assert _metric(_model(points), "drawdown-profile", "intrabar_mdd") == -50.0


def test_a_mark_missing_from_one_observation_declines_like_a_missing_column() -> None:
    points = (
        EquityPoint(_START, 100.0, min_equity=99.0, realized_equity=100.0),
        EquityPoint(_START + timedelta(hours=1), 101.0, min_equity=None, realized_equity=None),
    )
    columns = EquityColumns.from_points(points)

    assert columns.min_equity is None and columns.realized_equity is None
    for definition_id in ("drawdown-profile", "annual-drawdown-profile"):
        assert (
            REPORT_DEFINITIONS.build(definition_id, _model(points)).canonical_json_bytes()
            == REPORT_DEFINITIONS.build(definition_id, _model(columns)).canonical_json_bytes()
        )
    assert _metric(_model(points), "drawdown-profile", "intrabar_mdd") == (
        "intrabar-equity-not-recorded"
    )


def test_a_model_of_points_lays_its_columns_out_once() -> None:
    points = _random_points(random.Random(7))
    model = _model(points)

    columns = model.equity_columns()

    assert model.equity_columns() is columns
    assert model.equity is points
    assert columns.equity.tolist() == [point.equity for point in points]


def test_a_model_of_columns_reads_them_as_given() -> None:
    columns = _as_columns(_random_points(random.Random(8)))

    assert _model(columns).equity_columns() is columns


def test_columns_read_back_as_the_points_they_state() -> None:
    points = _random_points(random.Random(3))
    columns = _as_columns(points)

    assert len(columns) == len(points)
    assert tuple(columns) == points
    assert columns[0] == points[0] and columns[-1] == points[-1]
    assert columns[1:3] == points[1:3]
    assert all(point.timestamp.tzinfo is UTC for point in columns)
    with pytest.raises(IndexError):
        columns[len(points)]


def test_columns_are_detached_from_the_callers_arrays_and_frozen() -> None:
    equity = np.array([100.0, 101.0])
    columns = EquityColumns(
        timestamps=np.array(["2024-01-01T00:00", "2024-01-01T00:15"], dtype="datetime64[s]"),
        equity=equity,
    )
    equity[0] = 0.0

    assert columns.equity[0] == 100.0
    assert columns.timestamps.dtype == np.dtype("datetime64[us]")
    with pytest.raises(ValueError, match="read-only"):
        columns.equity[0] = 5.0
    with pytest.raises(ValueError, match="read-only"):
        columns.timestamps[0] = np.datetime64("2020-01-01")


def test_entry_equity_over_unordered_marks_is_the_one_the_bisection_found() -> None:
    # Found by review: an array search and a bisection disagree over marks
    # that are not in order, and the walk bisected. Hours 0, 1, 2, 4, 3 with a
    # trade at 3:30 -- the bisection counts all five marks, the search three.
    base = datetime(2023, 1, 1, tzinfo=UTC)
    points = tuple(
        EquityPoint(base + timedelta(hours=hour), value)
        for hour, value in zip([0, 1, 2, 4, 3], [100.0, 100.0, 100.0, 200.0, 400.0], strict=True)
    )
    trade = TradeResult(
        trade_id="00000000",
        identity_kind="synthetic",
        strategy_id="example",
        instrument_id="TOY-USDT",
        side="long",
        opened_at=base + timedelta(hours=3, minutes=30),
        closed_at=base + timedelta(hours=5),
        quantity=1.0,
        gross_pnl=10.0,
        net_pnl=10.0,
    )

    assert _reference_entry_returns(points, (trade,)) == [10.0 / 400.0]
    assert _metric(_model(points, (trade,)), "gross-trade-quality", "avg_trade_return") == 2.5
    assert (
        _metric(_model(_as_columns(points), (trade,)), "gross-trade-quality", "avg_trade_return")
        == 2.5
    )


def test_a_model_of_columns_survives_a_process_boundary() -> None:
    model = _model(_as_columns(_random_points(random.Random(4))))
    model.equity_columns()

    revived = pickle.loads(pickle.dumps(model))

    assert isinstance(revived.equity, EquityColumns)
    for column in (revived.equity.timestamps, revived.equity.equity, revived.equity.min_equity):
        assert column is not None and not column.flags.writeable
    points_model = _model(_random_points(random.Random(4)))
    cached = pickle.loads(pickle.dumps((points_model, points_model.equity_columns())))[1]
    assert not cached.equity.flags.writeable

    for definition_id in REPORT_DEFINITIONS.definition_ids():
        assert _outcome(definition_id, revived) == _outcome(definition_id, model)


_STAMPS = np.array(["2024-01-01T00:00", "2024-01-01T00:15"], dtype="datetime64[us]")


@pytest.mark.parametrize(
    ("timestamps", "equity", "optional", "message"),
    [
        (_STAMPS.astype(np.int64), [1.0, 2.0], {}, "datetime64"),
        (list(_STAMPS), [1.0, 2.0], {}, "datetime64"),
        (_STAMPS.reshape(2, 1), [1.0, 2.0], {}, "one-dimensional"),
        (np.array(["2024-01-01", "NaT"], dtype="datetime64[us]"), [1.0, 2.0], {}, "NaT"),
        (
            np.array(["2024-01-01T00:00:00.000000001", "2024-01-02"], dtype="datetime64[ns]"),
            [1.0, 2.0],
            {},
            "whole microseconds",
        ),
        (_STAMPS, [1.0], {}, "one value per timestamp"),
        (_STAMPS, [1.0, math.nan], {}, "finite"),
        (_STAMPS, [1.0, math.inf], {}, "finite"),
        (_STAMPS, ["one", "two"], {}, "numeric"),
        (_STAMPS, [1.0, 2.0], {"min_equity": [1.0]}, "one value per timestamp"),
        (_STAMPS, [1.0, 2.0], {"realized_equity": [1.0, math.nan]}, "finite"),
    ],
)
def test_columns_refuse_what_a_point_stream_could_not_state(
    timestamps: object, equity: object, optional: dict[str, object], message: str
) -> None:
    with pytest.raises(SpecValidationError, match=message):
        EquityColumns(timestamps=timestamps, equity=equity, **optional)  # type: ignore[arg-type]


def test_points_on_a_utc_clock_of_any_spelling_lay_out_as_the_same_instants() -> None:
    points = _random_points(random.Random(5))
    spelled = tuple(
        replace(point, timestamp=point.timestamp.astimezone(zone))
        for point, zone in zip(
            points, [ZoneInfo("UTC"), timezone(timedelta(0)), UTC] * len(points), strict=False
        )
    )

    assert np.array_equal(
        EquityColumns.from_points(spelled).timestamps, EquityColumns.from_points(points).timestamps
    )


@pytest.mark.parametrize(
    "stamp",
    [
        datetime(2024, 1, 1),
        datetime(2024, 1, 1, tzinfo=timezone(timedelta(hours=9))),
        datetime(2024, 7, 1, tzinfo=ZoneInfo("Europe/London")),
    ],
)
def test_points_off_the_utc_clock_are_refused_rather_than_relabelled(stamp: datetime) -> None:
    # Months and years are labelled on the UTC calendar. A point on another
    # clock would land in whichever month its UTC instant falls in, which is
    # not the month its own timestamp names.
    points = (EquityPoint(_START, 100.0), EquityPoint(stamp, 101.0))

    with pytest.raises(SpecValidationError, match="UTC timestamps"):
        EquityColumns.from_points(points)

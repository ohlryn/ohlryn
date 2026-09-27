"""The renderer reads equity as columns and says exactly what the point walk said.

The per-observation implementations the renderer used before are kept here,
verbatim, as oracles: reading the columns is a change of speed only.
"""

from __future__ import annotations

import math
import random
from bisect import bisect_right
from datetime import UTC, datetime, timedelta

import pytest

from ohlryn.backtest import (
    CanonicalReportModel,
    DatasetAvailability,
    DatasetState,
    EquityColumns,
    EquityPoint,
    ReportSourceIdentity,
)
from ohlryn.backtest.report_render import (
    _mark_at_or_before,
    _unmeasurable_intrabar_drawdowns,
)


def _oracle_intrabar(points) -> dict[str, float]:
    by_year: dict[str, list[EquityPoint]] = {}
    for point in points:
        by_year.setdefault(str(point.timestamp.year), []).append(point)
    result: dict[str, float] = {}
    for year, members in by_year.items():
        peak: float | None = None
        declines: list[float] = []
        for point in members:
            close = float(point.equity)
            mark = float(point.min_equity)
            peak = close if peak is None else max(peak, close)
            if peak == 0:
                decline = float("nan") if mark == 0 else math.copysign(float("inf"), mark)
            else:
                decline = (mark - peak) / peak
            if not math.isnan(decline):
                declines.append(decline)
        result[year] = round(min(declines) * 100, 2) if declines else float("nan")
    return result


def _oracle_index(points, moment: datetime) -> int:
    return max(0, bisect_right([point.timestamp for point in points], moment) - 1)


def _points(seed: int, count: int) -> tuple[EquityPoint, ...]:
    rng = random.Random(seed)
    start = datetime(2019, 12, 30, 22, tzinfo=UTC)
    points = []
    for index in range(count):
        # Zero closes and zero marks reach the peak-at-zero branches.
        close = 0.0 if rng.random() < 0.05 else rng.uniform(0, 2_000)
        mark = 0.0 if rng.random() < 0.05 else close - rng.uniform(-50, 500)
        points.append(
            EquityPoint(start + timedelta(hours=7 * index), close, min(mark, close), close)
        )
    return tuple(points)


def _model(points) -> CanonicalReportModel:
    present = DatasetAvailability(DatasetState.PRESENT)
    return CanonicalReportModel(
        source=ReportSourceIdentity.unpublished("run", reporting_currency="USDT"),
        equity=EquityColumns.from_points(points),
        trades=(),
        equity_availability=present,
        trades_availability=present,
        costs_availability=present,
        liquidations_availability=present,
    )


def _same(left: dict[str, float], right: dict[str, float]) -> bool:
    return left.keys() == right.keys() and all(
        (math.isnan(left[key]) and math.isnan(right[key])) or left[key] == right[key]
        for key in left
    )


@pytest.mark.parametrize("seed", range(6))
def test_intrabar_fallback_reads_the_same_as_the_point_walk(seed: int) -> None:
    points = _points(seed, 3_000)

    assert _same(_unmeasurable_intrabar_drawdowns(_model(points)), _oracle_intrabar(points))


def test_a_year_that_is_all_zero_reads_as_unmeasurable() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    points = tuple(EquityPoint(start + timedelta(days=day), 0.0, 0.0, 0.0) for day in range(3))

    assert _same(_unmeasurable_intrabar_drawdowns(_model(points)), _oracle_intrabar(points))


@pytest.mark.parametrize("seed", range(3))
def test_entry_marks_are_the_ones_the_point_walk_found(seed: int) -> None:
    points = _points(seed, 500)
    columns = EquityColumns.from_points(points)
    rng = random.Random(seed)
    first, last = points[0].timestamp, points[-1].timestamp
    moments = [first - timedelta(hours=1), first, last, last + timedelta(days=1)] + [
        first + timedelta(minutes=rng.randrange(int((last - first).total_seconds() // 60)))
        for _ in range(200)
    ]

    for moment in moments:
        assert _mark_at_or_before(columns, moment) == _oracle_index(points, moment), moment

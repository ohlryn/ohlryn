"""Which rows say when they became public, and which only say when they could not have.

ALFRED versions less than FRED publishes. Of the thirteen series this engine
was pointed at, twelve have observations older than their first vintage --
`MMMFFAQ027S` by 68 years -- so "keep only what a release date is attested for"
would throw away most of every history. The values are kept and the difference
is recorded instead: an attested row carries the day the figure was published,
an unattested one carries the observation date as the floor it certainly could
not precede, and `release_attested` says which of the two you are reading.

The floor is not a release date and the contract does not pretend otherwise. An
unattested row is doubly weaker: its release date is a bound rather than a
measurement, and its value is whatever vintage is current rather than the one
first published. So a backtest does not see those rows unless it says it wants
them, and saying so is recorded in the run's fingerprint.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pandas as pd
import pytest

from ohlryn._validation import SpecValidationError
from ohlryn.data import MacroSeries, MacroSeriesFrame

_T10Y2Y = MacroSeries(source="FRED", code="T10Y2Y", cadence="1d")


def _frame(**columns: list[object]) -> pd.DataFrame:
    return pd.DataFrame(columns)


def _mixed() -> MacroSeriesFrame:
    # 2013 predates ALFRED's first T10Y2Y vintage (2014-01-27); 2014 does not.
    return MacroSeriesFrame(
        _T10Y2Y,
        _frame(
            date=[datetime(2013, 6, 3, tzinfo=UTC), datetime(2014, 2, 3, tzinfo=UTC)],
            value=[2.31, -0.12],
            released_date=[datetime(2013, 6, 3, tzinfo=UTC), datetime(2014, 2, 4, tzinfo=UTC)],
            release_attested=[False, True],
        ),
    )


def test_a_backtest_does_not_see_unattested_rows_unless_it_asks() -> None:
    series = _mixed()

    assert series.visible_through(datetime(2026, 1, 1, tzinfo=UTC))["value"].tolist() == [-0.12]


def test_a_consumer_that_does_not_need_release_dates_can_have_them() -> None:
    # The flow feed builds z-scores over decades and never asks what was
    # knowable when. Refusing it the history would be the wrong answer.
    series = _mixed()

    visible = series.visible_through(datetime(2026, 1, 1, tzinfo=UTC), include_unattested=True)

    assert visible["value"].tolist() == [2.31, -0.12]


def test_an_unattested_row_is_still_bounded_by_its_floor() -> None:
    # Admitting the row does not admit it early: the observation date is a
    # genuine lower bound even when the publication day is unknown.
    series = _mixed()

    visible = series.visible_through(datetime(2013, 6, 2, tzinfo=UTC), include_unattested=True)

    assert visible["value"].tolist() == []


def test_the_receipt_records_that_a_run_leaned_on_unattested_rows() -> None:
    def frame(attested: bool) -> MacroSeriesFrame:
        return MacroSeriesFrame(
            _T10Y2Y,
            _frame(
                date=[datetime(2014, 2, 3, tzinfo=UTC)],
                value=[-0.12],
                released_date=[datetime(2014, 2, 4, tzinfo=UTC)],
                release_attested=[attested],
            ),
        )

    assert frame(True).fingerprint() != frame(False).fingerprint()


def test_a_macro_series_must_say_which_rows_are_attested() -> None:
    with pytest.raises(SpecValidationError, match="requires column: release_attested"):
        MacroSeriesFrame(
            _T10Y2Y,
            _frame(
                date=[datetime(2014, 2, 3, tzinfo=UTC)],
                value=[-0.12],
                released_date=[datetime(2014, 2, 4, tzinfo=UTC)],
            ),
        )


def test_attestation_is_a_boolean_rather_than_anything_truthy() -> None:
    with pytest.raises(SpecValidationError, match="release_attested"):
        MacroSeriesFrame(
            _T10Y2Y,
            _frame(
                date=[datetime(2014, 2, 3, tzinfo=UTC)],
                value=[-0.12],
                released_date=[datetime(2014, 2, 4, tzinfo=UTC)],
                release_attested=["yes"],
            ),
        )

from datetime import UTC, datetime

import pandas as pd
import pytest

from ohlryn._validation import SpecValidationError
from ohlryn.data import InMemoryMacroSeriesReader, MacroSeries, MacroSeriesFrame

_UNRATE = MacroSeries(source="FRED", code="UNRATE", cadence="1mo")
_T10Y2Y = MacroSeries(source="FRED", code="T10Y2Y", cadence="1d")


def _observations(**columns: list[object]) -> pd.DataFrame:
    # Every row here states a real publication day; the floor case has its own
    # module. Defaulted so these tests stay about visibility.
    columns.setdefault("release_attested", [True] * len(columns["date"]))
    return pd.DataFrame(columns)


def test_macro_visibility_follows_the_release_not_the_observation_date() -> None:
    # January's unemployment rate is observed for January but published in
    # February. A backtest standing on 2026-02-01 must not see it.
    series = MacroSeriesFrame(
        _UNRATE,
        _observations(
            date=[
                datetime(2026, 1, 1, tzinfo=UTC),
                datetime(2026, 2, 1, tzinfo=UTC),
            ],
            value=[3.7, 3.9],
            released_date=[
                datetime(2026, 2, 6, tzinfo=UTC),
                datetime(2026, 3, 6, tzinfo=UTC),
            ],
        ),
    )

    assert series.visible_through(datetime(2026, 2, 1, tzinfo=UTC))["value"].tolist() == []
    assert series.visible_through(datetime(2026, 2, 7, tzinfo=UTC))["value"].tolist() == [3.7]


def test_a_row_is_not_public_at_the_first_instant_of_its_release_day() -> None:
    # The source dates a release; it does not time one. The BLS prints at 08:30
    # New York, so a row stamped the 6th is not public until about 13:30 UTC
    # that day, and reading it at midnight is thirteen and a half hours early.
    series = MacroSeriesFrame(
        _UNRATE,
        _observations(
            date=[datetime(2026, 1, 1, tzinfo=UTC)],
            value=[3.7],
            released_date=[datetime(2026, 2, 6, tzinfo=UTC)],
        ),
    )

    assert series.visible_through(datetime(2026, 2, 6, tzinfo=UTC))["value"].tolist() == []
    assert series.visible_through(datetime(2026, 2, 6, 13, 30, tzinfo=UTC))["value"].tolist() == []
    assert series.visible_through(datetime(2026, 2, 7, tzinfo=UTC))["value"].tolist() == [3.7]


def test_a_late_release_hides_its_row_while_a_later_observation_stays_visible() -> None:
    # Release order need not follow observation order: a revision-heavy agency
    # can publish March before it publishes February's correction. Truncating
    # at the first unpublished row would hide March too.
    series = MacroSeriesFrame(
        _UNRATE,
        _observations(
            date=[
                datetime(2026, 2, 1, tzinfo=UTC),
                datetime(2026, 3, 1, tzinfo=UTC),
            ],
            value=[3.9, 4.1],
            released_date=[
                datetime(2026, 4, 20, tzinfo=UTC),
                datetime(2026, 4, 3, tzinfo=UTC),
            ],
        ),
    )

    visible = series.visible_through(datetime(2026, 4, 10, tzinfo=UTC))

    assert visible["value"].tolist() == [4.1]


def test_a_macro_spread_may_be_negative() -> None:
    # T10Y2Y is watched precisely for the inversion, so the sign rule the
    # market series contract applies to volumes cannot apply here.
    series = MacroSeriesFrame(
        _T10Y2Y,
        _observations(
            date=[datetime(2026, 1, 2, tzinfo=UTC), datetime(2026, 1, 5, tzinfo=UTC)],
            value=[-0.43, -0.51],
            released_date=[datetime(2026, 1, 2, tzinfo=UTC), datetime(2026, 1, 5, tzinfo=UTC)],
        ),
    )

    # The 3-day step over a weekend is left as published rather than filled.
    assert series.visible_through(datetime(2026, 1, 6, tzinfo=UTC))["value"].tolist() == [
        -0.43,
        -0.51,
    ]


def test_a_macro_series_without_release_dates_is_refused() -> None:
    with pytest.raises(SpecValidationError, match="requires column: released_date"):
        MacroSeriesFrame(
            _T10Y2Y,
            _observations(
                date=[datetime(2026, 1, 2, tzinfo=UTC)],
                value=[-0.43],
            ),
        )


def test_the_receipt_covers_when_a_number_became_public() -> None:
    # Two runs over identical values that became public on different days read
    # different inputs. A fingerprint blind to that would attest them as one.
    def series(released: datetime) -> MacroSeriesFrame:
        return MacroSeriesFrame(
            _UNRATE,
            _observations(
                date=[datetime(2026, 1, 1, tzinfo=UTC)],
                value=[3.7],
                released_date=[released],
            ),
        )

    assert (
        series(datetime(2026, 2, 6, tzinfo=UTC)).fingerprint()
        != series(datetime(2026, 2, 7, tzinfo=UTC)).fingerprint()
    )


def test_an_absent_macro_series_is_not_an_empty_one() -> None:
    reader = InMemoryMacroSeriesReader()

    assert reader.read_series(_UNRATE, as_of=datetime(2026, 6, 1, tzinfo=UTC)) is None


def test_a_release_that_reports_its_hour_is_not_punished_for_it() -> None:
    # The rule is "once the release day has ended", not "twenty-four hours
    # after whatever the stamp says". A source that reports the moment of
    # publication rather than just the day must not have its rows hidden a
    # further day for being more precise.
    series = MacroSeriesFrame(
        _UNRATE,
        _observations(
            date=[datetime(2026, 1, 1, tzinfo=UTC)],
            value=[3.7],
            released_date=[datetime(2026, 2, 6, 13, 30, tzinfo=UTC)],
        ),
    )

    assert series.visible_through(datetime(2026, 2, 6, 23, 59, tzinfo=UTC))["value"].tolist() == []
    assert series.visible_through(datetime(2026, 2, 7, tzinfo=UTC))["value"].tolist() == [3.7]

"""Published macro series, whose rows become knowable on a date they carry.

Market series answer "when could this be known?" from the timestamp alone: an
interval row is knowable once its interval closes, a funding event at its own
timestamp. Neither derivation works here. The January unemployment rate is
stamped January and published in February, the lag is not constant, and no
arithmetic on the observation date recovers it. So a macro row carries its own
release date and that column -- not the index -- decides visibility.

That makes the release date a value of the series rather than a companion the
source happened to ship. It is required, and ``fingerprint`` covers it: a run
whose inputs differ only in when a number became public read different inputs,
and a receipt that could not tell those apart would attest the wrong thing.

The cadence is a label, not a promise. It names the file and says how the
source describes itself, and nothing computes with it -- which is what lets a
monthly series exist here at all, since a month is not a fixed duration.
Observation dates are left exactly as published: macro calendars skip weekends
and holidays, revise unevenly, and inventing a row to close a gap would hand a
strategy a number no agency ever released.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

import numpy as np
import pandas as pd
from pandas.api.types import is_bool_dtype, is_numeric_dtype

from ohlryn._validation import (
    SpecValidationError,
    _require_nonempty_string,
    require_utc_datetime,
)


@dataclass(frozen=True)
class MacroSeries:
    """What identifies one published macro series.

    The code and the cadence are bound into one value rather than travelling
    as two arguments, for the reason the pair states its own market: they are
    not independent facts. A monthly series filed under a daily label reads
    back as a different series, and no layer downstream can notice.

    ``source`` is part of the identity because a code is only unique within the
    agency that issues it. It is what keeps two publishers of ``CPI`` from
    landing in one file.
    """

    source: str
    code: str
    cadence: str

    def __post_init__(self) -> None:
        _require_nonempty_string(self.source, "macro series source")
        _require_nonempty_string(self.code, "macro series code")
        _require_nonempty_string(self.cadence, "macro series cadence")

    @property
    def series_id(self) -> str:
        """The identity a reader asks for and a filename is built from."""

        return f"{self.source}:{self.code}"


_RELEASE_DAY = pd.Timedelta(days=1)
"""How long after its stamped release date a row is treated as public.

The stamp is a date; a publication is a moment inside it. Nothing in the source
says which moment, so the contract waits for the day to end rather than
guessing at an hour that differs by agency.
"""

MACRO_SERIES_VALUE_COLUMNS: tuple[str, ...] = ("value", "released_date", "release_attested")
"""The columns every macro series must carry.

``released_date`` sits beside ``value`` rather than among optional companions
because visibility depends on it. A series that lost it would still validate,
still backtest, and silently answer every read with numbers that were not
public yet.

``release_attested`` is required for the same reason one step further out. The
archive versions less than the publisher publishes, so most observations have
no recorded publication day at all, and the honest thing to carry for them is
the observation date as a floor. A floor and a measurement must not be
indistinguishable once they are both sitting in the same column.
"""


def _require_utc_column(frame: pd.DataFrame, name: str) -> pd.Series:
    try:
        values = pd.to_datetime(frame[name])
    except (TypeError, ValueError) as exc:
        raise SpecValidationError(f"macro series {name} must contain UTC timestamps") from exc
    if values.isna().any():
        raise SpecValidationError(f"macro series {name} must not contain missing values")
    if values.dt.tz is None:
        raise SpecValidationError(f"macro series {name} must contain UTC timestamps")
    return values.dt.tz_convert("UTC")


def empty_macro_series_frame() -> pd.DataFrame:
    """Return the canonical empty view of a macro series."""

    result = pd.DataFrame(
        {
            "date": pd.Series(dtype="datetime64[ns, UTC]"),
            "value": pd.Series(dtype="float64"),
            "released_date": pd.Series(dtype="datetime64[ns, UTC]"),
            "release_attested": pd.Series(dtype="bool"),
        }
    )
    result.index = pd.DatetimeIndex(result["date"])
    result.index.name = None
    return result


def validate_macro_series_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Validate one macro series' observations and their release dates.

    No spacing rule and no sign rule. A published calendar is irregular by
    nature, and the spreads this layer exists to carry are signed: a yield
    curve that cannot go negative cannot express the inversion it is watched
    for.
    """

    if not isinstance(frame, pd.DataFrame):
        raise SpecValidationError("macro series must be a pandas DataFrame")
    if any(type(name) is not str for name in frame.columns):
        raise SpecValidationError("macro series column names must be exact strings")
    if not frame.columns.is_unique:
        raise SpecValidationError("macro series columns must be unique")
    if "date" not in frame.columns:
        raise SpecValidationError("macro series requires column: date")
    for name in MACRO_SERIES_VALUE_COLUMNS:
        if name not in frame.columns:
            raise SpecValidationError(f"macro series requires column: {name}")

    result = frame.copy(deep=False)
    dates = _require_utc_column(result, "date")
    index = pd.DatetimeIndex(dates)
    if not index.is_monotonic_increasing or not index.is_unique:
        raise SpecValidationError("macro series dates must be strictly ascending and unique")

    values = result["value"]
    if (
        not is_numeric_dtype(values.dtype)
        or is_bool_dtype(values.dtype)
        or (len(values) and not np.isfinite(values.to_numpy()).all())
    ):
        raise SpecValidationError("macro series value must contain finite numbers")

    attested = result["release_attested"]
    if not is_bool_dtype(attested.dtype):
        raise SpecValidationError("macro series release_attested must contain booleans")

    result["date"] = dates
    result["value"] = values.astype("float64")
    result["released_date"] = _require_utc_column(result, "released_date")
    result["release_attested"] = attested
    result.index = index
    result.index.name = None
    return result


@dataclass(frozen=True, eq=False)
class MacroSeriesFrame:
    """Validated observations of one published macro series.

    ``eq=False`` for the same reason as its market sibling: the default
    comparison would compare a DataFrame, which has no truth value.
    ``fingerprint()`` is what compares content.
    """

    series: MacroSeries
    observations: pd.DataFrame

    def __post_init__(self) -> None:
        if not isinstance(self.series, MacroSeries):
            raise SpecValidationError("macro series frame must be identified by a MacroSeries")
        object.__setattr__(self, "observations", validate_macro_series_frame(self.observations))

    def visible_through(
        self,
        as_of: datetime,
        *,
        include_unattested: bool = False,
    ) -> pd.DataFrame:
        """Return the rows already published at ``as_of``.

        A mask rather than a prefix slice: rows are ordered by observation date
        and release order need not agree with it, so truncating at the first
        unpublished row would leak or hide neighbours depending on which way
        the two orders crossed.

        A row becomes visible once its release *day* has ended, not at that
        day's first instant. The source dates a release; it does not time one.
        The BLS prints at 08:30 New York, so a row stamped 2 February is not
        public until roughly 13:30 UTC that day, and admitting it at 00:00
        would hand thirteen and a half hours of an unpublished number to any
        run whose clock is intraday -- which this engine's are. Waiting for the
        day to close costs at most a day of freshness on a same-day series and
        is never early, and being early is the failure this column exists to
        prevent.

        A visible row may still be dated after ``as_of``. A projection is
        published before the period it describes, so "knowable now" and "dated
        in the past" are different questions and only the first one is asked
        here. A consumer that wants the latest *observed* value rather than the
        latest knowable one has to bound the index itself.

        Unattested rows are withheld by default. Their release date is a floor
        rather than a measurement and their value is whatever vintage is
        current rather than the one first published, so a run that reads them
        as if they were the real thing is reading a revision that did not exist
        at the moment it is standing on. A consumer that does not judge by
        publication -- a feed building long z-scores, say -- says so, and the
        floor still applies to what it gets.
        """

        cutoff = pd.Timestamp(require_utc_datetime(as_of, "macro series read as_of"))
        # normalize() first: the rule is "once the release day has ended", and
        # adding a day to a stamp that already carries a time would instead
        # hide a precisely-timed release for a further twenty-four hours --
        # penalising the better data. FRED stamps midnight, so the two agree
        # today; a source that reports the hour must not be punished for it.
        knowable = self.observations["released_date"].dt.normalize() + _RELEASE_DAY
        released = knowable <= cutoff
        if not include_unattested:
            released &= self.observations["release_attested"]
        return self.observations.loc[released].copy(deep=False)

    def fingerprint(self) -> str:
        """Return a deterministic fingerprint of the values and their releases."""

        payload = {
            "series_id": self.series.series_id,
            "cadence": self.series.cadence,
            "dates": [timestamp.isoformat() for timestamp in self.observations.index],
            "values": [float(value) for value in self.observations["value"]],
            "released_dates": [
                timestamp.isoformat() for timestamp in self.observations["released_date"]
            ],
            "release_attested": [bool(flag) for flag in self.observations["release_attested"]],
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()


class MacroSeriesReader(Protocol):
    """Read validated macro series without exposing source or cache lifecycle.

    ``None`` reports that this reader has no such series at all, which is a
    different answer from an empty frame: the series exists and nothing in it
    had been published yet at the moment asked about.
    """

    def read_series(
        self,
        series: MacroSeries,
        *,
        as_of: datetime,
        include_unattested: bool = False,
    ) -> pd.DataFrame | None: ...


class InMemoryMacroSeriesReader:
    """Deterministic macro reader for bounded runs and contract tests."""

    def __init__(self, series: Iterable[MacroSeriesFrame] = ()) -> None:
        self._series: dict[MacroSeries, MacroSeriesFrame] = {}
        for frame in series:
            if not isinstance(frame, MacroSeriesFrame):
                raise SpecValidationError(
                    "macro series reader frames must be MacroSeriesFrame instances"
                )
            if frame.series in self._series:
                raise SpecValidationError(
                    f"macro series {frame.series.series_id} at "
                    f"{frame.series.cadence} is declared twice"
                )
            self._series[frame.series] = frame

    def read_series(
        self,
        series: MacroSeries,
        *,
        as_of: datetime,
        include_unattested: bool = False,
    ) -> pd.DataFrame | None:
        frame = self._series.get(series)
        if frame is None:
            return None
        return frame.visible_through(as_of, include_unattested=include_unattested)

    def fingerprints(self) -> dict[str, str]:
        """Return one fingerprint per held series, keyed by what identifies it."""

        return {
            f"{series.series_id}:{series.cadence}": frame.fingerprint()
            for series, frame in sorted(
                self._series.items(), key=lambda item: (item[0].series_id, item[0].cadence)
            )
        }


__all__ = [
    "MACRO_SERIES_VALUE_COLUMNS",
    "MacroSeries",
    "InMemoryMacroSeriesReader",
    "MacroSeriesFrame",
    "MacroSeriesReader",
    "empty_macro_series_frame",
    "validate_macro_series_frame",
]

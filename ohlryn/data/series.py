"""Non-price market series shared by strategies alongside candles.

Open interest and taker volume are interval observations like candles, but
they are not prices: there is no OHLC envelope to satisfy and no relationship
between one row's value and the next. So they carry their own value contract
rather than borrowing the candle one, and the only thing they inherit is the
rule that decides when a row may be seen at all.

Both sources label a row with the interval's *open* time while the value
covers the whole interval -- an open-interest row is the last snapshot taken
inside it, a taker-volume row is the interval's total -- so a row is knowable
only once its interval has ended. That is exactly ``CandleReader``'s
interval-end rule, applied with the series' own timeframe rather than the
timeframe of whatever strategy reads it: a strategy on 15m candles reading 4h
open interest is bounded by 4h.

Funding is different: each row is a settlement event, knowable at its own
timestamp. Its reader path still carries the historical ``8h`` label, but that
label is identity rather than a cadence promise because an exchange can vary a
symbol's settlement interval. The canonical series vocabulary keeps both timing
semantics explicit instead of forcing events through the interval contract.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

import numpy as np
import pandas as pd
from pandas.api.types import is_bool_dtype, is_numeric_dtype

from ohlryn._validation import (
    SpecValidationError,
    _require_nonempty_string,
    require_positive_timeframe,
    require_utc_datetime,
)
from ohlryn.data.frames import parse_dates
from ohlryn.data.timeframes import format_timeframe

MARKET_SERIES_VALUE_COLUMNS: Mapping[str, tuple[str, ...]] = {
    "open_interest": ("open_interest",),
    "taker_volume": ("taker_buy_volume",),
    "funding": ("funding_rate",),
}
"""The columns each series kind must carry, keyed by its canonical name.

Only the values strategies actually read are required. A source that also
stores companions -- ``open_interest_value``, the candle ``volume`` a taker
file repeats, ``taker_buy_quote_volume`` -- keeps them, because dropping data
a strategy might read is a decision the loader has no standing to make.
"""

MARKET_SERIES_KINDS = tuple(MARKET_SERIES_VALUE_COLUMNS)
_EVENT_SERIES_KINDS = frozenset({"funding"})


def _require_series_kind(kind: object) -> str:
    if kind not in MARKET_SERIES_VALUE_COLUMNS:
        kinds = ", ".join(MARKET_SERIES_KINDS)
        raise SpecValidationError(f"market series kind must be one of: {kinds}")
    return str(kind)


def empty_market_series_frame(kind: str) -> pd.DataFrame:
    """Return the canonical empty view for one series kind."""

    columns = ("date", *MARKET_SERIES_VALUE_COLUMNS[_require_series_kind(kind)])
    result = pd.DataFrame(columns=list(columns))
    result["date"] = pd.to_datetime(result["date"], utc=True)
    for name in columns[1:]:
        result[name] = result[name].astype("float64")
    result.index = pd.DatetimeIndex(result["date"])
    result.index.name = None
    return result


def validate_market_series_frame(
    frame: pd.DataFrame,
    *,
    kind: str,
    timeframe: timedelta,
) -> pd.DataFrame:
    """Validate non-price observations for one instrument and timeframe label.

    Interval kinds require timestamp spacing in whole declared timeframes.
    Funding is an event kind, so its timeframe identifies the reader path but
    does not constrain exchange-defined settlement cadence. Gaps are left alone
    for either timing model: inventing a row would hand a strategy or artifact a
    number no exchange ever published.
    """

    canonical_kind = _require_series_kind(kind)
    required = MARKET_SERIES_VALUE_COLUMNS[canonical_kind]
    require_positive_timeframe(timeframe, "market series timeframe")
    if not isinstance(frame, pd.DataFrame):
        raise SpecValidationError("market series must be a pandas DataFrame")
    if any(type(name) is not str for name in frame.columns):
        raise SpecValidationError("market series column names must be exact strings")
    if not frame.columns.is_unique:
        raise SpecValidationError("market series columns must be unique")
    if "date" not in frame.columns:
        raise SpecValidationError("market series requires column: date")
    missing = [name for name in required if name not in frame.columns]
    if missing:
        raise SpecValidationError(f"market series requires column: {missing[0]}")

    result = frame.copy(deep=False)
    try:
        dates = parse_dates(result["date"])
    except (TypeError, ValueError) as exc:
        raise SpecValidationError("market series date must contain UTC timestamps") from exc
    if dates.isna().any():
        raise SpecValidationError("market series date must not contain missing values")
    if dates.dt.tz is None:
        raise SpecValidationError("market series date must contain UTC timestamps")
    dates = dates.dt.tz_convert("UTC")
    index = pd.DatetimeIndex(dates)
    if not index.is_monotonic_increasing or not index.is_unique:
        raise SpecValidationError("market series dates must be strictly ascending and unique")
    # Spacing rather than an epoch anchor: a gap is legal, so what identifies a
    # frame as belonging to this timeframe is that every step is a whole number
    # of intervals. That holds without assuming the series starts on an
    # epoch-aligned boundary, which is a property of the exchange's day rather
    # than of this contract.
    #
    # It catches spacing finer than the declared timeframe and spacing offset
    # from it. It cannot catch the opposite -- a 4h file declared as 1h passes,
    # because every 4h step is a whole number of hours -- and no check here
    # could, since a sparse 1h series is indistinguishable from a dense 4h one
    # by spacing alone and gaps are legal by contract. Requiring some step to
    # equal the timeframe would decide that ambiguity by rejecting valid sparse
    # data. What guards the coarser-than-declared case instead is provenance:
    # the timeframe comes from the filename and the manifest records it.
    if canonical_kind not in _EVENT_SERIES_KINDS and len(index) > 1:
        steps = index[1:] - index[:-1]
        if (steps % pd.Timedelta(timeframe) != pd.Timedelta(0)).any():
            raise SpecValidationError(
                "market series dates must be spaced by whole series timeframes"
            )

    for name in required:
        values = result[name]
        if (
            not is_numeric_dtype(values.dtype)
            or is_bool_dtype(values.dtype)
            or (len(values) and not np.isfinite(values.to_numpy()).all())
        ):
            raise SpecValidationError(f"market series {name} must contain finite numbers")
        # Interval sources publish a real zero -- a missing snapshot may be
        # recorded as 0, and a quiet interval genuinely has no taker buys -- so
        # zero is a value, not an error. Negative is not valid for those kinds;
        # funding events are signed because either side can pay.
        if canonical_kind not in _EVENT_SERIES_KINDS and (values < 0).any():
            raise SpecValidationError(f"market series {name} must not be negative")

    result["date"] = dates
    result.index = index
    result.index.name = None
    return result


def _isoformat_dates(index: pd.Index) -> list[str]:
    """``Timestamp.isoformat()`` of every stamp, spelled the same way.

    Whole-second UTC stamps -- every exchange series -- are formatted as one
    array; anything else is formatted one stamp at a time as before.
    """

    if isinstance(index, pd.DatetimeIndex) and str(index.tz) == "UTC" and len(index):
        nanoseconds = index.as_unit("ns").asi8
        if not (nanoseconds % 1_000_000_000).any():
            seconds = (nanoseconds // 1_000_000_000).astype("datetime64[s]")
            return [text + "+00:00" for text in np.datetime_as_string(seconds, unit="s").tolist()]
    return [timestamp.isoformat() for timestamp in index]


@dataclass(frozen=True, eq=False)
class MarketSeriesFrame:
    """Validated non-price observations for one instrument, kind, and timeframe.

    Interval kinds use ``timeframe`` as their observation duration. Event kinds
    retain it as source identity without claiming their timestamps follow that
    cadence.

    ``eq=False`` because the default dataclass comparison would compare the
    observations DataFrame, which has no truth value. Value equality is not
    offered in its place -- ``CandleFrame`` earns its by comparing canonical
    bytes, and nothing here needs that yet -- so two frames over identical
    observations are distinct. ``fingerprint()`` is what compares content.
    """

    instrument_id: str
    kind: str
    timeframe: timedelta
    observations: pd.DataFrame

    def __post_init__(self) -> None:
        _require_nonempty_string(self.instrument_id, "market series instrument_id")
        object.__setattr__(self, "kind", _require_series_kind(self.kind))
        require_positive_timeframe(self.timeframe, "market series timeframe")
        object.__setattr__(
            self,
            "observations",
            validate_market_series_frame(
                self.observations,
                kind=self.kind,
                timeframe=self.timeframe,
            ),
        )

    def fingerprint(self) -> str:
        """Return a deterministic fingerprint of the normalized series.

        A run's result depends on the values in this file as much as on its
        candles, so the artifact needs something that attests them. Only the
        columns the contract requires are covered: a companion column no
        strategy reads cannot change a result, and including it would make the
        fingerprint depend on how much the source happened to ship.
        """

        required = MARKET_SERIES_VALUE_COLUMNS[self.kind]
        payload = {
            "instrument_id": self.instrument_id,
            "kind": self.kind,
            "timeframe_microseconds": int(self.timeframe / timedelta(microseconds=1)),
            "dates": _isoformat_dates(self.observations.index),
            "values": {
                name: self.observations[name].astype("float64").tolist() for name in required
            },
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    def visible_through(self, as_of: datetime) -> pd.DataFrame:
        """Return the rows knowable at ``as_of`` under this kind's timing model."""

        cutoff = pd.Timestamp(require_utc_datetime(as_of, "market series read as_of"))
        index = self.observations.index
        if self.kind in _EVENT_SERIES_KINDS:
            stop = int(index.searchsorted(cutoff, side="right"))
            return self.observations.iloc[:stop].copy(deep=False)
        try:
            latest_open = (cutoff - pd.Timedelta(self.timeframe)).as_unit(index.unit, round_ok=True)
        except (pd.errors.OutOfBoundsDatetime, OverflowError, ValueError):
            # An empty slice of this frame, not the canonical empty view: the
            # companion columns the source shipped stay readable either way.
            return self.observations.iloc[:0].copy(deep=False)
        stop = int(index.searchsorted(latest_open, side="right"))
        return self.observations.iloc[:stop].copy(deep=False)


class MarketSeriesReader(Protocol):
    """Read validated non-price series without exposing source or cache lifecycle.

    ``None`` reports that this reader has no such series at all, which is a
    different answer from an empty frame: the series exists and no interval of
    it has ended yet.
    """

    def read_series(
        self,
        instrument_id: str,
        kind: str,
        timeframe: timedelta,
        *,
        as_of: datetime,
    ) -> pd.DataFrame | None: ...


class InMemoryMarketSeriesReader:
    """Deterministic series reader for bounded runs and contract tests."""

    def __init__(self, series: Iterable[MarketSeriesFrame] = ()) -> None:
        self._series: dict[tuple[str, str, timedelta], MarketSeriesFrame] = {}
        for frame in series:
            if not isinstance(frame, MarketSeriesFrame):
                raise SpecValidationError(
                    "market series reader frames must be MarketSeriesFrame instances"
                )
            key = (frame.instrument_id, frame.kind, frame.timeframe)
            # Two spellings of one duration -- 60m and 1h -- are one key here,
            # so a caller that supplied both would have one silently answer
            # every read while the other vanished without a trace.
            if key in self._series:
                raise SpecValidationError(
                    f"market series {frame.kind} for {frame.instrument_id} at "
                    f"{format_timeframe(frame.timeframe)} is declared twice"
                )
            self._series[key] = frame

    def read_series(
        self,
        instrument_id: str,
        kind: str,
        timeframe: timedelta,
        *,
        as_of: datetime,
    ) -> pd.DataFrame | None:
        frame = self._series.get((instrument_id, _require_series_kind(kind), timeframe))
        if frame is None:
            return None
        return frame.visible_through(as_of)

    def fingerprints(self) -> dict[str, str]:
        """Return one fingerprint per held series, keyed by what identifies it."""

        return {
            f"{instrument_id}:{kind}:{format_timeframe(timeframe)}": frame.fingerprint()
            for (instrument_id, kind, timeframe), frame in sorted(self._series.items())
        }


__all__ = [
    "MARKET_SERIES_KINDS",
    "MARKET_SERIES_VALUE_COLUMNS",
    "InMemoryMarketSeriesReader",
    "MarketSeriesFrame",
    "MarketSeriesReader",
    "empty_market_series_frame",
    "validate_market_series_frame",
]

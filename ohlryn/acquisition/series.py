"""Publishing derivative series into the layout their readers already own."""

from __future__ import annotations

import os
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import numpy as np
import pandas as pd

from ohlryn.acquisition.availability import AvailabilityBoundary
from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.acquisition.result import SeriesAcquisitionResult, UnavailableSegment
from ohlryn.backtest.engine.data import resolve_series_file
from ohlryn.data import parse_timeframe, validate_market_series_frame

_SERIES_KINDS: dict[str, tuple[str, str]] = {
    "oi": ("open_interest", "open_interest"),
    "taker_volume": ("taker_volume", "taker_buy_volume"),
    "funding_rate": ("funding", "funding_rate"),
}
_SERIES_COMPANIONS: dict[str, tuple[str, ...]] = {
    "oi": ("open_interest_value",),
    "taker_volume": ("volume", "taker_buy_quote_volume"),
    "funding_rate": (),
}


def _kind_contract(kind: str) -> tuple[str, str]:
    try:
        return _SERIES_KINDS[kind]
    except KeyError as exc:
        supported = ", ".join(_SERIES_KINDS)
        raise AcquisitionError(f"derivative series kind must be one of: {supported}") from exc


def resolve_series_destination(
    pair: str,
    timeframe: str,
    kind: str,
    *,
    data_dir: Path,
    venue: str,
) -> Path:
    """Return exactly the path the backtest reader opens for this series."""

    _kind_contract(kind)
    return resolve_series_file(
        pair,
        timeframe,
        kind,
        data_dir=Path(data_dir),
        exchange=venue,
    )


def empty_series_frame(kind: str) -> pd.DataFrame:
    """Return the minimal canonical empty frame for one derivative series."""

    _, value_column = _kind_contract(kind)
    return pd.DataFrame(
        {
            "date": pd.Series(dtype="datetime64[ns, UTC]"),
            value_column: pd.Series(dtype="float64"),
        }
    )


def canonical_series_frame(
    frame: pd.DataFrame,
    *,
    kind: str,
    timeframe: str,
) -> pd.DataFrame:
    """Normalize and validate a source frame without dropping companion values."""

    market_kind, value_column = _kind_contract(kind)
    step = parse_timeframe(timeframe)
    if not isinstance(frame, pd.DataFrame):
        raise AcquisitionError("derivative series must be a pandas DataFrame")
    if "date" not in frame.columns:
        raise AcquisitionError("derivative series requires column: date")
    if value_column not in frame.columns:
        raise AcquisitionError(f"derivative series requires column: {value_column}")
    if any(type(name) is not str for name in frame.columns) or not frame.columns.is_unique:
        raise AcquisitionError("derivative series columns must be unique exact strings")

    result = frame.copy(deep=True)
    try:
        dates = pd.to_datetime(result["date"])
    except (TypeError, ValueError) as exc:
        raise AcquisitionError("derivative series date must contain UTC timestamps") from exc
    if dates.isna().any() or dates.dt.tz is None:
        raise AcquisitionError("derivative series date must contain UTC timestamps")
    result["date"] = dates.dt.tz_convert("UTC")
    try:
        result[value_column] = pd.to_numeric(result[value_column], errors="raise").astype("float64")
    except (TypeError, ValueError) as exc:
        raise AcquisitionError(
            f"derivative series {value_column} must contain finite numbers"
        ) from exc
    for companion in _SERIES_COMPANIONS[kind]:
        if companion not in result:
            continue
        try:
            result[companion] = pd.to_numeric(result[companion], errors="raise").astype("float64")
        except (TypeError, ValueError) as exc:
            raise AcquisitionError(
                f"derivative series {companion} must contain finite numbers"
            ) from exc
        # Companion columns are optional in the reader contract and legacy
        # files may not carry them. Merging a richer new row therefore leaves
        # truthful nulls on old rows; only values a source actually supplied
        # must be finite and non-negative.
        values = result[companion].dropna()
        if (len(values) and not np.isfinite(values.to_numpy()).all()) or (values < 0).any():
            raise AcquisitionError(
                f"derivative series {companion} must contain finite non-negative numbers"
            )
    result = result.sort_values("date", kind="stable")
    result = result.drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)

    try:
        validated = validate_market_series_frame(
            result,
            kind=market_kind,
            timeframe=step,
        )
    except ValueError as exc:
        raise AcquisitionError(f"acquired {kind} series is not canonical: {exc}") from exc
    return validated.reset_index(drop=True)


def read_stored_series(path: Path, *, kind: str, timeframe: str) -> pd.DataFrame:
    """Read and validate the existing file, or return an empty view if absent."""

    if not path.exists():
        return empty_series_frame(kind)
    try:
        frame = pd.read_feather(path)
    except (OSError, ValueError) as exc:
        raise AcquisitionError(f"cannot read stored derivative series {path}: {exc}") from exc
    return canonical_series_frame(frame, kind=kind, timeframe=timeframe)


def series_resume_point(
    stored: pd.DataFrame,
    requested_start: datetime,
    *,
    incremental: bool,
) -> datetime:
    """Choose between an explicit backfill and a cheap periodic refresh.

    A requested start before the first stored observation is ambiguous: it can
    mean "backfill this older window", or it can be the stable lower bound a
    scheduler supplies on every refresh.  The caller must state which operation
    it is performing.  Incremental acquisition trusts the already-published
    prefix and resumes at the latest observation; a backfill honours the older
    start and merges the overlap away.
    """

    start = _as_utc(requested_start)
    if stored.empty:
        return start
    first = stored["date"].min().to_pydatetime()
    latest = stored["date"].max().to_pydatetime()
    if not incremental and start < first:
        return start
    return max(start, latest)


def merge_series(
    frames: Iterable[pd.DataFrame],
    *,
    kind: str,
    timeframe: str,
) -> pd.DataFrame:
    """Merge statements by timestamp, with the later source winning."""

    populated = [frame for frame in frames if not frame.empty]
    if not populated:
        return empty_series_frame(kind)
    return canonical_series_frame(
        pd.concat(populated, ignore_index=True),
        kind=kind,
        timeframe=timeframe,
    )


def write_series(frame: pd.DataFrame, path: Path, *, kind: str, timeframe: str) -> None:
    """Validate and atomically publish a derivative series, including empties."""

    canonical = canonical_series_frame(frame, kind=kind, timeframe=timeframe)
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f"{path.name}.{os.getpid()}.{uuid4().hex}.partial")
    try:
        canonical.to_feather(partial)
        partial.replace(path)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _visible_fetched(
    frame: pd.DataFrame,
    *,
    kind: str,
    timeframe: timedelta,
    start: datetime,
    end: datetime,
    as_of: datetime,
) -> pd.DataFrame:
    if frame.empty:
        return frame
    dates = frame["date"]
    in_window = (dates >= pd.Timestamp(start)) & (dates <= pd.Timestamp(end))
    # Funding rows are settlement events and become facts at their timestamp.
    # OI and taker rows describe [date, date + timeframe) and only become facts
    # after the interval closes.
    closed = dates <= pd.Timestamp(as_of)
    if kind != "funding_rate":
        closed = dates + timeframe <= pd.Timestamp(as_of)
    return frame.loc[in_window & closed].reset_index(drop=True)


def _gaps_within(
    frame: pd.DataFrame,
    *,
    timeframe: timedelta,
    start: datetime,
    end: datetime,
) -> tuple[tuple[datetime, datetime], ...]:
    inside = frame[(frame["date"] >= pd.Timestamp(start)) & (frame["date"] <= pd.Timestamp(end))]
    if len(inside) < 2:
        return ()
    dates = pd.DatetimeIndex(inside["date"])
    step = pd.Timedelta(timeframe)
    gaps: list[tuple[datetime, datetime]] = []
    for position in ((dates[1:] - dates[:-1]) > step).nonzero()[0]:
        gaps.append(
            (
                (dates[position] + step).to_pydatetime(),
                (dates[position + 1] - step).to_pydatetime(),
            )
        )
    return tuple(gaps)


def _leading_shortfall(
    frame: pd.DataFrame,
    *,
    timeframe: timedelta,
    start: datetime,
    end: datetime,
    as_of: datetime,
) -> tuple[datetime, datetime] | None:
    """Name a requested closed prefix that no interval observation attests."""

    closed_cutoff = min(end, as_of - timeframe)
    if closed_cutoff < start:
        return None
    last_closed_start = start + timeframe * int((closed_cutoff - start) // timeframe)
    inside = frame[(frame["date"] >= pd.Timestamp(start)) & (frame["date"] <= pd.Timestamp(end))]
    if inside.empty:
        return (start, last_closed_start)
    earliest = inside["date"].min().to_pydatetime()
    last_missing = min(earliest - timeframe, last_closed_start)
    return None if last_missing < start else (start, last_missing)


def _trailing_shortfall(
    frame: pd.DataFrame,
    *,
    timeframe: timedelta,
    start: datetime,
    end: datetime,
    as_of: datetime,
) -> tuple[datetime, datetime] | None:
    """Name closed interval slots after the final observation in the window."""

    closed_cutoff = min(end, as_of - timeframe)
    if closed_cutoff < start:
        return None
    inside = frame[
        (frame["date"] >= pd.Timestamp(start)) & (frame["date"] <= pd.Timestamp(closed_cutoff))
    ]
    # The leading shortfall owns the whole closed window when nothing arrived.
    if inside.empty:
        return None
    first_missing = inside["date"].max().to_pydatetime() + timeframe
    if first_missing > closed_cutoff:
        return None
    last_missing = first_missing + timeframe * int((closed_cutoff - first_missing) // timeframe)
    return (first_missing, last_missing)


def publish_series(
    *,
    pair: str,
    timeframe: str,
    kind: str,
    start: datetime,
    end: datetime,
    data_dir: Path,
    venue: str,
    frames: Iterable[pd.DataFrame],
    unavailable_segments: tuple[UnavailableSegment, ...] = (),
    availability: AvailabilityBoundary | None = None,
    as_of: datetime | None = None,
) -> SeriesAcquisitionResult:
    """Merge fetched observations with disk and publish the truthful result."""

    step = parse_timeframe(timeframe)
    window_start = _as_utc(start)
    window_end = _as_utc(end)
    moment = _as_utc(datetime.now(tz=UTC) if as_of is None else as_of)
    if window_end < window_start:
        raise AcquisitionError("acquisition window ends before it starts")
    coverage_start = window_start if availability is None else availability.clamp(window_start)

    destination = resolve_series_destination(
        pair,
        timeframe,
        kind,
        data_dir=data_dir,
        venue=venue,
    )
    existed = destination.exists()
    stored = read_stored_series(destination, kind=kind, timeframe=timeframe)
    fetched = merge_series(frames, kind=kind, timeframe=timeframe)
    visible = _visible_fetched(
        fetched,
        kind=kind,
        timeframe=step,
        start=coverage_start,
        end=window_end,
        as_of=moment,
    )
    acquired = merge_series([stored, visible], kind=kind, timeframe=timeframe)

    # Funding cadence is exchange- and symbol-specific. Inferring an 8h gap
    # merely because the current filename says 8h would invent settlements.
    remaining_gaps: tuple[tuple[datetime, datetime], ...] = ()
    if kind != "funding_rate":
        closed_cutoff = min(window_end, moment - step)
        interior_gaps = _gaps_within(
            acquired,
            timeframe=step,
            start=coverage_start,
            end=closed_cutoff,
        )
        shortfall = _leading_shortfall(
            acquired,
            timeframe=step,
            start=coverage_start,
            end=window_end,
            as_of=moment,
        )
        trailing = _trailing_shortfall(
            acquired,
            timeframe=step,
            start=coverage_start,
            end=window_end,
            as_of=moment,
        )
        remaining_gaps = tuple(
            gap for gap in (shortfall, *interior_gaps, trailing) if gap is not None
        )

    # A zero-row file attests a successful empty answer. If the run instead
    # failed or left a closed interval gap, publishing the same bytes would
    # make a later reader mistake failure for that legitimate empty answer.
    publishable = not acquired.empty or (not unavailable_segments and not remaining_gaps)
    written = publishable and (not existed or not acquired.equals(stored))
    if written:
        write_series(acquired, destination, kind=kind, timeframe=timeframe)
    return SeriesAcquisitionResult(
        path=destination,
        frame=acquired,
        written=written,
        unavailable_segments=unavailable_segments,
        remaining_gaps=remaining_gaps,
        availability=availability,
    )


__all__ = [
    "canonical_series_frame",
    "empty_series_frame",
    "merge_series",
    "publish_series",
    "read_stored_series",
    "resolve_series_destination",
    "write_series",
]

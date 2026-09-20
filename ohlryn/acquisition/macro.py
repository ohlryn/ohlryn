"""Publishing macro series into the layout their readers already own.

The sibling of ``acquisition.series``, and deliberately shorter. That module
spends most of itself naming what is missing -- leading, interior and trailing
shortfalls against a cadence -- because an exchange publishes one interval
observation per interval and a hole is evidence of a failed fetch. A published
macro calendar has no such promise: it skips weekends and holidays, moves for
a bank holiday, and revises months later. Inferring a gap from spacing here
would report a shortfall every weekend, so completeness is reported by what the
source said rather than by what the spacing implies.

What this module does own is the revision. A restated observation arrives with
the same date and a later release date, and the later statement wins -- both
columns together, so a value never keeps a release date that belonged to the
figure it replaced.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

import pandas as pd

from ohlryn._validation import SpecValidationError
from ohlryn.acquisition._publish import atomic_write_frame, resume_point
from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.acquisition.result import SeriesAcquisitionResult, UnavailableSegment
from ohlryn.backtest.engine.data import resolve_macro_series_file
from ohlryn.data import MacroSeries, empty_macro_series_frame, validate_macro_series_frame


def canonical_macro_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Normalize and validate acquired macro observations."""

    if not isinstance(frame, pd.DataFrame):
        raise AcquisitionError("macro series must be a pandas DataFrame")
    for column in ("date", "value", "released_date", "release_attested"):
        if column not in frame.columns:
            raise AcquisitionError(f"macro series requires column: {column}")

    result = frame.copy(deep=True)
    try:
        result["value"] = pd.to_numeric(result["value"], errors="raise").astype("float64")
    except (TypeError, ValueError) as exc:
        raise AcquisitionError("macro series value must contain finite numbers") from exc
    # Attested last so it survives the de-duplication: a stated publication day
    # beats a floor for the same observation no matter which statement is newer.
    result["release_attested"] = result["release_attested"].astype("bool")
    result = result.sort_values(["date", "release_attested"], kind="stable")
    result = result.drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)

    try:
        validated = validate_macro_series_frame(result)
    except SpecValidationError as exc:
        raise AcquisitionError(f"acquired macro series is not canonical: {exc}") from exc
    return validated.reset_index(drop=True)


def read_stored_macro_series(path: Path) -> pd.DataFrame:
    """Read and validate the existing file, or return an empty view if absent.

    Acquisition's own read, and no part of the reading path. It answers with
    every row and applies no release gate, because merging a refresh into what
    is already stored has to see what is already stored. A run reads through
    ``load_macro_series``, which hands back a frame that wants an ``as_of``.
    """

    if not path.exists():
        return empty_macro_series_frame().reset_index(drop=True)
    try:
        frame = pd.read_feather(path)
    except (OSError, ValueError) as exc:
        raise AcquisitionError(f"cannot read stored macro series {path}: {exc}") from exc
    return canonical_macro_frame(frame)


def merge_macro_series(frames: Iterable[pd.DataFrame]) -> pd.DataFrame:
    """Merge statements by observation date, with the better statement winning.

    Better rather than later: a row whose publication day is stated beats one
    that only carries the floor, and among equals the later statement wins so a
    revision replaces what it revised.
    """

    populated = [frame for frame in frames if not frame.empty]
    if not populated:
        return empty_macro_series_frame().reset_index(drop=True)
    return canonical_macro_frame(pd.concat(populated, ignore_index=True))


def write_macro_series(frame: pd.DataFrame, path: Path) -> None:
    """Validate and atomically publish a macro series, including empties."""

    atomic_write_frame(canonical_macro_frame(frame), path)


def macro_resume_point(
    stored: pd.DataFrame,
    requested_start: datetime,
    *,
    incremental: bool,
) -> datetime:
    """Where an acquisition of this series resumes. See ``resume_point``."""

    return resume_point(stored, requested_start, incremental=incremental)


def publish_macro_series(
    *,
    series: MacroSeries,
    data_dir: Path,
    frames: Iterable[pd.DataFrame],
    unavailable_segments: tuple[UnavailableSegment, ...] = (),
) -> SeriesAcquisitionResult:
    """Merge fetched observations with disk and publish the truthful result."""

    destination = resolve_macro_series_file(series, data_dir=Path(data_dir))
    existed = destination.exists()
    stored = read_stored_macro_series(destination)
    acquired = merge_macro_series([stored, merge_macro_series(frames)])

    # A zero-row file attests a successful empty answer. Publishing those same
    # bytes after a failed run would make a later reader mistake the failure
    # for that legitimate answer.
    publishable = not acquired.empty or not unavailable_segments
    written = publishable and (not existed or not acquired.equals(stored))
    if written:
        write_macro_series(acquired, destination)
    return SeriesAcquisitionResult(
        path=destination,
        frame=acquired,
        written=written,
        unavailable_segments=unavailable_segments,
    )


__all__ = [
    "canonical_macro_frame",
    "macro_resume_point",
    "merge_macro_series",
    "publish_macro_series",
    "read_stored_macro_series",
    "write_macro_series",
]

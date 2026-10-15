"""Merging macro series into the layout their readers already own.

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
from ohlryn.acquisition._publish import resume_point
from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.backtest.data_paths import read_table
from ohlryn.backtest.engine.data import locate_macro_series_file, source_macro_series_file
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
        frame = read_table(path)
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


def macro_resume_point(
    stored: pd.DataFrame,
    requested_start: datetime,
    *,
    incremental: bool,
) -> datetime:
    """Where an acquisition of this series resumes. See ``resume_point``."""

    return resume_point(stored, requested_start, incremental=incremental)


def macro_destination(series: MacroSeries, *, data_dir: Path) -> Path:
    """Where a refresh writes a macro series: its source's own directory, as parquet.

    A series held only in the older ``macro/{SOURCE}_{CODE}-{cadence}.feather``
    layout is read from there, merged, and written here; readers then find
    this copy first, and the older one is left for ``ohlryn data legacy`` to
    report.
    """

    return source_macro_series_file(series, data_dir=Path(data_dir))


def read_stored_series(series: MacroSeries, *, data_dir: Path) -> pd.DataFrame:
    """What is stored of a series, from wherever a reader would find it."""

    return read_stored_macro_series(locate_macro_series_file(series, data_dir=Path(data_dir)))


__all__ = [
    "canonical_macro_frame",
    "macro_destination",
    "read_stored_series",
    "macro_resume_point",
    "merge_macro_series",
    "read_stored_macro_series",
]

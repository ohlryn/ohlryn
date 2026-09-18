"""Reading one ``data.binance.vision`` klines archive without assuming its format.

Two properties of these files are undeclared and have both changed over time.
Measured on 2026-08-09:

===================  ==========  ================
file                 header row  open-time unit
===================  ==========  ================
``futures/um`` 2021  absent      milliseconds
``futures/um`` 2023+ present     milliseconds
``spot`` ≤2024-12    absent      milliseconds
``spot`` 2025-01+    absent      **microseconds**
===================  ==========  ================

So neither property is a function of the market — both are a function of when
the file was published, and the published documentation states only the second
one ("The timestamp for SPOT Data from January 1st 2025 onwards will be in
microseconds"). A rule keyed on spot-versus-futures silently loses one candle
per file across the older futures range.

Both are therefore decided per file, and the unit is decided by *checking*
rather than by thresholding a magnitude: an archive names the span it covers,
so a candidate unit is accepted only when parsing under it puts every row
inside that span. The two candidates differ by a factor of a thousand, which
lands a mis-parse in 1970 or in the year 57,000 — never inside the span. That
makes the choice unique when it exists and a hard failure when it does not,
and a future unit change is one entry in the candidate list.
"""

from __future__ import annotations

import hashlib
import io
import re
import zipfile
from calendar import monthrange
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Final

import pandas as pd

from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.acquisition.store import CANDLE_COLUMNS, canonical_candle_frame

VISION_ROOT: Final = "https://data.binance.vision/data"

_EPOCH_UNITS: Final = ("ms", "us")
_CHECKSUM_DIGEST = re.compile(r"\A[0-9a-f]{64}\Z")


@dataclass(frozen=True, slots=True)
class ArchiveSegment:
    """One published archive file and the open-time span it declares."""

    url: str
    name: str
    start: datetime
    end: datetime

    @property
    def checksum_url(self) -> str:
        """The companion digest the archive publishes beside every zip."""

        return f"{self.url}.CHECKSUM"


def plan_archive_segments(
    *,
    symbol: str,
    interval: str,
    market_segment: str,
    start: date,
    end: date,
) -> tuple[ArchiveSegment, ...]:
    """Cover ``[start, end]`` with monthly files where a whole month fits.

    Monthly files are one request instead of thirty for the same rows, so a
    partial month at either edge is the only place daily files are used.
    """

    if end < start:
        return ()
    segments: list[ArchiveSegment] = []
    current = start
    while current <= end:
        month_end = date(current.year, current.month, monthrange(current.year, current.month)[1])
        if current.day == 1 and month_end <= end:
            segments.append(_monthly_segment(symbol, interval, market_segment, current))
            current = _next_month(current)
        else:
            segments.append(_daily_segment(symbol, interval, market_segment, current))
            current += timedelta(days=1)
    return tuple(segments)


def _next_month(value: date) -> date:
    if value.month == 12:
        return date(value.year + 1, 1, 1)
    return date(value.year, value.month + 1, 1)


def _monthly_segment(
    symbol: str,
    interval: str,
    market_segment: str,
    month_start: date,
) -> ArchiveSegment:
    name = f"{symbol}-{interval}-{month_start.year}-{month_start.month:02d}.zip"
    return ArchiveSegment(
        url=f"{VISION_ROOT}/{market_segment}/monthly/klines/{symbol}/{interval}/{name}",
        name=name,
        start=datetime.combine(month_start, datetime.min.time(), tzinfo=UTC),
        end=datetime.combine(_next_month(month_start), datetime.min.time(), tzinfo=UTC),
    )


def _daily_segment(
    symbol: str,
    interval: str,
    market_segment: str,
    day: date,
) -> ArchiveSegment:
    name = f"{symbol}-{interval}-{day.isoformat()}.zip"
    return ArchiveSegment(
        url=f"{VISION_ROOT}/{market_segment}/daily/klines/{symbol}/{interval}/{name}",
        name=name,
        start=datetime.combine(day, datetime.min.time(), tzinfo=UTC),
        end=datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=UTC),
    )


def verify_checksum(payload: bytes, checksum_body: bytes, *, name: str) -> None:
    """Check a downloaded archive against the digest published beside it.

    The archive republishes corrected files, and a run's ``data_fingerprints``
    attest that some bytes were the input without attesting that those bytes
    were the right ones. This is the only place that difference can still be
    caught.
    """

    expected = _parse_checksum(checksum_body, name=name)
    actual = hashlib.sha256(payload).hexdigest()
    if actual != expected:
        raise AcquisitionError(
            f"archive {name} does not match its published checksum "
            f"(expected {expected}, got {actual})"
        )


def _parse_checksum(checksum_body: bytes, *, name: str) -> str:
    """Read the digest out of a ``.CHECKSUM`` body.

    The published form is ``<sha256>  <filename>``, with a trailing newline on
    some files and not on others, so the body is split on bytes first. Only
    the digest field is decoded — the filename may be non-ASCII (e.g. CJK
    symbols) and this function has no claim to make about it.
    """

    fields = checksum_body.split()
    if not fields:
        raise AcquisitionError(f"checksum for {name} does not state a sha256 digest")
    try:
        digest = fields[0].decode("ascii").lower()
    except UnicodeDecodeError as exc:
        raise AcquisitionError(f"checksum for {name} does not state a sha256 digest") from exc
    if not _CHECKSUM_DIGEST.fullmatch(digest):
        raise AcquisitionError(f"checksum for {name} does not state a sha256 digest")
    return digest


def read_archive_frame(
    payload: bytes,
    *,
    segment: ArchiveSegment,
    timeframe: timedelta,
) -> pd.DataFrame:
    """Decode one archive zip into the canonical candle frame."""

    rows = _read_member(payload, name=segment.name)
    frame = _read_klines_csv(rows, name=segment.name)
    unit = _resolve_epoch_unit(frame["date"], segment=segment, timeframe=timeframe)
    frame["date"] = pd.to_datetime(frame["date"], unit=unit, utc=True)
    return canonical_candle_frame(frame)


def _read_member(payload: bytes, *, name: str) -> bytes:
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            members = archive.namelist()
            if len(members) != 1:
                raise AcquisitionError(f"archive {name} must contain exactly one member")
            return archive.read(members[0])
    except (zipfile.BadZipFile, OSError) as exc:
        raise AcquisitionError(f"cannot open archive {name}: {exc}") from exc


def _read_klines_csv(rows: bytes, *, name: str) -> pd.DataFrame:
    """Read the six leading kline columns, header row or not."""

    header = 0 if _starts_with_header_row(rows, name=name) else None
    try:
        frame = pd.read_csv(io.BytesIO(rows), usecols=list(range(6)), header=header)
    except ValueError as exc:
        raise AcquisitionError(f"cannot read the klines table in {name}: {exc}") from exc
    if frame.shape[1] != len(CANDLE_COLUMNS):
        raise AcquisitionError(f"klines table in {name} has fewer than six columns")
    frame.columns = pd.Index(CANDLE_COLUMNS)
    try:
        frame["date"] = pd.to_numeric(frame["date"], errors="raise").astype("int64")
    except (TypeError, ValueError) as exc:
        raise AcquisitionError(f"open times in {name} are not whole numbers: {exc}") from exc
    return frame


def _starts_with_header_row(rows: bytes, *, name: str) -> bool:
    """Decide whether the first line names the columns or is already a candle."""

    line = rows.partition(b"\n")[0]
    first_field = line.split(b",", 1)[0].strip()
    if not first_field:
        raise AcquisitionError(f"klines table in {name} is empty")
    return not first_field.isdigit()


def _resolve_epoch_unit(
    open_times: pd.Series,
    *,
    segment: ArchiveSegment,
    timeframe: timedelta,
) -> str:
    """Pick the epoch unit under which every row falls inside the declared span.

    The span is widened by one timeframe on each side because a file is grouped
    by the open time of its candles, and a coarse candle can sit against either
    edge. That slack is irrelevant to the decision itself: the wrong unit is
    off by a factor of a thousand.
    """

    lower = pd.Timestamp(segment.start - timeframe)
    upper = pd.Timestamp(segment.end + timeframe)
    matches = []
    for unit in _EPOCH_UNITS:
        try:
            parsed = pd.to_datetime(open_times, unit=unit, utc=True)
        except (ValueError, OverflowError):
            continue
        if parsed.min() >= lower and parsed.max() < upper:
            matches.append(unit)
    if len(matches) == 1:
        return matches[0]
    sample = "no rows" if open_times.empty else str(open_times.iloc[0])
    if not matches:
        raise AcquisitionError(
            f"open times in {segment.name} (first value {sample}) do not fall inside "
            f"{segment.start.date()}..{segment.end.date()} under any known epoch unit"
        )
    raise AcquisitionError(
        f"open times in {segment.name} (first value {sample}) are ambiguous between "
        f"epoch units {', '.join(matches)}"
    )


__all__ = [
    "VISION_ROOT",
    "ArchiveSegment",
    "plan_archive_segments",
    "read_archive_frame",
    "verify_checksum",
]

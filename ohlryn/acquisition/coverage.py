"""Ensure a reference's closed candle window without re-downloading complete data.

This is a research acquisition entry point, independent of the live candle
cache. Stored history defines the reference's start when no earlier start was
requested; it is never an assertion about an instrument's listing date.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from ohlryn.acquisition.availability import AvailabilityBoundary
from ohlryn.acquisition.pipeline import as_utc
from ohlryn.acquisition.result import CandleAcquisitionResult
from ohlryn.acquisition.store import (
    drop_forming_candles,
    find_gaps,
    read_stored_candles,
    resolve_candle_destination,
)
from ohlryn.data import parse_timeframe


def ensure_candle_coverage(
    pair, timeframe, *, data_dir: Path, venue: str, as_of: datetime, start=None, download=None
) -> CandleAcquisitionResult:
    """Return validated closed data, acquiring only its missing open-time spans.

    ``start=None`` uses the first stored candle, or 2017-01-01 for a new series;
    source availability/leading-shortfall evidence owns any later initial bound.
    HTTP/API exceptions propagate and incomplete acquisition stays incomplete.
    """
    step = parse_timeframe(timeframe)
    moment = as_utc(as_of)
    last_open = (
        datetime.fromtimestamp(
            moment.timestamp() // step.total_seconds() * step.total_seconds(), UTC
        )
        - step
    )
    path = resolve_candle_destination(pair, timeframe, data_dir=data_dir, venue=venue)
    stored = drop_forming_candles(read_stored_candles(path), step, as_of=moment)
    first = (
        (
            stored["date"].min().to_pydatetime()
            if not stored.empty
            else datetime(2017, 1, 1, tzinfo=UTC)
        )
        if start is None
        else as_utc(start)
    )
    observation = _read_candle_prefix_observation(
        path, pair=pair, timeframe=timeframe, venue=venue, stored=stored, step=step
    )
    availability = leading = None
    if observation is not None:
        boundary, observed_start, observed_end = observation
        if observed_start <= boundary.clamp(first) <= observed_end:
            availability = boundary
            leading = (boundary.clamp(first), observed_end)
            first = observed_end + step
    frame = stored.loc[(stored["date"] >= first) & (stored["date"] <= last_open)].reset_index(
        drop=True
    )
    gaps = _missing(frame, first, last_open, step)
    if not gaps:
        return CandleAcquisitionResult(
            path, frame, False, availability=availability, leading_shortfall=leading
        )
    if download is None:
        from ohlryn.acquisition import download_binance_candles, download_bybit_candles

        download = {"binance": download_binance_candles, "bybit": download_bybit_candles}[venue]
    written = False
    unavailable = []
    acquisition_gaps = []
    answered_spans = []
    confirmed_boundary = None
    first_stored = frame["date"].iloc[0].to_pydatetime() if not frame.empty else None
    # Bounded work: unresolved spans are returned, never omitted as success.
    for missing_start, missing_end in gaps[:50]:
        is_prefix = missing_start == first
        # Include the first stored candle when checking a missing prefix. An
        # archive/REST response ending just before that candle cannot prove
        # whether the empty span is a listing-day lead or lost history.
        request_end = first_stored if is_prefix and first_stored is not None else missing_end
        result = download(
            pair,
            timeframe,
            start=missing_start,
            end=request_end,
            data_dir=data_dir,
            venue=venue,
            as_of=moment,
        )
        written |= result.written
        unavailable.extend(result.unavailable_segments)
        acquisition_gaps.extend(result.remaining_gaps)
        if result.source_answered_gaps and not result.unavailable_segments:
            answered_spans.extend(result.remaining_gaps)
        if result.availability is not None:
            availability = result.availability
            if is_prefix:
                first = availability.clamp(first)
        if result.leading_shortfall is not None:
            leading = result.leading_shortfall
            # Only the acquisition source can attest a missing prefix.
            if is_prefix:
                first = leading[1] + step
                if result.complete:
                    confirmed_boundary = result.availability
    stored = drop_forming_candles(read_stored_candles(path), step, as_of=moment)
    frame = stored.loc[(stored["date"] >= first) & (stored["date"] <= last_open)].reset_index(
        drop=True
    )
    remaining = tuple(dict.fromkeys([*_missing(frame, first, last_open, step), *acquisition_gaps]))
    # A hole is attested only inside a span this run asked the source about and
    # that it answered empty; spans past the 50 requested stay unattested.
    answered = bool(remaining) and all(
        any(first <= low and high <= last for first, last in answered_spans)
        for low, high in remaining
    )
    if confirmed_boundary is not None and not frame.empty:
        first_open = frame["date"].min().to_pydatetime()
        if leading is not None and first_open == leading[1] + step:
            _write_candle_prefix_observation(
                path,
                pair=pair,
                timeframe=timeframe,
                venue=venue,
                boundary=confirmed_boundary,
                observed_start=leading[0],
                observed_end=leading[1],
                first_open=first_open,
            )
    return CandleAcquisitionResult(
        path,
        frame,
        written,
        tuple(unavailable),
        remaining,
        availability,
        leading,
        source_answered_gaps=answered,
    )


def _read_candle_prefix_observation(path, *, pair, timeframe, venue, stored, step):
    """Reuse a confirmed empty listing prefix while its first stored bar is unchanged."""
    import json

    if stored.empty:
        return None
    evidence_path = path.with_suffix(path.suffix + ".leading-observation.json")
    try:
        evidence = json.loads(evidence_path.read_text())
        boundary = AvailabilityBoundary(
            datetime.fromisoformat(evidence["available_from"]), evidence["source"]
        )
        observed_start = datetime.fromisoformat(evidence["observed_start"])
        observed_end = datetime.fromisoformat(evidence["observed_end"])
        first_open = datetime.fromisoformat(evidence["first_open"])
        if (
            evidence["pair"] == pair
            and evidence["timeframe"] == timeframe
            and evidence["venue"] == venue
            and all(
                value.tzinfo is not None for value in (observed_start, observed_end, first_open)
            )
            and boundary.available_from <= observed_start <= observed_end
            and first_open == observed_end + step
            and stored["date"].min().to_pydatetime() == first_open
        ):
            return boundary, observed_start, observed_end
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def _write_candle_prefix_observation(
    path, *, pair, timeframe, venue, boundary, observed_start, observed_end, first_open
):
    import json
    from tempfile import NamedTemporaryFile

    evidence_path = path.with_suffix(path.suffix + ".leading-observation.json")
    evidence = {
        "pair": pair,
        "timeframe": timeframe,
        "venue": venue,
        "available_from": boundary.available_from.isoformat(),
        "source": boundary.evidence,
        "observed_start": observed_start.isoformat(),
        "observed_end": observed_end.isoformat(),
        "first_open": first_open.isoformat(),
    }
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(evidence, stream)
        temporary.replace(evidence_path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _missing(frame, first, last_open, step):
    if first > last_open:
        return ()
    if frame.empty:
        return ((first, last_open),)
    gaps = list(find_gaps(frame, step))
    oldest, newest = frame["date"].min().to_pydatetime(), frame["date"].max().to_pydatetime()
    if oldest - step >= first:
        gaps.insert(0, (first, oldest - step))
    if newest < last_open:
        gaps.append((newest + step, last_open))
    return tuple(gaps)


def ensure_funding_coverage(
    pair,
    *,
    data_dir: Path,
    venue: str,
    start: datetime,
    end: datetime,
    as_of: datetime,
    download=None,
):
    """Attest an event-series window before trusting its stored prefix.

    A settlement row proves no intervening absence. Observation metadata names
    the successfully queried interval and the exact file it attests. An unknown
    or modified store is queried from the requested start in a clean staging
    directory, so a downloader's resume optimisation cannot skip unknown history.
    """
    import hashlib
    import json
    from tempfile import NamedTemporaryFile, TemporaryDirectory

    from ohlryn.acquisition.result import SeriesAcquisitionResult
    from ohlryn.acquisition.series import (
        merge_series,
        read_stored_series,
        resolve_series_destination,
        write_series,
    )

    start, end, moment = as_utc(start), as_utc(end), as_utc(as_of)
    if end < start or end > moment:
        raise ValueError("invalid-funding-observation-window")
    path = resolve_series_destination(pair, "8h", "funding_rate", data_dir=data_dir, venue=venue)
    stored = read_stored_series(path, kind="funding_rate", timeframe="8h")
    evidence_path = path.with_suffix(path.suffix + ".observation.json")
    trusted = None
    try:
        evidence = json.loads(evidence_path.read_text())
        if (
            # Evidence written earlier also carries ``schema_version: 1``,
            # which never decided anything and is not read.
            evidence["pair"] == pair
            and evidence["venue"] == venue
            and path.exists()
            and evidence["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
        ):
            first, through = (
                datetime.fromisoformat(evidence["start"]),
                datetime.fromisoformat(evidence["end"]),
            )
            if (
                first.tzinfo is not None
                and through.tzinfo is not None
                and first <= through <= moment
            ):
                trusted = (first, through)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    if trusted and trusted[0] <= start and trusted[1] >= end:
        return SeriesAcquisitionResult(path, stored, False)
    fetch_start = trusted[1] if trusted and trusted[0] <= start <= trusted[1] else start
    if download is None:
        from ohlryn.acquisition import download_binance_funding_rate, download_bybit_funding_rate

        download = {"binance": download_binance_funding_rate, "bybit": download_bybit_funding_rate}[
            venue
        ]
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="funding-observation-") as staging:
        result = download(
            pair,
            start=fetch_start,
            end=end,
            as_of=moment,
            data_dir=Path(staging),
            venue=venue,
            incremental=False,
        )
        if not result.complete:
            return SeriesAcquisitionResult(
                path,
                stored,
                False,
                result.unavailable_segments,
                result.remaining_gaps,
                result.availability,
            )
        # Replace precisely the observed window, including an attested empty
        # answer. Old unverified rows inside it must not survive that answer.
        outside = stored[(stored["date"] < fetch_start) | (stored["date"] > end)]
        observed = result.frame[
            (result.frame["date"] >= fetch_start) & (result.frame["date"] <= end)
        ]
        merged = merge_series([outside, observed], kind="funding_rate", timeframe="8h")
        write_series(merged, path, kind="funding_rate", timeframe="8h")
    observed_start = trusted[0] if trusted and trusted[0] <= start <= trusted[1] else start
    observed_end = max(end, trusted[1]) if trusted and start <= trusted[0] <= end else end
    evidence = {
        "pair": pair,
        "venue": venue,
        "start": observed_start.isoformat(),
        "end": observed_end.isoformat(),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(evidence, stream)
        temporary.replace(evidence_path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return SeriesAcquisitionResult(path, merged, True, availability=result.availability)

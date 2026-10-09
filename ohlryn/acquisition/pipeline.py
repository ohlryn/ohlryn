"""The venue-neutral shape of acquiring a candle series.

Every venue answers the same question — give me this instrument's candles over
this window — and differs only in how it is asked and what comes back. What is
the same for all of them lives here: where the run resumes, which holes are
this run's to close, when a candle is complete enough to store, and what the
result says about whatever did not arrive.

One rule here is not obvious and is the reason windowing is owned centrally
rather than per venue. When a request covers more candles than an endpoint will
return, **it truncates, and the direction differs by venue** (measured
2026-08-09):

- Binance honours ``startTime`` and returns the oldest candles of the window.
- Bybit returns the *newest* and drops the rest: a window of exactly 1000
  hourly candles comes back whole, and one candle wider comes back the same
  size with the **oldest candle missing**.

A cursor that advances past the newest candle it received is correct for the
first and catastrophic for the second — the page already ends at "now", so the
loop finishes having silently skipped the requested history. Rather than encode
which venue does which, callers declare the largest window their endpoint
answers completely and this module never asks for more than that. A venue with
no such ceiling declares ``None`` and is handed the range whole.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd

from ohlryn.acquisition.availability import AvailabilityBoundary
from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.acquisition.result import CandleAcquisitionResult, UnavailableSegment
from ohlryn.acquisition.store import (
    drop_forming_candles,
    empty_candle_frame,
    find_gaps,
    merge_candles,
    read_stored_candles,
    resolve_candle_destination,
    write_candles,
)
from ohlryn.data import parse_timeframe

logger = logging.getLogger(__name__)

# One round of gap filling that produces nothing ends the attempt; this bounds
# the rounds when each one keeps producing something.
GAP_FILL_ROUNDS = 2

# Gap filling is the one place this package could rate-limit itself out, so it
# is bounded twice: by the asked-for window, which caps how much any one gap can
# cost, and by this count, which caps how many are attempted per round. Anything
# past either bound stays in the result rather than being dropped quietly.
MAX_GAP_REQUESTS = 50

#: Reads one window of candles, inclusive of both ends, as a canonical frame.
RangeReader = Callable[[datetime, datetime], pd.DataFrame]


@dataclass(frozen=True, slots=True)
class BulkOutcome:
    """What a venue's bulk archive phase produced, and what it could not."""

    frames: list[pd.DataFrame] = field(default_factory=list)
    unavailable: tuple[UnavailableSegment, ...] = ()

    @property
    def covered_through(self) -> datetime | None:
        """The last open time the bulk phase actually delivered."""

        covered = [frame["date"].max() for frame in self.frames if not frame.empty]
        return max(covered).to_pydatetime() if covered else None


#: Reads whatever a venue publishes in bulk over a window. Not every venue has
#: one: only Binance publishes klines archives, so the others read entirely
#: over REST.
BulkPhase = Callable[[datetime, datetime], BulkOutcome]


def as_utc(value: datetime) -> datetime:
    """Read a bound as UTC, treating a naive one as already UTC."""

    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def acquire_candles(
    *,
    pair: str,
    timeframe: str,
    start: datetime,
    end: datetime,
    data_dir: Path,
    venue: str,
    read_range: RangeReader,
    max_candles_per_window: int | None,
    bulk: BulkPhase | None = None,
    availability: AvailabilityBoundary | None = None,
    as_of: datetime | None = None,
) -> CandleAcquisitionResult:
    """Acquire one series into the file the backtest loader will open.

    Existing candles are kept and merged with, never replaced wholesale, and
    the last stored candle is re-read so one written before it closed is
    corrected. Only candles whose interval has ended by ``as_of`` are stored.

    ``max_candles_per_window`` is the largest window the reader answers
    completely; ``None`` says the endpoint honours any window from its start.
    ``availability`` may move that start only when a public source states the
    instrument's boundary; without it, leading absence remains incomplete.
    """

    step = parse_timeframe(timeframe)
    moment = as_utc(datetime.now(tz=UTC) if as_of is None else as_of)
    requested_start = as_utc(start)
    window_end = as_utc(end)
    if window_end < requested_start:
        raise AcquisitionError("acquisition window ends before it starts")
    window_start = requested_start if availability is None else availability.clamp(requested_start)

    destination = resolve_candle_destination(pair, timeframe, data_dir=data_dir, venue=venue)
    stored = read_stored_candles(destination)
    fetch_from = resume_point(stored, window_start)
    rest_checked_listing_start = False

    if window_start > window_end:
        outcome = BulkOutcome()
        tail = empty_candle_frame()
    else:
        outcome = BulkOutcome() if bulk is None else bulk(fetch_from, min(window_end, moment))
        tail_from = _tail_start(outcome, fallback=fetch_from, timeframe=step)
        tail = _read_windows(
            read_range,
            start=tail_from,
            end=window_end,
            timeframe=step,
            max_candles_per_window=max_candles_per_window,
        )
        # Binance's daily archive can be absent on the listing day. A REST
        # query from the published onboard time still attests the empty part
        # of that day when it returns a candle later on the same UTC date.
        # Do not extend that inference across days: a later REST start may
        # instead be the endpoint's retention floor.
        rest_checked_listing_start = (
            availability is not None
            and window_start == availability.available_from
            and tail_from <= window_start
            and not tail.empty
            and tail["date"].iloc[0].date() == window_start.date()
        )

    # The visibility cut belongs to what was just fetched, not to what is
    # already stored. Applied to the merged frame it would read a stored candle
    # as still forming whenever ``as_of`` is older than that candle, and delete
    # it — so acquiring an early window would truncate the file back to it.
    fetched = drop_forming_candles(merge_candles([*outcome.frames, tail]), step, as_of=moment)
    acquired = merge_candles([stored, fetched])
    confirmed_empty_prefix_through: datetime | None = None
    bulk_leading = (
        None
        if availability is None or not outcome.frames or window_start > window_end
        else _leading_shortfall(acquired, (window_start, window_end), step)
    )
    if bulk_leading is not None:
        leading = _read_windows(
            read_range,
            start=bulk_leading[0],
            end=bulk_leading[1],
            timeframe=step,
            max_candles_per_window=max_candles_per_window,
        )
        leading = drop_forming_candles(leading, step, as_of=moment)
        acquired = merge_candles([acquired, leading])
        # A later bulk frame anchors the series, and the range reader has now
        # answered the whole prefix. Without both facts, a bulk source that
        # retained only a recent tail would look exactly like a genuine data
        # start and must remain incomplete.
        confirmed_empty_prefix_through = bulk_leading[1]
    interior_gaps: tuple[tuple[datetime, datetime], ...]
    gaps_answered = True
    if window_start > window_end:
        interior_gaps = ()
    else:
        acquired, interior_gaps, gaps_answered = fill_gaps(
            acquired,
            read_range=read_range,
            timeframe=step,
            max_candles_per_window=max_candles_per_window,
            # The source-available window, not the resume point: resuming late
            # is an optimisation, while a hole after source availability is
            # still this run's to close.
            window=(window_start, window_end),
            as_of=moment,
        )
    # A hole before the first candle is not a gap between two of them, so
    # ``find_gaps`` cannot see it. It is still the difference between "the
    # window arrived" and "the window began later than you asked" — which is
    # exactly what a retention floor produces, and reporting it complete would
    # hand back three days of a two-year request with a success code.
    shortfall = (
        None
        if window_start > window_end
        else _leading_shortfall(acquired, (window_start, window_end), step)
    )
    # A leading span bounded by an earlier candle is an interior hole of the
    # whole series: the gap pass asked about it. One before every candle is
    # not, and may be a retention floor.
    shortfall_asked = shortfall is not None and any(
        first <= shortfall[0] and shortfall[1] <= last for first, last in interior_gaps
    )
    interior_gaps = _gaps_after_leading_shortfall(interior_gaps, shortfall, step)
    observed_leading = (
        bulk is None
        or rest_checked_listing_start
        or (
            confirmed_empty_prefix_through is not None
            and shortfall is not None
            and shortfall[1] <= confirmed_empty_prefix_through
        )
    )
    has_candle_in_window = shortfall is None or shortfall[1] < window_end
    leading_shortfall = (
        shortfall
        if availability is not None and has_candle_in_window and observed_leading
        else None
    )
    remaining_gaps = (
        (shortfall, *interior_gaps)
        if shortfall is not None and leading_shortfall is None
        else interior_gaps
    )
    leading_unobserved = shortfall is not None and leading_shortfall is None
    gaps_answered = gaps_answered and (shortfall_asked or not leading_unobserved)

    written = False
    if not acquired.empty and not acquired.equals(stored):
        write_candles(acquired, destination)
        written = True
    return CandleAcquisitionResult(
        path=destination,
        frame=acquired,
        written=written,
        unavailable_segments=outcome.unavailable,
        remaining_gaps=remaining_gaps,
        leading_shortfall=leading_shortfall,
        availability=availability,
        source_answered_gaps=gaps_answered,
    )


def _leading_shortfall(
    frame: pd.DataFrame,
    window: tuple[datetime, datetime],
    timeframe: timedelta,
) -> tuple[datetime, datetime] | None:
    """The head of the requested window that no candle arrived for.

    A start that falls mid-candle is not a shortfall: asking from 00:30 for
    hourly candles is answered correctly by one opening at 01:00. Only a whole
    missing candle slot counts, which is what keeps this from reporting an
    inverted span for every off-grid request.
    """

    start, end = window
    dates = frame.loc[
        (frame["date"] >= pd.Timestamp(start)) & (frame["date"] <= pd.Timestamp(end)),
        "date",
    ]
    if dates.empty:
        return (start, end)
    earliest = dates.min().to_pydatetime()
    last_missing = min(earliest - timeframe, end)
    if last_missing < start:
        return None
    return (start, last_missing)


def _gaps_after_leading_shortfall(
    gaps: tuple[tuple[datetime, datetime], ...],
    leading_shortfall: tuple[datetime, datetime] | None,
    timeframe: timedelta,
) -> tuple[tuple[datetime, datetime], ...]:
    """Keep only gaps after the first candle in the requested window."""

    if leading_shortfall is None:
        return gaps
    first_candle = leading_shortfall[1] + timeframe
    return tuple(
        (max(first_missing, first_candle), last_missing)
        for first_missing, last_missing in gaps
        if last_missing >= first_candle
    )


def resume_point(stored: pd.DataFrame, requested_start: datetime) -> datetime:
    """Where to start asking, given what is already on disk.

    Resuming from the last stored candle is what makes a repeated download
    cheap, but resuming from it *unconditionally* means a request for older
    history than anything stored quietly fetches nothing. So a request that
    reaches further back is honoured from its own start and the overlap is
    fetched again and merged away — which is the trade a backfill is asking for.
    """

    if stored.empty:
        return requested_start
    if requested_start < stored["date"].min().to_pydatetime():
        return requested_start
    return max(requested_start, stored["date"].max().to_pydatetime())


def _tail_start(
    outcome: BulkOutcome,
    *,
    fallback: datetime,
    timeframe: timedelta,
) -> datetime:
    """Where the range reader picks up after any bulk phase.

    Deriving this from what the bulk phase delivered rather than from the
    boundary it was asked about keeps the reader from re-fetching everything
    the bulk files already carried. It cannot leave a hole: a bulk phase that
    delivered less only moves this earlier, and a hole inside what it did
    deliver is closed by the gap pass.
    """

    covered = outcome.covered_through
    return fallback if covered is None else covered + timeframe


def window_candle_limit(
    start: datetime,
    end: datetime,
    *,
    timeframe: timedelta,
    ceiling: int,
) -> int:
    """How many candles a request for ``[start, end]`` can at most return.

    Asking for the ceiling when the window holds two candles costs the venue
    the same page either way but is billed by the page size on some of them
    (Binance futures weighs ``limit=1500`` at 10 and ``limit=2`` at 1), and a
    daily refresh is mostly two-candle tails. ``(end - start) // timeframe + 1``
    is an upper bound whatever the window's alignment to the candle grid, so it
    never under-asks: a venue that answers an over-large window from its newest
    end therefore cannot drop the oldest candle.
    """

    if end < start:
        return 1
    return max(1, min(ceiling, (end - start) // timeframe + 1))


def request_windows(
    start: datetime,
    end: datetime,
    *,
    timeframe: timedelta,
    max_candles_per_window: int | None,
) -> Iterator[tuple[datetime, datetime]]:
    """Split ``[start, end]`` into windows the endpoint answers completely.

    A window an endpoint has to truncate is answered from one end or the other
    depending on the venue, and the caller cannot tell which from the response.
    Never asking for more than it will return removes the question.

    Consecutive windows **share their boundary instant** rather than sitting one
    timeframe apart. Abutting them would be right only if the caller's start sat
    on the candle grid: a request from 00:30 for hourly candles puts the
    boundary at 15:30, and the 16:00 candle then belongs to neither window. The
    shared instant costs one duplicated candle per boundary, which the merge
    drops, and needs to know nothing about where a venue anchors its grid.
    """

    if end < start:
        return
    if max_candles_per_window is None:
        yield (start, end)
        return
    if max_candles_per_window < 1:
        raise AcquisitionError("max_candles_per_window must be at least 1")
    span = timeframe * max_candles_per_window
    cursor = start
    while True:
        window_end = min(cursor + span - timeframe, end)
        yield (cursor, window_end)
        if window_end >= end:
            return
        cursor = window_end


def _read_windows(
    read_range: RangeReader,
    *,
    start: datetime,
    end: datetime,
    timeframe: timedelta,
    max_candles_per_window: int | None,
) -> pd.DataFrame:
    frames = [
        frame
        for window_start, window_end in request_windows(
            start, end, timeframe=timeframe, max_candles_per_window=max_candles_per_window
        )
        if not (frame := read_range(window_start, window_end)).empty
    ]
    return merge_candles(frames) if frames else empty_candle_frame()


def fill_gaps(
    frame: pd.DataFrame,
    *,
    read_range: RangeReader,
    timeframe: timedelta,
    max_candles_per_window: int | None,
    window: tuple[datetime, datetime],
    as_of: datetime,
) -> tuple[pd.DataFrame, tuple[tuple[datetime, datetime], ...], bool]:
    """Ask again for the candles missing inside the window that was asked about.

    The last result says whether every returned gap was put to the source and
    answered empty, rather than left unasked past ``MAX_GAP_REQUESTS``.

    Only gaps this run was asked about are filled or reported. A file may also
    hold candles from an unrelated earlier window, and the distance between
    those and this one is a gap by arithmetic but not by intent: filling it
    would turn a request for an hour of one-minute candles into a year of them,
    which is precisely the fan-out that gets an IP banned.

    A gap the exchange genuinely has no candles for never closes, so a round
    that fills nothing ends the attempt rather than retrying until a counter
    runs out.
    """

    answered = True
    for _ in range(GAP_FILL_ROUNDS):
        gaps = gaps_within(frame, timeframe, window)
        if not gaps:
            return frame, (), True
        requested = gaps[:MAX_GAP_REQUESTS]
        # What is left is always inside the last round's gaps, so only that
        # round decides whether anything left was never asked about.
        answered = len(gaps) == len(requested)
        if not answered:
            logger.warning(
                "filling %d of %d gaps this round; the rest are reported unfilled",
                len(requested),
                len(gaps),
            )
        filled = [
            _read_windows(
                read_range,
                start=first_missing,
                end=last_missing,
                timeframe=timeframe,
                max_candles_per_window=max_candles_per_window,
            )
            for first_missing, last_missing in requested
        ]
        # A gap that runs up to the end of the requested window can reach past
        # the last closed candle, so what comes back is cut like everything
        # else fetched. Without this the gap path is the one way a still-forming
        # candle reaches the file.
        recovered = [
            visible
            for candles in filled
            if not (visible := drop_forming_candles(candles, timeframe, as_of=as_of)).empty
        ]
        if not recovered:
            break
        frame = merge_candles([frame, *recovered])
    return frame, gaps_within(frame, timeframe, window), answered


def gaps_within(
    frame: pd.DataFrame,
    timeframe: timedelta,
    window: tuple[datetime, datetime],
) -> tuple[tuple[datetime, datetime], ...]:
    """The gaps falling inside the window this run was asked about, clipped to it."""

    start, end = window
    within: list[tuple[datetime, datetime]] = []
    for first_missing, last_missing in find_gaps(frame, timeframe):
        if last_missing < start or first_missing > end:
            continue
        within.append((max(first_missing, start), min(last_missing, end)))
    return tuple(within)


__all__ = [
    "GAP_FILL_ROUNDS",
    "MAX_GAP_REQUESTS",
    "BulkOutcome",
    "BulkPhase",
    "RangeReader",
    "acquire_candles",
    "as_utc",
    "fill_gaps",
    "gaps_within",
    "request_windows",
    "resume_point",
    "window_candle_limit",
]

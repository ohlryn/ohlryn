"""Walk-forward window boundaries.

A walk-forward search fits parameters on one stretch of history and measures
them on the stretch that follows, then slides forward and repeats. Which
stretches those are is this module: a ``WalkForwardWindowSpec`` states the data
range and the two lengths, and ``generate_windows`` turns that and the
strategy's warm-up into the list of ``(train, test)`` intervals the search
walks. Nothing here runs a backtest or scores one; the boundaries are a pure
function of those inputs, so the same inputs always name the same windows.

``schemas/shared/v1/walk-forward-windows.schema.json`` is the published contract
and these checks are its executable half: the runtime carries no JSON Schema
dependency, so the shape is enforced here and the two must agree.

Three decisions are worth stating because getting any of them wrong is silent
rather than loud.

**The first window starts after the warm-up, not at the data.** The engine reads
a strategy's ``required_history_bars`` setting and pulls candles from before the
run start so indicators are warm when the run opens. A window whose training start *is* the
first candle has nothing to pull, so that window alone begins on NaN indicators
and is scored under conditions the others never face. The first window therefore
begins the strategy's warm-up in. A range too short to hold warm-up plus one
full train and test is refused rather than quietly planned around.

**The warm-up is the strategy's, not the plan's.** How much history a strategy
reads is its ``required_history_bars`` setting, and the search derives the
warm-up from it (``strategy_warmup``). A plan once stated the count again, with
the timeframe to count it in, and a search refused one that disagreed: the same
budget spelled twice, in two documents, kept equal by a check. The plan no
longer carries either, and refuses a document that still does.

**Boundaries land on midnight.** Data does not: an instrument's first candle can
sit at 07:00, and boundaries measured from it are 07:00 boundaries. A parameter
schedule built on those boundaries carries a sub-day interval at every step. The
window origin is therefore rounded up to the next midnight -- up rather than
down, because rounding down would spend part of the warm-up budget.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from ohlryn._validation import (
    SpecValidationError,
    _validate_mapping_fields,
    require_utc_datetime,
)

_SPEC_FIELDS = frozenset({"data_start", "data_end", "train_days", "test_days"})
# Stated once more in the plan until the warm-up was derived from the strategy.
_RETIRED_SPEC_FIELDS = ("timeframe", "warmup_bars")
# Earlier plans carried ``schema_version: 1``. It was never bumped and never
# decided anything, so a plan may still carry it and its value is not read.
_IGNORED_SPEC_FIELDS = frozenset({"schema_version"})
# The published pattern for an RFC 3339 UTC instant. The schema is authority for
# the shape; this is the same shape spelled for a runtime that reads no schema.
_UTC_INSTANT = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?(Z|\+00:00)$"
)


@dataclass(frozen=True, slots=True)
class WalkForwardWindow:
    """One training interval and the test interval that follows it.

    Both intervals are start-inclusive and end-exclusive, and ``train_end`` and
    ``test_start`` are the same moment: the candle that ends the fit is not the
    candle that starts the measurement.
    """

    train_start: datetime
    train_end: datetime
    test_start: datetime
    test_end: datetime
    planned_test_end: datetime

    @property
    def oos_complete(self) -> bool:
        """Whether the test interval reaches the full length the plan asked for.

        The last window of a plan usually runs past the end of the data. Cutting
        it there and saying nothing would leave a short measurement looking like
        a full one, and would leave a later stage no way to tell how far the plan
        meant to reach; carrying both ends says which it is.
        """

        return self.test_end == self.planned_test_end


@dataclass(frozen=True, slots=True)
class WalkForwardWindowSpec:
    """The declared inputs a window plan is a function of.

    The observed data range is part of the declaration rather than something
    read at planning time. A plan that consulted a clock or a store would name
    different windows on different days from the same document.
    """

    data_start: datetime
    data_end: datetime
    train_days: int
    test_days: int

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "data_start", require_utc_datetime(self.data_start, "walk-forward data_start")
        )
        object.__setattr__(
            self, "data_end", require_utc_datetime(self.data_end, "walk-forward data_end")
        )
        if self.data_start >= self.data_end:
            raise SpecValidationError("walk-forward data_start must precede data_end")
        _require_count(self.train_days, "walk-forward train_days", minimum=1)
        _require_count(self.test_days, "walk-forward test_days", minimum=1)
        # The arithmetic is where a count large enough to leave the calendar
        # stops being a number and becomes a broken document; the planner's
        # last step lands one test span past `data_end`.
        try:
            _ = self.data_end + self.train_span + self.test_span
        except (OverflowError, OSError) as exc:
            raise SpecValidationError(
                "walk-forward window plan spans a range the calendar cannot represent"
            ) from exc

    @property
    def train_span(self) -> timedelta:
        return timedelta(days=self.train_days)

    @property
    def test_span(self) -> timedelta:
        return timedelta(days=self.test_days)

    def first_train_start(self, warmup: timedelta) -> datetime:
        """Where the first window opens: past the warm-up, on a midnight."""

        try:
            return _ceil_to_midnight(self.data_start + warmup)
        except (OverflowError, OSError) as exc:
            raise SpecValidationError(
                "walk-forward warm-up reaches past what the calendar can represent"
            ) from exc


def generate_windows(
    spec: WalkForwardWindowSpec, *, warmup: timedelta
) -> tuple[WalkForwardWindow, ...]:
    """Return the windows a spec names after ``warmup``, oldest first.

    Windows roll rather than anchor -- each one's training interval slides
    forward with its test interval -- and they step by exactly the test length,
    so the test intervals tile the range end to end without overlapping or
    leaving a hole. That tiling is what lets a later stage turn the results into
    one continuous parameter schedule, which is why the step is the test length
    rather than something a document may choose.

    ``warmup`` is the history the strategy reads before a run starts
    (``strategy_warmup``); the first window opens that far into the data.

    The result is never empty: a range that cannot hold the warm-up and one
    whole window is refused rather than planned as nothing.
    """

    if warmup < timedelta(0):
        raise SpecValidationError("walk-forward warm-up must not be negative")
    windows: list[WalkForwardWindow] = []
    train_span, test_span = spec.train_span, spec.test_span
    first_train_start = spec.first_train_start(warmup)
    if first_train_start + train_span + test_span > spec.data_end:
        raise SpecValidationError(
            "walk-forward data range is too short for warmup plus one train and test window"
        )
    boundary = first_train_start + train_span
    while boundary < spec.data_end:
        planned_test_end = boundary + test_span
        windows.append(
            WalkForwardWindow(
                train_start=boundary - train_span,
                train_end=boundary,
                test_start=boundary,
                test_end=min(planned_test_end, spec.data_end),
                planned_test_end=planned_test_end,
            )
        )
        boundary = planned_test_end
    return tuple(windows)


def load_walk_forward_window_spec(text: str) -> WalkForwardWindowSpec:
    """Read one window-plan document, rejecting everything its schema rejects."""

    from ohlryn.config import parse_jsonc

    try:
        document = parse_jsonc(text)
    except SpecValidationError as exc:
        raise SpecValidationError(f"walk-forward window plan is not valid JSONC: {exc}") from exc
    if not isinstance(document, Mapping):
        raise SpecValidationError("walk-forward window plan must be a JSON object")
    retired = [name for name in _RETIRED_SPEC_FIELDS if name in document]
    if retired:
        raise SpecValidationError(
            f"walk-forward window plan {' and '.join(retired)} is no longer a plan field: "
            "the search reads the strategy's timeframe and required_history_bars; "
            "remove it from the plan"
        )
    _validate_mapping_fields(
        document,
        "walk-forward window plan",
        required=set(_SPEC_FIELDS),
        optional=set(_IGNORED_SPEC_FIELDS),
    )
    # Field values pass through unchecked except for the instants, whose text
    # shape only this side knows: the spec refuses everything else, and checking
    # twice would give one document two different messages for one fault.
    return WalkForwardWindowSpec(
        data_start=_parse_instant(document["data_start"], "data_start"),
        data_end=_parse_instant(document["data_end"], "data_end"),
        train_days=document["train_days"],
        test_days=document["test_days"],
    )


def _ceil_to_midnight(moment: datetime) -> datetime:
    midnight = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight if midnight == moment else midnight + timedelta(days=1)


def _require_count(value: object, label: str, *, minimum: int) -> int:
    # bool is an int in Python, so the boolean case is settled first.
    if type(value) is not int or value < minimum:
        raise SpecValidationError(f"{label} must be an integer of at least {minimum}")
    return value


def _parse_instant(value: object, field: str) -> datetime:
    # The published pattern fixes the offset, so anything that matches it is
    # already UTC and the spec's own check is the backstop. What the pattern
    # does not fix is the field ranges: a calendrically impossible instant like
    # 2024-02-30 matches it and only fails when it is read. That failure is this
    # document's, so it leaves as one.
    if type(value) is not str or not _UTC_INSTANT.match(value):
        raise SpecValidationError(
            f"walk-forward window plan {field} must be an RFC 3339 UTC instant"
        )
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SpecValidationError(
            f"walk-forward window plan {field} must be an RFC 3339 UTC instant"
        ) from exc
    return parsed


__all__ = [
    "WalkForwardWindow",
    "WalkForwardWindowSpec",
    "generate_windows",
    "load_walk_forward_window_spec",
]

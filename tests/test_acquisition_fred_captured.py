"""The parser against bytes FRED actually sent.

A hand-written payload proves the parser agrees with what we believed the API
returns. These files are what it returned (captured 2026-09-19), stored as
received and only re-indented, so they also catch the case where the belief was
wrong. Two things in them could not have been guessed: `T10Y2Y` has no ALFRED
vintage before 2014-01-27 although its observations start in 1976, and its 3124
vintages exceed the 2000 a single realtime period may span.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from ohlryn.acquisition.fred import (
    UNEMPLOYMENT,
    YIELD_CURVE_10Y2Y,
    fetch_fred_observations,
    fetch_fred_vintage_dates,
)
from ohlryn.acquisition.transfer import TransferPolicy
from ohlryn.data import MacroSeriesFrame

_FIXTURES = Path(__file__).parent / "fixtures" / "fred"
_POLICY = TransferPolicy(max_attempts=1, initial_backoff=0.0, timeout=1.0)


class _Exhausted(Exception):
    """The replay was asked for a page it was not given -- which is a result."""


class _Replay:
    def __init__(self, *names: str) -> None:
        self._bodies = [(_FIXTURES / name).read_bytes() for name in names]
        self.requests: list[dict[str, Any]] = []

    def get(self, url: str, params: dict[str, Any] | None = None) -> Any:
        self.requests.append({"url": url, "params": dict(params or {})})
        if not self._bodies:
            raise _Exhausted
        return _Sent(self._bodies.pop(0))


class _Sent:
    def __init__(self, content: bytes) -> None:
        self.status_code = 200
        self.content = content
        self.headers: dict[str, str] = {}


def _fetch(*names: str, series: Any, vintages: tuple[str, ...]) -> pd.DataFrame:
    return fetch_fred_observations(
        series,
        api_key="secret-key",
        start=datetime(2024, 1, 1, tzinfo=UTC),
        client=_Replay(*names),
        policy=_POLICY,
        vintage_dates=vintages,
    )


def test_a_captured_monthly_response_parses_into_the_macro_contract() -> None:
    frame = _fetch(
        "unrate-observations.json",
        "unrate-current-vintage.json",
        series=UNEMPLOYMENT,
        vintages=("1960-03-15", "2026-09-18"),
    )

    # January's rate was published on 2 February: the lag A2 exists for, in
    # bytes the agency actually sent.
    assert frame["date"].iloc[0] == pd.Timestamp("2024-01-01", tz="UTC")
    assert frame["released_date"].iloc[0] == pd.Timestamp("2024-02-02", tz="UTC")
    assert (frame["released_date"] > frame["date"]).all()
    # It satisfies the reader contract without any adjustment on the way.
    MacroSeriesFrame(UNEMPLOYMENT, frame)


def test_a_captured_daily_response_carries_same_day_releases() -> None:
    frame = _fetch(
        "t10y2y-observations.json",
        "t10y2y-current-vintage.json",
        series=YIELD_CURVE_10Y2Y,
        vintages=("2024-01-02", "2024-02-01"),
    )

    stored = MacroSeriesFrame(YIELD_CURVE_10Y2Y, frame)
    # A daily spread is published the day it is observed, which is why deriving
    # visibility from the timestamp looks right for it and is still wrong: the
    # same contract has to carry UNRATE's month.
    assert (frame["released_date"] == frame["date"]).all()
    assert len(stored.observations) == len(frame)


def test_the_captured_vintage_page_reports_more_than_it_returns() -> None:
    # 3124 vintages, five to a page: the count is the whole listing rather than
    # the page, which is what makes the paging condition terminate correctly.
    payload = json.loads((_FIXTURES / "t10y2y-vintagedates-page.json").read_text())
    assert payload["count"] == 3124
    assert len(payload["vintage_dates"]) == 5

    # Five of 3124 read, so the reader must ask again rather than treat a full
    # page as the whole listing. The replay has only that page, and its being
    # asked for a second one is the assertion.
    client = _Replay("t10y2y-vintagedates-page.json")
    with pytest.raises(_Exhausted):
        fetch_fred_vintage_dates(
            YIELD_CURVE_10Y2Y, api_key="secret-key", client=client, policy=_POLICY
        )

    assert [request["params"]["offset"] for request in client.requests] == [0, 5]


def test_the_plain_reads_today_stamp_never_becomes_a_release_date() -> None:
    """The captured current-vintage responses stamp every row with the day they
    were fetched. Read as a release date that says the whole history became
    public this morning -- which passes every shape check and makes any
    as-of read before today return nothing at all."""

    payload = json.loads((_FIXTURES / "unrate-current-vintage.json").read_text())
    assert {row["realtime_start"] for row in payload["observations"]} == {"2026-09-19"}

    # No vintages, so every row comes from that response and none of them may
    # carry its stamp.
    frame = _fetch("unrate-current-vintage.json", series=UNEMPLOYMENT, vintages=())

    assert not frame["release_attested"].any()
    assert (frame["released_date"] == frame["date"]).all()


def test_observations_older_than_the_archive_come_back_floored_not_falsely_attested() -> None:
    """The one property the attested/unattested split exists for, in real bytes.

    T10Y2Y is observed from 1976 and versioned from 2014-01-27, so 38 years of
    it have no recorded publication day. The hazard was that FRED would answer
    the first vintage window with those rows stamped 2014-01-27, which would
    store four decades as attested against a date that is the archive's
    coverage floor rather than anything about the figures. It does not: asked
    for 1976 observations over that window it returns nothing (captured
    2026-09-20), so the rows arrive only from the plain read and are floored.
    """

    window = json.loads((_FIXTURES / "t10y2y-1976-attested-window.json").read_text())
    assert window["count"] == 0

    frame = _fetch(
        "t10y2y-1976-attested-window.json",
        "t10y2y-1976-current-vintage.json",
        series=YIELD_CURVE_10Y2Y,
        vintages=("2014-01-27", "2014-06-30"),
    )

    assert len(frame) == 22
    assert not frame["release_attested"].any()
    assert (frame["released_date"] == frame["date"]).all()
    # And a run standing in 1976 cannot see them by default, only by saying so.
    stored = MacroSeriesFrame(YIELD_CURVE_10Y2Y, frame)
    as_of = datetime(1976, 7, 1, tzinfo=UTC)
    assert stored.visible_through(as_of).empty
    assert len(stored.visible_through(as_of, include_unattested=True)) == 22

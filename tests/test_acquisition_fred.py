import json
from datetime import UTC, datetime
from typing import Any
from unittest import mock

import pandas as pd
import pytest

import ohlryn.acquisition.fred as fred
from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.acquisition.fred import (
    FRED_VINTAGE_DATES_URL,
    YIELD_CURVE_10Y2Y,
    fetch_fred_observations,
    fetch_fred_vintage_dates,
)
from ohlryn.acquisition.transfer import TransferPolicy

_POLICY = TransferPolicy(max_attempts=1, initial_backoff=0.0, timeout=1.0)


class _Response:
    def __init__(self, payload: dict[str, Any], status_code: int = 200) -> None:
        self.status_code = status_code
        self.content = json.dumps(payload).encode()
        self.headers: dict[str, str] = {}


class _FakeClient:
    """Records each request and replays the queued responses in order."""

    def __init__(self, *responses: _Response) -> None:
        self._responses = list(responses)
        self.requests: list[dict[str, Any]] = []

    def get(self, url: str, params: dict[str, Any] | None = None) -> _Response:
        self.requests.append({"url": url, "params": dict(params or {})})
        return self._responses.pop(0)


def _payload(observations: list[dict[str, str]], count: int | None = None) -> dict[str, Any]:
    return {
        "realtime_start": "1776-07-04",
        "realtime_end": "9999-12-31",
        "observation_start": "2000-01-01",
        "observation_end": "9999-12-31",
        "units": "lin",
        "output_type": 4,
        "file_type": "json",
        "order_by": "observation_date",
        "sort_order": "asc",
        "count": len(observations) if count is None else count,
        "offset": 0,
        "limit": 100000,
        "observations": observations,
    }


def _observation(date: str, value: str, realtime_start: str) -> dict[str, str]:
    return {
        "realtime_start": realtime_start,
        "realtime_end": "9999-12-31",
        "date": date,
        "value": value,
    }


def _fetch(client: _FakeClient, **overrides: Any) -> Any:
    kwargs: dict[str, Any] = {
        "api_key": "secret-key",
        "start": datetime(2026, 1, 1, tzinfo=UTC),
        "client": client,
        "policy": _POLICY,
        # Supplied so the observation requests are the only ones recorded; the
        # listing itself has its own tests.
        "vintage_dates": ("2026-01-02", "2026-01-06"),
    }
    kwargs.update(overrides)
    return fetch_fred_observations(YIELD_CURVE_10Y2Y, **kwargs)


def _empty() -> _Response:
    """The plain current-vintage read, when a test only cares about the other half."""

    return _Response(_payload([]))


def test_the_realtime_window_comes_from_what_alfred_actually_holds() -> None:
    # Two refusals make this unavoidable (both measured 2026-09-19): a realtime
    # period outside ALFRED's coverage is rejected as "the series does not
    # exist in ALFRED", and one spanning more than 2000 vintages is rejected as
    # too wide. T10Y2Y is both -- 3124 vintages, none before 2014 -- so the
    # window is cut from the vintage list rather than pinned to all history.
    client = _FakeClient(
        _Response(_payload([_observation("2026-01-02", "-0.43", "2026-01-05")])), _empty()
    )

    _fetch(client, start=datetime(2026, 1, 1, tzinfo=UTC))

    params = client.requests[0]["params"]
    assert params["output_type"] == 4
    assert params["realtime_start"] == "2026-01-02"
    assert params["realtime_end"] == "2026-01-06"
    assert params["observation_start"] == "2026-01-01"


def test_the_vintage_history_is_cut_into_windows_fred_will_accept() -> None:
    vintages = [f"2020-{month:02d}-01" for month in range(1, 13)]
    client = _FakeClient(*[_Response(_payload([])) for _ in range(4)])

    with mock.patch.object(fred, "_VINTAGES_PER_WINDOW", 5):
        _fetch(client, vintage_dates=vintages)

    # 12 vintages in groups of five: the windows tile the list and each one is
    # bounded by real vintage dates rather than by a calendar guess. The last
    # request is the plain read and carries no realtime window at all.
    assert [
        (request["params"]["realtime_start"], request["params"]["realtime_end"])
        for request in client.requests
        if "realtime_start" in request["params"]
    ] == [("2020-01-01", "2020-05-01"), ("2020-06-01", "2020-10-01"), ("2020-11-01", "2020-12-01")]
    assert "output_type" not in client.requests[-1]["params"]


def test_a_series_alfred_never_versioned_is_read_entirely_unattested() -> None:
    # Refusing it would be the wrong answer: the values exist and are useful to
    # a consumer that does not judge by publication. What must not happen is
    # their floors passing for release dates.
    client = _FakeClient(_Response(_payload([_observation("2026-01-02", "-0.43", "2026-01-05")])))

    frame = _fetch(client, vintage_dates=())

    assert frame["release_attested"].tolist() == [False]
    # The floor is the observation's own date, not whatever the plain read
    # stamped the row with.
    assert frame["released_date"].tolist() == [datetime(2026, 1, 2, tzinfo=UTC)]


def test_the_vintage_listing_is_read_to_the_end() -> None:
    client = _FakeClient(
        _Response({"count": 2, "limit": 10000, "offset": 0, "vintage_dates": ["2014-01-27"]}),
        _Response({"count": 2, "limit": 10000, "offset": 1, "vintage_dates": ["2026-09-18"]}),
    )

    dates = fetch_fred_vintage_dates(
        YIELD_CURVE_10Y2Y, api_key="secret-key", client=client, policy=_POLICY
    )

    assert dates == ("2014-01-27", "2026-09-18")
    assert client.requests[0]["url"] == FRED_VINTAGE_DATES_URL


def test_an_observation_carries_the_day_it_first_became_public() -> None:
    client = _FakeClient(
        _Response(_payload([_observation("2026-01-02", "-0.43", "2026-01-05")])), _empty()
    )

    frame = _fetch(client)

    assert frame["date"].tolist() == [datetime(2026, 1, 2, tzinfo=UTC)]
    assert frame["value"].tolist() == [-0.43]
    assert frame["released_date"].tolist() == [datetime(2026, 1, 5, tzinfo=UTC)]
    assert frame["release_attested"].tolist() == [True]


def test_a_value_the_source_cannot_state_is_left_out() -> None:
    # FRED spells an unavailable observation ".". Storing it as a number would
    # publish a reading no agency made; storing it as NaN would fail the frame
    # contract at a layer that could no longer say why.
    client = _FakeClient(
        _Response(
            _payload(
                [
                    _observation("2026-01-01", ".", "2026-01-02"),
                    _observation("2026-01-02", "-0.43", "2026-01-05"),
                ]
            )
        ),
        _empty(),
    )

    assert _fetch(client)["date"].tolist() == [datetime(2026, 1, 2, tzinfo=UTC)]


def test_a_history_longer_than_one_page_is_read_to_the_end() -> None:
    client = _FakeClient(
        _Response(_payload([_observation("2026-01-02", "-0.43", "2026-01-05")], count=2)),
        _Response(_payload([_observation("2026-01-05", "-0.51", "2026-01-06")], count=2)),
        _empty(),
    )

    frame = _fetch(client)

    assert [request["params"]["offset"] for request in client.requests] == [0, 1, 0]
    assert frame["value"].tolist() == [-0.43, -0.51]


def test_the_api_key_travels_as_a_parameter_and_not_in_the_failure() -> None:
    # The key is a credential. `fetch` names the url it gave up on, so a key
    # embedded in that url would be copied into every log line and traceback.
    client = _FakeClient(_Response(_payload([]), status_code=500), _empty())

    with pytest.raises(AcquisitionError) as failure:
        _fetch(client)

    assert "secret-key" not in str(failure.value)
    assert client.requests[0]["params"]["api_key"] == "secret-key"


def test_a_refresh_asks_only_for_what_the_stored_series_does_not_cover(tmp_path: Any) -> None:
    from ohlryn.acquisition.fred import download_fred_macro_series

    first = _FakeClient(
        _Response(
            _payload(
                [
                    _observation("2026-01-02", "-0.43", "2026-01-02"),
                    _observation("2026-01-05", "-0.51", "2026-01-05"),
                ]
            )
        ),
        _empty(),
    )
    download_fred_macro_series(
        series=YIELD_CURVE_10Y2Y,
        api_key="secret-key",
        start=datetime(2026, 1, 1, tzinfo=UTC),
        data_dir=tmp_path,
        client=first,
        policy=_POLICY,
        vintage_dates=("2026-01-02",),
    )

    second = _FakeClient(
        _Response(_payload([_observation("2026-01-06", "-0.49", "2026-01-06")])), _empty()
    )
    result = download_fred_macro_series(
        series=YIELD_CURVE_10Y2Y,
        api_key="secret-key",
        start=datetime(2026, 1, 1, tzinfo=UTC),
        data_dir=tmp_path,
        client=second,
        policy=_POLICY,
        vintage_dates=("2026-01-02",),
    )

    # The scheduler repeats the same stable lower bound; the refresh resumes at
    # the newest stored observation instead of refetching the history.
    assert second.requests[0]["params"]["observation_start"] == "2026-01-05"
    assert result.frame["value"].tolist() == [-0.43, -0.51, -0.49]


def test_a_date_seen_in_two_windows_keeps_its_earliest_claimed_release() -> None:
    # The windows do partition the history today, but nothing in the code says
    # so. Resolved the other way, a revision would be stored wearing
    # release_attested=True -- the label that column exists to withhold from it.
    frame = fred._combine(
        [
            {
                "date": pd.Timestamp("2024-01-01", tz="UTC"),
                "value": 3.7,
                "released_date": pd.Timestamp("2024-02-02", tz="UTC"),
            },
            {
                "date": pd.Timestamp("2024-01-01", tz="UTC"),
                "value": 3.8,
                "released_date": pd.Timestamp("2024-05-01", tz="UTC"),
            },
        ],
        [],
    )

    assert frame["value"].tolist() == [3.7]
    assert frame["released_date"].tolist() == [pd.Timestamp("2024-02-02", tz="UTC")]


def test_a_reply_without_a_usable_count_stops_the_read_rather_than_truncating_it() -> None:
    # A full page plus an unreadable count is indistinguishable from a complete
    # short answer, and guessing "complete" turns a changed envelope into a
    # silently shortened history.
    payload = _payload([_observation("2026-01-02", "-0.43", "2026-01-05")])
    del payload["count"]

    with pytest.raises(AcquisitionError, match="count"):
        _fetch(_FakeClient(_Response(payload)))


def test_an_unnamed_series_is_refused_before_anyone_is_asked_about_it() -> None:
    class _Unreachable:
        def get(self, url: str, params: dict[str, Any] | None = None) -> Any:
            raise AssertionError("resolution must not reach the network for an empty name")

    for name in ("", "   "):
        with pytest.raises(AcquisitionError, match="named by its FRED code"):
            fred.resolve_fred_series(name, api_key="secret-key", client=_Unreachable())

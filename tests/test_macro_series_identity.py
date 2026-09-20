"""What identifies a macro series, and why it is one value rather than two.

A series id and the cadence labelling its file are not independent facts: a
monthly series filed under a daily label reads back as a different series and
nothing downstream can tell. Binding them into one value is the same rule the
pair already follows -- there is no second argument that can disagree with the
first.
"""

from __future__ import annotations

import pytest

from ohlryn._validation import SpecValidationError
from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.acquisition.fred import (
    FRED_SERIES,
    UNEMPLOYMENT,
    YIELD_CURVE_10Y2Y,
    fred_series,
    resolve_fred_series,
)
from ohlryn.data import MacroSeries


def test_a_known_series_carries_its_own_cadence() -> None:
    assert UNEMPLOYMENT.cadence == "1mo"
    assert YIELD_CURVE_10Y2Y.cadence == "1d"
    # The source is part of the identity, so two sources publishing the same
    # code do not collide in one directory.
    assert UNEMPLOYMENT.series_id == "FRED:UNRATE"


def test_naming_a_known_series_needs_no_cadence() -> None:
    assert fred_series("UNRATE") == UNEMPLOYMENT
    # The friendly name vector used works too, so its consumers keep a name.
    assert fred_series("unemployment") == UNEMPLOYMENT


def test_a_known_series_cannot_be_filed_under_the_wrong_cadence() -> None:
    with pytest.raises(AcquisitionError, match="UNRATE is 1mo"):
        fred_series("UNRATE", cadence="1d")


def test_a_series_the_engine_never_heard_of_is_still_acquirable() -> None:
    # FRED publishes hundreds of thousands of series. A registry that gated
    # them would make every new one a change to the engine.
    series = fred_series("CPIAUCSL", cadence="1mo")

    assert series == MacroSeries(source="FRED", code="CPIAUCSL", cadence="1mo")
    assert series.series_id == "FRED:CPIAUCSL"
    assert "CPIAUCSL" not in {entry.code for entry in FRED_SERIES.values()}


def test_an_unknown_series_without_a_cadence_is_refused_rather_than_guessed() -> None:
    with pytest.raises(AcquisitionError, match="CPIAUCSL"):
        fred_series("CPIAUCSL")


def test_a_macro_series_needs_both_halves_of_its_identity() -> None:
    with pytest.raises(SpecValidationError):
        MacroSeries(source="FRED", code="", cadence="1d")
    with pytest.raises(SpecValidationError):
        MacroSeries(source="FRED", code="UNRATE", cadence="")


class _Answer:
    def __init__(self, payload: dict[str, object]) -> None:
        self.status_code = 200
        self.content = __import__("json").dumps(payload).encode()
        self.headers: dict[str, str] = {}


class _Asked:
    def __init__(self, frequency_short: str) -> None:
        self.requests: list[dict[str, object]] = []
        self._frequency = frequency_short

    def get(self, url: str, params: dict[str, object] | None = None) -> _Answer:
        self.requests.append({"url": url, "params": dict(params or {})})
        return _Answer(
            {
                "realtime_start": "2026-09-20",
                "realtime_end": "2026-09-20",
                "seriess": [
                    {
                        "id": "X",
                        "title": "X",
                        "observation_start": "1999-01-01",
                        "observation_end": "2026-09-11",
                        "frequency": "whatever the variant text says",
                        "frequency_short": self._frequency,
                        "units": "u",
                        "units_short": "u",
                        "seasonal_adjustment": "NSA",
                        "seasonal_adjustment_short": "NSA",
                        "last_updated": "2026-09-11 08:01:02-05",
                        "popularity": 1,
                    }
                ],
            }
        )


def test_a_known_series_is_resolved_without_asking_anyone() -> None:
    client = _Asked("D")

    assert resolve_fred_series("UNRATE", client=client, api_key="k") == UNEMPLOYMENT
    assert client.requests == []


def test_an_explicit_cadence_is_taken_at_its_word() -> None:
    client = _Asked("D")

    series = resolve_fred_series("CPIAUCSL", cadence="1mo", client=client, api_key="k")

    assert series.cadence == "1mo"
    assert client.requests == []


def test_an_unknown_series_is_asked_about_rather_than_refused() -> None:
    # The alternative is making the caller type a cadence FRED already knows,
    # for every one of the hundreds of thousands of series it publishes.
    client = _Asked("W")

    series = resolve_fred_series("ECBASSETSW", client=client, api_key="k")

    assert series == MacroSeries(source="FRED", code="ECBASSETSW", cadence="1w")
    assert client.requests[0]["params"]["series_id"] == "ECBASSETSW"


@pytest.mark.parametrize(
    ("frequency_short", "cadence"),
    [("D", "1d"), ("W", "1w"), ("BW", "2w"), ("M", "1mo"), ("Q", "1q"), ("SA", "6mo"), ("A", "1y")],
)
def test_every_frequency_fred_publishes_has_a_cadence(frequency_short: str, cadence: str) -> None:
    # All seven confirmed against real series on 2026-09-20 rather than read off
    # the documentation, which does not enumerate them.
    series = resolve_fred_series("SOMETHING", client=_Asked(frequency_short), api_key="k")

    assert series.cadence == cadence


def test_a_frequency_this_engine_does_not_know_says_so_and_offers_a_way_round() -> None:
    with pytest.raises(AcquisitionError, match="CODE:CADENCE"):
        resolve_fred_series("SOMETHING", client=_Asked("XYZ"), api_key="k")

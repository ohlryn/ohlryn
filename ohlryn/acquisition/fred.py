"""Acquiring published macro series from FRED.

FRED is the first source here that is not an exchange, and it differs from the
others in three ways that each decide something in this module.

**It requires a credential.** Every other source in this package is public and
the package documents that no API key is read, required or accepted; that
sentence now has an exception. The key is a constructor argument rather than an
environment variable, for the same reason the live connectors take theirs that
way: Ohlryn does not get to decide what an operator calls their secrets or
where they keep them. It is sent as a query parameter rather than spliced into
the URL, because the transfer layer names the URL it gave up on and a key in
that string would be copied into every log line and traceback.

**Its values are restated.** An observation is published, then revised, and a
backtest that reads today's revision at a date before it existed is reading the
future. ``output_type=4`` asks for the initial release of each observation and
makes FRED report ``realtime_start`` -- the day that figure first became
public -- which is what the macro series contract stores as ``released_date``.
The realtime window is pinned to the whole of FRED's history on every request,
never to the observation window being refreshed: narrowing it would redefine
"initial" as "earliest vintage since the last refresh", so an incremental run
would store release dates a full fetch never produces and the lag would shrink
silently as the cache aged.

**It publishes on a human calendar.** Weekends, holidays and revision
schedules leave the spacing irregular by nature, and an observation the source
cannot state is spelled ``.`` rather than omitted. Those rows are dropped: a
gap is the truth about a published calendar, while any number put in their
place is one no agency ever released.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

import pandas as pd

from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.acquisition.macro import (
    macro_resume_point,
    publish_macro_series,
    read_stored_macro_series,
)
from ohlryn.acquisition.result import SeriesAcquisitionResult
from ohlryn.acquisition.transfer import TransferPolicy, fetch, open_client
from ohlryn.backtest.engine.data import resolve_macro_series_file
from ohlryn.data import MacroSeries

FRED_OBSERVATIONS_URL: Final = "https://api.stlouisfed.org/fred/series/observations"
FRED_VINTAGE_DATES_URL: Final = "https://api.stlouisfed.org/fred/series/vintagedates"
FRED_SERIES_URL: Final = "https://api.stlouisfed.org/fred/series"

# The observations endpoint's documented maximum, and its default.
_PAGE_LIMIT: Final = 100_000
# The vintage-dates endpoint caps at a tenth of that.
_VINTAGE_PAGE_LIMIT: Final = 10_000

# FRED refuses a realtime period spanning more than 2000 vintage dates
# (measured 2026-09-19 against T10Y2Y, whose 3124 vintages fail as one window).
# Chunks are cut well under it so a series that gains vintages between the
# listing and the read does not tip a window over the edge.
_VINTAGES_PER_WINDOW: Final = 1_000

_INITIAL_RELEASE_ONLY: Final = 4


FRED_SOURCE: Final = "FRED"


def _fred(code: str, cadence: str) -> MacroSeries:
    return MacroSeries(source=FRED_SOURCE, code=code, cadence=cadence)


YIELD_CURVE_10Y2Y: Final = _fred("T10Y2Y", "1d")
"""10-year minus 2-year treasury constant maturity spread."""

YIELD_CURVE_10Y3M: Final = _fred("T10Y3M", "1d")
"""10-year minus 3-month treasury constant maturity spread."""

UNEMPLOYMENT: Final = _fred("UNRATE", "1mo")
"""Civilian unemployment rate."""

FRED_SERIES: Final[Mapping[str, MacroSeries]] = MappingProxyType(
    {
        "yield_curve_10y2y": YIELD_CURVE_10Y2Y,
        "yield_curve_10y3m": YIELD_CURVE_10Y3M,
        "unemployment": UNEMPLOYMENT,
    }
)
"""The series this engine already knows the cadence of, by readable name.

Not a gate. FRED publishes hundreds of thousands of series and a registry that
decided which of them were acquirable would make every new one a change to the
engine -- the same reason a research team's cost assumptions do not belong in a
framework default. What it does is spare a caller from restating a cadence the
engine can already state correctly, and give the names vector used a home so
its consumers keep calling these series what they called them.
"""

_BY_CODE: Final[Mapping[str, MacroSeries]] = MappingProxyType(
    {series.code.casefold(): series for series in FRED_SERIES.values()}
)


_CADENCE_BY_FREQUENCY: Final[Mapping[str, str]] = MappingProxyType(
    {
        "D": "1d",
        "W": "1w",
        "BW": "2w",
        "M": "1mo",
        "Q": "1q",
        "SA": "6mo",
        "A": "1y",
    }
)
"""Every frequency FRED labels a series with, and the cadence that names its file.

All seven confirmed against real series on 2026-09-20 rather than read off the
documentation, which describes the aggregation parameter's values and does not
enumerate what a series reports. The variant text lives in ``frequency``
("Weekly, Ending Thursday", "Monthly, End of Period") and deliberately does not
reach the label: a cadence identifies the file and promises nothing about which
day of the week a row lands on.
"""


def fetch_fred_cadence(
    code: str,
    *,
    api_key: str,
    client: Any,
    policy: TransferPolicy | None = None,
) -> str:
    """Ask FRED how often it publishes this series."""

    transfer = TransferPolicy() if policy is None else policy
    body = fetch(
        client,
        FRED_SERIES_URL,
        params={"series_id": code, "api_key": api_key, "file_type": "json"},
        policy=transfer,
    )
    if body is None:
        raise AcquisitionError(f"FRED has no series {code}")
    decoded = _decode(body, code, key="seriess")
    entries = decoded["seriess"]
    if not entries or not isinstance(entries[0], dict):
        raise AcquisitionError(f"FRED described no series {code}")
    frequency = entries[0].get("frequency_short")
    cadence = _CADENCE_BY_FREQUENCY.get(str(frequency))
    if cadence is None:
        raise AcquisitionError(
            f"FRED calls {code} {frequency!r}, which this engine has no cadence for; "
            "give it as CODE:CADENCE"
        )
    return cadence


def _require_name(name: object) -> str:
    if not isinstance(name, str) or not name.strip():
        raise AcquisitionError("a macro series is named by its FRED code or a known name")
    return name.strip()


def _known_series(code: str) -> MacroSeries | None:
    key = code.casefold()
    return FRED_SERIES.get(key) or _BY_CODE.get(key)


def _agreeing(known: MacroSeries, cadence: str | None) -> MacroSeries:
    if cadence is not None and cadence != known.cadence:
        raise AcquisitionError(
            f"{known.code} is {known.cadence}, not {cadence}; "
            "its cadence is a property of the series"
        )
    return known


def fred_series(name: str, *, cadence: str | None = None) -> MacroSeries:
    """Resolve a series by readable name or FRED code, binding its cadence.

    A known series supplies its own cadence, and a caller that states a
    different one is refused rather than obeyed: that disagreement is the
    mistake this type exists to make unrepresentable. An unknown code is
    acquirable, but only with a cadence, because guessing one would file the
    series under a label nothing downstream could question.
    """

    code = _require_name(name)
    known = _known_series(code)
    if known is not None:
        return _agreeing(known, cadence)
    if cadence is None:
        raise AcquisitionError(
            f"{code} is not a series this engine knows the cadence of; "
            "give it as CODE:CADENCE, such as CPIAUCSL:1mo"
        )
    return MacroSeries(source=FRED_SOURCE, code=code, cadence=cadence)


def resolve_fred_series(
    name: str,
    *,
    cadence: str | None = None,
    api_key: str,
    client: Any,
    policy: TransferPolicy | None = None,
) -> MacroSeries:
    """Identify a series, asking FRED for the cadence only when nobody said it.

    The registry answers for the handful of series this engine names, an
    explicit cadence answers for a caller who has one, and FRED answers for
    everything else -- which is most of what it publishes. Nobody has to type a
    cadence that the publisher already states, and a cadence nobody types
    cannot disagree with the code it was typed beside.

    A missing name is refused here rather than sent on: asking FRED to describe
    the empty string spends a request to be told what this line already knows.
    """

    code = _require_name(name)
    known = _known_series(code)
    if known is not None:
        return _agreeing(known, cadence)
    if cadence is not None:
        return MacroSeries(source=FRED_SOURCE, code=code, cadence=cadence)
    return MacroSeries(
        source=FRED_SOURCE,
        code=code,
        cadence=fetch_fred_cadence(code, api_key=api_key, client=client, policy=policy),
    )


def _as_day(value: datetime) -> str:
    moment = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return moment.date().isoformat()


def _empty_frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": pd.Series(dtype="datetime64[ns, UTC]"),
            "value": pd.Series(dtype="float64"),
            "released_date": pd.Series(dtype="datetime64[ns, UTC]"),
            "release_attested": pd.Series(dtype="bool"),
        }
    )


def _decode(payload: bytes, series_id: str, *, key: str = "observations") -> dict[str, Any]:
    try:
        decoded = json.loads(payload)
    except ValueError as exc:
        raise AcquisitionError(f"FRED sent a body for {series_id} that is not JSON") from exc
    if not isinstance(decoded, dict) or not isinstance(decoded.get(key), list):
        raise AcquisitionError(f"FRED sent no {key} array for {series_id}")
    return decoded


def _total(decoded: dict[str, Any], code: str) -> int:
    """How many rows the source says match, refusing to guess when it does not.

    Reading a missing or malformed count as "that was all" turns a changed
    envelope into a silently short series: the first page arrives, the loop
    stops, and nothing downstream can tell a truncated history from a short
    one.
    """

    count = decoded.get("count")
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        raise AcquisitionError(f"FRED sent no usable count for {code}, so paging cannot terminate")
    return count


def _rows(observations: list[Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for observation in observations:
        if not isinstance(observation, dict):
            continue
        try:
            value = float(observation["value"])
        except (KeyError, TypeError, ValueError):
            # "." and anything else unparseable: the source is saying it has no
            # reading for that date, which a missing row states exactly.
            continue
        try:
            date = pd.Timestamp(observation["date"], tz="UTC")
        except (KeyError, TypeError, ValueError):
            continue
        row: dict[str, Any] = {"date": date, "value": value}
        try:
            row["released_date"] = pd.Timestamp(observation["realtime_start"], tz="UTC")
        except (KeyError, TypeError, ValueError):
            # The plain read stamps every row with today rather than a
            # publication day, so a caller that wants releases asks for them.
            pass
        rows.append(row)
    return rows


def fetch_fred_vintage_dates(
    series: MacroSeries,
    *,
    api_key: str,
    client: Any,
    policy: TransferPolicy | None = None,
) -> tuple[str, ...]:
    """List the days ALFRED holds a vintage of this series for.

    Asked before the observations rather than inferred from them, because two
    of the observations endpoint's refusals can only be avoided by knowing this
    first: a realtime period outside ALFRED's coverage is rejected outright,
    and one spanning more than 2000 vintages is rejected as too wide.
    """

    transfer = TransferPolicy() if policy is None else policy
    params: dict[str, str | int] = {
        "series_id": series.code,
        "api_key": api_key,
        "file_type": "json",
        "limit": _VINTAGE_PAGE_LIMIT,
    }
    dates: list[str] = []
    offset = 0
    while True:
        body = fetch(
            client,
            FRED_VINTAGE_DATES_URL,
            params={**params, "offset": offset},
            policy=transfer,
        )
        if body is None:
            raise AcquisitionError(f"FRED has no series {series.code}")
        decoded = _decode(body, series.code, key="vintage_dates")
        page = [str(value) for value in decoded["vintage_dates"]]
        dates.extend(page)
        offset += len(page)
        if not page or offset >= _total(decoded, series.code):
            break
    return tuple(dates)


def _vintage_windows(dates: Sequence[str]) -> tuple[tuple[str, str], ...]:
    """Cut the vintage history into realtime periods FRED will accept.

    Cut on the vintage dates themselves rather than on the calendar: vintage
    density varies by orders of magnitude between a daily rate revised every
    business day and a monthly figure revised once a month, and a fixed span
    of years would be far too wide for one and pointlessly narrow for the
    other.
    """

    return tuple(
        (dates[position], dates[min(position + _VINTAGES_PER_WINDOW, len(dates)) - 1])
        for position in range(0, len(dates), _VINTAGES_PER_WINDOW)
    )


def _read_pages(
    client: Any,
    params: dict[str, str | int],
    *,
    series: MacroSeries,
    policy: TransferPolicy,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    offset = 0
    while True:
        body = fetch(
            client, FRED_OBSERVATIONS_URL, params={**params, "offset": offset}, policy=policy
        )
        if body is None:
            raise AcquisitionError(f"FRED has no series {series.code}")
        decoded = _decode(body, series.code)
        page = decoded["observations"]
        rows.extend(_rows(page))
        offset += len(page)
        if not page or offset >= _total(decoded, series.code):
            break
    return rows


def fetch_fred_observations(
    series: MacroSeries,
    *,
    api_key: str,
    start: datetime,
    end: datetime | None = None,
    client: Any,
    policy: TransferPolicy | None = None,
    vintage_dates: Sequence[str] | None = None,
) -> pd.DataFrame:
    """Read one series' observations, saying which of them state their release.

    Two reads, because one cannot answer both halves. ``output_type=4`` gives
    the day each observation was first published, but only inside ALFRED's
    coverage, which starts long after the observations do for almost every
    series. The plain read gives the whole history at the current vintage and
    no publication days at all.

    So the attested rows come from the first and win; the rest are filled in
    from the second with the observation date as the floor they cannot precede
    and ``release_attested`` false against them. Neither read alone is the
    series: taking only the first discards decades, and taking only the second
    would let a revision published years later be read as if it had always
    been there.

    One request per realtime window, and an observation appears in exactly the
    window its first release falls in: asked over a period beginning after that
    release, FRED omits the observation rather than reporting a later vintage
    as its first (measured 2026-09-19). So the windows partition the history
    and their results concatenate without a merge rule.
    """

    if not isinstance(series, MacroSeries):
        raise AcquisitionError("a FRED fetch is identified by a MacroSeries")
    if not isinstance(api_key, str) or not api_key.strip():
        raise AcquisitionError(
            "FRED requires an api key; Ohlryn does not read one from the environment"
        )
    transfer = TransferPolicy() if policy is None else policy

    known = (
        fetch_fred_vintage_dates(series, api_key=api_key, client=client, policy=transfer)
        if vintage_dates is None
        else tuple(str(value) for value in vintage_dates)
    )

    base: dict[str, str | int] = {
        "series_id": series.code,
        "api_key": api_key,
        "file_type": "json",
        "observation_start": _as_day(start),
        "limit": _PAGE_LIMIT,
    }
    if end is not None:
        base["observation_end"] = _as_day(end)

    attested: list[dict[str, Any]] = []
    for window_start, window_end in _vintage_windows(known):
        attested.extend(
            _read_pages(
                client,
                {
                    **base,
                    "output_type": _INITIAL_RELEASE_ONLY,
                    "realtime_start": window_start,
                    "realtime_end": window_end,
                },
                series=series,
                policy=transfer,
            )
        )
    current = _read_pages(client, base, series=series, policy=transfer)

    return _combine(attested, current)


def _combine(attested: Sequence[dict[str, Any]], current: Sequence[dict[str, Any]]) -> pd.DataFrame:
    """Prefer a stated release day, and floor the rest at their observation."""

    # The earliest claimed release wins, rather than whichever window happened
    # to come last. The windows do partition the history -- FRED omits an
    # observation from a period beginning after its first release rather than
    # reporting a later vintage (measured 2026-09-19) -- but a duplicate
    # resolved the other way would store a revision wearing the label this
    # column exists to distinguish, and silently. One comparison removes the
    # dependency on that measurement holding for every series.
    stated: dict[Any, dict[str, Any]] = {}
    for row in attested:
        if "released_date" not in row:
            continue
        previous = stated.get(row["date"])
        if previous is None or row["released_date"] < previous["released_date"]:
            stated[row["date"]] = row
    rows = [{**row, "release_attested": True} for row in stated.values()]
    rows.extend(
        {
            "date": row["date"],
            "value": row["value"],
            "released_date": row["date"],
            "release_attested": False,
        }
        for row in current
        if row["date"] not in stated
    )
    if not rows:
        return _empty_frame()
    frame = pd.DataFrame(rows)
    frame = frame.sort_values(["date"], kind="stable")
    return frame.drop_duplicates(subset=["date"], keep="first").reset_index(drop=True)


def download_fred_macro_series(
    *,
    series: MacroSeries,
    api_key: str,
    start: datetime,
    end: datetime | None = None,
    data_dir: Path,
    incremental: bool = True,
    client: Any | None = None,
    policy: TransferPolicy | None = None,
    vintage_dates: Sequence[str] | None = None,
) -> SeriesAcquisitionResult:
    """Acquire one FRED series into the file its readers already open.

    The resume point is the newest stored observation rather than the day
    after it, because FRED restates: asking again for the date we already hold
    is what lets a revision replace it.
    """

    transfer = TransferPolicy() if policy is None else policy
    destination = resolve_macro_series_file(series, data_dir=Path(data_dir))
    stored = read_stored_macro_series(destination)
    resume = macro_resume_point(stored, start, incremental=incremental)

    if client is not None:
        fetched = fetch_fred_observations(
            series,
            api_key=api_key,
            start=resume,
            end=end,
            client=client,
            policy=transfer,
            vintage_dates=vintage_dates,
        )
    else:
        session = open_client(transfer)
        try:
            fetched = fetch_fred_observations(
                series,
                api_key=api_key,
                start=resume,
                end=end,
                client=session,
                policy=transfer,
                vintage_dates=vintage_dates,
            )
        finally:
            session.close()

    return publish_macro_series(
        series=series,
        data_dir=Path(data_dir),
        frames=[fetched],
    )


__all__ = [
    "FRED_OBSERVATIONS_URL",
    "FRED_SERIES_URL",
    "FRED_VINTAGE_DATES_URL",
    "FRED_SERIES",
    "FRED_SOURCE",
    "UNEMPLOYMENT",
    "YIELD_CURVE_10Y2Y",
    "YIELD_CURVE_10Y3M",
    "fred_series",
    "resolve_fred_series",
    "download_fred_macro_series",
    "fetch_fred_cadence",
    "fetch_fred_observations",
    "fetch_fred_vintage_dates",
]

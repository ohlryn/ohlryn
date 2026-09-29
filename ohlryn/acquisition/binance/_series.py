"""Binance USD-M funding, open-interest and taker-volume source contracts."""

from __future__ import annotations

import io
import json
from calendar import monthrange
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final

import pandas as pd

from ohlryn.acquisition.binance._archive import (
    VISION_ROOT,
    ArchiveSegment,
    _read_member,
    _resolve_epoch_unit,
    _starts_with_header_row,
)
from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.acquisition.series import (
    canonical_series_frame,
    empty_series_frame,
)
from ohlryn.acquisition.transfer import RequestBudget, TransferPolicy, fetch
from ohlryn.data import parse_timeframe

FUNDING_RATE_URL: Final = "https://fapi.binance.com/fapi/v1/fundingRate"
OPEN_INTEREST_URL: Final = "https://fapi.binance.com/futures/data/openInterestHist"
TAKER_KLINES_URL: Final = "https://fapi.binance.com/fapi/v1/klines"

_FUNDING_PAGE_SIZE: Final = 1000
#: The page one symbol's funding is read in. Binance allows 1000, and a cloud
#: IP that sends a stream of 1000-row history reads is refused by the load
#: balancer in front of the API -- 403 with an HTML body, for about ten minutes,
#: while reads of 200 rows or fewer still pass (measured from redacted_94af87ea5248e523 on
#: 2026-09-29). A month of 8-hourly settlements is 90 rows, so this costs a
#: second request only for the hourly-settling contracts.
_SYMBOL_FUNDING_PAGE_SIZE: Final = 200
#: Binance counts ``fundingRate`` against its own limit -- 500 requests per five
#: minutes per IP, shared with ``fundingInfo`` -- and answers 403 past it. Every
#: funding read in this process goes through this, at 80% of that and evenly
#: spaced, so a refresh cannot spend the IP's allowance in a burst.
FUNDING_RATE_BUDGET: Final = RequestBudget(400, 300.0, spacing=0.75)
_STATISTICS_PAGE_SIZE: Final = 500
_KLINE_PAGE_SIZE: Final = 1500
_MILLISECOND = timedelta(milliseconds=1)

_STATISTIC_INTERVALS: Final = frozenset({"5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d"})
_KLINE_COLUMNS: Final = (
    "date",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "close_time",
    "quote_volume",
    "count",
    "taker_buy_volume",
    "taker_buy_quote_volume",
    "ignore",
)


def plan_funding_archive_segments(
    *,
    symbol: str,
    start: date,
    end: date,
) -> tuple[ArchiveSegment, ...]:
    """Plan contiguous full months; partial months belong to the REST tail."""

    if end < start or start.day != 1:
        return ()
    segments: list[ArchiveSegment] = []
    current = start
    while current <= end:
        month_end = date(
            current.year,
            current.month,
            monthrange(current.year, current.month)[1],
        )
        if month_end > end:
            break
        next_month = (
            date(current.year + 1, 1, 1)
            if current.month == 12
            else date(current.year, current.month + 1, 1)
        )
        name = f"{symbol}-fundingRate-{current.year}-{current.month:02d}.zip"
        segments.append(
            ArchiveSegment(
                url=(f"{VISION_ROOT}/futures/um/monthly/fundingRate/{symbol}/{name}"),
                name=name,
                start=datetime.combine(current, datetime.min.time(), tzinfo=UTC),
                end=datetime.combine(next_month, datetime.min.time(), tzinfo=UTC),
            )
        )
        current = next_month
    return tuple(segments)


def plan_metrics_archive_segments(
    *,
    symbol: str,
    start: date,
    end: date,
) -> tuple[ArchiveSegment, ...]:
    """Plan the daily metrics archives Binance publishes for USD-M futures."""

    if end < start:
        return ()
    segments: list[ArchiveSegment] = []
    current = start
    while current <= end:
        next_day = current + timedelta(days=1)
        name = f"{symbol}-metrics-{current.isoformat()}.zip"
        segments.append(
            ArchiveSegment(
                url=(f"{VISION_ROOT}/futures/um/daily/metrics/{symbol}/{name}"),
                name=name,
                start=datetime.combine(current, datetime.min.time(), tzinfo=UTC),
                end=datetime.combine(next_day, datetime.min.time(), tzinfo=UTC),
            )
        )
        current = next_day
    return tuple(segments)


def _to_millis(value: datetime) -> int:
    moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return int(moment.timestamp() * 1000)


def _decode_list(body: bytes, *, source: str) -> list[Any]:
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise AcquisitionError(f"{source} response is not JSON: {exc}") from exc
    if not isinstance(payload, list):
        raise AcquisitionError(f"{source} response is not a list")
    return payload


def _read_list(
    client: Any,
    *,
    url: str,
    params: dict[str, str | int],
    policy: TransferPolicy,
    source: str,
    budget: RequestBudget | None = None,
) -> list[Any]:
    body = fetch(
        client,
        url,
        policy=policy,
        params=params,
        absent_statuses=frozenset(),
        budget=budget,
    )
    if body is None:  # pragma: no cover - no absent status is accepted
        return []
    return _decode_list(body, source=source)


def _inside(frame: pd.DataFrame, start: datetime, end: datetime) -> pd.DataFrame:
    if frame.empty:
        return frame
    return frame[
        (frame["date"] >= pd.Timestamp(start)) & (frame["date"] <= pd.Timestamp(end))
    ].reset_index(drop=True)


def read_funding_archive(payload: bytes, *, segment: ArchiveSegment) -> pd.DataFrame:
    """Decode the undocumented monthly fundingRate CSV captured from Vision."""

    rows = _read_member(payload, name=segment.name)
    try:
        frame = pd.read_csv(io.BytesIO(rows))
    except (ValueError, pd.errors.ParserError) as exc:
        raise AcquisitionError(f"cannot read funding table in {segment.name}: {exc}") from exc
    required = {"calc_time", "last_funding_rate"}
    if not required.issubset(frame.columns):
        raise AcquisitionError(
            f"funding table in {segment.name} requires calc_time and last_funding_rate"
        )
    try:
        raw_times = pd.to_numeric(frame["calc_time"], errors="raise").astype("int64")
        unit = _resolve_epoch_unit(
            raw_times,
            segment=segment,
            timeframe=timedelta(hours=8),
        )
        dates = pd.to_datetime(raw_times, unit=unit, utc=True).dt.round("s")
    except (TypeError, ValueError) as exc:
        raise AcquisitionError(f"invalid funding rows in {segment.name}: {exc}") from exc
    return canonical_series_frame(
        pd.DataFrame(
            {
                "date": dates,
                "funding_rate": frame["last_funding_rate"],
            }
        ),
        kind="funding_rate",
        timeframe="8h",
    )


def read_metrics_archive(
    payload: bytes,
    *,
    segment: ArchiveSegment,
    timeframe: timedelta,
) -> pd.DataFrame:
    """Decode five-minute metrics and resample with the interval's last snapshot."""

    rows = _read_member(payload, name=segment.name)
    try:
        frame = pd.read_csv(io.BytesIO(rows))
    except (ValueError, pd.errors.ParserError) as exc:
        raise AcquisitionError(f"cannot read metrics table in {segment.name}: {exc}") from exc
    required = {"create_time", "sum_open_interest", "sum_open_interest_value"}
    if not required.issubset(frame.columns):
        raise AcquisitionError(
            f"metrics table in {segment.name} does not carry the open-interest fields"
        )
    try:
        dates = pd.to_datetime(frame["create_time"], utc=True)
    except (TypeError, ValueError) as exc:
        raise AcquisitionError(f"invalid metrics timestamps in {segment.name}: {exc}") from exc
    result = pd.DataFrame(
        {
            "date": dates,
            "open_interest": frame["sum_open_interest"],
            "open_interest_value": frame["sum_open_interest_value"],
        }
    )
    if timeframe != timedelta(minutes=5):
        result = (
            result.set_index("date")
            .resample(pd.Timedelta(timeframe), origin="epoch")
            .last()
            .dropna(subset=["open_interest"])
            .reset_index()
        )
    return canonical_series_frame(
        result,
        kind="oi",
        timeframe=_format_duration(timeframe),
    )


def read_taker_archive(
    payload: bytes,
    *,
    segment: ArchiveSegment,
    timeframe: timedelta,
) -> pd.DataFrame:
    """Decode kline totals while retaining both taker-buy volume units."""

    rows = _read_member(payload, name=segment.name)
    header = 0 if _starts_with_header_row(rows, name=segment.name) else None
    try:
        frame = pd.read_csv(io.BytesIO(rows), header=header)
    except (ValueError, pd.errors.ParserError) as exc:
        raise AcquisitionError(f"cannot read taker table in {segment.name}: {exc}") from exc
    if frame.shape[1] < len(_KLINE_COLUMNS):
        raise AcquisitionError(f"taker table in {segment.name} has fewer than 12 columns")
    frame = frame.iloc[:, : len(_KLINE_COLUMNS)]
    frame.columns = pd.Index(_KLINE_COLUMNS)
    try:
        raw_times = pd.to_numeric(frame["date"], errors="raise").astype("int64")
        unit = _resolve_epoch_unit(raw_times, segment=segment, timeframe=timeframe)
        frame["date"] = pd.to_datetime(raw_times, unit=unit, utc=True)
    except (TypeError, ValueError) as exc:
        raise AcquisitionError(f"invalid taker rows in {segment.name}: {exc}") from exc
    return canonical_series_frame(
        frame.loc[
            :,
            ["date", "volume", "taker_buy_volume", "taker_buy_quote_volume"],
        ],
        kind="taker_volume",
        timeframe=_format_duration(timeframe),
    )


def fetch_funding_rates(
    client: Any,
    *,
    symbol: str,
    start: datetime,
    end: datetime,
    policy: TransferPolicy,
) -> pd.DataFrame:
    """Read actual Binance funding settlements in ascending pages."""

    cursor = _to_millis(start)
    final = _to_millis(end)
    records: list[dict[str, Any]] = []
    while cursor <= final:
        page = _read_list(
            client,
            url=FUNDING_RATE_URL,
            params={
                "symbol": symbol,
                "startTime": cursor,
                "endTime": final,
                "limit": _SYMBOL_FUNDING_PAGE_SIZE,
            },
            policy=policy,
            source="Binance fundingRate",
            budget=FUNDING_RATE_BUDGET,
        )
        if not page:
            break
        if any(not isinstance(row, dict) for row in page):
            raise AcquisitionError("Binance fundingRate row is not an object")
        records.extend(page)
        try:
            advanced = int(page[-1]["fundingTime"]) + 1
        except (KeyError, TypeError, ValueError) as exc:
            raise AcquisitionError("Binance fundingRate row has no whole fundingTime") from exc
        if advanced <= cursor:
            raise AcquisitionError("Binance fundingRate pagination did not advance")
        cursor = advanced
    return _funding_frame(records, start, end)


def _funding_frame(records: list[dict[str, Any]], start: datetime, end: datetime) -> pd.DataFrame:
    if not records:
        return empty_series_frame("funding_rate")
    try:
        frame = pd.DataFrame(
            {
                "date": pd.to_datetime(
                    pd.Series([row["fundingTime"] for row in records], dtype="int64"),
                    unit="ms",
                    utc=True,
                ).dt.round("s"),
                "funding_rate": [row["fundingRate"] for row in records],
            }
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise AcquisitionError(f"invalid Binance fundingRate row: {exc}") from exc
    return _inside(
        canonical_series_frame(frame, kind="funding_rate", timeframe="8h"),
        start,
        end,
    )


class FundingPagesStalled(AcquisitionError):
    """Every row of a full page settled at one instant, so the next page cannot start later."""


def fetch_all_funding_rates(
    client: Any,
    *,
    start: datetime,
    end: datetime,
    policy: TransferPolicy,
) -> dict[str, list[dict[str, Any]]]:
    """Every symbol's funding settlements in the window, keyed by venue symbol.

    ``fundingRate`` without a symbol answers for all of them, oldest first, a
    thousand rows a page. One day across every USD-M perpetual is about six
    pages, where asking symbol by symbol is a request per symbol -- more than
    the endpoint's five-minute allowance for a universe of a few hundred.

    A page continues from its last row's settlement time, inclusive, because
    other symbols may settle at that same instant past the page's end; rows are
    keyed by (symbol, time), so the overlap is read twice and kept once. That
    advances as long as fewer than a thousand symbols settle at one instant.
    If a full page does not advance, this raises ``FundingPagesStalled`` rather
    than return a window it could not read to the end.
    """

    cursor = _to_millis(start)
    final = _to_millis(end)
    rows: dict[tuple[str, int], dict[str, Any]] = {}
    while cursor <= final:
        page = _read_list(
            client,
            url=FUNDING_RATE_URL,
            params={"startTime": cursor, "endTime": final, "limit": _FUNDING_PAGE_SIZE},
            policy=policy,
            source="Binance fundingRate",
            budget=FUNDING_RATE_BUDGET,
        )
        if any(not isinstance(row, dict) for row in page):
            raise AcquisitionError("Binance fundingRate row is not an object")
        try:
            for row in page:
                rows[(str(row["symbol"]), int(row["fundingTime"]))] = row
            last = int(page[-1]["fundingTime"]) if page else None
        except (KeyError, TypeError, ValueError) as exc:
            raise AcquisitionError(f"invalid Binance fundingRate row: {exc}") from exc
        if last is None or len(page) < _FUNDING_PAGE_SIZE:
            break
        if last <= cursor:
            raise FundingPagesStalled(
                f"more than {_FUNDING_PAGE_SIZE} funding settlements at {last}; "
                "read those symbols one by one"
            )
        cursor = last
    by_symbol: dict[str, list[dict[str, Any]]] = {}
    for (symbol, _), row in sorted(rows.items(), key=lambda item: (item[0][1], item[0][0])):
        by_symbol.setdefault(symbol, []).append(row)
    return by_symbol


def funding_frame_from_records(
    records: list[dict[str, Any]], start: datetime, end: datetime
) -> pd.DataFrame:
    """One symbol's rows from ``fetch_all_funding_rates``, framed as a per-symbol read is."""

    return _funding_frame(records, start, end)


def _require_statistics_timeframe(timeframe: str) -> timedelta:
    duration = parse_timeframe(timeframe)
    canonical = _format_duration(duration)
    if canonical not in _STATISTIC_INTERVALS:
        supported = ", ".join(sorted(_STATISTIC_INTERVALS))
        raise AcquisitionError(
            f"Binance publishes no {timeframe} derivative statistics; supported: {supported}"
        )
    return duration


def fetch_open_interest(
    client: Any,
    *,
    symbol: str,
    timeframe: str,
    start: datetime,
    end: datetime,
    policy: TransferPolicy,
) -> pd.DataFrame:
    """Read the recent open-interest statistics the endpoint still retains."""

    step = _require_statistics_timeframe(timeframe)
    records = _fetch_forward_objects(
        client,
        url=OPEN_INTEREST_URL,
        symbol=symbol,
        period=_format_duration(step),
        # Binance labels each statistic with the period end. Ask one period
        # later so the requested canonical open-time range is covered.
        start=start + step,
        end=end + step,
        policy=policy,
        source="Binance openInterestHist",
    )
    if not records:
        return empty_series_frame("oi")
    try:
        frame = pd.DataFrame(
            {
                "date": pd.to_datetime(
                    pd.Series([row["timestamp"] for row in records], dtype="int64"),
                    unit="ms",
                    utc=True,
                )
                - pd.Timedelta(step),
                "open_interest": [row["sumOpenInterest"] for row in records],
                "open_interest_value": [row["sumOpenInterestValue"] for row in records],
            }
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise AcquisitionError(f"invalid Binance openInterestHist row: {exc}") from exc
    return _inside(
        canonical_series_frame(frame, kind="oi", timeframe=timeframe),
        start,
        end,
    )


def fetch_taker_volume(
    client: Any,
    *,
    symbol: str,
    timeframe: str,
    interval: str,
    start: datetime,
    end: datetime,
    policy: TransferPolicy,
) -> pd.DataFrame:
    """Read kline taker-buy totals, preserving base and quote quantities."""

    step = parse_timeframe(timeframe)
    cursor = _to_millis(start)
    final = _to_millis(end)
    step_ms = int(step / _MILLISECOND)
    rows: list[list[Any]] = []
    while cursor <= final:
        page = _read_list(
            client,
            url=TAKER_KLINES_URL,
            params={
                "symbol": symbol,
                "interval": interval,
                "startTime": cursor,
                "endTime": final,
                "limit": _KLINE_PAGE_SIZE,
            },
            policy=policy,
            source="Binance futures klines",
        )
        if not page:
            break
        for row in page:
            if not isinstance(row, list) or len(row) < len(_KLINE_COLUMNS):
                raise AcquisitionError("Binance futures kline row has fewer than 12 fields")
        rows.extend(page)
        try:
            advanced = int(page[-1][0]) + step_ms
        except (TypeError, ValueError) as exc:
            raise AcquisitionError("Binance futures kline has no whole open time") from exc
        if advanced <= cursor:
            raise AcquisitionError("Binance futures kline pagination did not advance")
        cursor = advanced
    if not rows:
        return empty_series_frame("taker_volume")
    raw = pd.DataFrame(rows, columns=list(_KLINE_COLUMNS))
    raw["date"] = pd.to_datetime(
        pd.to_numeric(raw["date"], errors="raise").astype("int64"),
        unit="ms",
        utc=True,
    )
    frame = raw.loc[
        :,
        ["date", "volume", "taker_buy_volume", "taker_buy_quote_volume"],
    ]
    return _inside(
        canonical_series_frame(frame, kind="taker_volume", timeframe=timeframe),
        start,
        end,
    )


def _fetch_forward_objects(
    client: Any,
    *,
    url: str,
    symbol: str,
    period: str,
    start: datetime,
    end: datetime,
    policy: TransferPolicy,
    source: str,
) -> list[dict[str, Any]]:
    cursor = _to_millis(start)
    final = _to_millis(end)
    rows: list[dict[str, Any]] = []
    while cursor <= final:
        page = _read_list(
            client,
            url=url,
            params={
                "symbol": symbol,
                "period": period,
                "startTime": cursor,
                "endTime": final,
                "limit": _STATISTICS_PAGE_SIZE,
            },
            policy=policy,
            source=source,
        )
        if not page:
            break
        if any(not isinstance(row, dict) for row in page):
            raise AcquisitionError(f"{source} row is not an object")
        typed = list(page)
        rows.extend(typed)
        try:
            advanced = int(typed[-1]["timestamp"]) + 1
        except (KeyError, TypeError, ValueError) as exc:
            raise AcquisitionError(f"{source} row has no whole timestamp") from exc
        if advanced <= cursor:
            raise AcquisitionError(f"{source} pagination did not advance")
        cursor = advanced
    return rows


def _format_duration(value: timedelta) -> str:
    seconds = int(value.total_seconds())
    if seconds % 86400 == 0:
        return f"{seconds // 86400}d"
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    return f"{seconds // 60}m"


__all__ = [
    "FUNDING_RATE_BUDGET",
    "FundingPagesStalled",
    "fetch_all_funding_rates",
    "funding_frame_from_records",
    "FUNDING_RATE_URL",
    "OPEN_INTEREST_URL",
    "TAKER_KLINES_URL",
    "fetch_funding_rates",
    "fetch_open_interest",
    "fetch_taker_volume",
    "plan_funding_archive_segments",
    "plan_metrics_archive_segments",
    "read_funding_archive",
    "read_metrics_archive",
    "read_taker_archive",
]

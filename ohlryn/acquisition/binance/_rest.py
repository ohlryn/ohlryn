"""Filling the archive's tail and its interior gaps from the klines REST endpoint.

The REST endpoints report open times in milliseconds on both markets, including
the spot market whose *archive* moved to microseconds in 2025 (verified against
both sources for the same candle on 2026-08-09). Normalising per source rather
than once at the end is what keeps a spot merge from combining two series that
are a thousand times apart.

Pagination stops when the cursor stops advancing, never when a page comes back
shorter than the limit that was asked for. The spot endpoint silently clamps
``limit`` to 1000 — measured: 1001, 1500 and 5000 all return exactly 1000 rows
with no error, while the futures endpoint rejects anything over 1500 with
``-1130`` — so a loop that reads a short page as "the end" would stop after one
page against any endpoint whose ceiling it does not already know.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import pandas as pd

from ohlryn.acquisition.errors import AcquisitionError, HttpRefusal, UnlistedSymbolError
from ohlryn.acquisition.pipeline import window_candle_limit
from ohlryn.acquisition.store import CANDLE_COLUMNS, canonical_candle_frame, empty_candle_frame
from ohlryn.acquisition.transfer import TransferPolicy, fetch

SPOT_KLINES_URL: Final = "https://api.binance.com/api/v3/klines"
FUTURES_KLINES_URL: Final = "https://fapi.binance.com/fapi/v1/klines"

_MILLISECOND = timedelta(milliseconds=1)
_OPEN_TIME = 0
_LAST_CANDLE_FIELD = 5
_BAD_REQUEST = 400
_INVALID_SYMBOL_CODE = -1121


def fetch_klines(
    client: Any,
    *,
    url: str,
    symbol: str,
    interval: str,
    start: datetime,
    end: datetime,
    timeframe: timedelta,
    page_size: int,
    policy: TransferPolicy,
    sleep: Any = time.sleep,
) -> pd.DataFrame:
    """Read every candle the endpoint has in ``[start, end]``, one page at a time."""

    if end < start:
        return empty_candle_frame()
    cursor = _to_millis(start)
    final = _to_millis(end)
    step = int(timeframe / _MILLISECOND)
    rows: list[list[Any]] = []
    while cursor <= final:
        page = _read_page(
            client,
            url=url,
            params={
                "symbol": symbol,
                "interval": interval,
                "startTime": cursor,
                "endTime": final,
                # Only as many candles as the rest of the window can hold: the
                # futures endpoint bills by page size, and a refresh asks for a
                # tail of one or two candles.
                "limit": window_candle_limit(
                    _from_millis(cursor),
                    _from_millis(final),
                    timeframe=timeframe,
                    ceiling=page_size,
                ),
            },
            policy=policy,
            sleep=sleep,
        )
        if not page:
            break
        rows.extend(page)
        advanced = _open_time_of(page[-1]) + step
        if advanced <= cursor:
            # The endpoint answered without moving forward. Continuing would
            # request the same window forever.
            break
        cursor = advanced
    return _rows_to_frame(rows)


def _read_page(
    client: Any,
    *,
    url: str,
    params: dict[str, str | int],
    policy: TransferPolicy,
    sleep: Any,
) -> list[list[Any]]:
    try:
        body = fetch(
            client,
            url,
            policy=policy,
            params=params,
            # A klines endpoint has no notion of an absent resource; a 404 here is
            # a fault, not the "this segment was never published" the archive means.
            absent_statuses=frozenset(),
            sleep=sleep,
        )
    except HttpRefusal as exc:
        if _is_invalid_symbol(exc):
            raise UnlistedSymbolError(
                f"{params['symbol']} is not a symbol of {url} (code -1121, Invalid symbol)"
            ) from exc
        raise
    if body is None:  # pragma: no cover - unreachable while absent_statuses is empty
        return []
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise AcquisitionError(f"klines response from {url} is not JSON: {exc}") from exc
    if not isinstance(payload, list):
        raise AcquisitionError(f"klines response from {url} is not a list of candles")
    return payload


def _is_invalid_symbol(refusal: HttpRefusal) -> bool:
    """Whether a 400 is Binance's "this symbol does not exist" (code -1121)."""

    if refusal.status != _BAD_REQUEST:
        return False
    try:
        payload = json.loads(refusal.body)
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("code") == _INVALID_SYMBOL_CODE


def _open_time_of(row: Any) -> int:
    if not isinstance(row, list) or len(row) <= _LAST_CANDLE_FIELD:
        raise AcquisitionError("klines response row does not carry six candle fields")
    try:
        return int(row[_OPEN_TIME])
    except (TypeError, ValueError) as exc:
        raise AcquisitionError("klines response open time is not a whole number") from exc


def _rows_to_frame(rows: list[list[Any]]) -> pd.DataFrame:
    if not rows:
        return empty_candle_frame()
    # A row too short to be a candle is already refused: a uniformly short page
    # by the open-time read above, and a ragged one by the canonical validation
    # below, which sees the missing field as a non-finite value.
    frame = pd.DataFrame(
        [row[: _LAST_CANDLE_FIELD + 1] for row in rows],
        columns=list(CANDLE_COLUMNS),
    )
    frame["date"] = pd.to_datetime(
        pd.to_numeric(frame["date"], errors="raise").astype("int64"),
        unit="ms",
        utc=True,
    )
    # Requested windows overlap by one candle where a gap fill meets stored
    # data, so the later statement of an open time wins before validation.
    frame = frame.drop_duplicates(subset=["date"], keep="last")
    return canonical_candle_frame(frame)


def _to_millis(value: datetime) -> int:
    moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return int(moment.timestamp() * 1000)


def _from_millis(value: int) -> datetime:
    return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=value)


__all__ = ["FUTURES_KLINES_URL", "SPOT_KLINES_URL", "fetch_klines"]

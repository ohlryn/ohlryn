"""Acquiring Bybit candles from the public V5 market endpoint.

Bybit publishes no klines archive, so the whole history comes over REST. Three
of its behaviours differ from Binance's in ways that are silent rather than
loud (measured 2026-08-09):

- **Errors arrive with HTTP 200.** An invalid symbol answers ``200`` with
  ``retCode: 10001``, so the envelope is the error channel and the status is
  not.
- **A window larger than ``limit`` is answered from the newest end**, ignoring
  ``start`` entirely: asking for 2024-01-01 onwards with ``limit=1000`` returns
  the last 1000 hours. Windows are therefore bounded before asking, which
  ``ohlryn.acquisition.pipeline`` owns because the direction differs by venue.
- **An unsupported interval is not refused.** ``interval=480`` answers
  ``retCode: 0``, ``retMsg: "OK"`` and an empty list, which is indistinguishable
  from a quiet market. The timeframe vocabulary is therefore checked here.

Rows come newest-first and carry no completeness flag, so the visibility cut is
the only thing that decides whether a candle is finished.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

import pandas as pd

from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.acquisition.pipeline import acquire_candles
from ohlryn.acquisition.result import CandleAcquisitionResult
from ohlryn.acquisition.store import CANDLE_COLUMNS, canonical_candle_frame, empty_candle_frame
from ohlryn.acquisition.transfer import TransferPolicy, fetch, open_client
from ohlryn.data import parse_timeframe

BYBIT_VENUE: Final = "bybit"
KLINE_URL: Final = "https://api.bybit.com/v5/market/kline"

# The endpoint clamps a larger request to this without saying so, and answers
# an over-large window from its newest end.
MAX_CANDLES_PER_REQUEST: Final = 1000

_SETTLE_CURRENCIES: Final = frozenset({"USDT", "USDC"})

# Bybit spells intervals as whole minutes, plus letters for the long ones. It
# publishes no 8h or 3d candle, so those timeframes are refused rather than
# requested and read as an empty market.
_INTERVALS: Final[dict[timedelta, str]] = {
    timedelta(minutes=1): "1",
    timedelta(minutes=3): "3",
    timedelta(minutes=5): "5",
    timedelta(minutes=15): "15",
    timedelta(minutes=30): "30",
    timedelta(hours=1): "60",
    timedelta(hours=2): "120",
    timedelta(hours=4): "240",
    timedelta(hours=6): "360",
    timedelta(hours=12): "720",
    timedelta(days=1): "D",
    timedelta(days=7): "W",
}

_ROW_FIELDS: Final = 7

# Bybit reports a rate limit through the envelope with HTTP 200, so these are
# the codes the transfer policy has to be told about; anything else in the
# envelope is a refusal that retrying cannot fix.
_RETRYABLE_CODES: Final = frozenset({10006, 10016, 10018, 10429})


class BybitCategory(StrEnum):
    """The product line a pair trades in, which the endpoint requires."""

    SPOT = "spot"
    LINEAR = "linear"


def category_for_pair(pair: str) -> BybitCategory:
    """Read the product line out of the pair symbol."""

    if ":" not in pair:
        return BybitCategory.SPOT
    settle = pair.rsplit(":", 1)[1].upper()
    if settle in _SETTLE_CURRENCIES:
        return BybitCategory.LINEAR
    raise AcquisitionError(
        f"{pair} settles in {settle}; only spot and linear (USDT/USDC) pairs are supported"
    )


def symbol_for_pair(pair: str) -> str:
    """``BTC/USDT:USDT`` -> ``BTCUSDT``."""

    return pair.rsplit(":", 1)[0].replace("/", "").upper()


def bybit_interval(timeframe: str) -> str:
    """Translate a canonical Ohlryn timeframe into a published interval.

    Checked here rather than left to the endpoint, which answers an interval it
    does not publish with success and no rows.
    """

    duration = parse_timeframe(timeframe)
    interval = _INTERVALS.get(duration)
    if interval is None:
        supported = ", ".join(_INTERVALS.values())
        raise AcquisitionError(f"Bybit publishes no {timeframe} klines; supported: {supported}")
    return interval


def download_bybit_candles(
    pair: str,
    timeframe: str,
    *,
    start: datetime,
    end: datetime,
    data_dir: Path,
    venue: str = BYBIT_VENUE,
    policy: TransferPolicy | None = None,
    as_of: datetime | None = None,
    client: Any | None = None,
) -> CandleAcquisitionResult:
    """Acquire ``pair`` candles into the file the backtest loader will open."""

    transfer = TransferPolicy() if policy is None else policy
    category = category_for_pair(pair)
    symbol = symbol_for_pair(pair)
    interval = bybit_interval(timeframe)

    session: Any = open_client(transfer) if client is None else client
    owns_client = client is None
    try:

        def read_range(window_start: datetime, window_end: datetime) -> pd.DataFrame:
            return read_klines(
                session,
                symbol=symbol,
                category=category,
                interval=interval,
                start=window_start,
                end=window_end,
                policy=transfer,
            )

        return acquire_candles(
            pair=pair,
            timeframe=timeframe,
            start=start,
            end=end,
            data_dir=data_dir,
            venue=venue,
            read_range=read_range,
            max_candles_per_window=MAX_CANDLES_PER_REQUEST,
            as_of=as_of,
        )
    finally:
        if owns_client:
            session.close()


def read_klines(
    client: Any,
    *,
    symbol: str,
    category: BybitCategory,
    interval: str,
    start: datetime,
    end: datetime,
    policy: TransferPolicy,
) -> pd.DataFrame:
    """Read one bounded window of candles."""

    if end < start:
        return empty_candle_frame()
    body = fetch(
        client,
        KLINE_URL,
        policy=policy,
        params={
            "category": category.value,
            "symbol": symbol,
            "interval": interval,
            "start": _to_millis(start),
            "end": _to_millis(end),
            "limit": MAX_CANDLES_PER_REQUEST,
        },
        # The endpoint reports every fault through its envelope, so an HTTP
        # status this layer would read as "absent" never arrives.
        absent_statuses=frozenset(),
        retryable_body=_is_rate_limited,
    )
    if body is None:  # pragma: no cover - unreachable while absent_statuses is empty
        return empty_candle_frame()
    return _parse_klines(body, symbol=symbol)


def _is_rate_limited(body: bytes) -> bool:
    """Whether a 200 body is Bybit saying "later" rather than "no"."""

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return False
    return isinstance(payload, dict) and payload.get("retCode") in _RETRYABLE_CODES


def _parse_klines(body: bytes, *, symbol: str) -> pd.DataFrame:
    payload = _decode_envelope(body, symbol=symbol)
    rows = payload.get("result", {}).get("list", [])
    if not isinstance(rows, list):
        raise AcquisitionError(f"Bybit kline response for {symbol} carries no candle list")
    if not rows:
        return empty_candle_frame()
    for row in rows:
        if not isinstance(row, list) or len(row) < _ROW_FIELDS:
            raise AcquisitionError(
                f"Bybit kline row for {symbol} does not carry {_ROW_FIELDS} fields"
            )
    # Rows arrive newest-first; the canonical frame sorts them.
    frame = pd.DataFrame([row[:6] for row in rows], columns=list(CANDLE_COLUMNS))
    frame["date"] = pd.to_datetime(
        pd.to_numeric(frame["date"], errors="raise").astype("int64"),
        unit="ms",
        utc=True,
    )
    return canonical_candle_frame(frame)


def _decode_envelope(body: bytes, *, symbol: str) -> Mapping[str, Any]:
    """Read the response envelope, whose ``retCode`` is the error channel.

    A rejected request arrives with HTTP 200, so treating the status as the
    verdict would read a refusal as an empty market.
    """

    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise AcquisitionError(f"Bybit response for {symbol} is not JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise AcquisitionError(f"Bybit response for {symbol} is not an envelope")
    code = payload.get("retCode")
    if code != 0:
        message = payload.get("retMsg", "")
        raise AcquisitionError(
            f"Bybit refused the request for {symbol}: {message} (retCode {code})"
        )
    return payload


def _to_millis(value: datetime) -> int:
    moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return int(moment.timestamp() * 1000)


__all__ = [
    "BYBIT_VENUE",
    "KLINE_URL",
    "MAX_CANDLES_PER_REQUEST",
    "BybitCategory",
    "bybit_interval",
    "category_for_pair",
    "download_bybit_candles",
    "read_klines",
    "symbol_for_pair",
]

"""Acquiring Hyperliquid candles from the public info endpoint.

One POST endpoint answers everything, and it differs from the other venues in
two ways that matter (measured 2026-08-09):

- **Only about 5000 candles are kept per interval**, which is days of history
  at one minute and years of it at one day. A request reaching further back is
  not refused and is not truncated to the newest rows either: ``startTime`` is
  clamped to where the data begins. Measured — 5001 hourly candles came back
  in full, while 5500, 6000, 8000 and 20000 all answered with the same 5004
  rows starting at the same instant. So a window that reaches past retention
  answers with everything there is, and the absence is real rather than a page
  boundary.
- **Rows are objects whose fields read ``o, c, h, l``** — close before high.
  Reading them by name is the only safe way; anything positional silently swaps
  the close and the high.

Rows arrive oldest-first and carry ``T``, the interval's end, but no
completeness flag, so the visibility cut is what decides whether a candle is
finished.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import pandas as pd

from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.acquisition.pipeline import acquire_candles
from ohlryn.acquisition.result import CandleAcquisitionResult
from ohlryn.acquisition.store import CANDLE_COLUMNS, canonical_candle_frame, empty_candle_frame
from ohlryn.acquisition.transfer import TransferPolicy, fetch, open_client
from ohlryn.data import parse_timeframe

HYPERLIQUID_VENUE: Final = "hyperliquid"
INFO_URL: Final = "https://api.hyperliquid.xyz/info"

# No page cap was observed in this range — 5001 candles came back in one
# response. This is a self-imposed bound on how much is asked for at once, kept
# uniform with the other venues rather than because the endpoint requires it.
MAX_CANDLES_PER_REQUEST: Final = 5000

_SETTLE_CURRENCIES: Final = frozenset({"USDC"})

_INTERVALS: Final[dict[timedelta, str]] = {
    timedelta(minutes=1): "1m",
    timedelta(minutes=3): "3m",
    timedelta(minutes=5): "5m",
    timedelta(minutes=15): "15m",
    timedelta(minutes=30): "30m",
    timedelta(hours=1): "1h",
    timedelta(hours=2): "2h",
    timedelta(hours=4): "4h",
    timedelta(hours=8): "8h",
    timedelta(hours=12): "12h",
    timedelta(days=1): "1d",
    timedelta(days=3): "3d",
    timedelta(days=7): "1w",
}

# Field names, not positions: the object lists close before high.
_OPEN_TIME = "t"
_PRICE_FIELDS: Final = ("o", "h", "l", "c", "v")


def coin_for_pair(pair: str) -> str:
    """``BTC/USDC:USDC`` -> ``BTC``.

    Hyperliquid names a perpetual by its base asset alone, and those names are
    case-sensitive: the densely-priced assets are published with a lowercase
    prefix, as ``kPEPE`` and ``kBONK``. The base is passed through as written
    rather than upper-cased, because an unknown coin answers with an empty list
    rather than an error and would read as a quiet market.
    """

    if ":" not in pair:
        raise AcquisitionError(
            f"{pair} names no settlement currency; only USDC perpetuals are supported"
        )
    settle = pair.rsplit(":", 1)[1].upper()
    if settle not in _SETTLE_CURRENCIES:
        raise AcquisitionError(
            f"{pair} settles in {settle}; only USDC perpetuals are supported"
        )
    return pair.rsplit(":", 1)[0].split("/", 1)[0]


def hyperliquid_interval(timeframe: str) -> str:
    """Translate a canonical Ohlryn timeframe into a published interval."""

    duration = parse_timeframe(timeframe)
    interval = _INTERVALS.get(duration)
    if interval is None:
        supported = ", ".join(_INTERVALS.values())
        raise AcquisitionError(
            f"Hyperliquid publishes no {timeframe} candles; supported: {supported}"
        )
    return interval


def download_hyperliquid_candles(
    pair: str,
    timeframe: str,
    *,
    start: datetime,
    end: datetime,
    data_dir: Path,
    venue: str = HYPERLIQUID_VENUE,
    policy: TransferPolicy | None = None,
    as_of: datetime | None = None,
    client: Any | None = None,
) -> CandleAcquisitionResult:
    """Acquire ``pair`` candles into the file the backtest loader will open."""

    transfer = TransferPolicy() if policy is None else policy
    coin = coin_for_pair(pair)
    interval = hyperliquid_interval(timeframe)

    session: Any = open_client(transfer) if client is None else client
    owns_client = client is None
    try:

        def read_range(window_start: datetime, window_end: datetime) -> pd.DataFrame:
            return read_candle_snapshot(
                session,
                coin=coin,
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


def read_candle_snapshot(
    client: Any,
    *,
    coin: str,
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
        INFO_URL,
        policy=policy,
        json_body={
            "type": "candleSnapshot",
            "req": {
                "coin": coin,
                "interval": interval,
                "startTime": _to_millis(start),
                "endTime": _to_millis(end),
            },
        },
        absent_statuses=frozenset(),
    )
    if body is None:  # pragma: no cover - unreachable while absent_statuses is empty
        return empty_candle_frame()
    return _parse_snapshot(body, coin=coin)


def _parse_snapshot(body: bytes, *, coin: str) -> pd.DataFrame:
    try:
        rows = json.loads(body)
    except json.JSONDecodeError as exc:
        raise AcquisitionError(f"Hyperliquid response for {coin} is not JSON: {exc}") from exc
    if not isinstance(rows, list):
        raise AcquisitionError(f"Hyperliquid response for {coin} is not a list of candles")
    if not rows:
        return empty_candle_frame()
    for row in rows:
        if not isinstance(row, dict):
            raise AcquisitionError(f"Hyperliquid candle for {coin} is not an object")
        missing = [name for name in (_OPEN_TIME, *_PRICE_FIELDS) if name not in row]
        if missing:
            raise AcquisitionError(
                f"Hyperliquid candle for {coin} is missing field {missing[0]!r}"
            )
    frame = pd.DataFrame(
        [[row[_OPEN_TIME], *(row[name] for name in _PRICE_FIELDS)] for row in rows],
        columns=list(CANDLE_COLUMNS),
    )
    frame["date"] = pd.to_datetime(
        pd.to_numeric(frame["date"], errors="raise").astype("int64"),
        unit="ms",
        utc=True,
    )
    return canonical_candle_frame(frame)


def _to_millis(value: datetime) -> int:
    moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return int(moment.timestamp() * 1000)


__all__ = [
    "HYPERLIQUID_VENUE",
    "INFO_URL",
    "MAX_CANDLES_PER_REQUEST",
    "coin_for_pair",
    "download_hyperliquid_candles",
    "hyperliquid_interval",
    "read_candle_snapshot",
]

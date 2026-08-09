"""Acquiring Binance candles from the public archive and the public REST API.

Two sources answer one question. ``data.binance.vision`` publishes bulk zipped
CSV per month and per day and carries the whole history cheaply; the klines
REST endpoint carries the recent days the archive has not published yet and
whatever the archive is missing in between. Neither needs credentials.

Which market a pair belongs to is read from the pair itself — ``BTC/USDT`` is
spot and ``BTC/USDT:USDT`` is a USD-margined future — rather than from a second
argument that can disagree with it.

Binance is the one venue here that honours ``startTime`` when a window holds
more candles than it will return, so its reader is handed whole windows and
paginates them itself. The venues that truncate from the newest end instead are
handed bounded windows by ``ohlryn.acquisition.pipeline``.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

import pandas as pd

from ohlryn.acquisition.binance._archive import (
    ArchiveSegment,
    plan_archive_segments,
    read_archive_frame,
    verify_checksum,
)
from ohlryn.acquisition.binance._rest import FUTURES_KLINES_URL, SPOT_KLINES_URL, fetch_klines
from ohlryn.acquisition.errors import AcquisitionDependencyError, AcquisitionError
from ohlryn.acquisition.pipeline import BulkOutcome, acquire_candles
from ohlryn.acquisition.result import CandleAcquisitionResult, UnavailableSegment
from ohlryn.acquisition.transfer import TransferPolicy, fetch, open_client
from ohlryn.data import parse_timeframe

logger = logging.getLogger(__name__)

BINANCE_VENUE: Final = "binance"

# The archive publishes a day's file after that day closes plus processing time.
# This only decides where the bulk plan stops asking; the REST phase resumes
# from whatever the archive actually delivered, so a wrong guess here costs
# requests rather than candles.
_ARCHIVE_PUBLICATION_LAG: Final = timedelta(days=2)

_SETTLE_CURRENCIES: Final = frozenset({"USDT", "USDC"})

# The published interval vocabulary, keyed by the duration Ohlryn parses to.
# ``1M`` has no fixed duration and is not a timeframe this package accepts.
_INTERVALS: Final[dict[timedelta, str]] = {
    timedelta(minutes=1): "1m",
    timedelta(minutes=3): "3m",
    timedelta(minutes=5): "5m",
    timedelta(minutes=15): "15m",
    timedelta(minutes=30): "30m",
    timedelta(hours=1): "1h",
    timedelta(hours=2): "2h",
    timedelta(hours=4): "4h",
    timedelta(hours=6): "6h",
    timedelta(hours=8): "8h",
    timedelta(hours=12): "12h",
    timedelta(days=1): "1d",
    timedelta(days=3): "3d",
    timedelta(days=7): "1w",
}


class BinanceMarket(StrEnum):
    """The market a pair trades on, which decides both of its sources."""

    SPOT = "spot"
    USD_M_FUTURES = "usd-m-futures"

    @property
    def vision_segment(self) -> str:
        return "spot" if self is BinanceMarket.SPOT else "futures/um"

    @property
    def klines_url(self) -> str:
        return SPOT_KLINES_URL if self is BinanceMarket.SPOT else FUTURES_KLINES_URL

    @property
    def page_size(self) -> int:
        """The largest page the endpoint honours.

        Spot clamps a larger request to 1000 without saying so; futures rejects
        one. Asking for exactly the ceiling avoids relying on either behaviour.
        """

        return 1000 if self is BinanceMarket.SPOT else 1500


def market_for_pair(pair: str) -> BinanceMarket:
    """Read the market out of the pair symbol."""

    if ":" not in pair:
        return BinanceMarket.SPOT
    settle = pair.rsplit(":", 1)[1].upper()
    if settle in _SETTLE_CURRENCIES:
        return BinanceMarket.USD_M_FUTURES
    raise AcquisitionError(
        f"{pair} settles in {settle}; only spot and USD-margined futures are supported"
    )


def symbol_for_pair(pair: str) -> str:
    """``BTC/USDT:USDT`` -> ``BTCUSDT``."""

    return pair.rsplit(":", 1)[0].replace("/", "").upper()


def binance_interval(timeframe: str) -> str:
    """Translate a canonical Ohlryn timeframe into a published interval."""

    duration = parse_timeframe(timeframe)
    interval = _INTERVALS.get(duration)
    if interval is None:
        supported = ", ".join(_INTERVALS.values())
        raise AcquisitionError(f"Binance publishes no {timeframe} klines; supported: {supported}")
    return interval


def download_binance_candles(
    pair: str,
    timeframe: str,
    *,
    start: datetime,
    end: datetime,
    data_dir: Path,
    venue: str = BINANCE_VENUE,
    policy: TransferPolicy | None = None,
    verify_checksums: bool = True,
    as_of: datetime | None = None,
    client: Any | None = None,
) -> CandleAcquisitionResult:
    """Acquire ``pair`` candles into the file the backtest loader will open.

    Existing candles are kept and merged with, never replaced wholesale, and
    the last stored candle is re-fetched so one written before it closed is
    corrected. Only candles whose interval has ended by ``as_of`` are stored.
    """

    transfer = TransferPolicy() if policy is None else policy
    market = market_for_pair(pair)
    symbol = symbol_for_pair(pair)
    interval = binance_interval(timeframe)
    step = parse_timeframe(timeframe)

    session: Any = open_client(transfer) if client is None else client
    owns_client = client is None
    try:

        def bulk(bulk_start: datetime, bulk_end: datetime) -> BulkOutcome:
            return _download_archive(
                session,
                symbol=symbol,
                interval=interval,
                market=market,
                start=bulk_start,
                end=bulk_end,
                timeframe=step,
                policy=transfer,
                verify_checksums=verify_checksums,
            )

        def read_range(window_start: datetime, window_end: datetime) -> pd.DataFrame:
            return fetch_klines(
                session,
                url=market.klines_url,
                symbol=symbol,
                interval=interval,
                start=window_start,
                end=window_end,
                timeframe=step,
                page_size=market.page_size,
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
            # Binance honours the window it is given and pages through it from
            # the start, so it needs no bounding here.
            max_candles_per_window=None,
            bulk=bulk,
            as_of=as_of,
        )
    finally:
        if owns_client:
            session.close()


def _download_archive(
    client: Any,
    *,
    symbol: str,
    interval: str,
    market: BinanceMarket,
    start: datetime,
    end: datetime,
    timeframe: timedelta,
    policy: TransferPolicy,
    verify_checksums: bool,
) -> BulkOutcome:
    segments = plan_archive_segments(
        symbol=symbol,
        interval=interval,
        market_segment=market.vision_segment,
        start=start.date(),
        end=(end - _ARCHIVE_PUBLICATION_LAG).date(),
    )
    if not segments:
        return BulkOutcome()

    def read(segment: ArchiveSegment) -> tuple[pd.DataFrame | None, UnavailableSegment | None]:
        try:
            return (
                _read_segment(
                    client,
                    segment,
                    timeframe=timeframe,
                    policy=policy,
                    verify_checksums=verify_checksums,
                ),
                None,
            )
        except AcquisitionDependencyError:
            raise
        except AcquisitionError as exc:
            # One unreadable segment does not invalidate the rest of a long
            # download, but its bytes are not used and the caller is told.
            logger.warning("archive segment %s unavailable: %s", segment.name, exc)
            return None, UnavailableSegment(segment.name, str(exc))

    with ThreadPoolExecutor(max_workers=policy.concurrency) as pool:
        outcomes = list(pool.map(read, segments))

    return BulkOutcome(
        frames=[frame for frame, _ in outcomes if frame is not None and not frame.empty],
        unavailable=tuple(failure for _, failure in outcomes if failure is not None),
    )


def _read_segment(
    client: Any,
    segment: ArchiveSegment,
    *,
    timeframe: timedelta,
    policy: TransferPolicy,
    verify_checksums: bool,
) -> pd.DataFrame | None:
    payload = fetch(client, segment.url, policy=policy)
    if payload is None:
        # Never published: before listing, or a day the archive does not carry.
        return None
    if verify_checksums:
        published = fetch(client, segment.checksum_url, policy=policy)
        if published is None:
            raise AcquisitionError(
                f"archive {segment.name} publishes no checksum to verify it against; "
                "pass verify_checksums=False to accept it unverified"
            )
        verify_checksum(payload, published, name=segment.name)
    return read_archive_frame(payload, segment=segment, timeframe=timeframe)


__all__ = [
    "BINANCE_VENUE",
    "BinanceMarket",
    "binance_interval",
    "download_binance_candles",
    "market_for_pair",
    "symbol_for_pair",
]

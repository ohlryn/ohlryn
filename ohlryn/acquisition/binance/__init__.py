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
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import partial
from pathlib import Path
from threading import RLock
from typing import Any, Final

import pandas as pd

from ohlryn.acquisition.availability import AvailabilityBoundary
from ohlryn.acquisition.binance._archive import (
    ArchiveSegment,
    plan_archive_segments,
    read_archive_frame,
    verify_checksum,
)
from ohlryn.acquisition.binance._instruments import (
    FUTURES_EXCHANGE_INFO_URL,
    SPOT_EXCHANGE_INFO_URL,
    normalize_instrument,
    read_exchange_info,
    select_entry,
)
from ohlryn.acquisition.binance._rest import FUTURES_KLINES_URL, SPOT_KLINES_URL, fetch_klines
from ohlryn.acquisition.binance._series import (
    FundingPagesStalled,
    _require_statistics_timeframe,
    fetch_all_funding_rates,
    fetch_funding_rates,
    fetch_open_interest,
    fetch_taker_volume,
    funding_frame_from_records,
    plan_funding_archive_segments,
    plan_metrics_archive_segments,
    read_funding_archive,
    read_metrics_archive,
    read_taker_archive,
)
from ohlryn.acquisition.control import check_cancelled, inherit_scope, observe
from ohlryn.acquisition.errors import (
    AcquisitionDependencyError,
    AcquisitionError,
    HttpRefusal,
    UnlistedSymbolError,
)
from ohlryn.acquisition.instruments import (
    InstrumentAcquisitionResult,
    InstrumentSnapshot,
    acquire_instrument,
    require_pairs,
)
from ohlryn.acquisition.pipeline import BulkOutcome, acquire_candles, as_utc
from ohlryn.acquisition.result import (
    CandleAcquisitionResult,
    SeriesAcquisitionResult,
    UnavailableSegment,
)
from ohlryn.acquisition.series import (
    publish_series,
    read_stored_series,
    resolve_series_destination,
    series_resume_point,
)
from ohlryn.acquisition.store import empty_candle_frame
from ohlryn.acquisition.transfer import TransferPolicy, fetch, open_client
from ohlryn.data import parse_timeframe
from ohlryn.instrument_classification import (
    UniverseMetadataRecord,
    record_binance_universe_metadata,
    unclassified_pairs,
)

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
    by_market: dict[BinanceMarket, Mapping[str, Any] | AcquisitionError] | None = None,
) -> CandleAcquisitionResult:
    """Acquire ``pair`` candles into the file the backtest loader will open.

    Existing candles are kept and merged with, never replaced wholesale, and
    the last stored candle is re-fetched so one written before it closed is
    corrected. Only candles whose interval has ended by ``as_of`` are stored.
    ``by_market`` shares one ``exchangeInfo`` across downloads (see
    ``BinanceCandleBatch``).
    """

    transfer = TransferPolicy() if policy is None else policy
    market = market_for_pair(pair)
    symbol = symbol_for_pair(pair)
    interval = binance_interval(timeframe)
    step = parse_timeframe(timeframe)
    moment = as_utc(datetime.now(tz=UTC) if as_of is None else as_of)

    session: Any = open_client(transfer) if client is None else client
    owns_client = client is None
    try:
        availability = _read_binance_availability(
            session,
            market=market,
            symbol=symbol,
            policy=transfer,
            by_market=by_market,
        )

        def bulk(bulk_start: datetime, bulk_end: datetime) -> BulkOutcome:
            return _download_archive(
                session,
                symbol=symbol,
                interval=interval,
                market=market,
                start=bulk_start,
                end=bulk_end,
                as_of=moment,
                timeframe=step,
                policy=transfer,
                verify_checksums=verify_checksums,
            )

        rest_unavailable: list[UnavailableSegment] = []

        def read_range(window_start: datetime, window_end: datetime) -> pd.DataFrame:
            if rest_unavailable:
                return empty_candle_frame()
            try:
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
            except UnlistedSymbolError as exc:
                # Positive REST unavailability does not invalidate archived
                # historical candles. Preserve those rows and mark the refusal.
                rest_unavailable.append(
                    UnavailableSegment(
                        f"Binance klines {symbol}",
                        str(exc),
                        unlisted=True,
                    )
                )
                return empty_candle_frame()

        result = acquire_candles(
            pair=pair,
            timeframe=timeframe,
            start=start,
            end=end,
            data_dir=data_dir,
            venue=venue,
            read_range=read_range,
            max_candles_per_window=None,
            bulk=bulk,
            availability=availability,
            as_of=moment,
        )
        return (
            replace(
                result,
                unavailable_segments=(*result.unavailable_segments, *rest_unavailable),
                source_answered_gaps=False,
            )
            if rest_unavailable
            else result
        )
    finally:
        if owns_client:
            session.close()


def download_binance_instruments(
    pairs: Any,
    *,
    data_dir: Path,
    venue: str = BINANCE_VENUE,
    policy: TransferPolicy | None = None,
    as_of: datetime | None = None,
    client: Any | None = None,
    by_market: dict[BinanceMarket, Mapping[str, Any] | AcquisitionError] | None = None,
) -> tuple[InstrumentAcquisitionResult, ...]:
    """Record what Binance publishes about each pair's execution constraints.

    Every pair is answered, including one that fails: a metadata failure is a
    result rather than an exception, so it can neither take down the candles a
    caller already has nor hide inside their success.

    Pairs are taken together rather than one at a time because the USDⓈ-M
    endpoint ignores ``symbol`` and answers with every listed contract. One
    response therefore serves every futures pair in the request, while spot is
    asked for by name so one unlisted symbol cannot refuse the whole batch.
    """

    requested = require_pairs(pairs)
    transfer = TransferPolicy() if policy is None else policy
    moment = datetime.now(tz=UTC) if as_of is None else as_utc(as_of)
    session: Any = open_client(transfer) if client is None else client
    owns_client = client is None
    by_market = {} if by_market is None else by_market
    # ``partial`` rather than a lambda: these closures are built one per pair in
    # a loop, and a lambda would leave every one of them reading the last pair.
    read_instrument = partial(
        _read_binance_instrument,
        session,
        policy=transfer,
        observed_at=moment,
        by_market=by_market,
    )
    try:
        return tuple(
            acquire_instrument(
                pair,
                data_dir=data_dir,
                venue=venue,
                read=partial(read_instrument, pair=pair),
            )
            for pair in requested
        )
    finally:
        if owns_client:
            session.close()


def download_binance_universe_metadata(
    *,
    data_dir: Path,
    venue: str = BINANCE_VENUE,
    policy: TransferPolicy | None = None,
    client: Any | None = None,
    by_market: dict[BinanceMarket, Mapping[str, Any] | AcquisitionError] | None = None,
) -> UniverseMetadataRecord:
    """Preserve USDⓈ-M product classifications a selector reads offline.

    The response is the same ``exchangeInfo`` the candle and instrument jobs
    already share, so recording it costs no request of its own in a download
    that asked for a perpetual. It is stored only when it adds evidence.
    """

    transfer = TransferPolicy() if policy is None else policy
    session: Any = open_client(transfer) if client is None else client
    try:
        payload = _shared_exchange_info(
            session,
            market=BinanceMarket.USD_M_FUTURES,
            policy=transfer,
            by_market={} if by_market is None else by_market,
        )
    finally:
        if client is None:
            session.close()
    return record_binance_universe_metadata(payload, data_dir=data_dir, venue=venue)


def unclassified_binance_pairs(
    pairs: Any,
    *,
    data_dir: Path,
    venue: str = BINANCE_VENUE,
    policy: TransferPolicy | None = None,
    client: Any | None = None,
    by_market: dict[BinanceMarket, Mapping[str, Any] | AcquisitionError] | None = None,
) -> tuple[str, ...]:
    """The perpetuals a selector-only backtest still could not classify.

    The evidence is what the store will hold once a download that records
    universe metadata finishes: every preserved observation, plus the
    ``exchangeInfo`` it shares with that recording -- asked for only when the
    preserved ones leave some pair unknown. An unanswered listing adds nothing,
    as the recording it would have fed fails too.
    """

    transfer = TransferPolicy() if policy is None else policy

    def observe() -> Mapping[str, Any] | None:
        session: Any = open_client(transfer) if client is None else client
        try:
            return _shared_exchange_info(
                session,
                market=BinanceMarket.USD_M_FUTURES,
                policy=transfer,
                by_market={} if by_market is None else by_market,
            )
        except AcquisitionError:
            return None
        finally:
            if client is None:
                session.close()

    return unclassified_pairs(require_pairs(pairs), data_dir=data_dir, venue=venue, observe=observe)


def trading_binance_pairs(
    pairs: Any,
    *,
    policy: TransferPolicy | None = None,
    client: Any | None = None,
) -> frozenset[str]:
    """The requested pairs Binance lists as trading right now.

    One ``exchangeInfo`` per market answers for every pair in it, so asking
    about hundreds of contracts costs one request, not hundreds. A pair the
    response does not list, or lists in any status but ``TRADING``, is not
    trading; a response that cannot be read is an error, never "nothing lists".
    """

    requested = require_pairs(pairs)
    transfer = TransferPolicy() if policy is None else policy
    session: Any = open_client(transfer) if client is None else client
    trading: dict[BinanceMarket, set[str]] = {}
    try:
        for pair in requested:
            market = market_for_pair(pair)
            if market not in trading:
                payload = _exchange_info(session, market=market, symbol=None, policy=transfer)
                trading[market] = {
                    item["symbol"]
                    for item in payload["symbols"]
                    if isinstance(item, dict) and item.get("status") == "TRADING"
                }
        return frozenset(
            pair for pair in requested if symbol_for_pair(pair) in trading[market_for_pair(pair)]
        )
    finally:
        if client is None:
            session.close()


def _read_binance_instrument(
    client: Any,
    *,
    pair: str,
    policy: TransferPolicy,
    observed_at: datetime,
    by_market: dict[BinanceMarket, Mapping[str, Any] | AcquisitionError],
) -> InstrumentSnapshot:
    market = market_for_pair(pair)
    symbol = symbol_for_pair(pair)
    spot = market is BinanceMarket.SPOT
    # Spot answers about the symbol it was asked for, so it is asked per pair
    # and a failure belongs to that pair alone. Futures answers about every
    # listed contract whatever it is asked, so one response serves them all.
    payload = (
        _exchange_info(client, market=market, symbol=symbol, policy=policy)
        if spot
        else _shared_exchange_info(client, market=market, policy=policy, by_market=by_market)
    )
    return normalize_instrument(
        select_entry(payload, symbol=symbol, market=market.value),
        market=market.value,
        symbol=symbol,
        pair=pair,
        observed_at=observed_at,
        spot=spot,
    )


class SharedExchangeInfo(dict[BinanceMarket, Mapping[str, Any] | AcquisitionError]):
    """One single-flight exchangeInfo cache shared by CLI jobs and metadata."""

    def __init__(self) -> None:
        super().__init__()
        self.lock = RLock()

    @contextmanager
    def guard(self) -> Iterator[None]:
        while not self.lock.acquire(timeout=0.1):
            observe("shared")
        try:
            check_cancelled()
            yield
        finally:
            self.lock.release()


def _shared_exchange_info(
    client: Any,
    *,
    market: BinanceMarket,
    policy: TransferPolicy,
    by_market: dict[BinanceMarket, Mapping[str, Any] | AcquisitionError],
) -> Mapping[str, Any]:
    """One response per market per run, and one outage per market too.

    The megabyte the futures endpoint returns is paid for once. The failure is
    remembered as well as the success: ten futures pairs would otherwise each
    spend the whole retry budget rediscovering the same outage.
    """

    with by_market.guard() if isinstance(by_market, SharedExchangeInfo) else nullcontext():
        check_cancelled()
        if market not in by_market:
            try:
                by_market[market] = _exchange_info(
                    client, market=market, symbol=None, policy=policy
                )
            except AcquisitionError as exc:
                by_market[market] = exc
        remembered = by_market[market]
    if isinstance(remembered, AcquisitionError):
        raise remembered
    return remembered


def _exchange_info(
    client: Any,
    *,
    market: BinanceMarket,
    symbol: str | None,
    policy: TransferPolicy,
) -> Mapping[str, Any]:
    url = SPOT_EXCHANGE_INFO_URL if market is BinanceMarket.SPOT else FUTURES_EXCHANGE_INFO_URL
    return read_exchange_info(client, url=url, symbol=symbol, policy=policy)


def _read_binance_availability(
    client: Any,
    *,
    market: BinanceMarket,
    symbol: str,
    policy: TransferPolicy,
    by_market: dict[BinanceMarket, Mapping[str, Any] | AcquisitionError] | None = None,
) -> AvailabilityBoundary | None:
    """Read the futures onboard date; spot publishes no equivalent field.

    ``by_market`` shares one ``exchangeInfo`` across a batch of pairs: the
    futures response is a megabyte about every listed contract, and asking it
    again per pair asked it hundreds of times for one sampletrend refresh.
    """

    if market is BinanceMarket.SPOT:
        return None
    try:
        payload = (
            _exchange_info(client, market=market, symbol=None, policy=policy)
            if by_market is None
            else _shared_exchange_info(client, market=market, policy=policy, by_market=by_market)
        )
        entry = select_entry(payload, symbol=symbol, market=market.value)
        return AvailabilityBoundary.from_milliseconds(
            entry.get("onboardDate"),
            evidence="Binance USD-M exchangeInfo onboardDate",
        )
    except AcquisitionError as exc:
        logger.warning("Binance availability evidence unavailable for %s: %s", symbol, exc)
        return None


def _download_archive(
    client: Any,
    *,
    symbol: str,
    interval: str,
    market: BinanceMarket,
    start: datetime,
    end: datetime,
    as_of: datetime,
    timeframe: timedelta,
    policy: TransferPolicy,
    verify_checksums: bool,
) -> BulkOutcome:
    segments = plan_archive_segments(
        symbol=symbol,
        interval=interval,
        market_segment=market.vision_segment,
        start=start.date(),
        end=min(end, as_of - _ARCHIVE_PUBLICATION_LAG).date(),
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
        outcomes = list(pool.map(inherit_scope(read), segments))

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


def _require_derivative_pair(pair: str) -> str:
    market = market_for_pair(pair)
    if market is not BinanceMarket.USD_M_FUTURES:
        raise AcquisitionError(
            f"{pair} is spot; funding, open interest and taker volume require "
            "a USD-margined futures pair"
        )
    return symbol_for_pair(pair)


def _series_resume_point(
    pair: str,
    timeframe: str,
    kind: str,
    *,
    data_dir: Path,
    venue: str,
    requested_start: datetime,
    incremental: bool = False,
) -> datetime:
    destination = resolve_series_destination(
        pair,
        timeframe,
        kind,
        data_dir=data_dir,
        venue=venue,
    )
    stored = read_stored_series(destination, kind=kind, timeframe=timeframe)
    return series_resume_point(
        stored,
        requested_start,
        incremental=incremental,
    )


def _download_series_segments(
    client: Any,
    segments: tuple[ArchiveSegment, ...],
    *,
    policy: TransferPolicy,
    verify_checksums: bool,
    reader: Any,
) -> tuple[
    list[pd.DataFrame],
    tuple[UnavailableSegment, ...],
    tuple[ArchiveSegment, ...],
]:
    """Read independent archives while retaining every unpublished segment."""

    def read(
        segment: ArchiveSegment,
    ) -> tuple[pd.DataFrame | None, UnavailableSegment | None, datetime | None]:
        try:
            payload = fetch(client, segment.url, policy=policy)
            if payload is None:
                return None, None, segment.start
            if verify_checksums:
                published = fetch(client, segment.checksum_url, policy=policy)
                if published is None:
                    raise AcquisitionError(
                        f"archive {segment.name} publishes no checksum to verify it against; "
                        "pass verify_checksums=False to accept it unverified"
                    )
                verify_checksum(payload, published, name=segment.name)
            return reader(payload, segment), None, None
        except AcquisitionDependencyError:
            raise
        except AcquisitionError as exc:
            logger.warning("archive segment %s unavailable: %s", segment.name, exc)
            return None, UnavailableSegment(segment.name, str(exc)), segment.start

    with ThreadPoolExecutor(max_workers=policy.concurrency) as pool:
        outcomes = list(pool.map(inherit_scope(read), segments))
    uncovered_starts = {start for _, _, start in outcomes if start is not None}
    return (
        [frame for frame, _, _ in outcomes if frame is not None and not frame.empty],
        tuple(failure for _, failure, _ in outcomes if failure is not None),
        tuple(segment for segment in segments if segment.start in uncovered_starts),
    )


def _rest_outcome(
    read: Any,
    *,
    name: str,
) -> tuple[pd.DataFrame | None, tuple[UnavailableSegment, ...]]:
    try:
        return read(), ()
    except AcquisitionDependencyError:
        raise
    except AcquisitionError as exc:
        logger.warning("%s unavailable: %s", name, exc)
        return None, (UnavailableSegment(name, str(exc)),)


def download_binance_funding_rate(
    pair: str,
    *,
    start: datetime,
    end: datetime,
    data_dir: Path,
    venue: str = BINANCE_VENUE,
    incremental: bool = False,
    policy: TransferPolicy | None = None,
    verify_checksums: bool = True,
    as_of: datetime | None = None,
    client: Any | None = None,
    by_market: dict[BinanceMarket, Mapping[str, Any] | AcquisitionError] | None = None,
) -> SeriesAcquisitionResult:
    """Acquire actual USD-M funding settlements from archive plus REST.

    ``incremental=True`` treats an existing published prefix as covered and
    resumes from its latest observation.  The default honours an older start as
    an explicit backfill request. ``by_market`` shares one ``exchangeInfo``
    across downloads (see ``BinanceCandleBatch``).
    """

    transfer = TransferPolicy() if policy is None else policy
    session: Any = open_client(transfer) if client is None else client
    owns_client = client is None
    try:
        return _download_funding(
            pair,
            start=start,
            end=end,
            data_dir=data_dir,
            venue=venue,
            incremental=incremental,
            policy=transfer,
            verify_checksums=verify_checksums,
            as_of=as_of,
            session=session,
            by_market=by_market,
        )
    finally:
        if owns_client:
            session.close()


def _download_funding(
    pair: str,
    *,
    start: datetime,
    end: datetime,
    data_dir: Path,
    venue: str,
    incremental: bool,
    policy: TransferPolicy,
    verify_checksums: bool,
    as_of: datetime | None,
    session: Any,
    by_market: dict[BinanceMarket, Mapping[str, Any] | AcquisitionError] | None = None,
    read_tail: Any = None,
) -> SeriesAcquisitionResult:
    transfer = policy
    symbol = _require_derivative_pair(pair)
    moment = datetime.now(tz=UTC) if as_of is None else as_utc(as_of)
    window_start, window_end = as_utc(start), as_utc(end)
    tail = read_tail or (
        lambda symbol, start, end: fetch_funding_rates(
            session, symbol=symbol, start=start, end=end, policy=transfer
        )
    )
    availability = _read_binance_availability(
        session,
        market=BinanceMarket.USD_M_FUTURES,
        symbol=symbol,
        policy=transfer,
        by_market=by_market,
    )
    source_start = window_start if availability is None else availability.clamp(window_start)
    fetch_start = _series_resume_point(
        pair,
        "8h",
        "funding_rate",
        data_dir=data_dir,
        venue=venue,
        requested_start=source_start,
        incremental=incremental,
    )
    archive_end = min(window_end, moment - _ARCHIVE_PUBLICATION_LAG)
    # From the first of the month the fetch starts in, not from the fetch start:
    # archives are whole months, and a start on any other day planned none at
    # all -- so a pair asked for from its first candle read its whole history
    # over REST, a page per 333 days per pair. The month's rows before the
    # start are dropped below.
    segments = plan_funding_archive_segments(
        symbol=symbol,
        start=fetch_start.date().replace(day=1),
        end=archive_end.date(),
    )
    archived, unavailable, uncovered = _download_series_segments(
        session,
        segments,
        policy=transfer,
        verify_checksums=verify_checksums,
        reader=lambda payload, segment: read_funding_archive(
            payload,
            segment=segment,
        ),
    )
    frames = [
        kept.reset_index(drop=True)
        for frame in archived
        if not (kept := frame.loc[frame["date"] >= fetch_start]).empty
    ]
    delivered = [frame["date"].max().to_pydatetime() for frame in frames]
    tail_start = max(delivered) + timedelta(milliseconds=1) if delivered else fetch_start
    if uncovered:
        tail_start = min(tail_start, min(segment.start for segment in uncovered))
    tail_start = max(tail_start, fetch_start)
    rest, rest_unavailable = _rest_outcome(
        lambda: tail(symbol, tail_start, min(window_end, moment)),
        name=f"Binance funding REST {tail_start.isoformat()}..{window_end.isoformat()}",
    )
    if rest is not None:
        frames.append(rest)
    return publish_series(
        pair=pair,
        timeframe="8h",
        kind="funding_rate",
        start=window_start,
        end=window_end,
        data_dir=data_dir,
        venue=venue,
        frames=frames,
        unavailable_segments=(*unavailable, *rest_unavailable),
        availability=availability,
        as_of=moment,
    )


#: How far back from the refresh a pair's REST tail may start and still be read
#: in bulk. The bulk read pages 1000 rows at a time, and a cloud IP sending a
#: stream of those is refused for minutes (see ``_SYMBOL_FUNDING_PAGE_SIZE``):
#: a day of every symbol is about six of them, which passed from redacted_94af87ea5248e523,
#: and a month is about 170, which did not. So bulk is for the daily increment;
#: a first read, a catch-up after days away, or a delisted pair's old tail is
#: read symbol by symbol in light pages.
_BULK_FUNDING_HORIZON = timedelta(days=3)
#: The longest settlement interval a USD-M perpetual has. A symbol missing from
#: a bulk window at least this long did not merely not settle in it.
_LONGEST_FUNDING_INTERVAL = timedelta(hours=8)


class BinanceCandleBatch:
    """Downloads for many pairs that share one client and one ``exchangeInfo``.

    Each pair's candle or funding download reads the futures ``exchangeInfo`` for
    its ``onboardDate`` -- a megabyte about every listed contract -- and opened a
    client of its own. A sampletrend reference refresh covers five hundred perpetuals,
    so it asked for that megabyte five hundred times in a few minutes on an IP the
    live bots share. One batch asks once; a failure is remembered and answered for
    every later pair as the missing ``onboardDate`` evidence it already was.

    ``download`` has ``download_binance_candles``'s shape and ``download_funding``
    ``download_binance_funding_rate``'s, so each can stand in wherever that is
    passed as a downloader. Funding still reads pair by pair here; sharing a
    bulk tail across symbols is ``BinanceFundingBatch``'s job. The client opens
    on the first download, not on construction: a run with nothing to fetch needs
    neither a socket nor an HTTP client. Not safe to call from
    several threads at once.
    """

    def __init__(self, *, policy: TransferPolicy | None = None, client: Any | None = None) -> None:
        self._policy = TransferPolicy() if policy is None else policy
        self._session: Any | None = client
        self._owns_client = client is None
        self._by_market: dict[BinanceMarket, Mapping[str, Any] | AcquisitionError] = {}

    def close(self) -> None:
        if self._owns_client and self._session is not None:
            self._session.close()
            self._session = None

    def __enter__(self) -> BinanceCandleBatch:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _client(self) -> Any:
        if self._session is None:
            self._session = open_client(self._policy)
        return self._session

    def download(
        self,
        pair: str,
        timeframe: str,
        *,
        start: datetime,
        end: datetime,
        data_dir: Path,
        venue: str = BINANCE_VENUE,
        verify_checksums: bool = True,
        as_of: datetime | None = None,
    ) -> CandleAcquisitionResult:
        return download_binance_candles(
            pair,
            timeframe,
            start=start,
            end=end,
            data_dir=data_dir,
            venue=venue,
            policy=self._policy,
            verify_checksums=verify_checksums,
            as_of=as_of,
            client=self._client(),
            by_market=self._by_market,
        )

    def download_funding(
        self,
        pair: str,
        *,
        start: datetime,
        end: datetime,
        data_dir: Path,
        venue: str = BINANCE_VENUE,
        incremental: bool = False,
        verify_checksums: bool = True,
        as_of: datetime | None = None,
    ) -> SeriesAcquisitionResult:
        return download_binance_funding_rate(
            pair,
            start=start,
            end=end,
            data_dir=data_dir,
            venue=venue,
            incremental=incremental,
            policy=self._policy,
            verify_checksums=verify_checksums,
            as_of=as_of,
            client=self._client(),
            by_market=self._by_market,
        )


class BinanceFundingBatch:
    """Funding downloads for many pairs that share one bulk read of the REST tail.

    Complete months still come from the archive, pair by pair, as they always
    have. What is left is the current month's settlements, and those are read
    once for every symbol -- ``fetch_all_funding_rates``, about six requests a
    day of history -- instead of once per pair. A refresh over sampletrend's five
    hundred perpetuals made a request per pair against an endpoint allowed 500
    per five minutes, and was refused with 403 every time.

    The bulk window grows to cover whatever a pair asks for, so pairs whose
    tails start at different instants still share it. A failure is remembered
    and answered for every later pair without asking again: a 403 is the venue
    saying stop, and asking once per pair is how a refusal becomes a ban. If the
    bulk read cannot page (``FundingPagesStalled``), the batch falls back to
    reading each pair on its own, as before.

    ``download`` has ``download_binance_funding_rate``'s shape, so it can stand
    in wherever that is passed as a downloader.
    """

    def __init__(self, *, policy: TransferPolicy | None = None, client: Any | None = None) -> None:
        self._policy = TransferPolicy() if policy is None else policy
        self._session: Any = open_client(self._policy) if client is None else client
        self._owns_client = client is None
        self._by_market: dict[BinanceMarket, Mapping[str, Any] | AcquisitionError] = {}
        self._covered: tuple[datetime, datetime] | None = None
        self._rows: dict[str, dict[int, dict[str, Any]]] = {}
        self._failure: AcquisitionError | None = None
        self._per_symbol = False
        self._floor = datetime.now(tz=UTC) - _BULK_FUNDING_HORIZON

    def close(self) -> None:
        if self._owns_client:
            self._session.close()

    def __enter__(self) -> BinanceFundingBatch:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def download(
        self,
        pair: str,
        *,
        start: datetime,
        end: datetime,
        data_dir: Path,
        venue: str = BINANCE_VENUE,
        incremental: bool = False,
        as_of: datetime | None = None,
        verify_checksums: bool = True,
    ) -> SeriesAcquisitionResult:
        moment = datetime.now(tz=UTC) if as_of is None else as_utc(as_of)
        self._floor = moment - _BULK_FUNDING_HORIZON
        return _download_funding(
            pair,
            start=start,
            end=end,
            data_dir=data_dir,
            venue=venue,
            incremental=incremental,
            policy=self._policy,
            verify_checksums=verify_checksums,
            as_of=as_of,
            session=self._session,
            by_market=self._by_market,
            read_tail=self._tail,
        )

    def _tail(self, symbol: str, start: datetime, end: datetime) -> pd.DataFrame:
        if start > end:
            return funding_frame_from_records([], start, end)
        if self._failure is not None:
            raise self._failure
        if self._per_symbol or start < self._floor:
            # Measured from the refresh, not from the pair's own end: a delisted
            # pair's tail is short but may be years old, and widening the bulk
            # window back to it read the whole market's history for one pair.
            return self._read_one(symbol, start, end)
        if not self._per_symbol:
            try:
                self._cover(start, end)
            except FundingPagesStalled as exc:
                logger.warning("%s; reading funding one symbol at a time", exc)
                self._per_symbol = True
            except AcquisitionError as exc:
                self._failure = exc
                raise
        if self._per_symbol:
            return self._read_one(symbol, start, end)
        held = self._rows.get(symbol)
        low, high = self._covered or (start, end)
        if not held and high - low >= _LONGEST_FUNDING_INTERVAL:
            # Not one settlement in a window long enough to hold one: the bulk
            # answer may simply not carry this symbol -- a delisted or renamed
            # contract, say -- and an empty answer here would be recorded as
            # proof that it paid no funding. Its own read says which.
            return self._read_one(symbol, start, end)
        return funding_frame_from_records(list((held or {}).values()), start, end)

    def _read_one(self, symbol: str, start: datetime, end: datetime) -> pd.DataFrame:
        """One symbol on its own; a 403 here is the venue refusing the batch."""

        try:
            return fetch_funding_rates(
                self._session, symbol=symbol, start=start, end=end, policy=self._policy
            )
        except HttpRefusal as exc:
            if exc.status == 403:
                self._failure = exc
            raise

    def _cover(self, start: datetime, end: datetime) -> None:
        """Extend the bulk window to ``[start, end]``, reading only what it lacks."""

        if self._covered is None:
            self._read(start, end)
            self._covered = (start, end)
            return
        low, high = self._covered
        if start < low:
            self._read(start, low)
            low = start
        if end > high:
            self._read(high, end)
            high = end
        self._covered = (low, high)

    def _read(self, start: datetime, end: datetime) -> None:
        by_symbol = fetch_all_funding_rates(
            self._session, start=start, end=end, policy=self._policy
        )
        for symbol, rows in by_symbol.items():
            held = self._rows.setdefault(symbol, {})
            for row in rows:
                held[int(row["fundingTime"])] = row


def download_binance_open_interest(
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
) -> SeriesAcquisitionResult:
    """Acquire five-minute metrics, resampled to a published OI interval."""

    step = _require_statistics_timeframe(timeframe)
    transfer = TransferPolicy() if policy is None else policy
    symbol = _require_derivative_pair(pair)
    moment = datetime.now(tz=UTC) if as_of is None else as_utc(as_of)
    window_start, window_end = as_utc(start), as_utc(end)
    fetch_start = _series_resume_point(
        pair,
        timeframe,
        "oi",
        data_dir=data_dir,
        venue=venue,
        requested_start=window_start,
    )

    session: Any = open_client(transfer) if client is None else client
    owns_client = client is None
    try:
        archive_end = min(window_end, moment - _ARCHIVE_PUBLICATION_LAG)
        segments = plan_metrics_archive_segments(
            symbol=symbol,
            start=fetch_start.date(),
            end=archive_end.date(),
        )
        frames, unavailable, uncovered = _download_series_segments(
            session,
            segments,
            policy=transfer,
            verify_checksums=verify_checksums,
            reader=lambda payload, segment: read_metrics_archive(
                payload,
                segment=segment,
                timeframe=step,
            ),
        )
        # The REST statistics endpoint explicitly retains the latest month.
        retention_floor = (pd.Timestamp(moment) - pd.DateOffset(months=1)).to_pydatetime()
        rest_start = max(fetch_start, retention_floor)
        unreachable = tuple(
            UnavailableSegment(
                segment.name,
                "the archive was not published and the REST endpoint retains "
                "only the latest one month",
            )
            for segment in uncovered
            if segment.start < rest_start
            and segment.name not in {failure.name for failure in unavailable}
        )
        rest: pd.DataFrame | None = None
        rest_unavailable: tuple[UnavailableSegment, ...] = ()
        if rest_start <= min(window_end, moment):
            rest, rest_unavailable = _rest_outcome(
                lambda: fetch_open_interest(
                    session,
                    symbol=symbol,
                    timeframe=timeframe,
                    start=rest_start,
                    end=min(window_end, moment),
                    policy=transfer,
                ),
                name=(
                    f"Binance open-interest REST {rest_start.isoformat()}..{window_end.isoformat()}"
                ),
            )
        if rest is not None:
            frames.append(rest)
        return publish_series(
            pair=pair,
            timeframe=timeframe,
            kind="oi",
            start=window_start,
            end=window_end,
            data_dir=data_dir,
            venue=venue,
            frames=frames,
            unavailable_segments=(*unavailable, *unreachable, *rest_unavailable),
            as_of=moment,
        )
    finally:
        if owns_client:
            session.close()


def download_binance_taker_volume(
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
) -> SeriesAcquisitionResult:
    """Acquire kline taker-buy totals from archive plus the REST tail."""

    interval = binance_interval(timeframe)
    step = parse_timeframe(timeframe)
    transfer = TransferPolicy() if policy is None else policy
    symbol = _require_derivative_pair(pair)
    moment = datetime.now(tz=UTC) if as_of is None else as_utc(as_of)
    window_start, window_end = as_utc(start), as_utc(end)
    fetch_start = _series_resume_point(
        pair,
        timeframe,
        "taker_volume",
        data_dir=data_dir,
        venue=venue,
        requested_start=window_start,
    )

    session: Any = open_client(transfer) if client is None else client
    owns_client = client is None
    try:
        archive_end = min(window_end, moment - _ARCHIVE_PUBLICATION_LAG)
        segments = plan_archive_segments(
            symbol=symbol,
            interval=interval,
            market_segment=BinanceMarket.USD_M_FUTURES.vision_segment,
            start=fetch_start.date(),
            end=archive_end.date(),
        )
        frames, unavailable, uncovered = _download_series_segments(
            session,
            segments,
            policy=transfer,
            verify_checksums=verify_checksums,
            reader=lambda payload, segment: read_taker_archive(
                payload,
                segment=segment,
                timeframe=step,
            ),
        )
        delivered = [frame["date"].max().to_pydatetime() for frame in frames]
        tail_start = max(delivered) + step if delivered else fetch_start
        if uncovered:
            tail_start = min(tail_start, min(segment.start for segment in uncovered))
        rest, rest_unavailable = _rest_outcome(
            lambda: fetch_taker_volume(
                session,
                symbol=symbol,
                timeframe=timeframe,
                interval=interval,
                start=tail_start,
                end=min(window_end, moment),
                policy=transfer,
            ),
            name=f"Binance taker REST {tail_start.isoformat()}..{window_end.isoformat()}",
        )
        if rest is not None:
            frames.append(rest)
        return publish_series(
            pair=pair,
            timeframe=timeframe,
            kind="taker_volume",
            start=window_start,
            end=window_end,
            data_dir=data_dir,
            venue=venue,
            frames=frames,
            unavailable_segments=(*unavailable, *rest_unavailable),
            as_of=moment,
        )
    finally:
        if owns_client:
            session.close()


__all__ = [
    "BinanceCandleBatch",
    "BinanceFundingBatch",
    "trading_binance_pairs",
    "BINANCE_VENUE",
    "FUTURES_EXCHANGE_INFO_URL",
    "SPOT_EXCHANGE_INFO_URL",
    "BinanceMarket",
    "binance_interval",
    "download_binance_candles",
    "download_binance_funding_rate",
    "download_binance_instruments",
    "download_binance_open_interest",
    "download_binance_taker_volume",
    "download_binance_universe_metadata",
    "market_for_pair",
    "symbol_for_pair",
]

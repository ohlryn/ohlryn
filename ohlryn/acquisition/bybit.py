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
import logging
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import Any, Final

import numpy as np
import pandas as pd

from ohlryn.acquisition.availability import AvailabilityBoundary
from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.acquisition.instruments import (
    InstrumentAcquisitionResult,
    InstrumentSnapshot,
    acquire_instrument,
    build_snapshot,
    require_pairs,
)
from ohlryn.acquisition.pipeline import acquire_candles, as_utc, window_candle_limit
from ohlryn.acquisition.result import (
    CandleAcquisitionResult,
    SeriesAcquisitionResult,
    UnavailableSegment,
)
from ohlryn.acquisition.series import (
    canonical_series_frame,
    empty_series_frame,
    publish_series,
    read_stored_series,
    resolve_series_destination,
    series_resume_point,
)
from ohlryn.acquisition.store import CANDLE_COLUMNS, canonical_candle_frame, empty_candle_frame
from ohlryn.acquisition.transfer import RequestBudget, TransferPolicy, fetch, open_client
from ohlryn.data import parse_timeframe

BYBIT_VENUE: Final = "bybit"
KLINE_URL: Final = "https://api.bybit.com/v5/market/kline"
FUNDING_HISTORY_URL: Final = "https://api.bybit.com/v5/market/funding/history"
INSTRUMENTS_URL: Final = "https://api.bybit.com/v5/market/instruments-info"
#: Bybit allows 600 HTTP requests per five seconds per IP and answers past it
#: with 403 and a ban of at least ten minutes on every endpoint -- the live
#: bots on the same IP included. Every Bybit read in this process goes through
#: this, at half the limit.
BYBIT_BUDGET: Final = RequestBudget(300, 5.0)

# The endpoint clamps a larger request to this without saying so, and answers
# an over-large window from its newest end.
MAX_CANDLES_PER_REQUEST: Final = 1000
MAX_FUNDING_PER_REQUEST: Final = 200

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

logger = logging.getLogger(__name__)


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
    """Acquire valid candles and report rejected source rows as missing times."""

    transfer = TransferPolicy() if policy is None else policy
    category = category_for_pair(pair)
    symbol = symbol_for_pair(pair)
    interval = bybit_interval(timeframe)
    step = parse_timeframe(timeframe)

    session: Any = open_client(transfer) if client is None else client
    owns_client = client is None
    rejected_at: set[datetime] = set()
    try:
        availability = _read_bybit_availability(
            session,
            category=category,
            symbol=symbol,
            policy=transfer,
        )

        def read_range(window_start: datetime, window_end: datetime) -> pd.DataFrame:
            return read_klines(
                session,
                symbol=symbol,
                category=category,
                interval=interval,
                timeframe=step,
                start=window_start,
                end=window_end,
                policy=transfer,
                rejected_at=rejected_at,
            )

        result = acquire_candles(
            pair=pair,
            timeframe=timeframe,
            start=start,
            end=end,
            data_dir=data_dir,
            venue=venue,
            read_range=read_range,
            max_candles_per_window=MAX_CANDLES_PER_REQUEST,
            availability=availability,
            as_of=as_of,
        )
        if not rejected_at:
            return result
        present = set(result.frame["date"])
        gaps = list(result.remaining_gaps)
        requested_start, requested_end = as_utc(start), as_utc(end)
        # The pipeline finds interior gaps; a rejected first or last row also
        # needs an explicit gap so the partial download cannot appear complete.
        for missing in sorted(rejected_at):
            if not requested_start <= missing <= requested_end or missing in present:
                continue
            if not any(first <= missing <= last for first, last in gaps):
                gaps.append((missing, missing))
        # A rejected row is a source answer we could not use, not an empty one.
        return replace(result, remaining_gaps=tuple(sorted(gaps)), source_answered_gaps=False)
    finally:
        if owns_client:
            session.close()


def download_bybit_funding_rate(
    pair: str,
    *,
    start: datetime,
    end: datetime,
    data_dir: Path,
    venue: str = BYBIT_VENUE,
    incremental: bool = False,
    policy: TransferPolicy | None = None,
    as_of: datetime | None = None,
    client: Any | None = None,
) -> SeriesAcquisitionResult:
    """Acquire actual funding settlements for a linear perpetual.

    ``incremental=True`` treats an existing published prefix as covered and
    resumes from its latest observation.  The default honours an older start as
    an explicit backfill request.
    """

    category = category_for_pair(pair)
    if category is not BybitCategory.LINEAR:
        raise AcquisitionError(f"{pair} is spot; funding requires a linear perpetual pair")
    transfer = TransferPolicy() if policy is None else policy
    symbol = symbol_for_pair(pair)
    window_start = start.replace(tzinfo=UTC) if start.tzinfo is None else start.astimezone(UTC)
    window_end = end.replace(tzinfo=UTC) if end.tzinfo is None else end.astimezone(UTC)
    moment = (
        datetime.now(tz=UTC)
        if as_of is None
        else (as_of.replace(tzinfo=UTC) if as_of.tzinfo is None else as_of.astimezone(UTC))
    )
    destination = resolve_series_destination(
        pair,
        "8h",
        "funding_rate",
        data_dir=data_dir,
        venue=venue,
    )
    stored = read_stored_series(destination, kind="funding_rate", timeframe="8h")
    session: Any = open_client(transfer) if client is None else client
    owns_client = client is None
    frames: list[pd.DataFrame] = []
    unavailable: tuple[UnavailableSegment, ...] = ()
    try:
        availability = _read_bybit_availability(
            session,
            category=category,
            symbol=symbol,
            policy=transfer,
        )
        source_start = window_start if availability is None else availability.clamp(window_start)
        fetch_start = series_resume_point(
            stored,
            source_start,
            incremental=incremental,
        )
        if fetch_start <= min(window_end, moment):
            try:
                frames.append(
                    read_funding_rates(
                        session,
                        symbol=symbol,
                        category=category.value,
                        start=fetch_start,
                        end=min(window_end, moment),
                        policy=transfer,
                    )
                )
            except AcquisitionError as exc:
                unavailable = (
                    UnavailableSegment(
                        f"Bybit funding REST {fetch_start.isoformat()}..{window_end.isoformat()}",
                        str(exc),
                    ),
                )
        return publish_series(
            pair=pair,
            timeframe="8h",
            kind="funding_rate",
            start=window_start,
            end=window_end,
            data_dir=data_dir,
            venue=venue,
            frames=frames,
            unavailable_segments=unavailable,
            availability=availability,
            as_of=moment,
        )
    finally:
        if owns_client:
            session.close()


def download_bybit_instruments(
    pairs: Any,
    *,
    data_dir: Path,
    venue: str = BYBIT_VENUE,
    policy: TransferPolicy | None = None,
    as_of: datetime | None = None,
    client: Any | None = None,
) -> tuple[InstrumentAcquisitionResult, ...]:
    """Record what Bybit publishes about each pair's execution constraints.

    The endpoint honours ``symbol`` in both categories and answers in a few
    hundred bytes, so each pair is asked for by name and one unlisted symbol
    costs only its own snapshot.
    """

    requested = require_pairs(pairs)
    transfer = TransferPolicy() if policy is None else policy
    moment = (
        datetime.now(tz=UTC)
        if as_of is None
        else (as_of.replace(tzinfo=UTC) if as_of.tzinfo is None else as_of.astimezone(UTC))
    )
    session: Any = open_client(transfer) if client is None else client
    owns_client = client is None
    try:
        return tuple(
            acquire_instrument(
                pair,
                data_dir=data_dir,
                venue=venue,
                read=partial(
                    _read_bybit_instrument,
                    session,
                    pair=pair,
                    policy=transfer,
                    observed_at=moment,
                ),
            )
            for pair in requested
        )
    finally:
        if owns_client:
            session.close()


def trading_bybit_pairs(
    pairs: Any,
    *,
    policy: TransferPolicy | None = None,
    client: Any | None = None,
) -> frozenset[str]:
    """The requested pairs Bybit lists as trading right now.

    ``instruments-info`` without ``symbol`` answers with every trading
    instrument in a category, a page at a time, so asking about hundreds of
    contracts costs a request per thousand listed rather than one per pair.
    """

    requested = require_pairs(pairs)
    transfer = TransferPolicy() if policy is None else policy
    session: Any = open_client(transfer) if client is None else client
    trading: dict[BybitCategory, set[str]] = {}
    try:
        for pair in requested:
            category = category_for_pair(pair)
            if category not in trading:
                trading[category] = _trading_symbols(session, category=category, policy=transfer)
        return frozenset(
            pair for pair in requested if symbol_for_pair(pair) in trading[category_for_pair(pair)]
        )
    finally:
        if client is None:
            session.close()


def _trading_symbols(client: Any, *, category: BybitCategory, policy: TransferPolicy) -> set[str]:
    symbols: set[str] = set()
    cursor = ""
    while True:
        params = {"category": category.value, "limit": "1000"}
        if cursor:
            params["cursor"] = cursor
        body = fetch(
            client,
            INSTRUMENTS_URL,
            policy=policy,
            params=params,
            absent_statuses=frozenset(),
            retryable_body=_is_rate_limited,
            budget=BYBIT_BUDGET,
        )
        if body is None:  # pragma: no cover - unreachable while absent_statuses is empty
            raise AcquisitionError(f"Bybit returned no {category.value} instrument list")
        result = _decode_envelope(body, symbol=f"the {category.value} list").get("result")
        listing = result.get("list") if isinstance(result, Mapping) else None
        if not isinstance(listing, list):
            raise AcquisitionError(f"Bybit {category.value} instrument list carries no list")
        symbols.update(
            item["symbol"]
            for item in listing
            if isinstance(item, dict) and item.get("status") == "Trading"
        )
        cursor = result.get("nextPageCursor") or "" if isinstance(result, Mapping) else ""
        if not cursor:
            return symbols


def _read_bybit_instrument(
    client: Any,
    *,
    pair: str,
    policy: TransferPolicy,
    observed_at: datetime,
) -> InstrumentSnapshot:
    category = category_for_pair(pair)
    symbol = symbol_for_pair(pair)
    return normalize_instrument(
        read_instrument_entry(
            client,
            symbol=symbol,
            category=category,
            policy=policy,
        ),
        category=category,
        symbol=symbol,
        pair=pair,
        observed_at=observed_at,
    )


def read_instrument_entry(
    client: Any,
    *,
    symbol: str,
    category: BybitCategory,
    policy: TransferPolicy,
) -> Mapping[str, Any]:
    """Read one instrument's published entry, or the reason there is none.

    ``status`` defaults to ``Trading``, so a delisted symbol answers with
    ``retCode: 0`` and an empty list — success with nothing in it, which is the
    same shape a quiet market has elsewhere in this package and is a failure
    here. There is nothing to snapshot and no file to write.
    """

    body = fetch(
        client,
        INSTRUMENTS_URL,
        policy=policy,
        params={"category": category.value, "symbol": symbol},
        absent_statuses=frozenset(),
        retryable_body=_is_rate_limited,
        budget=BYBIT_BUDGET,
    )
    if body is None:  # pragma: no cover - unreachable while absent_statuses is empty
        raise AcquisitionError(f"Bybit returned no instrument information for {symbol}")
    payload = _decode_envelope(body, symbol=symbol)
    # ``.get("result", {})`` returns None when the key is present and null, and
    # the chained read then raises an AttributeError past the per-pair result
    # this entry point promises. A null result is simply no list.
    result = payload.get("result")
    listing = result.get("list") if isinstance(result, Mapping) else None
    if not isinstance(listing, list):
        raise AcquisitionError(f"Bybit instrument response for {symbol} carries no list")
    for entry in listing:
        if isinstance(entry, dict) and entry.get("symbol") == symbol:
            return entry
    raise AcquisitionError(f"Bybit lists no trading {symbol} in {category.value}")


def _read_bybit_availability(
    client: Any,
    *,
    category: BybitCategory,
    symbol: str,
    policy: TransferPolicy,
) -> AvailabilityBoundary | None:
    """Read linear ``launchTime``; Bybit spot publishes no such field."""

    if category is BybitCategory.SPOT:
        return None
    try:
        entry = read_instrument_entry(
            client,
            symbol=symbol,
            category=category,
            policy=policy,
        )
        return AvailabilityBoundary.from_milliseconds(
            entry.get("launchTime"),
            evidence="Bybit linear instruments-info launchTime",
        )
    except AcquisitionError as exc:
        logger.warning("Bybit availability evidence unavailable for %s: %s", symbol, exc)
        return None


def normalize_instrument(
    entry: Mapping[str, Any],
    *,
    category: BybitCategory,
    symbol: str,
    pair: str,
    observed_at: datetime,
) -> InstrumentSnapshot:
    """Read one published entry into a snapshot, naming what it does not carry.

    Spot and linear disagree about the quantity increment in a way that reads as
    absent rather than as an error. Linear publishes ``qtyStep``; spot publishes
    no step at all and states the increment as ``basePrecision``. Spot likewise
    states its minimum order value as ``minOrderAmt`` where linear states
    ``minNotionalValue``, and publishes no ``settleCoin`` at all.
    """

    spot = category is BybitCategory.SPOT
    lot = _nested_filter(entry, "lotSizeFilter")
    price = _nested_filter(entry, "priceFilter")
    values: dict[str, str | None] = {
        "price_increment": _text(price.get("tickSize")),
        "quantity_increment": _text(lot.get("basePrecision" if spot else "qtyStep")),
        "min_quantity": _text(lot.get("minOrderQty")),
        "min_notional": _text(lot.get("minOrderAmt" if spot else "minNotionalValue")),
        "settlement_currency": None if spot else _text(entry.get("settleCoin")),
        "contract_multiplier": None,
    }
    unavailable = {
        "contract_multiplier": (
            f"the {category.value} instruments-info entry publishes no contract multiplier"
        )
    }
    if spot:
        unavailable["settlement_currency"] = (
            "the spot instruments-info entry publishes no settleCoin"
        )
    elif values["settlement_currency"] is None:
        unavailable["settlement_currency"] = "this entry publishes no settleCoin"
    if values["min_quantity"] is None:
        unavailable["min_quantity"] = f"this {category.value} entry publishes no minOrderQty"
    if values["min_notional"] is None:
        unavailable["min_notional"] = (
            f"this {category.value} entry publishes no minimum order value"
        )
    return build_snapshot(
        source=BYBIT_VENUE,
        market=category.value,
        symbol=symbol,
        pair=pair,
        observed_at=observed_at,
        payload=entry,
        values=values,
        unavailable=unavailable,
    )


def _nested_filter(entry: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    """One of the nested filter objects, or an empty one when it is not there.

    Falling back to empty rather than raising is what makes a changed response
    shape read as "this venue publishes no minimum" — an absence the snapshot
    records a reason for — instead of an exception. Required fields still fail
    closed, so a filter that carries the increments cannot vanish this quietly.
    """

    nested = entry.get(name)
    return nested if isinstance(nested, Mapping) else {}


def _text(value: Any) -> str | None:
    """Keep a published string as published, and refuse anything else.

    A number here would mean the endpoint changed shape. Coercing it would store
    a rounded value under the same contract that promises the exchange's own
    digits, so it is left absent and reported instead.
    """

    return value if type(value) is str and value else None


def read_klines(
    client: Any,
    *,
    symbol: str,
    category: BybitCategory,
    interval: str,
    timeframe: timedelta,
    start: datetime,
    end: datetime,
    policy: TransferPolicy,
    rejected_at: set[datetime] | None = None,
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
            "limit": window_candle_limit(
                start, end, timeframe=timeframe, ceiling=MAX_CANDLES_PER_REQUEST
            ),
        },
        # The endpoint reports every fault through its envelope, so an HTTP
        # status this layer would read as "absent" never arrives.
        absent_statuses=frozenset(),
        retryable_body=_is_rate_limited,
        budget=BYBIT_BUDGET,
    )
    if body is None:  # pragma: no cover - unreachable while absent_statuses is empty
        return empty_candle_frame()
    return _parse_klines(body, symbol=symbol, rejected_at=rejected_at)


def _is_rate_limited(body: bytes) -> bool:
    """Whether a 200 body is Bybit saying "later" rather than "no"."""

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return False
    return isinstance(payload, dict) and payload.get("retCode") in _RETRYABLE_CODES


def _parse_klines(
    body: bytes, *, symbol: str, rejected_at: set[datetime] | None = None
) -> pd.DataFrame:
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
    prices = frame[["open", "high", "low", "close"]].apply(pd.to_numeric, errors="coerce")
    invalid = np.isfinite(prices.to_numpy()).all(axis=1) & (
        (prices["high"] < prices["low"])
        | (prices["low"] > prices[["open", "close"]].min(axis=1))
        | (prices["high"] < prices[["open", "close"]].max(axis=1))
    )
    if invalid.any():
        skipped = {moment.to_pydatetime() for moment in frame.loc[invalid, "date"]}
        new = skipped if rejected_at is None else skipped - rejected_at
        if rejected_at is not None:
            rejected_at.update(skipped)
        if new:
            logger.warning(
                "Bybit %s returned %d invalid OHLC candle(s); skipped open times: %s",
                symbol,
                len(new),
                ", ".join(moment.isoformat() for moment in sorted(new)[:3]),
            )
        frame = frame.loc[~invalid]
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


def read_funding_rates(
    client: Any,
    *,
    symbol: str,
    category: str,
    start: datetime,
    end: datetime,
    policy: TransferPolicy,
) -> pd.DataFrame:
    """Read settled funding events, paging the newest-first response backwards."""

    first = _to_millis(start)
    current_end = _to_millis(end)
    rows: list[Mapping[str, Any]] = []
    while current_end >= first:
        body = fetch(
            client,
            FUNDING_HISTORY_URL,
            policy=policy,
            params={
                "category": category,
                "symbol": symbol,
                "startTime": first,
                "endTime": current_end,
                "limit": MAX_FUNDING_PER_REQUEST,
            },
            absent_statuses=frozenset(),
            retryable_body=_is_rate_limited,
            budget=BYBIT_BUDGET,
        )
        if body is None:  # pragma: no cover - no absent status is accepted
            break
        payload = _decode_envelope(body, symbol=symbol)
        page = payload.get("result", {}).get("list", [])
        if not isinstance(page, list):
            raise AcquisitionError(f"Bybit funding response for {symbol} carries no list")
        if any(not isinstance(row, dict) for row in page):
            raise AcquisitionError(f"Bybit funding row for {symbol} is not an object")
        if not page:
            break
        rows.extend(page)
        try:
            oldest = min(int(row["fundingRateTimestamp"]) for row in page)
        except (KeyError, TypeError, ValueError) as exc:
            raise AcquisitionError(
                f"Bybit funding row for {symbol} has no whole timestamp"
            ) from exc
        if oldest <= first:
            break
        next_end = oldest - 1
        if next_end >= current_end:
            raise AcquisitionError(f"Bybit funding pagination for {symbol} did not advance")
        current_end = next_end
    if not rows:
        return empty_series_frame("funding_rate")
    try:
        frame = pd.DataFrame(
            {
                "date": pd.to_datetime(
                    pd.Series([row["fundingRateTimestamp"] for row in rows], dtype="int64"),
                    unit="ms",
                    utc=True,
                ),
                "funding_rate": [row["fundingRate"] for row in rows],
            }
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise AcquisitionError(f"invalid Bybit funding row for {symbol}: {exc}") from exc
    canonical = canonical_series_frame(frame, kind="funding_rate", timeframe="8h")
    return canonical[
        (canonical["date"] >= pd.Timestamp(start)) & (canonical["date"] <= pd.Timestamp(end))
    ].reset_index(drop=True)


__all__ = [
    "BYBIT_BUDGET",
    "trading_bybit_pairs",
    "BYBIT_VENUE",
    "INSTRUMENTS_URL",
    "KLINE_URL",
    "MAX_CANDLES_PER_REQUEST",
    "BybitCategory",
    "bybit_interval",
    "category_for_pair",
    "download_bybit_candles",
    "download_bybit_instruments",
    "read_instrument_entry",
    "read_klines",
    "symbol_for_pair",
]

"""Acquiring OKX candles from the public market endpoint.

OKX publishes no klines archive, so the whole history comes over REST through
``history-candles``, which reaches both the oldest data and the candle forming
right now. Four of its behaviours are worth stating because each one fails
quietly (measured 2026-08-09):

- **Bars longer than four hours are aligned to Hong Kong midnight, not UTC.**
  ``bar=1D`` opens at 16:00 UTC and ``bar=12H`` at 04:00/16:00. A bar of length
  ``L`` coincides with UTC alignment only when 16 hours is a whole multiple of
  ``L``, which holds for 1H, 2H and 4H and fails for 6H, 12H and everything
  daily or longer. OKX publishes ``utc``-suffixed variants for those, and this
  module requests them: a file whose name says ``1d`` has to mean the same
  twenty-four hours every other venue means, or a run mixing two venues
  compares bars covering different days.
- **``after`` and ``before`` are the opposite way round from the words.**
  ``after=T`` returns candles *older* than ``T`` and ``before=T`` returns
  *newer* ones, so a window is asked for by bracketing it from both sides.
- **The limit clamps at 300 without saying so**, as on the other venues.
- **``confirm`` says whether a candle is finished** — ``"1"`` closed, ``"0"``
  still forming. OKX is the only venue here that states this, and it is used in
  addition to the visibility cut rather than instead of it: the cut compares
  against our clock, and this compares against theirs.
- **Which column holds the base-asset volume depends on the instrument.** On a
  swap ``vol`` counts *contracts* and ``volCcy`` holds the base asset; on spot
  it is the other way round, with ``volCcy`` holding the quote. Measured on
  BTC-USDT-SWAP, ``vol`` is exactly 100x ``volCcy`` — one contract is 0.01 BTC
  — while the same day on Bybit reports 66,059 BTC, matching ``volCcy`` and not
  ``vol``. Reading one column for both would store swap volume inflated by the
  contract multiplier, in a file no invariant would reject and no other venue
  would agree with.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import pandas as pd

from ohlryn.acquisition.availability import AvailabilityBoundary
from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.acquisition.pipeline import acquire_candles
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
from ohlryn.acquisition.transfer import TransferPolicy, fetch, open_client
from ohlryn.data import parse_timeframe

OKX_VENUE: Final = "okx"
HISTORY_CANDLES_URL: Final = "https://www.okx.com/api/v5/market/history-candles"
FUNDING_HISTORY_URL: Final = "https://www.okx.com/api/v5/public/funding-rate-history"
INSTRUMENTS_URL: Final = "https://www.okx.com/api/v5/public/instruments"

# The endpoint clamps a larger request to this without saying so.
MAX_CANDLES_PER_REQUEST: Final = 300
MAX_FUNDING_PER_REQUEST: Final = 400

_SETTLE_CURRENCIES: Final = frozenset({"USDT", "USDC"})

# Bars up to four hours divide sixteen hours evenly and so land on the same
# grid either way; the rest need the explicit UTC variant. OKX publishes no 3d
# bar and no 8h bar.
_BARS: Final[dict[timedelta, str]] = {
    timedelta(minutes=1): "1m",
    timedelta(minutes=3): "3m",
    timedelta(minutes=5): "5m",
    timedelta(minutes=15): "15m",
    timedelta(minutes=30): "30m",
    timedelta(hours=1): "1H",
    timedelta(hours=2): "2H",
    timedelta(hours=4): "4H",
    timedelta(hours=6): "6Hutc",
    timedelta(hours=12): "12Hutc",
    timedelta(days=1): "1Dutc",
    timedelta(days=3): "3Dutc",
    timedelta(days=7): "1Wutc",
}

_TIMESTAMP = 0
_OPEN, _HIGH, _LOW, _CLOSE = 1, 2, 3, 4
# ``vol`` then ``volCcy``. Which of the two is the base asset depends on the
# instrument, so the column is chosen rather than fixed.
_VOL, _VOL_CCY = 5, 6
_CONFIRM = 8
_ROW_FIELDS: Final = 9
_CLOSED: Final = "1"
_SWAP_SUFFIX: Final = "-SWAP"

# OKX reports a rate limit through the envelope with HTTP 200, so these are the
# codes the transfer policy has to be told about; anything else in the envelope
# is a refusal that retrying cannot fix.
_RETRYABLE_CODES: Final = frozenset({"50011", "50013", "50026"})

logger = logging.getLogger(__name__)


def inst_id_for_pair(pair: str) -> str:
    """``BTC/USDT:USDT`` -> ``BTC-USDT-SWAP``; ``BTC/USDT`` -> ``BTC-USDT``."""

    spot = pair.rsplit(":", 1)[0].replace("/", "-").upper()
    if ":" not in pair:
        return spot
    settle = pair.rsplit(":", 1)[1].upper()
    if settle not in _SETTLE_CURRENCIES:
        raise AcquisitionError(
            f"{pair} settles in {settle}; only spot and USDT/USDC swaps are supported"
        )
    return f"{spot}-SWAP"


def okx_bar(timeframe: str) -> str:
    """Translate a canonical Ohlryn timeframe into a published bar.

    Bars longer than four hours resolve to the ``utc`` variant, because the
    plain one is aligned to Hong Kong midnight and would put a candle called
    ``1d`` on a different day than every other venue calls it.
    """

    duration = parse_timeframe(timeframe)
    bar = _BARS.get(duration)
    if bar is None:
        supported = ", ".join(_BARS.values())
        raise AcquisitionError(f"OKX publishes no {timeframe} candles; supported: {supported}")
    return bar


def download_okx_candles(
    pair: str,
    timeframe: str,
    *,
    start: datetime,
    end: datetime,
    data_dir: Path,
    venue: str = OKX_VENUE,
    policy: TransferPolicy | None = None,
    as_of: datetime | None = None,
    client: Any | None = None,
) -> CandleAcquisitionResult:
    """Acquire ``pair`` candles into the file the backtest loader will open."""

    transfer = TransferPolicy() if policy is None else policy
    inst_id = inst_id_for_pair(pair)
    bar = okx_bar(timeframe)
    step = parse_timeframe(timeframe)

    session: Any = open_client(transfer) if client is None else client
    owns_client = client is None
    try:
        availability = _read_okx_availability(
            session,
            inst_id=inst_id,
            policy=transfer,
        )

        def read_range(window_start: datetime, window_end: datetime) -> pd.DataFrame:
            return read_candles(
                session,
                inst_id=inst_id,
                bar=bar,
                start=window_start,
                end=window_end,
                timeframe=step,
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
            availability=availability,
            as_of=as_of,
        )
    finally:
        if owns_client:
            session.close()


def download_okx_funding_rate(
    pair: str,
    *,
    start: datetime,
    end: datetime,
    data_dir: Path,
    venue: str = OKX_VENUE,
    incremental: bool = False,
    policy: TransferPolicy | None = None,
    as_of: datetime | None = None,
    client: Any | None = None,
) -> SeriesAcquisitionResult:
    """Acquire realized funding events within OKX's documented retention.

    ``incremental=True`` treats an existing published prefix as covered and
    resumes from its latest observation.  The default honours an older start as
    an explicit backfill request within the source retention window.
    """

    if ":" not in pair:
        raise AcquisitionError(f"{pair} is spot; funding requires a perpetual swap pair")
    transfer = TransferPolicy() if policy is None else policy
    inst_id = inst_id_for_pair(pair)
    window_start = start.replace(tzinfo=UTC) if start.tzinfo is None else start.astimezone(UTC)
    window_end = end.replace(tzinfo=UTC) if end.tzinfo is None else end.astimezone(UTC)
    moment = (
        datetime.now(tz=UTC)
        if as_of is None
        else (as_of.replace(tzinfo=UTC) if as_of.tzinfo is None else as_of.astimezone(UTC))
    )
    # The official endpoint contract says it returns up to three months. This
    # is source unavailability, not an empty settlement interval or an inferred
    # gap, so the unreachable prefix is named explicitly.
    retention_floor = (pd.Timestamp(moment) - pd.DateOffset(months=3)).to_pydatetime()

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
    try:
        availability = _read_okx_availability(
            session,
            inst_id=inst_id,
            policy=transfer,
        )
        source_start = window_start if availability is None else availability.clamp(window_start)
        unavailable: list[UnavailableSegment] = []
        if source_start < retention_floor:
            unavailable.append(
                UnavailableSegment(
                    f"OKX funding history before {retention_floor.isoformat()}",
                    "the public funding history endpoint retains up to three months",
                )
            )
        fetch_start = series_resume_point(
            stored,
            max(source_start, retention_floor),
            incremental=incremental,
        )
        if fetch_start <= min(window_end, moment):
            try:
                frames.append(
                    read_funding_rates(
                        session,
                        inst_id=inst_id,
                        start=fetch_start,
                        end=min(window_end, moment),
                        policy=transfer,
                    )
                )
            except AcquisitionError as exc:
                unavailable.append(
                    UnavailableSegment(
                        f"OKX funding REST {fetch_start.isoformat()}..{window_end.isoformat()}",
                        str(exc),
                    )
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
            unavailable_segments=tuple(unavailable),
            availability=availability,
            as_of=moment,
        )
    finally:
        if owns_client:
            session.close()


def read_candles(
    client: Any,
    *,
    inst_id: str,
    bar: str,
    start: datetime,
    end: datetime,
    timeframe: timedelta,
    policy: TransferPolicy,
) -> pd.DataFrame:
    """Read one bounded window of candles, keeping only the finished ones."""

    if end < start:
        return empty_candle_frame()
    body = fetch(
        client,
        HISTORY_CANDLES_URL,
        policy=policy,
        params={
            "instId": inst_id,
            "bar": bar,
            # Bracketed from both sides, with the exclusive bounds the endpoint
            # wants: ``after`` is the newer edge and ``before`` the older one,
            # which is the reverse of what the names suggest.
            "after": _to_millis(end + timeframe),
            "before": _to_millis(start - timeframe),
            "limit": MAX_CANDLES_PER_REQUEST,
        },
        absent_statuses=frozenset(),
        retryable_body=_is_rate_limited,
    )
    if body is None:  # pragma: no cover - unreachable while absent_statuses is empty
        return empty_candle_frame()
    return _parse_candles(body, inst_id=inst_id)


def _is_rate_limited(body: bytes) -> bool:
    """Whether a 200 body is OKX saying "later" rather than "no"."""

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return False
    return isinstance(payload, dict) and payload.get("code") in _RETRYABLE_CODES


def base_volume_column(inst_id: str) -> int:
    """Which response column holds the volume in the base asset.

    A swap quotes ``vol`` in contracts, so its base-asset volume is ``volCcy``;
    spot quotes ``vol`` in the base asset already and puts the quote value in
    ``volCcy``. Storing the wrong one is silent — the number is finite,
    non-negative and passes every candle invariant.
    """

    return _VOL_CCY if inst_id.upper().endswith(_SWAP_SUFFIX) else _VOL


def _parse_candles(body: bytes, *, inst_id: str) -> pd.DataFrame:
    payload = _decode_envelope(body, inst_id=inst_id)
    rows = payload.get("data", [])
    if not isinstance(rows, list):
        raise AcquisitionError(f"OKX candle response for {inst_id} carries no candle list")
    for row in rows:
        if not isinstance(row, list) or len(row) < _ROW_FIELDS:
            raise AcquisitionError(
                f"OKX candle row for {inst_id} does not carry {_ROW_FIELDS} fields"
            )
    # The exchange states which candles are finished; an unfinished one is
    # dropped here as well as by the visibility cut, because the two answer to
    # different clocks and either may be the stricter one.
    closed = [row for row in rows if row[_CONFIRM] == _CLOSED]
    if not closed:
        return empty_candle_frame()
    volume_column = base_volume_column(inst_id)
    frame = pd.DataFrame(
        [
            [
                row[_TIMESTAMP],
                row[_OPEN],
                row[_HIGH],
                row[_LOW],
                row[_CLOSE],
                row[volume_column],
            ]
            for row in closed
        ],
        columns=list(CANDLE_COLUMNS),
    )
    frame["date"] = pd.to_datetime(
        pd.to_numeric(frame["date"], errors="raise").astype("int64"),
        unit="ms",
        utc=True,
    )
    return canonical_candle_frame(frame)


def _decode_envelope(body: bytes, *, inst_id: str) -> Mapping[str, Any]:
    """Read the response envelope, whose ``code`` is the error channel."""

    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise AcquisitionError(f"OKX response for {inst_id} is not JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise AcquisitionError(f"OKX response for {inst_id} is not an envelope")
    code = payload.get("code")
    if code != "0":
        message = payload.get("msg", "")
        raise AcquisitionError(f"OKX refused the request for {inst_id}: {message} (code {code})")
    return payload


def _read_okx_availability(
    client: Any,
    *,
    inst_id: str,
    policy: TransferPolicy,
) -> AvailabilityBoundary | None:
    """Read the public instrument ``listTime`` for spot and perpetual swaps."""

    inst_type = "SWAP" if inst_id.endswith(_SWAP_SUFFIX) else "SPOT"
    try:
        body = fetch(
            client,
            INSTRUMENTS_URL,
            policy=policy,
            params={"instType": inst_type, "instId": inst_id},
            absent_statuses=frozenset(),
            retryable_body=_is_rate_limited,
        )
        if body is None:  # pragma: no cover - no absent status is accepted
            raise AcquisitionError(f"OKX returned no instrument information for {inst_id}")
        payload = _decode_envelope(body, inst_id=inst_id)
        entries = payload.get("data")
        if not isinstance(entries, list):
            raise AcquisitionError(f"OKX instrument response for {inst_id} carries no list")
        entry = next(
            (
                item
                for item in entries
                if isinstance(item, Mapping) and item.get("instId") == inst_id
            ),
            None,
        )
        if entry is None:
            raise AcquisitionError(f"OKX lists no {inst_id} instrument")
        return AvailabilityBoundary.from_milliseconds(
            entry.get("listTime"),
            evidence="OKX public instruments listTime",
        )
    except AcquisitionError as exc:
        logger.warning("OKX availability evidence unavailable for %s: %s", inst_id, exc)
        return None


def _to_millis(value: datetime) -> int:
    moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return int(moment.timestamp() * 1000)


def read_funding_rates(
    client: Any,
    *,
    inst_id: str,
    start: datetime,
    end: datetime,
    policy: TransferPolicy,
) -> pd.DataFrame:
    """Read actual settled rates, not the separately published prediction."""

    first = _to_millis(start)
    cursor = _to_millis(end) + 1
    rows: list[Mapping[str, Any]] = []
    while cursor >= first:
        body = fetch(
            client,
            FUNDING_HISTORY_URL,
            policy=policy,
            params={
                "instId": inst_id,
                # OKX `after` means records earlier than this timestamp.
                "after": cursor,
                "limit": MAX_FUNDING_PER_REQUEST,
            },
            absent_statuses=frozenset(),
            retryable_body=_is_rate_limited,
        )
        if body is None:  # pragma: no cover - no absent status is accepted
            break
        payload = _decode_envelope(body, inst_id=inst_id)
        page = payload.get("data", [])
        if not isinstance(page, list):
            raise AcquisitionError(f"OKX funding response for {inst_id} carries no list")
        if any(not isinstance(row, dict) for row in page):
            raise AcquisitionError(f"OKX funding row for {inst_id} is not an object")
        if not page:
            break
        if any("realizedRate" not in row for row in page):
            raise AcquisitionError(
                f"OKX funding row for {inst_id} carries no realizedRate; "
                "fundingRate is a prediction, not an actual settlement"
            )
        rows.extend(page)
        try:
            oldest = min(int(row["fundingTime"]) for row in page)
        except (KeyError, TypeError, ValueError) as exc:
            raise AcquisitionError(
                f"OKX funding row for {inst_id} has no whole fundingTime"
            ) from exc
        next_cursor = oldest
        if next_cursor >= cursor:
            raise AcquisitionError(f"OKX funding pagination for {inst_id} did not advance")
        cursor = next_cursor
        if oldest <= first:
            break
    if not rows:
        return empty_series_frame("funding_rate")
    try:
        frame = pd.DataFrame(
            {
                "date": pd.to_datetime(
                    pd.Series([row["fundingTime"] for row in rows], dtype="int64"),
                    unit="ms",
                    utc=True,
                ),
                "funding_rate": [row["realizedRate"] for row in rows],
            }
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise AcquisitionError(f"invalid OKX funding row for {inst_id}: {exc}") from exc
    canonical = canonical_series_frame(frame, kind="funding_rate", timeframe="8h")
    return canonical[
        (canonical["date"] >= pd.Timestamp(start)) & (canonical["date"] <= pd.Timestamp(end))
    ].reset_index(drop=True)


__all__ = [
    "HISTORY_CANDLES_URL",
    "INSTRUMENTS_URL",
    "base_volume_column",
    "MAX_CANDLES_PER_REQUEST",
    "OKX_VENUE",
    "download_okx_candles",
    "inst_id_for_pair",
    "okx_bar",
    "read_candles",
]

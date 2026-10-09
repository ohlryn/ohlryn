"""Reading what Bybit, OKX and Hyperliquid actually publish.

The three venues disagree with Binance and with each other about sort order,
where an error lives, how a bar is named, which end of an over-large window
gets truncated, and whether a candle is on the UTC grid at all. Each of those
fails quietly, so each has a check pinned to a captured response.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pandas as pd
import pytest
from _venue_fixtures import (
    captured,
    captured_bytes,
    recording,
    replaying,
    windowed,
)

from ohlryn.acquisition import AcquisitionError, TransferPolicy
from ohlryn.acquisition.binance._rest import _rows_to_frame as _binance_rows_to_frame
from ohlryn.acquisition.bybit import (
    BybitCategory,
    bybit_interval,
    category_for_pair,
    read_klines,
)
from ohlryn.acquisition.hyperliquid import (
    coin_for_pair,
    hyperliquid_interval,
    read_candle_snapshot,
)
from ohlryn.acquisition.okx import base_volume_column, inst_id_for_pair, okx_bar, read_candles
from ohlryn.acquisition.pipeline import request_windows

_DAY = timedelta(days=1)
_HOUR = timedelta(hours=1)
_NO_WAIT = TransferPolicy(initial_backoff=0.0, max_backoff=0.0)
_MARCH_1 = pd.Timestamp("2025-03-01", tz="UTC")


# --------------------------------------------------------------------------
# Bounded windows: the rule that replaces "trust the endpoint with the range"
# --------------------------------------------------------------------------


def test_no_window_asks_for_more_candles_than_the_endpoint_will_return() -> None:
    # Over the ceiling, Bybit answers with the oldest candle missing and says
    # nothing about it, so the ceiling is never crossed.
    windows = list(
        request_windows(
            datetime(2025, 3, 1, tzinfo=UTC),
            datetime(2025, 3, 1, 9, tzinfo=UTC),
            timeframe=_HOUR,
            max_candles_per_window=4,
        )
    )

    for window_start, window_end in windows:
        assert (window_end - window_start) // _HOUR + 1 <= 4
    assert windows[0][0] == datetime(2025, 3, 1, tzinfo=UTC)
    assert windows[-1][1] == datetime(2025, 3, 1, 9, tzinfo=UTC)


@pytest.mark.parametrize("offset", [timedelta(0), timedelta(minutes=30), timedelta(minutes=1)])
def test_every_candle_in_the_range_falls_inside_some_window(offset: timedelta) -> None:
    """Splitting a range must not lose a candle at a boundary.

    Candles sit on the venue's grid, not on the caller's start. Windows that
    merely abut leave a timeframe-wide opening between them, and a grid point
    lands in it whenever the caller's start is offset — a request from 00:30
    for hourly candles drops the 16:00 candle at the first boundary.
    """

    start = datetime(2025, 3, 1, tzinfo=UTC) + offset
    end = start + timedelta(hours=20)
    windows = list(request_windows(start, end, timeframe=_HOUR, max_candles_per_window=4))

    grid = [
        datetime(2025, 3, 1, tzinfo=UTC) + _HOUR * step
        for step in range(30)
        if start <= datetime(2025, 3, 1, tzinfo=UTC) + _HOUR * step <= end
    ]
    assert grid
    for candle in grid:
        assert any(window_start <= candle <= window_end for window_start, window_end in windows), (
            candle
        )


def test_an_endpoint_that_honours_the_whole_range_is_handed_it_whole() -> None:
    windows = list(
        request_windows(
            datetime(2025, 1, 1, tzinfo=UTC),
            datetime(2026, 1, 1, tzinfo=UTC),
            timeframe=_HOUR,
            max_candles_per_window=None,
        )
    )

    assert len(windows) == 1


# --------------------------------------------------------------------------
# Bybit
# --------------------------------------------------------------------------


def test_a_captured_bybit_page_decodes_oldest_first() -> None:
    # The rows arrive newest-first; a reader that trusted the order would build
    # a descending frame and every downstream invariant would reject it.
    with replaying("bybit-kline-1d") as client:
        frame = read_klines(
            client,
            symbol="BTCUSDT",
            category=BybitCategory.LINEAR,
            interval="D",
            timeframe=_DAY,
            start=datetime(2025, 3, 1, tzinfo=UTC),
            end=datetime(2025, 3, 3, tzinfo=UTC),
            policy=_NO_WAIT,
        )

    assert len(frame) == 3
    assert frame["date"].iloc[0] == _MARCH_1
    assert frame["date"].is_monotonic_increasing


def test_a_bybit_refusal_arrives_with_http_200_and_is_not_read_as_an_empty_market() -> None:
    # Captured: an invalid symbol answers 200 with retCode 10001. Reading the
    # status as the verdict would store "this pair has no candles".
    with replaying("bybit-error") as client, pytest.raises(AcquisitionError, match="retCode 10001"):
        read_klines(
            client,
            symbol="NOSUCHPAIR",
            category=BybitCategory.LINEAR,
            interval="D",
            timeframe=_DAY,
            start=datetime(2025, 3, 1, tzinfo=UTC),
            end=datetime(2025, 3, 3, tzinfo=UTC),
            policy=_NO_WAIT,
        )


def test_an_interval_bybit_does_not_publish_is_refused_before_it_is_asked_for() -> None:
    # Measured: interval=480 answers retCode 0, retMsg "OK" and no rows, which
    # is indistinguishable from a quiet market.
    with pytest.raises(AcquisitionError, match="publishes no 8h"):
        bybit_interval("8h")


@pytest.mark.parametrize(
    ("pair", "category"),
    [("BTC/USDT", BybitCategory.SPOT), ("BTC/USDT:USDT", BybitCategory.LINEAR)],
)
def test_the_bybit_product_line_comes_from_the_pair(pair: str, category: BybitCategory) -> None:
    assert category_for_pair(pair) is category


def test_a_bybit_inverse_pair_is_refused() -> None:
    with pytest.raises(AcquisitionError, match="only spot and linear"):
        category_for_pair("BTC/USD:BTC")


# --------------------------------------------------------------------------
# OKX
# --------------------------------------------------------------------------


def test_a_captured_okx_page_decodes_oldest_first_on_the_utc_grid() -> None:
    # Captured with bar=1Dutc, so the opens are UTC midnights rather than the
    # 16:00 the plain 1D bar would give.
    with replaying("okx-history-candles-1d") as client:
        frame = read_candles(
            client,
            inst_id="BTC-USDT-SWAP",
            bar="1Dutc",
            start=datetime(2025, 3, 1, tzinfo=UTC),
            end=datetime(2025, 3, 3, tzinfo=UTC),
            timeframe=_DAY,
            policy=_NO_WAIT,
        )

    assert len(frame) == 3
    assert frame["date"].iloc[0] == _MARCH_1
    assert {timestamp.hour for timestamp in pd.DatetimeIndex(frame["date"])} == {0}


def test_a_candle_okx_marks_unfinished_is_not_stored() -> None:
    # OKX is the only venue here that states completeness. The captured page's
    # newest row carries confirm "0"; the two behind it carry "1".
    page = captured("okx-forming-candle-1h")["data"]
    assert [row[-1] for row in page] == ["0", "1", "1"]

    with replaying("okx-forming-candle-1h") as client:
        frame = read_candles(
            client,
            inst_id="BTC-USDT-SWAP",
            bar="1H",
            start=datetime(2020, 1, 1, tzinfo=UTC),
            end=datetime(2030, 1, 1, tzinfo=UTC),
            timeframe=_HOUR,
            policy=_NO_WAIT,
        )

    assert len(frame) == 2
    assert int(page[0][0]) not in {
        int(timestamp.timestamp() * 1000) for timestamp in pd.DatetimeIndex(frame["date"])
    }


def test_a_swap_reports_volume_in_contracts_and_the_base_column_is_taken_instead() -> None:
    """The stored volume has to mean the same thing on every venue.

    OKX quotes a swap's ``vol`` in contracts, and one BTC-USDT-SWAP contract is
    0.01 BTC — so ``vol`` is exactly a hundred times the base-asset volume that
    Binance, Bybit and Hyperliquid all put in that column. Nothing rejects the
    inflated number: it is finite, non-negative, and forms a valid candle.
    """

    page = captured("okx-history-candles-1d")["data"]
    bybit_same_day = captured("bybit-kline-1d")["result"]["list"][-1]

    # The captured evidence for the multiplier, before any of our code runs.
    assert float(page[-1][5]) / float(page[-1][6]) == pytest.approx(100.0)

    with replaying("okx-history-candles-1d") as client:
        frame = read_candles(
            client,
            inst_id="BTC-USDT-SWAP",
            bar="1Dutc",
            start=datetime(2025, 3, 1, tzinfo=UTC),
            end=datetime(2025, 3, 3, tzinfo=UTC),
            timeframe=_DAY,
            policy=_NO_WAIT,
        )

    assert frame["volume"].iloc[0] == float(page[-1][6])
    # Same instrument, same day, another venue: the two have to be comparable.
    assert frame["volume"].iloc[0] == pytest.approx(float(bybit_same_day[5]), rel=0.1)


def test_spot_already_reports_volume_in_the_base_asset() -> None:
    # On spot the columns swap roles: ``vol`` is the base asset and ``volCcy``
    # the quote, so taking ``volCcy`` there would store a cash amount as volume.
    assert base_volume_column("BTC-USDT-SWAP") == 6
    assert base_volume_column("BTC-USDT") == 5


def test_an_okx_refusal_arrives_with_http_200_and_is_raised() -> None:
    with replaying("okx-error") as client, pytest.raises(AcquisitionError, match="code 51000"):
        read_candles(
            client,
            inst_id="BTC-USDT-SWAP",
            bar="8H",
            start=datetime(2025, 3, 1, tzinfo=UTC),
            end=datetime(2025, 3, 3, tzinfo=UTC),
            timeframe=timedelta(hours=8),
            policy=_NO_WAIT,
        )


@pytest.mark.parametrize(
    ("timeframe", "bar"),
    [("6h", "6Hutc"), ("12h", "12Hutc"), ("1d", "1Dutc"), ("3d", "3Dutc"), ("7d", "1Wutc")],
)
def test_bars_longer_than_four_hours_ask_for_the_utc_variant(timeframe: str, bar: str) -> None:
    # The plain bars are aligned to Hong Kong midnight: 1D opens at 16:00 UTC.
    assert okx_bar(timeframe) == bar


@pytest.mark.parametrize("timeframe", ["1m", "30m", "1h", "2h", "4h"])
def test_bars_up_to_four_hours_need_no_variant(timeframe: str) -> None:
    # Sixteen hours is a whole multiple of each, so both grids coincide.
    assert not okx_bar(timeframe).endswith("utc")


def test_the_okx_window_is_bracketed_the_way_the_endpoint_means_it() -> None:
    # `after` returns candles OLDER than the timestamp and `before` NEWER ones,
    # which is the reverse of what the words suggest. Swapping them asks for an
    # inverted range and answers with an empty list and no error.
    client, seen = recording(windowed(lambda start, end: [], envelope="okx"))
    with client:
        read_candles(
            client,
            inst_id="BTC-USDT-SWAP",
            bar="1Dutc",
            start=datetime(2025, 3, 1, tzinfo=UTC),
            end=datetime(2025, 3, 3, tzinfo=UTC),
            timeframe=_DAY,
            policy=_NO_WAIT,
        )

    params = seen[0].url.params
    assert int(params["after"]) > int(params["before"])
    assert int(params["after"]) == int(datetime(2025, 3, 4, tzinfo=UTC).timestamp() * 1000)
    assert int(params["before"]) == int(datetime(2025, 2, 28, tzinfo=UTC).timestamp() * 1000)


@pytest.mark.parametrize(
    ("pair", "inst_id"),
    [("BTC/USDT", "BTC-USDT"), ("BTC/USDT:USDT", "BTC-USDT-SWAP")],
)
def test_the_okx_instrument_comes_from_the_pair(pair: str, inst_id: str) -> None:
    assert inst_id_for_pair(pair) == inst_id


# --------------------------------------------------------------------------
# Hyperliquid
# --------------------------------------------------------------------------


def test_a_captured_hyperliquid_snapshot_keeps_close_and_high_apart() -> None:
    # The object lists o, c, h, l — close before high. Anything positional
    # swaps them, and the result still forms a valid-looking candle.
    rows = captured("hyperliquid-candle-snapshot-1d")
    assert list(rows[0]) == ["t", "T", "s", "i", "o", "c", "h", "l", "v", "n"]

    with replaying("hyperliquid-candle-snapshot-1d") as client:
        frame = read_candle_snapshot(
            client,
            coin="BTC",
            interval="1d",
            start=datetime(2025, 3, 1, tzinfo=UTC),
            end=datetime(2025, 3, 3, tzinfo=UTC),
            policy=_NO_WAIT,
        )

    assert frame["date"].iloc[0] == _MARCH_1
    assert frame["high"].iloc[0] == float(rows[0]["h"])
    assert frame["close"].iloc[0] == float(rows[0]["c"])
    assert frame["high"].iloc[0] != frame["close"].iloc[0]


def test_a_hyperliquid_candle_missing_a_field_is_named_rather_than_leaked() -> None:
    transport = httpx.MockTransport(lambda _r: httpx.Response(200, json=[{"t": 1, "o": "1"}]))
    with httpx.Client(transport=transport) as client, pytest.raises(AcquisitionError, match="'h'"):
        read_candle_snapshot(
            client,
            coin="BTC",
            interval="1d",
            start=datetime(2025, 3, 1, tzinfo=UTC),
            end=datetime(2025, 3, 3, tzinfo=UTC),
            policy=_NO_WAIT,
        )


def test_a_hyperliquid_pair_names_its_coin_and_its_settlement() -> None:
    assert coin_for_pair("BTC/USDC:USDC") == "BTC"
    with pytest.raises(AcquisitionError, match="only USDC perpetuals"):
        coin_for_pair("BTC/USDT:USDT")
    with pytest.raises(AcquisitionError, match="names no settlement currency"):
        coin_for_pair("BTC/USDC")


def test_an_interval_hyperliquid_does_not_publish_is_refused() -> None:
    with pytest.raises(AcquisitionError, match="publishes no 6h"):
        hyperliquid_interval("6h")


# --------------------------------------------------------------------------
# The point of all of it
# --------------------------------------------------------------------------


def test_every_venue_puts_the_same_day_on_the_same_grid() -> None:
    """A daily candle has to mean the same day whichever venue published it.

    This is the check the OKX bar mapping exists for: with the plain ``1D`` bar
    its candle for this day opens at 16:00 UTC, so a run holding OKX and
    Binance instruments would compare bars sixteen hours apart while every
    other invariant — spacing, ordering, envelopes — still passed.
    """

    opens = {}

    with replaying("bybit-kline-1d") as client:
        opens["bybit"] = read_klines(
            client,
            symbol="BTCUSDT",
            category=BybitCategory.LINEAR,
            interval="D",
            timeframe=_DAY,
            start=datetime(2025, 3, 1, tzinfo=UTC),
            end=datetime(2025, 3, 3, tzinfo=UTC),
            policy=_NO_WAIT,
        )["date"].iloc[0]

    with replaying("okx-history-candles-1d") as client:
        opens["okx"] = read_candles(
            client,
            inst_id="BTC-USDT-SWAP",
            bar="1Dutc",
            start=datetime(2025, 3, 1, tzinfo=UTC),
            end=datetime(2025, 3, 3, tzinfo=UTC),
            timeframe=_DAY,
            policy=_NO_WAIT,
        )["date"].iloc[0]

    with replaying("hyperliquid-candle-snapshot-1d") as client:
        opens["hyperliquid"] = read_candle_snapshot(
            client,
            coin="BTC",
            interval="1d",
            start=datetime(2025, 3, 1, tzinfo=UTC),
            end=datetime(2025, 3, 3, tzinfo=UTC),
            policy=_NO_WAIT,
        )["date"].iloc[0]

    opens["binance"] = _binance_rows_to_frame(
        [[int(_MARCH_1.timestamp() * 1000), "1", "2", "0.5", "1.5", "10"]]
    )["date"].iloc[0]

    assert set(opens.values()) == {_MARCH_1}


@pytest.mark.parametrize("venue", ["bybit", "okx"])
def test_a_rate_limit_reported_inside_a_200_body_is_retried_rather_than_raised(
    venue: str,
) -> None:
    """These venues put "later" in the envelope, not in the status.

    Reading the envelope as the verdict makes the whole retry policy dead code
    for them, and a long backfill then loses every candle it had already
    fetched to one transient limit.
    """

    limited, good = (
        ({"retCode": 10006, "retMsg": "Too many visits"}, "bybit-kline-1d")
        if venue == "bybit"
        else ({"code": "50011", "msg": "Rate limit reached"}, "okx-history-candles-1d")
    )
    answers = [httpx.Response(200, json=limited), httpx.Response(200, content=captured_bytes(good))]
    transport = httpx.MockTransport(lambda _r: answers.pop(0) if len(answers) > 1 else answers[0])

    with httpx.Client(transport=transport) as client:
        if venue == "bybit":
            frame = read_klines(
                client,
                symbol="BTCUSDT",
                category=BybitCategory.LINEAR,
                interval="D",
                timeframe=_DAY,
                start=datetime(2025, 3, 1, tzinfo=UTC),
                end=datetime(2025, 3, 3, tzinfo=UTC),
                policy=_NO_WAIT,
            )
        else:
            frame = read_candles(
                client,
                inst_id="BTC-USDT-SWAP",
                bar="1Dutc",
                start=datetime(2025, 3, 1, tzinfo=UTC),
                end=datetime(2025, 3, 3, tzinfo=UTC),
                timeframe=_DAY,
                policy=_NO_WAIT,
            )

    # The second answer was used: the limit was waited out, not surfaced.
    assert len(frame) == 3


@pytest.mark.parametrize("venue", ["bybit", "okx"])
def test_an_envelope_refusal_that_retrying_cannot_fix_is_still_raised(venue: str) -> None:
    refusal = (
        {"retCode": 10001, "retMsg": "params error"}
        if venue == "bybit"
        else {"code": "51000", "msg": "Parameter bar error"}
    )
    transport = httpx.MockTransport(lambda _r: httpx.Response(200, json=refusal))

    with httpx.Client(transport=transport) as client, pytest.raises(AcquisitionError):
        if venue == "bybit":
            read_klines(
                client,
                symbol="BTCUSDT",
                category=BybitCategory.LINEAR,
                interval="D",
                timeframe=_DAY,
                start=datetime(2025, 3, 1, tzinfo=UTC),
                end=datetime(2025, 3, 3, tzinfo=UTC),
                policy=_NO_WAIT,
            )
        else:
            read_candles(
                client,
                inst_id="BTC-USDT-SWAP",
                bar="8H",
                start=datetime(2025, 3, 1, tzinfo=UTC),
                end=datetime(2025, 3, 3, tzinfo=UTC),
                timeframe=_DAY,
                policy=_NO_WAIT,
            )

"""Acquiring a series end to end, and handing it to a run.

The bar these checks hold the downloader to is not that it returns a frame but
that a backtest reads what it wrote: same path, same values, no conversion in
between. The rest is about telling the truth when a source does not answer,
because a download that reports a hole as a quiet market is worse than one that
fails.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest
from _binance_fixtures import (
    CAPTURED_ARCHIVES,
    FakeBinance,
    archive_payload,
    archive_payload_from_open_times,
    checksum_body,
)

from ohlryn.acquisition import (
    AcquisitionDependencyError,
    AcquisitionError,
    AvailabilityBoundary,
    BinanceMarket,
    TransferPolicy,
    binance_interval,
    download_binance_candles,
    market_for_pair,
    read_stored_candles,
    resolve_candle_destination,
    symbol_for_pair,
)
from ohlryn.acquisition.transfer import require_httpx
from ohlryn.backtest.engine.assembly import build_engine
from ohlryn.config import load_backtest_spec

_SPOT_2025 = next(
    a for a in CAPTURED_ARCHIVES if a.market_segment == "spot" and a.epoch_unit == "us"
)
_FUTURES_2025 = next(
    a for a in CAPTURED_ARCHIVES if a.market_segment == "futures/um" and a.has_header_row
)
_NO_WAIT = TransferPolicy(initial_backoff=0.0, max_backoff=0.0, concurrency=2)

# The archive fixture carries 2025-03-01..03-03; the fake REST endpoint carries
# the rest of the window, so a complete acquisition is contiguous across both.
_START = datetime(2025, 3, 1, tzinfo=UTC)
_END = datetime(2025, 4, 5, tzinfo=UTC)
_AS_OF = datetime(2025, 4, 5, tzinfo=UTC)
_ARCHIVE_LAST = datetime(2025, 3, 3, tzinfo=UTC)


def _fake(archive=_SPOT_2025, *, checksum: bytes | None = None, payload: bytes | None = None):
    body = archive_payload(archive) if payload is None else payload
    digest = checksum_body(body, archive.zip_name) if checksum is None else checksum
    return FakeBinance(
        archives={archive.zip_name: body},
        checksums={archive.zip_name: digest},
        klines_first=_ARCHIVE_LAST + timedelta(days=1),
        klines_last=datetime(2025, 4, 4, tzinfo=UTC),
    )


def _download(tmp_path: Path, fake: FakeBinance, pair: str = "BTC/USDT", **overrides):
    with fake.client() as client:
        return download_binance_candles(
            pair,
            "1d",
            start=overrides.pop("start", _START),
            end=overrides.pop("end", _END),
            data_dir=tmp_path / "data",
            policy=_NO_WAIT,
            as_of=overrides.pop("as_of", _AS_OF),
            client=client,
            **overrides,
        )


def test_the_archive_and_the_rest_endpoint_join_into_one_contiguous_series(
    tmp_path: Path,
) -> None:
    # Spot archives report microseconds since 2025 while the REST endpoint
    # still reports milliseconds. Normalised per source, the two meet exactly;
    # normalised once at the end, they would be a thousand times apart and the
    # join would show up as a gap of thirty thousand years.
    result = _download(tmp_path, _fake())

    assert result.complete
    assert result.remaining_gaps == ()
    assert result.frame["date"].iloc[0] == pd.Timestamp("2025-03-01", tz="UTC")
    assert result.frame["date"].iloc[-1] == pd.Timestamp("2025-04-04", tz="UTC")
    assert len(result.frame) == 35


def test_the_file_lands_where_the_loader_resolves_and_reads_back_unchanged(
    tmp_path: Path,
) -> None:
    result = _download(tmp_path, _fake())

    expected = resolve_candle_destination(
        "BTC/USDT", "1d", data_dir=tmp_path / "data", venue="binance"
    )
    assert result.path == expected
    assert result.written
    pd.testing.assert_frame_equal(read_stored_candles(expected), result.frame)


def test_a_futures_pair_is_stored_under_the_futures_layout(tmp_path: Path) -> None:
    result = _download(tmp_path, _fake(_FUTURES_2025), pair="BTC/USDT:USDT")

    assert result.path.name == "BTC_USDT_USDT-1d-futures.feather"
    assert result.path.parent.name == "futures"
    assert len(result.frame) == 35


def test_a_segment_the_archive_never_published_is_an_absence_rather_than_a_failure(
    tmp_path: Path,
) -> None:
    # The window's trailing days have no archive file yet, and those 404s are
    # the ordinary answer: the symbol was not listed, or the day was never
    # published. Counting them as failures would make every ordinary download
    # report itself incomplete.
    fake = _fake()

    result = _download(tmp_path, fake)

    assert fake.requests is not None
    asked_for = {str(request.url).rsplit("/", 1)[-1] for request in fake.requests}
    assert "BTCUSDT-1d-2025-04-01.zip" in asked_for
    assert result.unavailable_segments == ()
    assert result.complete


def test_old_listing_day_checks_archive_then_uses_rest_if_unpublished(tmp_path: Path) -> None:
    listed_at = datetime(2023, 5, 5, tzinfo=UTC)
    first_candle = listed_at + timedelta(hours=16, minutes=30)
    fake = FakeBinance(
        archives={},
        checksums={},
        klines_first=first_candle,
        klines_last=first_candle + timedelta(minutes=30),
        klines_step=timedelta(minutes=15),
        onboard_date=listed_at,
        symbol="1000PEPEUSDT",
    )

    with fake.client() as client:
        result = download_binance_candles(
            "1000PEPE/USDT:USDT",
            "15m",
            start=datetime(2017, 1, 1, tzinfo=UTC),
            end=first_candle + timedelta(minutes=30),
            data_dir=tmp_path,
            as_of=datetime(2026, 9, 29, tzinfo=UTC),
            policy=_NO_WAIT,
            client=client,
        )

    assert result.complete
    assert result.unavailable_segments == ()
    assert result.leading_shortfall == (listed_at, first_candle - timedelta(minutes=15))
    assert fake.requests is not None
    archive_requests = [r for r in fake.requests if r.url.host == "data.binance.vision"]
    rest_requests = [r for r in fake.requests if r.url.path == "/fapi/v1/klines"]
    assert any(r.url.path.endswith("1000PEPEUSDT-15m-2023-05-05.zip") for r in archive_requests)
    assert rest_requests
    assert fake.requests.index(archive_requests[0]) < fake.requests.index(rest_requests[0])


def test_the_rest_phase_resumes_where_the_archive_actually_stopped(tmp_path: Path) -> None:
    # Not where the bulk plan guessed it would stop. The archive fixture ends
    # on 2025-03-03, so asking the endpoint from the window start instead would
    # re-fetch three days the bulk file already carried.
    fake = _fake()

    _download(tmp_path, fake)

    assert fake.requests is not None
    tail = next(request for request in fake.requests if request.url.host.endswith("binance.com"))
    assert int(tail.url.params["startTime"]) == int(
        (_ARCHIVE_LAST + timedelta(days=1)).timestamp() * 1000
    )


def test_an_archive_with_no_published_checksum_is_refused_and_reported(tmp_path: Path) -> None:
    fake = _fake()
    fake.checksums = {}

    result = _download(tmp_path, fake)

    assert [segment.name for segment in result.unavailable_segments] == [_SPOT_2025.zip_name]
    assert "publishes no checksum" in result.unavailable_segments[0].reason
    assert not result.complete
    # The rest of the window still arrives: one unreadable segment does not
    # invalidate a long download, its bytes are simply not used.
    assert result.frame["date"].iloc[0] == pd.Timestamp("2025-03-04", tz="UTC")


def test_an_archive_whose_bytes_do_not_match_its_digest_is_refused(tmp_path: Path) -> None:
    fake = _fake(checksum=checksum_body(b"different bytes entirely", _SPOT_2025.zip_name))

    result = _download(tmp_path, fake)

    assert "does not match its published checksum" in result.unavailable_segments[0].reason
    assert result.frame["date"].iloc[0] == pd.Timestamp("2025-03-04", tz="UTC")


def test_a_rest_failure_is_not_reinterpreted_as_an_empty_market(tmp_path: Path) -> None:
    fake = _fake(_FUTURES_2025)
    fake.onboard_date = _START
    fake.klines_status = 500

    with pytest.raises(AcquisitionError, match="gave up on .*/fapi/v1/klines"):
        _download(tmp_path, fake, pair="BTC/USDT:USDT")


def test_an_invalid_symbol_answer_is_an_attested_unavailable_segment(tmp_path: Path) -> None:
    # A delisted futures symbol is answered with HTTP 400 and code -1121. That
    # is the source stating the symbol does not exist, not a fault to retry.
    fake = _fake(_FUTURES_2025)
    fake.onboard_date = _START
    fake.klines_status = 400
    fake.klines_error_body = {"code": -1121, "msg": "Invalid symbol."}

    result = _download(tmp_path, fake, pair="BTC/USDT:USDT")

    assert not result.complete
    assert [segment.unlisted for segment in result.unavailable_segments] == [True]
    assert "-1121" in result.unavailable_segments[0].reason
    assert result.written
    assert result.candle_count == 3
    assert not result.source_answered_gaps
    stored = read_stored_candles(result.path)
    assert len(stored) == 3


def test_any_other_klines_refusal_still_propagates(tmp_path: Path) -> None:
    fake = _fake(_FUTURES_2025)
    fake.onboard_date = _START
    fake.klines_status = 400
    fake.klines_error_body = {"code": -1130, "msg": "Invalid data sent for a parameter."}

    with pytest.raises(AcquisitionError, match="HTTP 400"):
        _download(tmp_path, fake, pair="BTC/USDT:USDT")


def test_checksum_verification_can_be_declined_but_only_on_purpose(tmp_path: Path) -> None:
    fake = _fake()
    fake.checksums = {}

    result = _download(tmp_path, fake, verify_checksums=False)

    assert result.unavailable_segments == ()
    assert result.frame["date"].iloc[0] == pd.Timestamp("2025-03-01", tz="UTC")


def test_a_still_forming_candle_is_not_stored(tmp_path: Path) -> None:
    # as_of falls inside the 2025-04-04 candle, so that candle has not closed.
    result = _download(tmp_path, _fake(), as_of=datetime(2025, 4, 4, 12, tzinfo=UTC))

    assert result.frame["date"].iloc[-1] == pd.Timestamp("2025-04-03", tz="UTC")


def test_a_second_run_keeps_what_is_stored_and_extends_it(tmp_path: Path) -> None:
    first = _download(
        tmp_path,
        _fake(),
        start=datetime(2025, 3, 4, tzinfo=UTC),
        end=datetime(2025, 3, 20, tzinfo=UTC),
        as_of=datetime(2025, 3, 20, tzinfo=UTC),
    )
    assert first.frame["date"].iloc[0] == pd.Timestamp("2025-03-04", tz="UTC")
    assert first.frame["date"].iloc[-1] == pd.Timestamp("2025-03-19", tz="UTC")

    second = _download(tmp_path, _fake(), start=datetime(2025, 3, 4, tzinfo=UTC))

    assert second.frame["date"].iloc[0] == pd.Timestamp("2025-03-04", tz="UTC")
    assert second.frame["date"].iloc[-1] == pd.Timestamp("2025-04-04", tz="UTC")


def test_asking_for_older_history_than_is_stored_actually_reaches_back(tmp_path: Path) -> None:
    # Resuming from the last stored candle unconditionally — as the migrated
    # implementation did — makes a backfill request fetch nothing at all.
    _download(
        tmp_path,
        _fake(),
        start=datetime(2025, 3, 4, tzinfo=UTC),
        end=datetime(2025, 3, 20, tzinfo=UTC),
        as_of=datetime(2025, 3, 20, tzinfo=UTC),
    )

    backfilled = _download(tmp_path, _fake())

    assert backfilled.frame["date"].iloc[0] == pd.Timestamp("2025-03-01", tz="UTC")
    assert len(backfilled.frame) == 35


def test_an_interior_gap_is_asked_for_again_and_reported_when_it_stays_empty(
    tmp_path: Path,
) -> None:
    # The fake serves nothing before 2025-03-10, so the stored series starts
    # with a hole the REST endpoint cannot close.
    stored = pd.DataFrame(
        {
            "date": pd.to_datetime(["2025-03-01", "2025-03-08"], utc=True),
            "open": [1.0, 1.0],
            "high": [2.0, 2.0],
            "low": [0.5, 0.5],
            "close": [1.5, 1.5],
            "volume": [1.0, 1.0],
        }
    )
    destination = resolve_candle_destination(
        "BTC/USDT", "1d", data_dir=tmp_path / "data", venue="binance"
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    stored.to_feather(destination)

    fake = FakeBinance(archives={}, checksums={}, klines_first=None, klines_last=None)
    result = _download(tmp_path, fake)

    assert result.remaining_gaps == (
        (datetime(2025, 3, 2, tzinfo=UTC), datetime(2025, 3, 7, tzinfo=UTC)),
    )
    assert not result.complete
    # The hole was asked for and the source answered nothing: attested.
    assert result.source_answered_gaps


def test_gaps_beyond_the_per_run_request_cap_are_not_attested_as_answered(
    tmp_path: Path,
) -> None:
    # Every other day for 60 stored days leaves 59 one-day holes; the gap pass asks
    # about 50 of them, so the rest were never put to the source.
    days = pd.date_range("2025-03-01", periods=60, freq="2D", tz="UTC")
    destination = resolve_candle_destination(
        "BTC/USDT", "1d", data_dir=tmp_path / "data", venue="binance"
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {"date": days, "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 1.0}
    ).to_feather(destination)

    fake = FakeBinance(archives={}, checksums={}, klines_first=None, klines_last=None)
    result = _download(
        tmp_path, fake, end=days[-1].to_pydatetime(), as_of=datetime(2026, 1, 1, tzinfo=UTC)
    )

    assert len(result.remaining_gaps) == 59
    assert not result.source_answered_gaps


def test_acquiring_an_earlier_window_does_not_delete_what_a_later_one_stored(
    tmp_path: Path,
) -> None:
    # The visibility cut answers "has this candle closed", and a stored candle
    # newer than as_of has closed — it just closed after the instant this run
    # is asking about. Cutting the merged frame instead of the fetched one
    # reads those as still forming and truncates the file to the new window.
    late = FakeBinance(
        archives={},
        checksums={},
        klines_first=datetime(2025, 3, 1, tzinfo=UTC),
        klines_last=datetime(2025, 3, 30, tzinfo=UTC),
    )
    _download(
        tmp_path,
        late,
        start=_START,
        end=datetime(2025, 3, 31, tzinfo=UTC),
        as_of=datetime(2025, 3, 31, tzinfo=UTC),
    )

    early = FakeBinance(
        archives={},
        checksums={},
        klines_first=datetime(2025, 1, 1, tzinfo=UTC),
        klines_last=datetime(2025, 1, 30, tzinfo=UTC),
    )
    result = _download(
        tmp_path,
        early,
        start=datetime(2025, 1, 1, tzinfo=UTC),
        end=datetime(2025, 1, 31, tzinfo=UTC),
        as_of=datetime(2025, 1, 31, tzinfo=UTC),
    )

    assert (result.frame["date"] >= pd.Timestamp("2025-03-01", tz="UTC")).sum() == 30
    assert result.frame["date"].iloc[0] == pd.Timestamp("2025-01-01", tz="UTC")


def test_a_hole_outside_the_asked_for_window_is_neither_filled_nor_charged_for(
    tmp_path: Path,
) -> None:
    # An unrelated earlier window left in the file is separated from this one
    # by a gap that is arithmetic, not intent. Filling it turns a request for
    # an hour of one-minute candles into more than a year of them — hundreds of
    # paginated requests, which is exactly the fan-out that earns an IP ban.
    destination = resolve_candle_destination(
        "BTC/USDT", "1m", data_dir=tmp_path / "data", venue="binance"
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "date": pd.to_datetime(["2024-01-01T00:00", "2024-01-01T00:01"], utc=True),
            "open": [1.0, 1.0],
            "high": [2.0, 2.0],
            "low": [0.5, 0.5],
            "close": [1.5, 1.5],
            "volume": [1.0, 1.0],
        }
    ).to_feather(destination)
    fake = FakeBinance(
        archives={},
        checksums={},
        klines_first=datetime(2024, 1, 1, tzinfo=UTC),
        klines_last=datetime(2025, 3, 1, 1, tzinfo=UTC),
        klines_step=timedelta(minutes=1),
    )

    with fake.client() as client:
        result = download_binance_candles(
            "BTC/USDT",
            "1m",
            start=datetime(2025, 3, 1, tzinfo=UTC),
            end=datetime(2025, 3, 1, 1, tzinfo=UTC),
            data_dir=tmp_path / "data",
            policy=_NO_WAIT,
            as_of=datetime(2025, 3, 1, 2, tzinfo=UTC),
            client=client,
        )

    assert fake.requests is not None
    assert len(fake.requests) < 10
    assert result.candle_count < 100
    assert result.remaining_gaps == ()


def test_the_gap_pass_cannot_slip_a_still_forming_candle_past_the_visibility_cut(
    tmp_path: Path,
) -> None:
    # A gap that runs to the end of the requested window reaches past the last
    # closed candle. Cutting only the bulk and tail frames leaves this as the
    # one path a forming candle can take into the file.
    destination = resolve_candle_destination(
        "BTC/USDT", "1d", data_dir=tmp_path / "data", venue="binance"
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "date": pd.to_datetime(["2025-03-01", "2025-03-02"], utc=True),
            "open": [1.0, 1.0],
            "high": [2.0, 2.0],
            "low": [0.5, 0.5],
            "close": [1.5, 1.5],
            "volume": [1.0, 1.0],
        }
    ).to_feather(destination)
    fake = FakeBinance(
        archives={},
        checksums={},
        klines_first=datetime(2025, 1, 1, tzinfo=UTC),
        klines_last=datetime(2025, 3, 2, tzinfo=UTC),
    )

    with fake.client() as client:
        result = download_binance_candles(
            "BTC/USDT",
            "1d",
            start=datetime(2025, 1, 1, tzinfo=UTC),
            # The 02-10 candle only closes on 02-11, after as_of.
            end=datetime(2025, 2, 10, tzinfo=UTC),
            data_dir=tmp_path / "data",
            policy=_NO_WAIT,
            as_of=datetime(2025, 2, 10, 12, tzinfo=UTC),
            client=client,
        )

    in_window = result.frame[result.frame["date"] <= pd.Timestamp("2025-02-10", tz="UTC")]
    assert in_window["date"].iloc[-1] == pd.Timestamp("2025-02-09", tz="UTC")


def test_an_empty_window_is_refused_rather_than_silently_reversed(tmp_path: Path) -> None:
    with pytest.raises(AcquisitionError, match="ends before it starts"):
        _download(tmp_path, _fake(), start=_END, end=_START)


@pytest.mark.parametrize(
    ("pair", "market", "symbol"),
    [
        ("BTC/USDT", BinanceMarket.SPOT, "BTCUSDT"),
        ("BTC/USDT:USDT", BinanceMarket.USD_M_FUTURES, "BTCUSDT"),
        ("ETH/USDC:USDC", BinanceMarket.USD_M_FUTURES, "ETHUSDC"),
    ],
)
def test_the_pair_is_the_only_thing_that_says_which_market_it_trades_on(
    pair: str, market: BinanceMarket, symbol: str
) -> None:
    assert market_for_pair(pair) is market
    assert symbol_for_pair(pair) == symbol


def test_a_coin_margined_pair_is_refused_rather_than_read_as_usd_margined() -> None:
    with pytest.raises(AcquisitionError, match="only spot and USD-margined futures"):
        market_for_pair("BTC/USD:BTC")


def test_the_market_decides_the_page_the_endpoint_will_honour() -> None:
    # Spot clamps a larger request without saying so; futures rejects one.
    assert BinanceMarket.SPOT.page_size == 1000
    assert BinanceMarket.USD_M_FUTURES.page_size == 1500


@pytest.mark.parametrize(("timeframe", "interval"), [("1h", "1h"), ("60m", "1h"), ("7d", "1w")])
def test_a_canonical_timeframe_becomes_the_interval_the_archive_names(
    timeframe: str, interval: str
) -> None:
    assert binance_interval(timeframe) == interval


def test_a_timeframe_binance_does_not_publish_is_refused() -> None:
    with pytest.raises(AcquisitionError, match="publishes no 7m klines"):
        binance_interval("7m")


def test_an_incomplete_install_names_the_missing_dependency_and_repair(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "httpx", None)

    with pytest.raises(AcquisitionDependencyError, match="httpx.*normal Ohlryn install") as error:
        require_httpx()
    assert "Repair or reinstall" in str(error.value)
    assert "optional" not in str(error.value)


_STRATEGY = """
from ohlryn.strategy import IStrategy


class redacted_0394df5c8b59ca05(IStrategy):
    can_short = False
    custom_leverage = 1

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [int(position == 1) for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [int(position == 10) for position in range(len(rows))]
        return rows

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return 100.0
"""


def _spec_document() -> dict:
    return {
        "schema_version": 1,
        "account": {
            "settlement_currency": "USDT",
            "initial_cash": 5000,
            "margin": {"policy": "cross", "max_leverage": 1, "short_enabled": False},
        },
        "cost_model": {
            "commission": {"enabled": False, "model": "none", "rate": 0},
            "slippage": {"enabled": False, "model": "none", "rate": 0},
            "funding": {"enabled": False},
        },
        "execution_policy": {"event_order": "candle_event_order_v1"},
        "mark_policy": {"policy": "position_worst"},
        "liquidation_policy": {"maintenance_margin_rate": 0.004},
        "data": {"exchange": "binance"},
        "workspace": {"source": "external", "path": "workspace"},
        "strategies": [
            {
                "id": "redacted_0b5fba314f889c17",
                "class_name": "redacted_0394df5c8b59ca05",
                "instruments": ["BTC/USDT"],
                "calendar": "always_open",
                "timeframe": "1d",
            }
        ],
    }


def test_a_backtest_runs_on_the_candles_the_download_wrote(tmp_path: Path) -> None:
    acquired = _download(tmp_path, _fake())
    strategies = tmp_path / "workspace" / "strategies"
    strategies.mkdir(parents=True)
    (strategies / "redacted_0b5fba314f889c17.py").write_text(_STRATEGY, encoding="utf-8")
    config = tmp_path / "config.json"
    config.write_text(json.dumps(_spec_document()), encoding="utf-8")

    engine = build_engine(
        load_backtest_spec(config.read_text(encoding="utf-8")), config_root=tmp_path
    )
    trades, equity = engine.run()

    # The run had to resolve the same path, read the same feather file and
    # accept the same values; nothing converts between the two sides.
    assert len(equity) == len(acquired.frame)
    assert len(trades) == 1


def test_a_start_that_falls_mid_candle_is_not_reported_as_a_shortfall(tmp_path: Path) -> None:
    # Candles sit on the venue's grid, so asking from 00:30 for hourly candles
    # is answered correctly by one opening at 01:00. Calling that a shortfall
    # reports an inverted span and marks every off-grid request incomplete.
    fake = FakeBinance(
        archives={},
        checksums={},
        klines_first=datetime(2025, 3, 1, tzinfo=UTC),
        klines_last=datetime(2025, 3, 2, tzinfo=UTC),
        klines_step=timedelta(hours=1),
    )

    with fake.client() as client:
        result = download_binance_candles(
            "BTC/USDT",
            "1h",
            start=datetime(2025, 3, 1, 0, 30, tzinfo=UTC),
            end=datetime(2025, 3, 2, tzinfo=UTC),
            data_dir=tmp_path / "data",
            policy=_NO_WAIT,
            as_of=datetime(2025, 3, 3, tzinfo=UTC),
            client=client,
        )

    assert result.remaining_gaps == ()
    assert result.complete


def test_retention_after_onboarding_remains_incomplete(tmp_path: Path) -> None:
    listed_at = datetime(2025, 3, 1, tzinfo=UTC)
    fake = FakeBinance(
        archives={},
        checksums={},
        klines_first=datetime(2025, 3, 20, tzinfo=UTC),
        klines_last=datetime(2025, 3, 31, tzinfo=UTC),
        onboard_date=listed_at,
    )

    with fake.client() as client:
        result = download_binance_candles(
            "BTC/USDT:USDT",
            "1d",
            start=listed_at,
            end=datetime(2025, 3, 31, tzinfo=UTC),
            data_dir=tmp_path / "data",
            policy=_NO_WAIT,
            as_of=datetime(2025, 4, 1, tzinfo=UTC),
            client=client,
        )

    assert result.leading_shortfall is None
    assert result.remaining_gaps == ((listed_at, datetime(2025, 3, 19, tzinfo=UTC)),)
    assert not result.complete


def test_a_window_that_begins_before_the_data_does_is_reported(tmp_path: Path) -> None:
    # A venue that keeps only recent history answers the early windows with
    # nothing, and the frame it leaves is contiguous — so no interior gap says
    # the request went largely unanswered. Only the leading shortfall does.
    fake = FakeBinance(
        archives={},
        checksums={},
        klines_first=datetime(2025, 3, 20, tzinfo=UTC),
        klines_last=datetime(2025, 3, 31, tzinfo=UTC),
    )

    with fake.client() as client:
        result = download_binance_candles(
            "BTC/USDT",
            "1d",
            start=_START,
            end=datetime(2025, 3, 31, tzinfo=UTC),
            data_dir=tmp_path / "data",
            policy=_NO_WAIT,
            as_of=datetime(2025, 4, 1, tzinfo=UTC),
            client=client,
        )

    assert not result.complete
    assert result.remaining_gaps == ((_START, datetime(2025, 3, 19, tzinfo=UTC)),)
    # A leading hole may be a retention floor, not an empty answer.
    assert not result.source_answered_gaps


def test_source_onboard_date_makes_only_the_pre_listing_prefix_complete(
    tmp_path: Path,
) -> None:
    listed_at = datetime(2025, 3, 20, tzinfo=UTC)
    fake = FakeBinance(
        archives={},
        checksums={},
        klines_first=listed_at,
        klines_last=datetime(2025, 3, 31, tzinfo=UTC),
        onboard_date=listed_at,
    )

    with fake.client() as client:
        result = download_binance_candles(
            "BTC/USDT:USDT",
            "1d",
            start=_START,
            end=datetime(2025, 3, 31, tzinfo=UTC),
            data_dir=tmp_path / "data",
            policy=_NO_WAIT,
            as_of=datetime(2025, 4, 1, tzinfo=UTC),
            client=client,
        )

    assert fake.requests is not None
    exchange_info = [
        request for request in fake.requests if request.url.path == "/fapi/v1/exchangeInfo"
    ]
    kline_requests = [request for request in fake.requests if request.url.path == "/fapi/v1/klines"]
    assert len(exchange_info) == 1
    assert min(int(request.url.params["startTime"]) for request in kline_requests) == int(
        listed_at.timestamp() * 1000
    )
    assert result.remaining_gaps == ()
    assert result.complete
    assert result.availability == AvailabilityBoundary(
        available_from=listed_at,
        evidence="Binance USD-M exchangeInfo onboardDate",
    )


def test_archive_leading_gap_is_rest_backfilled_from_the_source_boundary(
    tmp_path: Path,
) -> None:
    listed_at = datetime(2023, 5, 5, tzinfo=UTC)
    first_kline = datetime(2023, 5, 5, 16, 30, tzinfo=UTC)
    archive_name = "1000PEPEUSDT-30m-2023-05-06.zip"
    archive = archive_payload_from_open_times(
        archive_name,
        datetime(2023, 5, 6, tzinfo=UTC),
        datetime(2023, 5, 6, 0, 30, tzinfo=UTC),
    )
    fake = FakeBinance(
        archives={archive_name: archive},
        checksums={archive_name: checksum_body(archive, archive_name)},
        klines_first=first_kline,
        klines_last=datetime(2023, 5, 8, 23, 30, tzinfo=UTC),
        klines_step=timedelta(minutes=30),
        onboard_date=listed_at,
        symbol="1000PEPEUSDT",
    )

    with fake.client() as client:
        result = download_binance_candles(
            "1000PEPE/USDT:USDT",
            "30m",
            start=listed_at,
            end=datetime(2023, 5, 9, tzinfo=UTC),
            data_dir=tmp_path / "data",
            policy=_NO_WAIT,
            as_of=datetime(2023, 5, 9, tzinfo=UTC),
            client=client,
        )

    assert fake.requests is not None
    kline_requests = [request for request in fake.requests if request.url.path == "/fapi/v1/klines"]
    assert min(int(request.url.params["startTime"]) for request in kline_requests) == int(
        listed_at.timestamp() * 1000
    )
    assert result.frame["date"].iloc[0] == pd.Timestamp(first_kline)
    assert result.leading_shortfall == (
        listed_at,
        first_kline - timedelta(minutes=30),
    )
    assert result.remaining_gaps == ()
    assert result.complete


def test_unlisted_symbol_without_any_archive_leaves_no_new_file(tmp_path: Path) -> None:
    fake = _fake(_FUTURES_2025)
    fake.archives.clear()
    fake.checksums.clear()
    fake.onboard_date = _START
    fake.klines_status = 400
    fake.klines_error_body = {"code": -1121, "msg": "Invalid symbol."}
    result = _download(tmp_path, fake, pair="BTC/USDT:USDT")
    assert not result.written and result.candle_count == 0
    assert not result.path.exists()
    assert any(segment.unlisted for segment in result.unavailable_segments)

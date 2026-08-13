"""The download command's contract with whatever is running it.

The interesting part is the exit code. A download that could not reach a source
still writes the candles it did get, so "it wrote a file" is not the same as
"the series is complete" and only the exit code carries that difference to a
script.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import pytest

from ohlryn.acquisition import AcquisitionError, CandleAcquisitionResult, UnavailableSegment
from ohlryn.cli import main


def _result(**overrides) -> CandleAcquisitionResult:
    frame = pd.DataFrame(
        {
            "date": pd.date_range("2025-03-01", periods=3, freq="1D", tz="UTC"),
            "open": [1.0] * 3,
            "high": [2.0] * 3,
            "low": [0.5] * 3,
            "close": [1.5] * 3,
            "volume": [1.0] * 3,
        }
    )
    defaults = {
        "path": Path("data/binance/BTC_USDT-1d.feather"),
        "frame": frame,
        "written": True,
    }
    return CandleAcquisitionResult(**{**defaults, **overrides})


@pytest.fixture
def calls(monkeypatch):
    """Record what the command asked the downloader for."""

    recorded: list[dict] = []
    outcomes: list[CandleAcquisitionResult] = [_result()]

    def download(pair, timeframe, **kwargs):
        recorded.append({"pair": pair, "timeframe": timeframe, **kwargs})
        return outcomes[0] if len(outcomes) == 1 else outcomes.pop(0)

    monkeypatch.setattr("ohlryn.acquisition.download_binance_candles", download)
    recorded_outcomes = (recorded, outcomes)
    return recorded_outcomes


def test_every_pair_and_timeframe_pairing_is_acquired(calls, capsys) -> None:
    recorded, _ = calls

    code = main(
        [
            "download",
            "--pair",
            "BTC/USDT",
            "ETH/USDT",
            "--timeframe",
            "1h",
            "1d",
            "--start",
            "2025-03-01",
            "--end",
            "2025-04-01",
            "--data",
            "candles",
        ]
    )

    assert code == 0
    assert [(call["pair"], call["timeframe"]) for call in recorded] == [
        ("BTC/USDT", "1h"),
        ("BTC/USDT", "1d"),
        ("ETH/USDT", "1h"),
        ("ETH/USDT", "1d"),
    ]
    assert recorded[0]["data_dir"] == Path("candles")
    assert recorded[0]["venue"] == "binance"
    assert recorded[0]["verify_checksums"] is True
    assert capsys.readouterr().out.count("3 candles") == 4


def test_a_bare_day_is_read_as_its_first_instant_in_utc(calls) -> None:
    recorded, _ = calls

    main(["download", "--pair", "BTC/USDT", "--timeframe", "1d", "--start", "2025-03-01"])

    assert recorded[0]["start"] == datetime(2025, 3, 1, tzinfo=UTC)


def test_an_explicit_timestamp_has_to_state_utc(calls, capsys) -> None:
    code = main(
        [
            "download",
            "--pair",
            "BTC/USDT",
            "--timeframe",
            "1d",
            "--start",
            "2025-03-01T06:00:00",
        ]
    )

    assert code == 2
    assert "ISO-8601 UTC" in capsys.readouterr().err


def test_an_explicit_utc_timestamp_is_accepted(calls) -> None:
    recorded, _ = calls

    main(
        [
            "download",
            "--pair",
            "BTC/USDT",
            "--timeframe",
            "1d",
            "--start",
            "2025-03-01T06:00:00Z",
        ]
    )

    assert recorded[0]["start"] == datetime(2025, 3, 1, 6, tzinfo=UTC)


def test_an_unanswered_source_writes_the_candles_it_got_and_still_exits_non_zero(
    calls, capsys
) -> None:
    _, outcomes = calls
    outcomes[0] = _result(
        unavailable_segments=(UnavailableSegment("BTCUSDT-1d-2025-03.zip", "checksum mismatch"),)
    )

    code = main(["download", "--pair", "BTC/USDT", "--timeframe", "1d", "--start", "2025-03-01"])

    captured = capsys.readouterr()
    assert code == 1
    assert "3 candles" in captured.out
    assert "unavailable: BTCUSDT-1d-2025-03.zip: checksum mismatch" in captured.err


def test_a_gap_that_could_not_be_filled_is_named_on_the_error_stream(calls, capsys) -> None:
    _, outcomes = calls
    outcomes[0] = _result(
        remaining_gaps=((datetime(2025, 3, 2, tzinfo=UTC), datetime(2025, 3, 7, tzinfo=UTC)),)
    )

    code = main(["download", "--pair", "BTC/USDT", "--timeframe", "1d", "--start", "2025-03-01"])

    assert code == 1
    assert "gap: 2025-03-02T00:00:00+00:00 .. 2025-03-07T00:00:00+00:00" in capsys.readouterr().err


def test_declining_checksum_verification_is_passed_through_explicitly(calls) -> None:
    recorded, _ = calls

    main(
        [
            "download",
            "--pair",
            "BTC/USDT",
            "--timeframe",
            "1d",
            "--start",
            "2025-03-01",
            "--no-verify-checksums",
            "--venue",
            "binance-futures",
            "--concurrency",
            "3",
        ]
    )

    assert recorded[0]["verify_checksums"] is False
    assert recorded[0]["venue"] == "binance-futures"
    assert recorded[0]["policy"].concurrency == 3


def test_a_concurrency_the_policy_refuses_is_reported_rather_than_applied(calls, capsys) -> None:
    code = main(
        [
            "download",
            "--pair",
            "BTC/USDT",
            "--timeframe",
            "1d",
            "--start",
            "2025-03-01",
            "--concurrency",
            "0",
        ]
    )

    assert code == 2
    assert "concurrency must be at least 1" in capsys.readouterr().err


def test_a_source_that_cannot_be_read_at_all_is_an_error_rather_than_an_incomplete_run(
    monkeypatch, capsys
) -> None:
    def refuse(pair, timeframe, **kwargs):
        raise AcquisitionError("BTC/USD:BTC settles in BTC")

    monkeypatch.setattr("ohlryn.acquisition.download_binance_candles", refuse)

    code = main(["download", "--pair", "BTC/USD:BTC", "--timeframe", "1d", "--start", "2025-03-01"])

    assert code == 2
    assert "download error: BTC/USD:BTC 1d: BTC/USD:BTC settles in BTC" in capsys.readouterr().err


@pytest.fixture
def venue_calls(monkeypatch):
    """Record which venue downloader the command reached for."""

    recorded: list[dict] = []

    def make(name):
        def download(pair, timeframe, **kwargs):
            recorded.append({"source": name, "pair": pair, **kwargs})
            return _result()

        return download

    for name in ("binance", "bybit", "okx", "hyperliquid"):
        monkeypatch.setattr(f"ohlryn.acquisition.download_{name}_candles", make(name), raising=True)
    return recorded


@pytest.mark.parametrize("source", ["binance", "bybit", "okx", "hyperliquid"])
def test_the_source_decides_which_venue_is_asked(venue_calls, source: str) -> None:
    code = main(
        [
            "download",
            "--pair",
            "BTC/USDT:USDT",
            "--timeframe",
            "1d",
            "--start",
            "2025-03-01",
            "--source",
            source,
        ]
    )

    assert code == 0
    assert venue_calls[0]["source"] == source


def test_the_storage_directory_defaults_to_the_source_a_run_would_declare(venue_calls) -> None:
    main(
        [
            "download",
            "--pair",
            "BTC/USDT:USDT",
            "--timeframe",
            "1d",
            "--start",
            "2025-03-01",
            "--source",
            "okx",
        ]
    )

    assert venue_calls[0]["venue"] == "okx"


def test_the_storage_directory_can_still_be_named_explicitly(venue_calls) -> None:
    main(
        [
            "download",
            "--pair",
            "BTC/USDT:USDT",
            "--timeframe",
            "1d",
            "--start",
            "2025-03-01",
            "--source",
            "okx",
            "--venue",
            "okx-swap",
        ]
    )

    assert venue_calls[0]["venue"] == "okx-swap"


def test_only_the_archive_backed_source_takes_a_checksum_option(venue_calls) -> None:
    # Binance is the one venue with an archive to verify; passing the flag to a
    # REST-only source would silently do nothing.
    main(
        [
            "download",
            "--pair",
            "BTC/USDT:USDT",
            "--timeframe",
            "1d",
            "--start",
            "2025-03-01",
            "--source",
            "bybit",
        ]
    )

    assert "verify_checksums" not in venue_calls[0]


def test_declining_checksums_on_a_source_that_publishes_none_is_refused(
    venue_calls, capsys
) -> None:
    code = main(
        [
            "download",
            "--pair",
            "BTC/USDT:USDT",
            "--timeframe",
            "1d",
            "--start",
            "2025-03-01",
            "--source",
            "okx",
            "--no-verify-checksums",
        ]
    )

    assert code == 2
    assert "publishes no archive checksums" in capsys.readouterr().err

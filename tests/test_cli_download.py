"""The download command's contract with whatever is running it.

The interesting part is the exit code. A download that could not reach a source
still writes the candles it did get, so "it wrote a file" is not the same as
"the series is complete" and only the exit code carries that difference to a
script.

The command acquires two different things, and they fail independently. Candles
that arrived stay correct when the instrument's published increments could not
be read, and the reverse holds too, so each is reported on its own line and the
exit code is the conjunction.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import pytest

from ohlryn.acquisition import (
    AcquisitionError,
    CandleAcquisitionResult,
    InstrumentAcquisitionResult,
    InstrumentSnapshot,
    UnavailableSegment,
)
from ohlryn.application.root import OHLRYN_ROOT_ENV
from ohlryn.cli import main


def _snapshot(pair: str = "BTC/USDT") -> InstrumentSnapshot:
    return InstrumentSnapshot(
        source="binance",
        market="spot",
        symbol="BTCUSDT",
        pair=pair,
        observed_at=datetime(2026, 8, 13, 12, tzinfo=UTC),
        price_increment="0.01000000",
        quantity_increment="0.00001000",
    )


def _instrument(pair: str = "BTC/USDT", **overrides) -> InstrumentAcquisitionResult:
    defaults = {
        "pair": pair,
        "path": Path(f"data/binance/{pair.replace('/', '_')}-instrument.jsonl"),
        "snapshot": _snapshot(pair),
        "written": True,
    }
    return InstrumentAcquisitionResult(**{**defaults, **overrides})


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
def instruments(monkeypatch):
    """Record what the command asked the instrument downloader for."""

    recorded: list[dict] = []
    outcomes: list[InstrumentAcquisitionResult] = []

    def download(pairs, **kwargs):
        recorded.append({"pairs": list(pairs), **kwargs})
        return tuple(outcomes) if outcomes else tuple(_instrument(pair) for pair in pairs)

    for name in ("binance", "bybit"):
        monkeypatch.setattr(f"ohlryn.acquisition.download_{name}_instruments", download)
    return recorded, outcomes


@pytest.fixture
def calls(monkeypatch, instruments):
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


def test_download_defaults_to_the_machine_root_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, calls, instruments
) -> None:
    recorded, _ = calls
    recorded_instruments, _ = instruments
    root = tmp_path / "ohlryn"
    monkeypatch.setenv(OHLRYN_ROOT_ENV, str(root))

    assert (
        main(["download", "--pair", "BTC/USDT", "--timeframe", "1d", "--start", "2025-03-01"]) == 0
    )

    assert recorded[0]["data_dir"] == root / "data"
    assert recorded_instruments[0]["data_dir"] == root / "data"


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


def test_a_leading_shortfall_is_warned_without_failing_the_download(calls, capsys) -> None:
    _, outcomes = calls
    outcomes[0] = _result(
        leading_shortfall=(
            datetime(2025, 3, 1, tzinfo=UTC),
            datetime(2025, 3, 7, tzinfo=UTC),
        )
    )

    code = main(["download", "--pair", "BTC/USDT", "--timeframe", "1d", "--start", "2025-03-01"])

    assert code == 0
    assert (
        "leading shortfall: 2025-03-01T00:00:00+00:00 .. 2025-03-07T00:00:00+00:00"
        in capsys.readouterr().err
    )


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


def test_a_refused_pair_is_skipped_rather_than_ending_the_run(monkeypatch, capsys) -> None:
    # A universe lists pairs delisted since; the source refuses them, and every
    # pair after one of them has still to be read.
    asked: list[str] = []

    def download(pair, timeframe, **kwargs):
        asked.append(pair)
        if pair == "GONE/USDT:USDT":
            raise AcquisitionError("HTTP 400 for https://fapi.binance.com/fapi/v1/klines")
        return _result()

    monkeypatch.setattr("ohlryn.acquisition.download_binance_candles", download)

    code = main(
        [
            "download",
            "--pair",
            "BTC/USDT:USDT",
            "GONE/USDT:USDT",
            "ETH/USDT:USDT",
            "--timeframe",
            "1d",
            "--start",
            "2025-03-01",
            "--no-instrument-metadata",
        ]
    )

    captured = capsys.readouterr()
    assert asked == ["BTC/USDT:USDT", "GONE/USDT:USDT", "ETH/USDT:USDT"]
    assert code == 1
    assert captured.out.count("3 candles") == 2
    assert "download error: GONE/USDT:USDT 1d: HTTP 400" in captured.err
    assert "not acquired: 1 of 3" in captured.err


@pytest.fixture
def venue_calls(monkeypatch, instruments):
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


# --------------------------------------------------------------------------
# The instrument metadata acquired alongside the candles
# --------------------------------------------------------------------------


def test_each_pair_is_asked_about_once_however_many_timeframes_it_has(calls, instruments) -> None:
    # An increment belongs to the instrument, not to a timeframe. Asking per
    # timeframe would repeat an identical request, and on USDⓈ-M each repeat is
    # a megabyte.
    recorded, _ = instruments

    main(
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
            "--data",
            "candles",
        ]
    )

    assert len(recorded) == 1
    assert recorded[0]["pairs"] == ["BTC/USDT", "ETH/USDT"]
    assert recorded[0]["data_dir"] == Path("candles")
    assert recorded[0]["venue"] == "binance"


def test_a_recorded_snapshot_and_an_unchanged_one_are_told_apart(
    calls, instruments, capsys
) -> None:
    _, outcomes = instruments
    outcomes.append(_instrument("BTC/USDT", written=False))

    code = main(["download", "--pair", "BTC/USDT", "--timeframe", "1d", "--start", "2025-03-01"])

    assert code == 0
    assert "BTC/USDT instrument: unchanged ->" in capsys.readouterr().out


def test_metadata_that_could_not_be_read_does_not_hide_behind_the_candles(
    calls, instruments, capsys
) -> None:
    _, outcomes = instruments
    outcomes.append(
        _instrument(
            "BTC/USDT",
            snapshot=None,
            written=False,
            unavailable_reason="Binance spot exchange information does not list BTCUSDT",
        )
    )

    code = main(["download", "--pair", "BTC/USDT", "--timeframe", "1d", "--start", "2025-03-01"])

    captured = capsys.readouterr()
    # The candles are still written and still reported; only the exit code and
    # the error stream say the run is not complete.
    assert "3 candles" in captured.out
    assert "instrument unavailable: BTC/USDT: Binance spot exchange information" in captured.err
    assert code == 1


def test_the_metadata_pass_can_be_declined(calls, instruments, capsys) -> None:
    recorded, _ = instruments

    code = main(
        [
            "download",
            "--pair",
            "BTC/USDT",
            "--timeframe",
            "1d",
            "--start",
            "2025-03-01",
            "--no-instrument-metadata",
        ]
    )

    assert code == 0
    assert recorded == []
    assert "instrument" not in capsys.readouterr().out


def test_a_run_wide_metadata_failure_is_one_sentence_rather_than_a_traceback(
    calls, monkeypatch, capsys
) -> None:
    def refuse(pairs, **kwargs):
        raise AcquisitionError("acquiring market data needs the optional download dependency")

    monkeypatch.setattr("ohlryn.acquisition.download_binance_instruments", refuse)

    code = main(["download", "--pair", "BTC/USDT", "--timeframe", "1d", "--start", "2025-03-01"])

    captured = capsys.readouterr()
    assert code == 1
    assert "3 candles" in captured.out
    assert "instrument metadata error: acquiring market data needs" in captured.err


def test_a_source_whose_instrument_information_is_not_read_yet_says_so(venue_calls, capsys) -> None:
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
        ]
    )

    # Not collecting it is not an incomplete acquisition; saying nothing at all
    # would be the part that misleads.
    assert code == 0
    assert "no instrument metadata is collected for okx" in capsys.readouterr().err

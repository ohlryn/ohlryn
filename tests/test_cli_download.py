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
from ohlryn.acquisition.binance import unclassified_binance_pairs
from ohlryn.application.root import OHLRYN_ROOT_ENV
from ohlryn.cli import main
from ohlryn.instrument_classification import UniverseMetadataRecord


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
def universe(monkeypatch):
    """Record each universe-metadata job; the stand-in classifies nothing new.

    Every selector pair counts as classified, so planning asks no venue.
    """

    recorded: list[dict] = []

    def download(**kwargs):
        recorded.append(kwargs)
        return UniverseMetadataRecord(None, 0)

    monkeypatch.setattr("ohlryn.acquisition.download_binance_universe_metadata", download)
    monkeypatch.setattr(
        "ohlryn.acquisition.binance.unclassified_binance_pairs", lambda pairs, **kwargs: ()
    )
    return recorded


@pytest.fixture
def calls(monkeypatch, instruments, universe):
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
    assert sorted((call["pair"], call["timeframe"]) for call in recorded) == [
        ("BTC/USDT", "1d"),
        ("BTC/USDT", "1h"),
        ("ETH/USDT", "1d"),
        ("ETH/USDT", "1h"),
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
            "--jobs",
            "1",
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
def venue_calls(monkeypatch, instruments, universe):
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
        raise AcquisitionError("acquiring market data needs httpx; repair or reinstall Ohlryn")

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


def test_download_config_reads_spot_perp_and_their_required_timeframes(tmp_path, calls):
    import json

    document = {
        "data": {"exchange": "binance", "start": "2025-03-01", "end": "2025-04-01"},
        "cost_model": {"funding": False},
        "strategies": [
            {"id": "spot", "instruments": ["BTC/USDT"], "timeframe": "1d"},
            {
                "id": "perp",
                "instruments": ["ETH/USDT:USDT"],
                "timeframe": "1h",
                "informative_timeframes": ["4h"],
            },
        ],
    }
    path = tmp_path / "config.json"
    path.write_text(json.dumps(document))
    recorded, _ = calls
    assert main(["download", "--config", str(path), "--data", str(tmp_path / "data")]) == 0
    assert sorted((c["pair"], c["timeframe"]) for c in recorded) == [
        ("BTC/USDT", "1d"),
        ("ETH/USDT:USDT", "1h"),
        ("ETH/USDT:USDT", "4h"),
    ]
    assert all(call["start"] == datetime(2025, 3, 1, tzinfo=UTC) for call in recorded)
    assert all(call["end"] == datetime(2025, 4, 1, tzinfo=UTC) for call in recorded)


def test_download_config_reads_the_candles_session_candles_are_built_from(tmp_path, calls):
    import json

    document = {
        "data": {"exchange": "binance", "start": "2025-03-01", "end": "2025-04-01"},
        "cost_model": {"funding": False},
        "strategies": [
            {
                "id": "session",
                "instruments": ["ETH/USDT:USDT"],
                "timeframe": "1d",
                "informative_timeframes": ["4h"],
                "calendar": "nyse_rth",
                "session_bars_from": "30m",
            },
        ],
    }
    path = tmp_path / "config.json"
    path.write_text(json.dumps(document))
    recorded, _ = calls
    assert main(["download", "--config", str(path), "--data", str(tmp_path / "data")]) == 0
    assert sorted((c["pair"], c["timeframe"]) for c in recorded) == [
        ("ETH/USDT:USDT", "1d"),
        ("ETH/USDT:USDT", "30m"),
        ("ETH/USDT:USDT", "4h"),
    ]


def test_config_funding_download_uses_actual_settlements_once_per_perpetual(
    tmp_path, calls, monkeypatch
):
    import json
    from types import SimpleNamespace

    path = tmp_path / "funded.json"
    path.write_text(
        json.dumps(
            {
                "data": {"exchange": "binance", "start": "2025-03-01"},
                "cost_model": {"funding": True},
                "strategies": [
                    {
                        "id": "perp",
                        "instruments": ["ETH/USDT:USDT"],
                        "timeframe": "1h",
                        "informative_timeframes": ["1d"],
                    }
                ],
            }
        )
    )
    funding = []

    def download(pair, **kwargs):
        funding.append((pair, kwargs))
        return SimpleNamespace(
            row_count=2,
            written=True,
            path=Path("funding.feather"),
            complete=True,
            remaining_gaps=(),
            unavailable_segments=(),
            leading_shortfall=None,
        )

    monkeypatch.setattr("ohlryn.acquisition.download_binance_funding_rate", download)
    assert main(["download", "--config", str(path)]) == 0
    assert [pair for pair, _ in funding] == ["ETH/USDT:USDT"]
    assert funding[0][1]["start"] == datetime(2025, 3, 1, tzinfo=UTC)


def test_all_downloads_historical_perpetuals_and_can_choose_spot(calls, monkeypatch):
    seen = []

    def symbols(**kwargs):
        seen.append(kwargs)
        return (
            ("OLD/USDT:USDT", "NEW/USDT:USDT")
            if kwargs["market_type"] == "perpetual"
            else ("BTC/USDC",)
        )

    monkeypatch.setattr("ohlryn.acquisition.binance._universe.historical_binance_pairs", symbols)
    assert main(["download", "--all", "--timeframe", "1d", "--start", "2025-03-01"]) == 0
    assert [call["pair"] for call in calls[0]] == ["OLD/USDT:USDT", "NEW/USDT:USDT"]
    calls[0].clear()
    assert (
        main(["download", "--all", "--market-type", "spot", "--quote", "USDC", "--timeframe", "1h"])
        == 0
    )
    assert calls[0][0]["pair"] == "BTC/USDC"
    assert seen[-1]["quote"] == "USDC"


def test_config_cli_overrides_source_pairs_timeframe_dates_and_root(tmp_path, calls, monkeypatch):
    import json

    recorded, _ = calls
    monkeypatch.setattr(
        "ohlryn.acquisition.download_bybit_candles",
        lambda pair, timeframe, **kw: (
            recorded.append({"pair": pair, "timeframe": timeframe, **kw}) or _result()
        ),
    )
    path = tmp_path / "override.json"
    path.write_text(
        json.dumps(
            {
                "data": {"exchange": "binance", "start": "2020-01-01"},
                "strategies": [{"id": "s", "instruments": ["BTC/USDT"], "timeframe": "1d"}],
            }
        )
    )
    assert (
        main(
            [
                "download",
                "-c",
                str(path),
                "--pair",
                "ETH/USDT:USDT",
                "--timeframe",
                "4h",
                "--source",
                "bybit",
                "--venue",
                "custom",
                "--start",
                "2025-03-01",
                "--end",
                "2025-04-01",
                "--data",
                str(tmp_path / "cache"),
            ]
        )
        == 0
    )
    assert recorded == [
        {
            "pair": "ETH/USDT:USDT",
            "timeframe": "4h",
            "data_dir": tmp_path / "cache",
            "venue": "custom",
            "start": datetime(2025, 3, 1, tzinfo=UTC),
            "end": datetime(2025, 4, 1, tzinfo=UTC),
            "policy": recorded[0]["policy"],
        }
    ]


def test_selector_download_bootstraps_without_local_candles(tmp_path, calls, monkeypatch):
    import json

    from test_historical_universe import SELECTOR

    seen = []

    def symbols(**kw):
        seen.append(kw)
        return ("OLD/USDT:USDT", "NEW/USDT:USDT")

    monkeypatch.setattr("ohlryn.acquisition.binance._universe.historical_binance_pairs", symbols)
    path = tmp_path / "dynamic.json"
    path.write_text(
        json.dumps(
            {
                "data": {"exchange": "binance"},
                "strategies": [
                    {"id": "s", "timeframe": "1d", "live": {"instrument_universe": SELECTOR}}
                ],
            }
        )
    )
    assert main(["download", "--config", str(path), "--data", str(tmp_path / "fresh")]) == 0
    assert len(seen) == 1 and len(calls[0]) == 2
    assert calls[0][0]["start"] == datetime(2017, 1, 1, tzinfo=UTC)


def test_all_with_config_expands_fixed_list_and_deduplicates_downloads(
    tmp_path, calls, monkeypatch
):
    import json

    monkeypatch.setattr(
        "ohlryn.acquisition.binance._universe.historical_binance_pairs",
        lambda **kw: ("BTC/USDT:USDT", "OLD/USDT:USDT"),
    )
    path = tmp_path / "all.json"
    strategy = {"id": "s", "instruments": ["BTC/USDT:USDT"], "timeframe": "1d"}
    path.write_text(
        json.dumps(
            {"data": {"exchange": "binance"}, "strategies": [strategy, {**strategy, "id": "s2"}]}
        )
    )
    assert main(["download", "--all", "--config", str(path)]) == 0
    assert [c["pair"] for c in calls[0]] == ["BTC/USDT:USDT", "OLD/USDT:USDT"]


def test_invalid_config_batches_fail_before_any_download(tmp_path, calls, capsys):
    import json

    path = tmp_path / "bad.json"
    path.write_text(
        json.dumps(
            {
                "data": {"exchange": "binance", "start": "2026-01-01", "end": "2025-01-01"},
                "strategies": [{"id": "s", "instruments": ["BTC/USDT"], "timeframe": "1d"}],
            }
        )
    )
    assert main(["download", "--config", str(path)]) == 2
    assert not calls[0]
    assert "end must be after start" in capsys.readouterr().err


def test_config_unsupported_source_timeframe_fails_before_first_candle(tmp_path, calls):
    import json

    path = tmp_path / "bad-frame.json"
    path.write_text(
        json.dumps(
            {
                "data": {"exchange": "binance"},
                "strategies": [
                    {
                        "id": "s",
                        "instruments": ["BTC/USDT"],
                        "timeframe": "1d",
                        "informative_timeframes": ["17m"],
                    }
                ],
            }
        )
    )
    assert main(["download", "--config", str(path)]) == 2
    assert not calls[0]


def test_funding_failure_preserves_downloaded_candles_and_reports_partial(
    tmp_path, calls, monkeypatch
):
    def unavailable(*args, **kwargs):
        raise AcquisitionError("funding source refused")

    monkeypatch.setattr("ohlryn.acquisition.download_binance_funding_rate", unavailable)
    assert (
        main(
            [
                "download",
                "--pair",
                "BTC/USDT:USDT",
                "--timeframe",
                "1d",
                "--start",
                "2025-03-01",
                "--funding",
            ]
        )
        == 1
    )
    assert len(calls[0]) == 1


# --------------------------------------------------------------------------
# The product classifications a selector-only strategy resolves offline
# --------------------------------------------------------------------------


def _listing(*pairs: tuple[str, str], server_time: int = 1) -> dict:
    rows = [
        {
            "symbol": f"{base}USDT",
            "baseAsset": base,
            "quoteAsset": "USDT",
            "marginAsset": "USDT",
            "contractType": contract,
            "underlyingType": "EQUITY" if contract == "TRADIFI_PERPETUAL" else "COIN",
        }
        for base, contract in pairs
    ]
    return {"serverTime": server_time, "symbols": rows}


@pytest.fixture
def listings(monkeypatch, calls):
    """Serve exchangeInfo responses to the real recording path, counting requests."""

    from ohlryn.acquisition.binance import download_binance_universe_metadata

    served: list[dict] = []
    asked: list[str] = []

    def exchange_info(client, *, market, symbol, policy):
        asked.append(market.value)
        if isinstance(served[0], Exception):
            raise served[0]
        return served[0] if len(served) == 1 else served.pop(0)

    class Client:
        def close(self) -> None:
            pass

    monkeypatch.setattr(
        "ohlryn.acquisition.download_binance_universe_metadata", download_binance_universe_metadata
    )
    monkeypatch.setattr(
        "ohlryn.acquisition.binance.unclassified_binance_pairs", unclassified_binance_pairs
    )
    monkeypatch.setattr("ohlryn.acquisition.binance._exchange_info", exchange_info)
    monkeypatch.setattr("ohlryn.acquisition.binance.open_client", lambda policy: Client())
    return served, asked


def _perpetual_download(root: Path, *extra: str) -> int:
    return main(
        [
            "download",
            "--pair",
            "BTC/USDT:USDT",
            "--timeframe",
            "1d",
            "--start",
            "2025-03-01",
            "--data",
            str(root),
            "--no-instrument-metadata",
            *extra,
        ]
    )


def _stored(root: Path) -> list[Path]:
    return sorted((root / "binance/futures/universe-metadata").glob("*.json"))


def test_a_perpetual_download_preserves_classifications_it_did_not_have(
    listings, tmp_path, capsys
) -> None:
    served, asked = listings
    served.append(_listing(("BTC", "PERPETUAL"), ("AAPL", "TRADIFI_PERPETUAL")))

    assert _perpetual_download(tmp_path) == 0

    assert asked == ["usd-m-futures"]
    assert len(_stored(tmp_path)) == 1
    assert "universe metadata: 2 new classifications ->" in capsys.readouterr().out


def test_a_response_that_classifies_nothing_new_is_not_stored_again(
    listings, tmp_path, capsys
) -> None:
    # Consecutive responses differ in serverTime alone; storing each would grow
    # the history and move every selector receipt that lists the snapshots.
    served, _ = listings
    served.append(_listing(("BTC", "PERPETUAL"), server_time=1))
    assert _perpetual_download(tmp_path) == 0
    first = _stored(tmp_path)
    capsys.readouterr()

    served[:] = [_listing(("BTC", "PERPETUAL"), server_time=2)]
    assert _perpetual_download(tmp_path) == 0

    assert _stored(tmp_path) == first
    assert "universe metadata: unchanged" in capsys.readouterr().out


def test_a_newly_listed_perpetual_adds_one_observation(listings, tmp_path, capsys) -> None:
    served, _ = listings
    served.append(_listing(("BTC", "PERPETUAL")))
    assert _perpetual_download(tmp_path) == 0
    capsys.readouterr()

    served[:] = [_listing(("BTC", "PERPETUAL"), ("NEW", "PERPETUAL"), server_time=2)]
    assert _perpetual_download(tmp_path) == 0

    assert len(_stored(tmp_path)) == 2
    assert "universe metadata: 1 new classifications ->" in capsys.readouterr().out


def test_a_conflicting_classification_is_refused_rather_than_stored(
    listings, tmp_path, capsys
) -> None:
    served, _ = listings
    served.append(_listing(("BTC", "PERPETUAL")))
    assert _perpetual_download(tmp_path) == 0
    first = _stored(tmp_path)
    capsys.readouterr()

    served[:] = [_listing(("BTC", "TRADIFI_PERPETUAL"), server_time=2)]
    code = _perpetual_download(tmp_path)

    captured = capsys.readouterr()
    assert code == 1
    assert "3 candles" in captured.out
    assert "universe metadata error: conflicting universe classification for BTC" in captured.err
    assert _stored(tmp_path) == first


def test_an_unanswered_listing_keeps_the_candles_and_reports_partial(
    listings, tmp_path, capsys
) -> None:
    served, _ = listings
    served.append(AcquisitionError("exchangeInfo refused"))

    code = _perpetual_download(tmp_path)

    captured = capsys.readouterr()
    assert code == 1
    assert "3 candles" in captured.out
    assert "universe metadata error: exchangeInfo refused" in captured.err
    assert _stored(tmp_path) == []


def test_the_universe_pass_can_be_declined(listings, tmp_path, capsys) -> None:
    served, asked = listings
    served.append(_listing(("BTC", "PERPETUAL")))

    assert _perpetual_download(tmp_path, "--no-universe-metadata") == 0

    assert asked == []
    assert _stored(tmp_path) == []
    assert "universe" not in capsys.readouterr().out


def test_a_spot_or_non_binance_download_records_no_universe(calls, universe, venue_calls) -> None:
    assert (
        main(["download", "--pair", "BTC/USDT", "--timeframe", "1d", "--start", "2025-03-01"]) == 0
    )
    for source in ("bybit", "okx"):
        main(
            [
                "download",
                "--source",
                source,
                "--pair",
                "BTC/USDT:USDT",
                "--timeframe",
                "1d",
                "--start",
                "2025-03-01",
                "--no-instrument-metadata",
            ]
        )
    assert universe == []


def test_config_and_all_record_one_universe_per_destination(
    tmp_path, calls, universe, monkeypatch
) -> None:
    import json

    monkeypatch.setattr(
        "ohlryn.acquisition.binance._universe.historical_binance_pairs",
        lambda **kwargs: ("OLD/USDT:USDT", "NEW/USDT:USDT"),
    )
    assert main(["download", "--all", "--timeframe", "1d", "--start", "2025-03-01"]) == 0
    assert len(universe) == 1
    universe.clear()

    document = {
        "data": {"exchange": "binance", "start": "2025-03-01", "end": "2025-04-01"},
        "cost_model": {"funding": False},
        "strategies": [
            {"id": "a", "instruments": ["BTC/USDT:USDT"], "timeframe": "1d"},
            {"id": "b", "instruments": ["ETH/USDT:USDT"], "timeframe": "1h"},
        ],
    }
    path = tmp_path / "config.json"
    path.write_text(json.dumps(document))
    assert main(["download", "--config", str(path), "--data", str(tmp_path / "data")]) == 0
    assert [(call["data_dir"], call["venue"]) for call in universe] == [
        (tmp_path / "data", "binance")
    ]


# --------------------------------------------------------------------------
# A selector's pairs that no classification evidence names
# --------------------------------------------------------------------------


def _selector_download(root: Path, monkeypatch, *extra: str, strategies=()) -> int:
    """Download a selector-only strategy whose history holds OLD, NEW and GONE."""

    import json

    from test_historical_universe import SELECTOR

    monkeypatch.setattr(
        "ohlryn.acquisition.binance._universe.historical_binance_pairs",
        lambda **kwargs: ("GONE/USDT:USDT", "NEW/USDT:USDT", "OLD/USDT:USDT"),
    )
    path = root / "dynamic.json"
    path.write_text(
        json.dumps(
            {
                "data": {"exchange": "binance", "start": "2025-03-01"},
                "cost_model": {"funding": False},
                "strategies": [
                    {"id": "s", "timeframe": "1d", "live": {"instrument_universe": SELECTOR}},
                    *strategies,
                ],
            }
        )
    )
    return main(
        [
            "download",
            "--config",
            str(path),
            "--data",
            str(root / "data"),
            "--no-instrument-metadata",
            *extra,
        ]
    )


def _preserve(root: Path, *bases: str) -> None:
    from ohlryn.instrument_classification import store_binance_universe_metadata

    listing = _listing(*((base, "PERPETUAL") for base in bases), server_time=0)
    store_binance_universe_metadata(listing, data_dir=root / "data")


def test_a_selector_pair_no_evidence_classifies_is_left_out_and_named(
    listings, calls, tmp_path, monkeypatch, capsys
) -> None:
    """DOTECO, LEND and MBL: delisted before any exchangeInfo was preserved.

    Their candles would stop the next selector-only backtest as unclassified.
    OLD is classified by a preserved observation, NEW by this run's response
    -- the one the universe pass then records -- and GONE by neither.
    """

    served, asked = listings
    _preserve(tmp_path, "OLD")
    served.append(_listing(("NEW", "PERPETUAL"), server_time=1))

    assert _selector_download(tmp_path, monkeypatch) == 0

    assert [call["pair"] for call in calls[0]] == ["NEW/USDT:USDT", "OLD/USDT:USDT"]
    # Planning and the universe pass share one response.
    assert asked == ["usd-m-futures"]
    out = capsys.readouterr().out
    assert "left out 1 unclassified selector pairs: GONE/USDT:USDT" in out
    assert "universe metadata: 1 new classifications ->" in out


def test_a_selector_whose_pairs_are_all_classified_leaves_nothing_out(
    listings, calls, tmp_path, monkeypatch, capsys
) -> None:
    served, _ = listings
    _preserve(tmp_path, "OLD", "NEW", "GONE")
    served.append(_listing(("NEW", "PERPETUAL"), server_time=1))

    assert _selector_download(tmp_path, monkeypatch) == 0

    assert len(calls[0]) == 3
    assert "left out" not in capsys.readouterr().out


def test_a_stated_list_pair_or_all_is_asked_for_classified_or_not(
    listings, calls, tmp_path, monkeypatch, capsys
) -> None:
    """Only a selector's own expansion is filtered; a stated request is kept."""

    served, _ = listings
    served.append(_listing(server_time=1))
    fixed = {"id": "f", "timeframe": "1d", "instruments": ["GONE/USDT:USDT"]}

    assert _selector_download(tmp_path, monkeypatch, strategies=[fixed]) == 0
    assert [call["pair"] for call in calls[0]] == ["GONE/USDT:USDT"]
    assert "left out 3 unclassified selector pairs" in capsys.readouterr().out

    for extra in (("--pair", "GONE/USDT:USDT"), ("--all",)):
        calls[0].clear()
        assert _selector_download(tmp_path, monkeypatch, *extra) == 0
        assert "GONE/USDT:USDT" in [call["pair"] for call in calls[0]]
        assert "left out" not in capsys.readouterr().out


def test_declining_the_universe_pass_classifies_by_preserved_evidence_alone(
    listings, calls, tmp_path, monkeypatch, capsys
) -> None:
    """This run's response is not recorded, so it cannot classify what it writes."""

    served, asked = listings
    _preserve(tmp_path, "OLD")
    served.append(_listing(("NEW", "PERPETUAL"), server_time=1))

    assert _selector_download(tmp_path, monkeypatch, "--no-universe-metadata") == 0

    assert [call["pair"] for call in calls[0]] == ["OLD/USDT:USDT"]
    assert asked == []
    assert (
        "left out 2 unclassified selector pairs: GONE/USDT:USDT, NEW/USDT:USDT"
        in capsys.readouterr().out
    )


def test_an_unanswered_listing_leaves_out_what_only_it_could_classify(
    listings, calls, tmp_path, monkeypatch, capsys
) -> None:
    served, _ = listings
    _preserve(tmp_path, "OLD")
    served.append(AcquisitionError("exchangeInfo refused"))

    assert _selector_download(tmp_path, monkeypatch) == 1

    assert [call["pair"] for call in calls[0]] == ["OLD/USDT:USDT"]
    captured = capsys.readouterr()
    assert "left out 2 unclassified selector pairs" in captured.out
    assert "universe metadata error: exchangeInfo refused" in captured.err


def test_a_selector_widened_to_spot_is_not_held_to_perpetual_evidence(
    listings, calls, tmp_path, monkeypatch, capsys
) -> None:
    served, asked = listings
    served.append(_listing(server_time=1))
    monkeypatch.setattr(
        "ohlryn.acquisition.binance._universe.historical_binance_pairs",
        lambda **kwargs: ("BTC/USDT", "ETH/USDT"),
    )
    path = tmp_path / "dynamic.json"
    import json

    from test_historical_universe import SELECTOR

    path.write_text(
        json.dumps(
            {
                "data": {"exchange": "binance", "start": "2025-03-01"},
                "strategies": [
                    {"id": "s", "timeframe": "1d", "live": {"instrument_universe": SELECTOR}}
                ],
            }
        )
    )

    assert (
        main(
            [
                "download",
                "--config",
                str(path),
                "--data",
                str(tmp_path / "data"),
                "--market-type",
                "spot",
                "--no-instrument-metadata",
            ]
        )
        == 0
    )

    assert [call["pair"] for call in calls[0]] == ["BTC/USDT", "ETH/USDT"]
    assert asked == []
    assert "left out" not in capsys.readouterr().out

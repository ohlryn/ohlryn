"""Candidate market-data preparation and cache identity."""

from __future__ import annotations

import json
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier, Event, Lock
from types import SimpleNamespace

import pandas as pd
import pytest

from ohlryn.acquisition.series import resolve_series_destination
from ohlryn.acquisition.store import resolve_candle_destination
from ohlryn.application.live.candidate_data import prepare_candidate_data
from ohlryn.backtest.engine.data import resolve_data_file


@pytest.mark.parametrize("funding_config", [True, {"enabled": True}])
def test_candidate_data_identity_changes_with_candles_or_funding(
    tmp_path: Path, monkeypatch, funding_config
) -> None:
    config = tmp_path / "bot.json"
    config.write_text(
        json.dumps(
            {
                "cost_model": {"funding": funding_config},
                "strategies": [
                    {
                        "id": "one",
                        "instruments": ["BTC/USDT:USDT"],
                        "timeframe": "15m",
                        "informative_timeframes": ["1h"],
                    }
                ],
            }
        )
    )
    monkeypatch.setattr(
        "ohlryn.application.live.candidate_data.load_backtest_spec_file",
        lambda _path: SimpleNamespace(data={"exchange": "binance", "market_type": "crypto"}),
    )
    data_dir = tmp_path / "data"
    value = {"close": 100.0, "funding": 0.001}
    first = datetime(2024, 1, 1, tzinfo=UTC)

    def candle(pair, timeframe, *, data_dir, venue, as_of, start, download=None):
        path = resolve_candle_destination(pair, timeframe, data_dir=data_dir, venue=venue)
        path.parent.mkdir(parents=True, exist_ok=True)
        frame = pd.DataFrame({"date": [pd.Timestamp(first)], "close": [value["close"]]})
        replacement = path.with_suffix(".new")
        frame.to_feather(replacement)
        replacement.replace(path)
        return SimpleNamespace(frame=frame, complete=True, written=True)

    def funding(pair, *, data_dir, venue, start, end, as_of, download=None):
        path = resolve_series_destination(
            pair, "8h", "funding_rate", data_dir=data_dir, venue=venue
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        replacement = path.with_suffix(".new")
        pd.DataFrame(
            {"date": [pd.Timestamp(first)], "funding_rate": [value["funding"]]}
        ).to_feather(replacement)
        replacement.replace(path)
        return SimpleNamespace(complete=True, written=True)

    monkeypatch.setattr("ohlryn.application.live.candidate_data.ensure_candle_coverage", candle)
    monkeypatch.setattr("ohlryn.application.live.candidate_data.ensure_funding_coverage", funding)

    as_of = datetime(2024, 1, 2, tzinfo=UTC)
    frozen = tmp_path / "frozen"
    original = prepare_candidate_data(config, data_dir=data_dir, snapshot_dir=frozen, as_of=as_of)
    assert (
        prepare_candidate_data(config, data_dir=data_dir, as_of=as_of)["data_digest"]
        == original["data_digest"]
    )
    assert len(original["files"]) == 3

    value["close"] = 101.0
    changed_candle = prepare_candidate_data(config, data_dir=data_dir, as_of=as_of)
    assert changed_candle["data_digest"] != original["data_digest"]
    frozen_candle = resolve_candle_destination(
        "BTC/USDT:USDT", "15m", data_dir=frozen, venue="binance"
    )
    assert pd.read_feather(frozen_candle)["close"].iloc[0] == 100.0

    value["funding"] = 0.002
    changed_funding = prepare_candidate_data(config, data_dir=data_dir, as_of=as_of)
    assert changed_funding["data_digest"] != changed_candle["data_digest"]

    def forbidden(*_args, **_kwargs):
        raise AssertionError("offline candidate preparation contacted an exchange")

    monkeypatch.setattr("ohlryn.application.live.candidate_data.ensure_candle_coverage", forbidden)
    monkeypatch.setattr("ohlryn.application.live.candidate_data.ensure_funding_coverage", forbidden)
    offline = prepare_candidate_data(config, data_dir=data_dir, as_of=as_of, acquire=False)
    assert offline["data_digest"] == changed_funding["data_digest"]


def test_stock_candidate_uses_the_existing_parquet_layout(tmp_path: Path, monkeypatch) -> None:
    config = tmp_path / "stock.json"
    config.write_text(
        json.dumps({"strategies": [{"id": "one", "instruments": ["AAPL"], "timeframe": "1d"}]})
    )
    monkeypatch.setattr(
        "ohlryn.application.live.candidate_data.load_backtest_spec_file",
        lambda _path: SimpleNamespace(data={"exchange": "us", "market_type": "stock"}),
    )
    data_dir = tmp_path / "data"
    path = resolve_data_file("AAPL", "1d", data_dir=data_dir, exchange="us", market_type="stock")
    path.parent.mkdir(parents=True)
    pd.DataFrame({"date": [pd.Timestamp("2024-01-01", tz="UTC")], "close": [100.0]}).to_parquet(
        path
    )

    result = prepare_candidate_data(config, data_dir=data_dir)

    assert list(result["files"]) == ["stocks/us/1d/AAPL.parquet"]


def test_private_progress_keeps_candidate_data_stdout_as_one_json_result(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from argparse import Namespace

    from ohlryn.cli import run_candidate_data_command

    config = tmp_path / "stock.json"
    config.write_text(
        json.dumps({"strategies": [{"id": "one", "instruments": ["AAPL"], "timeframe": "1d"}]})
    )
    monkeypatch.setattr(
        "ohlryn.application.live.candidate_data.load_backtest_spec_file",
        lambda _path: SimpleNamespace(data={"exchange": "us", "market_type": "stock"}),
    )
    data_dir = tmp_path / "data"
    path = resolve_data_file("AAPL", "1d", data_dir=data_dir, exchange="us", market_type="stock")
    path.parent.mkdir(parents=True)
    pd.DataFrame({"date": [pd.Timestamp("2024-01-01", tz="UTC")], "close": [100.0]}).to_parquet(
        path
    )
    monkeypatch.setenv("OHLRYN_PROGRESS", "jsonl")
    assert (
        run_candidate_data_command(
            Namespace(
                config=config,
                data=data_dir,
                snapshot=None,
                no_download=True,
                universe_membership=None,
            )
        )
        == 0
    )
    captured = capsys.readouterr()
    assert list(json.loads(captured.out)) == ["as_of", "data_digest", "files"]
    assert "ohlryn-progress:" in captured.err
    assert "data 1/1:" not in captured.err


_UNIVERSE = {
    "source": "exchange",
    "quote": "USDT",
    "contract": "perpetual",
    "status": "trading",
    "refresh_interval_seconds": 300,
}
_LIVE_PAIR = "BTC/USDT:USDT"
_GONE_PAIR = "AERGO/USDT:USDT"
_ENDED_PAIR = "1000BTTC/USDT:USDT"


def _skip_fixture(
    tmp_path: Path,
    monkeypatch,
    *,
    strategies: list[dict],
    unavailable: dict,
    answered: frozenset[str] = frozenset(),
    venue: str = "binance",
):
    """A candidate document plus fake acquisition answering per pair.

    ``unavailable`` maps a pair to the ``UnavailableSegment`` its acquisition
    reports; every other pair is acquired completely. ``answered`` names the
    pairs whose remaining gaps the source attested as empty answers.
    """

    config = tmp_path / "bot.json"
    config.write_text(
        json.dumps({"cost_model": {"funding": True}, "strategies": strategies}), encoding="utf-8"
    )
    monkeypatch.setattr(
        "ohlryn.application.live.candidate_data.load_backtest_spec_file",
        lambda _path: SimpleNamespace(data={"exchange": venue, "market_type": "crypto"}),
    )
    first = datetime(2024, 1, 1, tzinfo=UTC)
    calls: list[str] = []
    funded: list[str] = []

    def candle(pair, timeframe, *, data_dir, venue, as_of, start, download=None):
        calls.append(f"{pair} {timeframe}")
        path = resolve_candle_destination(pair, timeframe, data_dir=data_dir, venue=venue)
        path.parent.mkdir(parents=True, exist_ok=True)
        frame = pd.DataFrame({"date": [pd.Timestamp(first)], "close": [100.0]})
        segments, gaps = unavailable.get(pair, ((), ()))
        if not segments and not gaps:
            frame.to_feather(path)
        return SimpleNamespace(
            frame=frame if not segments else frame.iloc[0:0],
            complete=not segments and not gaps,
            written=True,
            unavailable_segments=segments,
            remaining_gaps=gaps,
            source_answered_gaps=pair in answered,
        )

    def funding(pair, *, data_dir, venue, start, end, as_of, download=None):
        funded.append(pair)
        path = resolve_series_destination(
            pair, "8h", "funding_rate", data_dir=data_dir, venue=venue
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame({"date": [pd.Timestamp(first)], "funding_rate": [0.001]}).to_feather(path)
        return SimpleNamespace(complete=True, written=True)

    monkeypatch.setattr("ohlryn.application.live.candidate_data.ensure_candle_coverage", candle)
    monkeypatch.setattr("ohlryn.application.live.candidate_data.ensure_funding_coverage", funding)
    return config, calls, funded


def _universe_strategy(*pairs: str, strategy_id: str = "demo-rank") -> dict:
    return {
        "id": strategy_id,
        "instruments": list(pairs),
        "timeframe": "1d",
        "live": {"instrument_universe": _UNIVERSE},
    }


def _unlisted(pair: str):
    from ohlryn.acquisition.result import UnavailableSegment

    segment = UnavailableSegment(f"Binance klines {pair}", "Invalid symbol (-1121)", unlisted=True)
    return ((segment,), ())


def _trading(monkeypatch, *pairs: str) -> list[list[str]]:
    asked: list[list[str]] = []

    def listing(_venue, requested):
        asked.append(list(requested))
        return frozenset(pair for pair in requested if pair in pairs)

    monkeypatch.setattr("ohlryn.application.live.candidate_data.trading_pairs", listing)
    return asked


def test_universe_strategy_skips_an_instrument_the_source_says_is_unlisted(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    config, calls, funded = _skip_fixture(
        tmp_path,
        monkeypatch,
        strategies=[_universe_strategy(_GONE_PAIR, _LIVE_PAIR)],
        unavailable={_GONE_PAIR: _unlisted(_GONE_PAIR)},
    )

    result = prepare_candidate_data(
        config, data_dir=tmp_path / "data", as_of=datetime(2024, 1, 2, tzinfo=UTC)
    )

    assert list(result["files"]) == [
        "binance/futures/BTC_USDT_USDT-1d-futures.feather",
        "binance/futures/BTC_USDT_USDT-8h-funding_rate.feather",
    ]
    assert funded == [_LIVE_PAIR]
    assert f"excluded {_GONE_PAIR}" in capsys.readouterr().err


def test_a_host_is_seeded_with_what_it_does_not_acquire_and_nothing_it_does(
    tmp_path: Path, monkeypatch
) -> None:
    # The candles and funding the host downloads itself; a signal input it
    # reads from a vendor's store it has no key for.
    config, _calls, _funded = _skip_fixture(
        tmp_path,
        monkeypatch,
        strategies=[_universe_strategy(_LIVE_PAIR)],
        unavailable={},
    )
    # The host's own download, so the candles are there to check.
    prepare_candidate_data(
        config, data_dir=tmp_path / "data", as_of=datetime(2024, 1, 2, tzinfo=UTC)
    )
    signal = tmp_path / "data" / "eodhd" / "us" / "1d" / "SPY.parquet"
    signal.parent.mkdir(parents=True)
    signal.write_bytes(b"bars")
    monkeypatch.setattr(
        "ohlryn.application.live.candidate_data._signal_files", lambda _doc, _dir: {signal}
    )

    from ohlryn.application.live.candidate_data import read_seedable

    snapshot = tmp_path / "snapshot"
    # As the build runs it: checking, never downloading.
    result = prepare_candidate_data(
        config,
        data_dir=tmp_path / "data",
        snapshot_dir=snapshot,
        acquire=False,
        as_of=datetime(2024, 1, 2, tzinfo=UTC),
    )

    assert "binance/futures/BTC_USDT_USDT-1d-futures.feather" in result["files"]
    assert read_seedable(snapshot) == ["eodhd/us/1d/SPY.parquet"]
    # The result keeps the shape an orchestrator of another version checks.
    assert list(result) == ["data_digest", "as_of", "files"]


def test_stored_open_interest_is_frozen_for_the_backtest_but_never_seeded_to_a_host(
    tmp_path: Path, monkeypatch
) -> None:
    config, _calls, _funded = _skip_fixture(
        tmp_path,
        monkeypatch,
        strategies=[_universe_strategy(_LIVE_PAIR)],
        unavailable={},
    )
    as_of = datetime(2024, 1, 2, tzinfo=UTC)
    prepare_candidate_data(config, data_dir=tmp_path / "data", as_of=as_of)
    series = "binance/futures/BTC_USDT_USDT-1d-oi.feather"
    (tmp_path / "data" / series).write_bytes(b"open interest")

    from ohlryn.application.live.candidate_data import read_seedable

    snapshot = tmp_path / "snapshot"
    result = prepare_candidate_data(
        config, data_dir=tmp_path / "data", snapshot_dir=snapshot, acquire=False, as_of=as_of
    )

    assert series in result["files"]
    assert (snapshot / series).read_bytes() == b"open interest"
    assert read_seedable(snapshot) == []


def test_a_skipped_instrument_is_dropped_from_every_timeframe(tmp_path: Path, monkeypatch) -> None:
    strategy = _universe_strategy(_GONE_PAIR, _LIVE_PAIR)
    strategy["informative_timeframes"] = ["4h"]
    config, calls, _funded = _skip_fixture(
        tmp_path,
        monkeypatch,
        strategies=[strategy],
        unavailable={_GONE_PAIR: _unlisted(_GONE_PAIR)},
    )

    result = prepare_candidate_data(
        config, data_dir=tmp_path / "data", as_of=datetime(2024, 1, 2, tzinfo=UTC)
    )

    assert all("AERGO" not in name for name in result["files"])
    # The first unlisted answer settles the instrument: nothing more is asked.
    assert [call for call in calls if call.startswith(_GONE_PAIR)] == [f"{_GONE_PAIR} 1d"]


def test_universe_strategy_skips_an_incomplete_instrument_the_venue_no_longer_trades(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    # 1000BTTC still serves its old candles, so nothing says "invalid symbol";
    # the unfillable span is a tail the venue no longer lists a market for.
    tail = ((datetime(2022, 4, 12, tzinfo=UTC), datetime(2024, 1, 1, tzinfo=UTC)),)
    config, _calls, funded = _skip_fixture(
        tmp_path,
        monkeypatch,
        strategies=[_universe_strategy(_ENDED_PAIR, _LIVE_PAIR)],
        unavailable={_ENDED_PAIR: ((), tail)},
    )
    asked = _trading(monkeypatch, _LIVE_PAIR)

    result = prepare_candidate_data(
        config, data_dir=tmp_path / "data", as_of=datetime(2024, 1, 2, tzinfo=UTC)
    )

    assert all("1000BTTC" not in name for name in result["files"])
    assert funded == [_LIVE_PAIR]
    assert asked == [sorted([_ENDED_PAIR, _LIVE_PAIR])]
    assert f"excluded {_ENDED_PAIR}" in capsys.readouterr().err


def test_an_incomplete_instrument_the_venue_still_trades_fails_the_candidate(
    tmp_path: Path, monkeypatch
) -> None:
    tail = ((datetime(2023, 1, 1, tzinfo=UTC), datetime(2024, 1, 1, tzinfo=UTC)),)
    config, _calls, _funded = _skip_fixture(
        tmp_path,
        monkeypatch,
        strategies=[_universe_strategy(_LIVE_PAIR, "ETH/USDT:USDT")],
        unavailable={"ETH/USDT:USDT": ((), tail)},
    )
    _trading(monkeypatch, _LIVE_PAIR, "ETH/USDT:USDT")

    with pytest.raises(ValueError, match="candidate candle data incomplete: ETH/USDT:USDT 1d"):
        prepare_candidate_data(
            config, data_dir=tmp_path / "data", as_of=datetime(2024, 1, 2, tzinfo=UTC)
        )


def test_a_fixed_strategy_never_skips_an_unlisted_instrument(tmp_path: Path, monkeypatch) -> None:
    fixed = {"id": "fixed", "instruments": [_GONE_PAIR], "timeframe": "1d"}
    config, _calls, _funded = _skip_fixture(
        tmp_path, monkeypatch, strategies=[fixed], unavailable={_GONE_PAIR: _unlisted(_GONE_PAIR)}
    )

    with pytest.raises(ValueError, match="candidate candle data incomplete: AERGO"):
        prepare_candidate_data(
            config, data_dir=tmp_path / "data", as_of=datetime(2024, 1, 2, tzinfo=UTC)
        )


def test_an_instrument_a_fixed_strategy_also_needs_is_not_skipped(
    tmp_path: Path, monkeypatch
) -> None:
    fixed = {"id": "fixed", "instruments": [_GONE_PAIR], "timeframe": "1d"}
    config, _calls, _funded = _skip_fixture(
        tmp_path,
        monkeypatch,
        strategies=[_universe_strategy(_GONE_PAIR, _LIVE_PAIR), fixed],
        unavailable={_GONE_PAIR: _unlisted(_GONE_PAIR)},
    )

    with pytest.raises(ValueError, match="candidate candle data incomplete: AERGO"):
        prepare_candidate_data(
            config, data_dir=tmp_path / "data", as_of=datetime(2024, 1, 2, tzinfo=UTC)
        )


def test_a_universe_strategy_with_nothing_left_after_skipping_fails(
    tmp_path: Path, monkeypatch
) -> None:
    config, _calls, _funded = _skip_fixture(
        tmp_path,
        monkeypatch,
        strategies=[_universe_strategy(_GONE_PAIR)],
        unavailable={_GONE_PAIR: _unlisted(_GONE_PAIR)},
    )

    with pytest.raises(ValueError, match="no instrument left"):
        prepare_candidate_data(
            config, data_dir=tmp_path / "data", as_of=datetime(2024, 1, 2, tzinfo=UTC)
        )


def test_a_delisted_binance_symbol_is_excluded_through_the_real_acquisition_path(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    import httpx
    from _binance_fixtures import FakeBinance

    config = tmp_path / "bot.json"
    config.write_text(
        json.dumps({"strategies": [_universe_strategy(_GONE_PAIR, _LIVE_PAIR)]}), encoding="utf-8"
    )
    monkeypatch.setattr(
        "ohlryn.application.live.candidate_data.load_backtest_spec_file",
        lambda _path: SimpleNamespace(data={"exchange": "binance", "market_type": "crypto"}),
    )
    fake = FakeBinance(
        archives={},
        checksums={},
        klines_first=datetime(2017, 1, 1, tzinfo=UTC),
        klines_last=datetime(2024, 1, 1, tzinfo=UTC),
    )

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("symbol") == "AERGOUSDT":
            return httpx.Response(400, json={"code": -1121, "msg": "Invalid symbol."})
        return fake.handle(request)

    monkeypatch.setattr(
        "ohlryn.acquisition.binance.open_client",
        lambda _policy: httpx.Client(transport=httpx.MockTransport(handle)),
    )

    result = prepare_candidate_data(
        config, data_dir=tmp_path / "data", as_of=datetime(2024, 1, 2, tzinfo=UTC)
    )

    assert list(result["files"]) == ["binance/futures/BTC_USDT_USDT-1d-futures.feather"]
    assert f"excluded {_GONE_PAIR}" in capsys.readouterr().err


_HOLE = ((datetime(2022, 9, 1, tzinfo=UTC), datetime(2022, 9, 26, tzinfo=UTC)),)


def test_universe_strategy_skips_an_instrument_with_a_hole_the_source_answered_empty(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    # ICP: Binance itself has no daily candles for these weeks and never will.
    config, _calls, funded = _skip_fixture(
        tmp_path,
        monkeypatch,
        strategies=[_universe_strategy(_ENDED_PAIR, _LIVE_PAIR)],
        unavailable={_ENDED_PAIR: ((), _HOLE)},
        answered=frozenset({_ENDED_PAIR}),
    )
    asked = _trading(monkeypatch, _LIVE_PAIR, _ENDED_PAIR)

    result = prepare_candidate_data(
        config, data_dir=tmp_path / "data", as_of=datetime(2024, 1, 2, tzinfo=UTC)
    )

    assert list(result["files"]) == [
        "binance/futures/BTC_USDT_USDT-1d-futures.feather",
        "binance/futures/BTC_USDT_USDT-8h-funding_rate.feather",
    ]
    assert funded == [_LIVE_PAIR]
    assert asked == []  # the hole itself is the evidence; no listing request
    err = capsys.readouterr().err
    assert f"WARNING excluded {_ENDED_PAIR}" in err
    assert "2022-09-01" in err and "cannot be completed" in err


def test_a_hole_nobody_asked_the_source_about_still_fails_the_candidate(
    tmp_path: Path, monkeypatch
) -> None:
    config, _calls, _funded = _skip_fixture(
        tmp_path,
        monkeypatch,
        strategies=[_universe_strategy(_ENDED_PAIR, _LIVE_PAIR)],
        unavailable={_ENDED_PAIR: ((), _HOLE)},  # not attested
    )
    _trading(monkeypatch, _LIVE_PAIR, _ENDED_PAIR)

    with pytest.raises(ValueError, match=f"candidate candle data incomplete: {_ENDED_PAIR} 1d"):
        prepare_candidate_data(
            config, data_dir=tmp_path / "data", as_of=datetime(2024, 1, 2, tzinfo=UTC)
        )


def test_an_attested_hole_with_a_failed_source_range_still_fails(
    tmp_path: Path, monkeypatch
) -> None:
    from ohlryn.acquisition.result import UnavailableSegment

    failed = UnavailableSegment("Binance archive", "HTTP 503")
    config, _calls, _funded = _skip_fixture(
        tmp_path,
        monkeypatch,
        strategies=[_universe_strategy(_ENDED_PAIR, _LIVE_PAIR)],
        unavailable={_ENDED_PAIR: ((failed,), _HOLE)},
        answered=frozenset({_ENDED_PAIR}),
    )
    _trading(monkeypatch, _LIVE_PAIR, _ENDED_PAIR)

    with pytest.raises(ValueError, match="candidate candle data incomplete"):
        prepare_candidate_data(
            config, data_dir=tmp_path / "data", as_of=datetime(2024, 1, 2, tzinfo=UTC)
        )


def test_a_fixed_strategy_never_skips_an_attested_hole(tmp_path: Path, monkeypatch) -> None:
    fixed = {"id": "fixed", "instruments": [_ENDED_PAIR], "timeframe": "1d"}
    config, _calls, _funded = _skip_fixture(
        tmp_path,
        monkeypatch,
        strategies=[_universe_strategy(_ENDED_PAIR, _LIVE_PAIR), fixed],
        unavailable={_ENDED_PAIR: ((), _HOLE)},
        answered=frozenset({_ENDED_PAIR}),
    )

    with pytest.raises(ValueError, match="candidate candle data incomplete"):
        prepare_candidate_data(
            config, data_dir=tmp_path / "data", as_of=datetime(2024, 1, 2, tzinfo=UTC)
        )


def test_a_universe_strategy_left_with_only_attested_holes_fails(
    tmp_path: Path, monkeypatch
) -> None:
    config, _calls, _funded = _skip_fixture(
        tmp_path,
        monkeypatch,
        strategies=[_universe_strategy(_ENDED_PAIR)],
        unavailable={_ENDED_PAIR: ((), _HOLE)},
        answered=frozenset({_ENDED_PAIR}),
    )

    with pytest.raises(ValueError, match="no instrument left"):
        prepare_candidate_data(
            config, data_dir=tmp_path / "data", as_of=datetime(2024, 1, 2, tzinfo=UTC)
        )


def test_a_hole_the_exchange_leaves_is_excluded_through_the_real_acquisition_path(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    import httpx
    from _binance_fixtures import FakeBinance

    config = tmp_path / "bot.json"
    config.write_text(
        json.dumps({"strategies": [_universe_strategy(_ENDED_PAIR, _LIVE_PAIR)]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "ohlryn.application.live.candidate_data.load_backtest_spec_file",
        lambda _path: SimpleNamespace(
            data={"exchange": "binance", "market_type": "crypto", "start": "2024-01-01"}
        ),
    )
    data_dir = tmp_path / "data"
    stored = resolve_candle_destination(_ENDED_PAIR, "1d", data_dir=data_dir, venue="binance")
    stored.parent.mkdir(parents=True)
    pd.DataFrame(
        {
            "date": pd.to_datetime(["2024-01-01", "2024-01-10"], utc=True),
            "open": 1.0,
            "high": 2.0,
            "low": 0.5,
            "close": 1.5,
            "volume": 1.0,
        }
    ).to_feather(stored)
    live = FakeBinance(
        archives={},
        checksums={},
        klines_first=datetime(2024, 1, 1, tzinfo=UTC),
        klines_last=datetime(2024, 1, 10, tzinfo=UTC),
    )
    gone = FakeBinance(archives={}, checksums={}, klines_first=None, klines_last=None)

    def handle(request: httpx.Request) -> httpx.Response:
        both = request.url.params.get("symbol") == "1000BTTCUSDT"
        return (gone if both else live).handle(request)

    monkeypatch.setattr(
        "ohlryn.acquisition.binance.open_client",
        lambda _policy: httpx.Client(transport=httpx.MockTransport(handle)),
    )

    result = prepare_candidate_data(
        config, data_dir=data_dir, as_of=datetime(2024, 1, 11, tzinfo=UTC)
    )

    assert list(result["files"]) == ["binance/futures/BTC_USDT_USDT-1d-futures.feather"]
    err = capsys.readouterr().err
    assert f"WARNING excluded {_ENDED_PAIR} 1d" in err
    assert "no candles for 2024-01-02..2024-01-09" in err


def _three_pair_config(tmp_path: Path, monkeypatch, *, venue: str = "bybit") -> Path:
    config = tmp_path / "bot.json"
    config.write_text(
        json.dumps(
            {
                "cost_model": {"funding": True},
                "strategies": [
                    {
                        "id": "one",
                        "instruments": ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"],
                        "timeframe": "15m",
                        "informative_timeframes": ["1h"],
                    }
                ],
            }
        )
    )
    monkeypatch.setattr(
        "ohlryn.application.live.candidate_data.load_backtest_spec_file",
        lambda _path: SimpleNamespace(data={"exchange": venue, "market_type": "crypto"}),
    )
    return config


def _write_feather(path: Path, frame: pd.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    replacement = path.with_suffix(".new")
    frame.to_feather(replacement)
    replacement.replace(path)


_HANG_GUARD_SECONDS = 30


@pytest.fixture
def series_pool(monkeypatch) -> SimpleNamespace:
    observed = SimpleNamespace(sizes=[], a_series_failed=Event(), closing=Event())

    def note_failure(future: Future) -> None:
        if not future.cancelled() and future.exception() is not None:
            observed.a_series_failed.set()

    class ObservedPool(ThreadPoolExecutor):
        def __init__(self, max_workers: int) -> None:
            observed.sizes.append(max_workers)
            super().__init__(max_workers=max_workers)

        def submit(self, *args, **kwargs) -> Future:
            future = super().submit(*args, **kwargs)
            future.add_done_callback(note_failure)
            return future

        def shutdown(self, *args, **kwargs) -> None:
            observed.closing.set()
            super().shutdown(*args, **kwargs)

    monkeypatch.setattr("ohlryn.application.live.candidate_data.ThreadPoolExecutor", ObservedPool)
    return observed


class _LaterInstrumentsFinishFirst:
    def __init__(self, pairs: list[str], timeframes: list[str]) -> None:
        self._following = dict(zip(pairs, pairs[1:], strict=False))
        self._finished = {(pair, tf): Event() for pair in pairs for tf in timeframes}

    def wait_turn(self, pair: str, timeframe: str) -> None:
        if pair in self._following:
            following = self._finished[self._following[pair], timeframe]
            assert following.wait(_HANG_GUARD_SECONDS)

    def finish(self, pair: str, timeframe: str) -> None:
        self._finished[pair, timeframe].set()


def _stores(
    started: dict[str, datetime],
    funding_starts: dict[str, datetime],
    *,
    before: Callable[[str, str], object] = lambda _pair, _timeframe: None,
    after: Callable[[str, str], object] = lambda _pair, _timeframe: None,
):
    def candle(pair, timeframe, *, data_dir, venue, as_of, start, download=None):
        before(pair, timeframe)
        first = started[f"{pair} {timeframe}"]
        frame = pd.DataFrame({"date": [pd.Timestamp(first)], "close": [float(len(pair))]})
        _write_feather(
            resolve_candle_destination(pair, timeframe, data_dir=data_dir, venue=venue), frame
        )
        after(pair, timeframe)
        return SimpleNamespace(frame=frame, complete=True, written=True)

    def funding(pair, *, data_dir, venue, start, end, as_of, download=None):
        funding_starts[pair] = start
        _write_feather(
            resolve_series_destination(pair, "8h", "funding_rate", data_dir=data_dir, venue=venue),
            pd.DataFrame({"date": [pd.Timestamp(start)], "funding_rate": [0.001]}),
        )
        return SimpleNamespace(complete=True, written=True)

    return candle, funding


def test_candidate_series_are_checked_concurrently(tmp_path: Path, monkeypatch) -> None:
    """시리즈 확인이 실제로 겹친다 — 순차라면 두 시리즈가 장벽에서 만나지 못한다."""

    import threading

    config = _three_pair_config(tmp_path, monkeypatch)
    meeting = threading.Barrier(2, timeout=5)

    def candle(pair, timeframe, *, data_dir, venue, as_of, start, download=None):
        meeting.wait()
        frame = pd.DataFrame({"date": [pd.Timestamp("2024-01-01", tz="UTC")], "close": [1.0]})
        _write_feather(
            resolve_candle_destination(pair, timeframe, data_dir=data_dir, venue=venue), frame
        )
        return SimpleNamespace(frame=frame, complete=True, written=True)

    _unused, funding = _stores({}, {})
    monkeypatch.setattr("ohlryn.application.live.candidate_data.ensure_candle_coverage", candle)
    monkeypatch.setattr("ohlryn.application.live.candidate_data.ensure_funding_coverage", funding)

    result = prepare_candidate_data(
        config, data_dir=tmp_path / "data", as_of=datetime(2024, 1, 2, tzinfo=UTC)
    )

    assert len(result["files"]) == 9


def test_concurrent_preparation_gives_the_sequential_identity(tmp_path: Path, monkeypatch) -> None:
    config = _three_pair_config(tmp_path, monkeypatch)
    started = {
        "BTC/USDT:USDT 15m": datetime(2020, 3, 1, tzinfo=UTC),
        "BTC/USDT:USDT 1h": datetime(2020, 1, 1, tzinfo=UTC),
        "ETH/USDT:USDT 15m": datetime(2021, 1, 1, tzinfo=UTC),
        "ETH/USDT:USDT 1h": datetime(2021, 6, 1, tzinfo=UTC),
        "SOL/USDT:USDT 15m": datetime(2022, 2, 1, tzinfo=UTC),
        "SOL/USDT:USDT 1h": datetime(2022, 1, 1, tzinfo=UTC),
    }
    reversed_finish = _LaterInstrumentsFinishFirst(
        ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"], ["15m", "1h"]
    )

    def prepared(concurrency: int, **order) -> tuple[dict[str, object], dict[str, datetime]]:
        funding_starts: dict[str, datetime] = {}
        candle, funding = _stores(started, funding_starts, **order)
        monkeypatch.setattr("ohlryn.application.live.candidate_data.ensure_candle_coverage", candle)
        monkeypatch.setattr(
            "ohlryn.application.live.candidate_data.ensure_funding_coverage", funding
        )
        monkeypatch.setattr(
            "ohlryn.application.live.candidate_data.SERIES_CONCURRENCY", concurrency
        )
        result = prepare_candidate_data(
            config,
            data_dir=tmp_path / f"data-{concurrency}",
            as_of=datetime(2024, 1, 2, tzinfo=UTC),
        )
        return result, funding_starts

    sequential, sequential_starts = prepared(1)
    concurrent, concurrent_starts = prepared(
        4, before=reversed_finish.wait_turn, after=reversed_finish.finish
    )

    assert concurrent["files"] == sequential["files"]
    assert concurrent["data_digest"] == sequential["data_digest"]
    assert (
        concurrent_starts
        == sequential_starts
        == {
            "BTC/USDT:USDT": datetime(2020, 1, 1, tzinfo=UTC),
            "ETH/USDT:USDT": datetime(2021, 1, 1, tzinfo=UTC),
            "SOL/USDT:USDT": datetime(2022, 1, 1, tzinfo=UTC),
        }
    )


def test_the_first_failing_series_in_order_is_the_one_reported(
    tmp_path: Path, monkeypatch, series_pool
) -> None:
    config = _three_pair_config(tmp_path, monkeypatch)

    def candle(pair, timeframe, *, data_dir, venue, as_of, start, download=None):
        if (pair, timeframe) == ("BTC/USDT:USDT", "15m"):
            assert series_pool.a_series_failed.wait(_HANG_GUARD_SECONDS)
            raise RuntimeError("first series failed")
        if (pair, timeframe) == ("ETH/USDT:USDT", "15m"):
            raise RuntimeError("a later instrument failed first")
        frame = pd.DataFrame({"date": [pd.Timestamp("2024-01-01", tz="UTC")], "close": [1.0]})
        return SimpleNamespace(frame=frame, complete=True, written=False)

    def funding(*_args, **_kwargs):
        raise AssertionError("funding is not asked for once a candle series failed")

    monkeypatch.setattr("ohlryn.application.live.candidate_data.ensure_candle_coverage", candle)
    monkeypatch.setattr("ohlryn.application.live.candidate_data.ensure_funding_coverage", funding)
    monkeypatch.setattr("ohlryn.application.live.candidate_data.SERIES_CONCURRENCY", 4)

    with pytest.raises(RuntimeError, match="first series failed"):
        prepare_candidate_data(
            config, data_dir=tmp_path / "data", as_of=datetime(2024, 1, 2, tzinfo=UTC)
        )


def test_progress_counts_only_rise_while_series_run_concurrently(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from ohlryn.application.live.candidate_progress import EVENT_PREFIX

    config = _three_pair_config(tmp_path, monkeypatch)
    started = {
        f"{pair} {timeframe}": datetime(2020, 1, 1, tzinfo=UTC)
        for pair in ("BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT")
        for timeframe in ("15m", "1h")
    }
    all_instruments = Barrier(3, timeout=_HANG_GUARD_SECONDS)
    candle, funding = _stores(started, {}, after=lambda _pair, _timeframe: all_instruments.wait())
    monkeypatch.setattr("ohlryn.application.live.candidate_data.ensure_candle_coverage", candle)
    monkeypatch.setattr("ohlryn.application.live.candidate_data.ensure_funding_coverage", funding)
    monkeypatch.setenv("OHLRYN_PROGRESS", "jsonl")

    prepare_candidate_data(
        config, data_dir=tmp_path / "data", as_of=datetime(2024, 1, 2, tzinfo=UTC)
    )

    events = [
        json.loads(line.removeprefix(EVENT_PREFIX))
        for line in capsys.readouterr().err.splitlines()
        if line.startswith(EVENT_PREFIX)
    ]
    finished = [event["current"] for event in events if event.get("status") == "updated"]
    assert finished == list(range(1, 10))
    checking = [event["current"] for event in events if event.get("status") == "checking"]
    assert all(0 <= value < 9 for value in checking)


def test_instruments_checked_together_ask_the_venue_listing_once(
    tmp_path: Path, monkeypatch
) -> None:
    other_ended = "OLDCOIN/USDT:USDT"
    tail = ((datetime(2022, 4, 12, tzinfo=UTC), datetime(2024, 1, 1, tzinfo=UTC)),)
    config, _calls, funded = _skip_fixture(
        tmp_path,
        monkeypatch,
        strategies=[_universe_strategy(_ENDED_PAIR, other_ended, _LIVE_PAIR)],
        unavailable={_ENDED_PAIR: ((), tail), other_ended: ((), tail)},
        venue="bybit",
    )
    asked: list[list[str]] = []
    another_instrument_arrived = Event()

    class QueueReportingLock:
        def __init__(self) -> None:
            self._lock = Lock()

        def __enter__(self) -> None:
            if not self._lock.acquire(blocking=False):
                another_instrument_arrived.set()
                self._lock.acquire()

        def __exit__(self, *_exception: object) -> None:
            self._lock.release()

    def listing_held_until_another_arrives(_venue, requested):
        asked.append(list(requested))
        if len(asked) > 1:
            another_instrument_arrived.set()
        assert another_instrument_arrived.wait(_HANG_GUARD_SECONDS)
        return frozenset({_LIVE_PAIR})

    monkeypatch.setattr("ohlryn.application.live.candidate_data.Lock", QueueReportingLock)
    monkeypatch.setattr(
        "ohlryn.application.live.candidate_data.trading_pairs", listing_held_until_another_arrives
    )

    result = prepare_candidate_data(
        config, data_dir=tmp_path / "data", as_of=datetime(2024, 1, 2, tzinfo=UTC)
    )

    assert len(asked) == 1
    assert funded == [_LIVE_PAIR]
    assert all("1000BTTC" not in name and "OLDCOIN" not in name for name in result["files"])


def test_a_binance_candidate_is_still_checked_one_instrument_at_a_time(
    tmp_path: Path, monkeypatch, series_pool
) -> None:
    config = _three_pair_config(tmp_path, monkeypatch, venue="binance")
    started = {
        f"{pair} {timeframe}": datetime(2024, 1, 1, tzinfo=UTC)
        for pair in ("BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT")
        for timeframe in ("15m", "1h")
    }
    candle, funding = _stores(started, {})
    monkeypatch.setattr("ohlryn.application.live.candidate_data.ensure_candle_coverage", candle)
    monkeypatch.setattr("ohlryn.application.live.candidate_data.ensure_funding_coverage", funding)

    prepare_candidate_data(
        config, data_dir=tmp_path / "data", as_of=datetime(2024, 1, 2, tzinfo=UTC)
    )

    assert set(series_pool.sizes) == {1}


def test_instruments_not_yet_started_when_one_fails_are_never_started(
    tmp_path: Path, monkeypatch, series_pool
) -> None:
    pairs = [f"{name}/USDT:USDT" for name in ("AAA", "BBB", "CCC", "DDD", "EEE", "FFF")]
    config = tmp_path / "bot.json"
    config.write_text(
        json.dumps({"strategies": [{"id": "one", "instruments": pairs, "timeframe": "15m"}]})
    )
    monkeypatch.setattr(
        "ohlryn.application.live.candidate_data.load_backtest_spec_file",
        lambda _path: SimpleNamespace(data={"exchange": "bybit", "market_type": "crypto"}),
    )
    asked: list[str] = []

    def candle(pair, timeframe, *, data_dir, venue, as_of, start, download=None):
        asked.append(pair)
        if pair == pairs[0]:
            raise RuntimeError("the first instrument failed")
        assert series_pool.closing.wait(_HANG_GUARD_SECONDS)
        frame = pd.DataFrame({"date": [pd.Timestamp("2024-01-01", tz="UTC")], "close": [1.0]})
        return SimpleNamespace(frame=frame, complete=True, written=False)

    monkeypatch.setattr("ohlryn.application.live.candidate_data.ensure_candle_coverage", candle)
    monkeypatch.setattr("ohlryn.application.live.candidate_data.SERIES_CONCURRENCY", 2)

    with pytest.raises(RuntimeError, match="the first instrument failed"):
        prepare_candidate_data(
            config, data_dir=tmp_path / "data", as_of=datetime(2024, 1, 2, tzinfo=UTC)
        )

    assert set(asked) <= set(pairs[:3])


def _binance_run(
    tmp_path: Path,
    monkeypatch,
    pairs: list[str],
    *,
    shared: bool,
    as_of: datetime = datetime(2024, 1, 11, tzinfo=UTC),
):
    """One candidate preparation against a fake Binance; returns (result, requests)."""

    import httpx
    from _binance_fixtures import FakeBinance

    tmp_path.mkdir(parents=True, exist_ok=True)
    config = tmp_path / "bot.json"
    config.write_text(
        json.dumps(
            {
                "strategies": [
                    {
                        "id": "demo-rank",
                        "instruments": pairs,
                        "timeframe": "1d",
                        "cost_model": {"funding": True},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "ohlryn.application.live.candidate_data.load_backtest_spec_file",
        lambda _path: SimpleNamespace(
            data={
                "exchange": "binance",
                "market_type": "crypto",
                "start": "2024-01-01",
            }
        ),
    )
    fake = FakeBinance(
        archives={},
        checksums={},
        klines_first=datetime(2024, 1, 1, tzinfo=UTC),
        klines_last=datetime(2024, 1, 10, tzinfo=UTC),
    )

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/fundingRate":
            assert fake.requests is not None
            fake.requests.append(request)
            return httpx.Response(200, json=[])
        return fake.handle(request)

    monkeypatch.setattr(
        "ohlryn.acquisition.binance.open_client",
        lambda _policy: httpx.Client(transport=httpx.MockTransport(handle)),
    )
    if not shared:
        # The injected downloader is what is under test; without it each series
        # takes the default path and opens its own client.
        import ohlryn.application.live.candidate_data as module
        from ohlryn.acquisition import coverage

        monkeypatch.setattr(
            module,
            "ensure_candle_coverage",
            lambda *a, download=None, **k: coverage.ensure_candle_coverage(*a, **k),
        )
        monkeypatch.setattr(
            module,
            "ensure_funding_coverage",
            lambda *a, download=None, **k: coverage.ensure_funding_coverage(*a, **k),
        )
    result = prepare_candidate_data(config, data_dir=tmp_path / "data", as_of=as_of)
    assert fake.requests is not None
    return result, fake.requests


def test_a_binance_candidate_reads_exchange_info_once_for_every_series(
    tmp_path: Path, monkeypatch
) -> None:
    pairs = [f"{name}/USDT:USDT" for name in ("AAA", "BBB", "CCC", "DDD")]

    shared, requests = _binance_run(tmp_path / "shared", monkeypatch, pairs, shared=True)
    unshared, baseline = _binance_run(tmp_path / "unshared", monkeypatch, pairs, shared=False)

    def exchange_info(seen):
        return [r for r in seen if r.url.path == "/fapi/v1/exchangeInfo"]

    # Four candle series and four funding series: one read instead of eight.
    assert len(exchange_info(requests)) == 1
    assert len(exchange_info(baseline)) == 2 * len(pairs)
    # The batch changes what is asked, never what is stored.
    assert shared["data_digest"] == unshared["data_digest"]
    assert sorted(shared["files"]) == sorted(unshared["files"])


def test_funding_is_asked_only_through_each_instruments_last_closed_candle(
    tmp_path: Path, monkeypatch
) -> None:
    """A backtest reads no funding past its last candle, so none is asked for."""

    config = tmp_path / "bot.json"
    config.write_text(
        json.dumps(
            {
                "cost_model": {"funding": True},
                "strategies": [
                    {
                        "id": "daily",
                        "instruments": ["LIVE/USDT:USDT", "ENDED/USDT:USDT"],
                        "timeframe": "1d",
                    },
                    {
                        "id": "intraday",
                        "instruments": ["FAST/USDT:USDT"],
                        "timeframe": "15m",
                        "informative_timeframes": ["1h"],
                    },
                ],
            }
        )
    )
    monkeypatch.setattr(
        "ohlryn.application.live.candidate_data.load_backtest_spec_file",
        lambda _path: SimpleNamespace(data={"exchange": "binance", "market_type": "crypto"}),
    )
    first = datetime(2024, 1, 1, tzinfo=UTC)
    last_open = {
        ("LIVE/USDT:USDT", "1d"): datetime(2024, 1, 10, tzinfo=UTC),
        ("ENDED/USDT:USDT", "1d"): datetime(2024, 1, 5, tzinfo=UTC),
        # The longest candle series decides: 11:30 beats 11:00.
        ("FAST/USDT:USDT", "15m"): datetime(2024, 1, 10, 11, 15, tzinfo=UTC),
        ("FAST/USDT:USDT", "1h"): datetime(2024, 1, 10, 10, tzinfo=UTC),
    }
    asked: dict[str, tuple[datetime, datetime]] = {}

    def candle(pair, timeframe, *, data_dir, venue, as_of, start, download=None):
        dates = pd.date_range(first, last_open[(pair, timeframe)], freq=timeframe_freq[timeframe])
        frame = pd.DataFrame({"date": dates, "close": 1.0})
        _write_feather(
            resolve_candle_destination(pair, timeframe, data_dir=data_dir, venue=venue), frame
        )
        return SimpleNamespace(frame=frame, complete=True, written=True)

    def funding(pair, *, data_dir, venue, start, end, as_of, download=None):
        asked[pair] = (start, end)
        _write_feather(
            resolve_series_destination(pair, "8h", "funding_rate", data_dir=data_dir, venue=venue),
            pd.DataFrame({"date": [pd.Timestamp(start)], "funding_rate": [0.001]}),
        )
        return SimpleNamespace(complete=True, written=True)

    timeframe_freq = {"1d": "1D", "15m": "15min", "1h": "1h"}
    monkeypatch.setattr("ohlryn.application.live.candidate_data.ensure_candle_coverage", candle)
    monkeypatch.setattr("ohlryn.application.live.candidate_data.ensure_funding_coverage", funding)

    prepare_candidate_data(
        config, data_dir=tmp_path / "data", as_of=datetime(2024, 1, 12, tzinfo=UTC)
    )

    assert asked == {
        "LIVE/USDT:USDT": (first, datetime(2024, 1, 11, tzinfo=UTC)),
        "ENDED/USDT:USDT": (first, datetime(2024, 1, 6, tzinfo=UTC)),
        "FAST/USDT:USDT": (first, datetime(2024, 1, 10, 11, 30, tzinfo=UTC)),
    }


def test_a_later_build_the_same_day_asks_the_exchange_for_no_funding(
    tmp_path: Path, monkeypatch
) -> None:
    """Evidence reaching the last closed candle stays good for the whole UTC day."""

    pairs = ["AAA/USDT:USDT", "BBB/USDT:USDT"]
    morning = datetime(2024, 1, 11, tzinfo=UTC)
    evening = datetime(2024, 1, 11, 18, tzinfo=UTC)

    _, first_requests = _binance_run(tmp_path, monkeypatch, pairs, shared=True, as_of=morning)
    result, later_requests = _binance_run(tmp_path, monkeypatch, pairs, shared=True, as_of=evening)

    def funding(seen):
        return [r for r in seen if "fundingRate" in r.url.path]

    assert len(funding(first_requests)) == len(pairs)
    assert funding(later_requests) == []
    assert len(result["files"]) == 2 * len(pairs)


# --------------------------------------------------------------------------
# A selector-only strategy: members come from local evidence or the capsule
# --------------------------------------------------------------------------


def _selector_only_config(tmp_path: Path) -> Path:
    config = tmp_path / "bot.json"
    config.write_text(
        json.dumps(
            {
                "account": {
                    "settlement_currency": "USDT",
                    "initial_cash": 1000,
                    "margin": {"policy": "cross", "short_enabled": False},
                },
                "cost_model": {"commission": 0.0006, "slippage": 0.0002, "funding": False},
                "execution_policy": {"event_order": "candle_event_order_v1"},
                "mark_policy": "position_worst",
                "liquidation_policy": 0.005,
                "data": {"exchange": "binance"},
                "strategies": [
                    {
                        "id": "selector",
                        "class_name": "Anything",
                        "timeframe": "1d",
                        "calendar": "always_open",
                        "live": {"instrument_universe": _UNIVERSE},
                    }
                ],
            }
        )
    )
    return config


def _history(data_dir: Path, *bases: str) -> None:
    from ohlryn.instrument_classification import store_binance_universe_metadata

    for base in bases:
        path = resolve_candle_destination(
            f"{base}/USDT:USDT", "1d", data_dir=data_dir, venue="binance"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(
            {
                "date": pd.date_range("2024-01-01", periods=2, freq="1D", tz="UTC"),
                **{name: [1.0, 1.0] for name in ("open", "high", "low", "close", "volume")},
            }
        ).to_feather(path)
    store_binance_universe_metadata(
        {
            "symbols": [
                {
                    "symbol": f"{base}USDT",
                    "baseAsset": base,
                    "quoteAsset": "USDT",
                    "marginAsset": "USDT",
                    "contractType": "PERPETUAL",
                    "underlyingType": "COIN",
                }
                for base in bases
            ]
        },
        data_dir=data_dir,
    )


def test_a_selector_only_candidate_snapshots_its_members_and_their_classifications(
    tmp_path: Path,
) -> None:
    from ohlryn.application.live.candidate_data import universe_membership
    from ohlryn.config import parse_jsonc

    config = _selector_only_config(tmp_path)
    data_dir = tmp_path / "data"
    _history(data_dir, "BTC", "ETH")
    frozen = tmp_path / "frozen"

    result = prepare_candidate_data(config, data_dir=data_dir, snapshot_dir=frozen, acquire=False)

    metadata = [name for name in result["files"] if "/universe-metadata/" in name]
    assert sorted(set(result["files"]) - set(metadata)) == [
        "binance/futures/BTC_USDT_USDT-1d-futures.feather",
        "binance/futures/ETH_USDT_USDT-1d-futures.feather",
    ]
    assert len(metadata) == 1
    assert all((frozen / name).is_file() for name in result["files"])
    # The snapshot alone resolves the same members a backtest of it will run.
    document = parse_jsonc(config.read_text())
    assert universe_membership(document, data_dir=frozen) == {
        "selector": ["BTC/USDT:USDT", "ETH/USDT:USDT"]
    }


def test_a_new_classification_observation_changes_the_candidate_identity(
    tmp_path: Path,
) -> None:
    from ohlryn.instrument_classification import store_binance_universe_metadata

    config = _selector_only_config(tmp_path)
    data_dir = tmp_path / "data"
    _history(data_dir, "BTC")
    before = prepare_candidate_data(config, data_dir=data_dir, acquire=False)["data_digest"]
    store_binance_universe_metadata(
        {
            "serverTime": 2,
            "symbols": [
                {
                    "symbol": "BTCUSDT",
                    "baseAsset": "BTC",
                    "quoteAsset": "USDT",
                    "marginAsset": "USDT",
                    "contractType": "PERPETUAL",
                }
            ],
        },
        data_dir=data_dir,
    )

    after = prepare_candidate_data(config, data_dir=data_dir, acquire=False)["data_digest"]

    assert before != after


def test_a_host_without_history_prepares_the_members_it_is_given(
    tmp_path: Path, monkeypatch
) -> None:
    # A fresh server has no candles and no classifications to resolve the
    # selector from; the capsule's membership is the whole answer.
    config = _selector_only_config(tmp_path)
    asked: list[str] = []

    def candle(pair, timeframe, *, data_dir, venue, as_of, start, download=None):
        asked.append(pair)
        if pair == _GONE_PAIR:
            segments, gaps = _unlisted(pair)
            return SimpleNamespace(
                frame=pd.DataFrame({"date": []}),
                complete=False,
                written=False,
                unavailable_segments=segments,
                remaining_gaps=gaps,
                source_answered_gaps=False,
            )
        path = resolve_candle_destination(pair, timeframe, data_dir=data_dir, venue=venue)
        path.parent.mkdir(parents=True, exist_ok=True)
        frame = pd.DataFrame({"date": [pd.Timestamp("2024-01-01", tz="UTC")], "close": [1.0]})
        frame.to_feather(path)
        return SimpleNamespace(frame=frame, complete=True, written=True)

    monkeypatch.setattr("ohlryn.application.live.candidate_data.ensure_candle_coverage", candle)

    result = prepare_candidate_data(
        config,
        data_dir=tmp_path / "server-data",
        as_of=datetime(2024, 1, 2, tzinfo=UTC),
        universe_membership={"selector": [_LIVE_PAIR, _GONE_PAIR]},
    )

    assert sorted(asked) == sorted([_LIVE_PAIR, _GONE_PAIR])
    # Every member is a historical snapshot member, so an unlisted one is
    # excluded rather than failing the candidate.
    assert list(result["files"]) == ["binance/futures/BTC_USDT_USDT-1d-futures.feather"]

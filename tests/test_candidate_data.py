"""Candidate market-data preparation and cache identity."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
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
                        "live": {"informative_timeframes": ["1h"]},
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

    def candle(pair, timeframe, *, data_dir, venue, as_of, start):
        path = resolve_candle_destination(pair, timeframe, data_dir=data_dir, venue=venue)
        path.parent.mkdir(parents=True, exist_ok=True)
        frame = pd.DataFrame({"date": [pd.Timestamp(first)], "close": [value["close"]]})
        replacement = path.with_suffix(".new")
        frame.to_feather(replacement)
        replacement.replace(path)
        return SimpleNamespace(frame=frame, complete=True, written=True)

    def funding(pair, *, data_dir, venue, start, end, as_of):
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
            Namespace(config=config, data=data_dir, snapshot=None, no_download=True)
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
        lambda _path: SimpleNamespace(data={"exchange": "binance", "market_type": "crypto"}),
    )
    first = datetime(2024, 1, 1, tzinfo=UTC)
    calls: list[str] = []
    funded: list[str] = []

    def candle(pair, timeframe, *, data_dir, venue, as_of, start):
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

    def funding(pair, *, data_dir, venue, start, end, as_of):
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


def _universe_strategy(*pairs: str, strategy_id: str = "sampletrend") -> dict:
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


def test_a_skipped_instrument_is_dropped_from_every_timeframe(tmp_path: Path, monkeypatch) -> None:
    strategy = _universe_strategy(_GONE_PAIR, _LIVE_PAIR)
    strategy["live"]["informative_timeframes"] = ["4h"]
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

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

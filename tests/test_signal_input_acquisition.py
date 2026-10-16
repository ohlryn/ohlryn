"""Signal inputs are acquired like a strategy's other declared data: keyed and fingerprinted."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

from ohlryn.acquisition.credentials import declared_sources
from ohlryn.application.live.deploy import declared_source_keys
from ohlryn.application.reference.producer import _history_fingerprint
from ohlryn.data.equity_store import source_file
from ohlryn.signal_inputs import SignalCandles

THROUGH = datetime(2026, 9, 24, 12, tzinfo=UTC)
FUNDS = {
    "kind": "candles",
    "exchange": "us",
    "source": "eodhd",
    "delivery": "closed",
    "timeframe": "1d",
    "calendar": "nyse_rth",
    "symbols": ["SPY"],
}


def test_a_signal_inputs_source_is_a_source_the_document_names() -> None:
    perpetual = {"id": "funds", "signal_inputs": [FUNDS]}

    assert declared_sources({"exchange": "binance"}, [perpetual]) == {"eodhd"}
    # Nothing else is read for it: no data.sources, no macro.
    assert declared_sources({"exchange": "binance"}, [{"id": "plain"}]) == set()


def test_the_doctor_counts_the_signal_inputs_of_a_loaded_spec(tmp_path: Path) -> None:
    """What ``ohlryn doctor`` hands over is the loaded payload, not the authored list."""

    from ohlryn.config import load_backtest_spec_file
    from tests.test_engine_assembly import _spec_document

    document = _spec_document()
    document["strategies"][0]["signal_inputs"] = [FUNDS]
    path = tmp_path / "config.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    spec = load_backtest_spec_file(path, data_dir=tmp_path)

    payloads = [dict(strategy.payload) for strategy in spec.strategies]
    assert declared_sources(document["data"], payloads) == {"eodhd"}


def test_a_bot_whose_signal_inputs_name_a_vendor_is_deployed_with_its_key(tmp_path: Path) -> None:
    document = tmp_path / "bot.json"
    document.write_text(
        json.dumps(
            {
                "data": {"exchange": "binance"},
                "strategies": [{"id": "funds", "signal_inputs": [FUNDS]}],
            }
        ),
        encoding="utf-8",
    )

    assert declared_source_keys([document]) == ["EODHD_API_KEY"]


def _store_spy(data: Path, closes: list[float]) -> Path:
    path = source_file(data, "eodhd", "us", "1d", "SPY")
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "date": pd.date_range("2026-09-22", periods=len(closes), tz="UTC"),
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": [1.0] * len(closes),
        }
    ).to_parquet(path, index=False)
    return path


def _fingerprint(data: Path, signal_inputs: tuple[SignalCandles, ...]) -> str:
    return _history_fingerprint(
        [], ["1h"], [], data_dir=data, venue="binance", through=THROUGH, signal_inputs=signal_inputs
    )


def test_a_correction_in_a_signal_layer_voids_the_flat_point(tmp_path: Path) -> None:
    spy = SignalCandles("us", "eodhd", "1d", "nyse_rth", ("SPY",))
    _store_spy(tmp_path, [660.0, 661.0, 662.0])
    before = _fingerprint(tmp_path, (spy,))

    _store_spy(tmp_path, [660.0, 661.5, 662.0])

    assert _fingerprint(tmp_path, (spy,)) != before
    # A run that reads no signal input is not voided by the funds' layers.
    assert _fingerprint(tmp_path, ()) == _fingerprint(tmp_path / "elsewhere", ())


def test_a_signal_session_after_the_flat_point_does_not_void_it(tmp_path: Path) -> None:
    spy = SignalCandles("us", "eodhd", "1d", "nyse_rth", ("SPY",))
    _store_spy(tmp_path, [660.0, 661.0, 662.0])
    before = _fingerprint(tmp_path, (spy,))

    # A session opening after the point the restart keeps.
    _store_spy(tmp_path, [660.0, 661.0, 662.0, 663.0, 664.0, 665.0])

    assert _fingerprint(tmp_path, (spy,)) == before


def test_live_doctor_says_where_a_signal_inputs_key_is_read_from(
    tmp_path: Path, monkeypatch
) -> None:
    from types import SimpleNamespace

    from ohlryn.application.live.doctor import _data

    monkeypatch.setenv("EODHD_API_KEY", "sekrit")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    spy = SignalCandles("us", "eodhd", "1d", "nyse_rth", ("SPY",))
    perpetual = SimpleNamespace(requirements=SimpleNamespace(macro=(), signal_inputs=(spy,)))

    # A perpetual bot: no stock store, no data.sources, only the funds it decides on.
    lines = list(_data(SimpleNamespace(candle_store=None, strategies=[perpetual])))

    assert lines == ["  key eodhd: EODHD_API_KEY from environment"]
    plain = SimpleNamespace(requirements=SimpleNamespace(macro=(), signal_inputs=()))
    assert list(_data(SimpleNamespace(candle_store=None, strategies=[plain]))) == []

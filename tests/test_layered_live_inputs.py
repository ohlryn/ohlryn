"""A live run and a deploy candidate read the same source-layered stock inputs a backtest does."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from ohlryn.application.live.candidate_data import prepare_candidate_data
from ohlryn.application.live.stored_candles import LocalCandleStore, StoreAuxiliaryReads
from ohlryn.backtest.engine.data import MissingSeriesError
from ohlryn.backtest.engine.market import MarketType
from ohlryn.data.equity_store import (
    DataSources,
    parse_data_sources,
    read_bar_view,
    source_file,
)
from ohlryn.strategy.data import StrategyDataView

SOURCES = DataSources({"bars": "eodhd", "splits": "eodhd", "dividends": "eodhd"})
DAY = timedelta(days=1)


def _write(frame: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_parquet(path, index=False)


def _store(data: Path) -> None:
    days = pd.to_datetime(["2026-01-05", "2026-01-06", "2026-01-07"], utc=True)
    _write(
        pd.DataFrame(
            {
                "date": days[:2],
                "open": [100.0, 102.0],
                "high": [101.0, 103.0],
                "low": [99.0, 101.0],
                "close": [100.0, 102.0],
                "volume": [1.0, 1.0],
            }
        ),
        source_file(data, "eodhd", "us", "1d", "SPY"),
    )
    _write(
        pd.DataFrame(
            {
                "date": days[2:],
                "open": [101.0],
                "high": [102.0],
                "low": [100.0],
                "close": [101.0],
                "volume": [1.0],
            }
        ),
        source_file(data, "kis", "us", "1d", "SPY"),
    )
    _write(
        pd.DataFrame(
            {
                "ex_date": pd.Series(dtype="datetime64[ns, UTC]"),
                "ratio": pd.Series(dtype="float64"),
                "observed_at": pd.Series(dtype="datetime64[ns, UTC]"),
            }
        ),
        source_file(data, "eodhd", "us", "splits", "SPY"),
    )
    _write(
        pd.DataFrame(
            {
                "ex_date": pd.to_datetime(["2026-01-07"], utc=True),
                "kind": ["regular"],
                "amount": [1.02],
                "currency": ["USD"],
                "observed_at": pd.to_datetime(["2026-01-02"], utc=True),
            }
        ),
        source_file(data, "eodhd", "us", "dividends", "SPY"),
    )


def test_a_live_store_naming_sources_reads_the_merged_view_as_traded(tmp_path: Path) -> None:
    """Raw, like the venue's own bars appended after it; the backtest adjusts its copy."""

    _store(tmp_path)
    store = LocalCandleStore(tmp_path, "us", MarketType.STOCK, sources=SOURCES)

    held = store.read("SPY", "1d", DAY)
    view, _receipt = read_bar_view(tmp_path, "us", "SPY", "1d", SOURCES)

    assert held is not None
    assert list(held.close) == list(view["close"]) == [100.0, 102.0, 101.0]
    assert list(store.read("SPY", "1d", DAY, last=1).close) == [101.0]
    ranged = store.read_range(
        "SPY",
        "1d",
        DAY,
        start=datetime(2026, 1, 6, tzinfo=UTC),
        end=datetime(2026, 1, 8, tzinfo=UTC),
    )
    assert ranged is not None and len(ranged.close) == 2
    assert store.read("QQQ", "1d", DAY) is None


def test_a_bot_config_naming_sources_builds_a_layered_store(tmp_path: Path) -> None:
    from ohlryn.application.live.config import _candle_store

    store = _candle_store(
        {"exchange": "us", "sources": {"bars": "eodhd"}}, tmp_path, data_dir=tmp_path
    )

    assert store is not None and store.sources == parse_data_sources({"bars": "eodhd"})


def test_a_live_strategy_reads_its_declared_dividends_as_known_by_its_clock(
    tmp_path: Path,
) -> None:
    _store(tmp_path)
    store = LocalCandleStore(tmp_path, "us", MarketType.STOCK, sources=SOURCES)
    clock = {"now": datetime(2026, 1, 1, tzinfo=UTC)}
    view = StrategyDataView(
        object(),  # type: ignore[arg-type]
        clock=lambda: clock["now"],
        auxiliary=StoreAuxiliaryReads(store, frozenset({"SPY", "QQQ"}), frozenset()),
    )

    assert view.load_dividends("SPY").current().empty
    clock["now"] = datetime(2026, 1, 3, tzinfo=UTC)
    assert view.load_dividends("SPY").current()["amount"].tolist() == [1.02]
    with pytest.raises(ValueError, match="were not declared"):
        view.load_dividends("IEF")
    with pytest.raises(MissingSeriesError, match="dividends for QQQ"):
        view.load_dividends("QQQ")
    with pytest.raises(ValueError, match="was not declared"):
        view.load_macro_series("FRED:UNRATE:1mo")


def test_a_view_without_a_store_says_so(tmp_path: Path) -> None:
    view = StrategyDataView(object(), clock=lambda: datetime(2026, 1, 3, tzinfo=UTC))  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="candle store"):
        view.load_dividends("SPY")


def test_a_candidate_naming_sources_attests_every_layer_its_run_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    _store(data)
    macro = data / "fred" / "macro" / "UNRATE-1mo.parquet"
    day = pd.to_datetime(["2026-01-01"], utc=True)
    _write(
        pd.DataFrame(
            {"date": day, "value": [4.1], "released_date": day, "release_attested": [True]}
        ),
        macro,
    )
    config = tmp_path / "stock.json"
    config.write_text(
        json.dumps(
            {
                "strategies": [
                    {
                        "id": "one",
                        "instruments": ["SPY"],
                        "timeframe": "1d",
                        "dividends": ["SPY"],
                        "macro": ["FRED:UNRATE:1mo"],
                    }
                ]
            }
        )
    )
    monkeypatch.setattr(
        "ohlryn.application.live.candidate_data.load_backtest_spec_file",
        lambda _path: SimpleNamespace(
            data={"exchange": "us", "market_type": "stock", "sources": SOURCES.to_payload()}
        ),
    )

    result = prepare_candidate_data(config, data_dir=data)

    assert sorted(result["files"]) == [
        "eodhd/us/1d/SPY.parquet",
        "eodhd/us/dividends/SPY.parquet",
        "eodhd/us/splits/SPY.parquet",
        "fred/macro/UNRATE-1mo.parquet",
        "kis/us/1d/SPY.parquet",
    ]


def test_doctor_says_where_each_declared_sources_key_is_read_from_and_never_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ohlryn.cli import _report_source_keys

    monkeypatch.setenv("EODHD_API_KEY", "sekrit")
    monkeypatch.delenv("MASSIVE_API_KEY", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    strategy = SimpleNamespace(payload={"timeframe": "1d", "macro": []})

    _report_source_keys(
        {"sources": {"bars": "eodhd", "symbols": {"SPY": {"dividends": "massive"}}}}, [strategy]
    )

    output = capsys.readouterr().out
    assert "eodhd: EODHD_API_KEY from environment" in output
    assert "massive: MASSIVE_API_KEY not found" in output
    assert "sekrit" not in output


def test_a_candidate_without_sources_still_attests_its_declared_macro_series(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ohlryn.backtest.engine.data import resolve_data_file

    data = tmp_path / "data"
    path = resolve_data_file("AAPL", "1d", data_dir=data, exchange="us", market_type="stock")
    _write(pd.DataFrame({"date": [pd.Timestamp("2024-01-01", tz="UTC")], "close": [1.0]}), path)
    day = pd.to_datetime(["2026-01-01"], utc=True)
    _write(
        pd.DataFrame(
            {"date": day, "value": [4.1], "released_date": day, "release_attested": [True]}
        ),
        data / "fred" / "macro" / "UNRATE-1mo.parquet",
    )
    config = tmp_path / "stock.json"
    config.write_text(
        json.dumps(
            {
                "strategies": [
                    {
                        "id": "one",
                        "instruments": ["AAPL"],
                        "timeframe": "1d",
                        "macro": ["FRED:UNRATE:1mo"],
                    }
                ]
            }
        )
    )
    monkeypatch.setattr(
        "ohlryn.application.live.candidate_data.load_backtest_spec_file",
        lambda _path: SimpleNamespace(data={"exchange": "us", "market_type": "stock"}),
    )

    result = prepare_candidate_data(config, data_dir=data)

    assert sorted(result["files"]) == ["fred/macro/UNRATE-1mo.parquet", "stocks/us/1d/AAPL.parquet"]


def test_live_doctor_names_the_sources_their_keys_and_each_declared_dividend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What a deployed bot's reference downloads, and what the strategy decides on now."""

    from _bot_configs import write_bot
    from test_reference_broker import kis_bot

    from ohlryn.application.live.doctor import check_live_config
    from ohlryn.application.root import resolve_ohlryn_root

    _store(resolve_ohlryn_root("local").data)
    for name, value in (("KIS_APP_KEY", "k"), ("KIS_APP_SECRET", "s"), ("KIS_ACCOUNT_NO", "1-01")):
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("EODHD_API_KEY", "sekrit")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    document = kis_bot()
    document["data"] = {"exchange": "us", "sources": SOURCES.to_payload()}
    document["strategies"][0]["dividends"] = ["SPY", "QQQ"]

    ok, lines = check_live_config(write_bot(tmp_path, document))

    assert ok, lines
    assert (
        'data: us store, sources {"bars": "eodhd", "dividends": "eodhd", "splits": "eodhd"}'
        in lines
    )
    assert "  key eodhd: EODHD_API_KEY from environment" in lines
    assert "  dividends SPY: newest ex-date 2026-01-07, 1.02 USD, from eodhd (eodhd)" in lines
    assert "  dividends QQQ: MISSING in every source" in lines
    assert not any("sekrit" in line for line in lines)

    # A file the run could not read is reported on its line, not raised past the report.
    _write(
        pd.DataFrame({"ex_date": pd.to_datetime(["2026-01-07"], utc=True)}),
        source_file(resolve_ohlryn_root("local").data, "eodhd", "us", "dividends", "QQQ"),
    )
    ok, lines = check_live_config(write_bot(tmp_path, document))
    assert ok, lines
    assert any(line.startswith("  dividends QQQ: unreadable (") for line in lines), lines

    # Without sources the run reads the unlabeled file alone, which holds none.
    del document["data"]["sources"]
    ok, lines = check_live_config(write_bot(tmp_path, document))
    assert ok, lines
    assert not any(line.startswith("data:") for line in lines)
    assert "  dividends SPY: MISSING in every source" in lines

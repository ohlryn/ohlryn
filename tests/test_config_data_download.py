"""``ohlryn download --config`` prepares every stock layer and macro series a config declares."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from ohlryn.acquisition.equity_sources import (
    EquitySourceError,
    EquityUpdate,
    empty_dividends,
    empty_splits,
)
from ohlryn.application.config_data import (
    ConfigDataError,
    ConfigDataPlan,
    plan_config_data,
    run_config_data,
)
from ohlryn.data.equity_store import source_file
from tests.test_engine_assembly import _spec_document

NOW = datetime(2026, 10, 15, 22, tzinfo=UTC)
KEYS = {"EODHD_API_KEY": "e-key", "MASSIVE_API_KEY": "m-key", "FRED_API_KEY": "f-key"}


def _stock(symbols: list[str], **strategy: Any) -> dict:
    return {
        "id": strategy.pop("id", "income"),
        "class_name": "ExampleStrategy",
        "timeframe": "1d",
        "data": {"exchange": "us"},
        "instruments": [
            {"id": s, "currency": s, "settlement_currency": "USD", "type": "spot"} for s in symbols
        ],
        **strategy,
    }


def _config(tmp_path: Path, strategies: list[dict], sources: dict | None) -> Path:
    document = _spec_document()
    document["account"]["settlement_currency"] = "USD"
    document["data"] = {"exchange": "us", **({"sources": sources} if sources else {})}
    document["strategies"] = strategies
    path = tmp_path / "config.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


EODHD_ALL = {"bars": "eodhd", "splits": "eodhd", "dividends": "eodhd"}


# --- the plan --------------------------------------------------------------------------------


def test_every_instrument_and_declared_dividend_symbol_is_planned_from_its_main_source(
    tmp_path: Path,
) -> None:
    config = _config(
        tmp_path,
        [_stock(["TQQQ", "IEF"], dividends=["SPY"], macro=["FRED:UNRATE:1mo"])],
        {**EODHD_ALL, "symbols": {"SPY": {"dividends": "massive"}}},
    )

    plan = plan_config_data([config], data_dir=tmp_path / "data")

    assert plan.layers == {
        ("eodhd", "TQQQ"): {"bars:1d", "splits", "dividends"},
        ("eodhd", "IEF"): {"bars:1d", "splits", "dividends"},
        ("eodhd", "SPY"): {"bars:1d", "splits"},
        ("massive", "SPY"): {"dividends"},
    }
    assert plan.macro == ["FRED:UNRATE:1mo"]
    assert plan.sources() == {"eodhd", "massive", "fred"}
    assert plan.market_strategies == 0


@pytest.mark.parametrize(
    ("strategy", "sources", "message"),
    [
        (_stock(["SPY"]), None, "names no data.sources"),
        (_stock(["SPY"]), {"bars": "kis"}, "reference refresh"),
        (_stock(["SPY"], timeframe="1h"), EODHD_ALL, "eodhd states no 1h bars"),
        (_stock(["SPY"]), {"splits": "eodhd"}, "no main source is named for SPY's 1d bars"),
        (_stock(["SPY"], dividends=["QQQ"]), {"bars": "eodhd"}, "no main dividend source"),
    ],
)
def test_a_plan_that_cannot_be_downloaded_is_refused_before_any_request(
    tmp_path: Path, strategy: dict, sources: dict | None, message: str
) -> None:
    with pytest.raises(ConfigDataError, match=message):
        plan_config_data([_config(tmp_path, [strategy], sources)], data_dir=tmp_path / "data")


def test_exchange_strategies_are_left_to_the_candle_download(tmp_path: Path) -> None:
    coin = dict(_spec_document()["strategies"][0], data={"exchange": "example-venue"})
    config = _config(tmp_path, [coin], None)

    plan = plan_config_data([config], data_dir=tmp_path / "data")

    assert plan.empty and plan.market_strategies == 1


def _signals(*symbols: str, source: str = "eodhd") -> list[dict]:
    return [
        {
            "kind": "candles",
            "exchange": "us",
            "source": source,
            "delivery": "closed",
            "timeframe": "1d",
            "calendar": "nyse_rth",
            "symbols": list(symbols),
        }
    ]


def _coin_on_fund_closes(*symbols: str, source: str = "eodhd") -> dict:
    """A perpetual strategy that decides on US fund closes it does not trade."""

    coin = dict(_spec_document()["strategies"][0], data={"exchange": "example-venue"})
    coin["signal_inputs"] = _signals(*symbols, source=source)
    return coin


def test_an_exchange_strategys_signal_inputs_are_planned_from_their_own_source(
    tmp_path: Path,
) -> None:
    plan = plan_config_data(
        [_config(tmp_path, [_coin_on_fund_closes("SPY", "TLT")], None)], data_dir=tmp_path / "data"
    )

    # The bars and the ledger that adjusts them, from the input's source.
    assert plan.layers == {
        ("eodhd", "SPY"): {"bars:1d", "splits", "dividends"},
        ("eodhd", "TLT"): {"bars:1d", "splits", "dividends"},
    }
    assert plan.sources() == {"eodhd"}
    # Its exchange candles are still the candle download's.
    assert plan.market_strategies == 1


def test_a_stock_strategys_signal_only_symbol_joins_its_traded_ones(tmp_path: Path) -> None:
    stock = _stock(["TQQQ"], signal_inputs=_signals("TQQQ", "TIP"))

    plan = plan_config_data([_config(tmp_path, [stock], EODHD_ALL)], data_dir=tmp_path / "data")

    assert plan.layers == {
        ("eodhd", "TQQQ"): {"bars:1d", "splits", "dividends"},
        ("eodhd", "TIP"): {"bars:1d", "splits", "dividends"},
    }


def test_a_signal_input_no_download_reads_is_refused_before_any_request(tmp_path: Path) -> None:
    config = _config(tmp_path, [_coin_on_fund_closes("SPY", source="kis")], None)

    with pytest.raises(ConfigDataError, match="reference refresh"):
        plan_config_data([config], data_dir=tmp_path / "data")


def test_an_exchange_config_downloads_its_signal_inputs(tmp_path: Path) -> None:
    config = _config(tmp_path, [_coin_on_fund_closes("SPY")], None)
    plan = plan_config_data([config], data_dir=tmp_path)
    eodhd = _preparer("eodhd")

    status = run_config_data(
        plan, environ=KEYS, preparers={"eodhd": eodhd}, report=lambda line: None
    )

    assert status == 0
    assert eodhd.calls == ["SPY"]  # type: ignore[attr-defined]
    assert source_file(tmp_path, "eodhd", "us", "1d", "SPY").is_file()


# --- running it ------------------------------------------------------------------------------


def _bars() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": pd.to_datetime(["2026-01-05"], utc=True),
            "open": [1.0],
            "high": [1.0],
            "low": [1.0],
            "close": [1.0],
            "volume": [1.0],
            "adjusted_close": [1.0],
        }
    )


def _preparer(source: str, failing: set[str] = frozenset()):  # type: ignore[assignment]
    calls: list[str] = []

    def prepare(
        symbol: str, *, data_dir: Path, key, full: bool, now=None, timeframes=(), start=None
    ) -> EquityUpdate:
        calls.append((symbol, tuple(timeframes)) if timeframes else symbol)
        assert key.value == {"eodhd": "e-key", "massive": "m-key"}[source]
        if symbol in failing:
            raise EquitySourceError(f"{symbol} refused by the vendor")
        bars = _bars() if source == "eodhd" else None
        return EquityUpdate(source, "us", symbol, bars, empty_splits(), empty_dividends())

    prepare.calls = calls  # type: ignore[attr-defined]
    return prepare


def _macro(series, *, key, start):
    assert key.value == "f-key"
    day = pd.to_datetime(["2026-01-01"], utc=True)
    return pd.DataFrame(
        {"date": day, "value": [4.1], "released_date": day, "release_attested": [True]}
    )


def _plan(tmp_path: Path) -> ConfigDataPlan:
    return ConfigDataPlan(
        tmp_path,
        layers={
            ("eodhd", "SPY"): {"bars:1d"},
            ("eodhd", "TQQQ"): {"bars:1d"},
            ("massive", "SPY"): {"dividends"},
        },
        macro=["FRED:UNRATE:1mo"],
    )


def test_a_config_is_written_whole(tmp_path: Path) -> None:
    status = run_config_data(
        _plan(tmp_path),
        environ=KEYS,
        preparers={"eodhd": _preparer("eodhd"), "massive": _preparer("massive")},
        fetch_macro=_macro,
        report=lambda line: None,
    )

    assert status == 0
    assert source_file(tmp_path, "eodhd", "us", "1d", "TQQQ").is_file()
    assert source_file(tmp_path, "massive", "us", "dividends", "SPY").is_file()
    assert not source_file(tmp_path, "massive", "us", "1d", "SPY").exists()
    assert (tmp_path / "fred" / "macro" / "UNRATE-1mo.parquet").is_file()


def test_one_failed_input_writes_nothing_of_the_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    status = run_config_data(
        _plan(tmp_path),
        environ=KEYS,
        preparers={
            "eodhd": _preparer("eodhd", failing={"TQQQ"}),
            "massive": _preparer("massive"),
        },
        fetch_macro=_macro,
        report=lambda line: None,
    )

    assert status == 2
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == []
    assert "failed eodhd TQQQ" in capsys.readouterr().err


def test_a_missing_key_stops_the_config_before_any_request(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    eodhd = _preparer("eodhd")
    environ = {k: v for k, v in KEYS.items() if k != "FRED_API_KEY"}
    environ["XDG_CONFIG_HOME"] = str(tmp_path / "nowhere")

    status = run_config_data(
        _plan(tmp_path),
        environ=environ,
        preparers={"eodhd": eodhd, "massive": _preparer("massive")},
        fetch_macro=_macro,
    )

    assert status == 2
    assert eodhd.calls == []  # type: ignore[attr-defined]
    assert "FRED_API_KEY" in capsys.readouterr().err


def test_the_download_command_runs_the_plan_and_the_candle_download_for_exchange_strategies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ohlryn.cli import main

    coin = _spec_document()["strategies"][0]
    config = _config(
        tmp_path,
        [_stock(["SPY"], id="stocks"), dict(coin, data={"exchange": "example-venue"})],
        EODHD_ALL,
    )
    seen: dict[str, Any] = {}

    def run_config(plan, **options):
        seen["plan"] = plan
        return 0

    monkeypatch.setattr("ohlryn.application.config_data.run_config_data", run_config)
    monkeypatch.setattr(
        "ohlryn.application.download.run_download", lambda args: seen.setdefault("candles", 1)
    )

    status = main(["download", "--config", str(config), "--data", str(tmp_path / "data")])

    assert status == 1
    assert seen["plan"].layers == {("eodhd", "SPY"): {"bars:1d", "splits", "dividends"}}
    assert seen["candles"] == 1


def test_a_macro_series_that_cannot_be_merged_writes_nothing_of_the_config(
    tmp_path: Path,
) -> None:
    plan = _plan(tmp_path)
    plan.macro = ["FRED:UNRATE:1mo", "FRED:T10Y2Y:1d"]

    def macro(series, *, key, start):
        frame = _macro(series, key=key, start=start)
        return frame.drop(columns="released_date") if series.code == "T10Y2Y" else frame

    status = run_config_data(
        plan,
        environ=KEYS,
        preparers={"eodhd": _preparer("eodhd"), "massive": _preparer("massive")},
        fetch_macro=macro,
        report=lambda line: None,
    )

    assert status == 2
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == []


def test_bars_are_planned_per_timeframe_from_each_timeframes_main_source(tmp_path: Path) -> None:
    config = _config(
        tmp_path,
        [_stock(["SPY"], timeframe="1m")],
        {"bars": {"1d": "eodhd", "1m": "massive"}, "splits": "eodhd", "dividends": "eodhd"},
    )

    plan = plan_config_data([config], data_dir=tmp_path / "data")

    # The minute bars from Massive, and the daily bars they are adjusted by from EODHD.
    assert plan.layers == {
        ("eodhd", "SPY"): {"bars:1d", "splits", "dividends"},
        ("massive", "SPY"): {"bars:1m"},
    }


def test_a_vendor_of_several_timeframes_is_asked_for_the_ones_planned(tmp_path: Path) -> None:
    massive = _preparer("massive")
    plan = ConfigDataPlan(tmp_path, layers={("massive", "SPY"): {"bars:1m", "bars:1d", "splits"}})

    status = run_config_data(
        plan, environ=KEYS, preparers={"massive": massive}, report=lambda line: None
    )

    assert status == 0
    assert massive.calls == [("SPY", ("1d", "1m"))]  # type: ignore[attr-defined]

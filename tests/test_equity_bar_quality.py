"""Equity readers report suspect raw prices before applying an adjustment."""

import logging
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import pytest

from ohlryn.backtest.engine.data import load_stock_data
from ohlryn.data.equity_store import (
    DataSources,
    EquityStoreError,
    load_adjusted_bars,
    source_file,
    unlabeled_file,
)

START = datetime(2025, 1, 6, tzinfo=UTC)
END = datetime(2025, 1, 15, tzinfo=UTC)
SOURCES = DataSources({"bars": "vendor", "splits": "vendor", "dividends": "vendor"})
SYMBOL = "TEST"


def _bars(closes: list[float]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": pd.bdate_range(START, periods=len(closes)),
            **dict.fromkeys(("open", "high", "low", "close"), closes),
            "volume": 10.0,
        }
    )


def _write(frame: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_parquet(path, index=False)


def _read(root: Path, *, legacy: bool) -> pd.DataFrame:
    if legacy:
        return load_stock_data(SYMBOL, "1d", START, END, data_dir=root, exchange="us")
    bars, _receipt = load_adjusted_bars(root, "us", SYMBOL, "1d", SOURCES, start=START, end=END)
    return bars


@pytest.mark.parametrize("legacy", [False, True])
def test_equity_read_quarantines_certain_defects_by_default(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    legacy: bool,
) -> None:
    monkeypatch.delenv("OHLRYN_EQUITY_QUALITY", raising=False)
    caplog.set_level(logging.DEBUG, logger="ohlryn.data.equity_store")
    bars = _bars([100, 50, 999_999.9999, 999_999.9999, 52, 53, 54])
    bars.loc[4, "open"] = 0
    bars.loc[5, "low"] = float("inf")
    bars.loc[6, "high"] = float("nan")
    if legacy:
        bars["adjusted_close"] = bars["close"]
    path = (
        unlabeled_file(tmp_path, "us", "1d", SYMBOL)
        if legacy
        else source_file(tmp_path, "vendor", "us", "1d", SYMBOL)
    )
    _write(bars, path)

    assert _read(tmp_path, legacy=legacy)["close"].tolist() == [100, 50]
    warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "quarantined nonpositive or nonfinite OHLC=3" in warnings[0]
    assert "quarantined repeated placeholder raw close=2" in warnings[0]
    assert "warned unexplained daily close move=1" in warnings[0]
    assert "repeated placeholder raw close at 2025-01-08T00:00:00+00:00, 2025-01-09" in caplog.text

    monkeypatch.setenv("OHLRYN_EQUITY_QUALITY", "warn")
    assert _read(tmp_path, legacy=legacy)["close"].tolist() == bars["close"].tolist()

    monkeypatch.setenv("OHLRYN_EQUITY_QUALITY", "reject")
    with pytest.raises(EquityStoreError, match="equity data quality"):
        _read(tmp_path, legacy=legacy)

    caplog.clear()
    monkeypatch.setenv("OHLRYN_EQUITY_QUALITY", "off")
    assert len(_read(tmp_path, legacy=legacy)) == len(bars)
    assert "equity data quality" not in caplog.text


def test_equity_read_explains_recorded_splits_and_dividends_but_checks_their_size(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    bars = _bars([100, 50, 25, 25, 25])
    _write(bars, source_file(tmp_path, "vendor", "us", "1d", SYMBOL))
    dates = bars["date"]
    _write(
        pd.DataFrame({"ex_date": [dates[1]], "ratio": [2.0], "observed_at": [dates[1]]}),
        source_file(tmp_path, "vendor", "us", "splits", SYMBOL),
    )
    dividends = source_file(tmp_path, "vendor", "us", "dividends", SYMBOL)
    action = pd.DataFrame(
        {
            "ex_date": [dates[2]],
            "kind": ["special"],
            "amount": [25.0],
            "observed_at": [dates[2]],
        }
    )
    _write(action, dividends)

    assert _read(tmp_path, legacy=False)["close"].tolist() == [25.0] * 5
    assert "equity data quality" not in caplog.text

    action["amount"] = 1.0
    _write(action, dividends)
    assert len(_read(tmp_path, legacy=False)) == len(bars)
    assert "warned unexplained daily close move=1" in caplog.text
    monkeypatch.setenv("OHLRYN_EQUITY_QUALITY", "reject")
    with pytest.raises(EquityStoreError, match="rejected unexplained daily close move=1"):
        _read(tmp_path, legacy=False)


@pytest.mark.parametrize("legacy", [False, True])
def test_intraday_read_summarizes_daily_and_intraday_findings_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, legacy: bool
) -> None:
    def path(timeframe: str) -> Path:
        if legacy:
            return unlabeled_file(tmp_path, "us", timeframe, SYMBOL)
        return source_file(tmp_path, "vendor", "us", timeframe, SYMBOL)

    daily = _bars([100, 50, 0])
    if legacy:
        daily["adjusted_close"] = daily["close"]
    _write(daily, path("1d"))
    intraday = _bars([100, 0, 51])
    intraday["date"] += pd.Timedelta(hours=15)
    _write(intraday, path("1m"))
    if legacy:
        frame = load_stock_data(SYMBOL, "1m", START, END, data_dir=tmp_path, exchange="us")
    else:
        frame, _receipt = load_adjusted_bars(
            tmp_path, "us", SYMBOL, "1m", SOURCES, start=START, end=END
        )

    assert frame["close"].tolist() == [100, 51]
    warnings = [r.message for r in caplog.records if "equity data quality" in r.message]
    assert len(warnings) == 1
    assert "quarantined nonpositive or nonfinite OHLC=2" in warnings[0]
    assert "warned unexplained daily close move=1" in warnings[0]

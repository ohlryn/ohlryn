"""Equity readers report suspect raw prices before applying an adjustment."""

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
def test_equity_read_warns_by_default_and_can_reject_or_turn_off(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    legacy: bool,
) -> None:
    monkeypatch.delenv("OHLRYN_EQUITY_QUALITY", raising=False)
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

    assert _read(tmp_path, legacy=legacy)["close"].tolist() == bars["close"].tolist()
    assert "nonpositive or nonfinite OHLC (3, first 2025-01-10" in caplog.text
    assert "repeated placeholder raw close (1, first 2025-01-09" in caplog.text
    assert "unexplained daily close move (1, first 2025-01-07" in caplog.text

    monkeypatch.setenv("OHLRYN_EQUITY_QUALITY", "reject")
    with pytest.raises(EquityStoreError, match="equity data quality"):
        _read(tmp_path, legacy=legacy)

    caplog.clear()
    monkeypatch.setenv("OHLRYN_EQUITY_QUALITY", "off")
    assert len(_read(tmp_path, legacy=legacy)) == len(bars)
    assert "equity data quality" not in caplog.text


def test_equity_read_explains_recorded_splits_and_dividends_but_checks_their_size(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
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
    _read(tmp_path, legacy=False)
    assert "unexplained daily close move (1, first 2025-01-08" in caplog.text

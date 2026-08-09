"""The non-price series a run reads: where they live, and what absence means.

Open interest, taker volume and the observed funding series are the optional
capabilities a strategy may read alongside candles. They are files, so the two
questions that decide whether a run is trustworthy are which file it opened and
what it does when there is none.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import pytest

from ohlryn.backtest.engine.data import (
    HistoricalDataSource,
    MissingSeriesError,
    StrategyDataProxy,
    resolve_series_file,
)
from ohlryn.backtest.engine.market import MarketType

_PAIR = "EXAMPLE/USDT"
_PERPETUAL = "EXAMPLE/USDT:USDT"
_START = datetime(2026, 1, 1, tzinfo=UTC)
_END = datetime(2026, 1, 2, tzinfo=UTC)


def _series(root: Path, pair: str, timeframe: str, kind: str, column: str) -> Path:
    path = resolve_series_file(
        pair, timeframe, kind, data_dir=root, exchange="example-venue"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "date": pd.date_range(_START, periods=4, freq="1h", tz="UTC"),
            column: [1.0, 2.0, 3.0, 4.0],
        }
    ).to_feather(path)
    return path


def _source(root: Path) -> HistoricalDataSource:
    return HistoricalDataSource(
        _START,
        _END,
        root,
        MarketType.CRYPTO,
        "example-venue",
        {_PAIR: "always_open", _PERPETUAL: "always_open"},
    )


def test_a_series_is_read_from_the_venue_the_run_declares(tmp_path: Path) -> None:
    """A run reads its own venue's data.

    Pinning one venue meant every run on any other found nothing, and found it
    silently: the read answered an empty frame, which a strategy cannot tell
    apart from a series that exists and has no finished interval yet.
    """

    _series(tmp_path, _PAIR, "1h", "oi", "open_interest")

    frame = _source(tmp_path).load_oi_data(_PAIR, "1h")

    assert list(frame["open_interest"]) == [1.0, 2.0, 3.0, 4.0]


@pytest.mark.parametrize(
    "reader, arguments",
    [
        ("load_oi_data", (_PAIR, "1h")),
        ("load_taker_volume_data", (_PAIR, "1h")),
        ("load_funding_rate", (_PERPETUAL,)),
    ],
)
def test_a_series_this_run_has_no_file_for_is_refused(
    tmp_path: Path, reader: str, arguments: tuple
) -> None:
    """An empty frame is a legitimate answer, so absence cannot borrow it."""

    with pytest.raises(MissingSeriesError, match="no file for it"):
        getattr(_source(tmp_path), reader)(*arguments)


def test_the_refusal_names_the_file_it_looked_for(tmp_path: Path) -> None:
    """A path in the message is the difference between fixable and puzzling."""

    with pytest.raises(MissingSeriesError) as refusal:
        _source(tmp_path).load_taker_volume_data(_PAIR, "1h")

    assert "example-venue" in str(refusal.value)
    assert "EXAMPLE_USDT-1h-taker_volume.feather" in str(refusal.value)


def test_taker_volume_is_served_to_a_strategy(tmp_path: Path) -> None:
    """The proxy a strategy holds serves every optional read the source does.

    `TakerVolumeReads` is a published optional capability, and the proxy did not
    implement it, so a strategy written against the contract failed inside its
    first callback rather than at startup.
    """

    _series(tmp_path, _PAIR, "1h", "taker_volume", "taker_buy_volume")
    proxy = StrategyDataProxy(_source(tmp_path))

    frame = proxy.load_taker_volume_data(_PAIR, "1h")

    assert list(frame["taker_buy_volume"]) == [1.0, 2.0, 3.0, 4.0]


def test_a_series_read_is_bounded_by_the_run_window(tmp_path: Path) -> None:
    path = resolve_series_file(
        _PAIR, "1h", "oi", data_dir=tmp_path, exchange="example-venue"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "date": pd.date_range("2025-12-31", periods=48, freq="1h", tz="UTC"),
            "open_interest": [float(step) for step in range(48)],
        }
    ).to_feather(path)

    frame = _source(tmp_path).load_oi_data(_PAIR, "1h")

    assert frame["date"].min() >= pd.Timestamp(_START)
    assert frame["date"].max() <= pd.Timestamp(_END)


def test_one_read_per_series_is_cached(tmp_path: Path) -> None:
    """File I/O belongs at startup, not inside the loop."""

    _series(tmp_path, _PAIR, "1h", "oi", "open_interest")
    source = _source(tmp_path)

    first = source.load_oi_data(_PAIR, "1h")
    path = resolve_series_file(
        _PAIR, "1h", "oi", data_dir=tmp_path, exchange="example-venue"
    )
    path.unlink()

    assert source.load_oi_data(_PAIR, "1h") is first

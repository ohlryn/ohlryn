"""Stored market-data paths shared by readers and input preparation.

Keep path resolution independent of frame libraries so checking an existing
candidate's files does not load the backtest engine.
"""

from __future__ import annotations

from pathlib import Path

_DERIVATIVE_SERIES_DIR = "futures"


def _pair_to_filename(pair: str) -> str:
    """``BTC/USDT:USDT`` -> ``BTC_USDT_USDT``."""
    return pair.replace("/", "_").replace(":", "_")


def resolve_data_file(
    pair: str,
    timeframe: str,
    *,
    data_dir: Path,
    exchange: str,
    market_type: str,
) -> Path:
    """Return the canonical candle path for an already validated market type."""
    if market_type in {"stock", "stocks"}:
        return data_dir / "stocks" / exchange / timeframe / f"{pair}.parquet"

    if ":" in pair:
        pair_name, currency = pair.split(":")
    else:
        pair_name, currency = pair, None

    pair_name = pair_name.replace("/", "_")
    datadir = data_dir / exchange
    if currency:
        return datadir / "futures" / f"{pair_name}_{currency}-{timeframe}-futures.feather"
    return datadir / f"{pair_name}-{timeframe}.feather"


def resolve_series_file(
    pair: str,
    timeframe: str,
    kind: str,
    *,
    data_dir: Path,
    exchange: str,
) -> Path:
    """Return the canonical non-price series path for one venue."""
    return (
        data_dir
        / exchange
        / _DERIVATIVE_SERIES_DIR
        / f"{_pair_to_filename(pair)}-{timeframe}-{kind}.feather"
    )

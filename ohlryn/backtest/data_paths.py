"""Stored market-data paths shared by readers and input preparation.

Keep path resolution independent of frame libraries so checking an existing
candidate's files does not load the backtest engine.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - typing only
    import pandas as pd

logger = logging.getLogger(__name__)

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


def prefer_parquet(path: Path) -> Path:
    """The file a reader opens for ``path``: its parquet sibling when one exists.

    Writers still name the canonical path; readers ask this. Both formats stay
    readable, and where the same data is held in both, parquet is the one read
    -- the format new data is written in, so it is the newer statement.
    """

    if path.suffix == ".parquet":
        return path
    sibling = path.with_suffix(".parquet")
    return sibling if sibling.is_file() else path


def read_table(path: Path, columns: list[str] | None = None) -> pd.DataFrame:
    """Read a stored frame by its format, preferring a parquet sibling.

    When the same data sits in both formats and they disagree, the parquet
    copy is read and the disagreement is reported: one of the two was written
    by something that did not know about the other.
    """

    import pandas as pd

    located = prefer_parquet(path)
    if located.suffix != ".parquet":
        return pd.read_feather(located, columns=columns)
    frame = pd.read_parquet(located, columns=columns)
    feather = located.with_suffix(".feather")
    if feather.is_file():
        other = pd.read_feather(feather, columns=columns)
        try:
            # Values, not storage: parquet may keep a coarser timestamp unit.
            pd.testing.assert_frame_equal(
                frame.reset_index(drop=True), other.reset_index(drop=True), check_dtype=False
            )
        except AssertionError:
            logger.warning(
                "%s and %s hold different data; reading the parquet copy", located, feather
            )
    return frame

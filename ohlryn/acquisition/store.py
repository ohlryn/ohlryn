"""Where an acquired candle series lands, and how it joins what is already there.

The canonical layout is already owned by the read side: ``resolve_data_file``
answers where a pair's candles live and this module writes to that answer rather
than restating it. The same asymmetry applies to the values — a frame is put
through the canonical strategy-frame validation *before* it is written, so a
file this package produces is never one the loader will later reject.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pandas as pd

from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.backtest.engine.data import resolve_data_file
from ohlryn.backtest.engine.market import MarketType
from ohlryn.data import STRATEGY_CANDLE_COLUMNS, validate_strategy_frame

CANDLE_COLUMNS = STRATEGY_CANDLE_COLUMNS
_PRICE_COLUMNS = ("open", "high", "low", "close", "volume")


def resolve_candle_destination(
    pair: str,
    timeframe: str,
    *,
    data_dir: Path,
    venue: str,
) -> Path:
    """The file the backtest loader will open for this series.

    ``venue`` is the directory name a run declares as its exchange, not a fact
    the downloader knows on its own: the writer has to follow whatever the
    reader was told to look under.
    """

    return resolve_data_file(
        pair,
        timeframe,
        data_dir=Path(data_dir),
        exchange=venue,
        market_type=MarketType.CRYPTO,
    )


def empty_candle_frame() -> pd.DataFrame:
    """An acquisition result that carries no candles."""

    return pd.DataFrame(
        {
            "date": pd.Series(dtype="datetime64[ns, UTC]"),
            **{name: pd.Series(dtype="float64") for name in _PRICE_COLUMNS},
        }
    )


def canonical_candle_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Project a source frame onto the canonical candle columns and validate it.

    Returns a frame with a default integer index, which is the shape feather
    stores and the loader reads back.
    """

    missing = [name for name in CANDLE_COLUMNS if name not in frame.columns]
    if missing:
        raise AcquisitionError(f"candle frame requires column: {missing[0]}")
    result = frame.loc[:, list(CANDLE_COLUMNS)].copy(deep=True)
    if result.empty:
        return empty_candle_frame()
    for name in _PRICE_COLUMNS:
        result[name] = pd.to_numeric(result[name], errors="coerce").astype("float64")
    result = result.sort_values("date", kind="stable")
    result.index = pd.DatetimeIndex(result["date"])
    try:
        validated = validate_strategy_frame(result)
    except ValueError as exc:
        raise AcquisitionError(f"acquired candles are not canonical: {exc}") from exc
    return validated.reset_index(drop=True)


def read_stored_candles(path: Path) -> pd.DataFrame:
    """Read the candles already on disk, or an empty frame when there are none.

    A file that fails canonical validation is an error rather than something to
    replace silently: overwriting it would destroy the evidence of whatever
    produced it.
    """

    if not path.exists():
        return empty_candle_frame()
    try:
        stored = pd.read_feather(path)
    except (OSError, ValueError) as exc:
        raise AcquisitionError(f"cannot read stored candles {path}: {exc}") from exc
    return canonical_candle_frame(stored)


def merge_candles(frames: Iterable[pd.DataFrame]) -> pd.DataFrame:
    """Combine candle frames, the last statement of an open time winning.

    Order carries the precedence: pass what is on disk first and what was just
    fetched after it, so a re-fetched candle replaces the stored one.
    """

    populated = [frame for frame in frames if not frame.empty]
    if not populated:
        return empty_candle_frame()
    combined = pd.concat(populated, ignore_index=True)
    combined = combined.drop_duplicates(subset=["date"], keep="last")
    return canonical_candle_frame(combined)


def drop_forming_candles(
    frame: pd.DataFrame,
    timeframe: timedelta,
    *,
    as_of: datetime,
) -> pd.DataFrame:
    """Keep only the candles whose interval has ended at ``as_of``.

    This is the same visibility rule the readers apply
    (``open_time + timeframe <= as_of``), applied one step earlier so a
    still-forming candle is never stored in the first place. Dropping the last
    row instead — as the migrated implementation did — also discards complete
    candles whenever the source happens to end on one.
    """

    if frame.empty:
        return frame
    visible = frame["date"] + timeframe <= pd.Timestamp(as_of)
    return frame.loc[visible].reset_index(drop=True)


def find_gaps(
    frame: pd.DataFrame,
    timeframe: timedelta,
) -> tuple[tuple[datetime, datetime], ...]:
    """Open-time spans where a candle is absent between two present candles.

    Each span is inclusive on both ends and names the first and last missing
    open time, so a caller can ask a source for exactly the interval it lacks.
    A gap is reported rather than filled here; nothing in this package invents
    a candle an exchange never published.
    """

    if len(frame) < 2:
        return ()
    dates = pd.DatetimeIndex(frame["date"])
    step = pd.Timedelta(timeframe)
    deltas = dates[1:] - dates[:-1]
    gaps: list[tuple[datetime, datetime]] = []
    for position in (deltas > step).nonzero()[0]:
        first_missing = dates[position] + step
        last_missing = dates[position + 1] - step
        gaps.append((first_missing.to_pydatetime(), last_missing.to_pydatetime()))
    return tuple(gaps)


def write_candles(frame: pd.DataFrame, path: Path) -> None:
    """Publish candles to ``path`` atomically, validating them first.

    The temporary file and the destination share a directory so the rename is
    a same-filesystem operation, which is what makes a reader see either the
    previous file or the complete new one and never a partial write. The
    temporary name is unique per writer: a shared one would let two concurrent
    writers interleave into the same buffer and then promote the mix.
    """

    from ohlryn.acquisition.control import check_cancelled

    check_cancelled()
    canonical = canonical_candle_frame(frame)
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f"{path.name}.{os.getpid()}.{uuid4().hex}.partial")
    try:
        canonical.to_feather(partial)
        partial.replace(path)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


__all__ = [
    "CANDLE_COLUMNS",
    "canonical_candle_frame",
    "drop_forming_candles",
    "empty_candle_frame",
    "find_gaps",
    "merge_candles",
    "read_stored_candles",
    "resolve_candle_destination",
    "write_candles",
]

"""Historical candle, funding and open-interest reads for a backtest run.

Candle validation, the point-in-time view and the calendar all come from the
canonical modules; this module owns where the files live on disk, how a non-canonical
pandas shape is normalized into the canonical frame, and the funding lookup the
loop performs once per candle.
"""

from __future__ import annotations

import logging
import weakref
from collections.abc import Callable, Iterator, Mapping, MutableMapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast

import numpy as np
import pandas as pd

from ohlryn.backtest.candle_adapter import filter_calendar_overlaps, session_candles
from ohlryn.backtest.data_paths import (
    _DERIVATIVE_SERIES_DIR,
    _pair_to_filename,
    prefer_parquet,
    read_table,
)
from ohlryn.backtest.data_paths import (
    resolve_data_file as _resolve_data_file,
)
from ohlryn.backtest.data_paths import (
    resolve_series_file as _resolve_series_file,
)
from ohlryn.backtest.engine.market import MarketType
from ohlryn.backtest.engine.sessions import normalize_session_name
from ohlryn.calendar import get_calendar
from ohlryn.data import (
    CandleFrame,
    DataFrameCandleSource,
    HistoricalCandleProvider,
    empty_strategy_frame,
    parse_timeframe,
    validate_strategy_frame,
)
from ohlryn.data.equity_store import (
    DataSources,
    DividendHistory,
    EquityBarQuality,
    bar_date_bounds,
    layer_files,
    load_adjusted_bars,
    load_dividend_history,
)
from ohlryn.data.frames import parse_dates
from ohlryn.data.signal_inputs import SignalData, StoredSignalCandles, signal_data_sources
from ohlryn.signal_inputs import SignalCandles, SignalInput, candle_inputs
from ohlryn.strategy import StrategyDataView
from ohlryn.strategy.services import DataProvider as StrategyDataReads

logger = logging.getLogger(__name__)

_LATEST_UTC = datetime.max.replace(tzinfo=UTC)


class StrategyDataProvider(StrategyDataReads, Protocol):
    """Canonical strategy reads plus the run-scoped series the loop needs."""

    dataframes: MutableMapping[tuple[str, str], pd.DataFrame]

    @property
    def start_date(self) -> datetime: ...

    @property
    def end_date(self) -> datetime: ...

    @property
    def market_type(self) -> MarketType: ...

    @property
    def exchange(self) -> str: ...

    def load_oi_data(self, pair: str, timeframe: str) -> pd.DataFrame: ...

    def load_taker_volume_data(self, pair: str, timeframe: str) -> pd.DataFrame: ...

    def load_funding_rate(self, pair: str) -> pd.DataFrame: ...

    def get_funding_rate(
        self,
        pair: str,
        prev_time: datetime,
        current_time: datetime,
    ) -> float: ...


def _as_utc(value: datetime) -> datetime:
    """Read a naive run bound as UTC."""
    timestamp = pd.Timestamp(value)
    if timestamp.tz is None:
        timestamp = timestamp.tz_localize("UTC")
    else:
        timestamp = timestamp.tz_convert("UTC")
    return timestamp.to_pydatetime()


# ``publish_analyzed`` compares the raw and analyzed date columns with
# ``Series.equals()``, which reports False when two equal instants carry a
# different datetime resolution. Non-nanosecond frames arise easily (python
# datetime is microsecond, parquet round-trips, resample inherits), so both
# normalization paths converge on one canonical unit.
_CANONICAL_DATE_UNIT: Literal["s", "ms", "us", "ns"] = "ns"


def _canonical_strategy_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Normalize a source frame into the canonical strategy shape."""
    result = frame.copy(deep=True)
    if "date" not in result.columns:
        if not isinstance(result.index, pd.DatetimeIndex):
            raise ValueError("strategy candle view requires a date column")
        result["date"] = result.index
    dates = parse_dates(result["date"])
    if dates.dt.tz is None:
        dates = dates.dt.tz_localize("UTC")
    else:
        dates = dates.dt.tz_convert("UTC")
    dates = dates.dt.as_unit(_CANONICAL_DATE_UNIT)
    result["date"] = dates
    result.index.name = None
    result = result.sort_values("date", kind="stable")
    result.index = pd.DatetimeIndex(result["date"])
    result.index.name = None
    return validate_strategy_frame(result)


def _canonical_raw_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Normalize a source frame into the canonical raw callback shape."""
    return empty_strategy_frame() if frame.empty else _canonical_strategy_frame(frame)


def load_canonical_ohlcv(source: Any, pair: str, timeframe: str) -> tuple[pd.DataFrame, bool]:
    """Load candles through ``source`` and return them canonical, and whether validated.

    The frame a source normalized and validated itself is returned as it is. A
    loader stood in for the source's returns frames it never saw, so those are
    normalized here when their shape needs it -- and then validated by the
    normalization -- or returned for the caller to validate.
    """

    frame = source.load_ohlcv_data(pair, timeframe)
    holds = getattr(source, "holds_canonical", None)
    if holds is not None and holds(pair, timeframe, frame):
        return frame, True
    if _needs_normalization(frame):
        return _canonical_raw_frame(frame), True
    return frame, False


def _needs_normalization(frame: pd.DataFrame) -> bool:
    """Detect a non-canonical shape without rescanning already-canonical rows."""
    if "date" not in frame.columns or not isinstance(frame.index, pd.DatetimeIndex):
        return True
    date_dtype = frame["date"].dtype
    if not isinstance(date_dtype, pd.DatetimeTZDtype):
        return True
    if str(date_dtype.tz) != "UTC" or str(frame.index.tz) != "UTC":
        return True
    # Resolution has to match too. Checking only the timezone would let a
    # microsecond frame pass as canonical, so raw would publish at the source
    # resolution and stop comparing equal to analyzed.
    return date_dtype.unit != _CANONICAL_DATE_UNIT or frame.index.unit != _CANONICAL_DATE_UNIT


class _StrategyRow(Mapping[str, Any]):
    """Zero-copy mapping view that keeps the callback's ``empty`` check."""

    __slots__ = ("_row",)

    def __init__(self, row: Mapping[str, Any]) -> None:
        self._row = row

    def __getitem__(self, key: str) -> Any:
        return self._row[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._row)

    def __len__(self) -> int:
        return len(self._row)

    @property
    def empty(self) -> bool:
        return len(self._row) == 0


class _HistoricalFrameReader:
    """Mutable source adapter backed by canonical historical snapshots."""

    def __init__(self) -> None:
        self._frames: dict[tuple[str, timedelta], CandleFrame] = {}

    def publish(self, pair: str, timeframe: str, frame: pd.DataFrame) -> None:
        """Hold one loaded frame as validated candles for point-in-time reads.

        Nothing is returned: the one caller already holds the frame it
        published, and laying the candles back out as a strategy frame cost a
        pass over every candle only to be discarded.
        """

        duration = parse_timeframe(timeframe)
        if frame.empty:
            self._frames.pop((pair, duration), None)
            return
        canonical = _canonical_strategy_frame(frame)
        candles = DataFrameCandleSource(
            pair,
            duration,
            canonical,
            open_time_column="date",
        ).load_candles()
        self._frames[(pair, duration)] = candles

    def publish_candles(self, frame: CandleFrame) -> None:
        self._frames[(frame.instrument_id, frame.timeframe)] = frame

    def has_frame(self, pair: str, timeframe: str) -> bool:
        return (pair, parse_timeframe(timeframe)) in self._frames

    def has_duration(self, instrument_id: str, timeframe: timedelta) -> bool:
        return (instrument_id, timeframe) in self._frames

    def read_candles(
        self,
        instrument_id: str,
        timeframe: timedelta,
        *,
        as_of: datetime,
        limit: int | None = None,
    ) -> CandleFrame | None:
        provider = HistoricalCandleProvider(self._frames.values())
        return provider.read_candles(instrument_id, timeframe, as_of=as_of, limit=limit)


class _AnalyzedFrameStore(MutableMapping[tuple[str, str], pd.DataFrame]):
    """Mapping whose writes publish through the strategy data view."""

    def __init__(self, owner: StrategyDataProxy) -> None:
        self._owner = owner
        self._frames: dict[tuple[str, str], pd.DataFrame] = {}

    def __getitem__(self, key: tuple[str, str]) -> pd.DataFrame:
        return self._frames[key]

    def __setitem__(self, key: tuple[str, str], value: pd.DataFrame) -> None:
        pair, timeframe = key
        self._owner.publish_analyzed(pair, timeframe, value)

    def __delitem__(self, key: tuple[str, str]) -> None:
        del self._frames[key]

    def __iter__(self) -> Iterator[tuple[str, str]]:
        return iter(self._frames)

    def __len__(self) -> int:
        return len(self._frames)

    def store(self, key: tuple[str, str], frame: pd.DataFrame) -> None:
        self._frames[key] = frame


def normalize_ohlcv_dates_for_calendar(df: pd.DataFrame) -> pd.DataFrame:
    """Make ``date`` values timezone-aware for the calendar contract.

    Homogeneously naive values are read as UTC. Anything else is left alone so
    the canonical validator decides whether to accept it.
    """
    if df.empty:
        return df
    try:
        dates = pd.to_datetime(df["date"])
        timezone = dates.dt.tz
    except (AttributeError, TypeError, ValueError):
        return df
    if timezone is not None:
        return df
    result = df.copy()
    result["date"] = dates.dt.tz_localize("UTC")
    return result


# How far a pair's last candle may trail the newest one before it is taken as
# delisted rather than not yet updated. Policy, not mechanism: a store refreshed
# pair by pair trails by minutes, a delisting by as long as the pair has been
# gone. A day separates the two for every timeframe a store is refreshed at.
# The backtest's derived window and the live reference read the same rule.
DELISTED_AFTER = timedelta(days=1)


_TRIM_COLUMNS = ["date", "open", "high", "low", "close", "volume"]


def strategy_calendar_frame(
    frame: pd.DataFrame, calendar_id: str, market_calendar_id: str, timeframe: str
) -> pd.DataFrame | None:
    """The candles a strategy trading ``calendar_id`` reads of an instrument's market candles.

    Those whose interval overlaps one of its sessions; ``None`` when it is the
    market's own calendar, which already bounded the frame.
    """

    if calendar_id == market_calendar_id:
        return None
    return _canonical_raw_frame(
        filter_calendar_overlaps(
            normalize_ohlcv_dates_for_calendar(frame.copy()),
            get_calendar(calendar_id),
            parse_timeframe(timeframe),
            open_time_column="date",
        )
    )


def trim_settled_tail(frame: pd.DataFrame) -> pd.DataFrame:
    """End a settled contract's series at its last traded candle.

    Binance keeps answering a settled contract's klines with its last price and
    no volume, for as long as anyone asks -- AGIX, settled in June 2024, still
    has a daily candle for every day since. Read as quoted, the contract goes on
    trading at a frozen price: a held position is never closed out and a
    strategy may enter it. Ended where trading stopped, it is a delisted pair
    like any other.

    Only a tail that is every bit of that is cut: no volume, one unmoving price,
    and longer than ``DELISTED_AFTER``. An illiquid pair's quiet minutes are
    shorter than that, and a quiet stretch anywhere but the end is history.
    """

    if frame.empty or "volume" not in frame.columns:
        return frame
    traded = np.flatnonzero(frame["volume"].to_numpy() > 0)
    if traded.size == 0 or traded[-1] == len(frame) - 1:
        return frame
    last = int(traded[-1])
    prices = frame[["open", "high", "low", "close"]].iloc[last + 1 :].to_numpy()
    if not (prices == prices[0, 0]).all():
        return frame
    dates = frame["date"]
    if dates.iloc[-1] - dates.iloc[last] <= DELISTED_AFTER:
        return frame
    return frame.iloc[: last + 1]


def load_ohlcv_data(
    pair: str,
    timeframe: str,
    start_date: datetime,
    end_date: datetime,
    *,
    data_dir: Path,
    exchange: str,
) -> pd.DataFrame:
    """Read a crypto spot or futures candle file bounded to the run window."""
    file_path = prefer_parquet(
        resolve_data_file(
            pair, timeframe, data_dir=data_dir, exchange=exchange, market_type=MarketType.CRYPTO
        )
    )

    if not file_path.exists():
        logger.warning("OHLCV file not found: %s", file_path)
        return pd.DataFrame()

    # Trimmed before the window: a window ending inside the flat tail would
    # otherwise hide how long it runs.
    df = trim_settled_tail(read_table(file_path))

    df = df[(df["date"] >= start_date) & (df["date"] <= end_date)]
    if df.empty:
        logger.debug(
            "No data for %s %s in range %s ~ %s (file: %s)",
            pair,
            timeframe,
            start_date,
            end_date,
            file_path,
        )

    return df


def resolve_data_file(
    pair: str,
    timeframe: str,
    *,
    data_dir: Path,
    exchange: str,
    market_type: MarketType | str,
) -> Path:
    """Resolve the tabular candle file a pair's series is stored in.

    One place answers where a series lives, for both asset classes, so a caller
    asking about a file's extent reads the same path the loader will open. The
    equity loader's legacy delimited-text fallback is outside this layout, so a
    ticker stored only that way loads but reports no extent.
    """
    return _resolve_data_file(
        pair,
        timeframe,
        data_dir=data_dir,
        exchange=exchange,
        market_type=MarketType(market_type).value,
    )


def _read_date_column(file_path: Path) -> pd.DataFrame:
    """Read only the open-time column, whichever tabular format the file uses."""
    return read_table(file_path, columns=["date"])


def has_candle_file(
    pair: str,
    timeframe: str,
    *,
    data_dir: Path,
    exchange: str,
    market_type: MarketType | str,
    sources: DataSources | None = None,
) -> bool:
    """Whether any stored file holds this pair's candles, as the loader would read them.

    A run that names main sources reads a stock's view from every layer; one
    that does not reads the one canonical file, in either tabular format.
    """

    if sources is not None and MarketType(market_type) is MarketType.STOCK:
        main = sources.main(pair, "bars", timeframe)
        return bool(layer_files(Path(data_dir), exchange, timeframe, pair, main=main))
    return prefer_parquet(
        resolve_data_file(
            pair, timeframe, data_dir=data_dir, exchange=exchange, market_type=market_type
        )
    ).is_file()


def _pair_date_bounds(
    pair: str,
    timeframe: str,
    *,
    data_dir: Path,
    exchange: str,
    market_type: MarketType,
    sources: DataSources | None,
    need_start: bool,
    need_end: bool,
) -> tuple[datetime, datetime] | None:
    """One pair's first and last candle instant from a single read, or None if none.

    A crypto series' last instant is read as the run will load it, its settled
    tail trimmed; the trim never removes the first candle, so both bounds come
    from the one trimmed frame.
    """
    if sources is not None and market_type is MarketType.STOCK:
        return bar_date_bounds(data_dir, exchange, pair, timeframe, sources)
    file_path = prefer_parquet(
        resolve_data_file(
            pair, timeframe, data_dir=data_dir, exchange=exchange, market_type=market_type
        )
    )
    if not file_path.exists():
        if need_start:
            logger.warning("Data file not found for start-date check: %s", file_path)
        return None
    df = (
        trim_settled_tail(read_table(file_path, columns=_TRIM_COLUMNS))
        if need_end and market_type is MarketType.CRYPTO
        else _read_date_column(file_path)
    )
    if df.empty:
        return None
    dates = df["date"]
    return dates.iloc[0].to_pydatetime(), dates.iloc[-1].to_pydatetime()


def get_data_bounds(
    pairs: list[str],
    timeframe: str,
    *,
    data_dir: Path,
    exchange: str,
    market_type: MarketType | str,
    need_start: bool = True,
    need_end: bool = True,
    delisted_after: timedelta | None = None,
    sources: DataSources | None = None,
) -> tuple[datetime | None, datetime | None]:
    """``get_data_start_date`` and ``get_data_end_date`` from one read per pair.

    A bound not asked for is answered None and costs nothing it alone needs:
    the start alone reads only the date column, as the start always has.
    """
    market = MarketType(market_type)
    firsts: list[datetime] = []
    last_dates: list[datetime] = []
    for pair in pairs:
        bounds = _pair_date_bounds(
            pair,
            timeframe,
            data_dir=data_dir,
            exchange=exchange,
            market_type=market,
            sources=sources,
            need_start=need_start,
            need_end=need_end,
        )
        if bounds is None:
            continue
        firsts.append(bounds[0])
        last_dates.append(bounds[1])

    start = min(firsts) if need_start and firsts else None
    if not need_end or not last_dates:
        return start, None
    if delisted_after is not None:
        listed_since = max(last_dates) - delisted_after
        last_dates = [last for last in last_dates if last >= listed_since]
    return start, min(last_dates)


def get_data_start_date(
    pairs: list[str],
    timeframe: str,
    *,
    data_dir: Path,
    exchange: str,
    market_type: MarketType | str,
    sources: DataSources | None = None,
) -> datetime | None:
    """Earliest instant any of these pairs has a candle for, or None if no file.

    This is the outer bound of a run: no pair has data before it.
    """
    start, _ = get_data_bounds(
        pairs,
        timeframe,
        data_dir=data_dir,
        exchange=exchange,
        market_type=market_type,
        need_end=False,
        sources=sources,
    )
    return start


def get_data_end_date(
    pairs: list[str],
    timeframe: str,
    *,
    data_dir: Path,
    exchange: str,
    market_type: MarketType | str,
    delisted_after: timedelta | None = None,
    sources: DataSources | None = None,
) -> datetime | None:
    """Latest instant every one of these pairs still has a candle for.

    The minimum of the per-pair last timestamps, not the maximum: past it some
    pair has run out of data, so a run reaching further would silently trade a
    shrinking universe.

    ``delisted_after`` separates a pair that has run out from one that has
    stopped. A pair whose last candle is more than that before the newest
    pair's is taken as delisted and does not bound the end; the run closes it
    out at its last price instead. A pair only a little behind is still being
    stored, and bounds the end as before, so a store updated pair by pair never
    reads as a delisting.

    A crypto series is read as the run will load it, its settled tail trimmed,
    so a contract quoted flat after settlement stops where it stopped trading.
    """
    _, end = get_data_bounds(
        pairs,
        timeframe,
        data_dir=data_dir,
        exchange=exchange,
        market_type=market_type,
        need_start=False,
        delisted_after=delisted_after,
        sources=sources,
    )
    return end


def load_eod_adjustment_factors(
    data_dir: Path, exchange: str, pair: str, *, quality: EquityBarQuality | None = None
) -> pd.DataFrame | None:
    """Load daily adjustment factors (adjusted close / close) from 1d data."""
    eod_path = resolve_data_file(
        pair, "1d", data_dir=data_dir, exchange=exchange, market_type=MarketType.STOCK
    )
    if not eod_path.exists():
        return None
    eod = pd.read_parquet(eod_path)
    report = quality if quality is not None else EquityBarQuality(data_dir, exchange, pair)
    eod = report.filter(eod, "1d")
    if quality is None:
        report.log_summary()
    if eod.empty or "adjusted_close" not in eod.columns:
        return None
    eod["adj_factor"] = eod["adjusted_close"] / eod["close"].replace(0, float("nan"))
    eod["date_key"] = eod["date"].dt.normalize()
    return eod[["date_key", "adj_factor"]]


def apply_adjustment_factors(df: pd.DataFrame, adj_factors: pd.DataFrame) -> pd.DataFrame:
    """Apply daily adjustment factors to intraday OHLC by calendar date."""
    df["date_key"] = df["date"].dt.normalize()
    df = df.merge(adj_factors, on="date_key", how="left")
    df["adj_factor"] = df["adj_factor"].ffill().bfill()
    for col in ["open", "high", "low", "close"]:
        df[col] = df[col] * df["adj_factor"]
    df.drop(columns=["date_key", "adj_factor"], inplace=True)
    return df


def load_stock_data(
    pair: str,
    timeframe: str,
    start_date: datetime,
    end_date: datetime,
    *,
    data_dir: Path,
    exchange: str,
) -> pd.DataFrame:
    """Read an equity candle file, applying split and dividend adjustment."""
    stock_root = data_dir / "stocks"
    parquet_path = resolve_data_file(
        pair, timeframe, data_dir=data_dir, exchange=exchange, market_type=MarketType.STOCK
    )
    quality = EquityBarQuality(data_dir, exchange, pair)
    if parquet_path.exists():
        df = pd.read_parquet(parquet_path)
        if df["date"].dt.tz is None:
            df["date"] = df["date"].dt.tz_localize("UTC")
        df = quality.filter(df, timeframe)
        df = df[(df["date"] >= start_date) & (df["date"] <= end_date)]
        if "adjusted_close" in df.columns:
            # Daily bars carry their own adjustment.
            adj_factor = df["adjusted_close"] / df["close"].replace(0, float("nan"))
            for col in ["open", "high", "low", "close"]:
                df[col] = df[col] * adj_factor
        elif timeframe != "1d" and not df.empty:
            # Intraday bars take the factor from the daily series.
            adj_factors = load_eod_adjustment_factors(data_dir, exchange, pair, quality=quality)
            if adj_factors is not None:
                df = apply_adjustment_factors(df, adj_factors)
        quality.log_summary()
        df = df[["date", "open", "high", "low", "close", "volume"]]
        return df.reset_index(drop=True)

    csv_path = stock_root / f"{pair}-{timeframe}.csv"
    if csv_path.exists():
        df = pd.read_csv(csv_path)
        df["date"] = pd.to_datetime(df["time"], unit="s").dt.tz_localize("UTC")
        df["volume"] = df["Volume"]
        df = quality.filter(df, timeframe)
        quality.log_summary()
        df = df[(df["date"] >= start_date) & (df["date"] <= end_date)]
        df = df[["date", "open", "high", "low", "close", "volume"]]
        return df.reset_index(drop=True)

    logger.warning("Stock data file not found: tried %s and %s", parquet_path, csv_path)
    return pd.DataFrame()


class MissingSeriesError(FileNotFoundError):
    """A strategy asked for a series this run has no file for.

    An empty frame is a legitimate answer -- the series exists and no interval
    of it has ended yet -- so a strategy that handles emptiness by proceeding
    cannot tell it apart from a source that was never there. Answering the two
    the same way lets a run report success with an input silently absent.
    """


def resolve_series_file(
    pair: str,
    timeframe: str,
    kind: str,
    *,
    data_dir: Path,
    exchange: str,
) -> Path:
    """Where one non-price series for a pair lives, in the run's own venue."""

    return _resolve_series_file(
        pair,
        timeframe,
        kind,
        data_dir=data_dir,
        exchange=exchange,
    )


_MACRO_SERIES_DIR = "macro"

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ohlryn.data.macro import MacroSeries, MacroSeriesFrame


def resolve_macro_series_file(series: MacroSeries, *, data_dir: Path) -> Path:
    """Where one published macro series lives, outside every venue.

    The sibling of ``resolve_series_file`` rather than a mode of it. A market
    series is identified by the pair and the venue a run declares; a published
    spread is identified by itself, and there is no exchange whose directory it
    could honestly sit in. Keeping the two resolvers separate means neither has
    to ask which sort of series it was handed, and the market layout is
    reached by exactly the same code as before.
    """

    name = f"{_pair_to_filename(series.series_id)}-{series.cadence}.feather"
    return data_dir / _MACRO_SERIES_DIR / name


def source_macro_series_file(series: MacroSeries, *, data_dir: Path) -> Path:
    """Where one macro series lives in its source's own directory.

    The storage contract's spelling: the source first, as every other source
    is laid out, then ``macro/`` and the code with its cadence.
    """

    name = f"{_pair_to_filename(series.code)}-{series.cadence}.parquet"
    return data_dir / series.source.casefold() / _MACRO_SERIES_DIR / name


def locate_macro_series_file(series: MacroSeries, *, data_dir: Path) -> Path:
    """The file a reader opens for a macro series: the source's own, else the older layout."""

    own = source_macro_series_file(series, data_dir=data_dir)
    if own.is_file():
        return own
    return prefer_parquet(resolve_macro_series_file(series, data_dir=data_dir))


def load_macro_series(
    series: MacroSeries,
    start_date: datetime,
    end_date: datetime,
    *,
    data_dir: Path,
) -> MacroSeriesFrame:
    """Read one macro series bounded to the run window, or fail loudly.

    Answers with the frame rather than its rows. The window bounds observation
    dates; it does not decide what was knowable, and a loader handing back a
    DataFrame would make the reading that skips that question the shortest one
    to write. Asking ``MacroSeriesFrame`` for rows means naming an ``as_of``,
    so the gated read is the one that falls out of the type.

    It is the default, not a wall: ``observations`` is public, and a caller
    that reaches for it gets every row including the unattested
    current-vintage ones floored at their observation date. Bypassing the gate
    has to be written on purpose, which is the whole of what this buys.
    """

    from ohlryn._validation import require_utc_datetime
    from ohlryn.data.macro import MacroSeriesFrame

    start = require_utc_datetime(start_date, "macro series window start")
    end = require_utc_datetime(end_date, "macro series window end")
    file_path = locate_macro_series_file(series, data_dir=data_dir)
    if not file_path.exists():
        raise MissingSeriesError(
            f"macro series {series.series_id} at {series.cadence} was asked for and "
            f"this run has no file for it: {file_path}"
        )

    df = read_table(file_path)
    windowed = df[(df["date"] >= start) & (df["date"] <= end)].reset_index(drop=True)
    return MacroSeriesFrame(series, windowed)


def resolve_instrument_file(pair: str, *, data_dir: Path, exchange: str) -> Path:
    """Where the observed execution constraints for a pair are recorded.

    Answered here beside the candle and series paths so one module keeps saying
    where a pair's files live. Increments belong to the instrument rather than
    to a timeframe, so there is one file per pair rather than one per series,
    and it is line-delimited JSON rather than a frame because what a venue
    publishes differs by venue and is kept verbatim alongside the reading.
    """

    name = f"{_pair_to_filename(pair)}-instrument.jsonl"
    if ":" in pair:
        return data_dir / exchange / _DERIVATIVE_SERIES_DIR / name
    return data_dir / exchange / name


def load_series_data(
    pair: str,
    timeframe: str,
    kind: str,
    start_date: datetime,
    end_date: datetime,
    *,
    data_dir: Path,
    exchange: str,
) -> pd.DataFrame:
    """Read one non-price series bounded to the run window, or fail loudly."""
    file_path = prefer_parquet(
        resolve_series_file(pair, timeframe, kind, data_dir=data_dir, exchange=exchange)
    )
    if not file_path.exists():
        raise MissingSeriesError(
            f"{kind} series for {pair} {timeframe} was asked for and this run has "
            f"no file for it: {file_path}"
        )

    df = read_table(file_path)
    return df[(df["date"] >= start_date) & (df["date"] <= end_date)].reset_index(drop=True)


def load_oi_data(
    pair: str,
    timeframe: str,
    start_date: datetime,
    end_date: datetime,
    *,
    data_dir: Path,
    exchange: str,
) -> pd.DataFrame:
    """Read the open-interest series bounded to the run window."""
    return load_series_data(
        pair, timeframe, "oi", start_date, end_date, data_dir=data_dir, exchange=exchange
    )


def load_taker_volume_data(
    pair: str,
    timeframe: str,
    start_date: datetime,
    end_date: datetime,
    *,
    data_dir: Path,
    exchange: str,
) -> pd.DataFrame:
    """Read the taker-volume series bounded to the run window."""
    return load_series_data(
        pair,
        timeframe,
        "taker_volume",
        start_date,
        end_date,
        data_dir=data_dir,
        exchange=exchange,
    )


class HistoricalDataSource:
    """Run-scoped reader for every series the loop and its strategies consume."""

    def __init__(
        self,
        start_date: datetime,
        end_date: datetime,
        data_dir: Path,
        market_type: MarketType,
        exchange: str,
        pair_session_map: dict[str, str],
        pair_market_map: dict[str, tuple[MarketType, str]] | None = None,
        data_sources: DataSources | None = None,
    ):
        self.start_date = _as_utc(start_date)
        self.end_date = _as_utc(end_date)
        self._data_dir = Path(data_dir)
        self.market_type = market_type
        self.exchange = exchange
        self.dataframes: dict[tuple, pd.DataFrame] = {}
        # Which source is main for a stock's bars and corporate actions. Unset,
        # a stock is read from its one canonical file exactly as before.
        self.data_sources = data_sources
        # What each source-layered view was read from, by "SYMBOL:segment",
        # for the run manifest to say which sources a run used.
        self.input_receipts: dict[str, dict[str, Any]] = {}
        # The signal candles every strategy of the run reads, recording what
        # each was read from beside the other layered views.
        self.signal_candles = StoredSignalCandles(self._data_dir, receipts=self.input_receipts)
        self._dividends: dict[str, DividendHistory] = {}
        self._macro: dict[tuple[str, str], Any] = {}
        # A present input with zero visible rows is different from a missing
        # file. Keep that fact after normalization makes both frames empty.
        self._loaded_candle_files: set[tuple[str, str]] = set()
        self._candle_reader = _HistoricalFrameReader()
        self._canonical_ohlcv_frames: dict[
            tuple[str, str],
            weakref.ReferenceType[pd.DataFrame],
        ] = {}
        self._funding_index: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        self._resume_starts: dict[tuple[str, str], datetime] = {}
        # pair -> (market_type, exchange); a run may span venues.
        self.pair_market_map: dict[str, tuple[MarketType, str]] = pair_market_map or {}
        # Auxiliary series register their source on first read; that registration
        # must not make a later missing OHLC file look like a traded instrument.
        self.traded_pairs = frozenset(self.pair_market_map)
        # pair -> calendar id. Stated by the caller for every pair it will ask
        # about; an unlisted pair would otherwise trade around the clock without
        # anything saying so.
        self.pair_session_map: dict[str, str] = {
            pair: normalize_session_name(calendar_id)
            for pair, calendar_id in pair_session_map.items()
        }

    def load_ohlcv_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        key = (pair, timeframe)
        if key in self.dataframes:
            dataframe = self.dataframes[key]
            start = self._resume_starts.get(key)
            if start is not None and not dataframe.empty and dataframe["date"].iloc[0] < start:
                dataframe = dataframe.loc[dataframe["date"] >= start].copy()
                self.dataframes[key] = dataframe
            canonical_ref = self._canonical_ohlcv_frames.get(key)
            if canonical_ref is None or canonical_ref() is not dataframe:
                dataframe = _canonical_raw_frame(dataframe)
                self.dataframes[key] = dataframe
                self._canonical_ohlcv_frames[key] = weakref.ref(dataframe)
            return dataframe

        pair_mt, pair_ex = self.pair_market_map.get(pair, (self.market_type, self.exchange))
        start = self._resume_starts.get(key, self.start_date)

        if pair_mt == MarketType.CRYPTO:
            dataframe = load_ohlcv_data(
                pair,
                timeframe,
                start,
                self.end_date,
                data_dir=self._data_dir,
                exchange=pair_ex,
            )
        elif self.data_sources is not None:
            dataframe, receipt = load_adjusted_bars(
                self._data_dir,
                pair_ex,
                pair,
                timeframe,
                self.data_sources,
                start=start,
                end=self.end_date,
            )
            if receipt.layers:
                self.input_receipts[f"{pair}:{timeframe}"] = receipt.to_payload()
            else:
                logger.warning(
                    "Stock data file not found in any source layer: %s %s", pair, timeframe
                )
        else:
            dataframe = load_stock_data(
                pair,
                timeframe,
                start,
                self.end_date,
                data_dir=self._data_dir,
                exchange=pair_ex,
            )
        if has_candle_file(
            pair,
            timeframe,
            data_dir=self._data_dir,
            exchange=pair_ex,
            market_type=pair_mt,
            sources=self.data_sources,
        ):
            self._loaded_candle_files.add(key)
        # Apply the pair's calendar profile. A bar spanning [t, t+timeframe) is
        # kept when it overlaps a session at all, so a daily informative bar
        # survives an intraday session filter.
        calendar_id = self.pair_session_map.get(pair, "always_open")
        if calendar_id != "always_open":
            dataframe = filter_calendar_overlaps(
                normalize_ohlcv_dates_for_calendar(dataframe),
                get_calendar(calendar_id),
                parse_timeframe(timeframe),
                open_time_column="date",
            )
        dataframe = _canonical_raw_frame(dataframe)
        self.dataframes[key] = dataframe
        self._canonical_ohlcv_frames[key] = weakref.ref(dataframe)
        return dataframe

    def load_dividends(
        self, symbol: str, *, exchange: str | None = None, signal: SignalCandles | None = None
    ) -> DividendHistory:
        """Every stored version of ``symbol``'s cash dividends, merged across sources.

        A symbol no layer holds is refused rather than answered empty: an empty
        history is a symbol that paid nothing, which is a different fact.

        A symbol the strategy reads as a signal input (``signal``) is read where
        that input is: its market, and its source as the main one -- not the
        run's own market and sources, which may be a venue with no dividends.
        """

        key = (
            symbol
            if signal is None
            else f"signal:{signal.exchange}:{signal.source}:{symbol}:dividends"
        )
        if key in self._dividends:
            return self._dividends[key]
        if signal is None:
            market = (
                exchange or self.pair_market_map.get(symbol, (self.market_type, self.exchange))[1]
            )
            sources = self.data_sources
        else:
            market, sources = signal.exchange, signal_data_sources(signal)
        history, receipt = load_dividend_history(self._data_dir, market, symbol, sources)
        if not receipt.layers:
            raise MissingSeriesError(
                f"dividends for {symbol} were asked for and this run has no file for them "
                f"in any source under {self._data_dir}"
            )
        self.input_receipts[key if signal is not None else f"{symbol}:dividends"] = (
            receipt.to_payload()
        )
        self._dividends[key] = history
        return history

    def load_macro_series(self, series_id: str) -> MacroSeriesFrame:
        """One declared macro series (``SOURCE:CODE:CADENCE``) up to the run's end."""

        import hashlib

        from ohlryn.data.macro import MacroSeries

        key = ("macro", series_id)
        if key in self._macro:
            return self._macro[key]
        source, code, cadence = series_id.split(":")
        series = MacroSeries(source=source, code=code, cadence=cadence)
        # History before the run starts is what a strategy's signals are
        # built from; visibility is ``visible_through``'s, not the window's.
        frame = load_macro_series(
            series, datetime.min.replace(tzinfo=UTC), self.end_date, data_dir=self._data_dir
        )
        path = locate_macro_series_file(series, data_dir=self._data_dir)
        self.input_receipts[f"{series_id}:macro"] = {
            "layers": [
                {
                    "source": source.casefold(),
                    "path": path.relative_to(self._data_dir).as_posix(),
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "rows": len(frame.observations),
                }
            ]
        }
        self._macro[key] = frame
        return frame

    def has_loaded_candle_file(self, pair: str, timeframe: str) -> bool:
        """Whether a real stored candle input was read, even with no visible rows."""
        return (pair, timeframe) in self._loaded_candle_files

    def holds_canonical(self, pair: str, timeframe: str, frame: pd.DataFrame) -> bool:
        """Whether ``frame`` is the very frame this source normalized and validated.

        Identity rather than shape: a loader stood in for this one returns
        frames this source never saw, however canonical they look.
        """

        loaded = self._canonical_ohlcv_frames.get((pair, timeframe))
        return loaded is not None and loaded() is frame

    def candle_fingerprint(self, instrument_id: str, timeframe: str, frame: pd.DataFrame) -> str:
        """Fingerprint the whole loaded frame the point-in-time reader answers from.

        A frame the reader already holds as candles is fingerprinted as held.
        Otherwise the same canonical table the reader would build its candles from
        is fingerprinted column by column -- the same digest, without laying out a
        candle object for each row only to hash it.
        """

        duration = parse_timeframe(timeframe)
        if self.holds_canonical(instrument_id, timeframe, frame):
            # The frame this source loaded, normalized and validated once.
            return DataFrameCandleSource(
                instrument_id, duration, frame, open_time_column="date"
            ).fingerprint()
        if self._candle_reader.has_duration(instrument_id, duration):
            last_open = _as_utc(frame["date"].iloc[-1])
            held = self._candle_reader.read_candles(
                instrument_id, duration, as_of=last_open + duration
            )
            if held is not None:
                return held.fingerprint()
        return DataFrameCandleSource(
            instrument_id,
            duration,
            _canonical_strategy_frame(frame),
            open_time_column="date",
        ).fingerprint()

    def read_candles(
        self,
        instrument_id: str,
        timeframe: timedelta,
        *,
        as_of: datetime,
        limit: int | None = None,
    ) -> CandleFrame | None:
        """Expose the loaded snapshots through the point-in-time contract."""
        if not self._candle_reader.has_duration(instrument_id, timeframe):
            for candidate, cached in self.dataframes.items():
                if (
                    len(candidate) == 2
                    and candidate[0] == instrument_id
                    and parse_timeframe(candidate[1]) == timeframe
                ):
                    self._candle_reader.publish(instrument_id, candidate[1], cached)
                    break
        return self._candle_reader.read_candles(instrument_id, timeframe, as_of=as_of, limit=limit)

    def load_oi_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        return self._load_series(pair, timeframe, "oi")

    def load_taker_volume_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        return self._load_series(pair, timeframe, "taker_volume")

    def _load_series(self, pair: str, timeframe: str, kind: str) -> pd.DataFrame:
        key = (pair, timeframe, kind)
        if key in self.dataframes:
            return self.dataframes[key]

        _pair_mt, pair_ex = self.pair_market_map.get(pair, (self.market_type, self.exchange))
        df = load_series_data(
            pair,
            timeframe,
            kind,
            self.start_date,
            self.end_date,
            data_dir=self._data_dir,
            exchange=pair_ex,
        )
        self.dataframes[key] = df
        return df

    def load_funding_rate(self, pair: str) -> pd.DataFrame:
        """Read the observed 8h funding series used by strategies and accounting."""

        return self._load_series(pair, "8h", "funding_rate")

    def _build_funding_index(self, pair: str) -> tuple[np.ndarray, np.ndarray]:
        """Cache the funding series as arrays so lookup is O(log n) per candle."""
        if pair in self._funding_index:
            return self._funding_index[pair]

        df = self.load_funding_rate(pair)
        if df.empty:
            index = (np.array([], dtype="int64"), np.array([], dtype="float64"))
        else:
            timestamps = pd.DatetimeIndex(df["date"]).as_unit("ns").to_numpy(dtype="int64")
            rates = np.asarray(df["funding_rate"].values)
            index = (timestamps, rates)
        self._funding_index[pair] = index
        return index

    def get_funding_rate(self, pair: str, prev_time: datetime, current_time: datetime) -> float:
        """Sum the 8h funding settlements falling in ``(prev_time, current_time]``.

        This holds at any timeframe: a sub-daily candle only charges when a
        settlement instant falls inside it, and a daily candle sums the three
        settlements it spans.
        """
        timestamps, rates = self._build_funding_index(pair)
        if len(timestamps) == 0:
            return 0.0

        prev_ns = int(prev_time.timestamp() * 1_000_000_000)
        curr_ns = int(current_time.timestamp() * 1_000_000_000)
        left = np.searchsorted(timestamps, prev_ns, side="right")
        right = np.searchsorted(timestamps, curr_ns, side="right")
        if left >= right:
            return 0.0
        return float(rates[left:right].sum())


def _published_by(frame: MacroSeriesFrame, moment: datetime) -> MacroSeriesFrame:
    """Only the observations of ``frame`` published by ``moment``, attested or not."""

    from ohlryn.data.macro import MacroSeriesFrame

    return MacroSeriesFrame(frame.series, frame.visible_through(moment, include_unattested=True))


class StrategyDataProxy:
    """Strategy-scoped data view plus the optional series a strategy may read."""

    def __init__(
        self,
        delegate: HistoricalDataSource,
        calendar: str | None = None,
        source: tuple[MarketType, str] | None = None,
        timeframes: tuple[str, ...] | None = None,
        dividends: tuple[str, ...] = (),
        macro: tuple[str, ...] = (),
        signal_inputs: tuple[SignalInput, ...] = (),
        session_bars_from: str | None = None,
        *,
        signal_at_limit: Callable[[], datetime | None] | None = None,
    ) -> None:
        self._delegate = delegate
        self._source = source
        # The finer candles this strategy's primary candles are built from,
        # one per session of its calendar, and the sessions each instrument's
        # source left incomplete -- which therefore have no candle.
        self._session_bars = (
            None
            if session_bars_from is None or not timeframes
            else (timeframes[0], session_bars_from)
        )
        self.missing_sessions: dict[str, list[date]] = {}
        self._macro = frozenset(macro)
        # Each signal input symbol's declaration: where its dividends are read.
        self._signal_inputs = {
            symbol: declared
            for declared in candle_inputs(signal_inputs)
            for symbol in declared.symbols
        }
        # The dividends the strategy declared: the ones a live run's reference
        # keeps current, so the only ones a simulation may read.
        self._dividends = frozenset(dividends)
        # The sessions this strategy reads. The shared source serves what every
        # strategy on a pair agrees on, so this can only narrow it -- which is
        # what lets two strategies work one instrument's day differently.
        self._calendar = None if calendar is None else normalize_session_name(calendar)
        self._reader = _HistoricalFrameReader()
        self._market_time: datetime | None = None
        self._view = StrategyDataView(
            self._reader,
            clock=lambda: self._market_time or _LATEST_UTC,
            timeframes=timeframes,
            signal_inputs=signal_inputs,
            signal_at_limit=signal_at_limit,
            macro_reader=lambda series_id: self._delegate.load_macro_series(series_id),
            signal_reader=getattr(delegate, "signal_candles", None),
            # A session candle is known at its session's close.
            session_calendars=(
                {}
                if self._session_bars is None or self._calendar is None
                else {self._session_bars[0]: get_calendar(self._calendar)}
            ),
        )
        self._raw_keys: set[tuple[str, str]] = set()
        self._resume_windows: dict[tuple[str, str], tuple[datetime, int]] = {}
        self.dataframes: MutableMapping[tuple[str, str], pd.DataFrame] = _AnalyzedFrameStore(self)

    def _require_source(self, pair: str) -> None:
        """Bind an auxiliary signal pair to this strategy's effective source."""
        if self._source is None:
            return
        previous = self._delegate.pair_market_map.setdefault(pair, self._source)
        if previous != self._source:
            raise ValueError(
                f"instrument {pair!r} has conflicting data sources: {previous} and {self._source}"
            )
        self._delegate.pair_session_map.setdefault(
            pair, "nyse_rth" if self._source[0] is MarketType.STOCK else "always_open"
        )

    @property
    def start_date(self) -> datetime:
        return self._delegate.start_date

    @property
    def end_date(self) -> datetime:
        return self._delegate.end_date

    @property
    def market_type(self) -> MarketType:
        return self._source[0] if self._source is not None else self._delegate.market_type

    @property
    def exchange(self) -> str:
        return self._source[1] if self._source is not None else self._delegate.exchange

    @property
    def signal_data(self) -> SignalData:
        """The declared signal inputs, read as of the engine's active candle."""

        return self._view.signal_data

    def _set_market_time(self, current_time: datetime) -> None:
        """Bound subsequent strategy reads to the engine's active candle."""
        self._market_time = _as_utc(current_time)

    def load_ohlcv_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        """Load shared raw candles through the canonical frame seam."""
        self._view.require_timeframe(timeframe)
        if self._source is not None and pair not in self._delegate.traded_pairs:
            market_type, exchange = self._source
            path = resolve_data_file(
                pair,
                timeframe,
                data_dir=Path(self._delegate._data_dir),
                exchange=exchange,
                market_type=market_type,
            )
            legacy_stock = Path(self._delegate._data_dir) / "stocks" / f"{pair}-{timeframe}.csv"
            stored = has_candle_file(
                pair,
                timeframe,
                data_dir=Path(self._delegate._data_dir),
                exchange=exchange,
                market_type=market_type,
                sources=getattr(self._delegate, "data_sources", None),
            )
            legacy = market_type is MarketType.STOCK and legacy_stock.is_file()
            # The layered reader reads parquet layers only; a delimited-text
            # stock file is the unlayered loader's fallback.
            layered = getattr(self._delegate, "data_sources", None) is not None
            if not stored and not (legacy and not layered):
                raise MissingSeriesError(
                    f"auxiliary candle series for {pair} {timeframe} is missing: {path}"
                )
        self._require_source(pair)
        # The shared source normalizes and validates every frame it loads, once,
        # and that frame is not done again. Anything else -- a frame this proxy
        # reshapes for its own calendar, or one a loader stood in for the
        # source's returned -- is normalized and validated here.
        sessions = self._session_bars is not None and timeframe == self._session_bars[0]
        if sessions:
            assert self._session_bars is not None
            source, _trusted = load_canonical_ohlcv(self._delegate, pair, self._session_bars[1])
            built, missing = session_candles(
                normalize_ohlcv_dates_for_calendar(source.copy()),
                parse_timeframe(self._session_bars[1]),
                get_calendar(cast(str, self._calendar)),
            )
            # Added to, not replaced: a resume reads its window again, and the
            # sessions before it are the checkpoint's to name.
            self.missing_sessions[pair] = sorted({*self.missing_sessions.get(pair, ()), *missing})
            dataframe, trusted = _canonical_raw_frame(built), True
        else:
            dataframe, trusted = load_canonical_ohlcv(self._delegate, pair, timeframe)
        if self._calendar is not None and not sessions:
            narrowed = strategy_calendar_frame(
                dataframe,
                self._calendar,
                self._delegate.pair_session_map.get(pair, "always_open"),
                timeframe,
            )
            if narrowed is not None:
                dataframe, trusted = narrowed, True
        window = self._resume_windows.get((pair, timeframe))
        if window is not None:
            dataframe = dataframe.loc[dataframe["date"] >= window[0]].copy()
        result = self._view.publish_raw(pair, timeframe, dataframe, trusted=trusted)
        self._raw_keys.add((pair, timeframe))
        offset = window[1] if window is not None else 0
        result.index = pd.RangeIndex(offset, offset + len(result))
        return result

    def load_oi_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        self._require_source(pair)
        return self._delegate.load_oi_data(pair, timeframe)

    @property
    def declared_macro(self) -> frozenset[str]:
        """The macro series this strategy declared, which a decision needs observed."""

        return self._macro

    def load_macro_series(self, series_id: str) -> MacroSeriesFrame:
        """The declared macro series; read it as of a moment with ``visible_through``.

        While a candle is being decided on, only the observations published by
        its moment are in the frame, as with dividends.
        """

        if series_id not in self._macro:
            raise ValueError(
                f"macro series {series_id} was not declared; add {series_id!r} to the "
                "strategy's macro so a download prepares it"
            )
        frame = self._delegate.load_macro_series(series_id)
        return frame if self._market_time is None else _published_by(frame, self._market_time)

    def load_dividends(self, symbol: str, *, include_unattested: bool = False) -> DividendHistory:
        """The declared ``symbol``'s dividends as known at the engine's active candle.

        While a candle is being decided on, a version not yet known at its
        moment is not in the history at all. Outside one -- a whole-frame
        analysis pass -- every version is kept with its ``known_at`` and the
        history answers only reads that name their moment (``visible_through``).
        A backtest over vendor history fetched after the fact states
        ``include_unattested`` to read that history from its ex-dates.
        """

        if symbol not in self._dividends:
            raise ValueError(
                f"dividends for {symbol} were not declared; add {symbol!r} to the strategy's "
                "dividends so a live run keeps them current too"
            )
        signal = self._signal_inputs.get(symbol)
        if signal is not None:
            history = self._delegate.load_dividends(symbol, signal=signal)
            return history.known_by(self._market_time, include_unattested=include_unattested)
        if self.market_type is not MarketType.STOCK:
            raise ValueError(
                "dividends are read for a stock strategy's market, or for a symbol it reads "
                "as a signal input"
            )
        history = self._delegate.load_dividends(symbol, exchange=self.exchange)
        return history.known_by(self._market_time, include_unattested=include_unattested)

    def load_taker_volume_data(self, pair: str, timeframe: str) -> pd.DataFrame:
        self._require_source(pair)
        return self._delegate.load_taker_volume_data(pair, timeframe)

    def load_funding_rate(self, pair: str) -> pd.DataFrame:
        self._require_source(pair)
        return self._delegate.load_funding_rate(pair)

    def get_funding_rate(self, pair: str, prev_time: datetime, current_time: datetime) -> float:
        self._require_source(pair)
        return self._delegate.get_funding_rate(pair, prev_time, current_time)

    def publish_analyzed(self, pair: str, timeframe: str, frame: pd.DataFrame) -> None:
        """Publish strategy-owned analyzed state.

        Normalized only when its shape needs it. The candles in it are the ones
        loaded and validated once; the view checks they are still those.
        """
        canonical = (
            _canonical_strategy_frame(frame)
            if _needs_normalization(frame) or not frame.index.is_monotonic_increasing
            else frame
        )
        key = (pair, timeframe)
        if key not in self._raw_keys:
            # A mapping write may precede an explicit raw load.
            self._view.publish_raw(pair, timeframe, canonical)
            self._raw_keys.add(key)
        self._view.publish_analyzed(pair, timeframe, canonical)
        store = self.dataframes
        if not isinstance(store, _AnalyzedFrameStore):
            raise TypeError("strategy analyzed store must be managed by StrategyDataProxy")
        store.store(key, canonical)

    def get_analyzed_dataframe(
        self,
        pair: str,
        timeframe: str,
        current_time: datetime | None = None,
    ) -> pd.DataFrame:
        """Read interval-complete strategy state."""
        return self._view.get_analyzed_dataframe(
            pair,
            timeframe,
            _LATEST_UTC if current_time is None else _as_utc(current_time),
        )

    def analyzed_extent(
        self,
        pair: str,
        timeframe: str,
        current_time: datetime | None,
        opened_by: datetime,
    ) -> tuple[pd.DataFrame, int]:
        """See :meth:`StrategyDataView.analyzed_extent`."""
        return self._view.analyzed_extent(
            pair,
            timeframe,
            _LATEST_UTC if current_time is None else _as_utc(current_time),
            _as_utc(opened_by),
        )

    def get_latest_bar(
        self,
        pair: str,
        timeframe: str,
        current_time: datetime,
    ) -> Mapping[str, Any] | None:
        result = self._view.get_latest_bar(pair, timeframe, _as_utc(current_time))
        if result is not None:
            return _StrategyRow(result)
        # No bar has closed yet. An empty Series answers the callers that ask
        # `bar.empty`; returning None would invert that branch for them.
        return cast(Mapping[str, Any], pd.Series())


__all__ = [
    "HistoricalDataSource",
    "StrategyDataProvider",
    "StrategyDataProxy",
    "MissingSeriesError",
    "load_ohlcv_data",
    "load_oi_data",
    "load_series_data",
    "load_taker_volume_data",
    "load_stock_data",
    "load_eod_adjustment_factors",
    "apply_adjustment_factors",
    "get_data_bounds",
    "get_data_end_date",
    "get_data_start_date",
    "normalize_ohlcv_dates_for_calendar",
    "strategy_calendar_frame",
    "resolve_data_file",
    "has_candle_file",
    "load_macro_series",
    "locate_macro_series_file",
    "resolve_macro_series_file",
    "source_macro_series_file",
    "resolve_series_file",
]

"""The candle files a backtest reads, offered to a live run as a seed.

A live run's history is the same history its research ran on, and a venue that
already published it does not need to publish it again. Reading the local store
first turns a start-up that asks the venue for every instrument's whole window
into one that asks only for what closed since the files were written -- which,
on a fleet sharing one address, is the difference between fitting inside the
venue's budget and being refused by it.

The layout is not restated here. ``resolve_data_file`` owns where a candle file
lives and this asks it, so a store written by acquisition and a store read by a
live run cannot drift apart.
"""

from __future__ import annotations

import logging
import threading
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ohlryn._validation import SpecValidationError
from ohlryn.backtest.engine.data import (
    apply_adjustment_factors,
    load_eod_adjustment_factors,
    resolve_data_file,
)
from ohlryn.backtest.engine.market import MarketType
from ohlryn.calendar import TradingCalendar
from ohlryn.data.candles import CandleFrame
from ohlryn.data.equity_store import DataSources
from ohlryn.data.macro import MacroSeries, MacroSeriesFrame
from ohlryn.data.sources.tabular import (
    NoCandlesOpen,
    load_local_feather_candle_tail,
    load_local_feather_candle_window,
    load_local_tabular_candle_frame,
)
from ohlryn.signal_inputs import SignalCandles

logger = logging.getLogger(__name__)

#: What each market type's candle files are written as, which is the format the
#: backtest loader reads them back in.
_STORAGE_FORMATS = {
    MarketType.STOCK: "parquet",
}
_DEFAULT_STORAGE_FORMAT = "feather"

#: The whole normalized frame of each file a range read has opened, keyed by
#: (path, its stat, instrument, timeframe). Only a file read whole is kept: a
#: feather file is read by the record batches a window needs and kept nowhere,
#: but a parquet file has no such reader, and a console scroll re-reads the
#: same file on every page. This is what stops it re-normalizing a stored
#: file on each one. Bounded to a couple of series resident at a time, LRU by
#: last touch.
_RANGE_FRAME_CACHE: OrderedDict[tuple, CandleFrame] = OrderedDict()
_RANGE_FRAME_CACHE_MAX = 2
#: Several `asyncio.to_thread` workers can call `read_range` at once, as real
#: OS threads -- not coroutines an event loop interleaves on its own, so an
#: `asyncio.Lock` would not serialize them. Guards the whole lookup-load-
#: evict sequence: a miss that is not serialized can have two threads load
#: and insert the same key, and `move_to_end`/`popitem` racing on the same
#: dict is a `KeyError` the route's `except` clause does not expect.
_RANGE_FRAME_CACHE_LOCK = threading.Lock()


#: Each stock series' daily adjustment factors, with the stat of every file
#: they were built from. A refresh asks for them every time and they change
#: only when the reference refresh rewrites one of those files, so a refresh
#: that finds the same stats reuses the table instead of reading and folding
#: the store again on the event loop. LRU, bounded well past a universe.
_FACTOR_CACHE: OrderedDict[tuple, tuple[tuple, pd.DataFrame | None]] = OrderedDict()
_FACTOR_CACHE_MAX = 1024
#: The console's range reads adjust from worker threads; see
#: `_RANGE_FRAME_CACHE_LOCK`.
_FACTOR_CACHE_LOCK = threading.Lock()


def _file_stamp(path: Path) -> tuple[int, int, int, int]:
    status = path.stat()
    return (status.st_dev, status.st_ino, status.st_mtime_ns, status.st_size)


@dataclass(frozen=True, slots=True)
class LocalCandleStore:
    """One declared candle store, read by instrument and timeframe."""

    directory: Path
    exchange: str
    market_type: MarketType
    #: The main sources a stock store is read by. Set, a stock's candles are the
    #: source-layered view, main source first; unset, the one canonical file.
    sources: DataSources | None = None

    def _layered(self, instrument_id: str, label: str) -> Any:
        """The raw rows of every source layer, main source first, or None.

        Raw, as the single file is read: the live bars a venue appends after
        the seed are the prices that traded, and a seed adjusted to the store's
        newest ex-date would meet them with a step at every ex-date that passes
        while the run is up. What a strategy reads is adjusted later, by
        :meth:`adjust`, over the traded bars as a whole.
        """

        from ohlryn.data.equity_store import read_bar_view

        assert self.sources is not None
        frame, receipt = read_bar_view(
            self.directory, self.exchange, instrument_id, label, self.sources
        )
        if not receipt.layers or frame.empty:
            return None
        return frame[["date", "open", "high", "low", "close", "volume"]]

    @property
    def adjusts(self) -> bool:
        """Whether a backtest of this store adjusts the bars it reads: stocks only."""

        return self.market_type is MarketType.STOCK

    def adjust(self, frame: CandleFrame) -> CandleFrame:
        """``frame`` at the adjustment a backtest of this store walks.

        The factor of each bar is the factor of its calendar date in the
        store's daily series -- the same table, applied by the same function,
        as the backtest loader. A bar past the store's newest takes the newest
        factor, which is one until an ex-date the store has not heard of yet.
        Asked again on every read, so an ex-date the reference refresh adds
        while the run is up moves every bar before it, held ones included.

        A series the store never held is returned as it came.
        """

        factors = self._daily_factors(frame.instrument_id)
        if factors is None or factors.empty or len(frame.open_time) == 0:
            return frame
        rows = pd.DataFrame(
            {
                "date": pd.to_datetime(frame.open_time, utc=True),
                **{name: getattr(frame, name) for name in ("open", "high", "low", "close")},
            }
        )
        rows = apply_adjustment_factors(rows, factors)
        # A store whose every row has a zero close has no factor to give; the
        # bar stays as traded rather than becoming a price that is not one.
        columns: dict[str, np.ndarray] = {"volume": frame.volume}
        for name in ("open", "high", "low", "close"):
            adjusted = rows[name].to_numpy(dtype=np.float64)
            columns[name] = np.where(np.isfinite(adjusted), adjusted, getattr(frame, name))
        return CandleFrame.from_columns(
            frame.instrument_id, frame.timeframe, frame.open_time, columns
        )

    def has_factors(self, instrument_id: str) -> bool:
        """Whether :meth:`adjust` would move this series: the store holds its daily factors."""

        factors = self._daily_factors(instrument_id)
        return factors is not None and bool(factors["adj_factor"].notna().any())

    def _daily_factors(self, instrument_id: str) -> pd.DataFrame | None:
        declared = None if self.sources is None else repr(self.sources.to_payload())
        key = (self.directory, self.exchange, declared, instrument_id)
        inputs = self._factor_inputs(instrument_id)
        with _FACTOR_CACHE_LOCK:
            cached = _FACTOR_CACHE.get(key)
            if cached is not None and cached[0] == inputs:
                _FACTOR_CACHE.move_to_end(key)
                return cached[1]
        factors = self._read_daily_factors(instrument_id)
        with _FACTOR_CACHE_LOCK:
            _FACTOR_CACHE[key] = (inputs, factors)
            _FACTOR_CACHE.move_to_end(key)
            while len(_FACTOR_CACHE) > _FACTOR_CACHE_MAX:
                _FACTOR_CACHE.popitem(last=False)
        return factors

    def _factor_inputs(self, instrument_id: str) -> tuple:
        """The stat of every file the factors are read from."""

        if self.sources is None:
            paths = [
                resolve_data_file(
                    instrument_id,
                    "1d",
                    data_dir=self.directory,
                    exchange=self.exchange,
                    market_type=MarketType.STOCK,
                )
            ]
        else:
            from ohlryn.data.equity_store import layer_files

            paths = [
                path
                for segment in ("1d", "splits", "dividends")
                for _source, path in layer_files(
                    self.directory, self.exchange, segment, instrument_id, main=None
                )
            ]
        return tuple((path, _file_stamp(path)) for path in paths if path.is_file())

    def _read_daily_factors(self, instrument_id: str) -> pd.DataFrame | None:
        if self.sources is None:
            return load_eod_adjustment_factors(self.directory, self.exchange, instrument_id)
        from ohlryn.data.equity_store import daily_factors, read_bar_view

        view, receipt = read_bar_view(
            self.directory, self.exchange, instrument_id, "1d", self.sources
        )
        if not receipt.layers or view.empty:
            return None
        factors, _mode, _inputs = daily_factors(
            self.directory, self.exchange, instrument_id, self.sources, view
        )
        return pd.DataFrame({"date_key": view["date"].dt.normalize(), "adj_factor": factors})

    def read(
        self,
        instrument_id: str,
        label: str,
        timeframe: timedelta,
        *,
        last: int | None = None,
        calendar: TradingCalendar | None = None,
    ) -> CandleFrame | None:
        """This instrument's stored candles, or ``None`` when it has no file.

        A missing file is not an error, and neither is one whose every bar the
        calendar drops. A store is a head start, and an
        instrument the store has never seen -- one listed since the files were
        written -- is answered by the venue exactly as it would have been
        without a store at all.

        ``last`` keeps only the newest candles. A store holds years of history
        and a live run declares a window of it; building a candle for every
        stored row only to drop all but the window is what made a start-up
        spend seconds per series.

        ``calendar`` drops the bars the backtest would not load -- the same
        filter, through the same function -- before ``last`` counts. A file
        written around the clock holds the closed intervals too, and cutting
        to ``last`` first left a calendar-bound strategy with whatever the
        filter did not remove from a window it never asked for. A file that
        never held them, or ``always_open``, is untouched.

        A feather file is read from its last record batch backwards, only as
        far as ``last`` needs: a live process that read and normalized the
        whole file to keep its end held the file's decompressed size in memory
        the allocator did not give back.
        """

        if self.sources is not None and self.market_type is MarketType.STOCK:
            from ohlryn.data.sources.tabular import DataFrameCandleSource

            rows = self._layered(instrument_id, label)
            if rows is None:
                return None
            try:
                return DataFrameCandleSource(instrument_id, timeframe, rows).load_candles(
                    last=last, calendar=calendar
                )
            except NoCandlesOpen:
                return None
        path = resolve_data_file(
            instrument_id,
            label,
            data_dir=self.directory,
            exchange=self.exchange,
            market_type=self.market_type,
        )
        if not path.is_file():
            return None
        storage_format = _STORAGE_FORMATS.get(self.market_type, _DEFAULT_STORAGE_FORMAT)
        try:
            if storage_format == "feather" and last is not None and last > 0:
                return load_local_feather_candle_tail(
                    path,
                    instrument_id=instrument_id,
                    timeframe=timeframe,
                    last=last,
                    calendar=calendar,
                )
            return load_local_tabular_candle_frame(
                path,
                storage_format=storage_format,
                instrument_id=instrument_id,
                timeframe=timeframe,
                last=last,
                calendar=calendar,
            )
        except NoCandlesOpen:
            # A file with nothing the calendar opens for has no head start to
            # give, which is what a file the store never had says too.
            return None

    def read_range(
        self,
        instrument_id: str,
        label: str,
        timeframe: timedelta,
        *,
        start: datetime,
        end: datetime,
    ) -> CandleFrame | None:
        """Stored candles with open time in ``[start, end)``, OHLCV only.

        ``None`` is a missing file, an unreadable one (logged, not raised --
        this is a console read off a run's own seed file, not a backtest's
        declared data; one bad or absent file answers an empty window rather
        than a 500), or a window this file simply holds nothing in -- a caller
        reads all three the same way: there is nothing to add from the file.

        A feather file is opened by the record batches the window reaches into
        and nothing else: no frame of the file is kept, so a console scroll
        costs a few batches a page and no memory between pages. A file with no
        batch reader (parquet) is normalized once per (path, stat) and kept
        cached, and a range read slices that cached frame.

        A stock window is adjusted as the strategy's own series is, so the
        chart an operator scrolls back through has no step at a split.
        """

        if self.sources is not None and self.market_type is MarketType.STOCK:
            from ohlryn.data.sources.tabular import DataFrameCandleSource

            try:
                rows = self._layered(instrument_id, label)
                held = (
                    None
                    if rows is None
                    else self.adjust(
                        DataFrameCandleSource(instrument_id, timeframe, rows).load_candles()
                    )
                )
            except (SpecValidationError, OSError, ValueError) as exc:
                logger.warning(
                    "stored candle layers unreadable for %s %s: %s", instrument_id, label, exc
                )
                return None
            return None if held is None else _slice(held, instrument_id, timeframe, start, end)
        path = resolve_data_file(
            instrument_id,
            label,
            data_dir=self.directory,
            exchange=self.exchange,
            market_type=self.market_type,
        )
        if not path.is_file():
            return None
        try:
            stamp = _file_stamp(path)
        except OSError as exc:
            logger.warning("stored candle file unreadable for %s %s: %s", instrument_id, label, exc)
            return None
        storage_format = _STORAGE_FORMATS.get(self.market_type, _DEFAULT_STORAGE_FORMAT)
        if storage_format == "feather":
            try:
                return load_local_feather_candle_window(
                    path,
                    instrument_id=instrument_id,
                    timeframe=timeframe,
                    start=start,
                    end=end,
                )
            except (SpecValidationError, OSError, ValueError) as exc:
                logger.warning(
                    "stored candle file unreadable for %s %s: %s", instrument_id, label, exc
                )
                return None
        key = (path, stamp, instrument_id, timeframe)
        with _RANGE_FRAME_CACHE_LOCK:
            frame = _RANGE_FRAME_CACHE.get(key)
            if frame is None:
                try:
                    frame = load_local_tabular_candle_frame(
                        path,
                        storage_format=storage_format,
                        instrument_id=instrument_id,
                        timeframe=timeframe,
                    )
                except (SpecValidationError, OSError, ValueError) as exc:
                    logger.warning(
                        "stored candle file unreadable for %s %s: %s", instrument_id, label, exc
                    )
                    return None
                _RANGE_FRAME_CACHE[key] = frame
                while len(_RANGE_FRAME_CACHE) > _RANGE_FRAME_CACHE_MAX:
                    _RANGE_FRAME_CACHE.popitem(last=False)
            _RANGE_FRAME_CACHE.move_to_end(key)
        if self.adjusts:
            try:
                frame = self.adjust(frame)
            except (SpecValidationError, OSError, ValueError) as exc:
                logger.warning(
                    "stored candle file unreadable for %s %s: %s", instrument_id, label, exc
                )
                return None
        return _slice(frame, instrument_id, timeframe, start, end)


def _slice(
    frame: CandleFrame, instrument_id: str, timeframe: timedelta, start: datetime, end: datetime
) -> CandleFrame | None:
    start_us = np.datetime64(start.astimezone(UTC).replace(tzinfo=None), "us")
    end_us = np.datetime64(end.astimezone(UTC).replace(tzinfo=None), "us")
    lo = int(np.searchsorted(frame.open_time, start_us, side="left"))
    hi = int(np.searchsorted(frame.open_time, end_us, side="left"))
    if hi <= lo:
        return None
    return CandleFrame.from_columns(
        instrument_id,
        timeframe,
        frame.open_time[lo:hi],
        {name: getattr(frame, name)[lo:hi] for name in ("open", "high", "low", "close", "volume")},
    )


@dataclass(frozen=True, slots=True)
class StoreAuxiliaryReads:
    """The dividends and macro series a live strategy declared, read from its store.

    Read afresh on each call: the reference refresh rewrites these files while
    the bot runs, and a strategy decides on dividends a few times a month.
    """

    store: LocalCandleStore
    dividend_symbols: frozenset[str]
    macro_series: frozenset[str]
    #: The strategy's signal inputs. A declared dividend symbol among them is
    #: read from that input's market and source, as a backtest reads it.
    signal_inputs: tuple[SignalCandles, ...] = ()

    def dividend_view(self, symbol: str) -> tuple[Any, Any]:
        """``symbol``'s dividend history and the layers it was read from, as a run reads it."""

        from ohlryn.data.equity_store import load_dividend_history
        from ohlryn.data.signal_inputs import signal_data_sources

        signal = next((d for d in self.signal_inputs if symbol in d.symbols), None)
        market, sources = (
            (self.store.exchange, self.store.sources)
            if signal is None
            else (signal.exchange, signal_data_sources(signal))
        )
        return load_dividend_history(self.store.directory, market, symbol, sources)

    def dividends(self, symbol: str) -> Any:
        from ohlryn.backtest.engine.data import MissingSeriesError

        history, receipt = self.dividend_view(symbol)
        if not receipt.layers:
            raise MissingSeriesError(
                f"dividends for {symbol} were asked for and the store has no file for them "
                f"in any source under {self.store.directory}"
            )
        return history

    def macro(self, series_id: str) -> MacroSeriesFrame:
        from ohlryn.backtest.engine.data import load_macro_series

        source, code, cadence = series_id.split(":")
        return load_macro_series(
            MacroSeries(source=source, code=code, cadence=cadence),
            datetime.min.replace(tzinfo=UTC),
            datetime.max.replace(tzinfo=UTC),
            data_dir=self.store.directory,
        )


__all__ = ["LocalCandleStore", "StoreAuxiliaryReads"]

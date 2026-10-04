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

from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from ohlryn.backtest.engine.data import resolve_data_file
from ohlryn.backtest.engine.market import MarketType
from ohlryn.calendar import TradingCalendar
from ohlryn.data.candles import CandleFrame
from ohlryn.data.sources.tabular import NoCandlesOpen, load_local_tabular_candle_frame

#: What each market type's candle files are written as, which is the format the
#: backtest loader reads them back in.
_STORAGE_FORMATS = {
    MarketType.STOCK: "parquet",
}
_DEFAULT_STORAGE_FORMAT = "feather"


@dataclass(frozen=True, slots=True)
class LocalCandleStore:
    """One declared candle store, read by instrument and timeframe."""

    directory: Path
    exchange: str
    market_type: MarketType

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
        """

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


__all__ = ["LocalCandleStore"]

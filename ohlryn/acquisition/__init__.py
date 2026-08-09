"""Acquiring public exchange candles into the canonical on-disk layout.

This is the only part of Ohlryn that opens a network connection, so the client
it needs lives behind the optional ``download`` extra. Importing this package
does not require that extra — planning URLs, decoding archives and validating
frames are all pure — and the modules that reach the network raise
:class:`AcquisitionDependencyError` naming what to install.

The layout itself is not restated here. ``resolve_data_file`` already answers
where a pair's candles live for the readers, and this package writes to that
answer.
"""

from ohlryn.acquisition.binance import (
    BINANCE_VENUE,
    BinanceMarket,
    binance_interval,
    download_binance_candles,
    market_for_pair,
    symbol_for_pair,
)
from ohlryn.acquisition.bybit import BYBIT_VENUE, BybitCategory, download_bybit_candles
from ohlryn.acquisition.errors import AcquisitionDependencyError, AcquisitionError
from ohlryn.acquisition.hyperliquid import HYPERLIQUID_VENUE, download_hyperliquid_candles
from ohlryn.acquisition.okx import OKX_VENUE, download_okx_candles
from ohlryn.acquisition.result import CandleAcquisitionResult, UnavailableSegment
from ohlryn.acquisition.store import (
    CANDLE_COLUMNS,
    canonical_candle_frame,
    drop_forming_candles,
    empty_candle_frame,
    find_gaps,
    merge_candles,
    read_stored_candles,
    resolve_candle_destination,
    write_candles,
)
from ohlryn.acquisition.transfer import TransferPolicy

__all__ = [
    "BINANCE_VENUE",
    "BYBIT_VENUE",
    "HYPERLIQUID_VENUE",
    "OKX_VENUE",
    "CANDLE_COLUMNS",
    "AcquisitionDependencyError",
    "AcquisitionError",
    "BinanceMarket",
    "BybitCategory",
    "CandleAcquisitionResult",
    "TransferPolicy",
    "UnavailableSegment",
    "binance_interval",
    "canonical_candle_frame",
    "download_binance_candles",
    "download_bybit_candles",
    "download_hyperliquid_candles",
    "download_okx_candles",
    "drop_forming_candles",
    "empty_candle_frame",
    "find_gaps",
    "market_for_pair",
    "merge_candles",
    "read_stored_candles",
    "resolve_candle_destination",
    "symbol_for_pair",
    "write_candles",
]

"""Acquiring public exchange candles and series into the canonical layout.

This is the only part of Ohlryn that opens a network connection, so the client
it needs lives behind the optional ``download`` extra. Importing this package
does not require that extra — planning URLs, decoding archives and validating
frames are all pure — and the modules that reach the network raise
:class:`AcquisitionDependencyError` naming what to install.

The layout itself is not restated here. ``resolve_data_file`` and
``resolve_series_file`` already answer where readers look, and this package
writes to those answers.
"""

from ohlryn.acquisition.availability import AvailabilityBoundary
from ohlryn.acquisition.binance import (
    BINANCE_VENUE,
    BinanceMarket,
    binance_interval,
    download_binance_candles,
    download_binance_funding_rate,
    download_binance_instruments,
    download_binance_open_interest,
    download_binance_taker_volume,
    market_for_pair,
    symbol_for_pair,
)
from ohlryn.acquisition.bybit import (
    BYBIT_VENUE,
    BybitCategory,
    download_bybit_candles,
    download_bybit_funding_rate,
    download_bybit_instruments,
)
from ohlryn.acquisition.errors import AcquisitionDependencyError, AcquisitionError
from ohlryn.acquisition.hyperliquid import HYPERLIQUID_VENUE, download_hyperliquid_candles
from ohlryn.acquisition.instruments import (
    INSTRUMENT_VALUE_FIELDS,
    InstrumentAcquisitionResult,
    InstrumentSnapshot,
    build_snapshot,
    read_stored_snapshots,
    record_snapshot,
    resolve_instrument_destination,
)
from ohlryn.acquisition.okx import (
    OKX_VENUE,
    download_okx_candles,
    download_okx_funding_rate,
)
from ohlryn.acquisition.result import (
    CandleAcquisitionResult,
    SeriesAcquisitionResult,
    UnavailableSegment,
)
from ohlryn.acquisition.series import (
    canonical_series_frame,
    empty_series_frame,
    merge_series,
    publish_series,
    read_stored_series,
    resolve_series_destination,
    write_series,
)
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
    "INSTRUMENT_VALUE_FIELDS",
    "AcquisitionDependencyError",
    "AcquisitionError",
    "AvailabilityBoundary",
    "BinanceMarket",
    "BybitCategory",
    "CandleAcquisitionResult",
    "InstrumentAcquisitionResult",
    "InstrumentSnapshot",
    "SeriesAcquisitionResult",
    "TransferPolicy",
    "UnavailableSegment",
    "binance_interval",
    "build_snapshot",
    "canonical_candle_frame",
    "canonical_series_frame",
    "download_binance_candles",
    "download_binance_funding_rate",
    "download_binance_instruments",
    "download_binance_open_interest",
    "download_binance_taker_volume",
    "download_bybit_candles",
    "download_bybit_funding_rate",
    "download_bybit_instruments",
    "download_hyperliquid_candles",
    "download_okx_candles",
    "download_okx_funding_rate",
    "drop_forming_candles",
    "empty_candle_frame",
    "empty_series_frame",
    "find_gaps",
    "market_for_pair",
    "merge_candles",
    "merge_series",
    "publish_series",
    "read_stored_candles",
    "read_stored_series",
    "read_stored_snapshots",
    "record_snapshot",
    "resolve_candle_destination",
    "resolve_instrument_destination",
    "resolve_series_destination",
    "symbol_for_pair",
    "write_candles",
    "write_series",
]

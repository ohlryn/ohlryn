"""Acquiring public exchange candles and series into the canonical layout.

The HTTP client is included in a normal Ohlryn install. Importing this package
does not load it — planning URLs, decoding archives and validating frames are
all pure — and the modules that reach the network raise
:class:`AcquisitionDependencyError` if an incomplete installation needs repair.

The layout itself is not restated here. ``resolve_data_file`` and
``resolve_series_file`` already answer where readers look, and this package
writes to those answers.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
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
        download_binance_universe_metadata,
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
    "download_binance_universe_metadata",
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

_SOURCE_MODULES = {
    "BINANCE_VENUE": "ohlryn.acquisition.binance",
    "BYBIT_VENUE": "ohlryn.acquisition.bybit",
    "HYPERLIQUID_VENUE": "ohlryn.acquisition.hyperliquid",
    "OKX_VENUE": "ohlryn.acquisition.okx",
    "CANDLE_COLUMNS": "ohlryn.acquisition.store",
    "INSTRUMENT_VALUE_FIELDS": "ohlryn.acquisition.instruments",
    "AcquisitionDependencyError": "ohlryn.acquisition.errors",
    "AcquisitionError": "ohlryn.acquisition.errors",
    "AvailabilityBoundary": "ohlryn.acquisition.availability",
    "BinanceMarket": "ohlryn.acquisition.binance",
    "BybitCategory": "ohlryn.acquisition.bybit",
    "CandleAcquisitionResult": "ohlryn.acquisition.result",
    "InstrumentAcquisitionResult": "ohlryn.acquisition.instruments",
    "InstrumentSnapshot": "ohlryn.acquisition.instruments",
    "SeriesAcquisitionResult": "ohlryn.acquisition.result",
    "TransferPolicy": "ohlryn.acquisition.transfer",
    "UnavailableSegment": "ohlryn.acquisition.result",
    "binance_interval": "ohlryn.acquisition.binance",
    "build_snapshot": "ohlryn.acquisition.instruments",
    "canonical_candle_frame": "ohlryn.acquisition.store",
    "canonical_series_frame": "ohlryn.acquisition.series",
    "download_binance_candles": "ohlryn.acquisition.binance",
    "download_binance_funding_rate": "ohlryn.acquisition.binance",
    "download_binance_instruments": "ohlryn.acquisition.binance",
    "download_binance_open_interest": "ohlryn.acquisition.binance",
    "download_binance_taker_volume": "ohlryn.acquisition.binance",
    "download_binance_universe_metadata": "ohlryn.acquisition.binance",
    "download_bybit_candles": "ohlryn.acquisition.bybit",
    "download_bybit_funding_rate": "ohlryn.acquisition.bybit",
    "download_bybit_instruments": "ohlryn.acquisition.bybit",
    "download_hyperliquid_candles": "ohlryn.acquisition.hyperliquid",
    "download_okx_candles": "ohlryn.acquisition.okx",
    "download_okx_funding_rate": "ohlryn.acquisition.okx",
    "drop_forming_candles": "ohlryn.acquisition.store",
    "empty_candle_frame": "ohlryn.acquisition.store",
    "empty_series_frame": "ohlryn.acquisition.series",
    "find_gaps": "ohlryn.acquisition.store",
    "market_for_pair": "ohlryn.acquisition.binance",
    "merge_candles": "ohlryn.acquisition.store",
    "merge_series": "ohlryn.acquisition.series",
    "publish_series": "ohlryn.acquisition.series",
    "read_stored_candles": "ohlryn.acquisition.store",
    "read_stored_series": "ohlryn.acquisition.series",
    "read_stored_snapshots": "ohlryn.acquisition.instruments",
    "record_snapshot": "ohlryn.acquisition.instruments",
    "resolve_candle_destination": "ohlryn.acquisition.store",
    "resolve_instrument_destination": "ohlryn.acquisition.instruments",
    "resolve_series_destination": "ohlryn.acquisition.series",
    "symbol_for_pair": "ohlryn.acquisition.binance",
    "write_candles": "ohlryn.acquisition.store",
    "write_series": "ohlryn.acquisition.series",
}


def __getattr__(name: str) -> Any:
    module_name = _SOURCE_MODULES.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))

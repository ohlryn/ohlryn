"""Binance USDⓈ-M futures: account and order access, and the streams beside it."""

from __future__ import annotations

from ohlryn.live.exchange.binance._rest import (
    MAX_QUERY_WINDOW_MS,
    BinanceFuturesClient,
    require_aiohttp,
    require_requests,
)
from ohlryn.live.exchange.binance._stream import BinanceStreamManager

__all__ = [
    "MAX_QUERY_WINDOW_MS",
    "BinanceFuturesClient",
    "BinanceStreamManager",
    "require_aiohttp",
    "require_requests",
]

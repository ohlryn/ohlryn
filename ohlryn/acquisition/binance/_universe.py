"""Binance historical symbol identities from public archives plus exchange metadata.

Archive members survive current listing status. Current metadata only adds new
symbols and distinguishes other contract products from ordinary perpetuals.
"""

from typing import Any
from xml.etree import ElementTree as ET

from ohlryn.acquisition.binance._instruments import (
    FUTURES_EXCHANGE_INFO_URL,
    SPOT_EXCHANGE_INFO_URL,
    read_exchange_info,
)
from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.acquisition.transfer import TransferPolicy, fetch, open_client

ARCHIVE_LIST_URL = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"
_NS = "{http://s3.amazonaws.com/doc/2006-03-01/}"


def historical_binance_pairs(
    *,
    quote: str = "USDT",
    market_type: str = "perpetual",
    policy: TransferPolicy | None = None,
    client: Any = None,
) -> tuple[str, ...]:
    """List historical and new USDT/USDC perpetuals, or spot for a named quote."""
    if market_type not in {"spot", "perpetual"}:
        raise AcquisitionError("--market-type must be spot or perpetual")
    if (
        not isinstance(quote, str)
        or not quote.isascii()
        or not quote.isalnum()
        or quote != quote.upper()
    ):
        raise AcquisitionError("--quote must be an uppercase currency code")
    if market_type == "perpetual" and quote not in {"USDT", "USDC"}:
        raise AcquisitionError("perpetual --all supports USDT/USDC settlement only")
    transfer = policy or TransferPolicy()
    session = open_client(transfer) if client is None else client
    symbols: set[str] = set()
    try:
        segment = "spot" if market_type == "spot" else "futures/um"
        for cadence in ("daily", "monthly"):
            prefix = f"data/{segment}/{cadence}/klines/"
            token = None
            seen: set[str] = set()
            while True:
                params = {"list-type": "2", "prefix": prefix, "delimiter": "/"}
                if token is not None:
                    params["continuation-token"] = token
                body = fetch(
                    session,
                    ARCHIVE_LIST_URL,
                    params=params,
                    policy=transfer,
                    absent_statuses=frozenset(),
                )
                try:
                    root = ET.fromstring(body or b"")
                except ET.ParseError as exc:
                    raise AcquisitionError(
                        "Binance historical symbol list is not valid XML"
                    ) from exc
                if root.tag != f"{_NS}ListBucketResult":
                    raise AcquisitionError("Binance historical symbol list has an unexpected root")
                for element in root.findall(f"{_NS}CommonPrefixes/{_NS}Prefix"):
                    value = element.text or ""
                    if not value.startswith(prefix) or not value.endswith("/"):
                        raise AcquisitionError("Binance historical symbol prefix is malformed")
                    symbol = value[len(prefix) : -1]
                    if not symbol or "/" in symbol:
                        raise AcquisitionError("Binance historical symbol prefix is ambiguous")
                    if symbol.endswith(quote) and len(symbol) > len(quote):
                        symbols.add(symbol)
                truncated = root.findtext(f"{_NS}IsTruncated")
                if truncated not in {"true", "false"}:
                    raise AcquisitionError("Binance historical symbol list requires IsTruncated")
                if truncated == "false":
                    break
                token = root.findtext(f"{_NS}NextContinuationToken")
                if not token or token in seen:
                    raise AcquisitionError("Binance historical symbol pagination stalled")
                seen.add(token)
        url = SPOT_EXCHANGE_INFO_URL if market_type == "spot" else FUTURES_EXCHANGE_INFO_URL
        metadata = read_exchange_info(session, url=url, symbol=None, policy=transfer)
        for item in metadata["symbols"]:
            if not isinstance(item, dict) or item.get("quoteAsset") != quote:
                continue
            symbol = str(item["symbol"]) if type(item.get("symbol")) is str else ""
            if not symbol:
                raise AcquisitionError("Binance symbol metadata requires symbol text")
            if market_type == "perpetual" and item.get("contractType") != "PERPETUAL":
                if item.get("contractType") in {
                    "TRADIFI_PERPETUAL",
                    "CURRENT_QUARTER",
                    "NEXT_QUARTER",
                }:
                    symbols.discard(symbol)
                continue
            if item.get("status") != "TRADING":
                continue
            base = item.get("baseAsset")
            if not isinstance(base, str) or symbol != base + quote:
                raise AcquisitionError(
                    f"Binance symbol metadata conflicts with base/quote: {symbol}"
                )
            if market_type == "perpetual" and item.get("marginAsset") != quote:
                raise AcquisitionError(
                    f"Binance symbol metadata has conflicting settlement: {symbol}"
                )
            symbols.add(symbol)
        pairs = tuple(
            sorted(
                f"{symbol[: -len(quote)]}/{quote}"
                + (f":{quote}" if market_type == "perpetual" else "")
                for symbol in symbols
            )
        )
        if not pairs:
            raise AcquisitionError(
                f"Binance historical list matched no {quote} {market_type} instruments"
            )
        return pairs
    finally:
        if client is None:
            session.close()

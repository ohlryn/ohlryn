"""Reading Binance's published execution constraints for one instrument.

The two markets answer the same question with different words, and every
difference below fails by producing ``None`` rather than by raising. Measured
against the live endpoints on 2026-08-13:

- **The minimum order value has two spellings.** Spot publishes a ``NOTIONAL``
  filter carrying ``minNotional``; USDⓈ-M publishes a ``MIN_NOTIONAL`` filter
  carrying ``notional``. Reading one spelling for both markets loses the value
  on the other and looks exactly like a venue that publishes no minimum. The
  older spot ``MIN_NOTIONAL`` filter is still documented and still read.
- **``symbol`` is honoured on spot and ignored on USDⓈ-M.** A filtered spot
  response is 5 KB; the futures response is every one of its 865 symbols and
  1.07 MB whether or not a symbol was named. So the futures response is fetched
  once and shared, and the instrument is selected from it here.
- **Precision is not increment.** The published futures documentation says of
  ``pricePrecision``: "please do not use it as tickSize", and the capture shows
  why — two declared decimals against a ``0.10`` tick. Only the filters are read.

Neither market publishes a contract multiplier, so neither gets one invented.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Final

from ohlryn.acquisition.errors import AcquisitionError
from ohlryn.acquisition.instruments import InstrumentSnapshot, build_snapshot
from ohlryn.acquisition.transfer import TransferPolicy, fetch

SPOT_EXCHANGE_INFO_URL: Final = "https://api.binance.com/api/v3/exchangeInfo"
FUTURES_EXCHANGE_INFO_URL: Final = "https://fapi.binance.com/fapi/v1/exchangeInfo"

_SPOT_ABSENT: Final = {
    "settlement_currency": ("the spot exchangeInfo symbol entry publishes no settlement currency"),
    "contract_multiplier": ("the spot exchangeInfo symbol entry publishes no contract multiplier"),
}
_FUTURES_ABSENT: Final = {
    "contract_multiplier": (
        "/fapi/v1/exchangeInfo publishes no contract multiplier for USDⓈ-M symbols"
    ),
}


def read_exchange_info(
    client: Any,
    *,
    url: str,
    symbol: str | None,
    policy: TransferPolicy,
) -> Mapping[str, Any]:
    """Read one exchange-information response.

    ``symbol`` is passed only where it is honoured; naming it where it is
    ignored would suggest the response is about that instrument alone.
    """

    body = fetch(
        client,
        url,
        policy=policy,
        params=None if symbol is None else {"symbol": symbol},
        # Exchange information has no notion of an absent resource: a 404 here
        # is a fault, not "this instrument was never published".
        absent_statuses=frozenset(),
    )
    if body is None:  # pragma: no cover - unreachable while absent_statuses is empty
        raise AcquisitionError(f"Binance returned no exchange information from {url}")
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise AcquisitionError(f"Binance exchange information from {url} is not JSON") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("symbols"), list):
        raise AcquisitionError(f"Binance exchange information from {url} carries no symbol list")
    return payload


def select_entry(
    payload: Mapping[str, Any],
    *,
    symbol: str,
    market: str,
) -> Mapping[str, Any]:
    """The one symbol's entry, or the reason there is none."""

    for entry in payload["symbols"]:
        if isinstance(entry, dict) and entry.get("symbol") == symbol:
            return entry
    raise AcquisitionError(f"Binance {market} exchange information does not list {symbol}")


def normalize_instrument(
    entry: Mapping[str, Any],
    *,
    market: str,
    symbol: str,
    pair: str,
    observed_at: datetime,
    spot: bool,
) -> InstrumentSnapshot:
    """Read one symbol entry into a snapshot, or say what it does not carry."""

    price = _filter_value(entry, "PRICE_FILTER", "tickSize")
    lot = _filter(entry, "LOT_SIZE")
    notional = _spot_notional(entry) if spot else _filter_value(entry, "MIN_NOTIONAL", "notional")
    settlement = None if spot else _text(entry.get("marginAsset"))
    values: dict[str, str | None] = {
        "price_increment": price,
        "quantity_increment": None if lot is None else _text(lot.get("stepSize")),
        "min_quantity": None if lot is None else _text(lot.get("minQty")),
        "min_notional": notional,
        "settlement_currency": settlement,
        "contract_multiplier": None,
    }
    unavailable = dict(_SPOT_ABSENT if spot else _FUTURES_ABSENT)
    if values["min_notional"] is None:
        unavailable["min_notional"] = f"this {market} symbol entry publishes no minimum notional"
    if values["min_quantity"] is None:
        unavailable["min_quantity"] = f"this {market} symbol entry publishes no LOT_SIZE minimum"
    if not spot and settlement is None:
        unavailable["settlement_currency"] = "this symbol entry publishes no marginAsset"
    return build_snapshot(
        source="binance",
        market=market,
        symbol=symbol,
        pair=pair,
        observed_at=observed_at,
        payload=entry,
        values=values,
        unavailable=unavailable,
    )


def _spot_notional(entry: Mapping[str, Any]) -> str | None:
    """The minimum order value, under whichever filter this symbol carries."""

    current = _filter_value(entry, "NOTIONAL", "minNotional")
    return current if current is not None else _filter_value(entry, "MIN_NOTIONAL", "minNotional")


def _filter(entry: Mapping[str, Any], filter_type: str) -> Mapping[str, Any] | None:
    filters = entry.get("filters")
    if not isinstance(filters, list):
        return None
    for item in filters:
        if isinstance(item, dict) and item.get("filterType") == filter_type:
            return item
    return None


def _filter_value(entry: Mapping[str, Any], filter_type: str, name: str) -> str | None:
    published = _filter(entry, filter_type)
    return None if published is None else _text(published.get(name))


def _text(value: Any) -> str | None:
    """Keep a published string exactly as published, and refuse anything else.

    A number here would mean the endpoint changed shape. Coercing it would store
    a rounded value under the same contract that promises the exchange's own
    digits, so it is left absent and reported instead.
    """

    return value if type(value) is str and value else None


__all__ = [
    "FUTURES_EXCHANGE_INFO_URL",
    "SPOT_EXCHANGE_INFO_URL",
    "normalize_instrument",
    "read_exchange_info",
    "select_entry",
]

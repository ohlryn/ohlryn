"""Captured Binance responses, replayed without a network or a credential.

Every payload here is shaped from the published response schemas as of
2026-08-18, trimmed to the few rows a parser has to survive, and carries only
invented identifiers. No API key, account number or captured private payload is
in this tree, and nothing in this file can reach the exchange.

The double stands in for the ``aiohttp`` session rather than for the client's
own request method, so a test exercises signing, retry, error mapping and the
rate-limit header bookkeeping instead of skipping past them.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qsl

from ohlryn.live import Secret
from ohlryn.live.exchange.binance import BinanceFuturesClient


class FakeResponse:
    """One canned HTTP answer, usable as an async context manager."""

    def __init__(
        self,
        payload: Any,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self._payload = payload
        self.status = status
        self.headers = headers or {}

    @property
    def ok(self) -> bool:
        return self.status < 400

    async def read(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None


class FakeSession:
    """Answers each request from a queue and remembers what was asked.

    A queue rather than a router: the order a connector makes its calls in is
    part of the behavior under test — an order read followed by a fill read is
    not the same as the reverse.
    """

    def __init__(self, responses: list[FakeResponse]) -> None:
        self._responses = list(responses)
        self.requests: list[dict[str, Any]] = []
        self.closed = False

    def request(self, method: str, url: str, params: Any = None, **kwargs: Any) -> FakeResponse:
        url_text = str(url)
        if params is None and "?" in url_text:
            base_url, raw_query = url_text.split("?", 1)
            parsed_params = {
                key: int(value) if value.isdecimal() else value
                for key, value in parse_qsl(raw_query, keep_blank_values=True)
            }
        else:
            base_url = url_text
            raw_query = ""
            parsed_params = dict(params or {})
        self.requests.append(
            {
                "method": method,
                "url": base_url,
                "raw_query": raw_query,
                "params": parsed_params,
            }
        )
        if not self._responses:
            raise AssertionError(f"unexpected extra request: {method} {url}")
        return self._responses.pop(0)

    async def close(self) -> None:
        self.closed = True

    # -- reading what was asked -------------------------------------------

    def params_at(self, index: int) -> dict[str, Any]:
        return self.requests[index]["params"]

    def endpoints(self) -> list[str]:
        return [r["url"].split("fapi")[-1] for r in self.requests]

    @property
    def remaining(self) -> int:
        return len(self._responses)


def client_with(*responses: FakeResponse | Any) -> tuple[BinanceFuturesClient, FakeSession]:
    """A credential-injected client wired to a replaying session.

    The credentials are obvious fakes; they exist because signing is part of
    the path under test, not because anything authenticates.
    """

    session = FakeSession(
        [r if isinstance(r, FakeResponse) else FakeResponse(r) for r in responses]
    )
    client = BinanceFuturesClient(api_key=Secret("test-key"), secret_key=Secret("test-secret"))
    client.async_session = session
    return client, session


def error(code: int, message: str = "refused", status: int = 400) -> FakeResponse:
    """A refusal in the venue's error envelope."""

    return FakeResponse({"code": code, "msg": message}, status=status)


# ---------------------------------------------------------------------------
# Payload builders — each names the trait it exists to pin
# ---------------------------------------------------------------------------


def position_row(
    *,
    symbol: str = "BTCUSDT",
    position_amt: str = "1.0",
    entry_price: str = "20000",
    mark_price: str = "25000",
    notional: str = "25000",
    position_initial_margin: str = "2500",
    maint_margin: str = "100",
    unrealized: str = "5000",
    position_side: str = "BOTH",
) -> dict[str, str]:
    """A ``/fapi/v3/positionRisk`` row.

    The default is deliberately a position whose mark has moved away from its
    entry, because that is the only case where mark-based and entry-based
    margin differ.
    """

    return {
        "symbol": symbol,
        "positionAmt": position_amt,
        "entryPrice": entry_price,
        "markPrice": mark_price,
        "notional": notional,
        "positionInitialMargin": position_initial_margin,
        "maintMargin": maint_margin,
        "unRealizedProfit": unrealized,
        "positionSide": position_side,
    }


def order_row(
    *,
    order_id: str = "1",
    status: str = "FILLED",
    executed_qty: str = "1.0",
    avg_price: str = "0",
    cum_quote: str = "0",
    **overrides: Any,
) -> dict[str, Any]:
    """A REST order row.

    ``avgPrice`` and ``cumQuote`` default to zero: an acknowledgement that
    reports a filled order without its fill figures is the case the enrichment
    path exists for.
    """

    row = {
        "orderId": order_id,
        "clientOrderId": f"client-{order_id}",
        "symbol": "BTCUSDT",
        "status": status,
        "type": "LIMIT",
        "side": "BUY",
        "positionSide": "BOTH",
        "price": "20000",
        "avgPrice": avg_price,
        "origQty": "1.0",
        "executedQty": executed_qty,
        "cumQuote": cum_quote,
        "timeInForce": "GTC",
        "updateTime": 1_700_000_000_000,
    }
    row.update(overrides)
    return row


def user_trade(
    *,
    trade_id: int = 1,
    order_id: str = "1",
    price: str = "20000",
    qty: str = "0.5",
    commission: str = "0.4",
    **overrides: Any,
) -> dict[str, Any]:
    """A ``userTrades`` row, including the fields added on 2026-08-05.

    ``pair``, ``baseQty`` and ``marginAsset`` are present because they were
    added to this response after the connector was written; a parser that
    breaks on an unknown key would break on a live account today.
    """

    row = {
        "id": trade_id,
        "orderId": order_id,
        "symbol": "BTCUSDT",
        "price": price,
        "qty": qty,
        "quoteQty": str(float(price) * float(qty)),
        "commission": commission,
        "commissionAsset": "USDT",
        "realizedPnl": "0",
        "side": "BUY",
        "positionSide": "BOTH",
        "maker": False,
        "time": 1_700_000_000_000,
        "pair": "BTCUSDT",
        "baseQty": qty,
        "marginAsset": "USDT",
    }
    row.update(overrides)
    return row


def funding_income(
    *, income: str = "1.5", symbol: str = "BTCUSDT", time_ms: int = 1_700_000_000_000
) -> dict[str, Any]:
    """A ``/fapi/v1/income`` funding row, signed the way the venue signs it."""

    return {
        "symbol": symbol,
        "incomeType": "FUNDING_FEE",
        "income": income,
        "asset": "USDT",
        "time": time_ms,
        "tranId": f"tran-{symbol}-{time_ms}",
        "tradeId": "",
    }


def exchange_info(
    *,
    symbol: str = "BTCUSDT",
    tick_size: str = "0.10",
    step_size: str = "0.001",
    min_qty: str = "0.001",
    min_notional: str | None = "5",
    status: str = "TRADING",
    contract_type: str = "PERPETUAL",
) -> dict[str, Any]:
    """An ``exchangeInfo`` payload with the three filters that are read."""

    filters: list[dict[str, str]] = [
        {"filterType": "LOT_SIZE", "stepSize": step_size, "minQty": min_qty},
        {"filterType": "PRICE_FILTER", "tickSize": tick_size},
    ]
    if min_notional is not None:
        filters.append({"filterType": "MIN_NOTIONAL", "notional": min_notional})
    return {
        "symbols": [
            {
                "symbol": symbol,
                "status": status,
                "contractType": contract_type,
                "filters": filters,
            }
        ]
    }


def order_trade_update(**order_overrides: Any) -> dict[str, Any]:
    """An ``ORDER_TRADE_UPDATE`` event with no commission fields.

    A new or cancelled order carries no fee, and the venue omits ``n`` and
    ``N`` entirely rather than sending zero — so the default here omits them.
    """

    order: dict[str, Any] = {
        "s": "BTCUSDT",
        "c": "client-1",
        "S": "BUY",
        "o": "LIMIT",
        "f": "GTC",
        "q": "1.0",
        "p": "20000",
        "ap": "0",
        "x": "NEW",
        "X": "NEW",
        "i": 1,
        "l": "0",
        "z": "0",
        "L": "0",
        "T": 1_700_000_000_000,
    }
    order.update(order_overrides)
    return {"e": "ORDER_TRADE_UPDATE", "o": order}


class FakeSyncResponse:
    """A canned blocking HTTP answer, in the shape ``requests`` returns."""

    def __init__(self, payload: Any, *, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    @property
    def ok(self) -> bool:
        return self.status_code < 400

    @property
    def content(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")

    @property
    def text(self) -> str:
        return json.dumps(self._payload)


class FakeSyncSession:
    """The blocking session used only to bootstrap instrument constraints."""

    def __init__(self, responses: list[FakeSyncResponse]) -> None:
        self._responses = list(responses)
        self.requests: list[dict[str, Any]] = []
        self.headers: dict[str, str] = {}
        self.closed = False

    def request(self, method: str, url: str, params: Any = None, **kwargs: Any):
        self.requests.append({"method": method, "url": url, "params": dict(params or {})})
        if not self._responses:
            raise AssertionError(f"unexpected extra sync request: {method} {url}")
        return self._responses.pop(0)

    def close(self) -> None:
        self.closed = True


def with_instruments(client: BinanceFuturesClient, payload: Any) -> BinanceFuturesClient:
    """Load instrument constraints into ``client`` from a canned payload."""

    client._session = FakeSyncSession([FakeSyncResponse(payload)])
    client._load_exchange_info()
    return client

"""A connector built without credentials reads the public market and signs nothing.

This is what a paper run is built on, so it is checked at the transport: no
request carries an API key, a signed request is refused before anything is
sent, and starting the connector reads only what the market publishes.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from _bybit_fixtures import FakeResponse, FakeSession, FakeSyncResponse, FakeSyncSession, ok

from ohlryn.live import (
    BinanceFuturesClient,
    BybitFuturesClient,
    CredentialsNotGiven,
    FundingRate,
    Secret,
    UnsupportedOperation,
)

_EXCHANGE_INFO = {
    "rateLimits": [],
    "symbols": [
        {
            "symbol": "BTCUSDT",
            "filters": [
                {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                {"filterType": "PRICE_FILTER", "tickSize": "0.10"},
                {"filterType": "MIN_NOTIONAL", "notional": "100"},
            ],
        }
    ],
}


@pytest.mark.parametrize("client_type", [BinanceFuturesClient, BybitFuturesClient])
def test_keys_are_given_together_or_not_at_all(client_type: type) -> None:
    with pytest.raises(TypeError, match="together"):
        client_type(api_key=Secret("k"))
    assert client_type().public_only
    assert not client_type(api_key=Secret("k"), secret_key=Secret("s")).public_only


async def test_a_public_binance_client_starts_on_the_public_market_alone() -> None:
    client = BinanceFuturesClient()
    session = FakeSession([FakeResponse({"serverTime": 1_700_000_000_000})])
    client.async_session = session
    client._session = FakeSyncSession([FakeSyncResponse(_EXCHANGE_INFO)])

    await client.initialize()

    # 서버 시각과 거래 규칙 두 번뿐이다. 계정의 주문 한도(서명 요청)는 묻지 않는다.
    assert [request["url"] for request in session.requests] == [
        "https://fapi.binance.com/fapi/v1/time"
    ]
    assert [request["url"] for request in client._session.requests] == [
        "https://fapi.binance.com/fapi/v1/exchangeInfo"
    ]
    assert client.rate_limiter is None
    assert "X-MBX-APIKEY" not in client._headers()
    assert client.get_min_order_quantity("BTC/USDT:USDT") == 0.001


async def test_a_public_binance_client_refuses_to_sign_before_sending() -> None:
    client = BinanceFuturesClient()
    session = FakeSession([])
    client.async_session = session
    client.precisions = {
        "BTCUSDT": {
            "quantity_step": "0.001",
            "price_tick": "0.1",
            "min_qty": "0.001",
            "min_notional": "5",
        }
    }

    with pytest.raises(CredentialsNotGiven):
        await client.create_order("BTC/USDT:USDT", "BUY", "MARKET", 0.01)
    with pytest.raises(CredentialsNotGiven):
        await client.get_balance()
    with pytest.raises(UnsupportedOperation, match="without credentials"):
        client.order_stream()
    # 최대 레버리지는 계정 조회라, 키가 없으면 「모름」이다.
    assert await client.get_max_leverage("BTC/USDT:USDT") is None
    assert session.requests == []


async def test_a_public_bybit_client_refuses_to_sign_before_sending() -> None:
    client = BybitFuturesClient()
    session = FakeSession([])
    client.async_session = session

    with pytest.raises(CredentialsNotGiven):
        await client.get_positions()
    with pytest.raises(UnsupportedOperation, match="without credentials"):
        client.order_stream()
    assert session.requests == []


async def test_binance_settled_funding_is_read_from_the_public_history() -> None:
    client = BinanceFuturesClient()
    session = FakeSession(
        [
            FakeResponse(
                [
                    {
                        "symbol": "BTCUSDT",
                        "fundingTime": 1_700_000_000_000,
                        "fundingRate": "0.00010000",
                        "markPrice": "35000.5",
                    },
                    {
                        "symbol": "BTCUSDT",
                        "fundingTime": 1_700_028_800_000,
                        "fundingRate": "-0.00005000",
                        "markPrice": "",
                    },
                ]
            )
        ]
    )
    client.async_session = session

    rates = await client.get_funding_rates(
        "BTC/USDT:USDT",
        datetime(2023, 11, 14, tzinfo=UTC),
        datetime(2023, 11, 16, tzinfo=UTC),
    )

    assert rates == [
        FundingRate("BTCUSDT", 0.0001, datetime.fromtimestamp(1_700_000_000, tz=UTC), 35000.5),
        FundingRate("BTCUSDT", -0.00005, datetime.fromtimestamp(1_700_028_800, tz=UTC), None),
    ]
    (request,) = session.requests
    assert request["url"] == "https://fapi.binance.com/fapi/v1/fundingRate"
    assert "signature" not in request["params"]


async def test_bybit_settled_funding_is_read_oldest_first_from_the_public_history() -> None:
    client = BybitFuturesClient()
    session = FakeSession(
        [
            ok(
                {
                    "list": [
                        {
                            "symbol": "BTCUSDT",
                            "fundingRate": "-0.0001",
                            "fundingRateTimestamp": "1700028800000",
                        },
                        {
                            "symbol": "BTCUSDT",
                            "fundingRate": "0.0002",
                            "fundingRateTimestamp": "1700000000000",
                        },
                    ]
                }
            )
        ]
    )
    client.async_session = session

    rates = await client.get_funding_rates(
        "BTCUSDT", datetime(2023, 11, 14, tzinfo=UTC), datetime(2023, 11, 16, tzinfo=UTC)
    )

    assert [(rate.rate, rate.mark_price) for rate in rates] == [(0.0002, None), (-0.0001, None)]
    (request,) = session.requests
    assert request["url"] == "https://api.bybit.com/v5/market/funding/history"
    assert "X-BAPI-SIGN" not in request["headers"]

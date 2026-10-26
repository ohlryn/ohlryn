"""Authoritative external order/child identities and execution chronology."""

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from _control_fixtures import NOW
from _live_fixtures import order_row, user_trade

from ohlryn.live import BinanceFuturesClient, Secret
from ohlryn.live.errors import BinanceAPIError


async def test_account_history_uses_valid_time_only_order_queries():
    client = BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s"))
    queried = set()

    async def request(method, endpoint, **kwargs):
        params = kwargs["params"]
        if endpoint in {"/fapi/v1/allOrders", "/fapi/v1/allAlgoOrders"}:
            queried.add(endpoint)
            if any(key in params for key in ("orderId", "algoId")):
                raise BinanceAPIError(
                    -1106, "Parameter 'startTime and endTime' sent when not required."
                )
            assert "startTime" in params and "endTime" in params
        return []

    client._request_async = AsyncMock(side_effect=request)
    history = await client.get_account_order_history("BTC/USDT:USDT", NOW - timedelta(days=1), NOW)
    assert history.orders == ()
    assert queried == {"/fapi/v1/allOrders", "/fapi/v1/allAlgoOrders"}


@pytest.mark.parametrize("parent_age_days", [1, 89.5])
async def test_account_history_retains_algo_parent_and_actual_execution_time(parent_age_days):
    client = BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s"))
    at = int(NOW.timestamp() * 1000)
    created = at - int(parent_age_days * 86400000)
    parent = {
        "algoId": 5,
        "clientAlgoId": "oh1_strategy_stop",
        "actualOrderId": "9",
        "algoStatus": "FINISHED",
        "symbol": "BTCUSDT",
        "orderType": "STOP_MARKET",
        "side": "SELL",
        "quantity": "1",
        "createTime": created,
        "updateTime": at,
    }

    async def request(method, endpoint, **kwargs):
        if endpoint.endswith("allOrders"):
            return [
                order_row(
                    order_id="9",
                    clientOrderId="child",
                    executed_qty=".5",
                    side="SELL",
                    updateTime=at,
                )
            ]
        if endpoint.endswith("userTrades"):
            return [user_trade(order_id="9", trade_id=42, time=at, side="SELL")]
        if endpoint.endswith("allAlgoOrders"):
            return (
                [parent]
                if kwargs["params"]["startTime"] <= created <= kwargs["params"]["endTime"]
                else []
            )
        raise AssertionError(endpoint)

    client._request_async = AsyncMock(side_effect=request)
    history = await client.get_account_order_history("BTC/USDT:USDT", NOW - timedelta(days=2), NOW)
    actual = next(o for o in history.orders if o.order_family == "ordinary")
    assert actual.parent_client_order_id == "oh1_strategy_stop"
    assert actual.parent_order_id == "5"
    assert history.executions[0].executed_at == NOW
    assert history.executions[0].execution_id == "BTCUSDT:42"
    assert next(o for o in history.orders if o.order_family == "algo").actual_order_id == "9"


async def test_account_order_history_collects_older_rows_beyond_newest_page():
    client = BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s"))
    first = int((NOW - timedelta(days=1)).timestamp() * 1000)
    rows = [
        order_row(order_id=str(i + 1), status="NEW", executed_qty="0", time=first + i)
        for i in range(1001)
    ]
    windows = []

    async def request(method, endpoint, **kwargs):
        if endpoint.endswith("allOrders"):
            p = kwargs["params"]
            assert "orderId" not in p
            windows.append((p["startTime"], p["endTime"]))
            return [r for r in rows if p["startTime"] <= r["time"] <= p["endTime"]][-1000:]
        return []

    client._request_async = AsyncMock(side_effect=request)
    history = await client.get_account_order_history("BTC/USDT:USDT", NOW - timedelta(days=1), NOW)
    assert len(history.orders) == 1001
    assert {o.order_id for o in history.orders} == {str(i) for i in range(1, 1002)}
    assert len(windows) > 1


async def test_saturated_single_millisecond_is_not_reported_as_complete():
    client = BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s"))
    at = int(NOW.timestamp() * 1000)

    async def request(method, endpoint, **kwargs):
        p = kwargs["params"]
        if endpoint.endswith("allOrders") and p["startTime"] <= at <= p["endTime"]:
            return [order_row(order_id=str(i), executed_qty="0") for i in range(1, 1001)]
        return []

    client._request_async = AsyncMock(side_effect=request)
    with pytest.raises(ValueError, match="saturated at one millisecond"):
        await client.get_account_order_history("BTC/USDT:USDT", NOW - timedelta(seconds=1), NOW)


async def test_incomplete_execution_evidence_does_not_claim_complete_collection():
    client = BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s"))

    async def request(method, endpoint, **kwargs):
        if endpoint.endswith("allOrders"):
            return [order_row(order_id="9", executed_qty="1")]
        if endpoint.endswith("userTrades"):
            return [user_trade(order_id="9", time=int(NOW.timestamp() * 1000), qty=".5")]
        return []

    client._request_async = AsyncMock(side_effect=request)
    with pytest.raises(ValueError, match="execution history incomplete"):
        await client.get_account_order_history("BTC/USDT:USDT", NOW - timedelta(days=1), NOW)

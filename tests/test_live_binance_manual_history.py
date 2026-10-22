"""Authoritative external order/child identities and execution chronology."""

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from _control_fixtures import NOW
from _live_fixtures import order_row, user_trade

from ohlryn.live import BinanceFuturesClient, Secret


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


async def test_account_order_history_pages_forward_from_first_identity():
    client = BinanceFuturesClient(api_key=Secret("k"), secret_key=Secret("s"))
    cursors = []

    async def request(method, endpoint, **kwargs):
        if endpoint.endswith("allOrders"):
            cursor = kwargs["params"]["orderId"]
            cursors.append(cursor)
            return [
                order_row(order_id=str(i), status="NEW", executed_qty="0")
                for i in (range(1, 1001) if cursor == 1 else [1001])
            ]
        return []

    client._request_async = AsyncMock(side_effect=request)
    history = await client.get_account_order_history("BTC/USDT:USDT", NOW - timedelta(days=1), NOW)
    assert len(history.orders) == 1001
    assert cursors == [1, 1001]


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

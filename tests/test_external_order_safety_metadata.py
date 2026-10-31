"""Unknown exchange flags must not become permission to ignore a protective order."""

import pytest

from ohlryn.live.exchange.binance._rest import _parse_algo_order
from ohlryn.live.exchange.binance._stream import _parse_algo_stream_payload


@pytest.mark.parametrize(
    "wire, expected",
    [
        (True, True),
        (False, False),
        ("true", True),
        ("false", False),
        (None, None),
        ("unexpected", None),
    ],
)
@pytest.mark.parametrize("transport", ["rest", "stream"])
def test_conditional_order_retains_reduce_only_evidence(transport, wire, expected):
    if transport == "rest":
        row = {
            "algoId": "42",
            "symbol": "BTCUSDT",
            "orderType": "TAKE_PROFIT_MARKET",
            "side": "SELL",
            "positionSide": "BOTH",
            "quantity": "0.5",
            "reduceOnly": wire,
            "closePosition": False,
        }
        order = _parse_algo_order(row)
    else:
        order = _parse_algo_stream_payload(
            {
                "aid": "42",
                "s": "BTCUSDT",
                "o": "TAKE_PROFIT_MARKET",
                "S": "SELL",
                "ps": "BOTH",
                "q": "0.5",
                "X": "NEW",
                "R": wire,
                "cp": False,
            }
        )
    assert order is not None
    assert order.reduce_only is expected
    assert order.close_position is False

"""Venue fill totals stay whole through the durable live position path."""

from dataclasses import replace

import pytest
from _bybit_fixtures import client_with as bybit_client_with
from _bybit_fixtures import ok
from _execution_doubles import MemoryEventSink, MemoryRepository, MutableClock
from _live_fixtures import client_with, order_row, user_trade

from ohlryn.application.live.position_ledger import LedgerFedSink, LivePositionLedger
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.live import (
    InstrumentSymbols,
    LiveExecutionCoordinator,
    OrderIntent,
    OrderSide,
    StrategyRisk,
)
from ohlryn.models.trade import OrderType


@pytest.mark.parametrize("venue", ["binance", "bybit"])
@pytest.mark.parametrize(
    "fills,total,reduction",
    [
        ((("0.08", "8"), ("19.4", "1940")), "19.48", 19.38),
        ((("0.1", "10"), ("0.2", "20")), "0.3", 0.2),
    ],
)
async def test_fill_totals_survive_recording_and_restore_without_float_residue(
    tmp_path, venue, fills, total, reduction
):
    pair = "HYPE/USDT:USDT"
    expected = float(total)
    if venue == "binance":
        client, _ = client_with(
            order_row(symbol="HYPEUSDT", origQty=total, executed_qty=total, price="100"),
            [
                user_trade(
                    trade_id=index, symbol="HYPEUSDT", price="100", qty=quantity, quoteQty=quote
                )
                for index, (quantity, quote) in enumerate(fills)
            ],
        )
    else:
        client, _ = bybit_client_with(
            ok(
                {
                    "list": [
                        {
                            "orderId": "1",
                            "orderLinkId": "client-1",
                            "symbol": "HYPEUSDT",
                            "orderStatus": "Filled",
                            "orderType": "Limit",
                            "side": "Buy",
                            "positionIdx": 0,
                            "price": "100",
                            "avgPrice": "",
                            "qty": total,
                            "cumExecQty": total,
                            "cumExecValue": "0",
                            "timeInForce": "GTC",
                            "updatedTime": "1700000000000",
                        }
                    ]
                }
            ),
            ok({"list": []}),
            ok(
                {
                    "list": [
                        {
                            "symbol": "HYPEUSDT",
                            "orderId": "1",
                            "execId": str(index),
                            "execPrice": "100",
                            "execQty": quantity,
                            "execValue": quote,
                            "execFee": "0.4",
                            "feeCurrency": "USDT",
                            "side": "Buy",
                            "isMaker": False,
                        }
                        for index, (quantity, quote) in enumerate(fills)
                    ],
                    "nextPageCursor": "",
                }
            ),
        )
    order = await client.get_order(pair, order_id="1")
    assert order is not None
    assert order.exec_qty == expected
    if venue == "binance":
        assert tuple(fill.qty for fill in order.fills) == tuple(float(qty) for qty, _ in fills)

    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    try:
        ledger = LivePositionLedger(store)
        coordinator = LiveExecutionCoordinator(
            client,
            MemoryRepository(),
            LedgerFedSink(ledger, MemoryEventSink(), {"portfolio": 1}),
            clock=MutableClock(),
            instrument_symbols=InstrumentSymbols.bind((pair,), client.clean_symbol),
        )
        snapshot = await coordinator.adopt_prepared(
            OrderIntent(
                client_order_id=order.client_order_id,
                symbol=pair,
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                amount=expected,
                price=100,
                strategy_id="portfolio",
                rests=True,
            ),
            order,
        )
        assert snapshot.cumulative_filled_quantity == expected
        trade = ledger.position(pair, "portfolio")
        assert trade.amount == trade.current_amount == expected
        assert [fill.amount for fill in trade.orders] == [expected]
        (persisted,) = await store.get_trades(is_open=True)
        assert persisted.amount == persisted.current_amount == expected
        assert [fill.amount for fill in persisted.orders] == [expected]

        store.close()
        store = SqliteTradeStore(path)
        ledger = LivePositionLedger(store)
        await ledger.restore()
        restored = ledger.position(pair, "portfolio")
        assert restored.amount == restored.current_amount == expected
        assert [fill.amount for fill in restored.orders] == [expected]

        coordinator = LiveExecutionCoordinator(
            client,
            MemoryRepository(),
            LedgerFedSink(ledger, MemoryEventSink(), {"portfolio": 1}),
            clock=MutableClock(),
            instrument_symbols=InstrumentSymbols.bind((pair,), client.clean_symbol),
        )
        await coordinator.adopt_prepared(
            OrderIntent(
                client_order_id="reduction",
                symbol=pair,
                side=OrderSide.SELL,
                order_type=OrderType.LIMIT,
                amount=reduction,
                price=100,
                strategy_id="portfolio",
                logical_risk=StrategyRisk.DECREASE,
                rests=True,
            ),
            replace(
                order,
                order_id="2",
                client_order_id="reduction",
                side=OrderSide.SELL,
                orig_qty=reduction,
                exec_qty=reduction,
                exec_quote=reduction * 100,
                avg_price=100,
                fills=(),
            ),
        )
        (reduced,) = await store.get_trades(is_open=True)
        assert reduced.amount == expected
        assert reduced.current_amount == 0.1
        assert [fill.amount for fill in reduced.orders] == [expected, reduction]
    finally:
        store.close()

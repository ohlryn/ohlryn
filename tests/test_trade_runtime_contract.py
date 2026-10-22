from datetime import datetime, timedelta

import pytest

from ohlryn.models.trade import (
    GridEntry,
    Order,
    OrderSpec,
    OrderType,
    PositionEffect,
    PositionSide,
    TakeProfitRequest,
    Trade,
)


@pytest.mark.parametrize(
    "provenance", [{}, {"origin": "unknown"}, {"origin": "venue_external", "execution_id": "42"}]
)
def test_order_provenance_round_trip_preserves_legacy_shape(provenance):
    order = Order(
        order_id="o1",
        client_order_id="c1",
        timestamp=datetime(2024, 1, 1),
        order_type=OrderType.MARKET,
        position_effect=PositionEffect.OPEN,
        symbol="BTC/USDT",
        side=PositionSide.LONG,
        price=100,
        avg_price=100,
        amount=1,
        stake_amount=100,
        provenance=provenance,
    )
    payload = order.to_dict()
    assert ("provenance" in payload) is bool(provenance)
    assert Order.from_dict(payload) == order

    from ohlryn.backtest.engine.checkpoint import _decode, _encode

    checkpoint_value = _encode(order)
    assert ("provenance" in checkpoint_value["fields"]) is bool(provenance)
    assert _decode(checkpoint_value) == order


def test_trade_add_order_updates_weighted_position_and_partial_reduce_pnl():
    trade = Trade(
        pair="BTC/USDT",
        entry_date=datetime(2024, 1, 1),
        entry_price=100.0,
        side=PositionSide.LONG,
        stake_amount=200.0,
        amount=2.0,
        leverage=1,
    )

    trade.add_order(
        Order(
            order_id="o1",
            client_order_id="c1",
            timestamp=datetime(2024, 1, 2),
            order_type=OrderType.MARKET,
            position_effect=PositionEffect.OPEN,
            symbol="BTC/USDT",
            side=PositionSide.LONG,
            price=100.0,
            avg_price=100.0,
            amount=2.0,
            stake_amount=200.0,
            tag="enter",
        )
    )
    assert trade.get_custom_data("enter_tag") == "enter"
    trade.add_order(
        Order(
            order_id="o2",
            client_order_id="c2",
            timestamp=datetime(2024, 1, 3),
            order_type=OrderType.MARKET,
            position_effect=PositionEffect.ADD,
            symbol="BTC/USDT",
            side=PositionSide.LONG,
            price=120.0,
            avg_price=120.0,
            amount=1.0,
            stake_amount=120.0,
            fees=1.5,
            slippage=0.2,
        )
    )
    reduce_order = Order(
        order_id="o3",
        client_order_id="c3",
        timestamp=datetime(2024, 1, 4),
        order_type=OrderType.MARKET,
        position_effect=PositionEffect.REDUCE,
        symbol="BTC/USDT",
        side=PositionSide.SHORT,
        price=130.0,
        avg_price=130.0,
        amount=0.5,
        stake_amount=65.0,
        fees=0.5,
        slippage=0.1,
    )
    trade.add_order(reduce_order)

    assert trade.current_amount == 2.5
    assert trade.current_stake_amount == pytest.approx(800.0 / 3.0)
    assert trade.current_average_price == 106.66666666666667
    assert trade.max_stake_amount == 320.0
    assert trade.pnl == 11.666666666666664
    assert reduce_order.realized_pnl == 11.666666666666664

    payload = trade.to_dict()
    restored = Trade.from_dict(payload)

    assert restored.to_dict() == payload
    assert restored.current_amount == trade.current_amount
    assert restored.current_stake_amount == trade.current_stake_amount
    assert restored.current_average_price == trade.current_average_price
    assert restored.max_stake_amount == trade.max_stake_amount
    assert restored.pnl == trade.pnl
    assert restored.nr_of_successful_entries == trade.nr_of_successful_entries
    assert restored.nr_of_successful_exits == trade.nr_of_successful_exits
    assert restored.orders == trade.orders
    assert restored.custom_data == trade.custom_data


def test_trade_runtime_codecs_and_helpers_preserve_public_contract():
    trade = Trade(
        pair="BTC/USDT",
        entry_date=datetime(2024, 1, 1, 12, 0, 0),
        entry_price=100.0,
        side=PositionSide.SHORT,
        stake_amount=150.0,
        amount=1.5,
        leverage=2,
        stop_loss=90.0,
        initial_stop_loss=95.0,
        initial_take_profit_request=TakeProfitRequest(price=85.0, tag="initial-tp"),
        take_profit_request=TakeProfitRequest(price=80.0, percent=0.5, amount=0.75, tag="tp"),
        pnl=3.25,
        pnl_pct=4.5,
        fees=0.4,
        slippage=0.1,
        funding_fee=-0.2,
        duration=timedelta(hours=2, minutes=30),
        strategy_id="strategy_a",
    )
    trade.set_custom_data("note", "keep")

    open_order = Order(
        order_id="",
        client_order_id="c-open",
        timestamp=datetime(2024, 1, 1, 12, 5, 0),
        order_type=OrderType.LIMIT,
        position_effect=PositionEffect.OPEN,
        symbol="BTC/USDT",
        side=PositionSide.SHORT,
        price=100.0,
        avg_price=100.0,
        amount=1.5,
        stake_amount=150.0,
    )
    close_order = Order(
        order_id="close-1",
        client_order_id="c-close",
        timestamp=datetime(2024, 1, 1, 14, 0, 0),
        order_type=OrderType.MARKET,
        position_effect=PositionEffect.CLOSE,
        symbol="BTC/USDT",
        side=PositionSide.LONG,
        price=80.0,
        avg_price=80.0,
        amount=1.5,
        stake_amount=120.0,
        tag="exit",
    )
    trade.orders = [open_order, close_order]

    payload = trade.to_dict()

    assert set(payload) == {
        "pair",
        "entry_date",
        "exit_date",
        "entry_price",
        "exit_price",
        "side",
        "stake_amount",
        "amount",
        "multiplier",
        "leverage",
        "stop_loss",
        "initial_stop_loss",
        "initial_take_profit_request",
        "initial_take_profit",
        "take_profit_request",
        "take_profit",
        "is_open",
        "duration",
        "pnl",
        "pnl_pct",
        "fees",
        "funding_fee",
        "slippage",
        "orders",
        "current_amount",
        "current_stake_amount",
        "current_average_price",
        "max_stake_amount",
        "nr_of_successful_entries",
        "nr_of_successful_exits",
        "strategy_id",
        "custom_data",
        "entry_account_capital",
        "entry_account_unrealized_pnl",
        "entry_capital_weight",
    }
    assert payload["take_profit_request"] == {
        "price": 80.0,
        "percent": 0.5,
        "amount": 0.75,
        "tag": "tp",
    }
    assert payload["take_profit"] == 80.0
    assert payload["initial_take_profit"] == 85.0
    assert payload["custom_data"] == {"note": "keep"}
    assert payload["duration"] == 9000.0
    assert payload["orders"][0]["position_effect"] == "open"
    assert "order_type" not in payload["orders"][0]
    assert "id" not in payload["orders"][0]

    restored = Trade.from_dict(payload)

    assert restored.take_profit_request == trade.take_profit_request
    assert restored.initial_take_profit_request == trade.initial_take_profit_request
    assert restored.initial_take_profit == 85.0
    assert restored.take_profit == 80.0
    assert restored.strategy_id == "strategy_a"
    assert restored.funding_fee == -0.2
    assert restored.get_custom_data("note") == "keep"
    assert restored.orders[0].position_effect == PositionEffect.OPEN
    assert restored.orders[1].position_effect == PositionEffect.CLOSE
    assert restored.orders[0].order_type == OrderType.MARKET

    trade.entry_account_capital = 1_000.0
    trade.entry_account_unrealized_pnl = -12.5
    trade.entry_capital_weight = 0.5
    with_account = Trade.from_dict(trade.to_dict())
    assert (
        with_account.entry_account_capital,
        with_account.entry_account_unrealized_pnl,
        with_account.entry_capital_weight,
    ) == (1_000.0, -12.5, 0.5)
    # A payload written before the account was recorded reads as not knowing it.
    before_account = {
        key: value
        for key, value in payload.items()
        if not key.startswith("entry_") or key in {"entry_date", "entry_price"}
    }
    assert Trade.from_dict(before_account).entry_account_capital is None

    legacy_payload = dict(payload)
    legacy_payload["take_profit_request"] = None
    legacy_payload["take_profit"] = 81.5
    restored_legacy = Trade.from_dict(legacy_payload)
    assert restored_legacy.take_profit_request == TakeProfitRequest(price=81.5)


def test_trade_query_helpers_and_zero_average_pnl_boundary():
    trade = Trade(
        pair="ETH/USDT",
        entry_date=datetime(2024, 1, 1),
        entry_price=100.0,
        side=PositionSide.LONG,
        stake_amount=100.0,
        amount=1.0,
        leverage=2,
    )

    open_order = Order(
        order_id="o-open",
        client_order_id="c-open",
        timestamp=datetime(2024, 1, 2),
        order_type=OrderType.MARKET,
        position_effect=PositionEffect.OPEN,
        symbol="ETH/USDT",
        side=PositionSide.LONG,
        price=100.0,
        avg_price=100.0,
        amount=1.0,
        stake_amount=100.0,
    )
    add_order = Order(
        order_id="o-add",
        client_order_id="c-add",
        timestamp=datetime(2024, 1, 3),
        order_type=OrderType.MARKET,
        position_effect=PositionEffect.ADD,
        symbol="ETH/USDT",
        side=PositionSide.LONG,
        price=110.0,
        avg_price=110.0,
        amount=0.5,
        stake_amount=55.0,
    )
    reduce_order = Order(
        order_id="o-reduce",
        client_order_id="c-reduce",
        timestamp=datetime(2024, 1, 4),
        order_type=OrderType.MARKET,
        position_effect=PositionEffect.REDUCE,
        symbol="ETH/USDT",
        side=PositionSide.SHORT,
        price=120.0,
        avg_price=120.0,
        amount=0.25,
        stake_amount=30.0,
        is_filled=False,
    )
    close_order = Order(
        order_id="o-close",
        client_order_id="c-close",
        timestamp=datetime(2024, 1, 5),
        order_type=OrderType.MARKET,
        position_effect=PositionEffect.CLOSE,
        symbol="ETH/USDT",
        side=PositionSide.SHORT,
        price=130.0,
        avg_price=130.0,
        amount=1.25,
        stake_amount=162.5,
        is_filled=True,
        tag="exit",
    )

    for order in (open_order, add_order, reduce_order, close_order):
        trade.add_order(order)

    assert trade.get_entry_orders() == [open_order, add_order]
    assert trade.get_exit_orders() == [reduce_order, close_order]
    assert trade.get_filled_orders() == [open_order, add_order, close_order]
    assert trade.get_filled_orders(PositionEffect.CLOSE) == [close_order]
    assert trade.get_custom_data("exit_tag") == "exit"
    assert trade.duration_str == "4d 00h 00m"
    assert str(trade).startswith("[ETH/USDT](2024-01-01 00:00:00 ~ 2024-01-05 00:00:00)")
    assert trade.calculate_unrealized_pnl(125.0) == pytest.approx(
        (125.0 - trade.current_average_price) * trade.current_amount * trade.side.value
    )

    fallback_trade = Trade(
        pair="LTC/USDT",
        entry_date=datetime(2024, 1, 1),
        entry_price=100.0,
        side=PositionSide.LONG,
        stake_amount=50.0,
        amount=0.5,
        leverage=1,
    )
    fallback_trade.current_average_price = 0.0
    fallback_trade.current_amount = 0.5
    assert fallback_trade.calculate_unrealized_pnl(125.0) == pytest.approx(12.5)
    with pytest.raises(ValueError, match="current_average_price must be greater than 0"):
        fallback_trade.calculate_unrealized_pnl_pct(125.0)


def test_order_spec_grid_and_take_profit_helpers_roundtrip():
    request = TakeProfitRequest.from_result(120.0)
    same_request = TakeProfitRequest.from_result(request)

    assert request == TakeProfitRequest(price=120.0)
    assert same_request is request
    assert request.to_dict() == {"price": 120.0, "percent": None, "amount": None, "tag": None}
    assert TakeProfitRequest.from_dict(request.to_dict()) == request

    order_spec = OrderSpec.market(100.0)
    assert order_spec.order_type == OrderType.MARKET
    assert order_spec.price == 100.0
    assert order_spec.time_in_force_seconds == 10
    order_spec.increment_retry_count()
    assert order_spec.retry_count == 1

    limit_spec = OrderSpec.limit(101.0)
    assert limit_spec.order_type == OrderType.LIMIT
    assert limit_spec.time_in_force_seconds == 60

    grid_entry = GridEntry(
        level=3,
        price=95.0,
        position_side=PositionSide.SHORT,
        stake_amount=50.0,
        filled=True,
    )
    assert grid_entry.to_dict() == {
        "level": 3,
        "price": 95.0,
        "position_side": "SHORT",
        "stake_amount": 50.0,
        "filled": True,
    }
    assert GridEntry.from_dict(grid_entry.to_dict()) == grid_entry


def test_trade_quantity_carries_no_float_residue_through_partial_exits():
    """0.013 - 0.006 - 0.006 in floats is 0.0009999999999999992, a lot the venue floors to zero."""

    trade = Trade(
        pair="BTC/USDT:USDT",
        entry_date=datetime(2024, 1, 1),
        entry_price=100.0,
        side=PositionSide.LONG,
        stake_amount=1.3,
        amount=0.013,
        leverage=1,
    )

    def fill(effect: PositionEffect, amount: float, day: int) -> None:
        trade.add_order(
            Order(
                order_id=f"o{day}",
                client_order_id=f"c{day}",
                timestamp=datetime(2024, 1, day),
                order_type=OrderType.MARKET,
                position_effect=effect,
                symbol="BTC/USDT:USDT",
                side=PositionSide.SHORT,
                price=110.0,
                avg_price=110.0,
                amount=amount,
                stake_amount=amount * 110.0,
            )
        )

    fill(PositionEffect.REDUCE, 0.006, 2)
    assert trade.current_amount == 0.007
    fill(PositionEffect.REDUCE, 0.006, 3)
    assert trade.current_amount == 0.001
    fill(PositionEffect.CLOSE, trade.current_amount, 4)
    assert trade.current_amount == 0.0
    assert not trade.is_open

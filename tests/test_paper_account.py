"""The paper account's rules, checked with an order and a price and nothing else.

No file, clock or market: what the venue adds around these is checked in
``test_paper_venue.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from ohlryn.application.live.bot_config import PaperSettings
from ohlryn.application.live.paper._account import (
    PaperAccount,
    apply_fill,
    funding_charge,
    reached,
)
from ohlryn.application.live.paper._store import PaperOrder, PaperPosition
from ohlryn.live import DefinitiveOrderRejection, OrderSide, OrderStatus, TimeInForce
from ohlryn.models.trade import OrderType

NOW = datetime(2026, 10, 10, tzinfo=UTC)
SYMBOL = "BTCUSDT"
SETTINGS = PaperSettings(
    starting_balance=1_000.0, maker_fee=0.0002, taker_fee=0.0005, slippage_bps=10.0
)


def _account(
    wallet: str = "1000", positions: dict[str, PaperPosition] | None = None
) -> PaperAccount:
    return PaperAccount(
        SETTINGS, wallet=Decimal(wallet), positions=positions or {}, leverage={}, resting=()
    )


def _order(
    side: OrderSide,
    kind: OrderType,
    quantity: float,
    price: float = 0.0,
    *,
    reduce_only: bool = False,
    time_in_force: TimeInForce = TimeInForce.GTC,
    symbol: str = SYMBOL,
) -> PaperOrder:
    return PaperOrder(
        order_id="1",
        client_order_id="c1",
        symbol=symbol,
        side=side,
        type=kind,
        price=price,
        orig_qty=quantity,
        time_in_force=time_in_force,
        reduce_only=reduce_only,
        status=OrderStatus.PENDING,
        created_at=NOW,
        updated_at=NOW,
    )


def test_a_market_buy_pays_slippage_up_and_the_taker_fee() -> None:
    account = _account()
    order = _order(OrderSide.BUY, OrderType.MARKET, 2.0)

    fill = account.place(order, 100.0, NOW, {})

    assert fill is not None and not fill.maker
    assert fill.price == Decimal("100.1")  # 10bp against a buyer
    assert fill.commission == Decimal("2") * Decimal("100.1") * Decimal("0.0005")
    assert account.wallet == Decimal("1000") - fill.commission
    assert account.position(SYMBOL) == PaperPosition(Decimal("2"), Decimal("100.1"))
    assert order.status is OrderStatus.FILLED


def test_a_resting_limit_fills_at_its_own_price_as_a_maker() -> None:
    account = _account()
    order = _order(OrderSide.SELL, OrderType.LIMIT, 1.0, 110.0)
    assert account.place(order, 100.0, NOW, {}) is None
    assert not reached(order, 109.9)
    assert reached(order, 110.0)

    fill = account.react(order, 111.0, NOW, {})

    assert fill is not None and fill.maker and fill.price == Decimal("110.0")


def test_a_post_only_limit_that_would_cross_expires_unfilled() -> None:
    account = _account()
    order = _order(OrderSide.BUY, OrderType.LIMIT, 1.0, 101.0, time_in_force=TimeInForce.POST_ONLY)

    assert account.place(order, 100.0, NOW, {}) is None
    assert order.status is OrderStatus.EXPIRED
    assert account.positions == {}


def test_a_triggered_stop_without_margin_expires_rather_than_fills() -> None:
    account = _account(wallet="10")
    stop = _order(OrderSide.BUY, OrderType.STOP_MARKET, 1.0, 105.0)
    assert reached(stop, 105.0)

    assert account.react(stop, 105.0, NOW, {}) is None
    assert stop.conditional_triggered
    assert stop.status is OrderStatus.EXPIRED


def test_reduce_only_takes_off_the_position_and_expires_the_rest() -> None:
    account = _account(positions={SYMBOL: PaperPosition(Decimal("1"), Decimal("100"))})
    close = _order(OrderSide.SELL, OrderType.MARKET, 3.0, reduce_only=True)

    fill = account.place(close, 100.0, NOW, {})

    assert fill is not None and fill.quantity == Decimal("1")
    assert close.status is OrderStatus.EXPIRED
    assert account.positions == {}


def test_another_instruments_loss_counts_against_new_exposure() -> None:
    held = {"ETHUSDT": PaperPosition(Decimal("10"), Decimal("100"))}
    order = _order(OrderSide.BUY, OrderType.MARKET, 5.0)
    # 1600 wallet less 1000 margin on ETH at 1x leaves 600 against ~500 needed:
    # the ETH result at its mark decides.
    with pytest.raises(DefinitiveOrderRejection, match="margin is insufficient"):
        _account(wallet="1600", positions=held).admit(order, 100.0, {"ETHUSDT": 90.0})
    _account(wallet="1600", positions=held).admit(order, 100.0, {"ETHUSDT": 110.0})


def test_one_fill_through_flat_realizes_the_old_side_and_opens_the_rest() -> None:
    position, realized = apply_fill(
        PaperPosition(Decimal("1"), Decimal("100")), Decimal("-3"), Decimal("110")
    )

    assert realized == Decimal("10")
    assert position == PaperPosition(Decimal("-2"), Decimal("110"))


def test_funding_is_paid_by_a_long_on_a_positive_rate_and_nothing_when_flat() -> None:
    assert funding_charge(Decimal("2"), 100.0, 0.0001) == Decimal("0.0200")
    assert funding_charge(Decimal("-2"), 100.0, 0.0001) == Decimal("-0.0200")
    assert funding_charge(Decimal("0"), 100.0, 0.0001) is None
    # A settlement priced at nothing charges nothing rather than stopping the sweep.
    assert funding_charge(Decimal("2"), 0.0, 0.0001) == Decimal(0)


def test_a_failed_block_puts_the_account_and_the_order_back() -> None:
    account = _account()
    order = _order(OrderSide.BUY, OrderType.MARKET, 1.0)

    with pytest.raises(RuntimeError), account.restored_on_failure((order,)):
        account.place(order, 100.0, NOW, {})
        raise RuntimeError("the write failed")

    assert account.wallet == Decimal("1000")
    assert account.positions == {}
    assert order.status is OrderStatus.PENDING and order.exec_qty == 0.0

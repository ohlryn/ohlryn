"""Pairing a rebalance's fills back into the positions they were.

A rebalance records fills. Whether two of them are one position opening and
closing is a question nobody was answering, and the artifact schema requires an
answer: a v1 run must carry a trades dataset.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from ohlryn.backtest.allocation.models import RebalanceFill, RebalanceRecord
from ohlryn.backtest.allocation.trades import round_trips


def _at(day: int) -> datetime:
    return datetime(2026, 1, day, tzinfo=UTC)


def _rebalance(day: int, *fills: RebalanceFill) -> RebalanceRecord:
    return RebalanceRecord(
        signal_date=_at(day),
        signal_as_of=_at(day),
        execution_date=_at(day),
        execution_at=_at(day),
        target_weights={},
        portfolio_value=10_000.0,
        commission=sum(fill.commission for fill in fills),
        fills=fills,
    )


def _fill(symbol: str, side: str, quantity: float, price: float, commission: float = 0.0):
    return RebalanceFill(
        symbol=symbol,
        side=side,  # type: ignore[arg-type]
        quantity=quantity,
        price=price,
        notional=quantity * price,
        commission=commission,
    )


def test_a_buy_and_a_later_sell_are_one_position() -> None:
    trades = round_trips(
        (
            _rebalance(1, _fill("SPY", "BUY", 10, 500.0)),
            _rebalance(5, _fill("SPY", "SELL", 10, 520.0)),
        )
    )

    assert len(trades) == 1
    trade = trades[0]
    assert trade.instrument_id == "SPY"
    assert (trade.opened_at, trade.closed_at) == (_at(1), _at(5))
    assert trade.quantity == 10
    assert trade.gross_pnl == pytest.approx(200.0)


def test_commission_on_both_legs_comes_off_the_net() -> None:
    """Gross is the price move; net is what the position actually left behind."""

    trades = round_trips(
        (
            _rebalance(1, _fill("SPY", "BUY", 10, 500.0, commission=5.0)),
            _rebalance(5, _fill("SPY", "SELL", 10, 520.0, commission=5.2)),
        )
    )

    assert trades[0].gross_pnl == pytest.approx(200.0)
    assert trades[0].net_pnl == pytest.approx(200.0 - 10.2)


def test_a_partial_sell_leaves_the_rest_open() -> None:
    """Three of ten is not a closed position, and reporting it as one would
    price the remaining seven against an exit nobody took."""

    trades = round_trips(
        (
            _rebalance(1, _fill("SPY", "BUY", 10, 500.0)),
            _rebalance(3, _fill("SPY", "SELL", 3, 510.0)),
        )
    )

    assert trades == ()


def test_a_position_closes_only_when_it_returns_to_nothing() -> None:
    trades = round_trips(
        (
            _rebalance(1, _fill("SPY", "BUY", 10, 500.0)),
            _rebalance(3, _fill("SPY", "SELL", 3, 510.0)),
            _rebalance(7, _fill("SPY", "SELL", 7, 530.0)),
        )
    )

    assert len(trades) == 1
    trade = trades[0]
    assert (trade.opened_at, trade.closed_at) == (_at(1), _at(7))
    # Both sales realised against the same average cost of 500.
    assert trade.gross_pnl == pytest.approx(3 * 10.0 + 7 * 30.0)
    assert trade.quantity == 10


def test_a_scale_in_is_one_position_with_a_moved_basis() -> None:
    """`initial_*` is what it opened with; `quantity` is the round trip whole.

    They are separate fields for this case: pricing an opening stop against a
    closing size measures a risk nobody took.
    """

    trades = round_trips(
        (
            _rebalance(1, _fill("SPY", "BUY", 10, 500.0)),
            _rebalance(2, _fill("SPY", "BUY", 10, 600.0)),
            _rebalance(9, _fill("SPY", "SELL", 20, 600.0)),
        )
    )

    assert len(trades) == 1
    trade = trades[0]
    assert trade.initial_quantity == 10
    assert trade.initial_entry_price == 500.0
    assert trade.quantity == 20
    # Average of 500 and 600, so selling 20 at 600 realises 20 * 50.
    assert trade.entry_execution_price == pytest.approx(550.0)
    assert trade.gross_pnl == pytest.approx(1000.0)


def test_a_symbol_that_leaves_and_returns_is_two_positions() -> None:
    trades = round_trips(
        (
            _rebalance(1, _fill("SPY", "BUY", 10, 500.0)),
            _rebalance(3, _fill("SPY", "SELL", 10, 520.0)),
            _rebalance(6, _fill("SPY", "BUY", 5, 400.0)),
            _rebalance(8, _fill("SPY", "SELL", 5, 450.0)),
        )
    )

    assert [(t.opened_at, t.closed_at) for t in trades] == [(_at(1), _at(3)), (_at(6), _at(8))]
    assert [t.gross_pnl for t in trades] == [pytest.approx(200.0), pytest.approx(250.0)]


def test_a_holding_the_run_never_sold_is_not_a_trade() -> None:
    """After the loop stopped selling the whole book, this is the ordinary case.

    A symbol the target keeps is carried, not closed, so an allocation run can
    end with more holdings than it has trades.
    """

    assert round_trips((_rebalance(1, _fill("SPY", "BUY", 10, 500.0)),)) == ()


def test_two_symbols_do_not_pool_their_positions() -> None:
    trades = round_trips(
        (
            _rebalance(1, _fill("SPY", "BUY", 10, 500.0), _fill("QQQ", "BUY", 4, 400.0)),
            _rebalance(4, _fill("QQQ", "SELL", 4, 450.0)),
            _rebalance(6, _fill("SPY", "SELL", 10, 490.0)),
        )
    )

    by_symbol = {t.instrument_id: t for t in trades}
    assert set(by_symbol) == {"SPY", "QQQ"}
    assert by_symbol["QQQ"].gross_pnl == pytest.approx(200.0)
    assert by_symbol["SPY"].gross_pnl == pytest.approx(-100.0)

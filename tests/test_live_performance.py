from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ohlryn.application.live.observation import Availability
from ohlryn.application.live.performance import LivePerformanceReader
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.models.trade import Order, OrderType, PositionEffect, PositionSide, Trade


async def _closed_trade(
    store: SqliteTradeStore,
    *,
    pair: str,
    strategy_id: str,
    pnl: float,
    fees: float,
    funding: float,
    at: datetime,
) -> Trade:
    trade = Trade(
        pair=pair,
        strategy_id=strategy_id,
        entry_date=at,
        entry_price=100,
        exit_date=at + timedelta(hours=1),
        exit_price=110,
        side=PositionSide.LONG,
        stake_amount=100,
        amount=1,
        leverage=1,
        is_open=False,
        duration=timedelta(hours=1),
        pnl=pnl,
        pnl_pct=pnl / 100 * 100,
        fees=fees,
        funding_fee=funding,
        current_amount=0,
        current_stake_amount=0,
        current_average_price=110,
        max_stake_amount=100,
        nr_of_successful_entries=1,
        nr_of_successful_exits=1,
    )
    trade.orders = [
        Order(
            order_id=f"venue-{strategy_id}",
            client_order_id=f"client-{strategy_id}",
            timestamp=at,
            order_type=OrderType.MARKET,
            position_effect=PositionEffect.OPEN,
            symbol=pair,
            side=PositionSide.LONG,
            price=100,
            avg_price=100,
            amount=1,
            stake_amount=100,
            fees=fees,
        )
    ]
    await store.save_trade(trade)
    return trade


@pytest.mark.asyncio
async def test_performance_keeps_pending_costs_unknown_instead_of_calling_them_zero(
    tmp_path: Path,
) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    store = SqliteTradeStore(runtime / "trades.db")
    await _closed_trade(
        store,
        pair="BTC/USDT:USDT",
        strategy_id="momentum",
        pnl=20,
        fees=1.5,
        funding=-0.25,
        at=datetime(2026, 8, 1, tzinfo=UTC),
    )
    store.close()

    performance = await LivePerformanceReader(runtime).read()

    assert performance.availability == "available"
    assert performance.value is not None
    assert performance.value.gross_realized_pnl == 20
    assert performance.value.commission.availability == "unknown"
    assert performance.value.commission.reason == "cost-reconcile-pending"
    assert performance.value.net_realized_pnl.value is None


@pytest.mark.asyncio
async def test_performance_groups_actual_costs_by_instrument_and_strategy(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    store = SqliteTradeStore(runtime / "trades.db")
    first = await _closed_trade(
        store,
        pair="BTC/USDT:USDT",
        strategy_id="momentum",
        pnl=20,
        fees=1.5,
        funding=-0.25,
        at=datetime(2026, 8, 1, tzinfo=UTC),
    )
    second = await _closed_trade(
        store,
        pair="ETH/USDT:USDT",
        strategy_id="carry",
        pnl=-5,
        fees=0.5,
        funding=0.1,
        at=datetime(2026, 8, 2, tzinfo=UTC),
    )
    store.close()
    database = runtime / "trades.db"
    connection = sqlite3.connect(database)
    connection.execute(
        "INSERT INTO commission_reconcile_jobs (venue_order_id,trade_id,symbol,status,"
        "scheduled_at,next_attempt_at,attempt_count,last_success_at) "
        "SELECT order_id,trade_id,symbol,'succeeded',timestamp,timestamp,1,? FROM orders",
        (datetime(2026, 8, 3, tzinfo=UTC).isoformat(),),
    )
    connection.execute(
        "INSERT INTO cost_reconcile_state (key,status,cursor_at,next_attempt_at,last_success_at,"
        "last_error,updated_at) VALUES (?,?,?,?,?,?,?)",
        (
            "funding:binance:account",
            "succeeded",
            datetime(2026, 8, 3, tzinfo=UTC).isoformat(),
            None,
            datetime(2026, 8, 3, tzinfo=UTC).isoformat(),
            None,
            datetime(2026, 8, 3, tzinfo=UTC).isoformat(),
        ),
    )
    connection.commit()
    connection.close()
    # The baseline a return is measured from comes out of the same file as the
    # trades, so this projection opens one thing rather than two.
    store = SqliteTradeStore(runtime / "trades.db")
    try:
        await store.establish_account_baseline(
            at=datetime(2026, 7, 31, tzinfo=UTC), equity=1000, currency="USDT"
        )
    finally:
        store.close()

    performance = await LivePerformanceReader(runtime).read()

    assert performance.value is not None
    assert performance.value.closed_trade_count == 2
    assert performance.value.gross_realized_pnl == 15
    assert performance.value.commission.value == 2
    assert performance.value.funding.value == pytest.approx(-0.15)
    assert performance.value.net_realized_pnl.value == pytest.approx(13.15)
    assert performance.value.return_on_baseline.value == pytest.approx(1.315)
    assert [period.period for period in performance.value.daily] == ["2026-08-01", "2026-08-02"]
    assert [item.instrument_id for item in performance.value.per_instrument] == [
        "BTC/USDT:USDT",
        "ETH/USDT:USDT",
    ]
    assert [item.strategy_id for item in performance.value.per_strategy] == ["carry", "momentum"]
    assert {point.trade_id for point in performance.value.cumulative} == {first.id, second.id}


async def test_a_non_finite_baseline_is_not_published_as_a_measured_return(tmp_path) -> None:
    """NaN 기준점은 `<= 0` 을 통과한다. 그래서 나눗셈 결과가 게시될 수 있었다.

    쓰는 쪽은 유한하지 않은 값을 거부하지만, 이 리더는 자기가 쓰지 않은 원장도
    읽는다. 게시하는 경계에서 한 번 더 본다.
    """

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    store = SqliteTradeStore(runtime / "trades.db")
    await _closed_trade(
        store,
        pair="BTC/USDT:USDT",
        strategy_id="momentum",
        pnl=20,
        fees=1.5,
        funding=-0.25,
        at=datetime(2026, 8, 1, tzinfo=UTC),
    )
    store.close()
    connection = sqlite3.connect(runtime / "trades.db")
    try:
        # Costs reconciled, so the net figure this return divides is available.
        # Without that the projection stops before the division and the test
        # would pass whatever the baseline said.
        connection.execute(
            "INSERT INTO commission_reconcile_jobs (venue_order_id,trade_id,symbol,status,"
            "scheduled_at,next_attempt_at,attempt_count,last_success_at) "
            "SELECT order_id,trade_id,symbol,'succeeded',timestamp,timestamp,1,? FROM orders",
            (datetime(2026, 8, 3, tzinfo=UTC).isoformat(),),
        )
        connection.execute(
            "INSERT INTO cost_reconcile_state (key,status,cursor_at,next_attempt_at,"
            "last_success_at,last_error,updated_at) VALUES (?,?,?,?,?,?,?)",
            (
                "funding:binance:account",
                "succeeded",
                datetime(2026, 8, 3, tzinfo=UTC).isoformat(),
                None,
                datetime(2026, 8, 3, tzinfo=UTC).isoformat(),
                None,
                datetime(2026, 8, 3, tzinfo=UTC).isoformat(),
            ),
        )
        connection.execute(
            "INSERT OR REPLACE INTO capital_basis VALUES (?,?)",
            (
                "account",
                json.dumps(
                    {
                        "amount": float("nan"),
                        "currency": "USDT",
                        "effective_at": datetime(2026, 7, 31, tzinfo=UTC).isoformat(),
                    },
                    allow_nan=True,
                ),
            ),
        )
        connection.commit()
    finally:
        connection.close()

    performance = await LivePerformanceReader(runtime).read()

    assert performance.value is not None
    assert performance.value.net_realized_pnl.availability is Availability.AVAILABLE
    assert performance.value.return_on_baseline.value is None
    assert performance.value.return_on_baseline.availability is not Availability.AVAILABLE

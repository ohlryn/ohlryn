"""Live fills and both backtest managers retain the same entry cost."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from ohlryn.application.live.observation import _position_of
from ohlryn.application.live.position_ledger import LivePositionLedger
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.backtest.engine.artifact import _allocated_net_pnl
from ohlryn.backtest.engine.market import MarketType
from ohlryn.backtest.engine.positions import EnsemblePositionManager, PositionManager
from ohlryn.backtest.engine.repository import InMemoryRepository
from ohlryn.backtest.fx import FxRateBook
from ohlryn.backtest.spec import (
    FixedFxRateSpec,
    FxConversionSpec,
    FxRateSpec,
    InstrumentSpec,
    MarginSpec,
)
from ohlryn.live import OrderSide
from ohlryn.models.trade import PositionEffect, PositionSide, Trade

PAIR = "BTC/USDT:USDT"
AT = datetime(2026, 9, 20, tzinfo=UTC)


async def test_ensemble_fixed_fx_sizing_and_account_equity() -> None:
    manager = EnsemblePositionManager(
        initial_capital=1000,
        commission_rate=0.01,
        slippage_rate=0,
        market_type=MarketType.CRYPTO,
        repository=InMemoryRepository(),
        strategy_weights={"stock": 0.5, "perp": 0.5},
        account_margin=MarginSpec(policy="cross", max_leverage=2, short_enabled=True),
        instruments=[
            InstrumentSpec("AAPL", "AAPL", "USD", "spot", 1),
            InstrumentSpec(PAIR, "BTC", "USDT", "perpetual", 1),
        ],
        settlement_currency="USDT",
        fx_conversion=FxConversionSpec("fixed_rate", (FixedFxRateSpec("USD", "USDT", 1.1),)),
    )
    stock = await manager.open_position(
        "AAPL", PositionSide.LONG, 100, AT, 110, strategy_id="stock"
    )
    perp = await manager.open_position(
        PAIR, PositionSide.LONG, 100, AT, 50, leverage=2, strategy_id="perp"
    )
    assert stock is not None and stock.amount == pytest.approx(1)
    assert perp is not None and perp.amount == pytest.approx(1)
    assert manager.current_capital == pytest.approx(887.9)
    assert manager.get_used_margin() == pytest.approx(50)
    assert manager.get_total_maintenance_margin({"AAPL": 100, PAIR: 100}, 0.05) == pytest.approx(5)
    assert manager.get_total_equity({"AAPL": 100, PAIR: 100}) == pytest.approx(997.9)
    manager.update_equity(AT, {"AAPL": 100, PAIR: 100})
    assert manager.equity_curve[-1]["equity"] == pytest.approx(997.9)


async def test_ensemble_dated_fx_revalues_spot_without_revaluing_perp_principal(tmp_path) -> None:
    fx_dir = tmp_path / "fx"
    fx_dir.mkdir()
    (fx_dir / "usd-usdt.csv").write_text(
        "observed_at,available_at,rate\n"
        "2026-09-20T00:00:00Z,2026-09-20T00:01:00Z,1.1\n"
        "2026-09-20T01:00:00Z,2026-09-20T01:01:00Z,1.2\n",
        encoding="utf-8",
    )
    conversion = FxConversionSpec(
        "external_series", (FxRateSpec("USD", "USDT", "fx/usd-usdt", 3600),)
    )
    manager = EnsemblePositionManager(
        initial_capital=1000,
        commission_rate=0.01,
        slippage_rate=0,
        market_type=MarketType.CRYPTO,
        repository=InMemoryRepository(),
        strategy_weights={"stock": 0.5, "perp": 0.5},
        account_margin=MarginSpec(policy="cross", max_leverage=2, short_enabled=True),
        instruments=[
            InstrumentSpec("AAPL", "AAPL", "USD", "spot", 1),
            InstrumentSpec(PAIR, "BTC", "USDT", "perpetual", 1),
        ],
        settlement_currency="USDT",
        fx_conversion=conversion,
        fx_book=FxRateBook(conversion, data_dir=tmp_path),
    )
    t0 = AT + timedelta(minutes=2)
    t1 = AT + timedelta(hours=1, minutes=2)
    stock = await manager.open_position(
        "AAPL", PositionSide.LONG, 100, t0, 110, strategy_id="stock"
    )
    assert stock is not None
    await manager.open_position(
        PAIR, PositionSide.LONG, 100, t0, 50, leverage=2, strategy_id="perp"
    )
    manager.mark({"AAPL": 100, PAIR: 100}, t0)
    assert manager.get_total_equity({"AAPL": 100, PAIR: 100}) == pytest.approx(997.9)
    manager.mark({"AAPL": 110, PAIR: 90}, t1)
    assert manager.get_total_equity({"AAPL": 110, PAIR: 90}) == pytest.approx(1009.9)
    manager.apply_funding_fee(PAIR, 0.5 / 90, 90, t1, strategy_id="perp")
    assert manager.update_equity(t1, {"AAPL": 110, PAIR: 90}) == pytest.approx(1009.4)
    assert manager.get_position(PAIR, strategy_id="perp").funding_fee == pytest.approx(0.5)
    assert manager.get_equity("stock") == pytest.approx(520.9)
    assert manager.get_equity("perp") == pytest.approx(488.5)

    reduction = await manager.adjust_position("AAPL", -66, 110, t1, strategy_id="stock")
    assert reduction is not None and reduction.amount == pytest.approx(0.5)
    assert manager.get_position("AAPL", strategy_id="stock").current_amount == pytest.approx(0.5)
    assert manager.get_total_equity({"AAPL": 110, PAIR: 90}) == pytest.approx(1008.74)
    assert manager.get_equity("stock") == pytest.approx(520.24)
    stock_id = stock.custom_data["_account_position_id"]
    snapshot = manager._ledger.snapshot()
    realized_net, remaining_entry_fee = _allocated_net_pnl(snapshot.fills, stock_id, 0)
    unrealized_gross = manager._ledger.unrealized_by_position(
        manager._account_marks({"AAPL": 110, PAIR: 90}), t1
    )[stock_id]
    assert realized_net == pytest.approx(9.79)
    assert unrealized_gross - remaining_entry_fee == pytest.approx(10.45)

    await manager.close_position("AAPL", 110, t1, strategy_id="stock")
    assert manager.get_equity("stock") == pytest.approx(519.58)
    manager._strategy_realized.clear()
    manager._strategy_costs.clear()
    manager._restore_strategy_totals()
    assert manager.get_equity("stock") == pytest.approx(519.58)
    assert manager.get_equity("perp") == pytest.approx(488.5)


async def test_fx_candle_valuation_does_not_copy_ledger_history() -> None:
    manager = EnsemblePositionManager(
        initial_capital=1000,
        commission_rate=0.01,
        slippage_rate=0,
        market_type=MarketType.CRYPTO,
        repository=InMemoryRepository(),
        strategy_weights={"stock": 0.5, "perp": 0.5},
        account_margin=MarginSpec(policy="cross", max_leverage=2, short_enabled=True),
        instruments=[
            InstrumentSpec("AAPL", "AAPL", "USD", "spot", 1),
            InstrumentSpec(PAIR, "BTC", "USDT", "perpetual", 1),
        ],
        settlement_currency="USDT",
        fx_conversion=FxConversionSpec("fixed_rate", (FixedFxRateSpec("USD", "USDT", 1.1),)),
    )
    await manager.open_position("AAPL", PositionSide.LONG, 100, AT, 110, strategy_id="stock")
    await manager.open_position(
        PAIR, PositionSide.LONG, 100, AT, 50, leverage=2, strategy_id="perp"
    )
    marks = {"AAPL": 110, PAIR: 90}
    manager.mark(marks, AT)

    # Every candle may read current positions and the last mark, but must not
    # rebuild fills, equity history or the growing cost-event stream.
    with (
        patch.object(manager._ledger, "snapshot", side_effect=AssertionError("full snapshot")),
        patch.object(
            manager._ledger._cost_ledger,
            "snapshot",
            side_effect=AssertionError("cost history snapshot"),
        ),
    ):
        assert manager.get_used_margin() == pytest.approx(50)
        assert manager._get_strategy_used_margin("perp") == pytest.approx(50)
        assert manager.get_total_equity(marks) == pytest.approx(998.9)
        assert manager.update_equity(AT, marks) == pytest.approx(998.9)
        assert manager.update_equity(AT, marks) == pytest.approx(998.9)
        assert manager.get_equity("stock") == pytest.approx(509.9)
        assert manager.get_equity("perp") == pytest.approx(489.0)

    snapshot = manager._ledger.snapshot()
    assert len(snapshot.equity) == 1
    assert len(snapshot.costs.events) == 4


@pytest.mark.parametrize("ensemble", [False, True])
@pytest.mark.parametrize("side", [PositionSide.LONG, PositionSide.SHORT])
@pytest.mark.parametrize("leverage,multiplier", [(1, 1.0), (5, 2.0)])
async def test_entry_basis_survives_add_reduce_restart_and_close(
    tmp_path, ensemble, side, leverage, multiplier
):
    repository = InMemoryRepository()
    options = {
        "initial_capital": 10_000.0,
        "commission_rate": 0.001,
        "slippage_rate": 0.0,
        "market_type": MarketType.CRYPTO,
        "repository": repository,
        "settlement_currency": "USDT",
        "instruments": [InstrumentSpec(PAIR, "BTC", "USDT", "perpetual", multiplier)],
    }
    manager = (
        EnsemblePositionManager(**options, strategy_weights={"A": 1.0})
        if ensemble
        else PositionManager(**options)
    )
    strategy = {"strategy_id": "A"} if ensemble else {}
    entry_side = OrderSide.BUY if side is PositionSide.LONG else OrderSide.SELL
    exit_side = OrderSide.SELL if side is PositionSide.LONG else OrderSide.BUY
    scale = multiplier / leverage
    store = SqliteTradeStore(tmp_path / "trades.db")
    live = LivePositionLedger(store)
    try:
        # expected quantity, average entry, gross realized PnL (before multiplier/side)
        steps = [
            (PositionEffect.OPEN, 2.0, 100.0, 2.0, 100.0, 0.0),
            (PositionEffect.ADD, 1.0, 160.0, 3.0, 120.0, 0.0),
            (PositionEffect.REDUCE, 0.5, 300.0, 2.5, 120.0, 90.0),
            (PositionEffect.REDUCE, 0.5, 50.0, 2.0, 120.0, 55.0),
            (PositionEffect.ADD, 1.0, 80.0, 3.0, 320.0 / 3.0, 55.0),
            (PositionEffect.CLOSE, 3.0, 200.0, 0.0, 320.0 / 3.0, 335.0),
        ]
        total_fees = 0.0
        for index, (effect, quantity, price, remaining, average, pnl) in enumerate(steps):
            stake = quantity * price * scale
            total_fees += quantity * price * multiplier * 0.001
            fill = {
                "pair": PAIR,
                "strategy_id": "A",
                "side": entry_side
                if effect in (PositionEffect.OPEN, PositionEffect.ADD)
                else exit_side,
                "quantity": quantity,
                "price": price,
                "at": AT,
                "leverage": leverage,
                "multiplier": multiplier,
                "fees": quantity * price * multiplier * 0.001,
                "order_id": str(index),
                "client_order_id": str(index),
                "event_id": str(index),
                "cumulative_filled_quantity": quantity,
            }
            actual = await live.apply_fill(**fill)
            if effect is PositionEffect.OPEN:
                simulated = await manager.open_position(
                    PAIR, side, price, AT, stake, leverage=leverage, **strategy
                )
            elif effect is PositionEffect.CLOSE:
                simulated = await manager.close_position(PAIR, price, AT, **strategy)
            else:
                order = await manager.adjust_position(
                    PAIR, stake if effect is PositionEffect.ADD else -stake, price, AT, **strategy
                )
                assert order.position_effect is effect
                simulated = manager.get_position(PAIR, **strategy)
            for trade in (actual, simulated):
                assert trade.current_amount == pytest.approx(remaining)
                assert trade.current_average_price == pytest.approx(average)
                assert trade.current_stake_amount == pytest.approx(remaining * average * scale)
                assert trade.pnl == pytest.approx(pnl * multiplier * side.value)
                assert trade.fees == pytest.approx(total_fees)
                assert trade.max_stake_amount == pytest.approx((200 if index == 0 else 360) * scale)
                assert trade.is_open == (effect is not PositionEffect.CLOSE)
            assert manager.get_used_margin() == pytest.approx(remaining * average * scale)
            if effect is PositionEffect.REDUCE:
                # Restart and replay the same exchange fill; neither changes cost or PnL.
                live = LivePositionLedger(store)
                await live.restore()
                await live.apply_fill(**fill)
                restored = live.position(PAIR, "A")
                assert restored.to_dict() == actual.to_dict()
                assert _position_of(restored).stake_amount == pytest.approx(
                    remaining * average * scale
                )
        assert live.position(PAIR, "A") is None
        closed = (await store.get_trades())[0]
        assert closed.current_stake_amount == 0
        assert not closed.is_open
    finally:
        store.close()


def test_loading_legacy_cost_does_not_silently_migrate_it():
    trade = Trade(PAIR, AT, 100.0, PositionSide.LONG, 100.0, 1.0, 1)
    payload = trade.to_dict()
    payload.update(current_amount=0.4, current_stake_amount=-80.0)
    restored = Trade.from_dict(payload)
    assert restored.current_stake_amount == -80.0
    assert restored.to_dict() == payload

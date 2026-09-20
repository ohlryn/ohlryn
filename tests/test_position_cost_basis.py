"""Live fills and both backtest managers retain the same entry cost."""

from datetime import UTC, datetime

import pytest

from ohlryn.application.live.observation import _position_of
from ohlryn.application.live.position_ledger import LivePositionLedger
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.backtest.engine.market import MarketType
from ohlryn.backtest.engine.positions import EnsemblePositionManager, PositionManager
from ohlryn.backtest.engine.repository import InMemoryRepository
from ohlryn.backtest.spec import InstrumentSpec
from ohlryn.live import OrderSide
from ohlryn.models.trade import PositionEffect, PositionSide, Trade

PAIR = "BTC/USDT:USDT"
AT = datetime(2026, 9, 20, tzinfo=UTC)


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

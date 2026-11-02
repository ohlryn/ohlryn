"""Synthetic KIS buying power through the public live portfolio execution path."""

from dataclasses import replace

import pytest
from _kis_fixtures import FakeResponse, initialized_client
from test_live_portfolio import (
    LadderPortfolio,
    LimitOnlyVenue,
    Run,
    ticks_until_orders,
)

from ohlryn.application.live.driver import LiveStrategyDriver
from ohlryn.application.live.persistence import FileExecutionRepository
from ohlryn.application.live.shared_config import StrategyDataRequirements
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.live import OrderSide
from ohlryn.models.trade import PositionSide
from ohlryn.strategy.portfolio import PortfolioWeight

BALANCE = "/uapi/overseas-stock/v1/trading/inquire-balance"
OPEN_ORDERS = "/uapi/overseas-stock/v1/trading/inquire-nccs"
PSAMOUNT = "/uapi/overseas-stock/v1/trading/inquire-psamount"


class RwmPortfolio(LadderPortfolio):
    def portfolio_request(self, current_time, instrument_ids):
        return replace(
            super().portfolio_request(current_time, instrument_ids), long_count=1, short_count=0
        )

    async def portfolio_weights(self, request, instrument_ids):
        return (PortfolioWeight("RWM", PositionSide.LONG, 1.0),)


class RotationRun(Run):
    async def start(self):
        self.driver = LiveStrategyDriver(
            strategy_id="portfolio",
            strategy_type=RwmPortfolio,
            params={},
            instrument_ids=("RWM", "TMV"),
            capital_weight=1.0,
            requirements=StrategyDataRequirements(primary_timeframe="1h", required_history_bars=18),
        )
        await self.driver.start(self.context())


class SaleProceedsVenue(LimitOnlyVenue):
    """Offline order fills with the real KIS balance parser and synthetic USD reads."""

    balance_currency = "USD"

    def __init__(self, connector, session):
        super().__init__()
        self.connector = connector
        self.session = session
        self.available = 40.0
        self.rwm_price = 14.20

    async def get_current_price(self, symbol):
        return self.rwm_price if symbol == "RWM" else 42.30

    def get_price_precision(self, symbol):
        return 4

    def _apply_fill(self, symbol, side, amount, price):
        super()._apply_fill(symbol, side, amount, price)
        if side is OrderSide.SELL:
            # Net reusable funds after a synthetic sale, including broker deductions.
            self.available = 672.36
        elif symbol == "RWM":
            self.available -= amount * price

    async def get_balance(self, **kwargs):
        holdings = []
        for symbol, p in self.positions.items():
            mark = await self.get_current_price(symbol)
            holdings.append(
                {
                    "ovrs_pdno": symbol,
                    "ovrs_cblc_qty": str(p.position_amount),
                    "ovrs_stck_evlu_amt": str(p.position_amount * mark),
                    "frcr_evlu_pfls_amt": str(p.position_amount * (mark - p.avg_price)),
                }
            )
        self.session.always(BALANCE, FakeResponse({"rt_cd": "0", "output1": holdings}))
        self.session.always(OPEN_ORDERS, FakeResponse({"rt_cd": "0", "output": []}))
        self.session.always(
            PSAMOUNT,
            FakeResponse(
                {
                    "rt_cd": "0",
                    "output": {
                        "ord_psbl_frcr_amt": "40.0",
                        "sll_ruse_psbl_amt": str(max(0, self.available - 40) + 5),
                        "ovrs_ord_psbl_amt": str(self.available),
                    },
                }
            ),
        )
        return await self.connector.get_balance(**kwargs)


async def rotation_run(*, store=None, repository=None):
    connector, session = await initialized_client()
    return RotationRun(SaleProceedsVenue(connector, session), store=store, repository=repository)


async def restart_rotation(run, trade_path, order_path):
    run.store.close()
    restored = RotationRun(
        run.venue,
        store=SqliteTradeStore(trade_path),
        repository=FileExecutionRepository(order_path),
    )
    restored.now = run.now
    restored.clock.set(restored.now)
    await restored.ledger.restore()
    await restored.coordinator.recover(await restored.venue.get_open_orders())
    # Retain only the test's observation of commands, not execution objects.
    restored.commands = run.commands
    await restored.start()
    return restored


@pytest.mark.parametrize("recovery_price,expected", [(14.20, 47), (14.255, 46)])
async def test_filled_close_and_incomplete_sync_restore_without_repeating_sale(
    tmp_path, recovery_price, expected
):
    trade_path, order_path = tmp_path / "trades.db", tmp_path / "orders.json"
    run = await rotation_run(
        store=SqliteTradeStore(trade_path), repository=FileExecutionRepository(order_path)
    )
    await run.seed("TMV", 15)
    await run.start()
    close = await ticks_until_orders(run, 1)
    assert [(c.symbol, c.side, c.amount) for c in close] == [("TMV", OrderSide.SELL, 15)]
    assert not run.ledger.positions_of("portfolio")
    assert run.driver._portfolio.state["amounts"] == {"RWM": 47}
    while run.driver._portfolio.state["phase"] != "SYNC":
        await run.tick()
    # A checkpoint written by the old engine after the close filled. Only
    # synthetic test storage is changed; the new engine must read it as-is.
    saved = await run.store.get_kv("portfolio.execution.v2:portfolio")
    saved.update(status="INCOMPLETE", reason="fresh margin cannot fund remaining target")
    await run.store.set_kv("portfolio.execution.v2:portfolio", saved)
    target_id, budget = saved["target_id"], saved["budget"]
    assert 47 * 14.2692 < 672.36 < 47 * 14.3262

    run.venue.rwm_price = recovery_price
    run = await restart_rotation(run, trade_path, order_path)
    # Plan through the public driver, then crash before any buy is submitted.
    planned = await run.driver.on_candle_close(run.context())
    assert [(c.intent.symbol, c.intent.amount) for c in planned] == [("RWM", expected)]
    persisted = await run.store.get_kv("portfolio.execution.v2:portfolio")
    assert persisted["amounts"] == {"RWM": expected}
    run = await restart_rotation(run, trade_path, order_path)
    for _ in range(20):
        await run.tick()
    state = run.driver._portfolio.state
    assert state["target_id"] == target_id
    assert state["budget"] == budget
    assert state["amounts"] == {"RWM": expected}
    assert state["status"] == "COMPLETE"
    assert [(c.symbol, c.side, c.amount) for c in run.commands] == [
        ("TMV", OrderSide.SELL, 15),
        ("RWM", OrderSide.BUY, expected),
    ]
    assert run.commands[1].amount * run.commands[1].price <= 672.36
    # Better prices/funds after completion never refill the removed share.
    run.venue.rwm_price = 14.0
    run = await restart_rotation(run, trade_path, order_path)
    await run.tick()
    assert len(run.commands) == 2
    assert run.driver._portfolio.state["amounts"] == {"RWM": expected}
    run.store.close()


async def test_a_fresh_rwm_cycle_sizes_46_shares_at_the_ceiling_with_reusable_funds():
    run = await rotation_run()
    run.venue.available = 672.36
    run.venue.rwm_price = 14.255
    await run.start()
    for _ in range(10):
        await run.tick()

    assert run.driver._portfolio.state["status"] == "COMPLETE"
    assert run.driver._portfolio.state["amounts"] == {"RWM": 46}
    assert [(c.symbol, c.side, c.amount) for c in run.commands] == [("RWM", OrderSide.BUY, 46)]
    assert 46 * 14.3262 <= 672.36 < 47 * 14.3262
    assert run.venue.available >= 0

"""A carried target waits for executable candles while funding still settles."""

from datetime import UTC, datetime, timedelta

import pytest
from _live_driver_fixtures import CrossoverStrategy, candles

from ohlryn.backtest.engine import Backtester, StrategyRun
from ohlryn.backtest.engine.data import HistoricalDataSource
from ohlryn.backtest.engine.portfolio import rebalance_portfolios
from ohlryn.models.trade import PositionSide
from ohlryn.strategy.portfolio import (
    PortfolioRequest,
    PortfolioWeight,
    prepare_portfolio_target,
)
from ohlryn.strategy.target import holding_inputs

PAIR = "AAA/USDT:USDT"
SIGNAL = datetime(2024, 1, 1, tzinfo=UTC)


class PendingPortfolio(CrossoverStrategy):
    portfolio_rebalance_enable = True
    close = False

    def portfolio_request(self, current_time, instrument_ids):
        return PortfolioRequest(
            SIGNAL,
            "v1",
            "fixed-data",
            SIGNAL + timedelta(days=1),
            len(instrument_ids) - int(self.close),
            1 if self.close else 0,
            0,
        )

    async def portfolio_weights(self, request, instrument_ids):
        return tuple(
            PortfolioWeight(
                pair,
                PositionSide.SHORT if self.close and pair == PAIR else PositionSide.LONG,
                1 / len(instrument_ids),
            )
            for pair in instrument_ids
        )


@pytest.mark.parametrize("phase", ["add", "reduce", "close"])
@pytest.mark.parametrize("clock", ["funding_only", "inactive_market", "closed_strategy_session"])
async def test_pending_target_needs_a_current_candle_and_open_strategy_session(phase, clock):
    session = "nyse_rth" if clock == "closed_strategy_session" else "always_open"
    engine = Backtester(
        SIGNAL,
        SIGNAL + timedelta(days=5),
        [
            StrategyRun(
                "1d",
                [PAIR],
                PendingPortfolio,
                strategy_id="portfolio",
                capital_weight=1,
                calendar=session,
                strategy_params={"close": phase == "close"},
            )
        ],
        data_dir="/nonexistent",
        market_type="crypto",
        exchange="fixture",
        initial_capital=2000,
        commission_rate=0,
        slippage_rate=0,
        margin_mode="cross",
        maintenance_margin_rate=0.01,
        apply_funding_fee=False,
        pair_session_map={PAIR: "always_open"},
    )
    amount = {"add": 10 - 2e-8, "reduce": 10 + 2e-8, "close": 3}[phase]
    await engine.executor.open_position(
        PAIR, PositionSide.LONG, 100, SIGNAL, amount * 100, strategy_id="portfolio"
    )
    prices = {PAIR: 100}
    engine.executor.mark(prices)
    strategy = engine.strategy_map[(PAIR, "portfolio")]
    target = await prepare_portfolio_target(
        strategy,
        SIGNAL + timedelta(days=1),
        (PAIR,),
        capital_weight=1,
        holdings=holding_inputs(p for _, _, p in engine.executor.get_all_positions()),
    )
    # A persisted incomplete execution, including the tiny tradable remainder
    # seen after floating arithmetic in an earlier phase. The target is frozen.
    state = {
        "target_id": target.identity,
        "capital_basis": "account_equity",
        "budget": 1000,
        "equity": 1000,
        "scale": 1,
        "amounts": {PAIR: 10},
        "dust": {},
        "status": "INCOMPLETE",
    }
    await engine.repository.set_kv("portfolio.backtest.v1:portfolio", state)
    at = SIGNAL + timedelta(days=1, hours=8)
    engine.executor.apply_funding_fee(PAIR, 0.001, 100, at, strategy_id="portfolio")
    held = engine.executor.get_position(PAIR, strategy_id="portfolio")
    assert held.funding_fee == pytest.approx(amount * 100 * 0.001)
    before = len(held.orders)
    extremes = {} if clock == "funding_only" else prices
    engine._active_market_pairs = {PAIR} if clock == "closed_strategy_session" else set()
    await rebalance_portfolios(engine, at, prices, extremes, extremes, set())
    assert engine.executor.get_position(PAIR, strategy_id="portfolio").current_amount == amount
    assert len(held.orders) == before
    assert (await engine.repository.get_kv("portfolio.backtest.v1:portfolio")) == state
    # The same target resumes, with no synthesized OHLC, at the next executable bar.
    next_bar = (
        at.replace(hour=14, minute=30)
        if clock == "closed_strategy_session"
        else SIGNAL + timedelta(days=2)
    )
    engine._active_market_pairs = {PAIR}
    await rebalance_portfolios(engine, next_bar, prices, prices, prices, set())
    remaining = engine.executor.get_position(PAIR, strategy_id="portfolio")
    assert (remaining.current_amount if remaining else 0) == pytest.approx(10)
    assert held.orders[-1].timestamp == next_bar
    final = await engine.repository.get_kv("portfolio.backtest.v1:portfolio")
    assert final["target_id"] == target.identity
    assert final["budget"] == 1000
    assert final["status"] == "COMPLETE"


class MixedTimeframes(HistoricalDataSource):
    def load_ohlcv_data(self, pair, timeframe):
        count, step = (3, timedelta(days=1)) if timeframe == "1d" else (97, timedelta(minutes=30))
        frame = candles([100] * count, start=SIGNAL, step=step)
        for column in ("open", "high", "low", "close"):
            frame[column] = 100.0
        return frame


@pytest.mark.parametrize("phase", ["add", "reduce", "close", "open"])
async def test_shared_instrument_daily_target_waits_through_another_owners_30m_events(phase):
    start = SIGNAL + timedelta(days=1)
    end = SIGNAL + timedelta(days=2)
    source = MixedTimeframes(
        SIGNAL,
        end,
        "/nonexistent",
        "crypto",
        "fixture",
        {PAIR: "always_open"},
    )
    engine = Backtester(
        start,
        end,
        [
            StrategyRun(
                "1d",
                [PAIR],
                PendingPortfolio,
                strategy_id="portfolio",
                capital_weight=0.5,
                strategy_params={"close": phase == "close"},
            ),
            StrategyRun("30m", [PAIR], CrossoverStrategy, strategy_id="fast", capital_weight=0.5),
        ],
        data_dir="/nonexistent",
        market_type="crypto",
        exchange="fixture",
        initial_capital=4000,
        commission_rate=0,
        slippage_rate=0,
        margin_mode="cross",
        maintenance_margin_rate=0.01,
        apply_funding_fee=False,
        pair_session_map={PAIR: "always_open"},
        data_provider=source,
    )
    amount = {"add": 10 - 2e-8, "reduce": 10 + 2e-8, "close": 3, "open": 0}[phase]
    if amount:
        await engine.executor.open_position(
            PAIR, PositionSide.LONG, 100, SIGNAL, amount * 100, strategy_id="portfolio"
        )
    engine.executor.mark({PAIR: 100})
    target = await prepare_portfolio_target(
        engine.strategy_map[(PAIR, "portfolio")],
        start,
        (PAIR,),
        capital_weight=0.5,
        holdings=holding_inputs(p for _, _, p in engine.executor.get_all_positions()),
    )
    await engine.repository.set_kv(
        "portfolio.backtest.v1:portfolio",
        {
            "target_id": target.identity,
            "capital_basis": "account_equity",
            "budget": 1000,
            "equity": 2000,
            "scale": 1,
            "amounts": {PAIR: 10},
            "dust": {},
            "status": "INCOMPLETE",
        },
    )
    trades, _ = await engine.run_async()
    orders = [o for t in trades for o in t.orders if o.tag == "portfolio_rebalance"]
    assert orders
    assert {o.timestamp for o in orders} == {end}
    final = await engine.repository.get_kv("portfolio.backtest.v1:portfolio")
    assert final["target_id"] == target.identity
    assert final["budget"] == 1000
    assert final["status"] == "COMPLETE"


@pytest.mark.parametrize("phase", ["add", "reduce", "close", "open"])
async def test_mixed_events_progress_active_slot_and_keep_inactive_slot(phase):
    active_pair = "BBB/USDT:USDT"
    pairs = (PAIR, active_pair)
    engine = Backtester(
        SIGNAL,
        SIGNAL + timedelta(days=5),
        [
            StrategyRun(
                "1d",
                list(pairs),
                PendingPortfolio,
                strategy_id="portfolio",
                capital_weight=1,
                calendar="always_open",
                strategy_params={"close": phase == "close"},
            )
        ],
        data_dir="/nonexistent",
        market_type="crypto",
        exchange="fixture",
        initial_capital=5000,
        commission_rate=0,
        slippage_rate=0,
        margin_mode="cross",
        maintenance_margin_rate=0.01,
        apply_funding_fee=False,
        pair_session_map=dict.fromkeys(pairs, "always_open"),
    )
    amount = {"add": 10 - 2e-8, "reduce": 10 + 2e-8, "close": 3, "open": 0}[phase]
    for pair, quantity in ((PAIR, amount), (active_pair, 9)):
        if quantity:
            await engine.executor.open_position(
                pair, PositionSide.LONG, 100, SIGNAL, quantity * 100, strategy_id="portfolio"
            )
    prices = dict.fromkeys(pairs, 100)
    engine.executor.mark(prices)
    strategy = engine.strategy_map[(PAIR, "portfolio")]
    target = await prepare_portfolio_target(
        strategy,
        SIGNAL + timedelta(days=1),
        pairs,
        capital_weight=1,
        holdings=holding_inputs(p for _, _, p in engine.executor.get_all_positions()),
    )
    key = "portfolio.backtest.v1:portfolio"
    await engine.repository.set_kv(
        key,
        {
            "target_id": target.identity,
            "capital_basis": "account_equity",
            "budget": 2000,
            "equity": 2000,
            "scale": 1,
            "amounts": dict.fromkeys(pairs, 10),
            "dust": {},
            "status": "INCOMPLETE",
        },
    )
    inactive = engine.executor.get_position(PAIR, strategy_id="portfolio")
    orders_before = len(inactive.orders) if inactive else 0
    at = SIGNAL + timedelta(days=1, hours=8)
    # Even available extremes may be a close mark rather than a current open.
    engine._active_market_pairs = {active_pair}
    await rebalance_portfolios(engine, at, prices, prices, prices, set())
    assert (
        9 < engine.executor.get_position(active_pair, strategy_id="portfolio").current_amount <= 10
    )
    held = engine.executor.get_position(PAIR, strategy_id="portfolio")
    assert (held.current_amount if held else 0) == amount
    assert (len(held.orders) if held else 0) == orders_before
    pending = await engine.repository.get_kv(key)
    assert pending["status"] == "INCOMPLETE"
    assert pending["amounts"] == dict.fromkeys(pairs, 10)
    assert pending["target_id"] == target.identity
    next_bar = SIGNAL + timedelta(days=2)
    engine._active_market_pairs = set(pairs)
    await rebalance_portfolios(engine, next_bar, prices, prices, prices, set())
    resumed = engine.executor.get_position(PAIR, strategy_id="portfolio")
    assert resumed.current_amount == pytest.approx(10)
    assert resumed.side == (PositionSide.SHORT if phase == "close" else PositionSide.LONG)
    assert resumed.orders[-1].timestamp == next_bar
    final = await engine.repository.get_kv(key)
    assert final["status"] == "COMPLETE"
    assert final["budget"] == 2000
    assert final["target_id"] == target.identity

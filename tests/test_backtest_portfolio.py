import sys
from dataclasses import replace
from datetime import timedelta

import pytest
from _live_driver_fixtures import EPOCH, CrossoverStrategy, candles

from ohlryn.backtest.engine import Backtester, StrategyRun
from ohlryn.backtest.engine.data import HistoricalDataSource
from ohlryn.models.trade import PositionSide
from ohlryn.strategy.portfolio import PortfolioRequest, PortfolioWeight

PAIRS = ("AAA/USDT:USDT", "BBB/USDT:USDT", "CCC/USDT:USDT")


class RotatingPortfolio(CrossoverStrategy):
    capital_basis = "account_equity"
    portfolio_rebalance_enable = True
    can_short = True
    retain = False

    def portfolio_request(self, current_time, instrument_ids):
        second = current_time >= EPOCH + timedelta(hours=3)
        signal = EPOCH + timedelta(hours=2 if second else 0)
        return PortfolioRequest(signal, "v1", "data-v1", signal + timedelta(hours=1), 1, 1, 0.05)

    async def portfolio_weights(self, request, instrument_ids):
        if request.signal_at == EPOCH or self.retain:
            return (
                PortfolioWeight(PAIRS[0], PositionSide.LONG, 0.5),
                PortfolioWeight(PAIRS[1], PositionSide.SHORT, 0.5),
            )
        return (
            PortfolioWeight(PAIRS[0], PositionSide.SHORT, 0.5),
            PortfolioWeight(PAIRS[2], PositionSide.LONG, 0.5),
        )


class RealizedPortfolio(RotatingPortfolio):
    capital_basis = "realized"


class Frames(HistoricalDataSource):
    def load_ohlcv_data(self, pair, timeframe):
        level = 110 if pair == PAIRS[0] else 90 if pair == PAIRS[1] else 100
        frame = candles([100, 100, 100, level, level, level])
        # Point candles isolate portfolio ordering from intrabar risk moves.
        for column in ("open", "high", "low", "close"):
            frame[column] = [100, 100, 100, level, level, level]
        return frame


def rotating_engine(retain, instruments=None):
    sessions = dict.fromkeys(PAIRS, "always_open")
    source = Frames(
        start_date=EPOCH,
        end_date=EPOCH + timedelta(hours=6),
        data_dir="/nonexistent",
        market_type="crypto",
        exchange="fixture",
        pair_session_map=sessions,
    )
    engine = Backtester(
        EPOCH,
        EPOCH + timedelta(hours=6),
        [
            StrategyRun(
                "1h",
                list(PAIRS),
                RotatingPortfolio,
                strategy_id="portfolio",
                capital_weight=0.9,
                strategy_params={"retain": retain},
            )
        ],
        data_dir="/nonexistent",
        market_type="crypto",
        exchange="fixture",
        initial_capital=1000,
        commission_rate=0,
        slippage_rate=0,
        margin_mode="isolated",
        maintenance_margin_rate=0.01,
        apply_funding_fee=False,
        pair_session_map=sessions,
        data_provider=source,
        settlement_currency="USDT",
        instruments=instruments,
    )
    return engine


async def test_minimum_skips_one_open_and_rechecks_it_at_the_next_target():
    from ohlryn.backtest.spec import InstrumentSpec, InstrumentType

    engine = rotating_engine(
        False,
        [
            InstrumentSpec(
                p,
                p.split("/")[0],
                "USDT",
                InstrumentType.PERPETUAL,
                min_notional=460 if p == PAIRS[0] else None,
            )
            for p in PAIRS
        ],
    )
    trades, _ = await engine.run_async()
    first = [t for t in trades if t.entry_date < EPOCH + timedelta(hours=3)]
    assert [(t.pair, t.amount) for t in first] == [(PAIRS[1], 4.5)]
    # B's profit lifts the next budget above A's minimum.
    assert {t.pair for t in trades[1:]} == {PAIRS[0], PAIRS[2]}


def second_cycle_rule(kind, **constraint):
    """Instruments of ``kind`` where B is held to ``constraint`` from the second cycle on."""
    from ohlryn.backtest.spec import InstrumentSpec

    since = (EPOCH + timedelta(hours=3)).isoformat()
    rule = {"effective_from": since, "observed_at": since, **constraint}
    return [
        InstrumentSpec(
            p, p.split("/")[0], "USDT", kind, rule_history=[rule] if p == PAIRS[1] else ()
        )
        for p in PAIRS
    ]


async def test_uncloseable_holding_cannot_fund_new_orders():
    # B holds 4.5 units when a minimum of 5 comes into force.
    engine = rotating_engine(False, second_cycle_rule("perpetual", min_quantity=5))
    trades, _ = await engine.run_async()
    # B's 450 stake stays locked when its notional falls to 405. Closing
    # A releases 450 plus 45 profit, in addition to the original 100 free.
    # The tighter bound is the strategy allocation, 1090 * 0.9 - 405.
    second = [t for t in trades if t.entry_date >= EPOCH + timedelta(hours=3)]
    assert {t.pair for t in second} == {PAIRS[0], PAIRS[2]}
    assert all(t.amount * t.entry_price == pytest.approx(288) for t in second)
    state = await engine.repository.get_kv("portfolio.backtest.v1:portfolio")
    assert state["status"] == "COMPLETE"


@pytest.mark.parametrize("kind,closes", [("perpetual", True), ("spot", False)])
async def test_only_a_futures_exit_under_the_minimum_value_closes(monkeypatch, kind, closes):
    """A reduce-only close is exempt from the minimum; a spot sale has no such order."""

    class LongOnly(RotatingPortfolio):
        def portfolio_request(self, current_time, instrument_ids):
            request = super().portfolio_request(current_time, instrument_ids)
            return replace(request, long_count=2, short_count=0)

        async def portfolio_weights(self, request, instrument_ids):
            weights = await super().portfolio_weights(request, instrument_ids)
            return tuple(replace(w, side=PositionSide.LONG) for w in weights)

    module = sys.modules[__name__]
    monkeypatch.setattr(module, "RotatingPortfolio", LongOnly)
    if kind == "spot":
        monkeypatch.setattr(module, "PAIRS", tuple(p.split(":")[0] for p in PAIRS))
    # B's 4.5 units are worth 405 at the second cycle.
    engine = rotating_engine(False, second_cycle_rule(kind, min_notional=430))
    trades, _ = await engine.run_async()
    (exit_,) = [t.orders[-1] for t in trades if t.pair == PAIRS[1]]
    assert (exit_.tag == "portfolio_rebalance") is closes


@pytest.mark.parametrize("retain", [False, True])
async def test_second_cycle_closes_exclusions_and_flips_before_reusing_profit(retain):
    engine = rotating_engine(retain)
    trades, _ = await engine.run_async()
    if retain:
        state = await engine.repository.get_kv("portfolio.backtest.v1:portfolio")
        assert state["status"] == "COMPLETE"
        assert len(trades) == 2
        return
    assert len(trades) == 4
    old = [t for t in trades if t.entry_date < EPOCH + timedelta(hours=3)]
    assert len(old) == 2
    assert all(t.exit_date == EPOCH + timedelta(hours=3) for t in old)
    assert all(t.orders[-1].tag == "portfolio_rebalance" for t in old)
    new = [t for t in trades if t.entry_date == EPOCH + timedelta(hours=3)]
    assert {(t.pair, t.side) for t in new} == {
        (PAIRS[0], PositionSide.SHORT),
        (PAIRS[2], PositionSide.LONG),
    }
    state = await engine.repository.get_kv("portfolio.backtest.v1:portfolio")
    assert state["status"] == "COMPLETE"
    assert state["budget"] == pytest.approx((1000 + 90) * 0.9)
    assert state["scale"] == 1.0


async def test_off_schedule_backtest_prepares_selection_without_opening(monkeypatch):
    monkeypatch.setattr(RotatingPortfolio, "portfolio_rebalance_due", lambda self, now: False)
    sessions = dict.fromkeys(PAIRS, "always_open")
    source = Frames(
        start_date=EPOCH,
        end_date=EPOCH + timedelta(hours=6),
        data_dir="/nonexistent",
        market_type="crypto",
        exchange="fixture",
        pair_session_map=sessions,
    )
    engine = Backtester(
        EPOCH,
        EPOCH + timedelta(hours=6),
        [
            StrategyRun(
                "1h", list(PAIRS), RotatingPortfolio, strategy_id="portfolio", capital_weight=0.9
            )
        ],
        data_dir="/nonexistent",
        market_type="crypto",
        exchange="fixture",
        initial_capital=1000,
        commission_rate=0,
        slippage_rate=0,
        margin_mode="isolated",
        maintenance_margin_rate=0.01,
        apply_funding_fee=False,
        pair_session_map=sessions,
        data_provider=source,
    )
    trades, _ = await engine.run_async()
    assert engine.strategy_map[(PAIRS[0], "portfolio")].portfolio_snapshot is not None
    assert trades == []


@pytest.mark.parametrize("cost", [0, 0.001])
@pytest.mark.parametrize("lot_step", [None, 0.1])
async def test_tradable_reduction_below_five_percent_is_not_complete(lot_step, cost):
    from ohlryn.backtest.spec import InstrumentSpec, InstrumentType
    from ohlryn.models.trade import PositionEffect

    class SmallMoves(Frames):
        def load_ohlcv_data(self, pair, timeframe):
            frame = super().load_ohlcv_data(pair, timeframe)
            level = 103 if pair == PAIRS[0] else 97
            for col in ("open", "high", "low", "close"):
                frame[col] = [100, 100, 100, level, level, level]
            return frame

    sessions = dict.fromkeys(PAIRS, "always_open")
    source = SmallMoves(
        start_date=EPOCH,
        end_date=EPOCH + timedelta(hours=6),
        data_dir="/nonexistent",
        market_type="crypto",
        exchange="fixture",
        pair_session_map=sessions,
    )
    engine = Backtester(
        EPOCH,
        EPOCH + timedelta(hours=6),
        [
            StrategyRun(
                "1h",
                list(PAIRS),
                RotatingPortfolio,
                strategy_id="portfolio",
                capital_weight=0.9,
                strategy_params={"retain": True},
            )
        ],
        data_dir="/nonexistent",
        market_type="crypto",
        exchange="fixture",
        initial_capital=1000,
        settlement_currency="USDT",
        commission_rate=cost,
        slippage_rate=cost,
        margin_mode="isolated",
        maintenance_margin_rate=0.01,
        apply_funding_fee=False,
        pair_session_map=sessions,
        data_provider=source,
        instruments=[
            InstrumentSpec(
                p,
                p.split("/")[0],
                "USDT",
                InstrumentType.PERPETUAL,
                quantity_step=lot_step,
                min_notional=5,
            )
            for p in PAIRS
        ],
    )
    trades, _ = await engine.run_async()
    trade = next(t for t in trades if t.pair == PAIRS[0])
    state = await engine.repository.get_kv("portfolio.backtest.v1:portfolio")
    assert state["scale"] == pytest.approx(1)
    if lot_step:
        from decimal import Decimal

        for t in trades:
            assert all(Decimal(str(o.amount)) % Decimal("0.1") == 0 for o in t.orders)
        assert state["amounts"][PAIRS[0]] == pytest.approx(4.4, abs=0.11)
        if cost == 0:
            assert any(o.position_effect is PositionEffect.REDUCE for o in trade.orders)
        assert all(t.amount * t.entry_price * t.multiplier / t.leverage <= 450 for t in trades)
    else:
        assert state["status"] == "COMPLETE"
        assert state["dust"][PAIRS[0]]["notional"] < 5


async def test_retained_over_dust_cannot_make_a_new_slot_exceed_portfolio_budget():
    from ohlryn.backtest.spec import InstrumentSpec, InstrumentType
    from ohlryn.models.trade import PositionEffect

    class Mixed(RotatingPortfolio):
        async def portfolio_weights(self, request, instrument_ids):
            return (
                PortfolioWeight(PAIRS[0], PositionSide.LONG, 0.5),
                PortfolioWeight(
                    PAIRS[1] if request.signal_at == EPOCH else PAIRS[2], PositionSide.SHORT, 0.5
                ),
            )

    class Prices(Frames):
        def load_ohlcv_data(self, pair, timeframe):
            frame = super().load_ohlcv_data(pair, timeframe)
            level = 103 if pair == PAIRS[0] else 100
            for col in ("open", "high", "low", "close"):
                frame[col] = [100, 100, 100, level, level, level]
            return frame

    sessions = dict.fromkeys(PAIRS, "always_open")
    source = Prices(
        start_date=EPOCH,
        end_date=EPOCH + timedelta(hours=6),
        data_dir="/nonexistent",
        market_type="crypto",
        exchange="fixture",
        pair_session_map=sessions,
    )
    engine = Backtester(
        EPOCH,
        EPOCH + timedelta(hours=6),
        [StrategyRun("1h", list(PAIRS), Mixed, strategy_id="portfolio", capital_weight=0.95)],
        data_dir="/nonexistent",
        market_type="crypto",
        exchange="fixture",
        initial_capital=1000,
        settlement_currency="USDT",
        commission_rate=0,
        slippage_rate=0,
        margin_mode="isolated",
        maintenance_margin_rate=0.01,
        apply_funding_fee=False,
        pair_session_map=sessions,
        data_provider=source,
        instruments=[
            InstrumentSpec(
                p,
                p.split("/")[0],
                "USDT",
                InstrumentType.PERPETUAL,
                quantity_step=0.1 if p == PAIRS[0] else 0.001,
                min_notional=20 if p == PAIRS[0] else None,
            )
            for p in PAIRS
        ],
    )
    trades, _ = await engine.run_async()
    state = await engine.repository.get_kv("portfolio.backtest.v1:portfolio")
    actual = sum(
        (
            t.amount
            + sum(
                o.amount
                if o.position_effect is PositionEffect.ADD
                else -o.amount
                if o.position_effect is PositionEffect.REDUCE
                else 0
                for o in t.orders
            )
        )
        * (103 if t.pair == PAIRS[0] else 100)
        for t in trades
        if t.pair != PAIRS[1]
    )
    assert actual <= state["budget"]
    # C's remaining delta is tradable, so margin exhaustion cannot be called dust.
    assert state["status"] == "INCOMPLETE"


@pytest.mark.parametrize("mark", [300, 10])
@pytest.mark.parametrize("default_basis", ["account_equity", "realized"])
@pytest.mark.parametrize("capital_basis", [None, "realized", "account_equity"])
@pytest.mark.parametrize("seam_adjustment", [0, 37])
async def test_native_portfolio_budget_uses_callback_capital_path(
    monkeypatch, mark, default_basis, capital_basis, seam_adjustment
):
    from ohlryn.backtest.engine.portfolio import rebalance_portfolios

    engine = Backtester(
        EPOCH,
        EPOCH + timedelta(hours=6),
        [
            StrategyRun(
                "1h",
                list(PAIRS),
                RotatingPortfolio if default_basis == "account_equity" else RealizedPortfolio,
                strategy_id="portfolio",
                capital_weight=0.3,
                strategy_params={} if capital_basis is None else {"capital_basis": capital_basis},
            ),
            StrategyRun(
                "1h", [PAIRS[2]], CrossoverStrategy, strategy_id="other", capital_weight=0.7
            ),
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
        pair_session_map=dict.fromkeys(PAIRS, "always_open"),
    )
    await engine.executor.open_position(
        PAIRS[2],
        PositionSide.LONG,
        100,
        EPOCH,
        200,
        strategy_id="other",
    )
    prices = {PAIRS[0]: 100, PAIRS[1]: 100, PAIRS[2]: mark}
    engine.executor.mark(prices)
    original = type(engine.executor).get_capital
    calls = []

    def capital(executor, strategy_id=None, *, include_unrealized=False):
        value = original(executor, strategy_id, include_unrealized=include_unrealized)
        calls.append((strategy_id, include_unrealized))
        return value + seam_adjustment if include_unrealized else value

    monkeypatch.setattr(type(engine.executor), "get_capital", capital)
    chosen_basis = capital_basis or default_basis
    include = chosen_basis != "realized"
    expected = (2000 + (2 * (mark - 100) if include else 0)) * 0.3
    expected += seam_adjustment if include else 0
    strategy = engine.strategy_map[(PAIRS[0], "portfolio")]
    assert strategy.get_capital(include_unrealized=include) == pytest.approx(expected)
    calls.clear()
    await rebalance_portfolios(engine, EPOCH + timedelta(hours=1), prices, prices, prices, set())
    state = await engine.repository.get_kv("portfolio.backtest.v1:portfolio")
    assert state["budget"] == pytest.approx(expected)
    assert ("portfolio", include) in calls
    assert state["capital_basis"] == chosen_basis
    # Changing settings cannot resize an already frozen legacy target.
    strategy.capital_basis = "realized" if include else "account_equity"
    from ohlryn.strategy.portfolio import PortfolioTargetError

    with pytest.raises(PortfolioTargetError, match="frozen portfolio target"):
        await rebalance_portfolios(
            engine, EPOCH + timedelta(hours=1), prices, prices, prices, set()
        )


def test_a_portfolio_cannot_fill_after_the_close():
    # Its target orders on its own schedule, so the option would do nothing.
    sessions = dict.fromkeys(PAIRS, "always_open")
    with pytest.raises(ValueError, match="portfolio target orders on its own schedule"):
        Backtester(
            EPOCH,
            EPOCH + timedelta(hours=6),
            [
                StrategyRun(
                    "1h",
                    list(PAIRS),
                    RotatingPortfolio,
                    strategy_id="portfolio",
                    calendar="cme_globex",
                    after_close_fill="immediate",
                )
            ],
            data_dir="/nonexistent",
            market_type="crypto",
            exchange="fixture",
            initial_capital=1000,
            commission_rate=0,
            slippage_rate=0,
            margin_mode="isolated",
            maintenance_margin_rate=0.01,
            apply_funding_fee=False,
            pair_session_map=sessions,
        )


def test_rule_at_marks_a_time_before_the_history_as_unknown():
    from datetime import UTC, datetime

    from ohlryn.backtest.engine.portfolio import rule_at
    from ohlryn.backtest.spec import InstrumentSpec, InstrumentType
    from ohlryn.strategy.quantity import PortfolioQuantityRule

    start = datetime(2026, 3, 1, tzinfo=UTC)
    history = [
        {"effective_from": start.isoformat(), "observed_at": start.isoformat(), "min_quantity": 1}
    ]
    bare = InstrumentSpec("A", "A", "USD", InstrumentType.SPOT)
    dated = InstrumentSpec("A", "A", "USD", InstrumentType.SPOT, rule_history=history)

    rule, record = rule_at(bare, start)
    assert rule == PortfolioQuantityRule()
    assert (record["source"], record["missing"]) == ("continuous", False)
    rule, record = rule_at(dated, start - timedelta(seconds=1))
    assert rule == PortfolioQuantityRule()
    assert (record["source"], record["missing"]) == ("continuous", True)
    # In force from its own instant; a naive engine time is UTC.
    rule, record = rule_at(dated, start.replace(tzinfo=None))
    assert rule == PortfolioQuantityRule(min_quantity=1)
    assert (record["source"], record["missing"]) == ("history", False)

"""What the declared instrument registry decides once the engine reads it.

The registry is `instruments[]` in a resolved specification. Before this
contract the engine invented its own metadata on first fill, so a declared
contract multiplier reached the artifact and nothing else. These checks pin the
two halves of closing that gap: the registry arrives from the document, and the
multiplier it declares means the same thing in every number one run publishes.

The central property is deliberately narrow. Sizing is stake-driven -- a
strategy states the quote-currency margin it wants to commit -- so a contract
multiplier changes the *unit quantity is counted in* and nothing about the
money. A run on a 2x contract holds half as many contracts over the same
notional, pays the same commission, and realizes the same profit. Any number
that moves between the two runs is a place where quantity leaked into money.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest
from _engine_backtest import (
    _EPOCH,
    _PAIR,
    _TIMEFRAME,
    Backtester,
    StrategyRun,
    _EnterThenExitStrategy,
    _frame,
    _FrameDataSource,
)

from ohlryn.backtest.engine.assembly import build_engine
from ohlryn.backtest.engine.market import MarketType
from ohlryn.backtest.spec import InstrumentSpec
from ohlryn.models.trade import OrderType, PositionEffect, TakeProfitRequest

_CLOSES = [100.0, 100.0, 110.0, 120.0, 120.0]
_COMMISSION = 0.0005
_SLIPPAGE = 0.0002


def _instrument(multiplier: int | float, *, pair: str = _PAIR) -> InstrumentSpec:
    return InstrumentSpec(
        id=pair,
        currency="EXAMPLE",
        settlement_currency="USDT",
        instrument_type="spot",
        multiplier=multiplier,
    )


def _run(
    multiplier: int | float, *, instruments=None, strategy_cls=None, placement="local", costs=None
) -> Backtester:
    start = _EPOCH
    end = _EPOCH + timedelta(hours=len(_CLOSES))
    provider = _FrameDataSource(
        _frame(_CLOSES),
        start_date=start,
        end_date=end,
        data_dir="/nonexistent",
        market_type=MarketType.CRYPTO,
        exchange="example-venue",
        pair_session_map={_PAIR: "always_open"},
    )
    engine = Backtester(
        start_date=start,
        end_date=end,
        strategy_runs=[
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=[_PAIR],
                strategy_cls=strategy_cls or _EnterThenExitStrategy,
                strategy_id="example",
                take_profit_placement=placement,
            )
        ],
        data_dir="/nonexistent",
        market_type="crypto",
        exchange="example-venue",
        initial_capital=1_000.0,
        commission_rate=_COMMISSION,
        strategy_cost_models={"example": costs} if costs else None,
        slippage_rate=_SLIPPAGE,
        margin_mode="cross",
        maintenance_margin_rate=0.01,
        apply_funding_fee=False,
        pair_session_map={_PAIR: "always_open"},
        data_provider=provider,
        instruments=(_instrument(multiplier),) if instruments is None else instruments,
        settlement_currency="USDT",
    )
    engine.run()
    return engine


def _money(engine: Backtester) -> dict:
    """Every published number a contract multiplier must leave untouched."""

    trades = list(engine.repository.trades)
    return {
        "capital": engine.executor.current_capital,
        "equity": [
            (row["capital"], row["equity"], row["min_equity"], row["max_equity"])
            for row in engine.executor.equity_curve
        ],
        "trades": [(trade.pnl, trade.fees, trade.slippage) for trade in trades],
        "orders": [
            (order.stake_amount, order.fees, order.slippage)
            for trade in trades
            for order in trade.orders
        ],
    }


def _quantities(engine: Backtester) -> list[float]:
    return [order.amount for trade in engine.repository.trades for order in trade.orders]


def test_a_contract_multiplier_counts_quantity_without_moving_money() -> None:
    plain = _run(1)
    doubled = _run(2)

    assert _money(doubled) == _money(plain)

    plain_quantities = _quantities(plain)
    assert plain_quantities, "the run must trade for the comparison to mean anything"
    assert _quantities(doubled) == pytest.approx([q / 2 for q in plain_quantities])


def test_the_engine_reads_the_declared_registry_instead_of_inventing_one() -> None:
    engine = _run(2)

    instrument = engine.executor.instrument(_PAIR)
    assert instrument.multiplier == 2
    assert instrument.currency == "EXAMPLE"
    assert instrument.settlement_currency == "USDT"
    assert instrument.instrument_type == "spot"


def test_a_registry_that_omits_a_traded_instrument_is_refused() -> None:
    with pytest.raises(Exception, match="registry"):
        _run(1, instruments=(_instrument(1, pair="OTHER/USDT"),))


def _document(multiplier: int | float) -> dict:
    from test_engine_assembly import _spec_document

    document = _spec_document()
    document["strategies"][0]["instruments"][0]["multiplier"] = multiplier
    return document


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """A config directory with candles and strategy sources beside it."""

    import pandas as pd
    from test_engine_assembly import _STRATEGY

    strategies = tmp_path / "workspace" / "strategies"
    strategies.mkdir(parents=True)
    (strategies / "example.py").write_text(_STRATEGY, encoding="utf-8")

    candles = tmp_path / "data" / "example-venue"
    candles.mkdir(parents=True)
    frame = pd.DataFrame(
        {
            "date": pd.date_range("2026-01-01", periods=6, freq="1h", tz="UTC"),
            "open": [100.0] * 6,
            "high": [101.0] * 6,
            "low": [99.0] * 6,
            "close": [100.0] * 6,
            "volume": [10.0] * 6,
        }
    )
    frame.to_feather(candles / "EXAMPLE_USDT-1h.feather")
    return tmp_path


def _built(root: Path, multiplier: int | float) -> Backtester:
    from ohlryn.config import load_backtest_spec

    path = root / "config.json"
    path.write_text(json.dumps(_document(multiplier)), encoding="utf-8")
    return build_engine(load_backtest_spec(path.read_text(encoding="utf-8")), config_root=root)


def test_assembly_hands_the_document_registry_to_the_engine(workspace: Path) -> None:
    engine = _built(workspace, 5)

    assert engine.executor.instrument(_PAIR).multiplier == 5


def test_the_engine_ledger_settles_in_the_account_currency(workspace: Path) -> None:
    """A USDT account registering a USDT instrument is the whole point.

    The engine used to hold both sides at a private `QUOTE` literal, which made
    the ledger's single-settlement-currency check compare a constant with
    itself. Building from a document that says USDT is what makes it a check.
    """

    engine = _built(workspace, 1)

    assert engine.executor.settlement_currency == "USDT"


_HEDGE_LONG = "AAA/USDT"
# The same underlying under a name its id does not spell. Keyed by the id's own
# prefix these two look like different assets; keyed by the declared currency
# they are one, which is the difference this case is here to hold.
_HEDGE_SHORT = "ZZZ/USDT:USDT"


def _hedge_instruments() -> tuple[InstrumentSpec, ...]:
    return (
        InstrumentSpec(
            id=_HEDGE_LONG,
            currency="AAA",
            settlement_currency="USDT",
            instrument_type="spot",
            multiplier=1,
        ),
        # Four base units per contract against the long leg's one. The two
        # legs are then only flat once the multiplier is counted: by raw
        # contract count the book looks net long and would take a shock.
        InstrumentSpec(
            id=_HEDGE_SHORT,
            currency="AAA",
            settlement_currency="USDT",
            instrument_type="perpetual",
            multiplier=4,
        ),
    )


def test_netting_reads_both_the_underlying_and_the_contract_size_it_is_told() -> None:
    """A hedge nets only if both halves of the registry are read.

    The long leg is marked at its low and the short at its high when the two
    are treated as separate assets, which charges the candle range twice for
    exposure that is not there. Two things have to come from the registry for
    this book to net: the underlying, which the ids deliberately do not spell,
    and the contract size, without which the two legs are not the same size.
    """

    from _engine_backtest import _build, _BuyingStrategy, _SellingStrategy

    closes = [100.0, 100.0, 100.0, 100.0]
    _, equity = _build(
        _BuyingStrategy,
        closes,
        portfolio_margin=True,
        pair_frames={_HEDGE_SHORT: _frame(closes, band=0.02)},
        instruments=_hedge_instruments(),
        settlement_currency="USDT",
        strategy_runs=[
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=[_HEDGE_LONG],
                strategy_cls=_BuyingStrategy,
                strategy_id="long_leg",
                strategy_params={"stake": 100.0},
            ),
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=[_HEDGE_SHORT],
                strategy_cls=_SellingStrategy,
                strategy_id="short_leg",
                strategy_params={"stake": 100.0},
            ),
        ],
    ).run()

    held = equity.loc[_EPOCH + timedelta(hours=2)]
    assert held["min_equity"] == pytest.approx(held["equity"])
    assert held["max_equity"] == pytest.approx(held["equity"])


class _PartialTakeProfitStrategy(_EnterThenExitStrategy):
    """Hold a position and take half of it off exactly once.

    The request is withdrawn after it fires on purpose. A fractional take
    profit left standing re-fires within the same candle and halves the
    position toward a denormal, which is its own question and not this one.
    """

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = 0
        return rows

    async def custom_take_profit(self, current_time, trade, current_rate, side, context):
        from ohlryn.models.trade import TakeProfitRequest

        if getattr(self, "_taken", False):
            return None
        self._taken = True
        return TakeProfitRequest(price=110.0, percent=0.5)


def _reduces(engine: Backtester):
    return [
        order
        for trade in engine.repository.trades
        for order in trade.orders
        if order.position_effect is PositionEffect.REDUCE
    ]


def test_a_partial_take_profit_takes_the_same_fraction_off_any_contract() -> None:
    """A reduce stated as a fraction of quantity is a round trip through stake.

    The engine turns the fraction into a quantity, the quantity into a stake,
    and the executor turns that stake back into a quantity. A multiplier
    dropped from either leg of that trip closes the wrong size, and because
    the two legs are symmetric only the size -- not the arithmetic -- says so.
    """

    plain = _run(1, strategy_cls=_PartialTakeProfitStrategy)
    doubled = _run(2, strategy_cls=_PartialTakeProfitStrategy)

    plain_reduces = _reduces(plain)
    assert len(plain_reduces) == 1, "the case must take exactly one partial profit"

    entry = plain.repository.trades[0].orders[0]
    # Roughly half, not exactly: the fraction round-trips through a stake and
    # the two legs are priced on either side of the slippage, which is a
    # pre-existing asymmetry this case is not about.
    assert plain_reduces[0].amount == pytest.approx(entry.amount * 0.5, rel=1e-3)

    assert _reduces(doubled)[0].amount == pytest.approx(plain_reduces[0].amount / 2)
    assert _money(doubled) == _money(plain)


def _hedged_liquidation(
    maintenance_margin_rate: float,
    band: float,
    *,
    netted: bool = True,
    long_stake: float = 400.0,
    short_stake: float = 400.0,
):
    """Run a flat hedge through a cross account with a wide intra-candle range."""

    from _engine_backtest import _build, _BuyingStrategy, _SellingStrategy

    # Levered enough that marking each leg against itself costs more than the
    # account can absorb; unlevered the double charge is noise.
    long_cls = type("_LeveredBuying", (_BuyingStrategy,), {"custom_leverage": 5})
    short_cls = type("_LeveredSelling", (_SellingStrategy,), {"custom_leverage": 5})

    closes = [100.0, 100.0, 100.0, 100.0]
    trades, _ = _build(
        long_cls,
        closes,
        margin_mode="cross",
        portfolio_margin=netted,
        maintenance_margin_rate=maintenance_margin_rate,
        pair_frames={
            _HEDGE_LONG: _frame(closes, band=band),
            _HEDGE_SHORT: _frame(closes, band=band),
        },
        instruments=_hedge_instruments(),
        settlement_currency="USDT",
        strategy_runs=[
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=[_HEDGE_LONG],
                strategy_cls=long_cls,
                strategy_id="long_leg",
                strategy_params={"stake": long_stake},
            ),
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=[_HEDGE_SHORT],
                strategy_cls=short_cls,
                strategy_id="short_leg",
                strategy_params={"stake": short_stake},
            ),
        ],
    ).run()
    return [trade.custom_data.get("exit_tag") for trade in trades]


def test_liquidation_marks_the_book_the_way_the_equity_curve_does() -> None:
    """The cross liquidation check nets the same hedge the equity curve nets.

    Two halves have to hold, and each one alone is satisfiable by doing
    nothing. A flat hedge must *not* be liquidated -- marked leg by leg it
    takes the candle range twice and breaches maintenance on a charge it never
    incurs. A net-long book must still *be* liquidated -- netting reduces the
    shock, it does not remove it, and a check that simply stopped shocking
    would pass the first half and fail here.
    """

    flat = {"maintenance_margin_rate": 0.15, "band": 0.1}
    assert "liquidation" not in _hedged_liquidation(**flat)
    assert "liquidation" in _hedged_liquidation(**flat, netted=False)

    directional = {
        "maintenance_margin_rate": 0.16,
        "band": 0.1,
        "long_stake": 800.0,
        "short_stake": 200.0,
    }
    assert "liquidation" in _hedged_liquidation(**directional)


def test_an_undeclared_contract_multiplier_stays_absent_and_counts_base_units() -> None:
    """Absent is not one, even though absent counts like one.

    No supported venue publishes a contract multiplier, so requiring one makes
    every document assert a contract convention it was never told about. An
    instrument that declares none is counted in its own base asset -- the same
    arithmetic as a declared `1` -- while the record keeps saying nothing,
    which is what lets a later reader tell "nobody stated it" from "stated as
    one".
    """

    undeclared = InstrumentSpec(
        id=_PAIR,
        currency="EXAMPLE",
        settlement_currency="USDT",
        instrument_type="spot",
    )

    assert undeclared.multiplier is None
    assert undeclared.contract_size == 1
    assert undeclared != _instrument(1)

    assert _money(_run(1, instruments=(undeclared,))) == _money(_run(1))
    assert _quantities(_run(1, instruments=(undeclared,))) == _quantities(_run(1))


@pytest.mark.parametrize("portion", [0.5, 1.0])
@pytest.mark.parametrize(
    ("level", "fill", "rate"),
    [(110.5, 110.5, 0.0001), (109.0, 110.0, _COMMISSION), (115.0, 120.0, 0.0001)],
)
def test_limit_profit_costs_follow_the_fill_and_settle_in_the_account(portion, level, fill, rate):
    from ohlryn.backtest.spec import CostComponentSpec, CostModelSpec, FundingCostSpec

    class LimitProfit(_PartialTakeProfitStrategy):
        async def custom_take_profit(self, current_time, trade, current_rate, side, context):
            if len(trade.orders) > 1:
                return None
            return TakeProfitRequest(level, percent=portion, order_type=OrderType.LIMIT)

    costs = CostModelSpec(
        commission=CostComponentSpec(True, "proportional", _COMMISSION),
        slippage=CostComponentSpec(True, "proportional", _SLIPPAGE),
        maker_commission=CostComponentSpec(True, "proportional", 0.0001),
        funding=FundingCostSpec(False),
    )
    engine = _run(2, strategy_cls=LimitProfit, placement="venue", costs=costs)
    trade = engine.repository.trades[0]
    entry, target = trade.orders[:2]
    assert target.order_type is OrderType.LIMIT
    assert target.amount == pytest.approx(entry.amount * portion)
    assert target.avg_price == fill and target.slippage == 0
    assert target.fees == pytest.approx(target.amount * fill * 2 * rate)
    assert engine.executor.current_capital == pytest.approx(1000 + trade.pnl - trade.fees)

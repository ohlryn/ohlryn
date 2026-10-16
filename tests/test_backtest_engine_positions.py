"""Position-manager fills: the reduce that a position cannot cover.

A reduce larger than the position is promoted to a full close. The promotion
runs in the parent :class:`PositionManager`, but the book it closes against is
keyed by the subclass, so the close has to carry the key the subclass uses.
"""

import asyncio
import inspect
from datetime import datetime

import pytest

from ohlryn.backtest.engine.market import MarketType
from ohlryn.backtest.engine.positions import EnsemblePositionManager, PositionManager
from ohlryn.backtest.engine.repository import InMemoryRepository
from ohlryn.backtest.spec import CostComponentSpec, CostModelSpec, FundingCostSpec
from ohlryn.models.trade import PositionEffect, PositionSide

TS = datetime(2024, 1, 1)


def make_epm(
    initial_capital: float = 1000.0,
    strategy_weights: dict[str, float] | None = None,
    commission_rate: float = 0.0,
    slippage_rate: float = 0.0,
) -> EnsemblePositionManager:
    return EnsemblePositionManager(
        initial_capital=initial_capital,
        commission_rate=commission_rate,
        slippage_rate=slippage_rate,
        market_type=MarketType.CRYPTO,
        repository=InMemoryRepository(),
        strategy_weights=strategy_weights or {"A": 0.5, "B": 0.5},
    )


def test_equity_is_realized_capital_plus_unrealized_profit_at_the_marked_price() -> None:
    """A single-strategy manager's equity is its own get_total_equity, marked."""

    async def exercise() -> None:
        pm = PositionManager(
            initial_capital=1000.0,
            commission_rate=0.0,
            slippage_rate=0.0,
            market_type=MarketType.CRYPTO,
            repository=InMemoryRepository(),
        )
        await pm.open_position("BTC/USDT", PositionSide.LONG, 100.0, TS, 200.0)

        pm.mark({"BTC/USDT": 110.0})

        assert pm.get_equity() == pytest.approx(pm.current_capital + 20.0)
        assert pm.get_capital("A", include_unrealized=True) == pytest.approx(
            pm.current_capital + 20.0
        )

    asyncio.run(exercise())


def test_equity_omits_a_pair_the_last_mark_did_not_cover() -> None:
    """A missing mark degrades the same way get_total_equity already does."""

    async def exercise() -> None:
        pm = PositionManager(
            initial_capital=1000.0,
            commission_rate=0.0,
            slippage_rate=0.0,
            market_type=MarketType.CRYPTO,
            repository=InMemoryRepository(),
        )
        await pm.open_position("BTC/USDT", PositionSide.LONG, 100.0, TS, 200.0)

        assert pm.get_equity() == pytest.approx(pm.current_capital)
        with pytest.raises(ValueError, match="account equity"):
            pm.get_capital(include_unrealized=True)

    asyncio.run(exercise())


def test_ensemble_equity_counts_only_the_asking_strategys_own_positions() -> None:
    """One strategy's equity is not moved by another strategy's open position.

    Capital is weighted the way get_capital already weights it -- it is a
    shared pool -- but unrealized profit is not: it sits in a position keyed
    to one strategy, not a share of the pool every strategy draws on.
    """

    async def exercise() -> None:
        epm = make_epm(initial_capital=2000.0, strategy_weights={"A": 0.5, "B": 0.5})
        await epm.open_position("BTC/USDT", PositionSide.LONG, 100.0, TS, 200.0, strategy_id="A")
        await epm.open_position("ETH/USDT", PositionSide.LONG, 50.0, TS, 100.0, strategy_id="B")

        epm.mark({"BTC/USDT": 110.0, "ETH/USDT": 40.0})

        # A: +20 on its own position, none of B's -20.
        assert epm.get_equity("A") == pytest.approx(epm.current_capital * 0.5 + 20.0)
        # B: -20 on its own position, none of A's +20.
        assert epm.get_equity("B") == pytest.approx(epm.current_capital * 0.5 - 20.0)
        # The account total sees both.
        assert epm.get_equity() == pytest.approx(epm.current_capital + 20.0 - 20.0)

    asyncio.run(exercise())


def test_ensemble_fills_apply_each_strategys_cost_model() -> None:
    async def exercise() -> None:
        expensive = CostModelSpec(
            commission=CostComponentSpec(True, "proportional", 0.01),
            slippage=CostComponentSpec(True, "proportional", 0.02),
            funding=FundingCostSpec(False),
        )
        epm = EnsemblePositionManager(
            initial_capital=2_000,
            commission_rate=0,
            slippage_rate=0,
            market_type=MarketType.CRYPTO,
            repository=InMemoryRepository(),
            strategy_weights={"cheap": 0.5, "expensive": 0.5},
            strategy_cost_models={"expensive": expensive},
        )

        cheap = await epm.open_position(
            "BTC/USDT", PositionSide.LONG, 100, TS, 100, strategy_id="cheap"
        )
        costly = await epm.open_position(
            "ETH/USDT", PositionSide.LONG, 100, TS, 100, strategy_id="expensive"
        )

        assert cheap is not None and costly is not None
        assert cheap.entry_price == 100
        assert cheap.fees == 0
        assert costly.entry_price == 102
        assert costly.fees == pytest.approx(1)
        assert costly.slippage == pytest.approx(2)

    asyncio.run(exercise())


def test_decrease_beyond_holding_closes_the_ensemble_position() -> None:
    """A reduce past the holding closes it instead of failing on the book key."""

    async def exercise() -> None:
        epm = make_epm(initial_capital=2000.0)
        await epm.open_position("BTC/USDT", PositionSide.LONG, 100.0, TS, 200.0, strategy_id="A")

        order = await epm.adjust_position(
            "BTC/USDT", -500.0, 110.0, TS, tag="full_exit", strategy_id="A"
        )

        assert order is not None
        assert order.position_effect == PositionEffect.CLOSE
        assert order.tag == "full_exit"
        assert epm.get_position("BTC/USDT", strategy_id="A") is None

    asyncio.run(exercise())


def test_a_reduce_promotes_at_exactly_the_held_amount() -> None:
    """The threshold is inclusive: an exact-size reduce closes, one below it reduces.

    Zero slippage is load-bearing, not incidental. The requested size is measured
    at the slipped exit price while the holding is measured at the slipped entry
    price, so under any nonzero rate no round stake lands on the boundary and the
    exact leg would quietly become another oversized-reduce case.
    """

    async def exercise() -> None:
        exact = make_epm(initial_capital=2000.0, slippage_rate=0.0)
        await exact.open_position("BTC/USDT", PositionSide.LONG, 100.0, TS, 200.0, strategy_id="A")
        exact_order = await exact.adjust_position("BTC/USDT", -200.0, 100.0, TS, strategy_id="A")

        assert exact_order is not None
        assert exact_order.position_effect == PositionEffect.CLOSE
        assert exact.get_position("BTC/USDT", strategy_id="A") is None

        under = make_epm(initial_capital=2000.0, slippage_rate=0.0)
        await under.open_position("BTC/USDT", PositionSide.LONG, 100.0, TS, 200.0, strategy_id="A")
        under_order = await under.adjust_position("BTC/USDT", -199.0, 100.0, TS, strategy_id="A")

        assert under_order is not None
        assert under_order.position_effect == PositionEffect.REDUCE
        assert under.get_position("BTC/USDT", strategy_id="A") is not None

    asyncio.run(exercise())


def test_the_promoted_close_settles_the_strategy_being_reduced() -> None:
    """A promoted close settles the leg being reduced and no other.

    Both legs are long and identically sized, so the strategy id is the only
    thing that can tell them apart. Reducing the second strategy's leg has to
    close that leg: an id fixed anywhere but the trade under reduction settles
    the wrong position. Whether the id travels as a parameter or is derived from
    the trade is not observable from here -- the caller's id and the trade's are
    the same value by construction -- so that choice is the reviewer's to keep.
    """

    async def exercise() -> None:
        epm = make_epm(initial_capital=2000.0)
        await epm.open_position("BTC/USDT", PositionSide.LONG, 100.0, TS, 200.0, strategy_id="A")
        await epm.open_position("BTC/USDT", PositionSide.LONG, 100.0, TS, 200.0, strategy_id="B")

        order = await epm.adjust_position("BTC/USDT", -500.0, 110.0, TS, strategy_id="B")

        assert order is not None
        assert order.position_effect == PositionEffect.CLOSE
        assert epm.get_position("BTC/USDT", strategy_id="B") is None
        remaining = epm.get_position("BTC/USDT", strategy_id="A")
        assert remaining is not None
        assert remaining.strategy_id == "A"

        closed = await epm.repository.get_trades()
        assert [trade.strategy_id for trade in closed] == ["B"]

    asyncio.run(exercise())


def test_decrease_beyond_holding_leaves_the_other_strategy_untouched() -> None:
    """The promoted close settles one strategy's leg of the pair, not both."""

    async def exercise() -> None:
        epm = make_epm(initial_capital=2000.0)
        await epm.open_position("BTC/USDT", PositionSide.LONG, 100.0, TS, 200.0, strategy_id="A")
        await epm.open_position("BTC/USDT", PositionSide.SHORT, 100.0, TS, 200.0, strategy_id="B")

        await epm.adjust_position("BTC/USDT", -500.0, 110.0, TS, strategy_id="A")

        assert epm.get_position("BTC/USDT", strategy_id="A") is None
        remaining = epm.get_position("BTC/USDT", strategy_id="B")
        assert remaining is not None
        assert remaining.side == PositionSide.SHORT

    asyncio.run(exercise())


def test_decrease_beyond_holding_settles_the_same_way_for_both_managers() -> None:
    """Amount, fees, slippage, fill price, capital and PnL do not depend on the manager."""

    async def exercise() -> None:
        single = PositionManager(
            initial_capital=2000.0,
            commission_rate=0.001,
            slippage_rate=0.0005,
            market_type=MarketType.CRYPTO,
            repository=InMemoryRepository(),
        )
        ensemble = make_epm(
            initial_capital=2000.0,
            strategy_weights={"A": 1.0},
            commission_rate=0.001,
            slippage_rate=0.0005,
        )

        await single.open_position("BTC/USDT", PositionSide.LONG, 100.0, TS, 200.0)
        await ensemble.open_position(
            "BTC/USDT", PositionSide.LONG, 100.0, TS, 200.0, strategy_id="A"
        )

        single_order = await single.adjust_position("BTC/USDT", -500.0, 110.0, TS, tag="full_exit")
        ensemble_order = await ensemble.adjust_position(
            "BTC/USDT", -500.0, 110.0, TS, tag="full_exit", strategy_id="A"
        )

        assert single_order is not None
        assert ensemble_order is not None

        # The single-strategy path is pinned by absolute value. Comparing the two
        # managers alone would pass a regression in the shared parent that moved
        # both of them the same way. Measured against the pre-fix code.
        assert single_order.amount == pytest.approx(1.999000499750125)
        assert single_order.avg_price == pytest.approx(109.945)
        assert single_order.fees == pytest.approx(0.21978010994502747)
        assert single_order.slippage == pytest.approx(0.1)
        assert single.current_capital == pytest.approx(2019.3603298350824)

        assert ensemble_order.position_effect == single_order.position_effect
        assert ensemble_order.amount == pytest.approx(single_order.amount)
        assert ensemble_order.fees == pytest.approx(single_order.fees)
        assert ensemble_order.slippage == pytest.approx(single_order.slippage)
        assert ensemble_order.avg_price == pytest.approx(single_order.avg_price)
        assert ensemble.current_capital == pytest.approx(single.current_capital)

        single_trade = (await single.repository.get_trades())[0]
        ensemble_trade = (await ensemble.repository.get_trades())[0]
        assert single_trade.pnl == pytest.approx(19.78010994502748)
        assert ensemble_trade.pnl == pytest.approx(single_trade.pnl)

    asyncio.run(exercise())


def test_decrease_beyond_holding_closes_a_short_position() -> None:
    """A short promotes the same way: the exit flips side and books the gain."""

    async def exercise() -> None:
        epm = make_epm(initial_capital=2000.0, strategy_weights={"A": 1.0})
        await epm.open_position("BTC/USDT", PositionSide.SHORT, 100.0, TS, 200.0, strategy_id="A")

        order = await epm.adjust_position(
            "BTC/USDT", -500.0, 90.0, TS, tag="full_exit", strategy_id="A"
        )

        assert order is not None
        assert order.position_effect == PositionEffect.CLOSE
        assert order.side == PositionSide.LONG
        assert epm.get_position("BTC/USDT", strategy_id="A") is None
        closed = (await epm.repository.get_trades())[0]
        assert closed.pnl == pytest.approx(20.0)

    asyncio.run(exercise())


def test_close_position_carries_strategy_id_through_the_hierarchy() -> None:
    """Parent logic can only keep a widened key if the close accepts one.

    Dropping ``strategy_id`` from the base signature brings this crash back, so
    the parameter is pinned here, and so is the pairing: a subclass that widens
    the book key has to accept the same argument on its own close.
    """
    assert "strategy_id" in inspect.signature(PositionManager.close_position).parameters

    def subclasses(cls: type) -> "list[type]":
        found = []
        for sub in cls.__subclasses__():
            found.append(sub)
            found.extend(subclasses(sub))
        return found

    for cls in subclasses(PositionManager):
        if "_trade_key" not in vars(cls) or "close_position" not in vars(cls):
            continue
        assert "strategy_id" in inspect.signature(cls.close_position).parameters, cls.__name__


def test_the_reduce_seam_takes_no_strategy_id() -> None:
    """``_decrease_position`` derives the id; it must not also accept one.

    Accepting one would let a caller pass an id that disagrees with the trade
    being reduced, and the promoted close would settle a different leg. The
    absence is the whole guarantee, and nothing else enforces it -- mypy is
    switched off for this package -- so it is asserted rather than assumed.
    """
    assert "strategy_id" not in inspect.signature(PositionManager._decrease_position).parameters


@pytest.mark.parametrize(
    ("price", "leverage"),
    [
        (60000.0, 1),  # high-price asset, e.g. BTC
        (0.0009, 1),  # low-price, high-quantity asset, e.g. 1000SATS
        (60000.0, 3),  # leveraged, high-price asset
        (0.0009, 3),  # leveraged, low-price, high-quantity asset
    ],
)
def test_partial_reduce_slippage_is_denominated_in_stake_dollars(
    price: float, leverage: int
) -> None:
    """A partial reduce's slippage tracks ``slippage_rate`` of the stake reduced.

    OPEN/ADD/CLOSE all price slippage as ``slippage_rate`` of the dollar stake
    involved, independent of the unit price or quantity of the underlying
    asset. Before the fix, REDUCE priced it against the raw, unleveraged
    quantity instead, so a cheap, high-quantity asset like 1000SATS could book
    slippage many times its stake while an expensive asset like BTC booked
    almost none for the same dollar-and-rate inputs.
    """

    async def exercise() -> None:
        slippage_rate = 0.01
        pm = PositionManager(
            initial_capital=1_000_000.0,
            commission_rate=0.0,
            slippage_rate=slippage_rate,
            market_type=MarketType.CRYPTO,
            repository=InMemoryRepository(),
        )
        await pm.open_position(
            "PAIR/USDT", PositionSide.LONG, price, TS, 10000.0, leverage=leverage
        )

        # Reduce well below the held stake so this stays a REDUCE, not a
        # promoted CLOSE.
        order = await pm.adjust_position("PAIR/USDT", -1000.0, price, TS)

        assert order is not None
        assert order.position_effect == PositionEffect.REDUCE
        assert order.slippage / (order.stake_amount * leverage) == pytest.approx(slippage_rate)

    asyncio.run(exercise())


@pytest.mark.parametrize("ensemble", [False, True])
@pytest.mark.parametrize("side", [PositionSide.LONG, PositionSide.SHORT])
def test_exit_notional_above_entry_cost_still_only_reduces_quantity(ensemble, side):
    async def exercise():
        manager = (
            make_epm(strategy_weights={"A": 1.0})
            if ensemble
            else PositionManager(1000.0, 0.0, 0.0, MarketType.CRYPTO, InMemoryRepository())
        )
        strategy = {"strategy_id": "A"} if ensemble else {}
        await manager.open_position("BTC/USDT", side, 100.0, TS, 100.0, **strategy)
        # Exit-value 180 exceeds entry cost 100, but buys/sells only 0.6 of 1.
        reduced = await manager.adjust_position("BTC/USDT", -180.0, 300.0, TS, **strategy)
        assert reduced.position_effect is PositionEffect.REDUCE
        remaining = manager.get_position("BTC/USDT", **strategy)
        assert remaining.current_amount == pytest.approx(0.4)
        assert remaining.current_stake_amount == pytest.approx(40.0)
        assert remaining.pnl == pytest.approx(120.0 * side.value)
        assert manager.get_used_margin() == pytest.approx(40.0)
        # At the new price it takes 120 to exhaust the remaining 0.4 quantity.
        closed = await manager.adjust_position("BTC/USDT", -120.0, 300.0, TS, **strategy)
        assert closed.position_effect is PositionEffect.CLOSE
        assert manager.get_position("BTC/USDT", **strategy) is None
        assert remaining.current_amount == 0
        assert remaining.current_stake_amount == 0

    asyncio.run(exercise())

"""Offline runner/coordinator integration of the stop placed when an entry fills.

A position is unprotected from its fill until its stop rests at the venue. The
stop used to wait for the next tick, and that tick fetched candles before it
reached the stop: on 2026-10-06 an AVAX entry filled at 11:45:01.106 and its
STOP_MARKET was registered 4.8s later. A venue target waited the same way after
the stop no longer did. These checks drive the real driver,
coordinator and ledger, and fill the entry the way a venue that acknowledges
before it fills does.
"""

import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from _live_driver_fixtures import (
    PAIR,
    TIMEFRAME,
    CrossoverStrategy,
    FixedClock,
    MemoryEventSink,
    MemoryRepository,
    MemoryTradeStore,
    ReplayVenue,
    candles,
)
from _live_rounds import tick as _tick
from _live_rounds import wait_for_fills as _wait_for_fills
from _safety_state import write_running_safety
from test_live_runner import _enabled_config

from ohlryn.application.live import (
    LiveContext,
    LiveOrderBook,
    LiveStrategyDriver,
    StrategyDataRequirements,
    SubmitOrder,
)
from ohlryn.application.live.composition import compose_live_run
from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.position_ledger import LedgerFedSink, LivePositionLedger
from ohlryn.application.live.runner import LiveApplication
from ohlryn.application.live.safety import LedgerSafetyRepository
from ohlryn.live import (
    ExecutionOrderRole,
    LiveExecutionCoordinator,
    OrderIntent,
    OrderSide,
    OrderStatus,
)
from ohlryn.models.trade import OrderType, StopLossTakeProfitContext

STRATEGY_ID = "immediate"
STOP = 90.0


class _EnteringWithStop(CrossoverStrategy):
    """Enters on the candle it is asked about and holds a fixed stop under it."""

    async def calculate_entry_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["enter_long"] = 1
        return frame

    async def calculate_exit_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["exit_long"] = 0
        return frame

    async def custom_stop_loss(self, current_time, trade, current_rate, side, context):
        return STOP


TARGET = 150.0


class _EnteringWithBracket(_EnteringWithStop):
    """The same entry and stop, with a fixed target above it."""

    targets: list[StopLossTakeProfitContext] = []

    async def custom_take_profit(self, current_time, trade, current_rate, side, context):
        type(self).targets.append(context)
        return TARGET


class _Run:
    def __init__(
        self,
        tmp_path,
        monkeypatch,
        *,
        defer_fills: bool,
        placement: str = "venue",
        target_placement: str = "local",
        strategy_type: type = _EnteringWithStop,
    ):
        frame = candles()
        self.venue = ReplayVenue(frame, defer_fills=defer_fills)
        self.now = frame.index[-1].to_pydatetime() + timedelta(seconds=1)
        self.venue.now = self.now
        self.clock = FixedClock(self.now)
        self.store = MemoryTradeStore()
        self.ledger = LivePositionLedger(self.store)
        self.driver = LiveStrategyDriver(
            strategy_id=STRATEGY_ID,
            strategy_type=strategy_type,
            params={},
            instrument_ids=(PAIR,),
            requirements=StrategyDataRequirements(
                primary_timeframe=TIMEFRAME, required_history_bars=len(frame)
            ),
            capital_weight=1_000.0,
            stop_loss_placement=placement,
            take_profit_placement=target_placement,
        )
        composition = replace(
            compose_live_run(load_live_run_config(_enabled_config(tmp_path))),
            venue=self.venue,
            strategies=(self.driver,),
        )
        self.app = LiveApplication(composition, clock=self.clock)
        self.app._audit_ok = True
        self.coordinator = LiveExecutionCoordinator(
            self.venue,
            MemoryRepository(),
            LedgerFedSink(
                self.ledger,
                MemoryEventSink(),
                {STRATEGY_ID: 1},
                on_projected=self.app._fill_projected,
            ),
            clock=self.clock,
        )
        write_running_safety(tmp_path / "safety")
        self.safety = LedgerSafetyRepository(tmp_path / "safety")

    def context(self) -> LiveContext:
        return LiveContext(
            now=self.now,
            market=self.venue,
            order_book=LiveOrderBook(self.coordinator),
            orders_enabled=True,
            store=self.store,
            ledger=self.ledger,
        )

    async def tick(self) -> None:
        await _tick(self.app, self.coordinator, self.safety, self.context(), self.now)

    def stops(self):
        return [o for o in self.venue.orders.values() if o.type is OrderType.STOP_MARKET]

    def targets(self):
        return [o for o in self.venue.orders.values() if o.type is OrderType.TAKE_PROFIT_MARKET]

    async def fill(self, order) -> None:
        price = float(self.venue._in_progress()["open"])
        self.venue._apply_fill(order.symbol, order.side, order.orig_qty, price)
        await self.coordinator.on_exchange_update(
            replace(
                order,
                status=OrderStatus.FILLED,
                exec_qty=order.orig_qty,
                avg_price=price,
                exec_quote=order.orig_qty * price,
            )
        )


async def _protection_commands_on_the_next_tick(run: _Run):
    run.now += timedelta(seconds=5)
    run.clock.set(run.now)
    run.venue.now = run.now
    commands = await run.driver.on_candle_close(run.context())
    return [
        command
        for command in commands
        if not isinstance(command, SubmitOrder)
        or command.intent.role is ExecutionOrderRole.PROTECTIVE
        or command.intent.tag == "stop_loss"
    ]


@pytest.mark.parametrize("placement", ["venue"])
async def test_a_stop_rests_as_soon_as_a_pushed_entry_fill_lands(
    tmp_path, monkeypatch, demo_credentials, placement
):
    run = _Run(tmp_path, monkeypatch, defer_fills=True, placement=placement)
    await run.driver.start(run.context())
    await run.tick()
    (entry,) = run.venue.orders.values()
    assert entry.type is OrderType.MARKET and entry.status is OrderStatus.PENDING
    assert run.stops() == []
    fetched = run.venue.ohlcv_calls

    placed = asyncio.Event()
    create_order = run.venue.create_order

    async def observe_submission(*args, **kwargs):
        result = await create_order(*args, **kwargs)
        if run.stops():
            placed.set()
        return result

    monkeypatch.setattr(run.venue, "create_order", observe_submission)
    waiter = asyncio.create_task(
        _wait_for_fills(run.app, run.coordinator, run.safety, run.context(), 5.0)
    )
    await run.fill(entry)
    try:
        await asyncio.wait_for(placed.wait(), timeout=1.0)
    finally:
        run.app.stop()
        await waiter

    (stop,) = run.stops()
    assert stop.side is OrderSide.SELL
    assert stop.price == STOP
    assert stop.orig_qty == pytest.approx(entry.orig_qty)
    # Placed from what the run already held: no candle was fetched for it.
    assert run.venue.ohlcv_calls == fetched
    assert await _protection_commands_on_the_next_tick(run) == []
    assert len(run.stops()) == 1


async def test_a_stop_rests_in_the_tick_whose_entry_filled_on_acknowledgement(
    tmp_path, monkeypatch, demo_credentials
):
    run = _Run(tmp_path, monkeypatch, defer_fills=False)
    await run.driver.start(run.context())

    await run.tick()

    (entry,) = [o for o in run.venue.orders.values() if o.type is OrderType.MARKET]
    assert entry.status is OrderStatus.FILLED
    (stop,) = run.stops()
    assert stop.price == STOP
    assert stop.orig_qty == pytest.approx(entry.orig_qty)
    assert await _protection_commands_on_the_next_tick(run) == []
    assert len(run.stops()) == 1


@pytest.mark.parametrize("target_placement", ["venue"])
async def test_a_venue_target_rests_beside_the_stop_as_soon_as_the_entry_fills(
    tmp_path, monkeypatch, demo_credentials, target_placement
):
    run = _Run(
        tmp_path,
        monkeypatch,
        defer_fills=True,
        target_placement=target_placement,
        strategy_type=_EnteringWithBracket,
    )
    await run.driver.start(run.context())
    await run.tick()
    (entry,) = run.venue.orders.values()
    fetched = run.venue.ohlcv_calls
    _EnteringWithBracket.targets = []

    await run.fill(entry)
    await run.app._protect_filled(run.coordinator, run.safety)

    (stop,) = run.stops()
    (target,) = run.targets()
    assert stop.price == STOP
    assert target.price == TARGET
    assert target.side is OrderSide.SELL
    assert target.orig_qty == pytest.approx(entry.orig_qty)
    assert _EnteringWithBracket.targets == [StopLossTakeProfitContext.INITIAL_ENTRY]
    assert run.venue.ohlcv_calls == fetched
    assert await _protection_commands_on_the_next_tick(run) == []
    assert len(run.stops()) == 1 and len(run.targets()) == 1


async def test_a_local_target_is_registered_with_the_stop(tmp_path, monkeypatch, demo_credentials):
    """Nothing rests at the venue for a local target, but the level is registered with the stop."""

    run = _Run(tmp_path, monkeypatch, defer_fills=True, strategy_type=_EnteringWithBracket)
    await run.driver.start(run.context())
    await run.tick()
    (entry,) = run.venue.orders.values()
    _EnteringWithBracket.targets = []

    await run.fill(entry)
    await run.app._protect_filled(run.coordinator, run.safety)

    assert len(run.stops()) == 1
    assert run.targets() == []
    # The fill's own ask, then the entry candle's management ask -- the
    # backtest's order on the candle a position is entered on.
    assert _EnteringWithBracket.targets == [
        StopLossTakeProfitContext.INITIAL_ENTRY,
        StopLossTakeProfitContext.UPDATE,
    ]
    held = run.ledger.position(PAIR, STRATEGY_ID)
    assert held is not None and held.take_profit_request is not None
    assert held.take_profit_request.price == TARGET


async def test_a_stop_that_closes_the_position_asks_for_no_target(
    tmp_path, monkeypatch, demo_credentials
):
    """A local breach closes at market, and a target for that position would outlive it."""

    run = _Run(
        tmp_path,
        monkeypatch,
        defer_fills=True,
        placement="venue",
        target_placement="venue",
        strategy_type=_EnteringWithBracket,
    )
    await run.driver.start(run.context())
    await run.tick()
    (entry,) = run.venue.orders.values()
    take_profit = AsyncMock(return_value=())
    monkeypatch.setattr(run.driver, "_take_profit", take_profit)

    async def breaching_stop(context, symbol, position, **_):
        return (
            SubmitOrder(
                OrderIntent(
                    client_order_id="breach",
                    symbol=symbol,
                    side=OrderSide.SELL,
                    order_type=OrderType.MARKET,
                    amount=position.current_amount,
                    strategy_id=STRATEGY_ID,
                    tag="stop_loss",
                )
            ),
        )

    monkeypatch.setattr(run.driver, "_stop_loss", breaching_stop)
    await run.fill(entry)
    commands = await run.driver.protect_position(run.context(), PAIR)

    assert [c.intent.client_order_id for c in commands] == ["breach"]
    take_profit.assert_not_awaited()


async def test_a_local_stop_is_registered_the_moment_the_entry_fills(
    tmp_path, monkeypatch, demo_credentials
):
    """Nothing rests at the venue for a local stop, but the level is registered now.

    The price watch enforces a local stop between closes, and it can only
    enforce a level that exists: the initial-entry callback is asked at the
    fill, as a venue stop's is, so the position is never held without one.
    """

    run = _Run(tmp_path, monkeypatch, defer_fills=True, placement="local")
    await run.driver.start(run.context())
    await run.tick()
    (entry,) = run.venue.orders.values()

    await run.fill(entry)
    await run.app._protect_filled(run.coordinator, run.safety)

    assert run.stops() == []
    held = run.ledger.position(PAIR, STRATEGY_ID)
    assert held is not None
    assert held.stop_loss == STOP


async def test_a_closing_fill_does_not_ask_for_protection(tmp_path, monkeypatch, demo_credentials):
    run = _Run(tmp_path, monkeypatch, defer_fills=True)
    await run.driver.start(run.context())
    await run.tick()
    (entry,) = run.venue.orders.values()
    await run.fill(entry)
    await run.app._protect_filled(run.coordinator, run.safety)
    (stop,) = run.stops()

    # The stop itself triggering is a decrease. It leaves nothing to protect,
    # and asking would only spend a wake on a position that is gone.
    await run.fill(stop)

    assert run.app._protection_due == set()


class _AnalysedStop(CrossoverStrategy):
    """Never trades; its stop moves with each closed candle it has analysed."""

    seen: list[tuple[int, StopLossTakeProfitContext]] = []

    async def calculate_entry_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["enter_long"] = 0
        return frame

    async def calculate_exit_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["exit_long"] = 0
        return frame

    async def custom_stop_loss(self, current_time, trade, current_rate, side, context):
        frame = self.dp.get_analyzed_dataframe(trade.pair, TIMEFRAME, current_time)
        type(self).seen.append((len(frame), context))
        return 50.0 + len(frame)


HOLDER_ID = "holder"


async def _holder_beside_a_quiet_strategy(tmp_path, monkeypatch, at: int):
    """A run whose first strategy holds nothing and whose second holds `PAIR`."""

    run = _Run(tmp_path, monkeypatch, defer_fills=True)
    frame = candles()
    run.now = frame.index[at].to_pydatetime() + timedelta(seconds=1)
    run.clock.set(run.now)
    run.venue.now = run.now
    holder = LiveStrategyDriver(
        strategy_id=HOLDER_ID,
        strategy_type=_AnalysedStop,
        params={},
        instrument_ids=(PAIR,),
        requirements=StrategyDataRequirements(
            primary_timeframe=TIMEFRAME, required_history_bars=len(frame)
        ),
        capital_weight=1_000.0,
        stop_loss_placement="venue",
    )
    quiet = SimpleNamespace(strategy_id="quiet", on_candle_close=AsyncMock(return_value=()))
    run.app._composition = replace(run.app._composition, strategies=(quiet, holder))
    run.app._live_context = run.context()
    await holder.start(run.context())
    _AnalysedStop.seen = []
    return run, holder


async def _held_by(run: _Run, strategy_id: str) -> None:
    """A fill the ledger projected, as recovery or the order stream projects one."""

    run.venue._apply_fill(PAIR, OrderSide.BUY, 1.0, 100.0)
    await run.ledger.apply_fill(
        pair=PAIR,
        strategy_id=strategy_id,
        side=OrderSide.BUY,
        quantity=1.0,
        price=100.0,
        at=run.now,
        order_id="filled",
        client_order_id="filled",
    )
    run.app._protection_due.add((strategy_id, PAIR))


async def test_a_fill_recovered_on_restart_waits_for_its_strategy_to_analyse(
    tmp_path, monkeypatch, demo_credentials
):
    """The initial-entry stop is asked once, so it must be asked over a real analysis.

    A restarted process has published nothing yet. Asking the stop callback
    then hands it an empty frame and spends the initial-entry context on it;
    the tick asks again only as an update.
    """

    run, _ = await _holder_beside_a_quiet_strategy(tmp_path, monkeypatch, at=-1)
    await _held_by(run, HOLDER_ID)

    await run.app._protect_filled(run.coordinator, run.safety)

    assert _AnalysedStop.seen == []
    assert run.stops() == []
    assert not run.app._scheduler.has_events

    await run.tick()

    (first, *_) = _AnalysedStop.seen
    assert first[0] > 0
    assert first[1] is StopLossTakeProfitContext.INITIAL_ENTRY
    (stop,) = run.stops()
    assert stop.price == 50.0 + first[0]


async def test_a_strategy_not_yet_decided_this_tick_places_its_own_stop(
    tmp_path, monkeypatch, demo_credentials
):
    """A fill queued during an earlier strategy's tick waits for its own strategy.

    Protected ahead of its own tick, the stop is computed from the candle
    before and moved -- cancelled -- by that tick a moment later, with the
    replacement left for the tick after.
    """

    run, holder = await _holder_beside_a_quiet_strategy(tmp_path, monkeypatch, at=-2)
    await holder.on_candle_close(run.context())
    assert holder._view.has_analyzed(PAIR, TIMEFRAME)
    run.now = candles().index[-1].to_pydatetime() + timedelta(seconds=1)
    run.clock.set(run.now)
    run.venue.now = run.now
    await _held_by(run, HOLDER_ID)

    await run.tick()

    (stop,) = run.stops()
    assert stop.status is OrderStatus.PENDING
    assert stop.price == 50.0 + _AnalysedStop.seen[-1][0]
    assert len({rows for rows, _ in _AnalysedStop.seen}) == 1


async def test_a_fill_that_lands_after_a_pause_is_still_protected(
    tmp_path, monkeypatch, demo_credentials
):
    """A pause stops new exposure; it must not leave exposure already taken unguarded.

    A paused tick asks no strategy, so it would never place this stop: an entry
    sent just before the operator paused fills with nothing resting until the
    run is resumed. The stop takes risk off, which a pause keeps sending.
    """

    run = _Run(tmp_path, monkeypatch, defer_fills=True)
    await run.driver.start(run.context())
    await run.tick()
    (entry,) = run.venue.orders.values()
    run.app._operator_control = SimpleNamespace(
        store=SimpleNamespace(status=lambda: {"paused": True})
    )

    await run.fill(entry)
    await run.app._protect_filled(run.coordinator, run.safety)

    (stop,) = run.stops()
    assert stop.price == STOP
    assert run.app._protection_due == set()

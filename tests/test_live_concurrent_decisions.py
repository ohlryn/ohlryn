"""Strategies decide side by side and submit one at a time, in the order they finish.

A tick used to ask each strategy in turn and submit its orders before asking
the next, so the last strategy in the list decided after every other one had
read its candles, decided and submitted -- in an entry lead window, seconds
later than the first. Deciding is now concurrent. Submitting is not: the
account checks an order is held to read what was submitted before it, so one
strategy's orders go through the gate and its fills are protected before the
next strategy's are let in, in the order the strategies finished deciding.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from _live_driver_fixtures import (
    PAIR,
    TIMEFRAME,
    FixedClock,
    MemoryEventSink,
    MemoryRepository,
    MemoryTradeStore,
    ReplayVenue,
    candles,
)
from _safety_state import write_running_safety
from test_live_protection_runner import STOP, _EnteringWithStop
from test_live_runner import _enabled_config

from ohlryn.application.live import (
    LiveContext,
    LiveOrderBook,
    LiveStrategyDriver,
    StrategyDataRequirements,
    SubmitOrder,
)
from ohlryn.application.live.candle_cache import LiveCandleCache
from ohlryn.application.live.composition import compose_live_run
from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.position_ledger import LedgerFedSink, LivePositionLedger
from ohlryn.application.live.runner import AccountObservation, LiveApplication
from ohlryn.application.live.safety import LedgerSafetyRepository
from ohlryn.live import LiveExecutionCoordinator, OrderIntent, OrderSide
from ohlryn.models.trade import OrderType


class _Coordinator:
    def poll_resting_every(self, interval) -> None:
        return None

    async def tick(self, now, *, hold_resting_polls: bool = False):
        return ()


class _Deciding:
    """A strategy whose decision ends when the check says so."""

    def __init__(self, strategy_id: str, log: list, *, fails: bool = False) -> None:
        self.strategy_id = strategy_id
        self.decided = asyncio.Event()
        self._log = log
        self._fails = fails

    async def on_tick(self, context):
        self._log.append(("decide", self.strategy_id))
        await self.decided.wait()
        if self._fails:
            raise RuntimeError(f"{self.strategy_id} could not decide")
        return (f"{self.strategy_id}-order",)


class _Tick:
    """The runner's tick around strategies that only record what is asked of them."""

    def __init__(self, tmp_path, monkeypatch, *strategies) -> None:
        composition = replace(
            compose_live_run(load_live_run_config(_enabled_config(tmp_path))),
            strategies=strategies,
        )
        self.now = candles().index[-1].to_pydatetime()
        self.app = LiveApplication(composition, clock=FixedClock(self.now))
        for name in ("_converge_safety", "_refresh_risk", "_converge_risk"):
            monkeypatch.setattr(self.app, name, AsyncMock())
        monkeypatch.setattr(
            self.app, "_observe_account_if_due", AsyncMock(return_value=AccountObservation.FRESH)
        )
        self.log: list = []
        self.submitting = 0
        self.most_submitting = 0
        self.submission_gate: asyncio.Event | None = None
        self.refuse: set[str] = set()
        self.protection_breaks = False

        async def apply(coordinator, safety, strategy, commands, now, context, **_):
            self.submitting += 1
            self.most_submitting = max(self.most_submitting, self.submitting)
            try:
                self.log.append(("submit", strategy.strategy_id, tuple(commands)))
                if self.submission_gate is not None:
                    await self.submission_gate.wait()
                await asyncio.sleep(0)
                if strategy.strategy_id in self.refuse:
                    raise RuntimeError(f"{strategy.strategy_id} submission broke")
            finally:
                self.submitting -= 1

        async def protect(coordinator, safety, *, ticked=None):
            # A real one reads the order book and may submit, so it yields.
            await asyncio.sleep(0)
            self.log.append(("protect", None if ticked is None else tuple(sorted(ticked))))
            if self.protection_breaks:
                raise OSError("the stop's refusal tripped a halt that could not be recorded")

        monkeypatch.setattr(self.app, "_apply", apply)
        monkeypatch.setattr(self.app, "_protect_filled", protect)

    def start(self) -> asyncio.Task:
        context = LiveContext(
            now=self.now,
            market=object(),
            order_book=object(),
            orders_enabled=True,
            store=object(),
            ledger=object(),
        )
        return asyncio.create_task(self.app._tick(_Coordinator(), object(), context, self.now))  # type: ignore[arg-type]

    def submitted(self) -> list[str]:
        return [entry[1] for entry in self.log if entry[0] == "submit"]


async def _turns(count: int = 30) -> None:
    for _ in range(count):
        await asyncio.sleep(0)


async def test_every_strategy_decides_at_once_and_submits_as_soon_as_it_is_done(
    tmp_path, monkeypatch, demo_credentials
) -> None:
    log: list = []
    first, second, third = (_Deciding(name, log) for name in ("first", "second", "third"))
    tick = _Tick(tmp_path, monkeypatch, first, second, third)
    tick.log = log

    running = tick.start()
    await _turns()
    assert [entry for entry in log if entry[0] == "decide"] == [
        ("decide", "first"),
        ("decide", "second"),
        ("decide", "third"),
    ]
    assert tick.submitted() == []

    # The second finishes first and submits without waiting for the others.
    second.decided.set()
    await _turns()
    assert tick.submitted() == ["second"]

    third.decided.set()
    await _turns()
    first.decided.set()
    await running

    assert tick.submitted() == ["second", "third", "first"]
    # Its fills are protected right after its own submission, with every
    # strategy submitted so far named as decided.
    assert [entry for entry in log if entry[0] in ("submit", "protect")] == [
        ("submit", "second", ("second-order",)),
        ("protect", ("second",)),
        ("submit", "third", ("third-order",)),
        ("protect", ("second", "third")),
        ("submit", "first", ("first-order",)),
        ("protect", ("first", "second", "third")),
    ]


async def test_one_submission_at_a_time_even_when_decisions_end_together(
    tmp_path, monkeypatch, demo_credentials
) -> None:
    log: list = []
    strategies = [_Deciding(name, log) for name in ("first", "second", "third")]
    tick = _Tick(tmp_path, monkeypatch, *strategies)
    tick.log = log
    tick.submission_gate = asyncio.Event()

    running = tick.start()
    for strategy in strategies:
        strategy.decided.set()
    await _turns()
    # One is inside the gate; the others wait their turn rather than join it.
    assert len(tick.submitted()) == 1
    tick.submission_gate.set()
    await running

    assert sorted(tick.submitted()) == ["first", "second", "third"]
    assert tick.most_submitting == 1
    # Each turn protects its own fills before the next submission is let in.
    assert [entry[0] for entry in log if entry[0] in ("submit", "protect")] == [
        "submit",
        "protect",
    ] * 3


async def test_a_strategy_that_fails_to_decide_costs_only_its_own_orders(
    tmp_path, monkeypatch, demo_credentials
) -> None:
    log: list = []
    failing = _Deciding("failing", log, fails=True)
    steady = _Deciding("steady", log)
    tick = _Tick(tmp_path, monkeypatch, failing, steady)
    tick.log = log

    running = tick.start()
    await _turns()
    failing.decided.set()
    await _turns()
    steady.decided.set()
    await running

    assert tick.submitted() == ["steady"]


async def test_a_broken_submission_ends_the_turns_still_waiting(
    tmp_path, monkeypatch, demo_credentials
) -> None:
    """The tick fails as it did, and nothing more is submitted on its way down.

    What broke may be the very thing that keeps entries closed -- a safety halt
    that could not be recorded -- so a strategy waiting its turn is not let in.
    """

    log: list = []
    broken = _Deciding("broken", log)
    waiting = _Deciding("waiting", log)
    tick = _Tick(tmp_path, monkeypatch, broken, waiting)
    tick.log = log
    tick.refuse = {"broken"}

    running = tick.start()
    await _turns()
    broken.decided.set()
    await _turns()
    # Not ended under a strategy still deciding: nothing of the tick runs on
    # after it, into the next one.
    assert not running.done()
    waiting.decided.set()

    with pytest.raises(RuntimeError, match="broken submission broke"):
        await running
    assert tick.submitted() == ["broken"]


async def test_a_broken_protection_ends_the_turns_still_waiting_too(
    tmp_path, monkeypatch, demo_credentials
) -> None:
    """Protecting a fill submits orders as well, through the same gate."""

    log: list = []
    first = _Deciding("first", log)
    waiting = _Deciding("waiting", log)
    tick = _Tick(tmp_path, monkeypatch, first, waiting)
    tick.log = log
    tick.protection_breaks = True

    running = tick.start()
    await _turns()
    first.decided.set()
    await _turns()
    waiting.decided.set()

    with pytest.raises(OSError, match="could not be recorded"):
        await running
    assert tick.submitted() == ["first"]


class _Account(_Deciding):
    """A strategy whose decision reads the whole account, as a portfolio target does."""

    decides_from_the_account = True


async def test_a_strategy_deciding_from_the_account_decides_between_submissions(
    tmp_path, monkeypatch, demo_credentials
) -> None:
    log: list = []
    entering = _Deciding("entering", log)
    portfolio = _Account("portfolio", log)
    late = _Deciding("late", log)
    tick = _Tick(tmp_path, monkeypatch, entering, portfolio, late)
    tick.log = log
    tick.submission_gate = asyncio.Event()
    entering.decided.set()

    running = tick.start()
    await _turns()
    # An order is in flight, so it does not start reading the account yet.
    assert tick.submitted() == ["entering"]
    assert ("decide", "portfolio") not in log
    tick.submission_gate.set()
    await _turns()
    assert ("decide", "portfolio") in log

    # And while it reads the account, nobody else's order goes in.
    late.decided.set()
    await _turns()
    assert tick.submitted() == ["entering"]
    portfolio.decided.set()
    await running

    assert tick.submitted() == ["entering", "portfolio", "late"]


async def test_a_pause_landing_mid_tick_asks_no_strategy_that_has_not_started_deciding(
    tmp_path, monkeypatch, demo_credentials
) -> None:
    """The one waiting to decide between submissions is not asked once paused."""

    log: list = []
    entering = _Deciding("entering", log)
    portfolio = _Account("portfolio", log)
    tick = _Tick(tmp_path, monkeypatch, entering, portfolio)
    tick.log = log
    tick.submission_gate = asyncio.Event()
    entering.decided.set()
    paused = False
    monkeypatch.setattr(tick.app, "_read_paused", lambda: paused)

    running = tick.start()
    await _turns()
    assert tick.submitted() == ["entering"]
    paused = True
    tick.submission_gate.set()
    await asyncio.wait_for(running, timeout=1.0)

    assert ("decide", "portfolio") not in log
    assert tick.submitted() == ["entering"]


class _Ordering:
    """A strategy that asks for one entry once the check lets its decision end."""

    def __init__(self, strategy_id: str) -> None:
        self.strategy_id = strategy_id
        self.decided = asyncio.Event()

    async def on_tick(self, context):
        await self.decided.wait()
        return (
            SubmitOrder(
                OrderIntent(
                    client_order_id=f"{self.strategy_id}-entry",
                    symbol="BTC/USDT:USDT",
                    side=OrderSide.BUY,
                    order_type=OrderType.MARKET,
                    amount=1.0,
                    strategy_id=self.strategy_id,
                )
            ),
        )


class _RefusingCoordinator(_Coordinator):
    def __init__(self) -> None:
        self.submitted: list[str] = []

    async def submit(self, intent) -> None:
        self.submitted.append(intent.strategy_id)
        raise RuntimeError("refused")


async def _refused_in_turn(tmp_path, monkeypatch, *, halt_fails: bool):
    strategies = [_Ordering(name) for name in ("first", "second", "third")]
    config = _enabled_config(tmp_path, automatic_safety={"order_command_refusal_threshold": 2})
    app = LiveApplication(
        replace(compose_live_run(load_live_run_config(config)), strategies=tuple(strategies)),
        clock=FixedClock(candles().index[-1].to_pydatetime()),
    )
    for name in ("_converge_safety", "_refresh_risk", "_converge_risk"):
        monkeypatch.setattr(app, name, AsyncMock())
    monkeypatch.setattr(
        app, "_observe_account_if_due", AsyncMock(return_value=AccountObservation.FRESH)
    )
    safety = LedgerSafetyRepository(tmp_path / "runtime")
    if halt_fails:
        monkeypatch.setattr(
            LedgerSafetyRepository, "halt", AsyncMock(side_effect=OSError("disk full"))
        )
    coordinator = _RefusingCoordinator()
    now = candles().index[-1].to_pydatetime()
    context = LiveContext(
        now=now,
        market=object(),
        order_book=object(),
        orders_enabled=True,
        store=MemoryTradeStore(),
        ledger=LivePositionLedger(MemoryTradeStore()),
    )
    running = asyncio.create_task(app._tick(coordinator, safety, context, now))  # type: ignore[arg-type]
    await _turns()
    for name in ("third", "first", "second"):
        next(strategy for strategy in strategies if strategy.strategy_id == name).decided.set()
        await _turns()
    return running, coordinator, safety


async def test_the_account_gate_reads_the_submissions_before_it(
    tmp_path, monkeypatch, demo_credentials
) -> None:
    """Two refusals in a row halt entries, and the strategy that finished last is held."""

    running, coordinator, safety = await _refused_in_turn(tmp_path, monkeypatch, halt_fails=False)
    await running

    assert coordinator.submitted == ["third", "first"]
    assert (await safety.status()).state.value != "running"


async def test_a_halt_that_could_not_be_recorded_lets_no_other_strategy_in(
    tmp_path, monkeypatch, demo_credentials
) -> None:
    running, coordinator, _ = await _refused_in_turn(tmp_path, monkeypatch, halt_fails=True)

    with pytest.raises(OSError, match="disk full"):
        await running
    assert coordinator.submitted == ["third", "first"]


async def test_two_strategies_on_one_instrument_each_protect_their_own_entry(
    tmp_path, monkeypatch, demo_credentials
) -> None:
    """Decided at once over the same coin, through the real driver, gate and ledger.

    One is held mid-decision while the other submits, fills and rests its stop,
    so the interleaving that only concurrency makes is the one being checked.
    """

    frame = candles()
    venue = ReplayVenue(frame)
    now = frame.index[-1].to_pydatetime() + timedelta(seconds=1)
    venue.now = now
    clock = FixedClock(now)
    store = MemoryTradeStore()
    ledger = LivePositionLedger(store)
    cache = LiveCandleCache()
    held = asyncio.Event()
    deciding = asyncio.Event()

    class _Held(_EnteringWithStop):
        async def calculate_entry_trend(self, pair, dataframe):
            deciding.set()
            await held.wait()
            return await super().calculate_entry_trend(pair, dataframe)

    drivers = [
        LiveStrategyDriver(
            strategy_id=strategy_id,
            strategy_type=type(f"_{strategy_id}", (base,), {"stake": stake}),
            params={},
            instrument_ids=(PAIR,),
            requirements=StrategyDataRequirements(
                primary_timeframe=TIMEFRAME, required_history_bars=len(frame)
            ),
            capital_weight=1_000.0,
            stop_loss_placement="venue",
            candle_cache=cache,
        )
        for strategy_id, stake, base in (
            ("wide", 100.0, _Held),
            ("narrow", 40.0, _EnteringWithStop),
        )
    ]
    composition = replace(
        compose_live_run(load_live_run_config(_enabled_config(tmp_path))),
        venue=venue,
        strategies=tuple(drivers),
    )
    app = LiveApplication(composition, clock=clock)
    monkeypatch.setattr(
        app, "_observe_account_if_due", AsyncMock(return_value=AccountObservation.FRESH)
    )
    coordinator = LiveExecutionCoordinator(
        venue,
        MemoryRepository(),
        LedgerFedSink(
            ledger,
            MemoryEventSink(),
            {driver.strategy_id: 1 for driver in drivers},
            on_projected=app._fill_projected,
        ),
        clock=clock,
    )
    write_running_safety(tmp_path / "safety")
    safety = LedgerSafetyRepository(tmp_path / "safety")
    context = LiveContext(
        now=now,
        market=venue,
        order_book=LiveOrderBook(coordinator),
        orders_enabled=True,
        store=store,
        ledger=ledger,
    )
    for driver in drivers:
        await driver.start(context)
    fetched = venue.ohlcv_calls

    running = asyncio.create_task(app._tick(coordinator, safety, context, now))
    await asyncio.wait_for(deciding.wait(), timeout=1.0)
    for _ in range(200):
        if any(order.type is OrderType.STOP_MARKET for order in venue.orders.values()):
            break
        await asyncio.sleep(0)
    # The narrow one entered, filled and rested its stop while the wide one
    # was still deciding.
    assert {coordinator.get_order(cid).strategy_id for cid in venue.orders} == {"narrow"}
    assert len(venue.orders) == 2
    held.set()
    await running

    assert venue.ohlcv_calls == fetched
    owner = {
        order.client_order_id: coordinator.get_order(order.client_order_id).strategy_id
        for order in venue.orders.values()
    }
    for driver, stake in zip(drivers, (100.0, 40.0), strict=True):
        (entry,) = [
            order
            for order in venue.orders.values()
            if order.type is OrderType.MARKET and owner[order.client_order_id] == driver.strategy_id
        ]
        (stop,) = [
            order
            for order in venue.orders.values()
            if order.type is OrderType.STOP_MARKET
            and owner[order.client_order_id] == driver.strategy_id
        ]
        assert entry.orig_qty * float(entry.avg_price or 0) == pytest.approx(stake, rel=0.05)
        assert stop.side is OrderSide.SELL
        assert stop.price == STOP
        assert stop.orig_qty == pytest.approx(entry.orig_qty)


def test_only_a_portfolio_target_decides_from_the_account() -> None:
    from test_live_portfolio import PortfolioStrategy

    assert (
        LiveStrategyDriver(
            strategy_id="portfolio",
            strategy_type=PortfolioStrategy,
            params={},
            instrument_ids=(PAIR,),
            requirements=StrategyDataRequirements(primary_timeframe=TIMEFRAME),
            capital_weight=0.95,
        ).decides_from_the_account
        is True
    )
    assert (
        LiveStrategyDriver(
            strategy_id="entering",
            strategy_type=_EnteringWithStop,
            params={},
            instrument_ids=(PAIR,),
            requirements=StrategyDataRequirements(primary_timeframe=TIMEFRAME),
            capital_weight=1.0,
        ).decides_from_the_account
        is False
    )

"""One IStrategy, two modes, and the same closed-candle decisions.

The claim this file exists to hold is the whole point of the live driver: a
strategy written once for research decides the same things when a live process
drives it. So the backtest's decisions are pinned first, on their own, and the
live run is then held to that pinned sequence rather than to a second
hand-written expectation -- an expectation written twice can be wrong twice in
the same direction.
"""

from __future__ import annotations

import logging
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Annotated, NamedTuple

import pytest
from _live_driver_fixtures import (
    EPOCH,
    PAIR,
    TIMEFRAME,
    VENUE,
    CrossoverStrategy,
    FixedClock,
    LateCrossStrategy,
    MemoryEventSink,
    MemoryRepository,
    MemoryTradeStore,
    OneShotBreakoutStrategy,
    ReplayVenue,
    candles,
)

from ohlryn.application.live import CancelOrder, LiveContext, LiveOrderBook, SubmitOrder
from ohlryn.application.live.driver import decision_id
from ohlryn.application.live.position_ledger import LivePositionLedger
from ohlryn.backtest.engine import Backtester, StrategyRun
from ohlryn.backtest.engine.data import HistoricalDataSource
from ohlryn.backtest.engine.market import MarketType
from ohlryn.live import (
    AmbiguousOrderSubmission,
    DefinitiveOrderRejection,
    ExchangeOrder,
    ExchangePosition,
    ExchangePositionSide,
    ExecutionOrderRole,
    ExecutionPolicy,
    ExecutionStatus,
    InstrumentCatalogEntry,
    OrderIntent,
    OrderSide,
    OrderStatus,
    OrderSubmissionError,
    StrategyRisk,
    TimeInForce,
)
from ohlryn.live._order_identity import compact_client_order_id, compact_grid_order_id
from ohlryn.models.trade import (
    OrderSpec,
    OrderType,
    PositionEffect,
    PositionSide,
    StopLossTakeProfitContext,
    TakeProfitRequest,
)
from ohlryn.strategy import ScheduleEffect

STRATEGY_ID = "crossover"
_PROTECTIVE_STRATEGY_ID = "protective-strategy-with-a-long-readable-identity"
STEP = timedelta(hours=1)
#: The candle whose tick submits the first entry, so a restart can land on it.
_ENTRY_CANDLE = 4


def _catalog_entry(
    instrument_id: str, venue_symbol: str, quote: str, contract: str, status: str
) -> InstrumentCatalogEntry:
    return InstrumentCatalogEntry(
        instrument_id,
        venue_symbol,
        quote,
        contract,
        status,
        currency=instrument_id.split("/", 1)[0],
        settlement_currency=quote,
        instrument_type="perpetual",
        multiplier=1,
    )


class _FrameSource(HistoricalDataSource):
    """Serve one in-memory frame, windowed the way a file-backed source is."""

    def __init__(self, frame, **kwargs) -> None:
        super().__init__(**kwargs)
        self._frame = frame

    def load_ohlcv_data(self, pair: str, timeframe: str):
        key = (pair, timeframe)
        if key not in self.dataframes:
            self.dataframes[key] = self._frame[self._frame.index >= self.start_date].copy()
        return super().load_ohlcv_data(pair, timeframe)


def _backtester(frame=None, strategy_cls=CrossoverStrategy) -> Backtester:
    frame = candles() if frame is None else frame
    start, end = EPOCH, EPOCH + STEP * len(frame)
    session_map = {PAIR: "always_open"}
    return Backtester(
        start,
        end,
        [
            StrategyRun(
                timeframe=TIMEFRAME,
                pairs=[PAIR],
                strategy_cls=strategy_cls,
                strategy_id=STRATEGY_ID,
            )
        ],
        data_dir="/nonexistent",
        market_type="crypto",
        exchange=VENUE,
        initial_capital=1_000.0,
        commission_rate=0.0,
        slippage_rate=0.0,
        margin_mode="cross",
        maintenance_margin_rate=0.01,
        apply_funding_fee=False,
        pair_session_map=session_map,
        data_provider=_FrameSource(
            frame,
            start_date=start,
            end_date=end,
            data_dir="/nonexistent",
            market_type=MarketType.CRYPTO,
            exchange=VENUE,
            pair_session_map=session_map,
        ),
    )


async def backtest_decisions(frame=None) -> tuple[tuple[str, str], ...]:
    """What the backtest decided, for a caller already inside a loop."""

    trades, _equity = await _backtester(frame).run_async()
    return _decisions_of(trades)


def backtest_decisions_sync(frame=None) -> tuple[tuple[str, str], ...]:
    """The same answer for a caller that is not, such as one driving the CLI."""

    trades, _equity = _backtester(frame).run()
    return _decisions_of(trades)


def _decisions_of(trades) -> tuple[tuple[str, str], ...]:
    """Key each execution by the closed candle that decided it.

    A trade transacts at the open of the candle it is recorded on, and the
    signal that produced it belongs to the candle before -- so subtracting one
    timeframe is what turns an execution back into the decision a live driver
    has to reproduce.
    """

    decisions: list[tuple[str, str]] = []
    for trade in trades:
        decisions.append(("enter_long", (trade.entry_date - STEP).isoformat()))
        if trade.exit_date is not None:
            decisions.append(("exit", (trade.exit_date - STEP).isoformat()))
    return tuple(sorted(decisions, key=lambda decision: (decision[1], decision[0])))


async def test_backtest_decides_on_the_candle_that_closed_before_the_fill() -> None:
    """Pin the sequence the live driver is later held to.

    Written out rather than derived so that a change in the engine's causality
    fails here, on the contract, instead of quietly moving both sides of the
    parity check together.
    """

    assert await backtest_decisions() == (
        ("enter_long", "2026-03-01T03:00:00+00:00"),
        ("exit", "2026-03-01T06:00:00+00:00"),
        ("enter_long", "2026-03-01T11:00:00+00:00"),
        ("exit", "2026-03-01T15:00:00+00:00"),
    )


async def _drive(
    frame=None,
    *,
    strategy_type=CrossoverStrategy,
    params=None,
    ticks_per_candle: int = 1,
    restart_within: int | None = None,
    legacy_checkpoint_on_restart: bool = False,
    defer_fills: bool = False,
    reports_positions: bool = True,
    informative: tuple[str, ...] = (),
    publishes: tuple[str, ...] | None = None,
    venue: ReplayVenue | None = None,
    history_bars: int | None = None,
    calendar=None,
    expires_orders: bool = False,
    entry_lead_seconds: float = 0.0,
    tick_offsets: tuple[float, ...] | None = None,
    order_policy=None,
    timeframe: str = TIMEFRAME,
) -> tuple[tuple[tuple[str, str], ...], _Run]:
    """Drive one IStrategy through the live driver over the same candles.

    Every tick lands one second into a candle, which is where a scheduler
    firing on a period puts it: the candle before has just closed and is the
    only one a decision may read. ``ticks_per_candle`` fires the same candle
    more than once, which is what a five-second tick over an hourly strategy
    actually does. ``restart_within`` replaces both the coordinator and the
    driver between two ticks of one candle, which is the restart that matters:
    a process that comes back inside the same candle faces the closed candle it
    has already answered, with nothing in memory to say so.
    """

    from ohlryn.application.live import LiveStrategyDriver, StrategyDataRequirements
    from ohlryn.application.live.position_ledger import LedgerFedSink, LivePositionLedger
    from ohlryn.live import LiveExecutionCoordinator

    frame = candles() if frame is None else frame
    venue = venue or ReplayVenue(
        frame,
        defer_fills=defer_fills,
        reports_positions=reports_positions,
        series=publishes if publishes is not None else informative,
    )
    clock = FixedClock(venue.now)
    repository, sink = MemoryRepository(), MemoryEventSink()
    # The same wiring a run assembles: fills reach the ledger through the very
    # events the log records, so a check cannot pass on a path a run does not
    # take.
    store = MemoryTradeStore()
    ledger = LivePositionLedger(store)
    fed = LedgerFedSink(ledger, sink, {STRATEGY_ID: 1})

    def coordinate() -> LiveExecutionCoordinator:
        # A run's coordinator is polled every tick, which is where an order
        # reaches its deadline and is withdrawn. Off by default here: most
        # checks are about what a strategy decides, and a decision does not
        # wait on a withdrawal. A check that *is* about one turns it on, and
        # gets timings short enough to watch inside a candle.
        policy = ExecutionPolicy(
            order_timeout=timedelta(seconds=2),
            cancel_confirmation_interval=timedelta(seconds=1),
        )
        return LiveExecutionCoordinator(
            venue,
            repository,
            fed,
            clock=clock,
            policy=policy if expires_orders else None,
        )

    def build() -> LiveStrategyDriver:
        return LiveStrategyDriver(
            strategy_id=STRATEGY_ID,
            strategy_type=strategy_type,
            params=params or {},
            instrument_ids=(PAIR,),
            requirements=StrategyDataRequirements(
                primary_timeframe=timeframe,
                informative_timeframes=informative,
                required_history_bars=(len(frame) if history_bars is None else history_bars),
                event_timing="closed-candle-only",
            ),
            capital_weight=1_000.0,
            calendar=calendar,
            entry_lead_seconds=entry_lead_seconds,
            order_policy=order_policy,
        )

    coordinator = coordinate()
    driver, started = build(), False
    decisions: list[tuple[str, str]] = []
    placed: list = []
    placed_at: list = []
    for index, opened in enumerate(frame.index):
        chosen = tick_offsets(index) if callable(tick_offsets) else tick_offsets
        offsets = chosen or tuple(1 + repeat for repeat in range(ticks_per_candle))
        for repeat, offset in enumerate(offsets):
            now = opened.to_pydatetime() + timedelta(seconds=offset)
            venue.now = now
            clock.set(now)
            context = LiveContext(
                now=now,
                market=venue,
                order_book=LiveOrderBook(coordinator),
                orders_enabled=True,
                store=store,
                ledger=ledger,
            )
            if expires_orders:
                # The order a runner drives them in: the coordinator polls what
                # is due, and the handler is asked afterwards.
                await coordinator.tick(now)
            if not started:
                await driver.start(context)
                started = True
            # The door the runner would use at this moment: the lead window's
            # entry decision inside one, the closed candle otherwise.
            ask = driver.on_lead if driver.lead_window_closing(now) else driver.on_candle_close
            filled_entries = False
            for command in await ask(context):
                decisions.append((_kind(command), (opened.to_pydatetime() - STEP).isoformat()))
                placed.append(command.intent)
                placed_at.append(now)
                try:
                    submitted = await coordinator.submit(command.intent)
                except OrderSubmissionError:
                    # What a runner does with a refusal: logs it and goes on.
                    # The coordinator has already recorded what became of it.
                    continue
                if (
                    submitted.status is ExecutionStatus.FILLED
                    and command.intent.logical_risk is StrategyRisk.INCREASE
                ):
                    filled_entries = True
            if filled_entries:
                # The runner's fill event: the position that just grew is
                # protected and managed at once.
                for command in await driver.protect_position(context, PAIR):
                    placed.append(command.intent)
                    placed_at.append(now)
                    try:
                        await coordinator.submit(command.intent)
                    except OrderSubmissionError:
                        pass
            if restart_within == index and repeat == 0:
                await driver.stop()
                if legacy_checkpoint_on_restart:
                    checkpoint = repository.checkpoint
                    assert checkpoint is not None and len(checkpoint.orders) == 1
                    legacy_id = (
                        f"{STRATEGY_ID}:EXAMPLE_USDT_USDT:el:"
                        f"{int((opened.to_pydatetime() - STEP).timestamp())}"
                    )
                    repository.checkpoint = replace(
                        checkpoint,
                        orders=(replace(checkpoint.orders[0], client_order_id=legacy_id),),
                    )
                    venue_order = next(iter(venue.orders.values()))
                    venue.orders = {
                        legacy_id: replace(venue_order, client_order_id=legacy_id),
                    }
                coordinator = coordinate()
                await coordinator.recover(list(await venue.get_open_orders()))
                # A restart takes the ledger back from the store, which is what
                # a process that kept nothing in memory would do.
                await ledger.restore()
                driver, started = build(), False
    await driver.stop()
    return tuple(decisions), _Run(
        venue=venue,
        coordinator=coordinator,
        events=sink.events,
        ledger=ledger,
        placed=tuple(placed),
        placed_at=tuple(placed_at),
    )


def _kind(command) -> str:
    intent = command.intent
    if intent.logical_risk is StrategyRisk.DECREASE:
        return "exit"
    return "enter_long" if intent.side is OrderSide.BUY else "enter_short"


class _Run(NamedTuple):
    venue: object
    coordinator: object
    events: list
    ledger: object
    #: Every intent the driver asked for, in order. What a check about *how* an
    #: order reaches the venue reads, as against what the venue did with it.
    placed: tuple
    #: The tick each of those intents was asked for at. A lead is a claim about
    #: *when* an order is placed, so a check about one has to read the clock.
    placed_at: tuple = ()


async def test_the_driver_decides_what_the_backtest_decided() -> None:
    """The whole claim: one strategy, two modes, the same closed-candle decisions."""

    decisions, _run = await _drive()

    assert decisions == await backtest_decisions()


async def test_the_same_closed_candle_seen_again_decides_once() -> None:
    """A five-second tick over an hourly strategy is not five decisions."""

    decisions, _run = await _drive(ticks_per_candle=4)

    assert decisions == await backtest_decisions()


async def test_a_closed_candle_is_analyzed_once_however_often_it_is_ticked() -> None:
    """The indicators of a candle that has closed cannot answer differently.

    Recomputing them per tick would be right and wasteful: an hourly strategy
    on a five-second tick would walk its whole history seven hundred times an
    hour for one decision. What is pinned here is the work, not the outcome --
    the outcome is pinned by the parity checks above.
    """

    frame = candles()
    _CountingStrategy.passes = 0
    once, _ = await _drive(frame, strategy_type=_CountingStrategy)
    passes_once = _CountingStrategy.passes

    _CountingStrategy.passes = 0
    repeatedly, _ = await _drive(frame, strategy_type=_CountingStrategy, ticks_per_candle=4)

    assert repeatedly == once
    assert passes_once == len(frame) - 1
    assert _CountingStrategy.passes == passes_once


class _CountingStrategy(CrossoverStrategy):
    """The crossover, counting how often it was asked to analyze anything."""

    passes = 0

    async def calculate_indicators(self, pair, dataframe):
        type(self).passes += 1
        return await super().calculate_indicators(pair, dataframe)


async def test_a_restart_does_not_repeat_the_entry_its_position_already_shows() -> None:
    """Restarting on the candle it entered on must not ask for a second position.

    The restart lands immediately after the entry, so the rebuilt driver reads
    the same closed candle again and the signal on it is still an entry. What
    stops the second order is the position the first one opened.
    """

    decisions, run = await _drive(restart_within=_ENTRY_CANDLE, ticks_per_candle=2)

    assert decisions == await backtest_decisions()
    assert len(run.venue.orders) == len(decisions)


async def test_a_restart_waits_out_the_order_it_placed_and_has_not_had_filled() -> None:
    """An order still working is not an invitation to ask for a second position.

    The venue acknowledges and does not fill, so the restarted driver recovers
    a pending order on the instrument and declines to decide about it again.
    """

    decisions, run = await _drive(
        restart_within=_ENTRY_CANDLE, ticks_per_candle=2, defer_fills=True
    )

    assert decisions == (("enter_long", "2026-03-01T03:00:00+00:00"),)
    assert len(run.venue.orders) == 1


async def test_a_restart_recognises_its_own_decision_when_nothing_else_shows_it() -> None:
    """The last guard, on its own: the id a restarted process recomputes.

    The entry filled, so no order is pending -- and this venue's position
    endpoint has not caught up, so the account looks flat. Neither the cursor
    (a restart drops it), nor the pending-order check, nor the position can
    stop a second entry here. What does is that the same closed candle yields
    the same client order id, and the coordinator already holds it.
    """

    decisions, run = await _drive(
        restart_within=_ENTRY_CANDLE, ticks_per_candle=2, reports_positions=False
    )

    assert decisions.count(("enter_long", "2026-03-01T03:00:00+00:00")) == 1


async def test_a_restart_recognises_a_legacy_colon_decision_without_resubmitting() -> None:
    decisions, run = await _drive(
        restart_within=_ENTRY_CANDLE,
        ticks_per_candle=2,
        reports_positions=False,
        legacy_checkpoint_on_restart=True,
    )

    assert decisions.count(("enter_long", "2026-03-01T03:00:00+00:00")) == 1
    assert run.coordinator.orders()[0].client_order_id.startswith(f"{STRATEGY_ID}:")


async def test_retry_recovery_continues_from_a_legacy_base_with_compact_attempt_ids() -> None:
    class _Persistent(CrossoverStrategy):
        async def get_entry_order(self, current_time, pair, price, side, retry_count, tag):
            return OrderSpec(
                order_type=OrderType.LIMIT,
                price=price * 0.5,
                time_in_force_seconds=2,
                max_retries=1,
                fallback_to_market=True,
            )

    decisions, run = await _drive(
        frame=candles().iloc[: _ENTRY_CANDLE + 1],
        strategy_type=_Persistent,
        restart_within=_ENTRY_CANDLE,
        ticks_per_candle=12,
        legacy_checkpoint_on_restart=True,
        defer_fills=True,
        expires_orders=True,
    )

    orders = run.coordinator.orders()
    assert [kind for kind, _ in decisions] == ["enter_long"] * 3
    assert len(orders) == 3
    assert orders[0].client_order_id.startswith(f"{STRATEGY_ID}:")
    assert all(order.client_order_id.startswith("oh1_") for order in orders[1:])
    assert len({order.client_order_id for order in orders}) == 3


class _RefusingVenue(ReplayVenue):
    """A venue that refuses every order until ``accepts_from``, as an unsigned agreement does.

    ``accepts_from=None`` never accepts. ``lost`` answers with a lost request
    instead of a refusal, so the order may or may not exist.
    """

    def __init__(
        self, frame, *, accepts_from: datetime | None = None, lost: bool = False, **kwargs
    ) -> None:
        super().__init__(frame, **kwargs)
        self.accepts_from = accepts_from
        self.lost = lost
        #: Every order this venue turned away: when, and under which label.
        self.turned_away: list[tuple[datetime, str | None]] = []

    async def create_order(self, symbol, side, order_type, amount, client_order_id=None, **kwargs):
        if self.accepts_from is None or self.now < self.accepts_from:
            self.turned_away.append((self.now, client_order_id))
            if self.lost:
                raise AmbiguousOrderSubmission("replay", "TimeoutError", "connection lost")
            raise DefinitiveOrderRejection(
                "replay", -4411, "Please sign TradFi-Perps agreement contract fapi."
            )
        return await super().create_order(
            symbol, side, order_type, amount, client_order_id=client_order_id, **kwargs
        )


#: The candle whose tick decides the one entry `OneShotBreakoutStrategy` signals.
_SIGNAL_DECIDED = OneShotBreakoutStrategy.signal_index + 1


def _every_half_minute(step: timedelta = STEP):
    """Tick the deciding candle every thirty seconds, and every other candle once."""

    every = tuple(range(1, int(step.total_seconds()), 30))
    return lambda index: every if index == _SIGNAL_DECIDED else (1,)


def _seconds_into(moment: datetime, frame, index: int) -> int:
    return int((moment - frame.index[index].to_pydatetime()).total_seconds())


async def test_a_refused_entry_is_placed_again_until_the_venue_takes_it() -> None:
    """The 2026-10-13 entry, refused for an unsigned agreement that was then signed.

    A refusal took nothing, so the candle's signal still stands and is owed
    an order. It is placed again after one minute, then two, then four -- each
    under a name of its own -- and the one placed after the agreement is
    signed fills.
    """

    frame = candles()
    opened = frame.index[_SIGNAL_DECIDED].to_pydatetime()
    venue = _RefusingVenue(frame, accepts_from=opened + timedelta(minutes=10))

    _decisions, run = await _drive(
        frame,
        strategy_type=OneShotBreakoutStrategy,
        venue=venue,
        tick_offsets=_every_half_minute(),
    )

    refused_at = [_seconds_into(at, frame, _SIGNAL_DECIDED) for at, _ in venue.turned_away]
    assert refused_at == [1, 61, 181, 421]
    placed_at = [_seconds_into(at, frame, _SIGNAL_DECIDED) for at in run.placed_at]
    assert placed_at == [1, 61, 181, 421, 901]
    labels = [intent.client_order_id for intent in run.placed]
    assert labels[0] == decision_id(STRATEGY_ID, PAIR, "el", opened - STEP)
    assert len(set(labels)) == len(labels)
    assert all(intent.logical_risk is StrategyRisk.INCREASE for intent in run.placed)
    assert run.coordinator.get_order(labels[-1]).status is ExecutionStatus.FILLED
    assert run.ledger.position(PAIR, STRATEGY_ID) is not None


async def test_a_refused_entry_waits_longer_each_time_and_stops_with_its_candle() -> None:
    """A refusal that never clears: waits doubling to thirty minutes, then the candle ends.

    Four-hour candles, so the longest wait is reached and held. Once the next
    candle closes the signal that was refused has been replaced, and nothing
    asks the venue about it again.
    """

    step = timedelta(hours=4)
    frame = candles(step=step)
    venue = _RefusingVenue(frame, step=step)

    _decisions, run = await _drive(
        frame,
        strategy_type=OneShotBreakoutStrategy,
        venue=venue,
        tick_offsets=_every_half_minute(step),
        timeframe="4h",
    )

    refused_at = [_seconds_into(at, frame, _SIGNAL_DECIDED) for at, _ in venue.turned_away]
    waits = [later - earlier for earlier, later in zip(refused_at, refused_at[1:], strict=False)]
    assert waits == [60, 120, 240, 480, 960] + [1800] * 6
    assert refused_at[-1] < step.total_seconds()
    assert len({label for _, label in venue.turned_away}) == len(venue.turned_away)
    assert run.ledger.position(PAIR, STRATEGY_ID) is None


class _UnreachedBreakout(OneShotBreakoutStrategy):
    """The one-shot signal, entering on a breakout the market has not reached."""

    async def long_entry_target(self, context, tag):
        return context.market_price * 1.5


@pytest.mark.parametrize(
    "strategy_type",
    [OneShotBreakoutStrategy, _UnreachedBreakout],
    ids=["at-market", "at-a-breakout-level"],
)
async def test_a_restart_places_the_refused_entry_again_on_the_same_waits(strategy_type) -> None:
    """The process comes back right after the refusal -- as it did once the agreement was signed.

    Nothing in memory says the candle was refused. The order book restored
    from the checkpoint does, and the retry is named and timed off it exactly
    as the process that saw the refusal would have -- not placed the moment the
    restarted process first decides the candle.
    """

    frame = candles()
    opened = frame.index[_SIGNAL_DECIDED].to_pydatetime()
    venue = _RefusingVenue(frame, accepts_from=opened + timedelta(minutes=2))

    _decisions, run = await _drive(
        frame,
        strategy_type=strategy_type,
        venue=venue,
        tick_offsets=_every_half_minute(),
        restart_within=_SIGNAL_DECIDED,
    )

    refused_at = [_seconds_into(at, frame, _SIGNAL_DECIDED) for at, _ in venue.turned_away]
    assert refused_at == [1, 61]
    placed_at = [_seconds_into(at, frame, _SIGNAL_DECIDED) for at in run.placed_at]
    assert placed_at == [1, 61, 181]
    assert len({intent.client_order_id for intent in run.placed}) == 3
    assert run.ledger.position(PAIR, STRATEGY_ID) is not None


async def test_a_refused_breakout_entry_is_placed_again_at_its_level() -> None:
    """A breakout rests at its level rather than entering now; a refusal of it is retried too."""

    frame = candles()
    opened = frame.index[_SIGNAL_DECIDED].to_pydatetime()
    venue = _RefusingVenue(frame, accepts_from=opened + timedelta(minutes=5))

    _decisions, run = await _drive(
        frame,
        strategy_type=_UnreachedBreakout,
        venue=venue,
        tick_offsets=_every_half_minute(),
    )

    placed_at = [_seconds_into(at, frame, _SIGNAL_DECIDED) for at in run.placed_at]
    assert placed_at == [1, 61, 181, 421]
    assert {intent.order_type for intent in run.placed} == {OrderType.STOP_MARKET}
    # Each retry ends when the first would have -- with its candle -- rather
    # than resting a whole candle from when it was placed, into the next one.
    assert {at + intent.timeout for at, intent in zip(run.placed_at, run.placed, strict=True)} == {
        run.placed_at[0] + STEP
    }
    assert len({intent.client_order_id for intent in run.placed}) == 4
    assert run.placed[0].client_order_id == decision_id(STRATEGY_ID, PAIR, "el", opened - STEP)


class _HesitantBreakout(OneShotBreakoutStrategy):
    """The one-shot signal, confirming its entry only the first time it is asked."""

    asked = 0

    async def confirm_trade_entry(self, current_time, pair, side):
        type(self).asked += 1
        return type(self).asked == 1


async def test_a_retry_the_strategy_declines_is_not_asked_again_every_tick() -> None:
    """Deciding again after a refusal is one question per refusal, not one per tick."""

    frame = candles()
    venue = _RefusingVenue(frame)
    _HesitantBreakout.asked = 0

    _decisions, run = await _drive(
        frame,
        strategy_type=_HesitantBreakout,
        venue=venue,
        tick_offsets=_every_half_minute(),
    )

    assert len(run.placed) == 1
    assert _HesitantBreakout.asked == 2


class _EitherWay(OneShotBreakoutStrategy):
    """The one-shot signal both ways, taking the long only the first time it is offered."""

    can_short = True
    offered_long = 0

    async def calculate_entry_trend(self, pair, dataframe):
        frame = await super().calculate_entry_trend(pair, dataframe)
        frame["enter_short"] = frame["enter_long"]
        return frame

    async def confirm_trade_entry(self, current_time, pair, side):
        if side is PositionSide.LONG:
            type(self).offered_long += 1
            return type(self).offered_long == 1
        return True


async def test_a_refusal_already_decided_again_does_not_hold_back_the_other_side() -> None:
    """The long was refused and, decided again, became a short that was refused too.

    The long's refusal is still owed a retry on paper, and it has had its one
    question. It must not stand in front of the short's, which has not.
    """

    frame = candles()
    venue = _RefusingVenue(frame)
    _EitherWay.offered_long = 0

    _decisions, run = await _drive(
        frame,
        strategy_type=_EitherWay,
        venue=venue,
        tick_offsets=_every_half_minute(),
    )

    sides = [
        (intent.side, _seconds_into(at, frame, _SIGNAL_DECIDED))
        for at, intent in zip(run.placed_at, run.placed, strict=True)
    ]
    assert sides[:3] == [(OrderSide.BUY, 1), (OrderSide.SELL, 61), (OrderSide.SELL, 121)]
    assert {side for side, _ in sides[1:]} == {OrderSide.SELL}


class _NeitherWayAgain(_EitherWay):
    """Both sides confirmed once each, and neither ever again."""

    offered_short = 0

    async def confirm_trade_entry(self, current_time, pair, side):
        if side is PositionSide.LONG:
            type(self).offered_long += 1
            return type(self).offered_long == 1
        type(self).offered_short += 1
        return type(self).offered_short == 1


async def test_refusals_on_both_sides_are_each_asked_again_once() -> None:
    """Two refusals owed a retry, both declined: two questions, not one every tick."""

    frame = candles()
    venue = _RefusingVenue(frame)
    _NeitherWayAgain.offered_long = _NeitherWayAgain.offered_short = 0

    _decisions, run = await _drive(
        frame,
        strategy_type=_NeitherWayAgain,
        venue=venue,
        tick_offsets=_every_half_minute(),
    )

    assert [intent.side for intent in run.placed] == [OrderSide.BUY, OrderSide.SELL]
    assert (_NeitherWayAgain.offered_long, _NeitherWayAgain.offered_short) == (3, 2)


async def test_a_lost_entry_request_is_not_placed_again() -> None:
    """A timeout may have placed the order, so a second one may be a second position.

    It stays with the coordinator, which asks the venue about it under the
    label it was sent with. The driver does not place another.
    """

    frame = candles()
    venue = _RefusingVenue(frame, lost=True)

    _decisions, run = await _drive(
        frame,
        strategy_type=OneShotBreakoutStrategy,
        venue=venue,
        tick_offsets=_every_half_minute(),
    )

    assert len(venue.turned_away) == 1
    assert len(run.placed) == 1
    assert run.coordinator.get_order(run.placed[0].client_order_id).status is (
        ExecutionStatus.SUBMITTING
    )


def test_decision_ids_fit_the_common_venue_contract_without_losing_identity() -> None:
    strategy_id = "binance-doge-plumbing-canary-with-a-long-readable-name"
    variants = {
        decision_id(case_strategy, symbol, decision, closed_at)
        for case_strategy, symbol, decision, closed_at in (
            (strategy_id, PAIR, "el", EPOCH),
            (strategy_id, PAIR, "es", EPOCH),
            (strategy_id, PAIR, "el", EPOCH + STEP),
            ("another-strategy", PAIR, "el", EPOCH),
            (strategy_id, "OTHER/USDT:USDT", "el", EPOCH),
            (strategy_id, "OTHER_USDT_USDT", "el", EPOCH),
        )
    }

    assert decision_id(strategy_id, PAIR, "el", EPOCH) in variants
    assert len(variants) == 6
    assert all(len(client_id) <= 36 for client_id in variants)
    assert all(client_id.replace("-", "").replace("_", "").isalnum() for client_id in variants)


def test_decision_ids_preserve_subsecond_logical_time() -> None:
    first = EPOCH + timedelta(microseconds=100_000)
    second = EPOCH + timedelta(microseconds=800_000)

    assert decision_id(STRATEGY_ID, PAIR, "el", first) != decision_id(
        STRATEGY_ID, PAIR, "el", second
    )


def test_compact_identity_is_deterministic_and_frames_component_boundaries() -> None:
    identity = compact_client_order_id("decision", "ab", "c")

    assert compact_client_order_id("decision", "ab", "c") == identity
    assert compact_client_order_id("decision", "a", "bc") != identity


async def test_an_informative_timeframe_is_kept_refreshed_beside_the_primary() -> None:
    """A declaration a backtest loads is a declaration a live run subscribes to."""

    decisions, run = await _drive(informative=("4h",))

    assert decisions == await backtest_decisions()
    assert "4h" in run.venue.requested_timeframes


async def test_a_declared_timeframe_the_venue_does_not_publish_refuses_the_run() -> None:
    """Absent is not empty. A strategy must not decide with an input missing."""

    from ohlryn.application.live.errors import LiveConfigError

    with pytest.raises(LiveConfigError, match="published none"):
        await _drive(informative=("4h",), publishes=(TIMEFRAME,))


async def test_the_driver_brackets_the_strategy_with_both_lifecycle_callbacks() -> None:
    """A live process has a shutdown path, so bot_end is a call it can make."""

    _LifecycleStrategy.calls = []
    _decisions, _run = await _drive(strategy_type=_LifecycleStrategy)

    assert _LifecycleStrategy.calls == ["bot_start", "bot_end"]


class _LifecycleStrategy(CrossoverStrategy):
    """The crossover, recording the brackets it was run inside."""

    calls: list[str] = []

    async def bot_start(self) -> None:
        type(self).calls = [*type(self).calls, "bot_start"]

    async def bot_end(self) -> None:
        type(self).calls = [*type(self).calls, "bot_end"]


async def test_a_strategy_that_declares_only_its_warm_up_still_decides() -> None:
    """A venue publishes the candle in progress, and it is never readable.

    A history budget of exactly what was declared would leave one fewer closed
    candle than that forever, so a strategy whose window is its own warm-up
    would hold an indicator that is empty on every row -- and the run would
    report success having signalled nothing.
    """

    decisions, _run = await _drive(history_bars=0)

    assert decisions == await backtest_decisions()


async def test_a_decision_skipped_for_a_working_order_is_taken_when_it_settles() -> None:
    """A transient reason to skip is not a reason to skip until the next candle.

    An order from the previous candle still working means "not now", not
    "never": the signal is still standing when it settles, and an exit told to
    wait a whole candle is a whole candle of unwanted exposure.
    """

    frame = candles()
    venue = ReplayVenue(frame)
    book = _PendingOnce()
    driver = await _started(venue, frame, book)
    opened = frame.index[_ENTRY_CANDLE].to_pydatetime()

    working = await driver.on_candle_close(_context(venue, book, opened + timedelta(seconds=1)))
    settled = await driver.on_candle_close(_context(venue, book, opened + timedelta(seconds=2)))

    assert working == ()
    assert [_kind(command) for command in settled] == ["enter_long"]


async def test_one_instruments_bad_tick_keeps_neither_the_other_nor_its_own_candle() -> None:
    """A price read that timed out must not discard what was already decided.

    Nor may it mark its own candle answered: the instrument that failed is
    asked again while the candle is still current.
    """

    frame = candles()
    venue = ReplayVenue(frame, prices_fail_for=(_SECOND_PAIR,))
    book = _AlwaysEmpty()
    driver = await _started(venue, frame, book, instruments=(PAIR, _SECOND_PAIR))
    opened = frame.index[_ENTRY_CANDLE].to_pydatetime()

    first = await driver.on_candle_close(_context(venue, book, opened + timedelta(seconds=1)))

    assert [command.intent.symbol for command in first] == [PAIR]

    venue._prices_fail_for = frozenset()
    second = await driver.on_candle_close(_context(venue, book, opened + timedelta(seconds=2)))

    assert [command.intent.symbol for command in second] == [_SECOND_PAIR]


#: A second instrument the replay venue serves from the same series.
_SECOND_PAIR = "OTHER/USDT:USDT"


class _AlwaysEmpty:
    """An order book holding nothing, so the guards under test are the driver's."""

    def get(self, client_order_id: str) -> None:
        return None

    def all(self, symbol: str | None = None) -> tuple:
        return ()

    def has_pending(self, symbol: str, **_keywords: object) -> bool:
        return False

    def pending(self, symbol=None, **_keywords: object) -> tuple:
        return ()

    def has_pending_fill_projection(self, client_order_id: str) -> bool:
        return False


class _PendingOnce(_AlwaysEmpty):
    """One order working, then none: the settling this driver has to notice."""

    def __init__(self) -> None:
        self.asked = 0

    def has_pending(self, symbol: str, **_keywords: object) -> bool:
        self.asked += 1
        return self.asked == 1


def _context(venue, book, now, ledger=None, store=None):
    from ohlryn.application.live.position_ledger import LivePositionLedger

    store = MemoryTradeStore() if store is None else store
    return LiveContext(
        now=now,
        market=venue,
        order_book=book,
        orders_enabled=True,
        store=store,
        ledger=ledger or LivePositionLedger(store),
    )


def _size_against(driver, capital: float) -> None:
    """Give a started driver this much capital of its own to size against."""

    weight = driver.capital_observation()["capital_weight"]
    driver.follow_account(capital / weight, at=datetime.now(UTC))


async def _started(
    venue,
    frame,
    book,
    instruments=(PAIR,),
    strategy_type=CrossoverStrategy,
    strategy_id=STRATEGY_ID,
    calendar=None,
    stop_loss_placement="local",
    take_profit_placement="local",
    entry_lead_seconds=0.0,
    store=None,
):
    """A driver bound to one venue and walked up to the entry candle."""

    from ohlryn.application.live import LiveStrategyDriver, StrategyDataRequirements

    driver = LiveStrategyDriver(
        strategy_id=strategy_id,
        strategy_type=strategy_type,
        params={},
        instrument_ids=instruments,
        requirements=StrategyDataRequirements(
            primary_timeframe=TIMEFRAME,
            required_history_bars=len(frame),
        ),
        capital_weight=1_000.0,
        calendar=calendar,
        stop_loss_placement=stop_loss_placement,
        take_profit_placement=take_profit_placement,
        entry_lead_seconds=entry_lead_seconds,
    )
    venue.now = frame.index[-1].to_pydatetime()
    await driver.start(_context(venue, book, venue.now, store=store))
    return driver


async def test_the_driver_enters_short_when_the_row_asks_and_the_strategy_allows_it() -> None:
    """The live side reads the entry rule, not only the backtest side."""

    frame = candles()
    venue = ReplayVenue(frame)
    driver = await _started(venue, frame, _AlwaysEmpty(), strategy_type=_ShortStrategy)
    opened = frame.index[_ENTRY_CANDLE].to_pydatetime()

    commands = await driver.on_candle_close(
        _context(venue, _AlwaysEmpty(), opened + timedelta(seconds=1))
    )

    assert [_kind(command) for command in commands] == ["enter_short"]


async def test_each_instrument_is_driven_with_base_params_then_its_override() -> None:
    """Live instantiation follows the same merge and instance rule as backtest."""

    from ohlryn.application.live import LiveStrategyDriver, StrategyDataRequirements

    other = "SECOND/USDT:USDT"
    seen: dict[str, set[int]] = {PAIR: set(), other: set()}

    class _PerInstrument(CrossoverStrategy):
        async def calculate_indicators(self, pair, dataframe):
            seen[pair].add(self.fast)
            return await super().calculate_indicators(pair, dataframe)

    frame = candles()
    venue = ReplayVenue(frame)
    driver = LiveStrategyDriver(
        strategy_id=STRATEGY_ID,
        strategy_type=_PerInstrument,
        params={"fast": 2, "slow": 4},
        pair_params={other: {"fast": 3}},
        instrument_ids=(PAIR, other),
        requirements=StrategyDataRequirements(
            primary_timeframe=TIMEFRAME,
            required_history_bars=len(frame),
        ),
        capital_weight=1.0,
    )
    now = frame.index[-1].to_pydatetime()
    context = _context(venue, _AlwaysEmpty(), now)

    await driver.start(context)
    await driver.on_candle_close(context)
    await driver.stop()

    assert seen == {PAIR: {2}, other: {3}}


def test_an_instrument_override_must_match_the_strategy_parameter_type() -> None:
    from ohlryn.application.live import (
        LiveConfigError,
        LiveStrategyDriver,
        StrategyDataRequirements,
    )

    with pytest.raises(LiveConfigError, match="fast.*not an integer"):
        LiveStrategyDriver(
            strategy_id=STRATEGY_ID,
            strategy_type=CrossoverStrategy,
            params={"fast": 2},
            pair_params={PAIR: {"fast": "3"}},
            instrument_ids=(PAIR,),
            requirements=StrategyDataRequirements(primary_timeframe=TIMEFRAME),
            capital_weight=1.0,
        )


def test_a_strategy_declaring_warmup_bars_is_refused_as_a_backtest_refuses_it() -> None:
    """The history a live run fetches is the strategy's setting, as in research.

    A class still carrying the retired attribute would fetch what its settings
    say while its source reads as though the attribute decided; the refusal is
    the one the backtest gives, so the fix is the same wherever it is found.
    """

    from ohlryn.application.live import LiveStrategyDriver, StrategyDataRequirements
    from ohlryn.strategy.capabilities import RetiredDeclarationError

    class _DeclaresItsOwnWarmup(CrossoverStrategy):
        warmup_bars = 2500

    with pytest.raises(RetiredDeclarationError, match="warmup_bars = 2500"):
        LiveStrategyDriver(
            strategy_id=STRATEGY_ID,
            strategy_type=_DeclaresItsOwnWarmup,
            params={"fast": 2},
            instrument_ids=(PAIR,),
            requirements=StrategyDataRequirements(primary_timeframe=TIMEFRAME),
            capital_weight=1.0,
        )


async def test_a_signalled_exit_is_withheld_from_a_losing_position_when_told_to() -> None:
    """The live side reads the exit rule too, including what withholds it."""

    frame = candles()
    opened = frame.index[_EXIT_CANDLE].to_pydatetime()

    withheld = await _tick_holding(frame, opened, _HoldsLosersStrategy)
    taken = await _tick_holding(frame, opened, _ExitsAnywayStrategy)

    assert withheld == ()
    assert [_kind(command) for command in taken] == ["exit"]


@pytest.mark.parametrize(
    ("entry_side", "partial_side", "exit_side"),
    [
        (OrderSide.BUY, OrderSide.SELL, OrderSide.SELL),
        (OrderSide.SELL, OrderSide.BUY, OrderSide.BUY),
    ],
)
async def test_a_signalled_exit_closes_only_the_amount_left_after_a_partial_reduce(
    entry_side: OrderSide,
    partial_side: OrderSide,
    exit_side: OrderSide,
) -> None:
    """A later exit closes current ownership, not the position's first size."""

    frame = candles()
    opened = frame.index[_EXIT_CANDLE].to_pydatetime()
    venue = ReplayVenue(frame)
    book = _AlwaysEmpty()
    ledger = LivePositionLedger(MemoryTradeStore())
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=STRATEGY_ID,
        side=entry_side,
        quantity=2.0,
        price=100.0,
        at=frame.index[0].to_pydatetime(),
        order_id="entry",
        client_order_id="entry",
    )
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=STRATEGY_ID,
        side=partial_side,
        quantity=0.5,
        price=110.0,
        at=frame.index[1].to_pydatetime(),
        order_id="partial-tp",
        client_order_id="partial-tp",
    )
    driver = await _started(venue, frame, book, strategy_type=_ExitsEitherWayStrategy)

    (closed,) = await driver.on_candle_close(
        _context(venue, book, opened + timedelta(seconds=1), ledger=ledger)
    )

    assert closed.intent.logical_risk is StrategyRisk.DECREASE
    assert closed.intent.side is exit_side
    assert not closed.intent.reduce_only
    assert closed.intent.amount == pytest.approx(1.5)


async def test_a_restarted_driver_closes_the_restored_current_amount(tmp_path) -> None:
    """Restart restores the partial reduce before the next exit is sized."""

    from ohlryn.application.live.trade_store import SqliteTradeStore

    frame = candles()
    path = tmp_path / "trades.db"
    first_store = SqliteTradeStore(path)
    first = LivePositionLedger(first_store)
    await first.apply_fill(
        pair=PAIR,
        strategy_id=STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=2.0,
        price=100.0,
        at=frame.index[0].to_pydatetime(),
        order_id="entry",
        client_order_id="entry",
    )
    await first.apply_fill(
        pair=PAIR,
        strategy_id=STRATEGY_ID,
        side=OrderSide.SELL,
        quantity=0.5,
        price=110.0,
        at=frame.index[1].to_pydatetime(),
        order_id="partial-tp",
        client_order_id="partial-tp",
    )
    first_store.close()

    restarted_store = SqliteTradeStore(path)
    restarted = LivePositionLedger(restarted_store)
    await restarted.restore()
    venue = ReplayVenue(frame)
    book = _AlwaysEmpty()
    driver = await _started(venue, frame, book, strategy_type=_ExitsAnywayStrategy)
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)

    (closed,) = await driver.on_candle_close(
        _context(venue, book, now, ledger=restarted, store=restarted_store)
    )

    assert closed.intent.amount == pytest.approx(1.5)
    restarted_store.close()


async def _tick_holding(frame, opened, strategy_type):
    """One tick of a strategy already holding a position bought far too high."""

    from ohlryn.application.live.position_ledger import LivePositionLedger

    venue = ReplayVenue(frame)
    book = _AlwaysEmpty()
    ledger = LivePositionLedger(MemoryTradeStore())
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=2.0,
        price=10_000.0,
        at=opened,
        order_id="seed",
        client_order_id="seed",
    )
    driver = await _started(venue, frame, book, strategy_type=strategy_type)
    return await driver.on_candle_close(
        _context(venue, book, opened + timedelta(seconds=1), ledger=ledger)
    )


#: The candle whose closed row says to exit, so a position can be offered one.
_EXIT_CANDLE = 7


class _ShortStrategy(CrossoverStrategy):
    """The crossover, taken the other way round."""

    can_short = True

    async def calculate_entry_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["enter_long"] = 0
        frame["enter_short"] = (frame["fast_ma"] > frame["slow_ma"]).astype(int)
        return frame


class _ExitsAnywayStrategy(CrossoverStrategy):
    """Closes on the signal whatever the position is worth."""

    exit_profit_only = False


class _ExitsEitherWayStrategy(_ExitsAnywayStrategy):
    """Signals the same exit for a long or a short holding."""

    can_short = True

    async def calculate_exit_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["exit_long"] = 1
        frame["exit_short"] = 1
        return frame


class _HoldsLosersStrategy(_ExitsAnywayStrategy):
    """The same, told to wait for the position to be worth something."""

    exit_profit_only = True


async def test_a_run_whose_candles_all_fall_outside_its_sessions_refuses_to_start() -> None:
    """The calendar filters the timeline, with the function the backtest uses.

    These candles are a Sunday. Under a session calendar none of them survives,
    and a strategy handed nothing is refused rather than left ticking over an
    empty frame.
    """

    from ohlryn.application.live.errors import LiveConfigError
    from ohlryn.calendar import get_calendar

    with pytest.raises(LiveConfigError, match="published none"):
        await _drive(calendar=get_calendar("nyse_rth"))


async def test_the_driver_does_not_send_while_the_market_it_named_is_closed() -> None:
    """A backtest has no candle outside its calendar and so cannot act there.

    A live process has a clock that keeps running. What stops it acting on a
    standing signal at 06:00 is asking the calendar, and the deferral leaves the
    candle undecided so the signal is taken when the session opens.
    """

    from ohlryn.calendar import get_calendar

    # A Monday, so enough of the frame overlaps a real session to survive the
    # filter and warm the strategy's averages.
    frame = candles(start=datetime(2026, 3, 2, 14, tzinfo=UTC))
    closed, opened = await _drive_at(frame, get_calendar("nyse_rth"), _AlwaysEntering)

    assert closed == ()
    assert [_kind(command) for command in opened] == ["enter_long"]


class _AlwaysEntering(CrossoverStrategy):
    """Wants in on every closed candle, so what varies is only the calendar."""

    async def calculate_entry_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["enter_long"] = 1
        return frame

    async def calculate_exit_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["exit_long"] = 0
        return frame


async def _drive_at(frame, calendar, strategy_type):
    """One tick while this calendar is shut, and one after it opens again.

    Both read the same last closed candle: the deferral leaves it undecided,
    which is the whole point -- a signal is not walked past because the clock
    happened to move while the market was closed.
    """

    venue = ReplayVenue(frame)
    book = _AlwaysEmpty()
    driver = await _started(venue, frame, book, strategy_type=strategy_type, calendar=calendar)
    # 22:00 UTC is past the 21:00 close; 15:00 the next day is inside the
    # session that follows, with the same candle still the last one closed.
    opened_at = frame.index[0].to_pydatetime()
    before = opened_at.replace(hour=22) + timedelta(seconds=1)
    inside = opened_at.replace(hour=15) + timedelta(days=1, seconds=1)
    venue.now = before
    closed = await driver.on_candle_close(_context(venue, book, before))
    venue.now = inside
    return closed, await driver.on_candle_close(_context(venue, book, inside))


class _StoppedStrategy(CrossoverStrategy):
    """Holds a stop a fixed distance under the entry."""

    stop_at = 90.0

    async def custom_stop_loss(self, current_time, trade, current_rate, side, context):
        return self.stop_at


class _AnalyzedStopStrategy(CrossoverStrategy):
    observed_rows: list[int] = []

    async def custom_stop_loss(self, current_time, trade, current_rate, side, context):
        frame = self.dp.get_analyzed_dataframe(trade.pair, TIMEFRAME, current_time)
        type(self).observed_rows.append(len(frame))
        return None


async def test_a_recovered_position_stop_callback_sees_the_current_analysis() -> None:
    frame = candles()
    venue = ReplayVenue(frame)
    ledger = await _holding(frame)
    driver = await _started(
        venue,
        frame,
        _AlwaysEmpty(),
        strategy_type=_AnalyzedStopStrategy,
    )
    now = frame.index[-1].to_pydatetime() + timedelta(seconds=1)
    _AnalyzedStopStrategy.observed_rows = []

    await driver.on_candle_close(_context(venue, _AlwaysEmpty(), now, ledger=ledger))

    assert _AnalyzedStopStrategy.observed_rows[0] == len(frame) - 1


class _FillLifecycleStrategy(_StoppedStrategy):
    contexts: list[tuple[str, StopLossTakeProfitContext]] = []

    async def calculate_entry_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["enter_long"] = 0
        return frame

    async def calculate_exit_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["exit_long"] = 0
        return frame

    async def custom_stop_loss(self, current_time, trade, current_rate, side, context):
        type(self).contexts.append(("sl", context))
        return {
            StopLossTakeProfitContext.INITIAL_ENTRY: 90.0,
            StopLossTakeProfitContext.POSITION_ADJUSTMENT: 95.0,
            StopLossTakeProfitContext.UPDATE: 97.0,
        }[context]

    async def custom_take_profit(self, current_time, trade, current_rate, side, context):
        type(self).contexts.append(("tp", context))
        return TakeProfitRequest(
            price={
                StopLossTakeProfitContext.INITIAL_ENTRY: 120.0,
                StopLossTakeProfitContext.POSITION_ADJUSTMENT: 125.0,
                StopLossTakeProfitContext.UPDATE: 130.0,
            }[context]
        )


async def test_sl_and_tp_initial_values_follow_fill_lifecycle_contexts() -> None:
    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _RestingBook()
    store = MemoryTradeStore()
    ledger = LivePositionLedger(store)
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=1.0,
        price=100.0,
        at=frame.index[0].to_pydatetime(),
        order_id="entry",
        client_order_id="entry",
    )
    driver = await _started(venue, frame, book, strategy_type=_FillLifecycleStrategy)
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    _FillLifecycleStrategy.contexts = []

    await driver.on_candle_close(_context(venue, book, now, ledger=ledger, store=store))
    trade = ledger.position(PAIR, STRATEGY_ID)
    assert trade is not None
    assert _FillLifecycleStrategy.contexts[:2] == [
        ("sl", StopLossTakeProfitContext.INITIAL_ENTRY),
        ("tp", StopLossTakeProfitContext.INITIAL_ENTRY),
    ]
    assert trade.initial_stop_loss == 90.0
    assert trade.stop_loss == 90.0
    assert trade.initial_take_profit == 120.0
    assert trade.take_profit == 120.0

    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=0.5,
        price=110.0,
        at=now,
        order_id="add",
        client_order_id="add",
    )
    # Each fill is followed by the next close, where the position is asked again.
    now = venue.now = now + STEP
    await driver.on_candle_close(_context(venue, book, now, ledger=ledger, store=store))

    assert _FillLifecycleStrategy.contexts[2:4] == [
        ("sl", StopLossTakeProfitContext.POSITION_ADJUSTMENT),
        ("tp", StopLossTakeProfitContext.POSITION_ADJUSTMENT),
    ]
    assert trade.initial_stop_loss == 90.0
    assert trade.stop_loss == 95.0
    assert trade.initial_take_profit == 120.0
    assert trade.take_profit == 125.0

    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=STRATEGY_ID,
        side=OrderSide.SELL,
        quantity=0.25,
        price=115.0,
        at=now + timedelta(seconds=2),
        order_id="reduce",
        client_order_id="reduce",
    )
    now = venue.now = now + STEP
    await driver.on_candle_close(_context(venue, book, now, ledger=ledger, store=store))

    assert _FillLifecycleStrategy.contexts[4:6] == [
        ("sl", StopLossTakeProfitContext.POSITION_ADJUSTMENT),
        ("tp", StopLossTakeProfitContext.POSITION_ADJUSTMENT),
    ]
    assert trade.initial_stop_loss == 90.0
    assert trade.initial_take_profit == 120.0


async def test_an_entry_split_into_open_and_add_before_the_first_look_is_an_initial_entry() -> None:
    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _RestingBook()
    store = MemoryTradeStore()
    ledger = LivePositionLedger(store)
    at = frame.index[0].to_pydatetime()
    for quantity, offset in ((0.6, 0), (0.4, 10)):
        await ledger.apply_fill(
            pair=PAIR,
            strategy_id=STRATEGY_ID,
            side=OrderSide.BUY,
            quantity=quantity,
            price=100.0,
            at=at + timedelta(milliseconds=offset),
            order_id="entry",
            client_order_id="entry",
        )
    driver = await _started(venue, frame, book, strategy_type=_FillLifecycleStrategy)
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    _FillLifecycleStrategy.contexts = []

    await driver.on_candle_close(_context(venue, book, now, ledger=ledger, store=store))

    trade = ledger.position(PAIR, STRATEGY_ID)
    assert trade is not None
    assert [order.position_effect for order in trade.orders] == [
        PositionEffect.OPEN,
        PositionEffect.ADD,
    ]
    assert _FillLifecycleStrategy.contexts[:2] == [
        ("sl", StopLossTakeProfitContext.INITIAL_ENTRY),
        ("tp", StopLossTakeProfitContext.INITIAL_ENTRY),
    ]
    assert trade.initial_stop_loss == 90.0
    assert trade.initial_take_profit == 120.0


@pytest.mark.parametrize("fill_side", [OrderSide.BUY, OrderSide.SELL])
async def test_same_candle_resize_refreshes_sl_and_tp_once_on_the_new_holding(fill_side) -> None:
    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _RestingBook()
    store = MemoryTradeStore()
    ledger = LivePositionLedger(store)
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=1.0,
        price=100.0,
        at=frame.index[0].to_pydatetime(),
        order_id="entry",
        client_order_id="entry",
    )
    driver = await _started(venue, frame, book, strategy_type=_FillLifecycleStrategy)
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    _FillLifecycleStrategy.contexts = []
    await driver.on_candle_close(_context(venue, book, now, ledger=ledger, store=store))
    _FillLifecycleStrategy.contexts = []

    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=STRATEGY_ID,
        side=fill_side,
        quantity=0.25,
        price=100.0,
        at=now + timedelta(seconds=1),
        order_id="resize",
        client_order_id="resize",
    )
    for seconds in (2, 3):
        await driver.on_candle_close(
            _context(venue, book, now + timedelta(seconds=seconds), ledger=ledger, store=store)
        )

    assert _FillLifecycleStrategy.contexts == [
        ("sl", StopLossTakeProfitContext.POSITION_ADJUSTMENT),
        ("tp", StopLossTakeProfitContext.POSITION_ADJUSTMENT),
    ]
    trade = ledger.position(PAIR, STRATEGY_ID)
    assert trade is not None
    assert trade.stop_loss == 95.0
    assert trade.take_profit == 125.0

    venue.now = now + STEP
    await driver.on_candle_close(_context(venue, book, venue.now, ledger=ledger, store=store))
    assert _FillLifecycleStrategy.contexts[2:] == [
        ("sl", StopLossTakeProfitContext.UPDATE),
        ("tp", StopLossTakeProfitContext.UPDATE),
    ]


@pytest.mark.parametrize(
    "callback", ["custom_stop_loss", "adjust_trade_position", "custom_exit", "custom_take_profit"]
)
async def test_failed_management_callback_is_retried_in_the_same_candle(monkeypatch, callback):
    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _RestingBook()
    store = MemoryTradeStore()
    ledger = LivePositionLedger(store)
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=1.0,
        price=100.0,
        at=frame.index[0].to_pydatetime(),
        order_id="entry",
        client_order_id="entry",
    )
    monkeypatch.setattr(_FillLifecycleStrategy, "position_adjustment_enable", True)
    driver = await _started(venue, frame, book, strategy_type=_FillLifecycleStrategy)
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    await driver.on_candle_close(_context(venue, book, now, ledger=ledger, store=store))
    original = getattr(_FillLifecycleStrategy, callback)
    attempts = 0

    async def failing_once(self, *args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise TimeoutError("temporary management callback failure")
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(_FillLifecycleStrategy, callback, failing_once)
    venue.now = now = now + STEP
    await driver.on_candle_close(_context(venue, book, now, ledger=ledger, store=store))
    assert attempts == 1
    for seconds in (5, 10):
        await driver.on_candle_close(
            _context(venue, book, now + timedelta(seconds=seconds), ledger=ledger, store=store)
        )
    assert attempts == 2, "retry the failed callback once, then keep the successful answer"


async def test_sl_and_tp_fill_lifecycle_context_survives_restart(tmp_path) -> None:
    from ohlryn.application.live.trade_store import SqliteTradeStore

    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    path = tmp_path / "trades.db"
    first_store = SqliteTradeStore(path)
    first_ledger = LivePositionLedger(first_store)
    await first_ledger.apply_fill(
        pair=PAIR,
        strategy_id=STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=1.0,
        price=100.0,
        at=frame.index[0].to_pydatetime(),
        order_id="entry",
        client_order_id="entry",
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    first_driver = await _started(
        venue, frame, _RestingBook(), strategy_type=_FillLifecycleStrategy
    )
    _FillLifecycleStrategy.contexts = []
    await first_driver.on_candle_close(
        _context(venue, _RestingBook(), now, ledger=first_ledger, store=first_store)
    )
    first_store.close()

    reopened_store = SqliteTradeStore(path)
    restored = LivePositionLedger(reopened_store)
    await restored.restore()
    restarted_driver = await _started(
        venue, frame, _RestingBook(), strategy_type=_FillLifecycleStrategy
    )
    _FillLifecycleStrategy.contexts = []
    await restarted_driver.on_candle_close(
        _context(
            venue,
            _RestingBook(),
            now + timedelta(seconds=1),
            ledger=restored,
            store=reopened_store,
        )
    )

    trade = restored.position(PAIR, STRATEGY_ID)
    assert trade is not None
    assert _FillLifecycleStrategy.contexts[:2] == [
        ("sl", StopLossTakeProfitContext.UPDATE),
        ("tp", StopLossTakeProfitContext.UPDATE),
    ]
    assert trade.initial_stop_loss == 90.0
    assert trade.stop_loss == 97.0
    assert trade.initial_take_profit == 120.0
    assert trade.take_profit == 130.0
    reopened_store.close()


async def test_a_local_stop_closes_at_market_when_the_price_breaches_it() -> None:
    """What a backtest does, and what protects nothing while the process is down."""

    submitted = await _tick_with_stop(placement="local", price=80.0)

    assert [command.intent.order_type for command in submitted] == [OrderType.MARKET]
    assert submitted[0].intent.logical_risk is StrategyRisk.DECREASE
    assert not submitted[0].intent.reduce_only
    assert submitted[0].intent.side is OrderSide.SELL
    assert submitted[0].intent.client_order_id.startswith("oh1_")


async def test_a_local_stop_that_is_not_breached_asks_for_no_stop() -> None:
    """The tick goes on to the ordinary decision, and no stop is sent.

    Asserted on the decision the id carries rather than on the tick being
    silent: this candle's signal is an exit, and an exit that a *signal* asked
    for is not the stop firing.
    """

    submitted = await _tick_with_stop(placement="local", price=120.0)

    assert [command.intent.client_order_id for command in submitted] == [
        decision_id(
            _PROTECTIVE_STRATEGY_ID,
            PAIR,
            "x",
            candles().index[_EXIT_CANDLE - 1].to_pydatetime(),
        )
    ]


async def test_a_venue_stop_rests_at_the_exchange_before_it_is_breached() -> None:
    """The half that outlives the process: an order is there while nothing happens."""

    resting, *rest = await _tick_with_stop(placement="venue", price=120.0)
    assert _only_the_signal_exit(rest)

    assert resting.intent.order_type is OrderType.STOP_MARKET
    assert resting.intent.price == 90.0
    assert not resting.intent.reduce_only
    assert resting.intent.role is ExecutionOrderRole.PROTECTIVE
    assert len(resting.intent.client_order_id) <= 36


async def test_equal_timestamp_positions_use_distinct_protective_ids() -> None:
    async def protective_id(seed: str) -> str:
        frame = candles()
        venue = ReplayVenue(frame)
        venue.price_override = 120.0
        book = _RestingBook()
        store = MemoryTradeStore()
        ledger = LivePositionLedger(store)
        await ledger.apply_fill(
            pair=PAIR,
            strategy_id=_PROTECTIVE_STRATEGY_ID,
            side=OrderSide.BUY,
            quantity=1.0,
            price=100.0,
            at=EPOCH,
            order_id=seed,
            client_order_id=seed,
        )
        driver = await _started(
            venue,
            frame,
            book,
            strategy_type=_StoppedStrategy,
            strategy_id=_PROTECTIVE_STRATEGY_ID,
            stop_loss_placement="venue",
        )
        now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
        command, *rest = await driver.on_candle_close(
            _context(venue, book, now, ledger=ledger, store=store)
        )
        assert _only_the_signal_exit(rest)
        return command.intent.client_order_id

    assert await protective_id("position-a") != await protective_id("position-b")


async def test_finished_partial_protection_is_replaced_for_the_remaining_position() -> None:
    class _TerminalProtectionBook(_RestingBook):
        def pending(self, symbol=None, *, strategy_id=None, include_protective=False):
            return ()

    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 120.0
    store = MemoryTradeStore()
    ledger = LivePositionLedger(store)
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=_PROTECTIVE_STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=1.0,
        price=100.0,
        at=EPOCH,
        order_id="entry",
        client_order_id="entry",
    )
    driver = await _started(
        venue,
        frame,
        _RestingBook(),
        strategy_type=_StoppedStrategy,
        strategy_id=_PROTECTIVE_STRATEGY_ID,
        stop_loss_placement="venue",
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    initial, *rest = await driver.on_candle_close(
        _context(venue, _RestingBook(), now, ledger=ledger, store=store)
    )
    assert _only_the_signal_exit(rest)
    terminal = _TerminalProtectionBook()
    terminal.rest((initial,))
    terminal.terminal(
        initial.intent.client_order_id,
        ExecutionStatus.FILLED,
        cumulative_filled_quantity=0.4,
    )
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=_PROTECTIVE_STRATEGY_ID,
        side=OrderSide.SELL,
        quantity=0.4,
        price=90.0,
        at=now,
        order_id="partial-stop-child",
        client_order_id=initial.intent.client_order_id,
    )

    (replacement,) = await driver.on_candle_close(
        _context(venue, terminal, now + timedelta(seconds=1), ledger=ledger, store=store)
    )

    assert replacement.intent.role is ExecutionOrderRole.PROTECTIVE
    assert replacement.intent.client_order_id != initial.intent.client_order_id
    assert replacement.intent.amount == pytest.approx(0.6)


async def test_a_moved_stop_waits_for_cancellation_before_replacement() -> None:
    """Two full-size stops must never coexist while the trigger moves."""

    frame = candles()
    venue = ReplayVenue(frame)
    book = _RestingBook()
    ledger = await _holding(frame)
    driver = await _started(
        venue, frame, book, strategy_type=_StoppedStrategy, stop_loss_placement="venue"
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)

    placed = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    old_stop_id = placed[0].intent.client_order_id
    book.rest(placed)
    # The strategy is asked again at the next close, not twice in one candle.
    driver._strategy.stop_at = 95.0
    now = venue.now = now + STEP
    moved = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    assert [type(command).__name__ for command in moved] == ["CancelOrder"]
    assert moved[0].client_order_id == old_stop_id
    book.cancel_pending(old_stop_id)
    settled = await driver.on_candle_close(
        _context(venue, book, now + timedelta(seconds=1), ledger=ledger)
    )
    assert not any(
        isinstance(command, SubmitOrder) and command.intent.role is ExecutionOrderRole.PROTECTIVE
        for command in settled
    )
    book.terminal(old_stop_id, ExecutionStatus.CANCELED)

    (replacement,) = await driver.on_candle_close(
        _context(venue, book, now + timedelta(seconds=2), ledger=ledger)
    )
    assert isinstance(replacement, SubmitOrder)
    assert replacement.intent.price == 95.0
    assert replacement.intent.client_order_id != old_stop_id


class _ExitingStoppedStrategy(_StoppedStrategy):
    """Holds a stop it may move, and may ask to exit on the same candle; no signals."""

    exit_now = False

    async def calculate_entry_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["enter_long"] = 0
        return frame

    async def calculate_exit_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["exit_long"] = 0
        return frame

    async def custom_exit(self, current_time, pair, trade, current_rate):
        return self.exit_now


async def test_a_stop_that_only_moved_lets_the_same_candle_ask_for_the_exit() -> None:
    """A moved stop is not an exit: the candle goes on to `custom_exit`, as the backtest does.

    Seen in a design review of the tick-free run: the close returned as soon
    as the stop had anything to say -- the old venue order withdrawn, a new
    one sized -- and skipped the resize and both exits of that candle. There
    was no tick to ask them on. A break-even move and an exit signal on the
    same fifteen-minute candle left the position open; a trailing strategy
    never had `custom_exit` asked at all.
    """

    frame = candles()
    venue = ReplayVenue(frame)
    book = _RestingBook()
    ledger = await _holding(frame)
    _ExitingStoppedStrategy.exit_now = False
    _ExitingStoppedStrategy.stop_at = 90.0
    driver = await _started(
        venue, frame, book, strategy_type=_ExitingStoppedStrategy, stop_loss_placement="venue"
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    (placed,) = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    book.rest((placed,))
    try:
        _ExitingStoppedStrategy.stop_at = 95.0
        _ExitingStoppedStrategy.exit_now = True
        now = venue.now = now + STEP

        moved, exited = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))

        assert isinstance(moved, CancelOrder)
        assert moved.client_order_id == placed.intent.client_order_id
        assert isinstance(exited, SubmitOrder)
        assert exited.intent.role is not ExecutionOrderRole.PROTECTIVE
        assert exited.intent.side is OrderSide.SELL
        assert exited.intent.order_type is OrderType.MARKET
    finally:
        _ExitingStoppedStrategy.exit_now = False
        _ExitingStoppedStrategy.stop_at = 90.0


async def test_a_stop_left_by_a_position_that_ended_is_withdrawn() -> None:
    """A stop outlives the position it was placed for, and must not.

    Nothing above this reaches an instrument once the position is gone -- the
    stop and the target are both asked only of a position -- so a stop placed
    to close a long would sit on the book with nothing to close, and the next
    time price reached it, it would open a short.
    """

    frame = candles()
    venue = ReplayVenue(frame)
    book = _RestingBook()
    ledger = await _holding(frame)
    driver = await _started(
        venue, frame, book, strategy_type=_StoppedStrategy, stop_loss_placement="venue"
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    placed, *rest = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    assert _only_the_signal_exit(rest)
    book.rest((placed,))

    # The position ends -- by an exit, a manual close, anything. The order that
    # was guarding it is still on the venue.
    flat = LivePositionLedger(MemoryTradeStore())
    withdrawn = await driver.on_candle_close(
        _context(venue, book, now + timedelta(seconds=1), ledger=flat)
    )

    assert [type(command).__name__ for command in withdrawn] == ["CancelOrder"]
    assert withdrawn[0].client_order_id == placed.intent.client_order_id
    book.cancel_pending(placed.intent.client_order_id)

    waiting = await driver.on_candle_close(
        _context(venue, book, now + timedelta(seconds=2), ledger=flat)
    )
    assert waiting == ()


async def test_a_conditional_order_this_run_did_not_place_is_left_alone() -> None:
    """The line the cleanup does not cross.

    Withdrawing what this run placed is tidying up after itself. Cancelling a
    conditional order somebody else left is destroying an instruction this
    process did not give, and which of the two opinions about the position is
    right is not something it can work out.
    """

    frame = candles()
    venue = ReplayVenue(frame)
    book = _RestingBook()
    driver = await _started(
        venue, frame, book, strategy_type=_StoppedStrategy, stop_loss_placement="venue"
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    # A stop resting at the venue that this run's order book knows nothing of.
    venue.orders["someone-elses-stop"] = ExchangeOrder(
        order_id="9001",
        client_order_id="someone-elses-stop",
        symbol=PAIR,
        status=OrderStatus.PENDING,
        type=OrderType.STOP_MARKET,
        side=OrderSide.SELL,
        position_side=ExchangePositionSide.BOTH,
        price=90.0,
        avg_price=0.0,
        orig_qty=1.0,
        exec_qty=0.0,
        exec_quote=0.0,
        time_in_force=TimeInForce.GTC,
        updated_at=now,
    )
    flat = LivePositionLedger(MemoryTradeStore())

    commands = await driver.on_candle_close(_context(venue, book, now, ledger=flat))

    assert commands == ()


async def test_a_resting_stop_is_not_expired_by_the_order_timeout() -> None:
    """A protective order exists to rest until it triggers.

    The coordinator cancels an order that outlives its deadline, and the
    default deadline is measured in seconds while the position it guards is
    measured in hours. Expiring it would cancel the protection it was placed
    to give.
    """

    from datetime import UTC, datetime

    from ohlryn.live import ExecutionStatus, LiveExecutionCoordinator

    venue = ReplayVenue(candles(), defer_fills=True)
    clock = FixedClock(datetime(2026, 3, 1, tzinfo=UTC))
    coordinator = LiveExecutionCoordinator(
        venue, MemoryRepository(), MemoryEventSink(), clock=clock
    )
    await coordinator.submit(
        OrderIntent(
            client_order_id="stop-1",
            symbol=PAIR,
            side=OrderSide.SELL,
            order_type=OrderType.STOP_MARKET,
            amount=1.0,
            price=90.0,
            reduce_only=True,
            role=ExecutionOrderRole.PROTECTIVE,
            rests=True,
        )
    )

    clock.set(clock.now() + timedelta(hours=2))
    await coordinator.tick(clock.now())

    resting = coordinator.get_order("stop-1")
    assert resting is not None
    assert resting.status is not ExecutionStatus.CANCEL_PENDING
    assert not resting.status.is_terminal


async def test_a_live_venue_stop_is_never_closed_by_the_engine_as_well() -> None:
    """A venue stop the venue holds is the venue's to fire.

    Two paths racing to close one quantity is how a position gets closed
    twice, so a breach the engine sees while the venue's order is resting --
    or being withdrawn and not yet confirmed gone -- places nothing.
    """

    frame = candles()
    venue = ReplayVenue(frame)
    book = _RestingBook()
    ledger = await _holding(frame)
    driver = await _started(
        venue, frame, book, strategy_type=_StoppedStrategy, stop_loss_placement="venue"
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)

    stop, *rest = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    assert _only_the_signal_exit(rest)
    assert stop.intent.order_type is OrderType.STOP_MARKET
    book.rest((stop,))
    venue.price_override = 80.0

    resting = await driver.watch_prices(
        _context(venue, book, now + timedelta(seconds=1), ledger=ledger)
    )
    assert resting == ()

    book.cancel_pending(stop.intent.client_order_id)
    withdrawing = await driver.watch_prices(
        _context(venue, book, now + timedelta(seconds=2), ledger=ledger)
    )
    assert withdrawing == ()


async def test_a_venue_stop_the_venue_refused_is_enforced_by_the_engine() -> None:
    """Refused at the venue, the quantity is unprotected and the engine closes it."""

    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 120.0
    book = _RestingBook()
    ledger = await _holding(frame)
    driver = await _started(
        venue, frame, book, strategy_type=_StoppedStrategy, stop_loss_placement="venue"
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    stop, *rest = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    assert _only_the_signal_exit(rest)
    # A stop names its own price; only an order without one carries the
    # price it was decided at.
    assert stop.intent.reference_price is None
    book.rest((stop,))
    book.terminal(stop.intent.client_order_id, ExecutionStatus.REJECTED)
    venue.price_override = 80.0

    (local,) = await driver.watch_prices(
        _context(venue, book, now + timedelta(seconds=1), ledger=ledger)
    )
    assert local.intent.order_type is OrderType.MARKET
    assert local.intent.tag == "stop_loss"
    assert local.intent.amount == pytest.approx(1.0)
    assert local.intent.reference_price == 80.0


async def test_a_venue_stop_being_moved_is_enforced_by_the_engine_once_the_old_one_is_gone() -> (
    None
):
    """Between the old stop's confirmed cancellation and the new one resting, the engine watches."""

    frame = candles()
    venue = ReplayVenue(frame)
    book = _RestingBook()
    ledger = await _holding(frame)
    driver = await _started(
        venue, frame, book, strategy_type=_StoppedStrategy, stop_loss_placement="venue"
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    stop, *rest = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    assert _only_the_signal_exit(rest)
    book.rest((stop,))
    book.cancel_pending(stop.intent.client_order_id)
    book.terminal(stop.intent.client_order_id, ExecutionStatus.CANCELED)
    venue.price_override = 80.0

    (local,) = await driver.watch_prices(
        _context(venue, book, now + timedelta(seconds=2), ledger=ledger)
    )
    assert local.intent.order_type is OrderType.MARKET
    assert local.intent.tag == "stop_loss"
    assert local.intent.amount == pytest.approx(1.0)


async def test_a_stop_moved_past_the_price_withdraws_the_venues_old_one_before_closing() -> None:
    """A stop moved to a level the price has already crossed is not stuck behind the old order.

    Seen on a paper run: the strategy moved its stop to break-even at a close
    where the price was already below it. The venue still held the old, lower
    stop for the whole quantity, so nothing was unprotected and nothing was
    done -- the move stalled until the price happened to rise back above the
    new level. The old order is withdrawn first; once the venue confirms it
    gone, the next price closes the position at market.
    """

    frame = candles()
    venue = ReplayVenue(frame)
    book = _RestingBook()
    ledger = await _holding(frame)
    driver = await _started(
        venue, frame, book, strategy_type=_StoppedStrategy, stop_loss_placement="venue"
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    stop, *rest = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    assert _only_the_signal_exit(rest)
    assert stop.intent.price == 90.0
    book.rest((stop,))
    venue.price_override = 100.0
    _StoppedStrategy.stop_at = 105.0
    try:
        later = now + timedelta(hours=1)
        venue.now = later
        withdrawn, *rest = await driver.on_candle_close(_context(venue, book, later, ledger=ledger))
        assert _only_the_signal_exit(rest)
        assert isinstance(withdrawn, CancelOrder)
        assert withdrawn.client_order_id == stop.intent.client_order_id
        # Until the venue confirms the cancellation the old stop covers the quantity.
        book.cancel_pending(stop.intent.client_order_id)
        assert (
            await driver.watch_prices(
                _context(venue, book, later + timedelta(seconds=1), ledger=ledger)
            )
            == ()
        )
        book.terminal(stop.intent.client_order_id, ExecutionStatus.CANCELED)

        (closed,) = await driver.watch_prices(
            _context(venue, book, later + timedelta(seconds=2), ledger=ledger)
        )
    finally:
        _StoppedStrategy.stop_at = 90.0

    assert closed.intent.order_type is OrderType.MARKET
    assert closed.intent.tag == "stop_loss"
    assert closed.intent.amount == pytest.approx(1.0)


async def test_a_venue_that_refuses_the_stop_is_asked_again_on_a_wait_not_on_every_price() -> None:
    """Seen on a paper run: a refused stop was placed again on every price, 530 times in 7 minutes.

    The refusal is remembered; the engine holds the level against the price
    meanwhile and closes at market when it is reached; the venue is asked
    again when the wait is over.
    """

    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _RestingBook()
    ledger = await _holding(frame)
    driver = await _started(
        venue, frame, book, strategy_type=_StoppedStrategy, stop_loss_placement="venue"
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    stop, *rest = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    assert _only_the_signal_exit(rest)
    assert stop.intent.order_type is OrderType.STOP_MARKET
    book.rest((stop,))
    book.terminal(stop.intent.client_order_id, ExecutionStatus.REJECTED)
    refused = _settled(stop.intent, status=ExecutionStatus.REJECTED)
    assert refused.refused_on_submission

    assert await driver.on_order_settled(_context(venue, book, now, ledger=ledger), refused) == ()
    for seconds in (1, 2, 30):
        assert (
            await driver.watch_prices(
                _context(venue, book, now + timedelta(seconds=seconds), ledger=ledger)
            )
            == ()
        ), "not placed again on the next price"

    # The engine still holds the level: reached, the position is closed at market.
    venue.price_override = 80.0
    (closed,) = await driver.watch_prices(
        _context(venue, book, now + timedelta(seconds=31), ledger=ledger)
    )
    assert closed.intent.order_type is OrderType.MARKET
    assert closed.intent.tag == "stop_loss"

    # The wait over, the venue is asked once more.
    venue.price_override = 100.0
    (again,) = await driver.watch_prices(
        _context(venue, book, now + timedelta(seconds=61), ledger=ledger)
    )
    assert again.intent.order_type is OrderType.STOP_MARKET
    assert again.intent.client_order_id != stop.intent.client_order_id


async def test_a_venue_stop_whose_fill_is_still_being_projected_is_not_closed_again() -> None:
    """Seen in review: the filled stop is gone from the book, the ledger still holds, the
    engine would close the whole position a second time and open the other side."""

    frame = candles()
    venue = ReplayVenue(frame)
    book = _RestingBook()
    ledger = await _holding(frame)
    driver = await _started(
        venue, frame, book, strategy_type=_StoppedStrategy, stop_loss_placement="venue"
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    stop, *rest = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    assert _only_the_signal_exit(rest)
    held = ledger.position(PAIR, STRATEGY_ID)
    assert held is not None
    assert held.get_custom_data("live_position_order_id:vsl") == stop.intent.client_order_id
    book.rest((stop,))
    # The venue filled it; its fill is in the outbox, not yet in the ledger.
    book.terminal(
        stop.intent.client_order_id, ExecutionStatus.FILLED, cumulative_filled_quantity=1.0
    )
    book.pending_fill_projection(stop.intent.client_order_id)
    venue.price_override = 80.0

    assert (
        await driver.watch_prices(_context(venue, book, now + timedelta(seconds=1), ledger=ledger))
        == ()
    )


async def test_a_fill_that_grows_the_position_does_not_ask_the_candles_management_again() -> None:
    """Only the fill that opens a position is followed by its candle's management."""

    _RateRecordingStrategy.exits = []
    _RateRecordingStrategy.adjustments = []
    _RateRecordingStrategy.stops = []
    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _RestingBook()
    ledger = await _holding(frame)
    driver = await _started(venue, frame, book, strategy_type=_RateRecordingStrategy)
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    asked = (len(_RateRecordingStrategy.adjustments), len(_RateRecordingStrategy.exits))
    assert asked[0] >= 1

    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=0.5,
        price=100.0,
        at=now + timedelta(seconds=2),
        order_id="add",
        client_order_id="add",
    )
    await driver.protect_position(
        _context(venue, book, now + timedelta(seconds=2), ledger=ledger), PAIR
    )

    assert (len(_RateRecordingStrategy.adjustments), len(_RateRecordingStrategy.exits)) == asked
    assert len(_RateRecordingStrategy.stops) >= 2, "the grown position's stop is still refreshed"


async def test_a_watched_entry_level_is_forgotten_once_its_candle_has_passed() -> None:
    """Seen in review: a watch outlived its candle while the next close was not yet received."""

    driver, venue, book, ledger, now = await _watching_breakout(placement="local")
    assert await driver.on_candle_close(_context(venue, book, now, ledger=ledger)) == ()
    assert PAIR in driver._entry_watch

    # The candle that asked for it ends one candle after the close that asked:
    # a moment before, the level still fires; a moment after -- the next close
    # not yet received, as live -- it is stale, not entered.
    expires_at = now - timedelta(seconds=1) + STEP
    venue.price_override = 100.0
    assert (
        await driver.watch_prices(
            _context(venue, book, expires_at - timedelta(seconds=1), ledger=ledger)
        )
        == ()
    )
    assert PAIR in driver._entry_watch
    venue.price_override = 250.0
    assert (
        await driver.watch_prices(
            _context(venue, book, expires_at + timedelta(seconds=1), ledger=ledger)
        )
        == ()
    )
    assert PAIR not in driver._entry_watch


async def test_the_engine_closes_only_what_no_venue_stop_covers() -> None:
    """A venue stop for part of the position leaves the engine the rest."""

    frame = candles()
    venue = ReplayVenue(frame)
    book = _RestingBook()
    ledger = await _holding(frame)
    driver = await _started(
        venue, frame, book, strategy_type=_StoppedStrategy, stop_loss_placement="venue"
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    stop, *rest = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    assert _only_the_signal_exit(rest)
    book.rest((SubmitOrder(replace(stop.intent, amount=0.4)),))
    venue.price_override = 80.0

    (local,) = await driver.watch_prices(
        _context(venue, book, now + timedelta(seconds=1), ledger=ledger)
    )
    assert local.intent.order_type is OrderType.MARKET
    assert local.intent.amount == pytest.approx(0.6)


async def test_a_triggered_venue_stop_leaves_the_close_to_the_venue() -> None:
    frame = candles()
    venue = ReplayVenue(frame)
    book = _RestingBook()
    ledger = await _holding(frame)
    driver = await _started(
        venue, frame, book, strategy_type=_StoppedStrategy, stop_loss_placement="venue"
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    stop, *rest = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    assert _only_the_signal_exit(rest)
    book.rest((stop,))
    book.triggered(stop.intent.client_order_id)
    venue.price_override = 80.0

    assert (
        await driver.watch_prices(_context(venue, book, now + timedelta(seconds=1), ledger=ledger))
        == ()
    )


class _RefusesBeforeSending(ReplayVenue):
    """A connector that refused before sending, and said so as a bare `ValueError`.

    How a live account's Binance connector refused its last BTC lot on 2026-10-02,
    before that refusal had a type of its own.
    """

    async def create_order(self, *_args, **_kwargs) -> ExchangeOrder:
        raise ValueError("order amount 0.0009999999999999992 rounds to zero at the venue's step")


async def test_a_close_stuck_submitting_in_a_checkpoint_is_replaced_once_the_venue_denies_it():
    """The order a live account restored for days: registered, never sent, never closed.

    It held the position's stop decision, so no later breach could close the
    lot. Once the venue has denied it for the grace it is closed, and the very
    next tick sends a new close under a new id.
    """

    from ohlryn.live import LiveExecutionCoordinator

    frame = candles()
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    clock = FixedClock(now)
    repository = MemoryRepository()
    ledger = await _holding(frame)

    refusing = _RefusesBeforeSending(frame)
    refusing.price_override = 80.0
    first = LiveExecutionCoordinator(refusing, repository, MemoryEventSink(), clock=clock)
    driver = await _started(refusing, frame, LiveOrderBook(first), strategy_type=_StoppedStrategy)
    (stuck,) = await driver.on_candle_close(
        _context(refusing, LiveOrderBook(first), now, ledger=ledger)
    )
    assert stuck.intent.order_type is OrderType.MARKET
    with pytest.raises(ValueError, match="rounds to zero"):
        await first.submit(stuck.intent)
    assert first.get_order(stuck.intent.client_order_id).status is ExecutionStatus.SUBMITTING

    venue = ReplayVenue(frame)
    venue.price_override = 80.0
    coordinator = LiveExecutionCoordinator(venue, repository, MemoryEventSink(), clock=clock)
    await coordinator.recover([])
    book = LiveOrderBook(coordinator)

    async def tick(at):
        clock.set(at)
        venue.now = at
        await coordinator.tick(at)
        return await driver.on_candle_close(_context(venue, book, at, ledger=ledger))

    denied = now + timedelta(seconds=10)
    grace = ExecutionPolicy().unacknowledged_order_grace
    assert await tick(denied) == ()
    assert await tick(denied + grace - timedelta(seconds=1)) == ()
    assert coordinator.get_order(stuck.intent.client_order_id).status is (
        ExecutionStatus.SUBMITTING
    )
    # A grace later the account still holds the lot the ledger holds: nothing
    # filled unseen.
    held = ledger.expectation(PAIR)
    assert held is not None
    await coordinator.reconcile_position(
        held,
        ExchangePosition(
            symbol=PAIR,
            leverage=1.0,
            mark_price=80.0,
            avg_price=100.0,
            position_side=ExchangePositionSide.BOTH,
            direction=held.direction,
            position_amount=held.quantity,
            initial_margin=80.0,
            maintenance_margin=1.0,
            unrealized_pnl=-20.0,
        ),
        now=denied + grace,
    )

    (replacement,) = await tick(denied + grace + timedelta(seconds=10))

    assert coordinator.get_order(stuck.intent.client_order_id).status is (ExecutionStatus.REJECTED)
    assert isinstance(replacement, SubmitOrder)
    assert replacement.intent.order_type is OrderType.MARKET
    assert replacement.intent.side is OrderSide.SELL
    assert replacement.intent.amount == stuck.intent.amount
    assert replacement.intent.client_order_id != stuck.intent.client_order_id


async def _holding(
    frame,
    *,
    strategy_id: str = STRATEGY_ID,
    entry_side: OrderSide = OrderSide.BUY,
):
    """A ledger holding one position, entered at a hundred."""

    from ohlryn.application.live.position_ledger import LivePositionLedger

    ledger = LivePositionLedger(MemoryTradeStore())
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=strategy_id,
        side=entry_side,
        quantity=1.0,
        price=100.0,
        at=frame.index[0].to_pydatetime(),
        order_id="seed",
        client_order_id="seed",
    )
    return ledger


async def test_a_local_stop_waits_for_the_strategy_session_to_open() -> None:
    """The backtest never loads a candle outside its calendar, so nothing acts.

    A breached stop the strategy watches itself is left alone while the session
    is shut, and closes the position on the first tick after it opens.
    """

    from ohlryn.calendar import get_calendar

    frame = candles(start=datetime(2026, 3, 2, 14, tzinfo=UTC))
    venue = ReplayVenue(frame)
    venue.price_override = 80.0
    book = _RestingBook()
    ledger = await _holding(frame, strategy_id=_PROTECTIVE_STRATEGY_ID)
    driver = await _started(
        venue,
        frame,
        book,
        strategy_type=_StoppedStrategy,
        strategy_id=_PROTECTIVE_STRATEGY_ID,
        calendar=get_calendar("nyse_rth"),
    )
    opened_at = frame.index[0].to_pydatetime()
    shut = opened_at.replace(hour=22) + timedelta(seconds=1)
    session = opened_at.replace(hour=15) + timedelta(days=1, seconds=1)

    venue.now = shut
    during_close = await driver.on_candle_close(_context(venue, book, shut, ledger=ledger))
    venue.now = session
    after_open = await driver.on_candle_close(_context(venue, book, session, ledger=ledger))

    assert during_close == ()
    assert [command.intent.order_type for command in after_open] == [OrderType.MARKET]
    assert after_open[0].intent.side is OrderSide.SELL


def _only_the_signal_exit(rest) -> bool:
    """What follows a stop on the exit candle: the one exit the signal asked for, nothing else.

    The close used to return on the stop alone, which hid this exit -- the
    very defect the tick-free run fixed -- so a stop test asserts the tail
    too, and a second stop or an order the other way would not slip past.
    """

    return (
        len(rest) == 1
        and isinstance(rest[0], SubmitOrder)
        and rest[0].intent.role is not ExecutionOrderRole.PROTECTIVE
        and rest[0].intent.logical_risk is StrategyRisk.DECREASE
    )


async def _tick_with_stop(*, placement: str, price: float):
    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = price
    book = _RestingBook()
    strategy_id = _PROTECTIVE_STRATEGY_ID
    ledger = await _holding(frame, strategy_id=strategy_id)
    driver = await _started(
        venue,
        frame,
        book,
        strategy_type=_StoppedStrategy,
        strategy_id=strategy_id,
        stop_loss_placement=placement,
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    return await driver.on_candle_close(_context(venue, book, now, ledger=ledger))


class _RestingBook(_AlwaysEmpty):
    """An order book that remembers what was submitted into it."""

    def __init__(self) -> None:
        self._orders: dict = {}
        self._states: dict = {}
        self._pending_fill_projections: set[str] = set()
        self._triggered: set[str] = set()

    def rest(self, commands) -> None:
        for command in commands:
            intent = getattr(command, "intent", None)
            if intent is not None:
                self._orders[intent.client_order_id] = intent
                self._states[intent.client_order_id] = (ExecutionStatus.PENDING, 0.0)

    def terminal(
        self,
        client_order_id: str,
        status: ExecutionStatus,
        *,
        cumulative_filled_quantity: float = 0.0,
    ) -> None:
        assert status.is_terminal
        self._states[client_order_id] = (status, cumulative_filled_quantity)

    def partial_fill(self, client_order_id: str, quantity: float) -> None:
        self._states[client_order_id] = (ExecutionStatus.PARTIALLY_FILLED, quantity)

    def retire(self, client_order_id: str) -> None:
        """Model the coordinator dropping a terminal order after its retention TTL."""

        assert self._states[client_order_id][0].is_terminal
        del self._states[client_order_id]
        del self._orders[client_order_id]

    def submitting(self, client_order_id: str) -> None:
        self._states[client_order_id] = (ExecutionStatus.SUBMITTING, 0.0)

    def cancel_pending(self, client_order_id: str) -> None:
        _, cumulative = self._states[client_order_id]
        self._states[client_order_id] = (ExecutionStatus.CANCEL_PENDING, cumulative)

    def partially_filled(self, client_order_id: str, quantity: float) -> None:
        self._states[client_order_id] = (ExecutionStatus.PARTIALLY_FILLED, quantity)

    def triggered(self, client_order_id: str) -> None:
        self._triggered.add(client_order_id)

    def pending_fill_projection(self, client_order_id: str) -> None:
        self._pending_fill_projections.add(client_order_id)

    def has_pending_fill_projection(self, client_order_id: str) -> bool:
        return client_order_id in self._pending_fill_projections

    def get(self, client_order_id: str):
        intent = self._orders.get(client_order_id)
        return None if intent is None else self._snapshot(intent)

    def all(self, symbol: str | None = None) -> tuple:
        return tuple(
            self._snapshot(intent)
            for intent in self._orders.values()
            if symbol is None or intent.symbol == symbol
        )

    def has_pending(self, symbol: str, **keywords: object) -> bool:
        # A book that remembers what it was given has to answer for it. The
        # base double answers "nothing is working" always, which would hide the
        # very guard a resting ladder runs into.
        return bool(self.pending(symbol, **keywords))

    def pending(self, symbol=None, *, strategy_id=None, include_protective=False):
        from ohlryn.live import ExecutionOrderRole

        return tuple(
            self._snapshot(intent)
            for intent in self._orders.values()
            if not self._states[intent.client_order_id][0].is_terminal
            and (symbol is None or intent.symbol == symbol)
            and (strategy_id is None or intent.strategy_id == strategy_id)
            and (include_protective or intent.role is not ExecutionOrderRole.PROTECTIVE)
        )

    def _snapshot(self, intent):
        status, cumulative = self._states[intent.client_order_id]
        return _Snapshot(
            intent,
            status=status,
            cumulative_filled_quantity=cumulative,
            conditional_triggered=intent.client_order_id in self._triggered,
        )


class _Snapshot:
    """Just enough of an order snapshot for the driver to read it back."""

    def __init__(
        self,
        intent,
        *,
        status: ExecutionStatus = ExecutionStatus.PENDING,
        cumulative_filled_quantity: float = 0.0,
        conditional_triggered: bool = False,
    ) -> None:
        self.client_order_id = intent.client_order_id
        self.role = intent.role
        self.symbol = intent.symbol
        self.order_type = intent.order_type
        self.side = intent.side
        self.price = intent.price
        self.amount = intent.amount
        self.sizing_leverage = intent.sizing_leverage
        self.reduce_only = intent.reduce_only
        self.rests = intent.rests
        self.strategy_id = intent.strategy_id
        self.logical_risk = intent.logical_risk
        self.tag = intent.tag
        self.status = status
        self.cumulative_filled_quantity = cumulative_filled_quantity
        self.conditional_triggered = conditional_triggered


class _TargetedStrategy(_StoppedStrategy):
    """Takes profit at a fixed level, whole or in part.

    Silent on entry and exit signals, so what a check sees is the target and
    not the crossover this fixture happens to inherit -- the signal stage runs
    before the target one and would answer first.
    """

    target = 120.0
    part: float | None = None

    async def calculate_entry_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["enter_long"] = 0
        return frame

    async def calculate_exit_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["exit_long"] = 0
        return frame

    async def custom_take_profit(self, current_time, trade, current_rate, side, context):
        from ohlryn.models.trade import TakeProfitRequest

        return TakeProfitRequest(price=self.target, percent=self.part)


class _QuietStoppedStrategy(_TargetedStrategy):
    async def custom_take_profit(self, current_time, trade, current_rate, side, context):
        return None


async def test_a_target_reached_takes_the_whole_position_at_market() -> None:
    submitted = await _tick_with_target(price=130.0)

    assert [command.intent.order_type for command in submitted] == [OrderType.MARKET]
    assert submitted[0].intent.logical_risk is StrategyRisk.DECREASE
    assert not submitted[0].intent.reduce_only
    assert submitted[0].intent.amount == pytest.approx(1.0)
    assert submitted[0].intent.reference_price == 130.0


async def test_a_partial_target_leaves_the_position_open_and_smaller() -> None:
    """분할 청산: a percent below one takes part, and the rest survives.

    The next tick sees the smaller position and asks about the level after this
    one -- where a backtest walks the whole ladder inside one candle, because
    its fill is instant and this one is an order that has not filled yet.
    """

    submitted = await _tick_with_target(price=130.0, part=0.4)

    assert submitted[0].intent.amount == pytest.approx(0.4)
    assert submitted[0].intent.logical_risk is StrategyRisk.DECREASE
    assert not submitted[0].intent.reduce_only


async def test_a_target_not_reached_asks_for_nothing() -> None:
    assert await _tick_with_target(price=110.0) == ()


class _LimitTarget(_TargetedStrategy):
    kind = OrderType.LIMIT

    async def custom_take_profit(self, current_time, trade, current_rate, side, context):
        return TakeProfitRequest(price=self.target, percent=0.5, order_type=self.kind)


async def test_a_full_limit_target_rests_for_the_whole_position():
    class Full(_TargetedStrategy):
        async def custom_take_profit(self, current_time, trade, current_rate, side, context):
            return TakeProfitRequest(price=self.target, order_type=OrderType.LIMIT)

    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 110.0
    book = _RestingBook()
    driver = await _started(venue, frame, book, strategy_type=Full, take_profit_placement="venue")
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    (target,) = await driver.on_candle_close(
        _context(venue, book, now, ledger=await _holding(frame))
    )

    assert target.intent.order_type is OrderType.LIMIT
    assert target.intent.price == 120.0
    assert target.intent.amount == pytest.approx(1.0)
    assert target.intent.rests and target.intent.reduce_only


async def test_a_limit_target_rests_once_and_switches_type_only_after_cancellation():
    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 110.0
    book = _RestingBook()
    ledger = await _holding(frame)
    driver = await _started(
        venue, frame, book, strategy_type=_LimitTarget, take_profit_placement="venue"
    )

    async def tick(step):
        now = venue.now = (
            frame.index[_EXIT_CANDLE].to_pydatetime() + STEP * step + timedelta(seconds=1)
        )
        return await driver.on_candle_close(_context(venue, book, now, ledger=ledger))

    (target,) = await tick(0)
    intent = target.intent
    assert (intent.order_type, intent.price, intent.amount) == (OrderType.LIMIT, 120.0, 0.5)
    assert intent.role is ExecutionOrderRole.PROTECTIVE
    assert intent.reduce_only and intent.rests and intent.timeout is None
    book.rest((target,))
    assert await tick(1) == ()
    driver._strategy.kind = OrderType.MARKET
    assert await tick(2) == (CancelOrder(intent.client_order_id),)
    book.cancel_pending(intent.client_order_id)
    assert await tick(2) == ()
    book.terminal(intent.client_order_id, ExecutionStatus.CANCELED)
    (replacement,) = await tick(3)
    assert replacement.intent.order_type is OrderType.TAKE_PROFIT_MARKET
    assert replacement.intent.client_order_id != intent.client_order_id


@pytest.mark.parametrize("replace_after_partial", [False, True])
async def test_a_fixed_limit_profit_keeps_its_unfilled_remainder_but_never_rearms_it(
    replace_after_partial,
):
    class Once(_TargetedStrategy):
        async def custom_take_profit(self, current_time, trade, current_rate, side, context):
            if context is StopLossTakeProfitContext.INITIAL_ENTRY:
                return TakeProfitRequest(120.0, amount=0.5, order_type=OrderType.LIMIT)
            return None

    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 110.0
    book = _RestingBook()
    ledger = await _holding(frame)
    driver = await _started(venue, frame, book, strategy_type=Once, take_profit_placement="venue")
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    (target,) = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    book.rest((target,))
    key = target.intent.client_order_id
    for index in (1, 2):
        now = venue.now = now + STEP
        if index == 1:
            book.partial_fill(key, 0.25)
        else:
            book.terminal(
                key,
                ExecutionStatus.FILLED,
                cumulative_filled_quantity=0.25 if replace_after_partial else 0.5,
            )
        await ledger.apply_fill(
            pair=PAIR,
            strategy_id=STRATEGY_ID,
            side=OrderSide.SELL,
            quantity=0.25,
            price=120.0,
            at=now,
            order_id=key,
            client_order_id=key,
            tag="vtp",
            order_type=OrderType.LIMIT,
        )
        assert await driver.on_candle_close(_context(venue, book, now, ledger=ledger)) == ()
        held = ledger.position(PAIR, STRATEGY_ID)
        assert held.take_profit == (120.0 if index == 1 else None)
        if index == 1 and replace_after_partial:
            book.terminal(key, ExecutionStatus.CANCELED, cumulative_filled_quantity=0.25)
            (replacement,) = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
            assert replacement.intent.order_type is OrderType.LIMIT
            assert replacement.intent.amount == pytest.approx(0.25)
            assert replacement.intent.client_order_id != key
            book.rest((replacement,))
            key = replacement.intent.client_order_id


async def test_a_local_limit_target_cannot_turn_into_a_market_exit():
    from ohlryn.backtest.spec import SpecValidationError

    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 130.0
    book = _RestingBook()
    driver = await _started(venue, frame, book, strategy_type=_LimitTarget)
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    with pytest.raises(SpecValidationError, match="LIMIT take profit"):
        await driver.on_candle_close(_context(venue, book, now, ledger=await _holding(frame)))


async def test_a_venue_target_rests_at_the_exchange() -> None:
    (resting,) = await _tick_with_target(price=110.0, placement="venue")

    assert resting.intent.order_type is OrderType.TAKE_PROFIT_MARKET
    assert resting.intent.price == 120.0
    assert resting.intent.role is ExecutionOrderRole.PROTECTIVE


@pytest.mark.parametrize(
    ("kind", "placement", "price"),
    [
        ("stop", "venue", 120.0),
        ("stop", "local", 80.0),
        ("target", "venue", 110.0),
        ("target", "local", 130.0),
    ],
)
async def test_retired_zero_fill_position_order_gets_a_fresh_id(
    kind: str, placement: str, price: float
) -> None:
    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = price
    book = _RestingBook()
    ledger = await _holding(frame, strategy_id=_PROTECTIVE_STRATEGY_ID)
    driver = await _started(
        venue,
        frame,
        book,
        strategy_type=_QuietStoppedStrategy if kind == "stop" else _TargetedStrategy,
        strategy_id=_PROTECTIVE_STRATEGY_ID,
        stop_loss_placement=placement if kind == "stop" else "local",
        take_profit_placement=placement if kind == "target" else "local",
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)

    (first,) = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    book.rest((first,))
    book.terminal(first.intent.client_order_id, ExecutionStatus.CANCELED)
    (rearmed,) = await driver.on_candle_close(
        _context(venue, book, now + timedelta(milliseconds=500), ledger=ledger)
    )
    assert rearmed.intent.client_order_id != first.intent.client_order_id
    book.rest((rearmed,))
    book.terminal(rearmed.intent.client_order_id, ExecutionStatus.CANCELED)
    book.retire(first.intent.client_order_id)
    book.retire(rearmed.intent.client_order_id)
    (replacement,) = await driver.on_candle_close(
        _context(venue, book, now + timedelta(seconds=1), ledger=ledger)
    )

    assert replacement.intent.client_order_id != first.intent.client_order_id
    assert replacement.intent.client_order_id != rearmed.intent.client_order_id
    assert re.fullmatch(r"[A-Za-z0-9_-]{1,36}", replacement.intent.client_order_id)


@pytest.mark.parametrize(
    ("kind", "placement", "price"),
    [
        ("stop", "venue", 120.0),
        ("stop", "local", 80.0),
        ("target", "venue", 110.0),
        ("target", "local", 130.0),
    ],
)
async def test_position_order_waits_for_submitting_and_unprojected_fill(
    kind: str, placement: str, price: float
) -> None:
    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = price
    book = _RestingBook()
    ledger = await _holding(frame, strategy_id=_PROTECTIVE_STRATEGY_ID)
    driver = await _started(
        venue,
        frame,
        book,
        strategy_type=_QuietStoppedStrategy if kind == "stop" else _TargetedStrategy,
        strategy_id=_PROTECTIVE_STRATEGY_ID,
        stop_loss_placement=placement if kind == "stop" else "local",
        take_profit_placement=placement if kind == "target" else "local",
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)

    (first,) = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    client_id = first.intent.client_order_id
    book.rest((first,))
    book.submitting(client_id)
    submitting = await driver.on_candle_close(
        _context(venue, book, now + timedelta(seconds=1), ledger=ledger)
    )
    book.terminal(client_id, ExecutionStatus.FILLED, cumulative_filled_quantity=0.4)
    book.pending_fill_projection(client_id)
    unprojected = await driver.on_candle_close(
        _context(venue, book, now + timedelta(seconds=2), ledger=ledger)
    )

    assert submitting == ()
    assert unprojected == ()


@pytest.mark.parametrize(
    ("kind", "placement", "price"),
    [
        ("stop", "venue", 120.0),
        ("stop", "local", 80.0),
        ("target", "venue", 110.0),
        ("target", "local", 130.0),
    ],
)
async def test_retained_zero_fill_position_order_does_not_block_a_new_level(
    kind: str, placement: str, price: float
) -> None:
    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = price
    book = _RestingBook()
    ledger = await _holding(frame, strategy_id=_PROTECTIVE_STRATEGY_ID)
    driver = await _started(
        venue,
        frame,
        book,
        strategy_type=_QuietStoppedStrategy if kind == "stop" else _TargetedStrategy,
        strategy_id=_PROTECTIVE_STRATEGY_ID,
        stop_loss_placement=placement if kind == "stop" else "local",
        take_profit_placement=placement if kind == "target" else "local",
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)

    (first,) = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    book.rest((first,))
    book.terminal(first.intent.client_order_id, ExecutionStatus.CANCELED)
    if kind == "stop":
        driver._strategy.stop_at = 95.0
    else:
        driver._strategy.target = 125.0

    (replacement,) = await driver.on_candle_close(
        _context(venue, book, now + timedelta(seconds=1), ledger=ledger)
    )

    assert replacement.intent.client_order_id != first.intent.client_order_id


@pytest.mark.parametrize(
    ("kind", "placement", "price", "registered"),
    [
        ("stop", "venue", 120.0, True),
        ("target", "local", 130.0, True),
        ("stop", "venue", 120.0, False),
        ("target", "local", 130.0, False),
    ],
)
async def test_restarted_position_reuses_only_a_registered_order(
    tmp_path, kind: str, placement: str, price: float, registered: bool
) -> None:
    from ohlryn.application.live.trade_store import SqliteTradeStore

    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = price
    book = _RestingBook()
    path = tmp_path / "trades.db"
    first_store = SqliteTradeStore(path)
    first_ledger = LivePositionLedger(first_store)
    await first_ledger.apply_fill(
        pair=PAIR,
        strategy_id=_PROTECTIVE_STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=1.0,
        price=100.0,
        at=frame.index[0].to_pydatetime(),
        order_id="seed",
        client_order_id="seed",
    )
    first_driver = await _started(
        venue,
        frame,
        book,
        strategy_type=_QuietStoppedStrategy if kind == "stop" else _TargetedStrategy,
        strategy_id=_PROTECTIVE_STRATEGY_ID,
        stop_loss_placement=placement if kind == "stop" else "local",
        take_profit_placement=placement if kind == "target" else "local",
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    (first,) = await first_driver.on_candle_close(
        _context(venue, book, now, ledger=first_ledger, store=first_store)
    )
    if registered:
        book.rest((first,))
        book.submitting(first.intent.client_order_id)
    first_store.close()

    reopened_store = SqliteTradeStore(path)
    restored_ledger = LivePositionLedger(reopened_store)
    await restored_ledger.restore()
    restarted_driver = await _started(
        venue,
        frame,
        book,
        strategy_type=_QuietStoppedStrategy if kind == "stop" else _TargetedStrategy,
        strategy_id=_PROTECTIVE_STRATEGY_ID,
        stop_loss_placement=placement if kind == "stop" else "local",
        take_profit_placement=placement if kind == "target" else "local",
    )
    restored = restored_ledger.position(PAIR, _PROTECTIVE_STRATEGY_ID)
    assert restored is not None
    decision = "vsl" if kind == "stop" else "tp"
    assert (
        restored.get_custom_data(f"live_position_order_id:{decision}")
        == first.intent.client_order_id
    )
    restarted = await restarted_driver.on_candle_close(
        _context(
            venue,
            book,
            now + timedelta(seconds=1),
            ledger=restored_ledger,
            store=reopened_store,
        )
    )

    if not registered:
        (fresh,) = restarted
        assert fresh.intent.client_order_id != first.intent.client_order_id
        reopened_store.close()
        return

    assert restarted == ()
    book.terminal(first.intent.client_order_id, ExecutionStatus.CANCELED)
    book.retire(first.intent.client_order_id)
    reopened_store.close()

    final_store = SqliteTradeStore(path)
    final_ledger = LivePositionLedger(final_store)
    await final_ledger.restore()
    final_driver = await _started(
        venue,
        frame,
        book,
        strategy_type=_QuietStoppedStrategy if kind == "stop" else _TargetedStrategy,
        strategy_id=_PROTECTIVE_STRATEGY_ID,
        stop_loss_placement=placement if kind == "stop" else "local",
        take_profit_placement=placement if kind == "target" else "local",
    )
    (fresh,) = await final_driver.on_candle_close(
        _context(
            venue,
            book,
            now + timedelta(seconds=2),
            ledger=final_ledger,
            store=final_store,
        )
    )
    assert fresh.intent.client_order_id != first.intent.client_order_id
    final_store.close()


@pytest.mark.parametrize(
    ("kind", "price", "decision", "level"),
    [("stop", 80.0, "sl", "90"), ("target", 130.0, "tp", "120")],
)
async def test_local_position_exit_recovers_a_legacy_pending_id(
    kind: str, price: float, decision: str, level: str
) -> None:
    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = price
    book = _RestingBook()
    ledger = await _holding(frame, strategy_id=_PROTECTIVE_STRATEGY_ID)
    position = ledger.position(PAIR, _PROTECTIVE_STRATEGY_ID)
    assert position is not None
    legacy_id = (
        f"{_PROTECTIVE_STRATEGY_ID}:EXAMPLE_USDT_USDT:"
        f"{decision}:{int(position.entry_date.timestamp())}:{level}"
    )
    book.rest(
        (
            SubmitOrder(
                OrderIntent(
                    client_order_id=legacy_id,
                    symbol=PAIR,
                    side=OrderSide.SELL,
                    order_type=OrderType.MARKET,
                    amount=1.0,
                    strategy_id=_PROTECTIVE_STRATEGY_ID,
                    logical_risk=StrategyRisk.DECREASE,
                )
            ),
        )
    )
    driver = await _started(
        venue,
        frame,
        book,
        strategy_type=_QuietStoppedStrategy if kind == "stop" else _TargetedStrategy,
        strategy_id=_PROTECTIVE_STRATEGY_ID,
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)

    recovered = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    book.terminal(legacy_id, ExecutionStatus.CANCELED)
    (rearmed,) = await driver.on_candle_close(
        _context(venue, book, now + timedelta(seconds=1), ledger=ledger)
    )

    assert recovered == ()
    assert rearmed.intent.client_order_id != legacy_id


async def test_a_stop_and_a_target_rest_side_by_side_without_withdrawing_each_other() -> None:
    """A position covered on both ends stays covered on both ends.

    Keeping one set of protective orders would make a moved stop withdraw the
    target that had not moved, and leave the position half covered.
    """

    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 110.0
    book = _RestingBook()
    ledger = await _holding(frame)
    driver = await _started(
        venue,
        frame,
        book,
        strategy_type=_TargetedStrategy,
        stop_loss_placement="venue",
        take_profit_placement="venue",
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)

    first = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    book.rest(first)
    second = await driver.on_candle_close(
        _context(venue, book, now + timedelta(seconds=1), ledger=ledger)
    )
    book.rest(second)
    # The moved stop is answered at the next close.
    driver._strategy.stop_at = 95.0
    now = venue.now = now + STEP
    moved = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    book.rest(moved)
    settled = await driver.on_candle_close(
        _context(venue, book, now + timedelta(seconds=1), ledger=ledger)
    )

    kinds = {intent.order_type for command in (*first, *second) for intent in [command.intent]}
    assert kinds == {OrderType.STOP_MARKET, OrderType.TAKE_PROFIT_MARKET}
    old_stop_id = next(
        command.intent.client_order_id
        for command in (*first, *second)
        if command.intent.order_type is OrderType.STOP_MARKET
    )
    # Only the stop was withdrawn, and only after its replacement was resting.
    assert [type(command).__name__ for command in settled] == ["CancelOrder"]
    assert settled[0].client_order_id == old_stop_id


async def _venue_target_on(held: float, part: float | None, *, minimum: float = 0.001):
    """A venue target on a small holding, under 0.001-step rules."""

    from decimal import Decimal

    from ohlryn.live.exchange.base import STEP_TOLERANCE, floor_to_step

    step = Decimal("0.001")
    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 110.0
    venue.round_amount = lambda _s, value: (
        f"{floor_to_step(value, step, tolerance=STEP_TOLERANCE):f}"
    )
    venue.round_amount_down = lambda _s, value: f"{floor_to_step(value, step):f}"
    venue.get_min_order_quantity = lambda _s: minimum
    venue.get_min_notional_value = lambda _s: None
    book = _RestingBook()
    ledger = LivePositionLedger(MemoryTradeStore())
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=held,
        price=100.0,
        at=frame.index[0].to_pydatetime(),
        order_id="seed",
        client_order_id="seed",
    )
    _TargetedStrategy.part = part
    driver = await _started(
        venue,
        frame,
        book,
        strategy_type=_TargetedStrategy,
        stop_loss_placement="local",
        take_profit_placement="venue",
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    return driver, venue, book, ledger, now


async def test_a_partial_venue_target_takes_a_remainder_the_venue_could_not_close() -> None:
    """Half of 0.002 leaves 0.001, under a 0.002 minimum: the target takes all."""

    driver, venue, book, ledger, now = await _venue_target_on(0.002, 0.5, minimum=0.002)
    try:
        (target,) = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    finally:
        _TargetedStrategy.part = None

    assert target.intent.order_type is OrderType.TAKE_PROFIT_MARKET
    assert target.intent.amount == 0.002


async def test_a_partial_venue_target_is_ordered_and_announced_as_the_venue_receives_it() -> None:
    """Half of 0.013 is 0.0065, which a 0.001 step sends as 0.006.

    The order, the notice's marker and anything reserved against the order
    all have to say 0.006, or the notice waits forever on a quantity no order
    carries and a close sent beside the target reserves half a lot too much.
    """

    driver, venue, book, ledger, now = await _venue_target_on(0.013, 0.5)
    try:
        (target,) = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    finally:
        _TargetedStrategy.part = None

    assert target.intent.amount == 0.006
    position = ledger.position(PAIR, STRATEGY_ID)
    assert position.get_custom_data("live_notification_take_profit")["venue_amount"] == 0.006


async def test_a_venue_target_below_the_minimum_is_reported_once_and_never_sent(caplog) -> None:
    """Sent, it is refused and asked for again under a new id on every tick."""

    driver, venue, book, ledger, now = await _venue_target_on(0.0005, None)
    with caplog.at_level("ERROR"):
        for second in range(3):
            assert (
                await driver.on_candle_close(
                    _context(venue, book, now + timedelta(seconds=second), ledger=ledger)
                )
                == ()
            )

    assert len([r for r in caplog.records if "venue vtp unprotected" in r.message]) == 1
    position = ledger.position(PAIR, STRATEGY_ID)
    assert position.get_custom_data("live_venue_protection_shortfall:vtp") is not None


async def test_a_withdrawn_venue_target_forgets_that_it_was_too_small() -> None:
    """With no target wanted, a record that one was too small reports nothing real."""

    driver, venue, book, ledger, now = await _venue_target_on(0.0005, None)
    try:
        assert await driver.on_candle_close(_context(venue, book, now, ledger=ledger)) == ()
        key = "live_venue_protection_shortfall:vtp"
        assert ledger.position(PAIR, STRATEGY_ID).get_custom_data(key) is not None

        _TargetedStrategy.target = 0.0
        now = venue.now = now + STEP
        await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    finally:
        _TargetedStrategy.part = None
        _TargetedStrategy.target = 120.0

    assert ledger.position(PAIR, STRATEGY_ID).get_custom_data(key) is None


async def _tick_with_target(*, price: float, part: float | None = None, placement: str = "local"):
    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = price
    book = _RestingBook()
    ledger = await _holding(frame)
    _TargetedStrategy.part = part
    driver = await _started(
        venue,
        frame,
        book,
        strategy_type=_TargetedStrategy,
        stop_loss_placement="local",
        take_profit_placement=placement,
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    return await driver.on_candle_close(_context(venue, book, now, ledger=ledger))


class _ScalingStrategy(_TargetedStrategy):
    """Adds to its position once, then stops asking."""

    position_adjustment_enable = True
    max_position_adjustments: int | None = None
    target = 10_000.0
    add_stake: float | None = 100.0

    async def custom_stop_loss(self, current_time, trade, current_rate, side, context):
        return None

    async def adjust_trade_position(
        self,
        current_time,
        trade,
        current_rate,
        current_profit,
        min_stake=None,
        max_stake=None,
        **kwargs,
    ):
        return self.add_stake


class _RetryingReductionStrategy(_ScalingStrategy):
    """Retries a trim so its quantity can be checked again at submission."""

    async def get_adjust_order(self, current_time, trade, price, side, retry_count, tag):
        return OrderSpec(
            order_type=OrderType.LIMIT,
            price=price,
            time_in_force_seconds=10,
            max_retries=1,
        )


class _EquityReadingStrategy(_ScalingStrategy):
    """Records the equity the executor offers while deciding on an adjustment."""

    seen_equity: list[float] = []

    async def adjust_trade_position(
        self,
        current_time,
        trade,
        current_rate,
        current_profit,
        min_stake=None,
        max_stake=None,
        **kwargs,
    ):
        type(self).seen_equity.append(self.executor.get_equity())
        return self.add_stake


async def test_get_equity_reflects_unrealized_profit_marked_this_tick() -> None:
    """The mark-to-market total a resize decision would need, not the realized one.

    get_capital -- unchanged here -- would answer with only what has settled.
    A position entered at 100 and marked at 130 this tick carries 30 of
    unrealized profit that belongs in equity but not in realized capital.
    """

    _EquityReadingStrategy.seen_equity = []
    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 130.0
    book = _AlwaysEmpty()
    ledger = await _holding(frame)
    _EquityReadingStrategy.add_stake = 100.0
    _EquityReadingStrategy.max_position_adjustments = None
    driver = await _started(venue, frame, book, strategy_type=_EquityReadingStrategy)
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)

    await driver.on_candle_close(_context(venue, book, now, ledger=ledger))

    assert _EquityReadingStrategy.seen_equity == [
        pytest.approx(driver._executor.get_capital() + 30.0)
    ]


async def test_a_strategy_may_scale_into_the_position_it_holds() -> None:
    """분할 진입: the add is an order on the same side, not reduce-only."""

    (added,) = await _tick_scaling(add_stake=100.0)

    assert added.intent.side is OrderSide.BUY
    assert not added.intent.reduce_only
    assert added.intent.amount == pytest.approx(1.0)


async def test_a_negative_adjustment_trims_the_position() -> None:
    """A strategy trim is logical decrease, not an account reduce-only order."""

    (trimmed,) = await _tick_scaling(add_stake=-40.0)

    assert trimmed.intent.side is OrderSide.SELL
    assert trimmed.intent.logical_risk is StrategyRisk.DECREASE
    assert not trimmed.intent.reduce_only
    assert trimmed.intent.amount == pytest.approx(0.4)


@pytest.mark.parametrize(
    ("entry_side", "close_side"),
    [
        (OrderSide.BUY, OrderSide.SELL),
        (OrderSide.SELL, OrderSide.BUY),
    ],
)
async def test_an_oversized_negative_adjustment_promotes_to_a_full_close(
    entry_side: OrderSide,
    close_side: OrderSide,
) -> None:
    """A trim cannot sell more than the strategy currently owns."""

    (closed,) = await _tick_scaling(add_stake=-1_000.0, entry_side=entry_side)

    assert closed.intent.side is close_side
    assert closed.intent.logical_risk is StrategyRisk.DECREASE
    assert not closed.intent.reduce_only
    assert closed.intent.amount == pytest.approx(1.0)


async def test_a_retried_decrease_is_recapped_to_the_latest_owned_amount() -> None:
    """Another managed reduce can shrink ownership between venue attempts."""

    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _RestingBook()
    ledger = await _holding(frame)
    _RetryingReductionStrategy.add_stake = -80.0
    driver = await _started(venue, frame, book, strategy_type=_RetryingReductionStrategy)
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)

    (first,) = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    book.rest((first,))
    book.terminal(first.intent.client_order_id, ExecutionStatus.CANCELED)
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=STRATEGY_ID,
        side=OrderSide.SELL,
        quantity=0.4,
        price=100.0,
        at=now,
        order_id="other-managed-reduce",
        client_order_id="other-managed-reduce",
    )

    (retry,) = await driver.on_candle_close(
        _context(venue, book, now + timedelta(seconds=1), ledger=ledger)
    )

    assert first.intent.amount == pytest.approx(0.8)
    assert retry.intent.logical_risk is StrategyRisk.DECREASE
    assert not retry.intent.reduce_only
    assert retry.intent.amount == pytest.approx(0.6)


async def test_a_strategy_that_did_not_ask_to_scale_is_not_scaled() -> None:
    assert await _tick_scaling(add_stake=None) == ()


async def test_the_adjustment_cap_counts_what_the_position_has_been_through() -> None:
    """The same arithmetic the loop counts: entries plus exits, less the open."""

    assert await _tick_scaling(add_stake=100.0, cap=0) == ()
    assert len(await _tick_scaling(add_stake=100.0, cap=1)) == 1


async def test_an_addition_past_available_capital_is_skipped() -> None:
    """An increase is margin-checked the way the backtest executor already is.

    A strategy's own answer was previously the only limit an addition ever
    met here; live had no equivalent of the backtest's own refusal to let an
    increase exceed what the account has free.
    """

    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _AlwaysEmpty()
    ledger = await _holding(frame)
    _ScalingStrategy.add_stake = 100.0
    _ScalingStrategy.max_position_adjustments = None
    driver = await _started(venue, frame, book, strategy_type=_ScalingStrategy)
    # The held position already commits 100; capital of 150 leaves only 50
    # free, less than the 100 this addition asks for.
    _size_against(driver, 150.0)
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)

    assert await driver.on_candle_close(_context(venue, book, now, ledger=ledger)) == ()


async def test_an_addition_below_the_venues_minimum_order_is_skipped() -> None:
    """A resize plan is not yet a legal order; the venue has the last word."""

    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    venue.min_order_quantity_override = 10.0
    book = _AlwaysEmpty()
    ledger = await _holding(frame)
    # 1.0 stake at price 100 sizes to 0.01 units, well under the venue's
    # declared 10-unit minimum order quantity.
    _ScalingStrategy.add_stake = 1.0
    _ScalingStrategy.max_position_adjustments = None
    driver = await _started(venue, frame, book, strategy_type=_ScalingStrategy)
    _size_against(driver, 10_000.0)
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)

    assert await driver.on_candle_close(_context(venue, book, now, ledger=ledger)) == ()


@pytest.mark.parametrize("stake", [16.0, -16.0])
@pytest.mark.parametrize("minimum", ["quantity", "notional"])
async def test_an_adjustment_that_floors_below_the_minimum_is_skipped(stake, minimum) -> None:
    from _live_fixtures import client_with, exchange_info, with_instruments

    quantizer, _ = client_with()
    with_instruments(quantizer, exchange_info(symbol="EXAMPLEUSDT", step_size="0.1"))
    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    venue.round_amount = quantizer.round_amount
    if minimum == "quantity":
        venue.min_order_quantity_override = 0.15
    else:
        venue.min_notional_value_override = 15.0
    book = _AlwaysEmpty()
    ledger = await _holding(frame)
    _ScalingStrategy.add_stake = stake
    _ScalingStrategy.max_position_adjustments = None
    driver = await _started(venue, frame, book, strategy_type=_ScalingStrategy)
    _size_against(driver, 10_000.0)
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)

    # Raw 0.16 passes the minimum; its tradable floor 0.1 does not.
    assert await driver.on_candle_close(_context(venue, book, now, ledger=ledger)) == ()


async def test_a_round_trip_that_ended_is_announced_before_the_next_is_decided() -> None:
    """`after_close_position` is what a strategy hears when a trade finished.

    The ledger is shared by every strategy in a run, so a close is handed to
    the one whose position it was and taken off the queue -- announced once.
    """

    from ohlryn.application.live.position_ledger import LivePositionLedger

    frame = candles()
    venue = ReplayVenue(frame)
    ledger = await _holding(frame)
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=STRATEGY_ID,
        side=OrderSide.SELL,
        quantity=1.0,
        price=120.0,
        at=frame.index[1].to_pydatetime(),
        order_id="close",
        client_order_id="close",
    )
    _RecordingStrategy.closed = []
    driver = await _started(venue, frame, _AlwaysEmpty(), strategy_type=_RecordingStrategy)
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)

    await driver.on_candle_close(_context(venue, _AlwaysEmpty(), now, ledger=ledger))
    await driver.on_candle_close(
        _context(venue, _AlwaysEmpty(), now + timedelta(seconds=1), ledger=ledger)
    )

    assert isinstance(ledger, LivePositionLedger)
    assert [trade.pnl for trade in _RecordingStrategy.closed] == [pytest.approx(20.0)]


class _RecordingStrategy(_TargetedStrategy):
    """Remembers the round trips it was told about."""

    closed: list = []

    async def after_close_position(self, current_time, pair, trade):
        type(self).closed = [*type(self).closed, trade]


async def _tick_scaling(
    *,
    add_stake: float | None,
    cap: int | None = None,
    entry_side: OrderSide = OrderSide.BUY,
):
    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _AlwaysEmpty()
    ledger = await _holding(frame, entry_side=entry_side)
    _ScalingStrategy.add_stake = add_stake
    _ScalingStrategy.max_position_adjustments = cap
    driver = await _started(venue, frame, book, strategy_type=_ScalingStrategy)
    # The venue this fixture starts from reports no balance, so capital binds
    # to zero; an addition is margin-checked now, and a scaling test is not
    # about that limit, so it is given room to add freely.
    _size_against(driver, 10_000.0)
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    return await driver.on_candle_close(_context(venue, book, now, ledger=ledger))


class _QuoteRecoveryStrategy(CrossoverStrategy):
    """Wants in only above a level, which is what an entry target says."""

    trigger = 200.0

    async def calculate_entry_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["enter_long"] = 1
        return frame

    async def calculate_exit_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["exit_long"] = 0
        return frame

    async def long_entry_target(self, context, tag):
        return self.trigger


async def test_an_entry_target_the_market_has_not_reached_rests_at_it() -> None:
    """A long wants in when the price rises to the level, so the order waits there."""

    (resting,) = await _tick_breakout(price=100.0, trigger=200.0)

    assert resting.intent.order_type is OrderType.STOP_MARKET
    assert resting.intent.price == 200.0
    assert resting.intent.side is OrderSide.BUY
    assert not resting.intent.reduce_only
    # Measured against its own trigger, so it carries no decision price.
    assert resting.intent.reference_price is None


async def test_an_entry_target_the_market_is_already_past_enters_now() -> None:
    """A backtest calls that a gap through and fills at the open; here, at market."""

    (immediate,) = await _tick_breakout(price=250.0, trigger=200.0)

    assert immediate.intent.order_type is OrderType.MARKET
    assert immediate.intent.price is None
    assert immediate.intent.reference_price == 250.0


async def test_a_declined_entry_target_does_not_enter() -> None:
    """`None` is the callback saying it does not want this one."""

    assert await _tick_breakout(price=100.0, trigger=None) == ()


async def test_a_resting_entry_is_given_the_candle_that_asked_for_it() -> None:
    """A target belongs to one candle, and a candle ends.

    The coordinator withdraws an order that outlives its patience, so handing
    it the timeframe makes it withdraw an untriggered target exactly when the
    candle that asked for it is over -- which is all a backtest gives it.
    """

    (resting,) = await _tick_breakout(price=100.0, trigger=200.0)

    assert resting.intent.timeout == timedelta(hours=1)


async def _tick_breakout(*, price: float, trigger: float | None):
    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = price
    book = _AlwaysEmpty()
    ledger = LivePositionLedger(MemoryTradeStore())
    _QuoteRecoveryStrategy.trigger = trigger
    driver = await _started(venue, frame, book, strategy_type=_QuoteRecoveryStrategy)
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    return await driver.on_candle_close(_context(venue, book, now, ledger=ledger))


class _LadderStrategy(_TargetedStrategy):
    """Rests a two-level ladder and does not signal otherwise."""

    levels: list = []

    async def grid_entries(self, current_time, pair):
        return list(type(self).levels)


def _level(level: int, price: float, stake: float = 100.0):
    from ohlryn.models.trade import GridEntry

    return GridEntry(level=level, price=price, position_side=PositionSide.LONG, stake_amount=stake)


async def test_a_ladder_becomes_resting_limit_orders_at_its_levels() -> None:
    """A venue fills a level by itself, given an order sitting there."""

    submitted, _book = await _tick_ladder([_level(1, 90.0), _level(2, 80.0)])

    assert [command.intent.order_type for command in submitted] == [
        OrderType.LIMIT,
        OrderType.LIMIT,
    ]
    assert sorted(command.intent.price for command in submitted) == [80.0, 90.0]
    assert all(command.intent.rests for command in submitted)
    assert all(not command.intent.reduce_only for command in submitted)
    assert all(len(command.intent.client_order_id) <= 36 for command in submitted)
    assert len({command.intent.client_order_id for command in submitted}) == 2


async def test_a_durable_grid_level_links_its_planned_quantity_to_its_attempt() -> None:
    store = MemoryTradeStore()
    submitted, _ = await _tick_ladder([_level(1, 90.0)], store=store)

    state = await store.get_kv(f"grid_ladder:{submitted[0].intent.strategy_id}:{PAIR}")
    (level,) = state["levels"]
    assert level["tag"] == submitted[0].intent.tag
    assert level["planned_quantity"] == pytest.approx(submitted[0].intent.amount)
    assert level["sizing_leverage"] == submitted[0].intent.sizing_leverage
    assert level["attempt_client_ids"] == [submitted[0].intent.client_order_id]


async def test_a_level_already_resting_is_not_placed_again() -> None:
    """A resting level is reused when a driver starts again."""

    ladder = [_level(1, 90.0), _level(2, 80.0)]
    first, book = await _tick_ladder(ladder)
    book.rest(first)
    again = await _tick_ladder(ladder, book=book)

    assert again[0] == ()


@pytest.mark.parametrize("fill_quantity", [1.0, 0.4])
async def test_a_restart_after_the_first_grid_fill_keeps_the_original_ladder(
    fill_quantity: float,
) -> None:
    """A fill while stopped binds the position to the ladder that placed it."""

    strategy_id = "grid-strategy-with-a-long-readable-identity"
    store = MemoryTradeStore()
    original = [_level(1, 90.0), _level(2, 80.0)]
    submitted, book = await _tick_ladder(original, strategy_id=strategy_id, store=store)
    book.rest(submitted)
    first = next(command.intent for command in submitted if command.intent.price == 90.0)

    # The venue fills this order while the process is absent. Recovery has
    # projected the fill before the strategy gets its first decision.
    ledger = LivePositionLedger(store)
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=strategy_id,
        side=OrderSide.BUY,
        quantity=fill_quantity,
        price=90.0,
        at=EPOCH,
        order_id="offline-grid-fill",
        client_order_id=first.client_order_id,
        tag=first.tag,
    )
    if fill_quantity == 1.0:
        book.terminal(first.client_order_id, ExecutionStatus.FILLED, cumulative_filled_quantity=1.0)
    else:
        book.partial_fill(first.client_order_id, fill_quantity)

    # The reference candle changed during the outage. Neither the filled level
    # nor the still resting level belongs to the new reference candle.
    moved = [_level(1, 85.0), _level(2, 75.0)]
    restarted, _ = await _tick_ladder(moved, book=book, strategy_id=strategy_id, store=store)

    assert restarted == ()


async def test_a_held_grid_restart_matches_the_continuous_driver_after_prices_move() -> None:
    strategy_id = "grid-strategy-with-a-long-readable-identity"
    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _RestingBook()
    store = MemoryTradeStore()
    _LadderStrategy.levels = [_level(1, 90.0), _level(2, 80.0)]
    continuous = await _started(
        venue, frame, book, strategy_type=_LadderStrategy, strategy_id=strategy_id, store=store
    )
    first_at = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    first = await continuous.on_candle_close(_context(venue, book, first_at, store=store))
    book.rest(first)
    filled = next(command.intent for command in first if command.intent.price == 90.0)
    ledger = LivePositionLedger(store)
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=strategy_id,
        side=OrderSide.BUY,
        quantity=1.0,
        price=90.0,
        at=first_at,
        order_id="held-grid-fill",
        client_order_id=filled.client_order_id,
        tag=filled.tag,
    )
    book.terminal(filled.client_order_id, ExecutionStatus.FILLED, cumulative_filled_quantity=1.0)

    _LadderStrategy.levels = [_level(1, 85.0), _level(2, 75.0)]
    next_at = frame.index[_EXIT_CANDLE + 1].to_pydatetime() + timedelta(seconds=1)
    venue.now = next_at
    uninterrupted = await continuous.on_candle_close(
        _context(venue, book, next_at, ledger=ledger, store=store)
    )
    restarted, _ = await _tick_ladder(
        _LadderStrategy.levels, book=book, strategy_id=strategy_id, store=store
    )

    assert uninterrupted == ()
    assert restarted == uninterrupted


@pytest.mark.parametrize("fill_quantity", [1.0, 0.4])
async def test_a_legacy_held_grid_is_migrated_from_its_orders_before_deciding(
    fill_quantity: float,
) -> None:
    strategy_id = "grid-strategy-with-a-long-readable-identity"
    store = MemoryTradeStore()
    original = [_level(1, 90.0), _level(2, 80.0)]
    submitted, book = await _tick_ladder(original, strategy_id=strategy_id, store=store)
    book.rest(submitted)
    store.values.clear()  # A runtime created before ladder records existed.
    first = next(command.intent for command in submitted if command.intent.price == 90.0)
    ledger = LivePositionLedger(store)
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=strategy_id,
        side=OrderSide.BUY,
        quantity=fill_quantity,
        price=90.0,
        at=EPOCH,
        order_id="legacy-grid-fill",
        client_order_id=first.client_order_id,
        tag=first.tag,
    )
    if fill_quantity == 1.0:
        book.terminal(first.client_order_id, ExecutionStatus.FILLED, cumulative_filled_quantity=1.0)
    else:
        book.partial_fill(first.client_order_id, fill_quantity)

    commands, _ = await _tick_ladder(
        [_level(1, 85.0), _level(2, 75.0)],
        book=book,
        strategy_id=strategy_id,
        store=store,
    )

    assert commands == ()
    record = await store.get_kv(f"grid_ladder:{strategy_id}:{PAIR}")
    assert record is not None
    assert [level["price"] for level in record["levels"]] == [90.0, 80.0]
    first_level = next(level for level in record["levels"] if level["price"] == 90.0)
    assert first_level["planned_quantity"] == pytest.approx(first.amount)
    assert first_level["attempt_client_ids"] == [first.client_order_id]


async def _legacy_grid_filled_at(
    fill_price: float,
    *,
    current: list | None = None,
    original: list | None = None,
    lost_level: int | None = None,
) -> tuple[tuple, dict | None, str]:
    """Migrate a pre-ladder-record grid whose first level filled at ``fill_price``.

    ``current`` is the ladder the strategy asks for after the restart;
    ``lost_level`` names a resting level whose order left no evidence at all.
    """

    strategy_id = "grid"
    store = MemoryTradeStore()
    original = original or [_level(1, 90.0), _level(2, 80.0)]
    submitted, book = await _tick_ladder(original, strategy_id=strategy_id, store=store)
    book.rest(submitted)
    store.values.clear()  # A runtime created before ladder records existed.
    first = next(command.intent for command in submitted if command.intent.price == 90.0)
    await LivePositionLedger(store).apply_fill(
        pair=PAIR,
        strategy_id=strategy_id,
        side=OrderSide.BUY,
        quantity=1.0,
        price=fill_price,
        at=EPOCH,
        order_id="legacy-grid-fill",
        client_order_id=first.client_order_id,
        tag=first.tag,
    )
    book.terminal(first.client_order_id, ExecutionStatus.FILLED, cumulative_filled_quantity=1.0)
    # After a restart the filled order is gone from the book: only the ledger's
    # fill, at the price it actually filled at, still says which level it was.
    book.retire(first.client_order_id)
    if lost_level is not None:
        lost = next(
            command.intent
            for command in submitted
            if command.intent.tag and command.intent.tag.startswith(f"{lost_level}:")
        )
        book.terminal(lost.client_order_id, ExecutionStatus.CANCELED)
        book.retire(lost.client_order_id)

    commands, _ = await _tick_ladder(
        current or [_level(1, 85.0), _level(2, 75.0)],
        book=book,
        strategy_id=strategy_id,
        store=store,
    )
    return commands, await store.get_kv(f"grid_ladder:{strategy_id}:{PAIR}"), first.tag


async def test_a_legacy_held_grid_migrates_a_fill_the_venue_rounded_to_its_tick() -> None:
    """Found cutting a real bot over: a level priced 0.246075 filled at 0.2461.

    A resting order keeps the price it was asked for, but the ledger records the
    price it filled at, rounded to the venue's tick. Requiring the two to be
    equal dropped every such fill, the ladder came up short, and the strategy
    blocked all new grid exposure for that symbol on every restart.
    """

    commands, record, tag = await _legacy_grid_filled_at(90.03)

    assert commands == ()
    assert record is not None
    assert [level["price"] for level in record["levels"]] == [90.0, 80.0]
    assert tag.endswith(":90")


async def test_a_legacy_held_grid_migrates_when_the_current_ladder_drops_levels_above_price() -> (
    None
):
    """Found cutting a real bot over: the strategy drops levels above the current
    close, so the ladder it asks for after a restart can be shorter than the one
    the held position was placed on. Comparing the two counts refused a complete
    original ladder; the held position is bound to that original ladder."""

    commands, record, _tag = await _legacy_grid_filled_at(90.0, current=[_level(2, 75.0)])

    assert commands == ()
    assert record is not None
    assert [level["price"] for level in record["levels"]] == [90.0, 80.0]


async def test_a_legacy_grid_with_a_level_missing_from_every_record_still_blocks(
    caplog: pytest.LogCaptureFixture,
) -> None:
    commands, record, _tag = await _legacy_grid_filled_at(
        90.0,
        original=[_level(1, 90.0), _level(2, 80.0), _level(3, 70.0)],
        # Shorter than what was recovered, so only the gap can refuse it.
        current=[_level(3, 65.0)],
        lost_level=2,
    )

    assert commands == ()
    assert record is None
    assert "cannot reconstruct the complete original grid ladder" in caplog.text


async def test_a_legacy_fill_far_from_its_tagged_level_still_blocks_the_migration(
    caplog: pytest.LogCaptureFixture,
) -> None:
    commands, record, _tag = await _legacy_grid_filled_at(92.0)

    assert commands == ()
    assert record is None
    assert "cannot reconstruct the complete original grid ladder" in caplog.text


async def test_a_legacy_flat_waiting_grid_is_migrated_without_order_changes() -> None:
    store = MemoryTradeStore()
    original = [_level(1, 90.0), _level(2, 80.0)]
    submitted, book = await _tick_ladder(original, store=store)
    book.rest(submitted)
    store.values.clear()

    commands, _ = await _tick_ladder(original, book=book, store=store)

    assert commands == ()
    state = await store.get_kv(f"grid_ladder:{submitted[0].intent.strategy_id}:{PAIR}")
    assert [level["price"] for level in state["levels"]] == [90.0, 80.0]
    assert set(state["attempt_ids"]) == {command.intent.client_order_id for command in submitted}


async def test_a_saved_grid_attempt_missing_from_checkpoint_cannot_be_sent_again() -> None:
    store = MemoryTradeStore()
    first, _ = await _tick_ladder([_level(1, 90.0)], store=store)
    state = await store.get_kv(f"grid_ladder:{first[0].intent.strategy_id}:{PAIR}")

    # The strategy's plan reached SQLite, but the process stopped before the
    # coordinator checkpointed its intent or the venue answered.
    restarted, _ = await _tick_ladder([_level(1, 90.0)], store=store)

    assert len(first) == 1
    assert isinstance(first[0], SubmitOrder)
    assert (
        state["prepared_attempts"][first[0].intent.client_order_id]["amount"]
        == first[0].intent.amount
    )
    assert restarted == ()


async def test_a_confirmed_cancel_can_be_rearmed_after_checkpoint_retirement() -> None:
    store = MemoryTradeStore()
    level = _level(1, 90.0)
    first, book = await _tick_ladder([level], store=store)
    book.rest(first)
    original_id = first[0].intent.client_order_id
    book.terminal(original_id, ExecutionStatus.CANCELED)
    state_key = f"grid_ladder:{first[0].intent.strategy_id}:{PAIR}"
    state = await store.get_kv(state_key)
    state["confirmed_terminal_ids"] = [original_id]
    await store.set_kv(state_key, state)
    book.retire(original_id)

    rearmed, _ = await _tick_ladder([_level(1, 90.0)], book=book, store=store)

    assert len(rearmed) == 1
    assert isinstance(rearmed[0], SubmitOrder)
    assert rearmed[0].intent.client_order_id != original_id
    saved = await store.get_kv(state_key)
    assert saved["levels"][0]["attempt_client_ids"] == [
        original_id,
        rearmed[0].intent.client_order_id,
    ]
    assert saved["levels"][0]["planned_quantity"] == pytest.approx(first[0].intent.amount)


async def test_a_grid_order_with_conflicting_price_and_tag_is_left_untouched(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = MemoryTradeStore()
    first, book = await _tick_ladder([_level(1, 90.0)], store=store)
    book.rest((SubmitOrder(replace(first[0].intent, price=80.0)),))

    commands, _ = await _tick_ladder([_level(1, 85.0)], book=book, store=store)

    assert commands == ()
    assert "price, side, or tag disagrees" in caplog.text


async def test_a_closed_grid_trade_with_old_entry_resting_cancels_before_new_cycle() -> None:
    store = MemoryTradeStore()
    levels = [_level(1, 90.0), _level(2, 80.0)]
    first, book = await _tick_ladder(levels, store=store)
    book.rest(first)
    filled = next(command.intent for command in first if command.intent.price == 90.0)
    old_resting = next(command.intent for command in first if command.intent.price == 80.0)
    book.terminal(
        filled.client_order_id,
        ExecutionStatus.FILLED,
        cumulative_filled_quantity=1.0,
    )
    ledger = LivePositionLedger(store)
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=filled.strategy_id,
        side=OrderSide.BUY,
        quantity=1.0,
        price=90.0,
        at=EPOCH,
        order_id="old-entry",
        client_order_id=filled.client_order_id,
        tag=filled.tag,
    )
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=filled.strategy_id,
        side=OrderSide.SELL,
        quantity=1.0,
        price=100.0,
        at=EPOCH + STEP,
        order_id="old-exit",
        client_order_id="old-exit-client",
    )
    record = await store.get_kv(f"grid_ladder:{filled.strategy_id}:{PAIR}")
    assert set(record["attempt_ids"]) == {filled.client_order_id, old_resting.client_order_id}
    assert record["last_closed_trade_cycle"] is None
    closed = await store.get_trades(pair=PAIR, is_open=False, strategy_id=filled.strategy_id)
    assert closed

    retiring, _ = await _tick_ladder(levels, book=book, store=store)
    assert retiring == (CancelOrder(old_resting.client_order_id),)
    book.cancel_pending(old_resting.client_order_id)
    waiting, _ = await _tick_ladder(levels, book=book, store=store)
    assert waiting == ()
    book.terminal(old_resting.client_order_id, ExecutionStatus.CANCELED)
    new_cycle, _ = await _tick_ladder(levels, book=book, store=store)
    assert [type(command) for command in new_cycle] == [SubmitOrder, SubmitOrder]


async def test_grid_ladder_changes_only_after_the_next_primary_candle_closes() -> None:
    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _RestingBook()
    _LadderStrategy.levels = [_level(1, 90.0)]
    driver = await _started(venue, frame, book, strategy_type=_LadderStrategy)

    first_at = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    venue.now = first_at
    first = await driver.on_candle_close(_context(venue, book, first_at))
    assert [type(command) for command in first] == [SubmitOrder]
    book.rest(first)

    _LadderStrategy.levels = []
    same_candle = first_at + timedelta(seconds=5)
    venue.now = same_candle
    assert await driver.on_candle_close(_context(venue, book, same_candle)) == ()

    next_candle = frame.index[_EXIT_CANDLE + 1].to_pydatetime() + timedelta(seconds=1)
    venue.now = next_candle
    changed = await driver.on_candle_close(_context(venue, book, next_candle))
    assert changed == (CancelOrder(first[0].intent.client_order_id),)


async def test_grid_waits_for_next_candle_before_replacing_a_retired_order() -> None:
    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _RestingBook()
    _LadderStrategy.levels = [_level(1, 90.0)]
    driver = await _started(venue, frame, book, strategy_type=_LadderStrategy)

    first_at = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    venue.now = first_at
    first = await driver.on_candle_close(_context(venue, book, first_at))
    book.rest(first)
    book.terminal(first[0].intent.client_order_id, ExecutionStatus.CANCELED)
    book.retire(first[0].intent.client_order_id)

    same_candle = first_at + timedelta(seconds=5)
    venue.now = same_candle
    assert await driver.on_candle_close(_context(venue, book, same_candle)) == ()

    next_candle = frame.index[_EXIT_CANDLE + 1].to_pydatetime() + timedelta(seconds=1)
    venue.now = next_candle
    replaced = await driver.on_candle_close(_context(venue, book, next_candle))
    assert [type(command) for command in replaced] == [SubmitOrder]
    assert replaced[0].intent.client_order_id != first[0].intent.client_order_id


async def test_grid_retries_a_failed_decision_within_the_same_candle() -> None:
    class _FailOnceLadder(_LadderStrategy):
        calls = 0

        async def grid_entries(self, current_time, pair):
            type(self).calls += 1
            if type(self).calls == 1:
                raise TimeoutError("temporary strategy failure")
            return [_level(1, 90.0)]

    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _RestingBook()
    driver = await _started(venue, frame, book, strategy_type=_FailOnceLadder)
    first_at = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    venue.now = first_at
    assert await driver.on_candle_close(_context(venue, book, first_at)) == ()

    retry_at = first_at + timedelta(seconds=5)
    venue.now = retry_at
    retried = await driver.on_candle_close(_context(venue, book, retry_at))
    assert [type(command) for command in retried] == [SubmitOrder]
    assert _FailOnceLadder.calls == 2


async def test_grid_does_not_follow_the_signal_lead_window() -> None:
    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _RestingBook()
    _LadderStrategy.levels = [_level(1, 90.0)]
    driver = await _started(
        venue,
        frame,
        book,
        strategy_type=_LadderStrategy,
        entry_lead_seconds=10.0,
    )
    first_at = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    venue.now = first_at
    first = await driver.on_candle_close(_context(venue, book, first_at))
    book.rest(first)

    _LadderStrategy.levels = []
    next_boundary = frame.index[_EXIT_CANDLE + 1].to_pydatetime()
    before_close = next_boundary - timedelta(seconds=5)
    venue.now = before_close
    assert await driver.on_candle_close(_context(venue, book, before_close)) == ()

    after_close = next_boundary + timedelta(seconds=1)
    venue.now = after_close
    assert await driver.on_candle_close(_context(venue, book, after_close)) == (
        CancelOrder(first[0].intent.client_order_id),
    )


async def test_a_level_that_left_the_ladder_is_withdrawn() -> None:
    """The book is kept equal to what the strategy is asking for, both ways."""

    first, book = await _tick_ladder([_level(1, 90.0), _level(2, 80.0)])
    removed_id = next(
        command.intent.client_order_id for command in first if command.intent.price == 80.0
    )
    book.rest(first)
    withdrawn, _book = await _tick_ladder([_level(1, 90.0)], book=book)

    assert [type(command).__name__ for command in withdrawn] == ["CancelOrder"]
    assert withdrawn[0].client_order_id == removed_id


async def test_a_grid_level_waiting_for_cancel_confirmation_is_not_withdrawn_again() -> None:
    first, book = await _tick_ladder([_level(1, 90.0)])
    client_id = first[0].intent.client_order_id
    book.rest(first)
    withdrawn, _ = await _tick_ladder([], book=book)
    assert [command.client_order_id for command in withdrawn] == [client_id]
    book.cancel_pending(client_id)

    repeated, _ = await _tick_ladder([], book=book)

    assert repeated == ()


async def test_a_moved_level_withdraws_the_old_order_first() -> None:
    """A moved level cannot add exposure while its old order may still fill."""

    first, book = await _tick_ladder([_level(1, 90.0)])
    book.rest(first)
    moved, _book = await _tick_ladder([_level(1, 85.0)], book=book)

    assert moved == (CancelOrder(first[0].intent.client_order_id),)


async def test_a_grid_plan_store_failure_prevents_the_first_venue_submission() -> None:
    class FailingStore(MemoryTradeStore):
        async def set_kv(self, key, value) -> None:
            if key.startswith("grid_ladder:"):
                raise OSError("grid plan store unavailable")
            await super().set_kv(key, value)

    commands, _ = await _tick_ladder([_level(1, 90.0)], store=FailingStore())

    assert commands == ()


@pytest.mark.parametrize("cancel_middle", [True, False])
async def test_returning_grid_does_not_inherit_a_retired_attempt(cancel_middle: bool) -> None:
    store = MemoryTradeStore()
    original = [_level(1, 90.0)]
    first, book = await _tick_ladder(original, store=store)
    book.rest(first)
    old_id = first[0].intent.client_order_id
    middle = [_level(1, 85.0)]
    await _tick_ladder(middle, book=book, store=store)
    book.terminal(old_id, ExecutionStatus.CANCELED)
    second, _ = await _tick_ladder(middle, book=book, store=store)
    book.rest(second)
    if cancel_middle:
        await _tick_ladder(original, book=book, store=store)
    book.terminal(second[0].intent.client_order_id, ExecutionStatus.CANCELED)
    current, _ = await _tick_ladder(original, book=book, store=store)
    assert len(current) == 1 and isinstance(current[0], SubmitOrder)
    book.rest(current)

    # The old cancellation ages out before the next decision.
    book.retire(old_id)
    unchanged, _ = await _tick_ladder(original, book=book, store=store)
    assert unchanged == ()
    moved, _ = await _tick_ladder(middle, book=book, store=store)
    assert moved == (CancelOrder(current[0].intent.client_order_id),)


async def test_a_flat_grid_waits_for_cancel_confirmation_before_replacing_a_moved_level() -> None:
    store = MemoryTradeStore()
    first, book = await _tick_ladder([_level(1, 90.0)], store=store)
    book.rest(first)
    original_id = first[0].intent.client_order_id

    replacing, _ = await _tick_ladder([_level(1, 85.0)], book=book, store=store)
    assert replacing == (CancelOrder(original_id),)
    replacing_state = await store.get_kv(f"grid_ladder:{first[0].intent.strategy_id}:{PAIR}")
    assert replacing_state["replacement_candidate"][0]["tag"] == "1:L:85"
    assert replacing_state["replacement_candidate"][0]["planned_quantity"] > 0

    book.cancel_pending(original_id)
    waiting, _ = await _tick_ladder([_level(1, 85.0)], book=book, store=store)
    assert waiting == ()

    book.terminal(original_id, ExecutionStatus.CANCELED)
    ready, _ = await _tick_ladder([_level(1, 85.0)], book=book, store=store)
    assert [type(command) for command in ready] == [SubmitOrder]
    assert ready[0].intent.price == 85.0


@pytest.mark.parametrize("confirmation_saved", [False, True])
async def test_a_moved_grid_level_uses_saved_cancel_confirmation_after_retirement(
    confirmation_saved: bool,
) -> None:
    store = MemoryTradeStore()
    first, book = await _tick_ladder([_level(1, 90.0)], store=store)
    book.rest(first)
    original_id = first[0].intent.client_order_id
    replacing, _ = await _tick_ladder([_level(1, 85.0)], book=book, store=store)
    assert replacing == (CancelOrder(original_id),)

    book.terminal(original_id, ExecutionStatus.CANCELED)
    state_key = f"grid_ladder:{first[0].intent.strategy_id}:{PAIR}"
    state = await store.get_kv(state_key)
    if confirmation_saved:
        state["confirmed_terminal_ids"] = [original_id]
        await store.set_kv(state_key, state)
    book.retire(original_id)

    ready, _ = await _tick_ladder([_level(1, 85.0)], book=book, store=store)

    if confirmation_saved:
        assert len(ready) == 1
        assert isinstance(ready[0], SubmitOrder)
        assert ready[0].intent.price == 85.0
    else:
        assert ready == ()


async def test_a_grid_cancel_ack_followed_by_fill_keeps_the_original_ladder() -> None:
    store = MemoryTradeStore()
    first, book = await _tick_ladder([_level(1, 90.0)], store=store)
    book.rest(first)
    original = first[0].intent
    replacing, _ = await _tick_ladder([_level(1, 85.0)], book=book, store=store)
    assert replacing == (CancelOrder(original.client_order_id),)
    book.cancel_pending(original.client_order_id)
    ledger = LivePositionLedger(store)
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=original.strategy_id,
        side=original.side,
        quantity=1.0,
        price=original.price,
        at=EPOCH,
        order_id="cancel-race-fill",
        client_order_id=original.client_order_id,
        tag=original.tag,
    )
    book.terminal(
        original.client_order_id,
        ExecutionStatus.FILLED,
        cumulative_filled_quantity=1.0,
    )

    recovered, _ = await _tick_ladder([_level(1, 85.0)], book=book, store=store)

    assert recovered == ()
    state = await store.get_kv(f"grid_ladder:{original.strategy_id}:{PAIR}")
    assert state["phase"] == "active"
    assert [entry["price"] for entry in state["levels"]] == [90.0]


async def test_a_legacy_colon_grid_level_is_reused_and_withdrawn_without_parsing_new_ids() -> None:
    level = _level(1, 90.0)
    legacy_id = f"{STRATEGY_ID}:EXAMPLE_USDT_USDT:g:1:L:90"
    book = _RestingBook()
    book.rest(
        (
            SubmitOrder(
                OrderIntent(
                    client_order_id=legacy_id,
                    symbol=PAIR,
                    side=OrderSide.BUY,
                    order_type=OrderType.LIMIT,
                    amount=1.0,
                    price=90.0,
                    rests=True,
                    strategy_id=STRATEGY_ID,
                )
            ),
        )
    )

    unchanged, _ = await _tick_ladder([level], book=book, strategy_id=STRATEGY_ID)
    withdrawn, _ = await _tick_ladder([], book=book, strategy_id=STRATEGY_ID)

    assert unchanged == ()
    assert [command.client_order_id for command in withdrawn] == [legacy_id]


async def test_a_registered_compact_grid_order_without_a_tag_is_recovered() -> None:
    level = _level(1, 90.0)
    old_id = compact_grid_order_id(STRATEGY_ID, PAIR, "initial", "1:L:90")
    book = _RestingBook()
    book.rest(
        (
            SubmitOrder(
                OrderIntent(
                    client_order_id=old_id,
                    symbol=PAIR,
                    side=OrderSide.BUY,
                    order_type=OrderType.LIMIT,
                    amount=1.0,
                    price=90.0,
                    rests=True,
                    strategy_id=STRATEGY_ID,
                )
            ),
        )
    )

    recovered, _ = await _tick_ladder([level], book=book, strategy_id=STRATEGY_ID)

    assert recovered == ()


async def test_grid_cleanup_does_not_cancel_a_non_grid_resting_limit() -> None:
    strategy_id = "grid-strategy-with-a-long-readable-identity"
    book = _RestingBook()
    book.rest(
        (
            SubmitOrder(
                OrderIntent(
                    client_order_id="oh1_non_grid_entry_limit",
                    symbol=PAIR,
                    side=OrderSide.BUY,
                    order_type=OrderType.LIMIT,
                    amount=1.0,
                    price=90.0,
                    rests=True,
                    strategy_id=strategy_id,
                )
            ),
        )
    )

    commands, _ = await _tick_ladder([], book=book, strategy_id=strategy_id)

    assert commands == ()


async def test_grid_ids_change_after_a_closed_cycle_and_recover_a_registered_order() -> None:
    strategy_id = "grid-strategy-with-a-long-readable-identity"
    store = MemoryTradeStore()
    levels = [_level(1, 90.0)]

    first, book = await _tick_ladder(levels, strategy_id=strategy_id, store=store)
    book.rest(first)
    book.terminal(
        first[0].intent.client_order_id, ExecutionStatus.FILLED, cumulative_filled_quantity=1.0
    )

    ledger = LivePositionLedger(store)
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=strategy_id,
        side=OrderSide.BUY,
        quantity=1.0,
        price=90.0,
        at=EPOCH,
        order_id="entry",
        client_order_id=first[0].intent.client_order_id,
        tag=first[0].intent.tag,
    )
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=strategy_id,
        side=OrderSide.SELL,
        quantity=1.0,
        price=100.0,
        at=EPOCH + STEP,
        order_id="exit",
        client_order_id="exit-client",
    )

    next_cycle, book = await _tick_ladder(levels, book=book, strategy_id=strategy_id, store=store)
    book.rest(next_cycle)
    restarted, _ = await _tick_ladder(levels, book=book, strategy_id=strategy_id, store=store)

    assert first[0].intent.client_order_id != next_cycle[0].intent.client_order_id
    assert restarted == ()

    book.terminal(
        next_cycle[0].intent.client_order_id,
        ExecutionStatus.FILLED,
        cumulative_filled_quantity=1.0,
    )
    book.retire(next_cycle[0].intent.client_order_id)

    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=strategy_id,
        side=OrderSide.BUY,
        quantity=1.0,
        price=90.0,
        at=EPOCH,
        order_id="entry-2",
        client_order_id=next_cycle[0].intent.client_order_id,
        tag=next_cycle[0].intent.tag,
    )
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=strategy_id,
        side=OrderSide.SELL,
        quantity=1.0,
        price=100.0,
        at=EPOCH + STEP,
        order_id="exit-2",
        client_order_id="exit-client-2",
    )
    same_timestamp_cycle, _ = await _tick_ladder(
        levels, book=book, strategy_id=strategy_id, store=store
    )

    assert same_timestamp_cycle[0].intent.client_order_id != next_cycle[0].intent.client_order_id


async def test_retired_filled_grid_level_is_not_resubmitted_while_its_trade_is_open() -> None:
    strategy_id = "grid-strategy-with-a-long-readable-identity"
    store = MemoryTradeStore()
    level = _level(1, 90.0)
    first, _ = await _tick_ladder([level], strategy_id=strategy_id, store=store)
    client_order_id = first[0].intent.client_order_id
    ledger = LivePositionLedger(store)
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=strategy_id,
        side=OrderSide.BUY,
        quantity=1.0,
        price=90.0,
        at=EPOCH,
        order_id="grid-fill",
        client_order_id=client_order_id,
        tag=first[0].intent.tag,
    )

    restarted, _ = await _tick_ladder([level], strategy_id=strategy_id, store=store)

    assert restarted == ()


async def test_a_zero_fill_cancelled_grid_level_is_rearmed_once() -> None:
    level = _level(1, 90.0)
    first, book = await _tick_ladder([level])
    book.rest(first)
    original = first[0].intent
    book.terminal(original.client_order_id, ExecutionStatus.CANCELED)

    rearmed, _ = await _tick_ladder([level], book=book)
    book.rest(rearmed)
    unchanged, _ = await _tick_ladder([level], book=book)

    assert len(rearmed) == 1
    assert isinstance(rearmed[0], SubmitOrder)
    assert rearmed[0].intent.client_order_id != original.client_order_id
    assert rearmed[0].intent.tag == original.tag == "1:L:90"
    assert rearmed[0].intent.logical_risk is StrategyRisk.INCREASE
    assert unchanged == ()


async def test_retired_cancelled_grid_level_gets_a_fresh_venue_safe_id() -> None:
    level = _level(1, 90.0)
    first, book = await _tick_ladder([level])
    original_id = first[0].intent.client_order_id
    book.rest(first)
    book.terminal(original_id, ExecutionStatus.CANCELED)
    book.retire(original_id)

    rearmed, _ = await _tick_ladder([level], book=book)
    replacement_id = rearmed[0].intent.client_order_id
    book.rest(rearmed)
    book.submitting(replacement_id)
    restarted, _ = await _tick_ladder([level], book=book)

    assert replacement_id != original_id
    assert re.fullmatch(r"[A-Za-z0-9_-]{1,36}", replacement_id)
    assert restarted == ()


async def test_a_partially_filled_cancelled_grid_level_is_not_rearmed() -> None:
    level = _level(1, 90.0)
    first, book = await _tick_ladder([level])
    book.rest(first)
    book.terminal(
        first[0].intent.client_order_id,
        ExecutionStatus.CANCELED,
        cumulative_filled_quantity=0.4,
    )

    again, _ = await _tick_ladder([level], book=book)

    assert again == ()
    assert level.filled


async def test_opposite_grid_strategies_keep_distinct_ownership_on_one_symbol() -> None:
    store = MemoryTradeStore()
    long_level = _level(1, 90.0)
    short_level = _level(1, 110.0)
    short_level.position_side = PositionSide.SHORT
    long_orders, book = await _tick_ladder([long_level], strategy_id="grid-long", store=store)
    book.rest(long_orders)
    short_orders, _ = await _tick_ladder(
        [short_level], book=book, strategy_id="grid-short", store=store
    )

    assert len(long_orders) == len(short_orders) == 1
    long_intent = long_orders[0].intent
    short_intent = short_orders[0].intent
    assert long_intent.client_order_id != short_intent.client_order_id
    assert long_intent.side is OrderSide.BUY
    assert short_intent.side is OrderSide.SELL
    assert long_intent.tag == "1:L:90"
    assert short_intent.tag == "1:S:110"

    ledger = LivePositionLedger(store)
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id="grid-long",
        side=long_intent.side,
        quantity=1.0,
        price=90.0,
        at=EPOCH,
        order_id="long-fill",
        client_order_id=long_intent.client_order_id,
        tag=long_intent.tag,
    )
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id="grid-short",
        side=short_intent.side,
        quantity=1.0,
        price=110.0,
        at=EPOCH,
        order_id="short-fill",
        client_order_id=short_intent.client_order_id,
        tag=short_intent.tag,
    )

    assert ledger.position(PAIR, "grid-long").side is PositionSide.LONG
    assert ledger.position(PAIR, "grid-short").side is PositionSide.SHORT
    assert ledger.net(PAIR) == pytest.approx(0.0)


async def _tick_ladder(
    levels: list,
    book=None,
    *,
    strategy_id: str = "grid-strategy-with-a-long-readable-identity",
    store=None,
    strategy_type=None,
):
    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = book if book is not None else _RestingBook()
    store = MemoryTradeStore() if store is None else store
    ledger = LivePositionLedger(store)
    await ledger.restore()
    _LadderStrategy.levels = levels
    driver = await _started(
        venue,
        frame,
        book,
        strategy_type=strategy_type or _LadderStrategy,
        strategy_id=strategy_id,
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    return await driver.on_candle_close(
        _context(venue, book, now, ledger=ledger, store=store)
    ), book


class _RankingStrategy(_TargetedStrategy):
    """Signals on every instrument and prefers the last one it is given."""

    max_open_trades: int | None = 1

    async def calculate_entry_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["enter_long"] = 1
        return frame

    async def rank_candidates(self, current_time, candidates):
        return sorted(candidates, key=lambda candidate: candidate.pair, reverse=True)


async def test_ranking_lifecycle_waits_for_full_universe_analysis() -> None:
    from ohlryn.application.live.selection_state import save_selection

    pairs = ("AAA/USDT:USDT", "ZZZ/USDT:USDT")
    seen = []

    class CrossSectional(_RankingStrategy):
        async def custom_exit(self, current_time, pair, trade, current_rate):
            seen.append(
                tuple(
                    p
                    for p in pairs
                    if not self.dp.get_analyzed_dataframe(p, self.timeframe, current_time).empty
                )
            )
            return False

    frame = candles()
    venue = ReplayVenue(frame)
    book = _AlwaysEmpty()
    store = MemoryTradeStore()
    await save_selection(
        store,
        strategy_id=STRATEGY_ID,
        captured_at=venue.now,
        candidates=[],
        selected=[],
        universe_snapshot_identity=None,
    )
    ledger = LivePositionLedger(store)
    await ledger.apply_fill(
        pair=pairs[0],
        strategy_id=STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=1,
        price=100,
        at=frame.index[0].to_pydatetime(),
        order_id="seed",
        client_order_id="seed",
    )
    driver = await _started(
        venue,
        frame,
        book,
        instruments=pairs,
        strategy_type=CrossSectional,
        store=store,
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    await driver.on_candle_close(_context(venue, book, now, ledger=ledger, store=store))
    assert seen == [pairs]


async def test_a_held_position_still_exits_when_another_instrument_cannot_be_analysed() -> None:
    """A ranking strategy cannot choose between instruments it has not all read,
    so it enters nothing -- but what it already holds does not depend on the
    others. Skipping the whole tick used to skip the stop and the exits of every
    open position whenever any one instrument in the universe failed to load.
    """

    from ohlryn.application.live.selection_state import save_selection

    pairs = ("AAA/USDT:USDT", "BBB/USDT:USDT", "ZZZ/USDT:USDT")
    asked = []
    ranked = []

    class CrossSectional(_RankingStrategy):
        max_open_trades = 5

        async def rank_candidates(self, current_time, candidates):
            ranked.append([c.pair for c in candidates])
            return await super().rank_candidates(current_time, candidates)

        async def custom_exit(self, current_time, pair, trade, current_rate):
            asked.append(pair)
            return "leave" if pair == pairs[0] else None

    frame = candles()
    venue = ReplayVenue(frame)
    book = _AlwaysEmpty()
    store = MemoryTradeStore()
    await save_selection(
        store,
        strategy_id=STRATEGY_ID,
        captured_at=venue.now,
        candidates=[],
        selected=[],
        universe_snapshot_identity=None,
    )
    ledger = LivePositionLedger(store)
    for held in pairs[:2]:
        await ledger.apply_fill(
            pair=held,
            strategy_id=STRATEGY_ID,
            side=OrderSide.BUY,
            quantity=1,
            price=100,
            at=frame.index[0].to_pydatetime(),
            order_id=f"seed-{held}",
            client_order_id=f"seed-{held}",
        )
    driver = await _started(
        venue,
        frame,
        book,
        instruments=pairs,
        strategy_type=CrossSectional,
        store=store,
    )
    prepare = driver._prepare_analysis

    async def failing(symbol):
        if symbol == pairs[2]:
            raise RuntimeError("candle refresh failed")
        return await prepare(symbol)

    driver._prepare_analysis = failing
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    commands = await driver.on_candle_close(_context(venue, book, now, ledger=ledger, store=store))
    assert asked == list(pairs[:2])
    # AAA's exit is sold. Nothing is bought: not ZZZ, which could not be read,
    # and not BBB either, though it is held and signals -- a ranking strategy
    # ranks held instruments too, and there is no whole universe to rank.
    assert [(c.intent.symbol, c.intent.side) for c in commands] == [(pairs[0], OrderSide.SELL)]
    # Nor is a ranking taken over the instruments that did read: it would
    # replace the selection the console shows and a restart recovers with one
    # that never saw ZZZ.
    assert ranked == []
    # ZZZ's candle is not decided, so its signal is asked for again once the
    # universe reads whole.
    assert pairs[2] not in driver._decided_through


async def test_start_recovers_the_last_ranking_for_operator_observation() -> None:
    """An upgrade can reconstruct the current cycle before it has saved one."""

    frame = candles()
    signal_at = frame.index[-3]
    ranked_at: list[datetime] = []

    class _HistoricalRanking(_RankingStrategy):
        async def calculate_entry_trend(self, pair, dataframe):
            result = dataframe.copy()
            result["enter_long"] = 0
            result.loc[signal_at, "enter_long"] = 1
            return result

        async def rank_candidates(self, current_time, candidates):
            ranked_at.append(current_time)
            for candidate in candidates:
                candidate.ranking_data = {
                    "_demo-rank": 1.0 if candidate.pair.startswith("ZZZ") else 0.5
                }
            return sorted(
                candidates,
                key=lambda candidate: candidate.ranking_data["_demo-rank"],
                reverse=True,
            )

    venue = ReplayVenue(frame)
    store = MemoryTradeStore()
    driver = await _started(
        venue,
        frame,
        _AlwaysEmpty(),
        instruments=("AAA/USDT:USDT", "ZZZ/USDT:USDT"),
        strategy_type=_HistoricalRanking,
        store=store,
    )

    selection = driver.operator_observation(
        _context(venue, _AlwaysEmpty(), venue.now, store=store)
    )["selection"]

    assert ranked_at == [signal_at.to_pydatetime() + STEP]
    assert selection["captured_at"] == (signal_at.to_pydatetime() + STEP).isoformat(
        timespec="microseconds"
    )
    assert [row["instrument_id"] for row in selection["candidates"]] == [
        "ZZZ/USDT:USDT",
        "AAA/USDT:USDT",
    ]
    assert [row["instrument_id"] for row in selection["selected"]] == ["ZZZ/USDT:USDT"]


async def test_ranking_chooses_between_the_instruments_that_signalled_together() -> None:
    """A choice cannot be made while the instruments are still being walked.

    Every instrument signals here, and the strategy prefers the last by name.
    What it gets is one entry -- its own cap -- and that entry is its choice
    rather than whichever instrument happened to be visited first.
    """

    submitted = await _tick_ranking(instruments=("AAA/USDT:USDT", "ZZZ/USDT:USDT"))

    assert [command.intent.symbol for command in submitted] == ["ZZZ/USDT:USDT"]


async def test_ranking_reads_live_price_only_for_the_selected_entry() -> None:
    frame = candles()

    class _CountingVenue(ReplayVenue):
        asked: list[str]

        def __init__(self):
            super().__init__(frame)
            self.asked = []
            self.price_override = 200.0

        async def get_current_price(self, symbol):
            self.asked.append(symbol)
            return await super().get_current_price(symbol)

    seen_prices: list[float] = []

    class _RecordingStrategy(_RankingStrategy):
        async def rank_candidates(self, current_time, candidates):
            seen_prices.extend(candidate.entry_price for candidate in candidates)
            return await super().rank_candidates(current_time, candidates)

    venue = _CountingVenue()
    book = _AlwaysEmpty()
    driver = await _started(
        venue,
        frame,
        book,
        instruments=("AAA/USDT:USDT", "ZZZ/USDT:USDT"),
        strategy_type=_RecordingStrategy,
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    submitted = await driver.on_candle_close(_context(venue, book, now))

    assert seen_prices == [float(frame.iloc[_EXIT_CANDLE - 1]["close"])] * 2
    assert venue.asked == ["ZZZ/USDT:USDT"]
    assert [command.intent.symbol for command in submitted] == ["ZZZ/USDT:USDT"]
    # The price the selection was entered at is the one slippage is read against.
    assert [command.intent.reference_price for command in submitted] == [200.0]


async def test_the_open_position_cap_counts_what_the_strategy_already_holds() -> None:
    """A cap is across instruments, which is the one thing a venue cannot answer."""

    ledger = LivePositionLedger(MemoryTradeStore())
    await ledger.apply_fill(
        pair="AAA/USDT:USDT",
        strategy_id=STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=1.0,
        price=100.0,
        at=candles().index[0].to_pydatetime(),
        order_id="seed",
        client_order_id="seed",
    )

    submitted = await _tick_ranking(instruments=("AAA/USDT:USDT", "ZZZ/USDT:USDT"), ledger=ledger)

    assert submitted == ()


async def test_a_held_instrument_still_becomes_a_candidate_for_ranking() -> None:
    """The backtest loop collects a candidate whether or not a pair is flat,
    because exits resolve separately and ranking runs after every instrument
    has been walked. Live has to build the same candidate set -- a held pair
    that signals again belongs in it, even though the entry-stage skip for an
    instrument that already has an open position still applies once ranking
    has chosen an order, so this alone does not create a new entry.
    """

    seen: list[list[str]] = []

    class _RecordingRankingStrategy(_RankingStrategy):
        max_open_trades: int | None = None

        async def rank_candidates(self, current_time, candidates):
            seen.append(sorted(candidate.pair for candidate in candidates))
            return await super().rank_candidates(current_time, candidates)

    ledger = LivePositionLedger(MemoryTradeStore())
    await ledger.apply_fill(
        pair="AAA/USDT:USDT",
        strategy_id=STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=1.0,
        price=100.0,
        at=candles().index[0].to_pydatetime(),
        order_id="seed",
        client_order_id="seed",
    )

    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _AlwaysEmpty()
    driver = await _started(
        venue,
        frame,
        book,
        instruments=("AAA/USDT:USDT", "ZZZ/USDT:USDT"),
        strategy_type=_RecordingRankingStrategy,
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    submitted = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))

    assert seen == [["AAA/USDT:USDT", "ZZZ/USDT:USDT"]]
    assert [command.intent.symbol for command in submitted] == ["ZZZ/USDT:USDT"]


async def test_without_a_cap_every_ranked_candidate_is_taken_in_order() -> None:
    submitted = await _tick_ranking(instruments=("AAA/USDT:USDT", "ZZZ/USDT:USDT"), cap=None)

    assert [command.intent.symbol for command in submitted] == [
        "ZZZ/USDT:USDT",
        "AAA/USDT:USDT",
    ]


async def test_the_last_selection_is_observable_after_a_restart(tmp_path) -> None:
    """A process restart must not erase the last cross-sectional decision.

    Restoring this observation cannot itself rank or submit anything: the new
    driver has only been started when its document is read.
    """

    class _RestartRankingStrategy(_RankingStrategy):
        max_open_trades = 1

    from ohlryn.application.live.trade_store import SqliteTradeStore

    instruments = ("AAA/USDT:USDT", "ZZZ/USDT:USDT")
    frame = candles()
    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    ledger = LivePositionLedger(store)
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _AlwaysEmpty()
    first = await _started(
        venue,
        frame,
        book,
        instruments=instruments,
        strategy_type=_RestartRankingStrategy,
        store=store,
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)

    submitted = await first.on_candle_close(_context(venue, book, now, ledger=ledger, store=store))
    before = first.operator_observation(_context(venue, book, now, ledger=ledger, store=store))[
        "selection"
    ]
    await ledger.apply_fill(
        pair="AAA/USDT:USDT",
        strategy_id=STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=2.0,
        price=90.0,
        at=now,
        order_id="filled-after-selection",
        client_order_id="filled-after-selection",
    )
    store.close()

    reopened_store = SqliteTradeStore(path)
    reopened_ledger = LivePositionLedger(reopened_store)
    await reopened_ledger.restore()

    restarted = await _started(
        venue,
        frame,
        book,
        instruments=instruments,
        strategy_type=_RestartRankingStrategy,
        store=reopened_store,
    )
    after = restarted.operator_observation(
        _context(venue, book, now, ledger=reopened_ledger, store=reopened_store)
    )["selection"]

    assert [command.intent.symbol for command in submitted] == ["ZZZ/USDT:USDT"]
    assert after["captured_at"] == before["captured_at"]
    assert after["candidates"] == before["candidates"]
    assert after["selected"] == before["selected"]
    assert after["held"] == [{"instrument_id": "AAA/USDT:USDT", "side": "long"}]
    assert restarted.price_instrument_ids == ()
    reopened_store.close()


async def test_selection_preserves_every_scored_candidate_when_ranking_returns_a_subset() -> None:
    """A strategy's entry shortlist is smaller than its reviewed universe."""

    class _ShortlistingStrategy(_RankingStrategy):
        max_open_trades = 1

        async def rank_candidates(self, current_time, candidates):
            scores = {
                "AAA/USDT:USDT": 0.9,
                "BBB/USDT:USDT": 0.6,
                "CCC/USDT:USDT": 0.3,
            }
            for candidate in candidates:
                candidate.ranking_data = {"_demo-rank": scores[candidate.pair]}
            return sorted(
                candidates,
                key=lambda candidate: candidate.ranking_data["_demo-rank"],
                reverse=True,
            )[:1]

    instruments = ("AAA/USDT:USDT", "BBB/USDT:USDT", "CCC/USDT:USDT")
    frame = candles()
    store = MemoryTradeStore()
    ledger = LivePositionLedger(store)
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _AlwaysEmpty()
    first = await _started(
        venue,
        frame,
        book,
        instruments=instruments,
        strategy_type=_ShortlistingStrategy,
        store=store,
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)

    await first.on_candle_close(_context(venue, book, now, ledger=ledger, store=store))

    restarted = await _started(
        venue,
        frame,
        book,
        instruments=instruments,
        strategy_type=_ShortlistingStrategy,
        store=store,
    )
    selection = restarted.operator_observation(
        _context(venue, book, now, ledger=ledger, store=store)
    )["selection"]

    assert [row["instrument_id"] for row in selection["candidates"]] == list(instruments)
    assert [row["ranking_data"]["_demo-rank"] for row in selection["candidates"]] == [
        0.9,
        0.6,
        0.3,
    ]
    assert [row["instrument_id"] for row in selection["selected"]] == ["AAA/USDT:USDT"]


async def test_an_unreadable_saved_selection_does_not_block_start(caplog) -> None:
    from ohlryn.application.live.selection_state import selection_state_key

    frame = candles()
    venue = ReplayVenue(frame)
    store = MemoryTradeStore()
    await store.set_kv(
        selection_state_key(STRATEGY_ID),
        {"version": 999, "strategy_id": STRATEGY_ID},
    )

    driver = await _started(
        venue,
        frame,
        _AlwaysEmpty(),
        instruments=("AAA/USDT:USDT", "ZZZ/USDT:USDT"),
        strategy_type=_RankingStrategy,
        store=store,
    )
    selection = driver.operator_observation(
        _context(venue, _AlwaysEmpty(), venue.now, store=store)
    )["selection"]

    assert selection["captured_at"] is None
    assert selection["candidates"] == []
    assert "ignored unreadable saved selection state" in caplog.text


async def _tick_ranking(*, instruments: tuple, cap: int | None = 1, ledger=None):
    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _AlwaysEmpty()
    ledger = ledger if ledger is not None else LivePositionLedger(MemoryTradeStore())
    _RankingStrategy.max_open_trades = cap
    driver = await _started(
        venue, frame, book, instruments=instruments, strategy_type=_RankingStrategy
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    return await driver.on_candle_close(_context(venue, book, now, ledger=ledger))


class _LimitOrderStrategy(CrossoverStrategy):
    """Bid under the market on the way in and offer over it on the way out."""

    #: What each callback was offered, so a check can hold the order that was
    #: placed against the price the strategy was answering about.
    offered: list[float] = []

    async def get_entry_order(self, current_time, pair, price, side, retry_count, tag):
        type(self).offered.append(price)
        return OrderSpec(order_type=OrderType.LIMIT, price=price * 0.99, time_in_force_seconds=3600)

    async def get_exit_order(self, current_time, trade, price, side, retry_count, tag):
        type(self).offered.append(price)
        return OrderSpec(order_type=OrderType.LIMIT, price=price * 1.01, time_in_force_seconds=3600)


async def test_a_limit_a_strategy_asked_for_reaches_the_venue_as_one() -> None:
    """The order the strategy chose, not the market order the driver would take.

    The backtest answers the same choice by asking whether the candle reached
    the level. Live has no candle to ask, so the level becomes an order resting
    on the book -- and it is given the candle that asked for it as its patience,
    which is the same window the backtest allows one.
    """

    strategy_type = type("_Limits", (_LimitOrderStrategy,), {"offered": []})

    market, _ = await _drive()
    limit, run = await _drive(strategy_type=strategy_type)

    # Same decisions, differently placed. The choice is about how an order
    # reaches the venue, not about what the strategy decided.
    assert limit == market
    assert [intent.order_type for intent in run.placed] == [OrderType.LIMIT] * len(run.placed)
    assert all(intent.timeout == timedelta(hours=1) for intent in run.placed)
    # An entry bids under what it was offered and an exit offers over it, which
    # is the whole of what the strategy asked for and none of what the driver
    # would have done on its own.
    factors = [
        1.01 if intent.logical_risk is StrategyRisk.DECREASE else 0.99 for intent in run.placed
    ]
    assert [intent.price for intent in run.placed] == pytest.approx(
        [price * factor for price, factor in zip(strategy_type.offered, factors, strict=True)]
    )


async def test_the_default_order_choice_is_still_a_market_order() -> None:
    # The default answer is a market order, and a strategy that does not
    # override the callback must not be moved by its existence.
    _, run = await _drive()

    assert [intent.order_type for intent in run.placed] == [OrderType.MARKET] * len(run.placed)
    assert all(intent.price is None for intent in run.placed)
    assert all(intent.timeout is None for intent in run.placed)


async def test_a_declarative_limit_policy_has_one_attempt_and_no_market_fallback() -> None:
    from ohlryn.application.live.bot_config import LiveOrderPolicy

    _, run = await _drive(
        order_policy=LiveOrderPolicy(
            order_type=OrderType.LIMIT,
            time_in_force=TimeInForce.GTC,
            timeout_seconds=60,
        )
    )

    assert run.placed
    assert all(intent.order_type is OrderType.LIMIT for intent in run.placed)
    assert all(intent.time_in_force is TimeInForce.GTC for intent in run.placed)
    assert all(intent.timeout == timedelta(seconds=60) for intent in run.placed)


async def test_a_limits_time_in_force_is_the_patience_the_order_is_given() -> None:
    """Ten seconds means ten seconds here, where there is a clock to mean it in.

    The backtest reads none of this -- it has no clock inside a candle and does
    not pretend to one. What it must not do is disagree about the *level*, and
    it does not: the same spec names the same price in both.
    """

    class _Impatient(CrossoverStrategy):
        async def get_entry_order(self, current_time, pair, price, side, retry_count, tag):
            return OrderSpec(
                order_type=OrderType.LIMIT, price=price * 0.99, time_in_force_seconds=10
            )

    _, run = await _drive(strategy_type=_Impatient)

    entries = [intent for intent in run.placed if intent.logical_risk is StrategyRisk.INCREASE]
    assert entries
    assert all(len(intent.client_order_id) <= 36 for intent in entries)
    assert all(
        intent.client_order_id.replace("-", "").replace("_", "").isalnum() for intent in entries
    )
    assert all(intent.timeout == timedelta(seconds=10) for intent in entries)


async def test_a_limit_that_does_not_fill_is_placed_again_and_then_taken_to_market() -> None:
    """Retries and the fallback, over a venue that acknowledges and does not fill.

    Each placement is its own order rather than a reused id: the coordinator
    treats a repeated id as the same order and never as permission to replace
    one, so an attempt that is genuinely a second order has to say so by name.
    """

    class _Persistent(CrossoverStrategy):
        async def get_entry_order(self, current_time, pair, price, side, retry_count, tag):
            return OrderSpec(
                order_type=OrderType.LIMIT,
                price=price * 0.50,
                # Short enough that several ticks of this candle land after it,
                # which is what a five-second tick over an hourly strategy does
                # to a ten-second order.
                time_in_force_seconds=2,
                max_retries=1,
                fallback_to_market=True,
            )

    _, run = await _drive(
        strategy_type=_Persistent,
        defer_fills=True,
        ticks_per_candle=12,
        expires_orders=True,
    )

    entries = [intent for intent in run.placed if intent.logical_risk is StrategyRisk.INCREASE]
    assert entries
    # Every candle that signalled works its own decision the same way, so this
    # is asked of one chain rather than of the total.
    assert all(len(intent.client_order_id) <= 36 for intent in entries)
    assert all(
        intent.client_order_id.replace("-", "").replace("_", "").isalnum() for intent in entries
    )
    assert len(entries) % 3 == 0
    for start in range(0, len(entries), 3):
        chain = entries[start : start + 3]
        # One decision, worked three times: the limit, the retry, then market.
        assert len({intent.client_order_id for intent in chain}) == 3
        assert [intent.order_type for intent in chain] == [
            OrderType.LIMIT,
            OrderType.LIMIT,
            OrderType.MARKET,
        ]
        assert chain[-1].price is None and chain[-1].timeout is None
        assert all(intent.timeout == timedelta(seconds=2) for intent in chain[:2])


async def test_a_limit_that_fills_is_not_retried() -> None:
    # The whole point of counting attempts off the order book: one that filled
    # is not terminal-and-empty, so the decision is answered and the candle
    # moves on rather than asking for a second position.
    class _Persistent(CrossoverStrategy):
        async def get_entry_order(self, current_time, pair, price, side, retry_count, tag):
            return OrderSpec(
                order_type=OrderType.LIMIT,
                price=price * 0.99,
                time_in_force_seconds=10,
                max_retries=3,
                fallback_to_market=True,
            )

    decisions, run = await _drive(strategy_type=_Persistent)
    market, market_run = await _drive()

    assert decisions == market
    assert [intent.client_order_id for intent in run.placed] == [
        intent.client_order_id for intent in market_run.placed
    ]


#: Where the run's candles are, so a schedule interval can be placed to change
#: parameters part-way through one. The series starts at EPOCH and steps hourly.
_SCHEDULE_BOUNDARY = EPOCH + STEP * 8


class _ScheduledStrategy(CrossoverStrategy):
    """Widen the fast mean part-way through the run, on a declared schedule."""

    indicator_param_keys = ["fast"]
    param_schedule = [
        {
            "start": _SCHEDULE_BOUNDARY.isoformat().replace("+00:00", "Z"),
            "end": (EPOCH + STEP * 400).isoformat().replace("+00:00", "Z"),
            "params": {"fast": 3},
        }
    ]


async def test_a_parameter_schedule_puts_its_interval_in_effect() -> None:
    """The values change when the interval says, and not before.

    A live run has no later candles to precompute a variant from and needs
    none: it drops what was analyzed under the old values, and the next closed
    candle is analyzed again through the same pass a backtest analyzes with.
    """

    seen: list[tuple[datetime, int]] = []

    class _Recording(_ScheduledStrategy):
        async def calculate_indicators(self, pair, dataframe):
            seen.append((dataframe["date"].iloc[-1].to_pydatetime(), self.fast))
            return await super().calculate_indicators(pair, dataframe)

    await _drive(strategy_type=_Recording)

    assert seen
    values = [fast for _, fast in seen]
    # Both values were in effect, and the change happened once and forwards.
    assert set(values) == {2, 3}
    assert values == sorted(values), "an interval that started does not un-start"
    # The switch lands on the boundary. Read against the frame each analysis was
    # given rather than against the schedule's own clock, which is the tick's:
    # a tick one second into a candle analyzes through the candle before it, so
    # the first frame analyzed under the interval ends one candle short of it.
    first_after = next(moment for moment, fast in seen if fast == 3)
    assert first_after == _SCHEDULE_BOUNDARY - STEP


async def test_a_schedule_that_changes_nothing_analyzes_nothing_again() -> None:
    """A boundary is not a reason to redo work on its own.

    Only a parameter that indicators are a function of invalidates what was
    analyzed. One whose interval restates the value already in effect changes
    nothing, and a run that reanalyzed anyway would be paying a schedule's
    price for none of its meaning.
    """

    class _Restating(CrossoverStrategy):
        indicator_param_keys = ["fast"]
        param_schedule = [
            {
                "start": _SCHEDULE_BOUNDARY.isoformat().replace("+00:00", "Z"),
                "end": (EPOCH + STEP * 400).isoformat().replace("+00:00", "Z"),
                # The value the strategy already carries.
                "params": {"fast": 2},
            }
        ]

    restating, _ = await _drive(strategy_type=_Restating)
    plain, _ = await _drive()

    assert restating == plain


def _interval(start_step: int, end_step: int, **parameters) -> dict:
    return {
        "start": (EPOCH + STEP * start_step).isoformat().replace("+00:00", "Z"),
        "end": (EPOCH + STEP * end_step).isoformat().replace("+00:00", "Z"),
        "params": parameters,
    }


async def _fast_values(schedule: list[dict]) -> list[int]:
    """What the fast mean was on each analysis, in the order they happened."""

    seen: list[int] = []

    class _Recording(CrossoverStrategy):
        indicator_param_keys = ["fast"]
        param_schedule = schedule

        async def calculate_indicators(self, pair, dataframe):
            seen.append(self.fast)
            return await super().calculate_indicators(pair, dataframe)

    await _drive(strategy_type=_Recording)
    return seen


async def test_a_day_no_interval_covers_holds_the_one_that_ran_up_to_it() -> None:
    """Running past the end of a schedule keeps the last values it chose.

    This is the ordinary live case rather than an edge: a schedule is searched
    up to some date and the bot keeps running afterwards. Reverting there to
    the values the strategy was configured with would put an unsearched
    strategy on a live account without anything having decided to -- so the
    values in effect up to that point are held, whatever the document says a
    backtest should do with the same span.
    """

    ended = await _fast_values(
        [_interval(2, 6, fast=3) | {"end": (EPOCH + STEP * 6).isoformat().replace("+00:00", "Z")}]
    )

    # Nothing goes back to 2 once the interval that set 3 has ended.
    assert 3 in ended
    assert ended[ended.index(3) :] == [3] * len(ended[ended.index(3) :])


async def test_a_gap_between_intervals_holds_the_interval_before_it() -> None:
    # The same rule, in the middle rather than at the end: a schedule whose
    # intervals do not abut leaves days no interval owns, and a live run is
    # dropped into one of them like any other.
    values = await _fast_values([_interval(2, 5, fast=3), _interval(12, 400, fast=4)])

    assert values.index(3) < values.index(4)
    # Between the two intervals nothing falls back to the configured 2.
    assert 2 not in values[values.index(3) :]


async def test_before_the_first_interval_the_strategy_keeps_its_own_values() -> None:
    # There is no earlier interval to hold, and the values the strategy was
    # configured with are all there is. Holding something that never started
    # would be inventing a decision rather than keeping one.
    values = await _fast_values([_interval(10, 400, fast=3)])

    assert values[0] == 2
    assert values.index(3) > 0


def _scheduled_driver(strategy_type, at: datetime):
    """One driver with its schedule bound and its clock set, and nothing started."""

    from ohlryn.application.live import LiveStrategyDriver, StrategyDataRequirements

    driver = LiveStrategyDriver(
        strategy_id=STRATEGY_ID,
        strategy_type=strategy_type,
        params={},
        instrument_ids=(PAIR,),
        requirements=StrategyDataRequirements(
            primary_timeframe=TIMEFRAME,
            informative_timeframes=(),
            required_history_bars=8,
            event_timing="closed-candle-only",
        ),
        capital_weight=1_000.0,
    )
    driver._now = at
    driver._bind_schedule()
    return driver


def test_a_boundary_drops_what_was_analyzed_under_the_old_parameters() -> None:
    """The narrow window this exists for, pinned directly.

    A decision is normally taken on the first tick of a candle and the next
    analysis is of the next candle, so new values reach it whether or not
    anything was dropped. The exception is a candle whose decision was put off
    -- an order was still working, and by the time it settled the schedule had
    moved. Analysis happens before that deferral, so what is on hand at that
    point was computed under the old values and has to go.
    """

    boundary = EPOCH + STEP * 8
    scheduled = type(
        "_Scheduled",
        (CrossoverStrategy,),
        {
            "indicator_param_keys": ["fast"],
            "param_schedule": [
                {
                    "start": boundary.isoformat().replace("+00:00", "Z"),
                    "end": (EPOCH + STEP * 400).isoformat().replace("+00:00", "Z"),
                    "params": {"fast": 3},
                }
            ],
        },
    )
    driver = _scheduled_driver(scheduled, boundary)
    driver._analyzed_through[PAIR] = EPOCH + STEP * 7

    driver._apply_schedule()

    assert driver._strategy.fast == 3
    assert driver._analyzed_through == {}


def test_the_bot_documents_parameter_schedule_is_the_one_the_driver_binds() -> None:
    """A class default cannot replace the schedule stated by the bot document."""

    from ohlryn.application.live import LiveStrategyDriver, StrategyDataRequirements

    boundary = EPOCH + STEP * 8
    driver = LiveStrategyDriver(
        strategy_id=STRATEGY_ID,
        strategy_type=CrossoverStrategy,
        params={},
        instrument_ids=(PAIR,),
        requirements=StrategyDataRequirements(
            primary_timeframe=TIMEFRAME,
            required_history_bars=8,
        ),
        capital_weight=1.0,
        parameter_schedule=(
            {
                "start": boundary.isoformat().replace("+00:00", "Z"),
                "end": (EPOCH + STEP * 400).isoformat().replace("+00:00", "Z"),
                "params": {"fast": 3},
            },
        ),
    )
    driver._now = boundary

    driver._bind_schedule()
    driver._apply_schedule()

    assert driver._strategy.fast == 3


def test_dynamic_universe_refresh_uses_catalog_content_and_declared_cadence() -> None:
    from ohlryn.application.live import LiveStrategyDriver, StrategyDataRequirements
    from ohlryn.application.live.shared_config import InstrumentUniverse
    from ohlryn.live import InstrumentCatalogSnapshot

    now = datetime(2026, 9, 1, tzinfo=UTC)
    driver = LiveStrategyDriver(
        strategy_id=STRATEGY_ID,
        strategy_type=CrossoverStrategy,
        params={"fast": 2, "slow": 4},
        pair_params={"ETH/USDT:USDT": {"fast": 3, "custom_leverage": 3}},
        instrument_ids=(),
        instrument_universe=InstrumentUniverse(
            source="exchange",
            quote="USDT",
            contract="perpetual",
            status="trading",
            refresh_interval_seconds=300,
        ),
        requirements=StrategyDataRequirements(
            primary_timeframe=TIMEFRAME,
            required_history_bars=8,
        ),
        capital_weight=1.0,
    )
    first = InstrumentCatalogSnapshot.from_entries(
        [_catalog_entry("BTC/USDT:USDT", "BTCUSDT", "USDT", "perpetual", "trading")],
        observed_at=now,
    )
    second = InstrumentCatalogSnapshot.from_entries(
        [_catalog_entry("ETH/USDT:USDT", "ETHUSDT", "USDT", "perpetual", "trading")],
        observed_at=now + timedelta(minutes=5),
    )

    assert driver.resolve_instrument_universe(first, now=now) == ("BTC/USDT:USDT",)
    assert list(driver.instrument_specs) == ["BTC/USDT:USDT"]
    assert driver.instrument_specs["BTC/USDT:USDT"].currency == "BTC"
    assert not driver.universe_refresh_due(now + timedelta(seconds=299))
    assert driver.universe_refresh_due(now + timedelta(seconds=300))
    assert driver.resolve_instrument_universe(second, now=now + timedelta(seconds=300)) == (
        "ETH/USDT:USDT",
    )
    driver._strategy = driver._strategy_by_instrument["ETH/USDT:USDT"]
    third = InstrumentCatalogSnapshot.from_entries(
        [
            _catalog_entry("BTC/USDT:USDT", "BTCUSDT", "USDT", "perpetual", "trading"),
            _catalog_entry("ETH/USDT:USDT", "ETHUSDT", "USDT", "perpetual", "trading"),
        ],
        observed_at=now + timedelta(minutes=10),
    )
    driver.resolve_instrument_universe(third, now=now + timedelta(minutes=10))

    assert list(driver.instrument_specs) == ["BTC/USDT:USDT", "ETH/USDT:USDT"]
    assert driver._strategy_by_instrument["BTC/USDT:USDT"].fast == 2
    assert driver.sizing_leverage == 1.0
    assert driver.sizing_leverage_for("ETH/USDT:USDT") == 3.0
    assert driver.universe_snapshot_identity == third.identity


def test_universe_rotation_forgets_the_candle_cache_of_a_dropped_instrument() -> None:
    """A rotated-out instrument's cache leaves with it, not after it returns.

    Left behind, its frame and refresh cursor would sit unread until the
    instrument rotates back in, and a return past one venue page would then
    merge onto that stale frame and leave the span between them a permanent
    hole. The run's candles are told this strategy let go of the instrument
    at the same moment it drops out of the universe, not when it is next
    asked to refresh one.
    """

    from ohlryn.application.live import LiveStrategyDriver, StrategyDataRequirements
    from ohlryn.application.live.shared_config import InstrumentUniverse
    from ohlryn.live import InstrumentCatalogSnapshot

    class _RecordingCandles:
        def __init__(self) -> None:
            self.forgotten: list[str] = []

        def release(self, instrument_id: str) -> None:
            self.forgotten.append(instrument_id)

        def hold(self, instrument_ids) -> None:
            pass

    now = datetime(2026, 9, 1, tzinfo=UTC)
    driver = LiveStrategyDriver(
        strategy_id=STRATEGY_ID,
        strategy_type=CrossoverStrategy,
        params={"fast": 2, "slow": 4},
        instrument_ids=(),
        instrument_universe=InstrumentUniverse(
            source="exchange",
            quote="USDT",
            contract="perpetual",
            status="trading",
            refresh_interval_seconds=300,
        ),
        requirements=StrategyDataRequirements(
            primary_timeframe=TIMEFRAME,
            required_history_bars=8,
        ),
        capital_weight=1.0,
    )
    provider = _RecordingCandles()
    driver._candles = provider  # type: ignore[assignment]
    both = InstrumentCatalogSnapshot.from_entries(
        [
            _catalog_entry("BTC/USDT:USDT", "BTCUSDT", "USDT", "perpetual", "trading"),
            _catalog_entry("ETH/USDT:USDT", "ETHUSDT", "USDT", "perpetual", "trading"),
        ],
        observed_at=now,
    )
    btc_only = InstrumentCatalogSnapshot.from_entries(
        [_catalog_entry("BTC/USDT:USDT", "BTCUSDT", "USDT", "perpetual", "trading")],
        observed_at=now + timedelta(minutes=5),
    )

    assert driver.resolve_instrument_universe(both, now=now) == (
        "BTC/USDT:USDT",
        "ETH/USDT:USDT",
    )
    assert provider.forgotten == []

    driver.resolve_instrument_universe(btc_only, now=now + timedelta(minutes=5))

    assert provider.forgotten == ["ETH/USDT:USDT"]
    assert driver.instrument_ids == ("BTC/USDT:USDT",)

    driver.resolve_instrument_universe(both, now=now + timedelta(minutes=10))

    # Returning does not ask the provider to forget anything -- only a drop
    # does, and the second catalog reintroduces ETH rather than removing it.
    assert provider.forgotten == ["ETH/USDT:USDT"]


def test_universe_rotation_without_a_started_provider_does_not_raise() -> None:
    """A driver resolved before ``start`` has no venue read to drop yet."""

    from ohlryn.application.live import LiveStrategyDriver, StrategyDataRequirements
    from ohlryn.application.live.shared_config import InstrumentUniverse
    from ohlryn.live import InstrumentCatalogSnapshot

    now = datetime(2026, 9, 1, tzinfo=UTC)
    driver = LiveStrategyDriver(
        strategy_id=STRATEGY_ID,
        strategy_type=CrossoverStrategy,
        params={"fast": 2, "slow": 4},
        instrument_ids=(),
        instrument_universe=InstrumentUniverse(
            source="exchange",
            quote="USDT",
            contract="perpetual",
            status="trading",
            refresh_interval_seconds=300,
        ),
        requirements=StrategyDataRequirements(
            primary_timeframe=TIMEFRAME,
            required_history_bars=8,
        ),
        capital_weight=1.0,
    )
    both = InstrumentCatalogSnapshot.from_entries(
        [
            _catalog_entry("BTC/USDT:USDT", "BTCUSDT", "USDT", "perpetual", "trading"),
            _catalog_entry("ETH/USDT:USDT", "ETHUSDT", "USDT", "perpetual", "trading"),
        ],
        observed_at=now,
    )
    btc_only = InstrumentCatalogSnapshot.from_entries(
        [_catalog_entry("BTC/USDT:USDT", "BTCUSDT", "USDT", "perpetual", "trading")],
        observed_at=now + timedelta(minutes=5),
    )

    driver.resolve_instrument_universe(both, now=now)
    driver.resolve_instrument_universe(btc_only, now=now + timedelta(minutes=5))

    assert driver.instrument_ids == ("BTC/USDT:USDT",)


def test_a_scheduled_key_affects_analysis_unless_the_strategy_says_otherwise() -> None:
    """The default direction, which is the backtest's and not the schedule's.

    A schedule document carries "runtime-only" for every key nothing declared
    an effect for, so reading the effects would invert this: a strategy that
    declared no indicator keys would change its parameters live and go on
    deciding from indicators computed under the old ones, while the same
    strategy backtested recomputes.
    """

    boundary = EPOCH + STEP * 8
    entry = {
        "start": boundary.isoformat().replace("+00:00", "Z"),
        "end": (EPOCH + STEP * 400).isoformat().replace("+00:00", "Z"),
        "params": {"fast": 3},
    }
    undeclared = type("_Undeclared", (CrossoverStrategy,), {"param_schedule": [entry]})
    runtime_only = type(
        "_RuntimeOnly",
        (CrossoverStrategy,),
        {"param_schedule": [entry], "runtime_only_param_keys": ["fast"]},
    )

    for strategy_type, dropped in ((undeclared, True), (runtime_only, False)):
        driver = _scheduled_driver(strategy_type, boundary)
        driver._analyzed_through[PAIR] = EPOCH + STEP * 7
        driver._apply_schedule()
        assert driver._strategy.fast == 3
        assert (driver._analyzed_through == {}) is dropped, strategy_type.__name__


def test_annotated_runtime_only_change_keeps_live_analysis() -> None:
    boundary = EPOCH + STEP * 8
    entry = {
        "start": boundary.isoformat().replace("+00:00", "Z"),
        "end": (EPOCH + STEP * 400).isoformat().replace("+00:00", "Z"),
        "params": {"fast": 3},
    }

    class RuntimeOnly(CrossoverStrategy):
        fast: Annotated[int, ScheduleEffect.RUNTIME_ONLY] = 10
        param_schedule = [entry]

    driver = _scheduled_driver(RuntimeOnly, boundary)
    driver._analyzed_through[PAIR] = EPOCH + STEP * 7
    driver._apply_schedule()

    assert driver._strategy.fast == 3
    assert driver._analyzed_through[PAIR] == EPOCH + STEP * 7


async def test_a_closed_candle_is_fetched_once_however_often_it_is_ticked() -> None:
    """The cost a five-second tick over an hourly strategy used to pay.

    A closed candle never changes. Once this candle has been asked about and
    the answer held the one that closed before it, every later tick of the same
    candle was paying for the same bytes -- 719 requests an hour, per
    instrument, per timeframe, against a budget the venue counts. A venue that
    has not published the latest closed candle still needs another attempt.
    """

    six, sparse = await _drive(history_bars=4, ticks_per_candle=6)
    twelve, dense = await _drive(history_bars=4, ticks_per_candle=12)

    assert twelve == six
    # The first candle has no closed predecessor. After one has closed, more
    # ticks in the same candle cost no additional venue reads, even before the
    # strategy has accumulated its declared warm-up history.
    assert dense.venue.ohlcv_calls - sparse.venue.ohlcv_calls == 6


async def _start_cadence_driver(venue, *, now, history_bars=4):
    from ohlryn.application.live import LiveStrategyDriver, StrategyDataRequirements

    venue.now = now
    book = _AlwaysEmpty()
    driver = LiveStrategyDriver(
        strategy_id=STRATEGY_ID,
        strategy_type=CrossoverStrategy,
        params={},
        instrument_ids=(PAIR,),
        requirements=StrategyDataRequirements(
            primary_timeframe=TIMEFRAME,
            required_history_bars=history_bars,
        ),
        capital_weight=1_000.0,
    )
    context = _context(venue, book, now)
    await driver.start(context)
    return driver, book, context


async def test_startup_prefetch_is_reused_by_the_first_tick_in_the_same_candle() -> None:
    frame = candles()
    venue = ReplayVenue(frame)
    now = frame.index[-1].to_pydatetime() + timedelta(seconds=1)
    driver, _, context = await _start_cadence_driver(venue, now=now)

    assert venue.ohlcv_calls == 1
    await driver.on_candle_close(context)
    assert venue.ohlcv_calls == 1
    await driver.stop()


async def test_first_tick_fetches_when_a_candle_closed_since_startup_prefetch() -> None:
    frame = candles()
    venue = ReplayVenue(frame)
    started_at = frame.index[-2].to_pydatetime() + timedelta(seconds=1)
    driver, book, _ = await _start_cadence_driver(venue, now=started_at)

    assert venue.ohlcv_calls == 1
    first_tick = started_at + STEP
    venue.now = first_tick
    await driver.on_candle_close(_context(venue, book, first_tick))
    assert venue.ohlcv_calls == 2
    await driver.stop()


async def test_failed_new_candle_refresh_is_retried_on_the_next_tick() -> None:
    class _FailOnceVenue(ReplayVenue):
        fail_next = False

        async def fetch_ohlcv(self, symbol, timeframe, limit=1000, since=None):
            if self.fail_next:
                self.fail_next = False
                self.ohlcv_calls += 1
                raise TimeoutError("candle endpoint did not answer")
            return await super().fetch_ohlcv(symbol, timeframe, limit=limit, since=since)

    frame = candles()
    venue = _FailOnceVenue(frame)
    started_at = frame.index[-2].to_pydatetime() + timedelta(seconds=1)
    driver, book, context = await _start_cadence_driver(venue, now=started_at)
    assert venue.ohlcv_calls == 1

    next_candle = started_at + STEP
    venue.now = next_candle
    venue.fail_next = True
    tick = _context(venue, book, next_candle, context.ledger, context.store)
    await driver.on_candle_close(tick)
    assert venue.ohlcv_calls == 2

    await driver.on_candle_close(tick)
    assert venue.ohlcv_calls == 3
    await driver.on_candle_close(tick)
    assert venue.ohlcv_calls == 3
    await driver.stop()


async def test_young_instrument_waits_for_next_candle_instead_of_refetching_each_tick() -> None:
    frame = candles([100.0 + index for index in range(41)])
    venue = ReplayVenue(frame)
    now = frame.index[-1].to_pydatetime() + timedelta(seconds=1)
    driver, book, context = await _start_cadence_driver(venue, now=now, history_bars=1_000)

    assert venue.ohlcv_calls == 1
    await driver.on_candle_close(context)
    await driver.on_candle_close(
        _context(venue, book, now + timedelta(seconds=2), context.ledger, context.store)
    )
    assert venue.ohlcv_calls == 1

    next_candle = now + STEP
    venue.now = next_candle
    await driver.on_candle_close(_context(venue, book, next_candle, context.ledger, context.store))
    assert venue.ohlcv_calls == 2
    await driver.stop()


async def test_a_venue_revealing_candles_late_keeps_getting_asked() -> None:
    """A short frame whose newest candle lags the clock is still refreshed."""

    frame = candles()
    venue = ReplayVenue(frame, reveals=True)
    _, run = await _drive(venue=venue, ticks_per_candle=3, history_bars=len(frame))

    # It kept fetching while the venue was revealing its series one candle at a
    # time, rather than settling on the first frame it was handed.
    assert run.venue.ohlcv_calls > len(frame)


async def test_refresh_retries_until_the_latest_closed_candle_is_published() -> None:
    frame = candles()

    class LaggingVenue(ReplayVenue):
        published = 2

        async def fetch_ohlcv(self, symbol, timeframe, limit=1000, since=None):
            self.ohlcv_calls += 1
            visible = frame.iloc[: self.published]
            if since is not None:
                visible = visible[visible.index >= since]
            return visible.head(limit).copy()

    venue = LaggingVenue(frame)
    now = frame.index[3].to_pydatetime() + timedelta(seconds=1)
    driver, _, context = await _start_cadence_driver(venue, now=now)

    initial_calls = venue.ohlcv_calls
    await driver.on_candle_close(context)
    assert venue.ohlcv_calls > initial_calls
    # Publication changes between ticks, not between pages of one history load.
    venue.published = 4
    await driver.on_candle_close(context)
    caught_up_calls = venue.ohlcv_calls
    await driver.on_candle_close(context)
    assert venue.ohlcv_calls == caught_up_calls
    await driver.stop()


#: A tick a second into a candle, one in the middle, and one ten seconds before
#: it closes. The last is inside a ten-second lead window and the others are not.
_SPANNING_TICKS = (1.0, 1800.0, 3590.0)


async def test_without_a_lead_a_candle_is_decided_only_once_it_has_closed() -> None:
    # The default, restated as the thing the lead departs from.
    spanning, _ = await _drive(tick_offsets=_SPANNING_TICKS)
    plain, _ = await _drive()

    assert spanning == plain


async def test_a_lead_decides_the_candle_that_is_about_to_close() -> None:
    """Ten seconds early, on the candle rather than after it.

    The rule is the backtest's and does not move: a signal on a candle is
    filled at the next candle's open. What moves is when the order is placed --
    just before the boundary instead of just after it, which is the spread this
    exists to avoid paying. Each decision is therefore made one candle sooner
    than the same run without a lead.
    """

    late_kinds, late = await _drive(tick_offsets=_SPANNING_TICKS)
    early_kinds, early = await _drive(tick_offsets=_SPANNING_TICKS, entry_lead_seconds=10.0)

    assert [kind for kind, _ in early_kinds] == [kind for kind, _ in late_kinds]

    # Each entry is read from the candle one later: the one closing now,
    # rather than the one that closed before it. An exit is the closed
    # candle's business and is decided at the close, as without a lead.
    decision_code = {"enter_long": "el", "enter_short": "es", "exit": "x"}
    expected_late = [
        decision_id(STRATEGY_ID, PAIR, decision_code[kind], datetime.fromisoformat(when))
        for kind, when in late_kinds
    ]
    expected_early = [
        decision_id(
            STRATEGY_ID,
            PAIR,
            decision_code[kind],
            datetime.fromisoformat(when) + (STEP if kind != "exit" else timedelta(0)),
        )
        for kind, when in early_kinds
    ]
    assert [intent.client_order_id for intent in late.placed] == expected_late
    assert [intent.client_order_id for intent in early.placed] == expected_early


async def test_inside_the_lead_window_every_tick_fetches() -> None:
    """The candle being decided is the candle still being written.

    Its high, its low and its close all move until it closes, so the saving
    that holds everywhere else -- ask once a candle, because a closed candle
    never changes -- is exactly wrong here.
    """

    inside = (3595.0, 3596.0, 3597.0, 3598.0)
    # A strategy that stays flat: the lead decides entries, so an instrument
    # already held is not read again inside the window.
    never = {"signal_index": 10_000}

    _, without = await _drive(
        strategy_type=OneShotBreakoutStrategy, params=never, history_bars=4, tick_offsets=inside
    )
    _, with_lead = await _drive(
        strategy_type=OneShotBreakoutStrategy,
        params=never,
        history_bars=4,
        tick_offsets=inside,
        entry_lead_seconds=10.0,
    )

    # Without a lead those four ticks are one candle's worth of asking.
    # With one they are four, because each has something new to read.
    assert with_lead.venue.ohlcv_calls > without.venue.ohlcv_calls


async def test_a_tick_outside_the_lead_window_still_waits_for_the_close() -> None:
    """The lead is a window, not a mode.

    A run that decided early on every tick would decide at the *start* of a
    candle on that same candle -- one bar barely written -- which is what the
    config refuses to let anyone ask for. So the window has to be checked at
    the moment of the read, not once at startup.
    """

    # Every tick a second into its candle: nowhere near a ten-second lead.
    _, plain = await _drive(tick_offsets=(1.0,))
    _, leading = await _drive(tick_offsets=(1.0,), entry_lead_seconds=10.0)

    assert [intent.client_order_id for intent in leading.placed] == [
        intent.client_order_id for intent in plain.placed
    ]


async def test_a_lead_decides_on_the_candle_that_is_still_being_written() -> None:
    """The bar the signal is read from, not just the bar the decision is filed under.

    A lead exists to place the order before the boundary, which it can only do
    by reading the candle now forming. Two things used to disagree about which
    candle that was: the frame was bounded by the lead, so the forming candle
    was its last row, while the row the decision actually read was bounded by
    the wall clock, which put it one candle earlier. The decision was therefore
    filed against a candle it had never looked at.

    A signal standing on several candles cannot see this -- the bar before
    carries it too -- so this asks with one that stands on a single candle.
    """

    lead = 10.0
    inside = 3600.0 - lead + 5.0

    _, led = await _drive(
        strategy_type=OneShotBreakoutStrategy,
        history_bars=2,
        tick_offsets=(1.0, inside),
        entry_lead_seconds=lead,
    )
    _, plain = await _drive(
        strategy_type=OneShotBreakoutStrategy,
        history_bars=2,
        tick_offsets=(1.0,),
    )

    assert len(plain.placed) == 1
    assert len(led.placed) == 1
    # Without a lead the order is asked for just after the candle closed.
    (plain_at,) = plain.placed_at
    assert plain_at.second == 1
    # With one it is asked for before that boundary, not after it and not a
    # whole candle later.
    (led_at,) = led.placed_at
    assert led_at == plain_at - timedelta(seconds=lead + 1 - 5.0)
    assert led_at < plain_at


async def test_a_lead_does_not_shift_the_decision_onto_the_next_candle() -> None:
    """Which candle's lead window the order goes out in, not just how early.

    A run that reads the bar before the one it is filing under still places an
    order five seconds before a boundary -- just the wrong boundary. Every
    decision lands one candle late, which looks fine until a signal stands on
    a single candle, and then it is either late or gone.

    So this pins the candle: a signal on bar N must reach the venue inside bar
    N's own lead window.
    """

    lead = 10.0
    inside = 3600.0 - lead + 5.0
    frame = candles()
    signal_index = OneShotBreakoutStrategy.signal_index

    _, led = await _drive(
        frame=frame,
        strategy_type=OneShotBreakoutStrategy,
        history_bars=2,
        tick_offsets=(1.0, inside),
        entry_lead_seconds=lead,
    )

    (placed_at,) = led.placed_at
    assert placed_at == frame.index[signal_index].to_pydatetime() + timedelta(seconds=inside)


async def test_a_led_candle_that_placed_nothing_is_decided_again_once_it_closes() -> None:
    """The lead is a look ahead, not the only look.

    Inside the window the candle is still being written, so the signal it will
    close with may not be there yet -- which is the price the lead declares it
    is willing to pay. It is only a price if the closed candle is looked at
    afterwards. Spending the candle's one decision on the early look turns
    "we might be a few seconds early" into "this candle is never read", and a
    signal standing on that one bar is gone for good.

    The venue publishes this candle below the level while it forms and at
    110.0 once it closes, so the early look cannot see what the closed one
    says.
    """

    lead = 10.0
    inside = 3600.0 - lead + 5.0
    signal_index = 13
    frame = candles()

    def venue() -> ReplayVenue:
        return ReplayVenue(frame, provisional_closes={signal_index: 100.0})

    _, led = await _drive(
        frame=frame,
        strategy_type=LateCrossStrategy,
        history_bars=2,
        venue=venue(),
        tick_offsets=lambda index: (1.0, inside) if index == signal_index else (1.0,),
        entry_lead_seconds=lead,
    )
    _, plain = await _drive(
        frame=frame,
        strategy_type=LateCrossStrategy,
        history_bars=2,
        venue=venue(),
        tick_offsets=(1.0,),
    )

    # Without a lead the closed candle is read and the entry is asked for.
    assert len(plain.placed) == 1
    # With one, the early look finds nothing -- and the closed candle is still
    # read, so the same entry is asked for rather than lost.
    assert len(led.placed) == 1


async def test_the_provider_retains_more_candles_than_the_strategy_analyses() -> None:
    """Loading enough to analyse and keeping enough to chart are two budgets.

    The provider fetches what the strategy declared but can retain
    ``max(5000, declared + 500)`` candles for the operator's chart.
    """

    from ohlryn.application.live import LiveStrategyDriver, StrategyDataRequirements

    frame = candles(closes=[100.0 + step for step in range(1040)])

    class PagedVenue(ReplayVenue):
        async def fetch_ohlcv(self, symbol, timeframe, limit=1000, since=None):
            visible = frame[frame.index <= self.now]
            if since is None:
                return visible.tail(limit).copy()
            return visible[visible.index >= since].head(limit).copy()

    venue = PagedVenue(frame)
    book = _AlwaysEmpty()
    declared = 1000
    driver = LiveStrategyDriver(
        strategy_id="alpha",
        strategy_type=_ShortStrategy,
        params={},
        instrument_ids=(PAIR,),
        requirements=StrategyDataRequirements(
            primary_timeframe=TIMEFRAME,
            required_history_bars=declared,
        ),
        capital_weight=1_000.0,
    )
    opened_at = 1010
    venue.now = frame.index[opened_at].to_pydatetime()
    await driver.start(_context(venue, book, venue.now))

    for index in range(opened_at + 1, len(frame)):
        venue.now = frame.index[index].to_pydatetime()
        await driver.on_candle_close(_context(venue, book, venue.now))

    # The first fetch took `declared + 1` rows ending at the candle in progress,
    # and every candle since has been added to them. Nothing in between may be
    # dropped to make room, so the oldest row is still the oldest ever fetched
    # and only the row still in progress is missing from the closed end.
    oldest = opened_at - declared
    expected = len(frame) - 1 - oldest
    # The monitor caps its rendered view at 500; ask what the strategy reads
    # for its complete retained frame to distinguish retention from
    # presentation.
    stored = driver._candles.read_candles(PAIR, STEP, as_of=venue.now)
    assert stored is not None
    retained = len(stored)
    assert retained == expected, (
        f"the provider kept {retained} of the {expected} candles it has seen; "
        f"fetching {declared + 1} must not cap what it keeps"
    )

    assert retained > declared


class _MinuteExitStrategy(CrossoverStrategy):
    """Exits on a condition that only part of a candle satisfies.

    The shape of a real one: ``SyntheticGridStrategy`` asks whether the hour is up and
    answers ``False`` outside the minute it looks at, because the runtime it
    was written for asked it every tick. A runtime that asks once a candle
    either lands in that minute or the condition is never seen at all.
    """

    asked: int = 0
    minute: int = 1

    async def calculate_exit_trend(self, pair, dataframe):
        dataframe["exit_long"] = 0
        dataframe["exit_short"] = 0
        return dataframe

    async def custom_exit(self, current_time, pair, trade, current_rate):
        type(self).asked += 1
        return current_time.minute == type(self).minute


class _MinuteAdjustStrategy(_MinuteExitStrategy):
    """The same shape, on the callback that scales a position rather than ends it."""

    position_adjustment_enable = True
    adjusted: int = 0

    async def custom_exit(self, current_time, pair, trade, current_rate):
        return False

    async def adjust_trade_position(
        self, current_time, trade, current_rate, current_profit, min_stake=None, max_stake=None
    ):
        type(self).adjusted += 1
        return None


#: One tick at the top of the hour and one a minute into it. A five-second
#: scheduler puts many ticks in an hour; two is enough to tell "asked once" from
#: "asked every tick", and the second one is the only one that can answer here.
_LATE_TICKS = (1.0, 61.0)


class _RateRecordingStrategy(CrossoverStrategy):
    """Records what the management callbacks were asked at."""

    exits: list[tuple[datetime, float]] = []
    adjustments: list[tuple[datetime, float]] = []
    stops: list[tuple[datetime, float]] = []
    position_adjustment_enable = True

    async def custom_stop_loss(self, current_time, trade, current_rate, side, context):
        type(self).stops.append((current_time, current_rate))
        return await super().custom_stop_loss(current_time, trade, current_rate, side, context)

    async def custom_exit(self, current_time, pair, trade, current_rate):
        type(self).exits.append((current_time, current_rate))
        return False

    async def adjust_trade_position(
        self, current_time, trade, current_rate, current_profit, min_stake=None, max_stake=None
    ):
        type(self).adjustments.append((current_time, current_rate))
        return None


async def test_management_callbacks_are_asked_once_a_candle_at_the_new_candles_open() -> None:
    """`custom_exit` and `adjust_trade_position` are asked where a backtest asks them.

    Once per closed candle, at the open of the candle that just started --
    the price their answer transacts at -- and not on every price in between.
    Asking at a tick's wall-clock price made the answer depend on which tick
    happened to ask; asking at the open is the backtest's rule, unchanged.
    """

    _RateRecordingStrategy.exits = []
    _RateRecordingStrategy.adjustments = []
    frame = candles()
    _, run = await _drive(
        frame=frame, strategy_type=_RateRecordingStrategy, tick_offsets=_LATE_TICKS
    )

    assert _RateRecordingStrategy.exits, "a held position is asked whether to leave"
    # The stop is also refreshed when a fill lands, so only the resize and the
    # exit are strictly once per candle.
    for calls in (_RateRecordingStrategy.exits, _RateRecordingStrategy.adjustments):
        asked_at = [moment for moment, _ in calls]
        assert len(asked_at) == len(set(asked_at)), "asked once per candle, not once per look"
        for moment, rate in calls:
            # `current_time` is the new candle's open, to the second, however
            # late the close was decided -- the backtest's clock, not the wall's.
            assert (moment.second, moment.microsecond) == (0, 0), moment
            assert rate == float(frame.loc[moment, "open"]), (moment, rate)
    at_close = [moment for moment, _ in _RateRecordingStrategy.stops if moment.second == 0]
    assert at_close, "the stop is refreshed at the close, at the new candle's open"


async def test_a_price_between_closes_asks_no_callback() -> None:
    """The watch holds registered levels against the price; it asks the strategy nothing."""

    _RateRecordingStrategy.exits = []
    _RateRecordingStrategy.adjustments = []
    _RateRecordingStrategy.stops = []
    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _RestingBook()
    ledger = await _holding(frame)
    driver = await _started(venue, frame, book, strategy_type=_RateRecordingStrategy)
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    await driver.on_candle_close(_context(venue, book, now, ledger=ledger))

    def asked() -> tuple[int, int, int]:
        return (
            len(_RateRecordingStrategy.stops),
            len(_RateRecordingStrategy.adjustments),
            len(_RateRecordingStrategy.exits),
        )

    at_close = asked()
    assert at_close[0] >= 1 and at_close[1] >= 1, "the close asks the management callbacks"

    for price in (80.0, 120.0, 100.0):
        venue.price_override = price
        await driver.watch_prices(_context(venue, book, now + timedelta(seconds=1), ledger=ledger))

    assert asked() == at_close


async def test_one_close_asks_the_venue_once_for_the_price_its_callbacks_stand_in_with(
    caplog,
) -> None:
    """When the next bar's open is not published, every callback of that close gets one price.

    Seen on a paper run: three callbacks, three reads, three identical lines a
    minute. The substitution is read once per close and said once, at debug.
    """

    _RateRecordingStrategy.exits = []
    _RateRecordingStrategy.adjustments = []
    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 101.0
    book = _RestingBook()
    ledger = await _holding(frame)
    driver = await _started(venue, frame, book, strategy_type=_RateRecordingStrategy)
    # The venue has not published the next bar yet.
    driver._candles.held = lambda *args, **kwargs: None  # type: ignore[method-assign]
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    reads: list[str] = []
    original = venue.get_current_price

    async def counted(symbol):
        reads.append(symbol)
        return await original(symbol)

    venue.get_current_price = counted  # type: ignore[method-assign]

    with caplog.at_level(logging.DEBUG, logger="ohlryn.live"):
        await driver.on_candle_close(_context(venue, book, now, ledger=ledger))

    # The resize is asked before the candle's own decision, which may end the close early.
    assert _RateRecordingStrategy.adjustments
    rates = {rate for _, rate in _RateRecordingStrategy.exits + _RateRecordingStrategy.adjustments}
    assert rates == {101.0}
    # Said once, at debug, and remembered for the rest of this close.
    said = [r for r in caplog.records if "not published yet" in r.getMessage()]
    assert len(said) == 1 and said[0].levelno == logging.DEBUG
    assert driver._next_open[PAIR][1] == 101.0
    assert reads, "the stand-in is the venue's current price"


class _ManagementParityStrategy(CrossoverStrategy):
    """Records every management callback, in both modes, with the clock and price it was asked at.

    ``entry`` picks the representative entry path: the crossover signal, a
    breakout target the next candle reaches, or a grid level the next candle
    touches. The management callbacks are the same whichever way in.
    """

    entry = "signal"
    calls: list[tuple[str, str, float, str | None]] = []
    position_adjustment_enable = True

    @classmethod
    def _note(cls, name, current_time, rate, context=None) -> None:
        cls.calls.append((name, current_time.isoformat(), float(rate), context))

    async def calculate_entry_trend(self, pair, dataframe):
        if self.entry == "grid":
            # A grid strategy enters through its levels, not a signal.
            frame = dataframe.copy()
            frame["enter_long"] = 0
            return frame
        return await super().calculate_entry_trend(pair, dataframe)

    async def calculate_exit_trend(self, pair, dataframe):
        if self.entry == "grid":
            frame = dataframe.copy()
            frame["exit_long"] = 0
            return frame
        return await super().calculate_exit_trend(pair, dataframe)

    async def long_entry_target(self, context, tag):
        if self.entry == "breakout":
            # Inside the next candle's range: the backtest fills it there, and
            # the replay venue fills it on the same candle.
            return context.market_price * 1.0005
        return context.market_price

    async def grid_entries(self, current_time, pair):
        if self.entry != "grid":
            return []
        from ohlryn.models.trade import GridEntry, PositionSide

        frame = self.dp.get_analyzed_dataframe(pair, TIMEFRAME, current_time)
        if len(frame) < 2:
            # The backtest asks from its second candle on; the first is history.
            return []
        last = float(frame["close"].iloc[-1])
        return [
            GridEntry(
                level=1, price=last * 0.9995, position_side=PositionSide.LONG, stake_amount=100.0
            )
        ]

    async def custom_stop_loss(self, current_time, trade, current_rate, side, context):
        self._note(
            "custom_stop_loss", current_time, current_rate, getattr(context, "name", str(context))
        )
        return None

    async def custom_take_profit(self, current_time, trade, current_rate, side, context):
        self._note(
            "custom_take_profit", current_time, current_rate, getattr(context, "name", str(context))
        )
        return None

    async def adjust_trade_position(
        self,
        current_time,
        trade,
        current_rate,
        current_profit,
        min_stake=None,
        max_stake=None,
        **kwargs,
    ):
        self._note("adjust_trade_position", current_time, current_rate)
        return None

    async def custom_exit(self, current_time, pair, trade, current_rate):
        self._note("custom_exit", current_time, current_rate)
        return False


@pytest.mark.parametrize("entry", ["signal", "breakout", "grid", "lead"])
async def test_management_callbacks_are_asked_when_and_at_what_the_backtest_asks_them(
    entry,
) -> None:
    """One strategy, two modes, the same management calls: name, clock and price.

    `custom_stop_loss`, `custom_take_profit`, `adjust_trade_position` and
    `custom_exit` are asked at the same moments and the same prices by the live
    driver as by the backtest over the same candles -- for the crossover entry,
    a breakout entry target and a grid entry alike.
    """

    frame = candles()
    # ``lead`` is the signal entry decided a few seconds ahead of the close
    # and filled before it: the entry candle is managed once, on the bar that
    # signalled it, and the close a moment later finds that done.
    _ManagementParityStrategy.entry = "signal" if entry == "lead" else entry
    driving = (
        {"entry_lead_seconds": 5.0, "tick_offsets": (1.0, STEP.total_seconds() - 3.0)}
        if entry == "lead"
        else {}
    )

    _ManagementParityStrategy.calls = []
    await _backtester(frame, _ManagementParityStrategy).run_async()
    simulated = list(_ManagementParityStrategy.calls)

    _ManagementParityStrategy.calls = []
    await _drive(frame=frame, strategy_type=_ManagementParityStrategy, **driving)
    live = list(_ManagementParityStrategy.calls)

    assert simulated, "the simulation held a position and managed it"
    if entry != "lead":
        assert live == simulated
        return
    # The same callbacks, at the same clock, in the same order and number:
    # the entry candle is managed once, not once in the window and again at
    # the close it was ahead of. Its price is the early fill's -- the price a
    # few seconds before the boundary -- where the backtest, which cannot
    # fill early, has the next open; every later candle manages at the same
    # price in both.
    assert [(name, at, context) for name, at, _, context in live] == [
        (name, at, context) for name, at, _, context in simulated
    ]
    entered_at = {at for _, at, _, context in simulated if context == "INITIAL_ENTRY"}
    assert [rate for _, at, rate, _ in live if at not in entered_at] == [
        rate for _, at, rate, _ in simulated if at not in entered_at
    ]


class _TrimmingStrategy(_TargetedStrategy):
    """Asks to trim the position on every candle; a decrease a venue may refuse."""

    position_adjustment_enable = True

    async def custom_stop_loss(self, current_time, trade, current_rate, side, context):
        return None

    async def adjust_trade_position(
        self, current_time, trade, current_rate, current_profit, min_stake=None, max_stake=None
    ):
        return -50.0


def _settled(intent, *, status: ExecutionStatus, filled: float = 0.0, sequence: int = 2):
    from ohlryn.live import ExecutionOrderSnapshot

    return ExecutionOrderSnapshot(
        client_order_id=intent.client_order_id,
        order_id=None if status is ExecutionStatus.REJECTED else "venue-1",
        symbol=intent.symbol,
        side=intent.side,
        order_type=intent.order_type,
        amount=intent.amount,
        price=intent.price,
        reduce_only=intent.reduce_only,
        role=intent.role,
        strategy_id=intent.strategy_id,
        status=status,
        cumulative_filled_quantity=filled,
        cumulative_filled_quote=filled * 100.0,
        average_fill_price=100.0 if filled else 0.0,
        created_at=EPOCH,
        updated_at=EPOCH,
        deadline=EPOCH,
        cancel_requested_at=None,
        last_fill_at=None,
        event_sequence=sequence,
        logical_risk=intent.logical_risk,
        tag=intent.tag,
    )


async def test_a_decrease_the_venue_refused_is_asked_for_again_in_the_same_candle_three_times() -> (
    None
):
    """A management callback's decrease is retried on its result, bounded per candle."""

    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _RestingBook()
    ledger = await _holding(frame)
    driver = await _started(venue, frame, book, strategy_type=_TrimmingStrategy)
    _size_against(driver, 10_000.0)
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    (trim,) = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    assert trim.intent.side is OrderSide.SELL
    assert trim.intent.logical_risk is StrategyRisk.INCREASE or True  # a trim is a decrease
    assert trim.intent.logical_risk is StrategyRisk.DECREASE
    placed = [trim.intent.client_order_id]

    latest = trim.intent
    for attempt in range(1, 4):
        book.rest((SubmitOrder(latest),))
        book.terminal(latest.client_order_id, ExecutionStatus.REJECTED)
        refused = _settled(latest, status=ExecutionStatus.REJECTED)
        commands = await driver.on_order_settled(
            _context(venue, book, now + timedelta(seconds=attempt), ledger=ledger), refused
        )
        (again,) = commands
        assert again.intent.side is OrderSide.SELL
        assert again.intent.logical_risk is StrategyRisk.DECREASE
        assert again.intent.client_order_id not in placed, (
            "a retry is a new attempt, not the same id"
        )
        placed.append(again.intent.client_order_id)
        latest = again.intent

    # The fourth refusal in the same candle is not asked again.
    book.rest((SubmitOrder(latest),))
    book.terminal(latest.client_order_id, ExecutionStatus.REJECTED)
    assert (
        await driver.on_order_settled(
            _context(venue, book, now + timedelta(seconds=9), ledger=ledger),
            _settled(latest, status=ExecutionStatus.REJECTED),
        )
        == ()
    )


class _TimedTrimmingStrategy(_TrimmingStrategy):
    """Trims every candle and records the clock each ask came with."""

    asked_at: list[str] = []

    async def adjust_trade_position(
        self, current_time, trade, current_rate, current_profit, min_stake=None, max_stake=None
    ):
        type(self).asked_at.append(current_time.isoformat())
        return -50.0


async def test_a_decrease_asked_again_is_asked_at_the_clock_the_first_ask_had() -> None:
    """The retry is the same question: the next bar's open of the candle that asked, not now."""

    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _RestingBook()
    ledger = await _holding(frame)
    _TimedTrimmingStrategy.asked_at = []
    driver = await _started(venue, frame, book, strategy_type=_TimedTrimmingStrategy)
    _size_against(driver, 10_000.0)
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    (trim,) = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    book.rest((SubmitOrder(trim.intent),))
    book.terminal(trim.intent.client_order_id, ExecutionStatus.REJECTED)

    (again,) = await driver.on_order_settled(
        _context(venue, book, now + timedelta(seconds=7), ledger=ledger),
        _settled(trim.intent, status=ExecutionStatus.REJECTED),
    )

    assert again.intent.logical_risk is StrategyRisk.DECREASE
    first, retried = _TimedTrimmingStrategy.asked_at
    assert first == frame.index[_EXIT_CANDLE].to_pydatetime().isoformat()
    assert retried == first


class _FlipFlopStrategy(_TrimmingStrategy):
    """Trims when first asked, and wants to add when asked again."""

    asks = 0

    async def adjust_trade_position(
        self, current_time, trade, current_rate, current_profit, min_stake=None, max_stake=None
    ):
        type(self).asks += 1
        return -50.0 if type(self).asks == 1 else 50.0


async def test_a_decrease_asked_again_does_not_send_the_increase_it_answers_with() -> None:
    """A retry is for the decrease the venue did not take; an increase waits for the next candle."""

    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _RestingBook()
    ledger = await _holding(frame)
    _FlipFlopStrategy.asks = 0
    driver = await _started(venue, frame, book, strategy_type=_FlipFlopStrategy)
    _size_against(driver, 10_000.0)
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    (trim,) = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    assert trim.intent.logical_risk is StrategyRisk.DECREASE
    book.rest((SubmitOrder(trim.intent),))
    book.terminal(trim.intent.client_order_id, ExecutionStatus.REJECTED)

    commands = await driver.on_order_settled(
        _context(venue, book, now + timedelta(seconds=1), ledger=ledger),
        _settled(trim.intent, status=ExecutionStatus.REJECTED),
    )

    assert _FlipFlopStrategy.asks == 2, "the callback was asked again"
    assert not any(
        isinstance(command, SubmitOrder) and command.intent.logical_risk is StrategyRisk.INCREASE
        for command in commands
    )


async def test_a_decrease_that_rested_and_expired_unfilled_waits_for_the_next_candle() -> None:
    """A resting decrease that expired untouched is left to the next close.

    Refused, filled in part, or a market decrease that ended with nothing
    filled is asked again; one that rested at its price and was never reached
    is not -- the next close asks afresh with its own bar.
    """

    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _RestingBook()
    ledger = await _holding(frame)
    driver = await _started(venue, frame, book, strategy_type=_TrimmingStrategy)
    _size_against(driver, 10_000.0)
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    (trim,) = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    book.rest((SubmitOrder(trim.intent),))
    book.terminal(trim.intent.client_order_id, ExecutionStatus.EXPIRED)

    rested = replace(_settled(trim.intent, status=ExecutionStatus.EXPIRED), rests=True)
    assert (
        await driver.on_order_settled(
            _context(venue, book, now + timedelta(seconds=1), ledger=ledger), rested
        )
        == ()
    )


async def test_a_market_decrease_that_ended_unfilled_is_asked_for_again() -> None:
    """A market decrease the venue let expire with nothing filled is one it did not take."""

    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _RestingBook()
    ledger = await _holding(frame)
    driver = await _started(venue, frame, book, strategy_type=_TrimmingStrategy)
    _size_against(driver, 10_000.0)
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    (trim,) = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    book.rest((SubmitOrder(trim.intent),))
    book.terminal(trim.intent.client_order_id, ExecutionStatus.EXPIRED)

    (again,) = await driver.on_order_settled(
        _context(venue, book, now + timedelta(seconds=1), ledger=ledger),
        _settled(trim.intent, status=ExecutionStatus.EXPIRED),
    )
    assert again.intent.logical_risk is StrategyRisk.DECREASE
    assert again.intent.client_order_id != trim.intent.client_order_id


async def test_a_portfolio_protection_pass_is_not_halted_by_a_stop_that_only_moved() -> None:
    """Only an order that leaves the position interrupts a portfolio target.

    The portfolio path had the same shape as the candle close before #397: any
    answer from the stop -- the old venue order withdrawn, a new one sized --
    halted the target and returned, so a break-even move read as a close.
    """

    from unittest.mock import AsyncMock

    frame = candles()
    venue = ReplayVenue(frame)
    book = _RestingBook()
    ledger = await _holding(frame)
    _ExitingStoppedStrategy.stop_at = 90.0
    driver = await _started(
        venue, frame, book, strategy_type=_ExitingStoppedStrategy, stop_loss_placement="venue"
    )
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    (placed,) = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    book.rest((placed,))
    halted = AsyncMock()
    driver._portfolio.halt = halted
    try:
        _ExitingStoppedStrategy.stop_at = 95.0
        now = venue.now = now + STEP
        driver._now = now

        commands = await driver._portfolio_protection(
            _context(venue, book, now, ledger=ledger), target=object()
        )

        assert [type(command).__name__ for command in commands] == ["CancelOrder"]
        halted.assert_not_awaited()
    finally:
        _ExitingStoppedStrategy.stop_at = 90.0


async def test_an_increase_the_venue_refused_waits_for_the_next_candle() -> None:
    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _RestingBook()
    ledger = await _holding(frame)
    _ScalingStrategy.add_stake = 100.0
    _ScalingStrategy.max_position_adjustments = None
    driver = await _started(venue, frame, book, strategy_type=_ScalingStrategy)
    _size_against(driver, 10_000.0)
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    (add,) = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    assert add.intent.logical_risk is StrategyRisk.INCREASE
    book.rest((add,))
    book.terminal(add.intent.client_order_id, ExecutionStatus.REJECTED)

    assert (
        await driver.on_order_settled(
            _context(venue, book, now + timedelta(seconds=1), ledger=ledger),
            _settled(add.intent, status=ExecutionStatus.REJECTED),
        )
        == ()
    )


class _TrimThenExitStrategy(_TrimmingStrategy):
    """Trims on every candle and, asked after that, wants out."""

    async def custom_exit(self, current_time, pair, trade, current_rate):
        return True


async def test_a_resize_placed_at_the_close_asks_the_exit_again_once_it_settles() -> None:
    """The exits of a candle whose resize was placed are asked once that resize has settled.

    The backtest resizes and exits on one candle; the live close places the
    resize and stops, because the position it would ask the exit about is
    about to change. Nothing asked again -- the next close was the next
    candle's. The settlement is what asks: the driver names now as its next
    decision, and the runner brings the close forward.
    """

    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _RestingBook()
    ledger = await _holding(frame)
    driver = await _started(venue, frame, book, strategy_type=_TrimThenExitStrategy)
    _size_against(driver, 10_000.0)
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)

    (trim,) = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    assert trim.intent.logical_risk is StrategyRisk.DECREASE
    # Nothing is asked again while the resize is working: not before the next close.
    assert driver.next_decision_at(_context(venue, book, now, ledger=ledger), now) >= now + STEP
    book.rest((trim,))

    book.terminal(
        trim.intent.client_order_id,
        ExecutionStatus.FILLED,
        cumulative_filled_quantity=trim.intent.amount,
    )
    settled_at = now + timedelta(seconds=1)
    await driver.on_order_settled(
        _context(venue, book, settled_at, ledger=ledger),
        _settled(trim.intent, status=ExecutionStatus.FILLED, filled=trim.intent.amount),
    )
    # The resize has settled: the same candle's close is wanted now.
    assert driver.next_decision_at(
        _context(venue, book, settled_at, ledger=ledger), settled_at
    ) == (settled_at)

    (exited,) = await driver.on_candle_close(
        _context(venue, book, settled_at + timedelta(seconds=1), ledger=ledger)
    )
    assert exited.intent.role is not ExecutionOrderRole.PROTECTIVE
    assert exited.intent.logical_risk is StrategyRisk.DECREASE
    assert exited.intent.side is OrderSide.SELL
    # Once: the candle is not wanted again until the next one closes.
    assert (
        driver.next_decision_at(
            _context(venue, book, settled_at + timedelta(seconds=2), ledger=ledger),
            settled_at + timedelta(seconds=2),
        )
        >= now + STEP
    )


async def test_a_decision_deferred_behind_a_working_order_is_asked_again_when_it_settles() -> None:
    """A candle left undecided behind a working order is decided when that order ends.

    The deferral always said the signal would be looked at again when the
    order settled; nothing scheduled that look, so the candle waited for the
    next one. The settlement names now as the next decision instead.
    """

    frame = candles()
    venue = ReplayVenue(frame)
    book = _RestingBook()
    driver = await _started(venue, frame, book)
    opened = frame.index[_ENTRY_CANDLE].to_pydatetime()
    (entry,) = await driver.on_candle_close(_context(venue, book, opened + timedelta(seconds=1)))
    book.rest((entry,))

    later = opened + STEP + timedelta(seconds=1)
    venue.now = later
    # Still working at the next close: that candle is deferred, not decided.
    assert await driver.on_candle_close(_context(venue, book, later)) == ()
    assert driver.next_decision_at(_context(venue, book, later), later) >= later + STEP - timedelta(
        seconds=2
    )

    book.terminal(entry.intent.client_order_id, ExecutionStatus.CANCELED)
    settled_at = later + timedelta(seconds=1)
    await driver.on_order_settled(
        _context(venue, book, settled_at), _settled(entry.intent, status=ExecutionStatus.CANCELED)
    )

    assert driver.next_decision_at(_context(venue, book, settled_at), settled_at) == settled_at
    # And the candle is decided on that look, not left for the next one: the
    # candle that closed at ``later`` is the one that opened at ``opened``.
    await driver.on_candle_close(_context(venue, book, settled_at + timedelta(seconds=1)))
    assert driver._decided_through[PAIR] == opened


async def test_a_resize_and_exit_reached_behind_a_working_order_are_asked_once_it_settles() -> None:
    """Reached but not asked is still owed: the resize and the exit of the candle a
    working order held back are asked on the look its settlement brings.

    Found in review of the first cut: ``ask("adjust")`` recorded the callback
    as asked before the working order deferred it, so the look after the
    settlement skipped it, and the exit with it, until the next candle.
    """

    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _RestingBook()
    ledger = await _holding(frame)
    driver = await _started(venue, frame, book, strategy_type=_TrimThenExitStrategy)
    _size_against(driver, 10_000.0)
    now = frame.index[_EXIT_CANDLE - 1].to_pydatetime() + timedelta(seconds=1)
    (trim,) = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    book.rest((trim,))

    # The next candle closes while that resize is still working: nothing is
    # asked of the position, and the candle is owed its resize and its exit.
    later = venue.now = now + STEP
    assert await driver.on_candle_close(_context(venue, book, later, ledger=ledger)) == ()

    book.terminal(
        trim.intent.client_order_id,
        ExecutionStatus.FILLED,
        cumulative_filled_quantity=trim.intent.amount,
    )
    settled_at = later + timedelta(seconds=1)
    await driver.on_order_settled(
        _context(venue, book, settled_at, ledger=ledger),
        _settled(trim.intent, status=ExecutionStatus.FILLED, filled=trim.intent.amount),
    )
    assert driver.next_decision_at(
        _context(venue, book, settled_at, ledger=ledger), settled_at
    ) == (settled_at)

    # The look the settlement brings asks the resize first, as the backtest does.
    (again,) = await driver.on_candle_close(
        _context(venue, book, settled_at + timedelta(seconds=1), ledger=ledger)
    )
    assert again.intent.logical_risk is StrategyRisk.DECREASE
    assert again.intent.client_order_id != trim.intent.client_order_id
    book.rest((again,))
    book.terminal(
        again.intent.client_order_id,
        ExecutionStatus.FILLED,
        cumulative_filled_quantity=again.intent.amount,
    )
    settled_at = settled_at + timedelta(seconds=2)
    await driver.on_order_settled(
        _context(venue, book, settled_at, ledger=ledger),
        _settled(again.intent, status=ExecutionStatus.FILLED, filled=again.intent.amount),
    )
    # And the exit after it, still inside the same candle.
    (exited,) = await driver.on_candle_close(
        _context(venue, book, settled_at + timedelta(seconds=1), ledger=ledger)
    )
    assert exited.intent.role is not ExecutionOrderRole.PROTECTIVE
    assert exited.intent.side is OrderSide.SELL


async def test_a_close_asked_inside_the_lead_window_manages_the_closed_candle() -> None:
    """A held position is the closed candle's business, whichever moment asks.

    A close brought inside the lead window -- a retry, a settlement's look --
    manages the candle that has closed, at its clock, and leaves the candle
    being written to its own close. Only a fill the window itself placed is
    managed on the bar being written (`protect_position`).
    """

    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _RestingBook()
    ledger = await _holding(frame)
    _ManagementParityStrategy.entry = "signal"
    _ManagementParityStrategy.calls = []
    driver = await _started(
        venue, frame, book, strategy_type=_ManagementParityStrategy, entry_lead_seconds=5.0
    )
    opened = frame.index[_EXIT_CANDLE - 1].to_pydatetime()
    inside = venue.now = opened + STEP - timedelta(seconds=3)
    assert driver.lead_window_closing(inside) == opened + STEP

    await driver.on_candle_close(_context(venue, book, inside, ledger=ledger))

    asked_at = {at for _, at, _, _ in _ManagementParityStrategy.calls}
    # The candle that closed opened a step earlier; its callbacks are asked at
    # this candle's open, not at the next one's.
    assert asked_at == {opened.isoformat()}
    assert driver._asked_at_close[PAIR][0] == opened - STEP


async def _watching_breakout(*, placement: str, supported: bool = True, trigger: float = 200.0):
    from ohlryn.application.live import LiveStrategyDriver, StrategyDataRequirements

    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 100.0
    book = _RestingBook()
    ledger = LivePositionLedger(MemoryTradeStore())
    _QuoteRecoveryStrategy.trigger = trigger
    driver = LiveStrategyDriver(
        strategy_id=STRATEGY_ID,
        strategy_type=_QuoteRecoveryStrategy,
        params={},
        instrument_ids=(PAIR,),
        requirements=StrategyDataRequirements(
            primary_timeframe=TIMEFRAME, required_history_bars=len(frame)
        ),
        capital_weight=1_000.0,
        entry_target_placement=placement,
        conditional_orders_supported=supported,
    )
    venue.now = frame.index[-1].to_pydatetime()
    await driver.start(_context(venue, book, venue.now))
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    return driver, venue, book, ledger, now


async def test_a_local_entry_target_is_watched_and_entered_once_when_reached() -> None:
    driver, venue, book, ledger, now = await _watching_breakout(placement="local")

    decided = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    assert decided == ()
    assert PAIR in driver._entry_watch

    venue.price_override = 150.0
    assert await driver.watch_prices(_context(venue, book, now, ledger=ledger)) == ()
    # Inside the candle that asked for it -- its close has not come -- it still fires.
    venue.price_override = 250.0
    (entered,) = await driver.watch_prices(
        _context(venue, book, now + STEP - timedelta(seconds=5), ledger=ledger)
    )
    assert entered.intent.order_type is OrderType.MARKET
    assert entered.intent.side is OrderSide.BUY
    assert entered.intent.reference_price == 250.0
    assert PAIR not in driver._entry_watch
    # Once: the level is gone, and the decision id is the candle's.
    book.rest((entered,))
    assert await driver.watch_prices(_context(venue, book, now, ledger=ledger)) == ()
    assert entered.intent.client_order_id == decision_id(
        STRATEGY_ID, PAIR, "el", frame_close_of(now)
    )


async def test_a_local_entry_target_is_forgotten_when_its_candle_ends() -> None:
    driver, venue, book, ledger, now = await _watching_breakout(placement="local")
    await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    assert PAIR in driver._entry_watch

    _QuoteRecoveryStrategy.trigger = None  # the next candle wants nothing
    later = now + timedelta(hours=1)
    venue.now = later
    await driver.on_candle_close(_context(venue, book, later, ledger=ledger))

    assert PAIR not in driver._entry_watch


async def test_a_venue_entry_target_on_a_venue_without_conditional_orders_is_watched() -> None:
    driver, venue, book, ledger, now = await _watching_breakout(placement="venue", supported=False)

    assert driver.placement_summary()["entry_target"].startswith("local (venue holds")
    assert await driver.on_candle_close(_context(venue, book, now, ledger=ledger)) == ()
    assert PAIR in driver._entry_watch


def frame_close_of(now: datetime) -> datetime:
    """The closed candle a decision one second into a candle is filed under."""

    return now.replace(minute=0, second=0, microsecond=0) - STEP


class _ExitingLadderStrategy(_LadderStrategy):
    """Rests a ladder and wants out of the position that ladder opened."""

    async def custom_exit(self, current_time, pair, trade, current_rate):
        return True, "hold_limit"


async def test_a_resting_ladder_does_not_stop_its_own_position_from_leaving() -> None:
    """A grid holds its ladder open while it holds a position. That is the design.

    So the orders waiting to make the position bigger are always there, and a
    gate that refuses to decide anything while this strategy has an order
    working refuses to ever ask whether the position should be closed. The
    position is then held for as long as the ladder rests, which for a grid is
    until it fills or the position is gone -- and a hold limit measured in days
    is never read.
    """

    strategy_id = "grid-strategy-with-a-long-readable-identity"
    store = MemoryTradeStore()
    levels = [_level(1, 90.0), _level(2, 80.0)]
    submitted, book = await _tick_ladder(levels, strategy_id=strategy_id, store=store)
    # The ladder is where a grid keeps it: resting at the venue, not filled.
    book.rest(submitted)
    ledger = LivePositionLedger(store)
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=strategy_id,
        side=OrderSide.BUY,
        quantity=1.0,
        price=90.0,
        at=EPOCH,
        order_id="grid-fill",
        client_order_id=submitted[0].intent.client_order_id,
    )

    out, _ = await _tick_ladder(
        levels,
        book=book,
        strategy_id=strategy_id,
        store=store,
        strategy_type=_ExitingLadderStrategy,
    )

    assert [command.intent.logical_risk for command in out if isinstance(command, SubmitOrder)] == [
        StrategyRisk.DECREASE
    ]


class _TaggedExitLadderStrategy(_ExitingLadderStrategy):
    """Records the tag its exit order is asked with."""

    exit_tags: list[str | None] = []

    async def get_exit_order(self, current_time, trade, price, side, retry_count, tag):
        type(self).exit_tags.append(tag)
        return await super().get_exit_order(current_time, trade, price, side, retry_count, tag)


async def test_the_reason_custom_exit_gives_tags_the_exit_order() -> None:
    """``(True, "reason")`` names the exit, as a backtest records it.

    The live driver used to keep only the ``True`` and send the exit untagged,
    so the reason a strategy gave was in its backtest trades and nowhere in its
    live ones.
    """

    strategy_id = "grid-strategy-with-a-long-readable-identity"
    store = MemoryTradeStore()
    levels = [_level(1, 90.0), _level(2, 80.0)]
    submitted, book = await _tick_ladder(levels, strategy_id=strategy_id, store=store)
    book.rest(submitted)
    ledger = LivePositionLedger(store)
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=strategy_id,
        side=OrderSide.BUY,
        quantity=1.0,
        price=90.0,
        at=EPOCH,
        order_id="grid-fill",
        client_order_id=submitted[0].intent.client_order_id,
    )
    _TaggedExitLadderStrategy.exit_tags = []

    out, _ = await _tick_ladder(
        levels,
        book=book,
        strategy_id=strategy_id,
        store=store,
        strategy_type=_TaggedExitLadderStrategy,
    )

    (exit_order,) = [command for command in out if isinstance(command, SubmitOrder)]
    assert exit_order.intent.logical_risk is StrategyRisk.DECREASE
    assert exit_order.intent.tag == "hold_limit"
    assert _TaggedExitLadderStrategy.exit_tags == ["hold_limit"]


async def test_an_exit_already_working_is_not_asked_for_twice() -> None:
    """Narrowing the gate to resting orders must not open it to working ones.

    A resting order waits for the market; an order that does not rest waits for
    an answer, and asking again while it waits is asking for a second of the
    same thing. So the position that has an exit working is left alone even
    though its ladder is resting beside it.
    """

    strategy_id = "grid-strategy-with-a-long-readable-identity"
    store = MemoryTradeStore()
    levels = [_level(1, 90.0), _level(2, 80.0)]
    submitted, book = await _tick_ladder(levels, strategy_id=strategy_id, store=store)
    book.rest(submitted)
    ledger = LivePositionLedger(store)
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=strategy_id,
        side=OrderSide.BUY,
        quantity=1.0,
        price=90.0,
        at=EPOCH,
        order_id="grid-fill",
        client_order_id=submitted[0].intent.client_order_id,
    )
    # An exit this run already asked for, still unanswered. It does not rest.
    book.rest(
        (
            SubmitOrder(
                OrderIntent(
                    client_order_id="oh1_exit_already_working",
                    symbol=PAIR,
                    side=OrderSide.SELL,
                    order_type=OrderType.LIMIT,
                    amount=1.0,
                    price=95.0,
                    reduce_only=True,
                    strategy_id=strategy_id,
                    logical_risk=StrategyRisk.DECREASE,
                )
            ),
        )
    )

    out, _ = await _tick_ladder(
        levels,
        book=book,
        strategy_id=strategy_id,
        store=store,
        strategy_type=_ExitingLadderStrategy,
    )

    assert [
        command.intent.logical_risk for command in out if isinstance(command, SubmitOrder)
    ] == []


async def test_ordinary_strategy_requests_prices_even_before_it_holds_positions() -> None:
    frame = candles()
    driver = await _started(
        ReplayVenue(frame),
        frame,
        _AlwaysEmpty(),
        instruments=("AAA/USDT:USDT", "ZZZ/USDT:USDT"),
    )
    assert driver.price_instrument_ids == ("AAA/USDT:USDT", "ZZZ/USDT:USDT")


async def test_ranking_price_demand_tracks_selection_without_subscribing_the_universe() -> None:
    frame = candles()
    venue = ReplayVenue(frame)
    book = _AlwaysEmpty()
    strategy = type("_OneSelected", (_RankingStrategy,), {"max_open_trades": 1})
    driver = await _started(
        venue,
        frame,
        book,
        instruments=("AAA/USDT:USDT", "ZZZ/USDT:USDT"),
        strategy_type=strategy,
    )
    assert driver.price_instrument_ids == ()
    now = frame.index[_EXIT_CANDLE].to_pydatetime() + timedelta(seconds=1)
    await driver.on_candle_close(_context(venue, book, now))
    assert driver.price_instrument_ids == ("ZZZ/USDT:USDT",)


async def test_a_selection_saved_with_the_old_version_key_still_loads() -> None:
    from ohlryn.application.live.selection_state import (
        load_selection,
        save_selection,
        selection_state_key,
    )

    store = MemoryTradeStore()
    await save_selection(
        store,
        strategy_id=STRATEGY_ID,
        captured_at=EPOCH,
        candidates=[],
        selected=[],
        universe_snapshot_identity=None,
    )
    key = selection_state_key(STRATEGY_ID)
    written = await store.get_kv(key)
    assert "version" not in written
    await store.set_kv(key, {**written, "version": 1})
    assert await load_selection(store, strategy_id=STRATEGY_ID) is not None


async def test_a_market_entry_carries_the_price_it_was_decided_at() -> None:
    """체결 슬리피지의 기준은 주문을 결정할 때 본 가격이다. 계정을 따로 묻지 않는다."""

    frame = candles()
    venue = ReplayVenue(frame)
    venue.price_override = 123.0
    driver = await _started(venue, frame, _AlwaysEmpty(), strategy_type=_ShortStrategy)
    opened = frame.index[_ENTRY_CANDLE].to_pydatetime()

    (command,) = await driver.on_candle_close(
        _context(venue, _AlwaysEmpty(), opened + timedelta(seconds=1))
    )

    assert command.intent.order_type is OrderType.MARKET
    assert command.intent.price is None
    assert command.intent.reference_price == 123.0


async def test_sizing_uses_only_the_selected_wallet_even_when_both_coins_are_present():
    from ohlryn.live import AccountBalance

    class TwoWallets(ReplayVenue):
        balance_currency = "USDC"

        async def get_balance(self, *, retry_rate_limit: bool = True):
            return {
                asset: AccountBalance(
                    total_equity=cash, total=cash, free=cash, used=0, unrealized_pnl=0
                )
                for asset, cash in (("USDT", 1000.0), ("USDC", 40.0))
            }

    frame = candles()
    driver = await _started(
        TwoWallets(frame), frame, _AlwaysEmpty(), instruments=("EXAMPLE/USDC:USDC",)
    )
    observation = driver.capital_observation()
    assert observation["current_capital"] == pytest.approx(40 * observation["capital_weight"])


async def test_sizing_capital_is_the_wallet_share_and_equity_adds_unrealized_once() -> None:
    """기동 때 미실현이 있어도 자본은 지갑 잔고 몫이고, equity는 미실현을 한 번만 더한다.

    바탕값을 equity로 잡으면 get_capital에 기동 시점 미실현이 섞이고, get_equity는
    보유 포지션의 미실현을 두 번 센다.
    """

    from types import SimpleNamespace

    from ohlryn.live import AccountBalance

    class WalletVenue(ReplayVenue):
        async def get_balance(self, *, retry_rate_limit: bool = True):
            return {
                "USDT": AccountBalance(
                    total_equity=1.5, total=1.0, free=1.0, used=0.0, unrealized_pnl=0.5
                )
            }

    frame = candles()
    driver = await _started(WalletVenue(frame), frame, _AlwaysEmpty())
    weight = driver.capital_observation()["capital_weight"]

    assert driver._executor.get_capital() == pytest.approx(1.0 * weight)
    # The executor keeps the whole account, as the backtest's does.
    assert driver._executor.current_capital == pytest.approx(1.0)
    assert driver.capital_observation()["source"] == "account_wallet_times_weight"

    held = SimpleNamespace(calculate_unrealized_pnl=lambda price: 0.5 * weight)
    driver._executor.observe(PAIR, held)  # type: ignore[arg-type]
    driver._executor.mark({PAIR: 100.0})
    assert driver._executor.get_equity() == pytest.approx(1.5 * weight)


async def test_following_the_account_moves_the_sizing_capital_and_its_basis() -> None:
    frame = candles()
    driver = await _started(ReplayVenue(frame), frame, _AlwaysEmpty())
    weight = driver.capital_observation()["capital_weight"]
    at = datetime(2026, 10, 5, 1, 0, tzinfo=UTC)

    driver.follow_account(950.0, at=at)

    observed = driver.capital_observation()
    assert observed["current_capital"] == pytest.approx(950.0 * weight)
    assert observed["basis_at"] == at.isoformat()


async def test_an_entry_carries_the_account_it_was_sized_against() -> None:
    """진입은 그 순간 계정의 실현 자본·미실현·weight를 싣는다. 청산은 싣지 않는다."""

    from ohlryn.live import AccountBalance, EntryCapital

    class WalletVenue(ReplayVenue):
        async def get_balance(self, *, retry_rate_limit: bool = True):
            return {
                "USDT": AccountBalance(
                    total_equity=1.5, total=1.0, free=1.0, used=0.0, unrealized_pnl=0.5
                )
            }

    frame = candles()
    venue = WalletVenue(frame)
    driver = await _started(venue, frame, _AlwaysEmpty(), strategy_type=_ShortStrategy)
    weight = driver.capital_observation()["capital_weight"]
    opened = frame.index[_ENTRY_CANDLE].to_pydatetime()

    (entry,) = await driver.on_candle_close(
        _context(venue, _AlwaysEmpty(), opened + timedelta(seconds=1))
    )

    assert entry.intent.entry_capital == EntryCapital(
        account_capital=1.0, account_unrealized_pnl=0.5, weight=weight
    )

    (exit_,) = await _tick_with_target(price=130.0)
    assert exit_.intent.entry_capital is None


async def test_a_venue_target_takes_no_more_than_the_account_holds_against_a_manual_holding() -> (
    None
):
    """2026-10-13 PAXG, mirrored: a strategy 1.028 and the operator's own 0.002 the other way.

    The account holds 1.026. A reduce-only target for 1.028 is more than the
    venue can reduce -- Binance may refuse it, Bybit trims or cancels it -- so
    it is sent for 1.026; the strategy's next market close takes the rest.
    """

    driver, venue, book, ledger, now = await _venue_target_on(1.028, None)
    await ledger.adopt(PAIR, -0.002, price=110.0, at=now, client_order_id="adopt")

    (target,) = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))

    assert target.intent.order_type is OrderType.TAKE_PROFIT_MARKET
    assert target.intent.reduce_only
    assert target.intent.amount == pytest.approx(1.026)


async def test_a_venue_target_beside_a_same_side_manual_holding_takes_only_the_strategys() -> None:
    driver, venue, book, ledger, now = await _venue_target_on(1.0, None)
    await ledger.adopt(PAIR, 0.5, price=110.0, at=now, client_order_id="adopt")

    (target,) = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))

    assert target.intent.amount == pytest.approx(1.0)


async def test_a_resting_target_larger_than_the_account_allows_is_replaced_at_its_own_level() -> (
    None
):
    driver, venue, book, ledger, now = await _venue_target_on(1.028, None)
    (first,) = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    book.rest((first,))
    assert first.intent.amount == pytest.approx(1.028)
    # The operator registers 0.002 the other way while the target rests.
    await ledger.adopt(PAIR, -0.002, price=110.0, at=now, client_order_id="adopt")

    (withdrawn,) = await driver.on_candle_close(
        _context(venue, book, now + timedelta(seconds=1), ledger=ledger)
    )
    assert isinstance(withdrawn, CancelOrder)
    assert withdrawn.client_order_id == first.intent.client_order_id
    book.terminal(first.intent.client_order_id, ExecutionStatus.CANCELED)
    (replacement,) = await driver.on_candle_close(
        _context(venue, book, now + timedelta(seconds=2), ledger=ledger)
    )
    assert replacement.intent.price == first.intent.price
    assert replacement.intent.amount == pytest.approx(1.026)


async def test_a_target_cut_down_for_a_manual_holding_grows_back_once_it_is_released() -> None:
    driver, venue, book, ledger, now = await _venue_target_on(1.028, None)
    await ledger.adopt(PAIR, -0.002, price=110.0, at=now, client_order_id="adopt")
    (cut,) = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    book.rest((cut,))
    assert cut.intent.amount == pytest.approx(1.026)

    await ledger.release(PAIR, price=110.0, at=now, client_order_id="release")
    (withdrawn,) = await driver.on_candle_close(
        _context(venue, book, now + timedelta(seconds=1), ledger=ledger)
    )
    assert isinstance(withdrawn, CancelOrder)
    assert withdrawn.client_order_id == cut.intent.client_order_id
    book.terminal(cut.intent.client_order_id, ExecutionStatus.CANCELED)
    (whole,) = await driver.on_candle_close(
        _context(venue, book, now + timedelta(seconds=2), ledger=ledger)
    )
    assert whole.intent.amount == pytest.approx(1.028)


async def test_a_target_offset_entirely_by_another_owner_is_withdrawn_and_not_reported(
    caplog,
) -> None:
    """Nothing is left for a reduce-only order to reduce; that is no venue minimum."""

    driver, venue, book, ledger, now = await _venue_target_on(1.0, None)
    (first,) = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    book.rest((first,))
    await ledger.adopt(PAIR, -1.0, price=110.0, at=now, client_order_id="adopt")

    with caplog.at_level("ERROR"):
        (withdrawn,) = await driver.on_candle_close(
            _context(venue, book, now + timedelta(seconds=1), ledger=ledger)
        )
        book.terminal(first.intent.client_order_id, ExecutionStatus.CANCELED)
        after = await driver.on_candle_close(
            _context(venue, book, now + timedelta(seconds=2), ledger=ledger)
        )

    assert isinstance(withdrawn, CancelOrder)
    assert after == ()
    assert not [record for record in caplog.records if "unprotected" in record.message]
    position = ledger.position(PAIR, STRATEGY_ID)
    assert position.get_custom_data("live_venue_protection_shortfall:vtp") is None


async def test_a_target_that_was_never_cut_down_keeps_its_size_when_the_position_grows() -> None:
    """An add at the same target level leaves the resting target as it always did."""

    driver, venue, book, ledger, now = await _venue_target_on(1.0, None)
    (first,) = await driver.on_candle_close(_context(venue, book, now, ledger=ledger))
    book.rest((first,))
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id=STRATEGY_ID,
        side=OrderSide.BUY,
        quantity=0.5,
        price=100.0,
        at=now,
        order_id="add",
        client_order_id="add",
    )

    assert (
        await driver.on_candle_close(
            _context(venue, book, now + timedelta(seconds=1), ledger=ledger)
        )
        == ()
    )


async def test_the_signal_state_says_what_the_last_candle_asked_and_what_came_of_it() -> None:
    """Read off the decision and its order, never guessed: unknown until a candle is decided."""

    frame = candles()
    venue = ReplayVenue(frame)
    book = _RestingBook()
    driver = await _started(venue, frame, book, strategy_type=_ShortStrategy)
    opened = frame.index[_ENTRY_CANDLE].to_pydatetime()
    context = _context(venue, book, opened + timedelta(seconds=1))

    assert driver.signal_observation(context, PAIR)["state"] == "unknown"
    (entry,) = await driver.on_candle_close(context)
    state = driver.signal_observation(context, PAIR)
    assert (state["state"], state["decision"], state["result"]) == ("known", "short", "not_sent")
    assert state["next_decision_at"] is not None

    driver.note_held(entry.intent.client_order_id, "entry_block")
    assert driver.signal_observation(context, PAIR)["result"] == "held"
    assert driver.signal_observation(context, PAIR)["reason"] == "entry_block"

    book.rest((entry,))
    assert driver.signal_observation(context, PAIR)["result"] == "working"
    book.partial_fill(entry.intent.client_order_id, 0.5)
    assert driver.signal_observation(context, PAIR)["result"] == "filled"


async def test_a_resting_entry_shows_its_plan_until_its_candle_ends() -> None:
    """A breakout's level: the side, the price it waits for, and until when."""

    frame = candles()
    venue = ReplayVenue(frame)
    book = _RestingBook()
    driver = await _started(venue, frame, book, strategy_type=_ShortStrategy)
    opened = frame.index[_ENTRY_CANDLE].to_pydatetime()
    context = _context(venue, book, opened + timedelta(seconds=1))
    (entry,) = await driver.on_candle_close(context)
    planned = replace(entry.intent, order_type=OrderType.STOP_MARKET, price=95.0, rests=True)
    driver._record_signal(
        PAIR,
        {"enter_long": 0, "enter_short": 1},
        None,
        driver._signals[PAIR]["closed_at"],
        (SubmitOrder(planned),),
    )
    book.rest((SubmitOrder(planned),))

    state = driver.signal_observation(context, PAIR)

    assert state["result"] == "working"
    assert state["plan"]["side"] == "short" and state["plan"]["price"] == 95.0
    assert state["plan"]["valid_until"] == state["next_decision_at"]

"""How long a tick waits on the venue before it can decide.

A decision taken in the entry lead window has seconds to reach the venue before
the candle closes. Reading every instrument's candles one after another spent
them: seven instruments and three timeframes are twenty-one round trips, each
waiting for the one before it.
"""

import asyncio
from datetime import timedelta

from _live_driver_fixtures import (
    CLOSES,
    TIMEFRAME,
    CrossoverStrategy,
    MemoryEventSink,
    MemoryRepository,
    MemoryTradeStore,
    ReplayVenue,
    candles,
)

from ohlryn.application.live import (
    LiveContext,
    LiveOrderBook,
    LiveStrategyDriver,
    StrategyDataRequirements,
    SubmitOrder,
)
from ohlryn.application.live.position_ledger import LivePositionLedger
from ohlryn.live import LiveExecutionCoordinator

INSTRUMENTS = tuple(f"C{index}/USDT:USDT" for index in range(7))
INFORMATIVE = ("2h", "4h")
LEAD = 5.0


def _frame():
    """Sixteen hourly candles, so the last one closes on a 2h and a 4h boundary too."""

    return candles(CLOSES[:16])


class _AlwaysEntering(CrossoverStrategy):
    async def calculate_entry_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["enter_long"] = 1
        return frame

    async def calculate_exit_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["exit_long"] = 0
        return frame


class _RoundTripVenue(ReplayVenue):
    """A candle read that takes a turn of the event loop, as a network call does."""

    def __init__(self, frame, *, failing=()) -> None:
        super().__init__(frame, series=INFORMATIVE)
        self.failing = frozenset(failing)
        self.in_flight = 0
        self.most_in_flight = 0
        self.reads: list[tuple[str, str]] = []

    async def fetch_ohlcv(self, symbol, timeframe, limit=1000, since=None):
        self.in_flight += 1
        self.most_in_flight = max(self.most_in_flight, self.in_flight)
        try:
            await asyncio.sleep(0)
            self.reads.append((symbol, timeframe))
            if symbol in self.failing:
                raise TimeoutError(f"the candle endpoint did not answer for {symbol}")
            return await super().fetch_ohlcv(symbol, timeframe, limit, since)
        finally:
            self.in_flight -= 1


async def _lead_tick(venue: _RoundTripVenue):
    """Start, then tick two seconds before the last candle closes."""

    frame = _frame()
    store = MemoryTradeStore()
    coordinator = LiveExecutionCoordinator(venue, MemoryRepository(), MemoryEventSink())

    def context(now):
        return LiveContext(
            now=now,
            market=venue,
            order_book=LiveOrderBook(coordinator),
            orders_enabled=True,
            store=store,
            ledger=LivePositionLedger(store),
        )

    driver = LiveStrategyDriver(
        strategy_id="leading",
        strategy_type=_AlwaysEntering,
        params={},
        instrument_ids=INSTRUMENTS,
        requirements=StrategyDataRequirements(
            primary_timeframe=TIMEFRAME,
            informative_timeframes=INFORMATIVE,
            required_history_bars=4,
        ),
        capital_weight=1_000.0,
        entry_lead_seconds=LEAD,
    )
    venue.now = frame.index[-1].to_pydatetime() + timedelta(seconds=1)
    venue.failing, failing = frozenset(), venue.failing
    await driver.start(context(venue.now))
    venue.failing = failing
    venue.reads.clear()
    venue.most_in_flight = 0
    now = frame.index[-1].to_pydatetime() + timedelta(hours=1, seconds=-2)
    venue.now = now
    return await driver.on_lead(context(now))


def _entered(commands) -> set[str]:
    return {command.intent.symbol for command in commands if isinstance(command, SubmitOrder)}


async def test_a_lead_tick_reads_its_instruments_side_by_side() -> None:
    venue = _RoundTripVenue(_frame())

    commands = await _lead_tick(venue)

    assert _entered(commands) == set(INSTRUMENTS)
    # Each series asked for once in the tick, not once ahead and again per instrument.
    assert sorted(venue.reads) == sorted(
        (symbol, timeframe) for symbol in INSTRUMENTS for timeframe in (TIMEFRAME, *INFORMATIVE)
    )
    assert venue.most_in_flight > 1
    # Bounded, so the venue's weight count comes back before many more go out.
    assert venue.most_in_flight <= 8


async def test_one_instrument_that_cannot_be_read_costs_only_its_own_decision() -> None:
    venue = _RoundTripVenue(_frame(), failing=(INSTRUMENTS[3],))

    commands = await _lead_tick(venue)

    assert _entered(commands) == set(INSTRUMENTS) - {INSTRUMENTS[3]}

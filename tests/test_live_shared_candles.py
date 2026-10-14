"""One live run reads each candle series once, however many strategies read it.

Every driven strategy used to own its candle provider, so two strategies on the
same instrument and timeframe asked the venue for the same bars, held two
copies of them and judged their freshness apart. The run now keeps one copy of
each series and its strategies read that copy -- each through a snapshot of its
own, fixed when its reads for the tick end, so a strategy that is still
deciding is never handed bars another strategy fetched after it looked.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import pytest
from _live_driver_fixtures import (
    CLOSES,
    CrossoverStrategy,
    MemoryEventSink,
    MemoryRepository,
    MemoryTradeStore,
    ReplayVenue,
    candles,
)
from test_live_strategy_driver import _catalog_entry

from ohlryn.application.live import (
    LiveContext,
    LiveOrderBook,
    LiveStrategyDriver,
    StrategyDataRequirements,
    SubmitOrder,
)
from ohlryn.application.live.candle_cache import LiveCandleCache
from ohlryn.application.live.position_ledger import LivePositionLedger
from ohlryn.application.live.shared_config import InstrumentUniverse
from ohlryn.live import InstrumentCatalogSnapshot, LiveExecutionCoordinator

HOUR = timedelta(hours=1)
INFORMATIVE = ("2h", "4h")
LEAD = 5.0


class _AlwaysEntering(CrossoverStrategy):
    async def calculate_entry_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["enter_long"] = 1
        return frame

    async def calculate_exit_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["exit_long"] = 0
        return frame


class _Venue(ReplayVenue):
    """A replay venue whose candle reads can be held, failed, revised and counted."""

    def __init__(self, frame: pd.DataFrame, **options) -> None:
        options.setdefault("series", INFORMATIVE)
        super().__init__(frame, **options)
        self.reads: list[tuple[str, str]] = []
        self.limits: list[tuple[str, str, int]] = []
        self.failing: set[str] = set()
        self.gate: asyncio.Event | None = None
        self.waiting = 0
        self.completed = 0
        self.in_flight = 0
        self.most_in_flight = 0
        #: Added to the close of the newest closed candle, by timeframe label:
        #: a venue restating a bar shortly after it closed.
        self.revisions: dict[str, float] = {}

    async def fetch_ohlcv(self, symbol, timeframe, limit=1000, since=None):
        self.in_flight += 1
        self.most_in_flight = max(self.most_in_flight, self.in_flight)
        try:
            self.reads.append((symbol, timeframe))
            self.limits.append((symbol, timeframe, limit))
            if self.gate is not None:
                self.waiting += 1
                await self.gate.wait()
            await asyncio.sleep(0)
            if symbol in self.failing:
                raise TimeoutError(f"the candle endpoint did not answer for {symbol}")
            page = await super().fetch_ohlcv(symbol, timeframe, 100_000)
            if since is not None:
                page = page[page.index >= pd.Timestamp(since)]
                page = page.head(limit)
            else:
                page = page.tail(limit)
            revision = self.revisions.get(timeframe)
            if revision is not None and len(page) >= 2:
                page = page.copy()
                row = page.index[-2]
                page.loc[row, "close"] += revision
                page.loc[row, "high"] = max(page.loc[row, "high"], page.loc[row, "close"])
                page.loc[row, "low"] = min(page.loc[row, "low"], page.loc[row, "close"])
            self.completed += 1
            return page
        finally:
            self.in_flight -= 1


def _requirements(history: int = 4, informative=INFORMATIVE) -> StrategyDataRequirements:
    return StrategyDataRequirements(
        primary_timeframe="1h",
        informative_timeframes=informative,
        required_history_bars=history,
    )


def _driver(
    strategy_id: str,
    cache: LiveCandleCache | None,
    instruments,
    *,
    lead: float = 0.0,
    strategy_type=CrossoverStrategy,
    requirements: StrategyDataRequirements | None = None,
) -> LiveStrategyDriver:
    return LiveStrategyDriver(
        strategy_id=strategy_id,
        strategy_type=strategy_type,
        params={},
        instrument_ids=tuple(instruments),
        requirements=requirements or _requirements(),
        capital_weight=1_000.0,
        entry_lead_seconds=lead,
        candle_cache=cache,
    )


class _Run:
    """The pieces one runner hands every strategy it ticks."""

    def __init__(self, venue: _Venue) -> None:
        self.venue = venue
        self.store = MemoryTradeStore()
        self.coordinator = LiveExecutionCoordinator(venue, MemoryRepository(), MemoryEventSink())

    def context(self, now: datetime) -> LiveContext:
        self.venue.now = now
        return LiveContext(
            now=now,
            market=self.venue,
            order_book=LiveOrderBook(self.coordinator),
            orders_enabled=True,
            store=self.store,
            ledger=LivePositionLedger(self.store),
        )

    async def start(self, *drivers: LiveStrategyDriver, now: datetime) -> None:
        context = self.context(now)
        for driver in drivers:
            await driver.start(context)
        self.venue.reads.clear()
        self.venue.limits.clear()
        self.venue.completed = 0
        self.venue.most_in_flight = 0


async def _ask(driver: LiveStrategyDriver, context: LiveContext):
    """The door the runner uses at this moment: the lead inside its window, the close otherwise."""

    if driver.lead_window_closing(context.now) is not None:
        return await driver.on_lead(context)
    return await driver.on_candle_close(context)


async def _turns(count: int = 20) -> None:
    for _ in range(count):
        await asyncio.sleep(0)


def _sixteen_hours() -> pd.DataFrame:
    """Sixteen hourly candles, so the last one closes on a 2h and a 4h boundary too."""

    return candles(CLOSES[:16])


def _close_of(frame: pd.DataFrame) -> datetime:
    return frame.index[-1].to_pydatetime() + HOUR


def _entered(commands) -> set[str]:
    return {command.intent.symbol for command in commands if isinstance(command, SubmitOrder)}


PAIRS = ("A/USDT:USDT", "B/USDT:USDT", "C/USDT:USDT")


async def test_two_strategies_asking_for_one_series_at_once_send_one_request() -> None:
    frame = _sixteen_hours()
    venue = _Venue(frame)
    run = _Run(venue)
    cache = LiveCandleCache()
    first, second = _driver("first", cache, PAIRS), _driver("second", cache, PAIRS)
    await run.start(first, second, now=frame.index[-1].to_pydatetime() + timedelta(minutes=1))

    venue.gate = asyncio.Event()
    context = run.context(_close_of(frame) + timedelta(seconds=1))
    ticks = [asyncio.create_task(_ask(driver, context)) for driver in (first, second)]
    await _turns()
    venue.gate.set()
    await asyncio.gather(*ticks)

    assert Counter(venue.reads) == Counter(
        (pair, label) for pair in PAIRS for label in ("1h", *INFORMATIVE)
    )


async def test_a_series_read_this_tick_is_not_read_again_for_another_strategy() -> None:
    frame = _sixteen_hours()
    venue = _Venue(frame)
    run = _Run(venue)
    cache = LiveCandleCache()
    first, second = _driver("first", cache, PAIRS), _driver("second", cache, PAIRS[1:])
    await run.start(first, second, now=frame.index[-1].to_pydatetime() + timedelta(minutes=1))

    context = run.context(_close_of(frame) + timedelta(seconds=1))
    await _ask(first, context)
    await _ask(second, context)

    assert Counter(venue.reads) == Counter(
        (pair, label) for pair in PAIRS for label in ("1h", *INFORMATIVE)
    )


async def test_a_lead_window_still_reads_every_tick_once_for_every_strategy() -> None:
    frame = _sixteen_hours()
    venue = _Venue(frame)
    run = _Run(venue)
    cache = LiveCandleCache()
    first = _driver("first", cache, PAIRS, lead=LEAD)
    second = _driver("second", cache, PAIRS, lead=LEAD)
    await run.start(first, second, now=frame.index[-1].to_pydatetime() + timedelta(seconds=1))
    every_series = Counter((pair, label) for pair in PAIRS for label in ("1h", *INFORMATIVE))

    for seconds_left, ticks in ((3, 1), (2, 2)):
        context = run.context(_close_of(frame) - timedelta(seconds=seconds_left))
        await _ask(first, context)
        await _ask(second, context)
        assert Counter(venue.reads) == Counter(dict.fromkeys(every_series, ticks))


@pytest.mark.parametrize("side_by_side", [True, False])
async def test_strategies_with_different_leads_share_each_ticks_read(side_by_side: bool) -> None:
    """Seven seconds early and five: one read per tick, not one per strategy.

    Before the five-second window opens only the seven-second strategy wants the
    candle still forming; the other holds the candle before it and asks for
    nothing. Once both windows are open, the read made for the tick is both
    strategies'. Side by side the two asks meet in one read in flight; one after
    the other, the second finds the tick's read already made.
    """

    frame = _sixteen_hours()
    venue = _Venue(frame)
    run = _Run(venue)
    cache = LiveCandleCache()
    seven = _driver("seven", cache, PAIRS, lead=7.0)
    five = _driver("five", cache, PAIRS, lead=5.0)
    await run.start(seven, five, now=frame.index[-1].to_pydatetime() + timedelta(seconds=1))
    every_series = Counter((pair, label) for pair in PAIRS for label in ("1h", *INFORMATIVE))

    # The tick a seven-second window opens with, one inside it, and the one the
    # five-second window opens with.
    for seconds_left, reads, five_reads_forming in ((7, 1, False), (6, 2, False), (5, 3, True)):
        context = run.context(_close_of(frame) - timedelta(seconds=seconds_left))
        if side_by_side:
            await asyncio.gather(_ask(seven, context), _ask(five, context))
        else:
            await _ask(seven, context)
            await _ask(five, context)

        assert Counter(venue.reads) == Counter(dict.fromkeys(every_series, reads))
        # Inside its own window the five-second strategy reads the candle about
        # to close, from the read this tick made; before it, the one that closed.
        newest = five._view.load_ohlcv_data(PAIRS[0], "1h").index[-1]
        assert newest == frame.index[-1 if five_reads_forming else -2]


async def test_a_deciding_strategy_reads_only_the_bars_it_received() -> None:
    """Another strategy's fetch lands in the shared copy, not in this one's snapshot."""

    frame = _sixteen_hours()
    venue = _Venue(frame)
    run = _Run(venue)
    cache = LiveCandleCache()
    # Only the second one is inside its lead window at the tick below, so only
    # it fetches there; the first holds what it read earlier in the candle.
    steady = _driver("steady", cache, PAIRS[:1])
    leading = _driver("leading", cache, PAIRS[:1], lead=LEAD)
    await run.start(steady, leading, now=frame.index[-1].to_pydatetime() + timedelta(seconds=1))
    context = run.context(_close_of(frame) - timedelta(seconds=3))
    await _ask(steady, context)
    view = steady._view
    before = {label: view.load_ohlcv_data(PAIRS[0], label) for label in ("1h", "2h")}

    venue.revisions = {"1h": 0.5, "2h": 0.5}
    await _ask(leading, context)

    restated = before["2h"].index[-1]
    revised = leading._view.load_ohlcv_data(PAIRS[0], "2h")
    assert revised.loc[restated, "close"] == before["2h"].loc[restated, "close"] + 0.5
    for label, frame_before in before.items():
        pd.testing.assert_frame_equal(view.load_ohlcv_data(PAIRS[0], label), frame_before)

    # Its own next look is a new receive step, and that one sees the restatement.
    await _ask(steady, run.context(_close_of(frame) - timedelta(seconds=2)))
    assert (
        view.load_ohlcv_data(PAIRS[0], "2h")["close"].iloc[-1]
        == before["2h"]["close"].iloc[-1] + 0.5
    )


class _ReadsAcross(CrossoverStrategy):
    """Reads another instrument's candles while deciding the first one."""

    seen: list[pd.Timestamp] = []

    async def calculate_indicators(self, pair, dataframe):
        if pair == PAIRS[0]:
            type(self).seen.append(self.dp.load_ohlcv_data(PAIRS[2], "1h").index[-1])
        return await super().calculate_indicators(pair, dataframe)


async def test_an_instrument_read_across_is_the_one_received_this_tick() -> None:
    frame = _sixteen_hours()
    venue = _Venue(frame, series=None)
    run = _Run(venue)
    driver = _driver(
        "across",
        LiveCandleCache(),
        PAIRS,
        strategy_type=_ReadsAcross,
        requirements=_requirements(4, ()),
    )
    # Started a candle earlier, so only this tick's read holds the newest candle.
    await run.start(driver, now=frame.index[-2].to_pydatetime() + timedelta(minutes=1))
    _ReadsAcross.seen.clear()

    await _ask(driver, run.context(_close_of(frame) + timedelta(seconds=1)))

    # Decided first, it reads the third instrument before that one's turn.
    assert _ReadsAcross.seen == [frame.index[-1]]


async def test_a_failed_shared_read_fails_every_waiter_and_is_retried_once_next_tick() -> None:
    frame = _sixteen_hours()
    venue = _Venue(frame)
    run = _Run(venue)
    cache = LiveCandleCache()
    drivers = [
        _driver(name, cache, PAIRS, lead=LEAD, strategy_type=_AlwaysEntering)
        for name in ("first", "second")
    ]
    await run.start(*drivers, now=frame.index[-1].to_pydatetime() + timedelta(seconds=1))

    venue.failing = {PAIRS[1]}
    venue.gate = asyncio.Event()
    context = run.context(_close_of(frame) - timedelta(seconds=3))
    ticks = [asyncio.create_task(_ask(driver, context)) for driver in drivers]
    await _turns()
    venue.gate.set()
    answers = await asyncio.gather(*ticks)

    assert [_entered(commands) for commands in answers] == [{PAIRS[0], PAIRS[2]}] * 2

    # Not remembered as an answer: the next tick asks again, once for both.
    venue.failing = set()
    venue.gate = None
    venue.reads.clear()
    context = run.context(_close_of(frame) - timedelta(seconds=2))
    answers = [await _ask(driver, context) for driver in drivers]

    assert all(PAIRS[1] in _entered(commands) for commands in answers)
    assert Counter(read for read in venue.reads if read[0] == PAIRS[1]) == Counter(
        (PAIRS[1], label) for label in ("1h", *INFORMATIVE)
    )


async def test_one_strategy_giving_up_does_not_cancel_the_read_another_waits_on() -> None:
    frame = _sixteen_hours()
    venue = _Venue(frame)
    run = _Run(venue)
    cache = LiveCandleCache()
    first = _driver("first", cache, PAIRS[:1], lead=LEAD, strategy_type=_AlwaysEntering)
    second = _driver("second", cache, PAIRS[:1], lead=LEAD, strategy_type=_AlwaysEntering)
    await run.start(first, second, now=frame.index[-1].to_pydatetime() + timedelta(seconds=1))

    venue.gate = asyncio.Event()
    context = run.context(_close_of(frame) - timedelta(seconds=3))
    abandoned = asyncio.create_task(_ask(first, context))
    waiting = asyncio.create_task(_ask(second, context))
    await _turns()
    abandoned.cancel()
    await _turns()
    venue.gate.set()

    assert _entered(await waiting) == {PAIRS[0]}
    with pytest.raises(asyncio.CancelledError):
        await abandoned
    assert venue.completed == len(venue.reads) == 1 + len(INFORMATIVE)


def _long_history(hours: int) -> pd.DataFrame:
    closes = list(100.0 + 5.0 * np.sin(np.arange(hours) / 7.0))
    return candles(closes)


async def _lengths(drivers, *, cache_for, frame, now) -> dict[str, int]:
    venue = _Venue(frame, series=None)
    run = _Run(venue)
    built = [_driver(name, cache_for(), PAIRS[:1], requirements=req) for name, req in drivers]
    await run.start(*built, now=now)
    context = run.context(now + timedelta(minutes=1))
    for driver in built:
        await _ask(driver, context)
    return {
        driver.strategy_id: len(driver._view.load_ohlcv_data(PAIRS[0], "1h")) for driver in built
    }


async def test_each_strategy_sees_the_history_it_would_have_read_alone() -> None:
    frame = _long_history(2_400)
    now = frame.index[-1].to_pydatetime() + timedelta(minutes=1)
    declared = [("short", _requirements(1_100, ())), ("long", _requirements(1_300, ()))]
    shared = LiveCandleCache()

    alone = await _lengths(declared, cache_for=lambda: None, frame=frame, now=now)
    together = await _lengths(declared, cache_for=lambda: shared, frame=frame, now=now)

    assert alone == {"short": 1_100, "long": 1_300}
    assert together == alone


def _catalog(*pairs: str, at: datetime) -> InstrumentCatalogSnapshot:
    return InstrumentCatalogSnapshot.from_entries(
        [
            _catalog_entry(pair, pair.split("/")[0] + "USDT", "USDT", "perpetual", "trading")
            for pair in pairs
        ],
        observed_at=at,
    )


async def test_a_strategy_letting_go_of_a_series_leaves_it_whole_for_the_others() -> None:
    frame = _long_history(1_600)
    venue = _Venue(frame, series=None)
    run = _Run(venue)
    cache = LiveCandleCache()
    rotating = _rotating(cache, _requirements(1_100, ()))
    staying = _driver("staying", cache, PAIRS[:1], requirements=_requirements(1_100, ()))
    now = frame.index[-2].to_pydatetime() + timedelta(minutes=1)
    rotating.resolve_instrument_universe(_catalog(PAIRS[0], at=now), now=now)
    await run.start(rotating, staying, now=now)
    held = len(staying._view.load_ohlcv_data(PAIRS[0], "1h"))

    later = now + timedelta(minutes=5)
    rotating.resolve_instrument_universe(_catalog(PAIRS[1], at=later), now=later)
    assert rotating.instrument_ids == (PAIRS[1],)
    await _ask(staying, run.context(now + HOUR))

    # Its next read is a refresh measured from what is still held, not the
    # whole window a series nobody held any more would be read with again.
    assert [limit for _, _, limit in venue.limits] == [3]
    assert len(staying._view.load_ohlcv_data(PAIRS[0], "1h")) == held + 1


def _rotating(cache: LiveCandleCache, requirements: StrategyDataRequirements) -> LiveStrategyDriver:
    return LiveStrategyDriver(
        strategy_id="rotating",
        strategy_type=CrossoverStrategy,
        params={},
        instrument_ids=(),
        instrument_universe=InstrumentUniverse(
            source="exchange",
            quote="USDT",
            contract="perpetual",
            status="trading",
            refresh_interval_seconds=300,
        ),
        requirements=requirements,
        capital_weight=1_000.0,
        candle_cache=cache,
    )


@pytest.mark.parametrize("joining_first", [False, True])
@pytest.mark.parametrize("joined", [PAIRS[:1], PAIRS[:2]])
async def test_a_strategy_joining_a_series_later_still_reads_its_whole_history(
    joining_first: bool, joined: tuple[str, ...]
) -> None:
    """Whichever strategy ticks first, and however many series its tick has due."""

    frame = _long_history(2_400)
    venue = _Venue(frame, series=None)
    run = _Run(venue)
    cache = LiveCandleCache()
    short = _driver("short", cache, PAIRS[:1], requirements=_requirements(1_100, ()))
    joining = _rotating(cache, _requirements(1_300, ()))
    now = frame.index[-2].to_pydatetime() + timedelta(minutes=1)
    joining.resolve_instrument_universe(_catalog(PAIRS[1], at=now), now=now)
    await run.start(short, joining, now=now)

    joining.resolve_instrument_universe(_catalog(*joined, at=now), now=now)
    context = run.context(now + HOUR)
    for driver in (joining, short) if joining_first else (short, joining):
        await _ask(driver, context)

    assert len(joining._view.load_ohlcv_data(PAIRS[0], "1h")) == 1_300
    assert len(short._view.load_ohlcv_data(PAIRS[0], "1h")) == 1_101


async def test_strategies_spelling_a_timeframe_differently_read_their_own_series() -> None:
    """``60m`` and ``1h`` are one duration and not necessarily one request."""

    class _Spelling(_Venue):
        async def fetch_ohlcv(self, symbol, timeframe, limit=1000, since=None):
            page = await super().fetch_ohlcv(
                symbol, "1h" if timeframe == "60m" else timeframe, limit, since
            )
            self.reads[-1] = (symbol, timeframe)
            return page

    frame = _sixteen_hours()
    venue = _Spelling(frame, series=None)
    run = _Run(venue)
    cache = LiveCandleCache()
    hourly = _driver("hourly", cache, PAIRS[:1], requirements=_requirements(4, ()))
    minutes = _driver(
        "minutes",
        cache,
        PAIRS[:1],
        requirements=StrategyDataRequirements(primary_timeframe="60m", required_history_bars=4),
    )
    await run.start(hourly, minutes, now=frame.index[-1].to_pydatetime() + timedelta(minutes=1))
    venue.reads.clear()
    context = run.context(_close_of(frame) + timedelta(seconds=1))
    await _ask(hourly, context)
    await _ask(minutes, context)

    assert sorted(venue.reads) == [(PAIRS[0], "1h"), (PAIRS[0], "60m")]


async def test_a_strategy_changing_the_frame_it_was_handed_changes_nothing_shared() -> None:
    frame = _sixteen_hours()
    venue = _Venue(frame)
    run = _Run(venue)
    cache = LiveCandleCache()
    first, second = _driver("first", cache, PAIRS[:1]), _driver("second", cache, PAIRS[:1])
    await run.start(first, second, now=frame.index[-1].to_pydatetime() + timedelta(minutes=1))
    untouched = second._view.load_ohlcv_data(PAIRS[0], "1h")

    handed = first._view.load_ohlcv_data(PAIRS[0], "1h")
    handed.loc[handed.index[-1], "close"] = -1.0
    handed["close"] = 0.0
    try:
        handed["open"].to_numpy()[:] = 0.0
    except ValueError:
        pass  # a read-only view is as good an answer as a private copy

    pd.testing.assert_frame_equal(second._view.load_ohlcv_data(PAIRS[0], "1h"), untouched)
    pd.testing.assert_frame_equal(first._view.load_ohlcv_data(PAIRS[0], "1h"), untouched)


async def test_the_whole_run_keeps_one_bound_on_reads_in_flight() -> None:
    frame = _sixteen_hours()
    venue = _Venue(frame)
    run = _Run(venue)
    cache = LiveCandleCache()
    drivers = [
        _driver(
            prefix,
            cache,
            [f"{prefix}{index}/USDT:USDT" for index in range(7)],
            lead=LEAD,
            strategy_type=_AlwaysEntering,
        )
        for prefix in ("C", "D")
    ]
    await run.start(*drivers, now=frame.index[-1].to_pydatetime() + timedelta(seconds=1))

    context = run.context(_close_of(frame) - timedelta(seconds=2))
    answers = await asyncio.gather(*(_ask(driver, context) for driver in drivers))

    assert all(len(_entered(commands)) == 7 for commands in answers)
    assert len(venue.reads) == 2 * 7 * 3
    assert 1 < venue.most_in_flight <= 8


async def test_three_strategies_over_three_shared_instruments_read_each_series_once() -> None:
    """The shape of a bot running three strategies over the same three coins."""

    step = timedelta(minutes=15)
    frame = candles(list(100.0 + np.cos(np.arange(64) / 3.0)), step=step)
    requirements = StrategyDataRequirements(
        primary_timeframe="15m", informative_timeframes=("1h", "4h"), required_history_bars=4
    )

    async def reads_per_tick(cache_for) -> int:
        venue = _Venue(frame, step=step, series=("1h", "4h"))
        run = _Run(venue)
        drivers = [
            _driver(name, cache_for(), PAIRS, requirements=requirements)
            for name in ("adjust", "low_risk", "trend")
        ]
        await run.start(*drivers, now=frame.index[-1].to_pydatetime() + timedelta(minutes=1))
        # The tick after 15m, 1h and 4h all close at once.
        context = run.context(frame.index[-1].to_pydatetime() + step + timedelta(seconds=1))
        for driver in drivers:
            await _ask(driver, context)
        return len(venue.reads)

    shared = LiveCandleCache()

    assert await reads_per_tick(lambda: None) == 3 * 3 * 3
    assert await reads_per_tick(lambda: shared) == 3 * 3


async def test_a_composed_run_hands_every_strategy_the_same_candles(
    tmp_path, monkeypatch: pytest.MonkeyPatch, demo_credentials
) -> None:
    import json

    from test_live_runner import _BUYING_STRATEGY, _fixture_config

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config

    path = _fixture_config(tmp_path, monkeypatch, strategy=_BUYING_STRATEGY)
    document = json.loads(path.read_text(encoding="utf-8"))
    document["strategies"].append({**document["strategies"][0], "id": "demo-second"})
    path.write_text(json.dumps(document), encoding="utf-8")
    composition = compose_live_run(load_live_run_config(path))
    assert len(composition.strategies) == 2

    frame = _sixteen_hours()
    venue = _Venue(frame, series=None)
    run = _Run(venue)
    context = run.context(frame.index[-1].to_pydatetime() + timedelta(minutes=1))
    for strategy in composition.strategies:
        await strategy.start(context)

    assert venue.reads == [("BTC/USDT:USDT", "1h")]

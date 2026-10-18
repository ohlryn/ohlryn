"""A live strategy on session candles decides when its session closes.

A perpetual trades around the clock in 30-minute candles; the strategy reads
one candle per NYSE session built from them (``session_bars_from``), as its
backtest does. These checks put the driver's clock at chosen instants --
a session's close, an early close, the day after a holiday, the first close
after the clocks change, a restart -- and look at what it reads and decides.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest
from _live_driver_fixtures import PAIR, CrossoverStrategy, ReplayVenue
from test_live_strategy_driver import STRATEGY_ID, _AlwaysEmpty, _context, _kind

from ohlryn.application.live import LiveStrategyDriver, StrategyDataRequirements
from ohlryn.application.live.driver import CANDLE_CLOSE_GRACE
from ohlryn.calendar import get_calendar, session_bounds
from ohlryn.data import CandleFrame, session_candles
from ohlryn.models.trade import StopLossTakeProfitContext

NYSE = get_calendar("nyse_rth")
HALF_HOUR = timedelta(minutes=30)


class _Entering(CrossoverStrategy):
    """Wants in on every closed session candle and records the one it read."""

    read: list[datetime] = []

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["enter_long"] = 1
        return frame

    async def calculate_exit_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["exit_long"] = 0
        return frame

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        bar = self.dp.get_latest_bar(pair, "1d", current_time)
        type(self).read.append(pd.Timestamp(bar["date"]).to_pydatetime())
        return self.stake


def _half_hours(start: str, end: str) -> pd.DataFrame:
    dates = pd.date_range(start, end, freq="30min", tz="UTC").as_unit("ns")
    closes = 100 + np.cumsum(np.where(np.arange(len(dates)) % 3, 0.1, -0.05))
    opens = np.concatenate([[100.0], closes[:-1]])
    frame = pd.DataFrame(
        {
            "date": dates,
            "open": opens,
            "high": np.maximum(opens, closes) + 0.2,
            "low": np.minimum(opens, closes) - 0.2,
            "close": closes,
            "volume": 10.0,
        }
    )
    frame.index = pd.DatetimeIndex(frame["date"])
    frame.index.name = None
    return frame


def _close(day: str) -> datetime:
    bounds = session_bounds(NYSE, pd.Timestamp(day).date())
    assert bounds is not None
    return bounds.closes_at.astimezone(UTC)


def _open(day: str) -> datetime:
    bounds = session_bounds(NYSE, pd.Timestamp(day).date())
    assert bounds is not None
    return bounds.opens_at.astimezone(UTC)


async def _driver(frame, now: datetime, *, fill: str = "next_session_open", lead: float = 0.0):
    _Entering.read = []
    driver = LiveStrategyDriver(
        strategy_id=STRATEGY_ID,
        strategy_type=_Entering,
        params={},
        instrument_ids=(PAIR,),
        requirements=StrategyDataRequirements(
            primary_timeframe="1d",
            required_history_bars=2,
            session_bars_from="30m",
            after_close_fill=fill,
        ),
        capital_weight=1_000.0,
        calendar=NYSE,
        entry_lead_seconds=lead,
    )
    venue = ReplayVenue(frame, step=HALF_HOUR)
    venue.now = now
    await driver.start(_context(venue, _AlwaysEmpty(), now))
    return driver, venue


async def _decide(driver, venue, now: datetime):
    venue.now = now
    return await driver.on_candle_close(_context(venue, _AlwaysEmpty(), now))


THANKSGIVING = _half_hours("2025-11-19", "2025-12-03")
SPRING = _half_hours("2026-03-02", "2026-03-12")


@pytest.mark.parametrize(
    ("now", "due"),
    [
        # Inside a session, its close.
        (_open("2025-11-25") + timedelta(hours=1), _close("2025-11-25")),
        # Thanksgiving has no session; Friday closes early, at 13:00.
        (_close("2025-11-26") + timedelta(minutes=5), _close("2025-11-28")),
        # From Friday's early close over the weekend, Monday's close.
        (_close("2025-11-28") + timedelta(minutes=5), _close("2025-12-01")),
        # The first session after the clocks change closes an hour earlier in UTC.
        (_close("2026-03-06") + timedelta(minutes=5), _close("2026-03-09")),
    ],
)
async def test_a_session_candle_is_decided_when_its_session_closes(now, due) -> None:
    frame = THANKSGIVING if now.month == 11 else SPRING
    driver, venue = await _driver(frame, now)

    decided_at = driver.next_decision_at(_context(venue, _AlwaysEmpty(), now), now)

    assert decided_at == due + CANDLE_CLOSE_GRACE


async def test_the_strategy_reads_the_session_candle_its_backtest_builds() -> None:
    # Decided at Tuesday's open, on Monday's session -- built from the same
    # half hours, by the same function, as a backtest builds it.
    now = _open("2025-11-25") + timedelta(seconds=1)
    driver, venue = await _driver(THANKSGIVING, now)

    commands = await _decide(driver, venue, now)

    assert [_kind(command) for command in commands] == ["enter_long"]
    assert _Entering.read == [_open("2025-11-24")]
    built, _missing = session_candles(THANKSGIVING.reset_index(drop=True), HALF_HOUR, NYSE)
    expected = built[built["date"] == pd.Timestamp(_open("2025-11-24"))].iloc[0]
    row = driver._view.get_latest_bar(PAIR, "1d", now)
    assert [row[name] for name in ("open", "high", "low", "close")] == [
        expected[name] for name in ("open", "high", "low", "close")
    ]


async def test_a_decision_on_a_sessions_last_candle_waits_for_the_next_open() -> None:
    after = _close("2025-11-28") + CANDLE_CLOSE_GRACE
    driver, venue = await _driver(THANKSGIVING, after)

    assert await _decide(driver, venue, after) == ()
    opened = _open("2025-12-01") + timedelta(seconds=1)
    commands = await _decide(driver, venue, opened)

    assert [_kind(command) for command in commands] == ["enter_long"]
    # Friday's early-closed session, read at Monday's open.
    assert _Entering.read == [_open("2025-11-28")]


async def test_filling_after_the_close_decides_the_session_that_just_closed() -> None:
    after = _close("2025-11-28") + CANDLE_CLOSE_GRACE
    driver, venue = await _driver(THANKSGIVING, after, fill="immediate")

    commands = await _decide(driver, venue, after)

    assert [_kind(command) for command in commands] == ["enter_long"]
    assert _Entering.read == [_open("2025-11-28")]
    # Decided once: the next session's open does not act on it again.
    assert await _decide(driver, venue, _open("2025-12-01") + timedelta(seconds=1)) == ()


async def test_a_restart_before_the_next_open_still_fills_after_the_close() -> None:
    # Down over the close, back at night: the session that closed is decided now.
    late = _close("2025-11-25") + timedelta(hours=5)
    driver, venue = await _driver(THANKSGIVING, late, fill="immediate")

    commands = await _decide(driver, venue, late)

    assert [_kind(command) for command in commands] == ["enter_long"]
    assert _Entering.read == [_open("2025-11-25")]


async def test_a_decision_missed_until_the_next_open_is_dropped(caplog) -> None:
    # Back only once the next session opened: its backtest never acts on the
    # closed session there, so neither does this run.
    opened = _open("2025-11-26") + timedelta(seconds=1)
    driver, venue = await _driver(THANKSGIVING, opened, fill="immediate")

    with caplog.at_level(logging.WARNING, logger="ohlryn.live"):
        assert await _decide(driver, venue, opened) == ()

    assert "not decided at the open" in caplog.text


async def test_the_lead_window_closes_with_the_session() -> None:
    now = _open("2025-11-28") + timedelta(minutes=10)
    driver, _venue = await _driver(THANKSGIVING, now, fill="immediate", lead=5.0)

    # Friday's early close, not a UTC midnight.
    assert driver.next_lead_at(now) == _close("2025-11-28") - timedelta(seconds=5)
    assert driver.lead_window_closing(_close("2025-11-28") - timedelta(seconds=2)) == _close(
        "2025-11-28"
    )


async def test_a_decision_stays_recognisable_over_a_holiday_weekend() -> None:
    now = _open("2025-11-25") + timedelta(seconds=1)
    driver, _venue = await _driver(THANKSGIVING, now)

    # Wednesday's close to Monday's is five days; a 1d grid's two would not do.
    assert driver.decision_retention >= _close("2025-12-01") - _close("2025-11-26")


def test_a_session_whose_source_is_incomplete_has_no_candle_and_is_said_once(caplog) -> None:
    from ohlryn.application.live.session_candles import SessionCandles

    frame = THANKSGIVING[THANKSGIVING["date"] != pd.Timestamp("2025-11-25T15:00Z")]
    source = CandleFrame.from_columns(
        PAIR,
        HALF_HOUR,
        frame["date"].dt.tz_convert(None).to_numpy(dtype="datetime64[us]"),
        {
            name: frame[name].to_numpy(dtype=float)
            for name in ("open", "high", "low", "close", "volume")
        },
    )

    class _Source:
        def read_candles(self, instrument_id, timeframe, *, as_of, limit=None):
            return source

    sessions = SessionCandles(
        _Source(),  # type: ignore[arg-type]
        primary=timedelta(days=1),
        source=HALF_HOUR,
        calendar=NYSE,
        strategy_id=STRATEGY_ID,
    )
    as_of = _close("2025-11-26")
    with caplog.at_level(logging.ERROR, logger="ohlryn.live"):
        first = sessions.read_candles(PAIR, timedelta(days=1), as_of=as_of)
        sessions.read_candles(PAIR, timedelta(days=1), as_of=as_of)

    assert first is not None
    opens = [first.open_time_at(index) for index in range(len(first))]
    assert _open("2025-11-25") not in opens
    assert opens[-2:] == [_open("2025-11-24"), _open("2025-11-26")]
    assert caplog.text.count("has no 2025-11-25 session candle") == 1


@pytest.mark.parametrize(
    ("fill", "acting"),
    [("next_session_open", _open("2025-12-01")), ("immediate", _close("2025-11-28"))],
)
async def test_management_is_asked_when_the_decision_transacts(fill, acting) -> None:
    # The backtest's clock for a stop, an exit or a resize: the next session's
    # open, or the close itself for a strategy filling after it.
    # Asked before the candle is decided, as a held position's are.
    after = _close("2025-11-28") + CANDLE_CLOSE_GRACE
    driver, _venue = await _driver(THANKSGIVING, after, fill=fill)

    assert driver._management_time(PAIR) == acting


@pytest.mark.parametrize(
    ("fill", "acting"),
    [("next_session_open", _open("2025-12-01")), ("immediate", _close("2025-11-28"))],
)
async def test_an_entry_filled_early_is_managed_when_its_backtest_fills_it(fill, acting) -> None:
    # Filled seconds before Friday's early close, on the session still being
    # written: managed where its backtest fills that session's decision.
    early = _close("2025-11-28") - timedelta(seconds=3)
    driver, _venue = await _driver(THANKSGIVING, early, fill=fill, lead=5.0)

    assert driver._management_time(PAIR, ahead=True) == acting


async def test_the_shut_hours_after_a_decided_close_hold_nothing() -> None:
    # Decided at the close, the candle asks nothing more until the next
    # session: the window that let it decide while shut is closed again.
    after = _close("2025-11-28") + CANDLE_CLOSE_GRACE
    driver, venue = await _driver(THANKSGIVING, after, fill="immediate")
    assert driver._after_close(PAIR)
    await _decide(driver, venue, after)

    later = after + timedelta(hours=20)
    venue.now = driver._now = later
    assert not driver._after_close(PAIR)
    assert await _decide(driver, venue, later) == ()


async def test_a_watched_entry_level_lasts_until_the_next_session_closes() -> None:
    from ohlryn.application.live.driver import _EntryWatch
    from ohlryn.models.trade import PositionSide

    # Friday's session decided at Monday's open: the level is watched through
    # Monday's session, not cut at a UTC day's end.
    opened = _open("2025-12-01") + timedelta(seconds=1)
    driver, venue = await _driver(THANKSGIVING, opened)
    watch = _EntryWatch(
        side=PositionSide.LONG, trigger=1.0, closed_at=_open("2025-11-28"), amount=1.0, tag=None
    )
    driver._entry_watch[PAIR] = watch
    venue.now = driver._now = _close("2025-12-01") - timedelta(minutes=1)

    entered = await driver._enter_watched(
        _context(venue, _AlwaysEmpty(), driver._now), PAIR, watch, 2.0
    )

    assert [_kind(command) for command in entered] == ["enter_long"]


async def test_a_fill_after_the_close_stays_recognisable_until_the_next_session() -> None:
    from ohlryn.application.live import LiveStrategyDriver, StrategyDataRequirements

    driver = LiveStrategyDriver(
        strategy_id=STRATEGY_ID,
        strategy_type=_Entering,
        params={},
        instrument_ids=(PAIR,),
        requirements=StrategyDataRequirements(
            primary_timeframe="1h", required_history_bars=2, after_close_fill="immediate"
        ),
        capital_weight=1_000.0,
        calendar=get_calendar("cme_globex"),
    )

    # Friday's close to Sunday's reopening is two days of an hourly grid.
    assert driver.decision_retention >= timedelta(days=2)


async def test_an_early_decision_reads_the_session_being_written_as_closed() -> None:
    # Seconds before the close, the lead window reads today's session as the
    # newest closed one -- the candle the close would decide.
    early = _close("2025-11-25") - timedelta(seconds=3)
    driver, venue = await _driver(THANKSGIVING, early, fill="immediate", lead=5.0)
    venue.now = early

    commands = await driver.on_lead(_context(venue, _AlwaysEmpty(), early))

    assert [_kind(command) for command in commands] == ["enter_long"]
    assert driver._signals[PAIR]["closed_at"] == _open("2025-11-25")


def _swinging(start: str, end: str) -> pd.DataFrame:
    """Half hours whose sessions trend up and down for days, so a crossover trades."""

    frame = _half_hours(start, end)
    days = (frame.index - frame.index[0]).total_seconds() / 86_400
    closes = 100 + 8 * np.sin(days / 2.3) + 0.3 * np.cos(days * 7)
    opens = np.concatenate([[closes[0]], closes[:-1]])
    frame["open"], frame["close"] = opens, closes
    frame["high"] = np.maximum(opens, closes) + 0.2
    frame["low"] = np.minimum(opens, closes) - 0.2
    return frame


async def _backtest_fills(
    frame: pd.DataFrame, start: datetime, fill: str
) -> set[tuple[str, datetime]]:
    from test_live_strategy_driver import _FrameSource

    from ohlryn.backtest.engine import Backtester, StrategyRun
    from ohlryn.backtest.engine.market import MarketType

    end = frame.index[-1].to_pydatetime() + HALF_HOUR
    sessions = {PAIR: "always_open"}
    # A backtest never decides at its first instant; one half hour earlier, its
    # first instant is not one live decides at either.
    engine = Backtester(
        start - HALF_HOUR,
        end,
        [
            StrategyRun(
                timeframe="1d",
                pairs=[PAIR],
                strategy_cls=CrossoverStrategy,
                strategy_id=STRATEGY_ID,
                calendar="nyse_rth",
                session_bars_from="30m",
                after_close_fill=fill,
                required_history_bars={"1d": 6},
            )
        ],
        data_dir="/nonexistent",
        market_type="crypto",
        exchange="example-venue",
        initial_capital=1_000.0,
        commission_rate=0.0,
        slippage_rate=0.0,
        margin_mode="cross",
        maintenance_margin_rate=0.01,
        apply_funding_fee=False,
        pair_session_map=sessions,
        data_provider=_FrameSource(
            frame,
            start_date=start - timedelta(days=30),
            end_date=end,
            data_dir="/nonexistent",
            market_type=MarketType.CRYPTO,
            exchange="example-venue",
            pair_session_map=sessions,
        ),
    )
    trades, _equity = await engine.run_async()
    fills = {("enter_long", trade.entry_date) for trade in trades}
    fills |= {
        ("exit", trade.exit_date)
        for trade in trades
        if trade.exit_date is not None and trade.exit_date < end - HALF_HOUR
    }
    return {(kind, pd.Timestamp(at).tz_convert(UTC).to_pydatetime()) for kind, at in fills}


async def _live_fills(frame: pd.DataFrame, start: datetime, fill: str) -> set[tuple[str, datetime]]:
    from _live_driver_fixtures import (
        FixedClock,
        MemoryEventSink,
        MemoryRepository,
        MemoryTradeStore,
    )

    from ohlryn.application.live import LiveContext, LiveOrderBook
    from ohlryn.application.live.position_ledger import LedgerFedSink, LivePositionLedger
    from ohlryn.live import LiveExecutionCoordinator

    venue = ReplayVenue(frame, step=HALF_HOUR)
    clock = FixedClock(start)
    store = MemoryTradeStore()
    ledger = LivePositionLedger(store)
    coordinator = LiveExecutionCoordinator(
        venue,
        MemoryRepository(),
        LedgerFedSink(ledger, MemoryEventSink(), {STRATEGY_ID: 1}),
        clock=clock,
    )
    driver = LiveStrategyDriver(
        strategy_id=STRATEGY_ID,
        strategy_type=CrossoverStrategy,
        params={},
        instrument_ids=(PAIR,),
        requirements=StrategyDataRequirements(
            primary_timeframe="1d",
            required_history_bars=6,
            session_bars_from="30m",
            after_close_fill=fill,
        ),
        capital_weight=1_000.0,
        calendar=NYSE,
    )
    fills: set[tuple[str, datetime]] = set()
    started = False
    # One tick a second into every half hour: the boundary a session opens
    # and closes on is always one of them.
    for opened in frame.index[frame.index >= pd.Timestamp(start)]:
        now = opened.to_pydatetime() + CANDLE_CLOSE_GRACE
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
        if not started:
            await driver.start(context)
            started = True
        for command in await driver.on_candle_close(context):
            await coordinator.submit(command.intent)
            fills.add((_kind(command), opened.to_pydatetime()))
    await driver.stop()
    return fills


@pytest.mark.parametrize("fill", ["next_session_open", "immediate"])
async def test_live_trades_session_candles_when_its_backtest_does(fill) -> None:
    # Weeks of a perpetual's half hours, over the clocks going back and
    # Thanksgiving's early close: live, deciding at each session's close as its
    # clock reaches it, enters and exits at the instants its backtest fills.
    # Both start flat after a session that asks for nothing, since a live run
    # decides the candle that closed before it started and a backtest does not.
    frame = _swinging("2025-10-01", "2025-12-12")
    start = _open("2025-10-23")

    live = await _live_fills(frame, start, fill)

    assert live
    assert live == await _backtest_fills(frame, start, fill)


class _Breakout(_Entering):
    """Wants in when the price rises to a level, wherever it is now."""

    level = 0.0

    async def long_entry_target(self, context, tag):
        return type(self).level


@pytest.mark.parametrize(("level", "entered"), [(1_000.0, False), (1.0, True)])
async def test_a_level_is_judged_once_at_the_close(level, entered) -> None:
    # After the close its backtest judges the level at the close's own price:
    # reached, it enters; not reached, nothing rests at the venue over the
    # shut hours.
    _Breakout.level = level
    after = _close("2025-11-28") + CANDLE_CLOSE_GRACE
    driver = LiveStrategyDriver(
        strategy_id=STRATEGY_ID,
        strategy_type=_Breakout,
        params={},
        instrument_ids=(PAIR,),
        requirements=StrategyDataRequirements(
            primary_timeframe="1d",
            required_history_bars=2,
            session_bars_from="30m",
            after_close_fill="immediate",
        ),
        capital_weight=1_000.0,
        calendar=NYSE,
        entry_target_placement="venue",
        conditional_orders_supported=True,
    )
    venue = ReplayVenue(THANKSGIVING, step=HALF_HOUR)
    venue.now = after
    await driver.start(_context(venue, _AlwaysEmpty(), after))

    commands = await _decide(driver, venue, after)

    assert [(_kind(c), c.intent.order_type.value) for c in commands] == (
        [("enter_long", "MARKET")] if entered else []
    )


class _StoppedEntering(_Entering):
    """Enters on every session and holds a stop under it."""

    level = 90.0

    async def custom_stop_loss(self, current_time, trade, current_rate, side, context):
        return type(self).level


@pytest.mark.parametrize("placement", ["venue", "local"])
async def test_an_entry_filled_after_the_close_is_protected_at_once(placement) -> None:
    # Its backtest registers the stop on the row it entered on; a stop resting
    # at the venue then holds over the weekend, which is when it matters.
    from _live_driver_fixtures import (
        FixedClock,
        MemoryEventSink,
        MemoryRepository,
        MemoryTradeStore,
    )

    from ohlryn.application.live import LiveContext, LiveOrderBook, SubmitOrder
    from ohlryn.application.live.position_ledger import LedgerFedSink, LivePositionLedger
    from ohlryn.live import ExecutionOrderRole, LiveExecutionCoordinator

    _StoppedEntering.level = 90.0
    after = _close("2025-11-28") + CANDLE_CLOSE_GRACE
    venue = ReplayVenue(THANKSGIVING, step=HALF_HOUR)
    venue.now = after
    store = MemoryTradeStore()
    ledger = LivePositionLedger(store)
    coordinator = LiveExecutionCoordinator(
        venue,
        MemoryRepository(),
        LedgerFedSink(ledger, MemoryEventSink(), {STRATEGY_ID: 1}),
        clock=FixedClock(after),
    )
    driver = LiveStrategyDriver(
        strategy_id=STRATEGY_ID,
        strategy_type=_StoppedEntering,
        params={},
        instrument_ids=(PAIR,),
        requirements=StrategyDataRequirements(
            primary_timeframe="1d",
            required_history_bars=2,
            session_bars_from="30m",
            after_close_fill="immediate",
        ),
        capital_weight=1_000.0,
        calendar=NYSE,
        stop_loss_placement=placement,
        conditional_orders_supported=True,
    )
    context = LiveContext(
        now=after,
        market=venue,
        order_book=LiveOrderBook(coordinator),
        orders_enabled=True,
        store=store,
        ledger=ledger,
    )
    await driver.start(context)
    (entry,) = await driver.on_candle_close(context)
    await coordinator.submit(entry.intent)

    protected = await driver.protect_position(context, PAIR)

    stops = [
        command
        for command in protected
        if isinstance(command, SubmitOrder) and command.intent.role is ExecutionOrderRole.PROTECTIVE
    ]
    if placement == "venue":
        assert [stop.intent.price for stop in stops] == [90.0]
        return
    # Watched here, the stop is registered and waits for the session: the
    # weekend's price under it closes nothing, whatever else fills meanwhile.
    assert stops == []
    assert ledger.position(PAIR, STRATEGY_ID).stop_loss == 90.0
    later = after + timedelta(hours=30)
    venue.now = later
    venue.price_override = 80.0
    assert await driver.protect_position(replace(context, now=later), PAIR) == ()


# Where each session closes in its range, in percent, in turn: an entry, two
# adds, an exit; then an entry, adds up to the cap and one past it, an exit.
_PLACES = [50, 10, 15, 50, 12, 85, 50, 8, 9, 7, 6, 5, 90, 50]


def _placed(start: str, end: str) -> pd.DataFrame:
    """Half hours whose sessions close at `_PLACES` of their range in turn; flat outside them."""

    dates = pd.date_range(start, end, freq="30min", tz="UTC", inclusive="left").as_unit("ns")
    closes = pd.Series(float("nan"), index=dates)
    price, k = 200.0, 0
    for day in pd.date_range(start, end, freq="D"):
        bounds = session_bounds(NYSE, day.date())
        if bounds is None:
            continue
        opens_at, closes_at = pd.Timestamp(bounds.opens_at), pd.Timestamp(bounds.closes_at)
        session = dates[(dates >= opens_at) & (dates < closes_at)]
        n = len(session)
        if not n:
            continue
        low, high = price - 4.0, price + 4.0
        close = low + _PLACES[k % len(_PLACES)] / 100 * (high - low)
        top, bottom = max(1, n // 3), max(2, 2 * n // 3)
        path = (
            pd.Series([price, high, low, close], index=[0, top, bottom, n], dtype=float)
            .reindex(range(n + 1))
            .interpolate()
        )
        closes[session] = path.iloc[1:].to_numpy()
        closes[dates >= closes_at] = close
        price, k = close, k + 1
    closes = closes.fillna(200.0)
    opens = closes.shift(1).fillna(closes.iloc[0])
    frame = pd.DataFrame(
        {
            "date": dates,
            "open": opens,
            "high": pd.concat([opens, closes], axis=1).max(axis=1),
            "low": pd.concat([opens, closes], axis=1).min(axis=1),
            "close": closes,
            "volume": 10.0,
        }
    )
    frame.index = pd.DatetimeIndex(frame["date"])
    frame.index.name = None
    return frame


class _Averaging(CrossoverStrategy):
    """Buys a session closing near its low, adds on each later one, leaves on one near its high.

    It keeps no note of the candles it was asked about: asked twice about one
    candle, it adds twice. Every management question is recorded with the
    candle it read.
    """

    position_adjustment_enable = True
    max_position_adjustments = 3
    asked: list[tuple[str, datetime]] = []

    async def calculate_indicators(self, pair, dataframe):
        frame = dataframe.copy()
        frame["place"] = (frame["close"] - frame["low"]) / (frame["high"] - frame["low"])
        return frame

    async def calculate_entry_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["enter_long"] = (frame["place"] < 0.2).astype(int)
        return frame

    async def calculate_exit_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["exit_long"] = 0
        return frame

    def _read(self, callback: str, pair: str, current_time: datetime) -> pd.Series:
        bar = self.dp.get_latest_bar(pair, "1d", current_time)
        type(self).asked.append((callback, pd.Timestamp(bar["date"]).to_pydatetime()))
        return bar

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
        bar = self._read("adjust", trade.pair, current_time)
        if pd.Timestamp(bar["date"]) < pd.Timestamp(trade.entry_date):
            # The candle it entered on: that one's low close was the entry.
            return None
        place = (bar["close"] - bar["low"]) / (bar["high"] - bar["low"])
        return self.stake if place < 0.2 else None

    async def custom_exit(self, current_time, pair, trade, current_rate, **kwargs):
        bar = self._read("exit", pair, current_time)
        return (bar["close"] - bar["low"]) / (bar["high"] - bar["low"]) > 0.8

    async def custom_stop_loss(self, current_time, trade, current_rate, side, context):
        if context is StopLossTakeProfitContext.UPDATE:
            self._read("stop", trade.pair, current_time)
        return None

    async def custom_take_profit(self, current_time, trade, current_rate, side, context):
        if context is StopLossTakeProfitContext.UPDATE:
            self._read("target", trade.pair, current_time)
        return None


def _averaging_backtester(frame: pd.DataFrame, start: datetime, strategy_cls=None):
    """The backtest of ``strategy_cls`` (`_Averaging`) over ``frame``'s half hours."""

    from test_live_strategy_driver import _FrameSource

    from ohlryn.backtest.engine import Backtester, StrategyRun
    from ohlryn.backtest.engine.market import MarketType

    end = frame.index[-1].to_pydatetime() + HALF_HOUR
    sessions = {PAIR: "always_open"}
    return Backtester(
        start - HALF_HOUR,
        end,
        [
            StrategyRun(
                timeframe="1d",
                pairs=[PAIR],
                strategy_cls=strategy_cls or _Averaging,
                strategy_id=STRATEGY_ID,
                calendar="nyse_rth",
                session_bars_from="30m",
                after_close_fill="immediate",
                required_history_bars={"1d": 1},
            )
        ],
        data_dir="/nonexistent",
        market_type="crypto",
        exchange="example-venue",
        initial_capital=1_000.0,
        commission_rate=0.0,
        slippage_rate=0.0,
        margin_mode="cross",
        maintenance_margin_rate=0.01,
        apply_funding_fee=False,
        pair_session_map=sessions,
        data_provider=_FrameSource(
            frame,
            start_date=start - timedelta(days=30),
            end_date=end,
            data_dir="/nonexistent",
            market_type=MarketType.CRYPTO,
            exchange="example-venue",
            pair_session_map=sessions,
        ),
    )


async def _backtest_orders(frame: pd.DataFrame, start: datetime) -> list[tuple[str, datetime]]:
    from ohlryn.models.trade import PositionEffect

    trades, _equity = await _averaging_backtester(frame, start).run_async()
    orders = [
        (
            "buy" if order.position_effect in (PositionEffect.OPEN, PositionEffect.ADD) else "sell",
            pd.Timestamp(order.timestamp).tz_convert(UTC).to_pydatetime(),
        )
        for trade in trades
        for order in trade.orders
        if order.tag != "end_of_data"
    ]
    return sorted(orders, key=lambda order: order[1])


async def _live_orders(frame: pd.DataFrame, start: datetime) -> list[tuple[str, datetime]]:
    from _live_driver_fixtures import (
        FixedClock,
        MemoryEventSink,
        MemoryRepository,
        MemoryTradeStore,
    )

    from ohlryn.application.live import LiveContext, LiveOrderBook
    from ohlryn.application.live.position_ledger import LedgerFedSink, LivePositionLedger
    from ohlryn.live import LiveExecutionCoordinator, OrderSide, StrategyRisk

    venue = ReplayVenue(frame, step=HALF_HOUR)
    clock = FixedClock(start)
    store = MemoryTradeStore()
    ledger = LivePositionLedger(store)
    coordinator = LiveExecutionCoordinator(
        venue,
        MemoryRepository(),
        LedgerFedSink(ledger, MemoryEventSink(), {STRATEGY_ID: 1}),
        clock=clock,
    )
    driver = LiveStrategyDriver(
        strategy_id=STRATEGY_ID,
        strategy_type=_Averaging,
        params={},
        instrument_ids=(PAIR,),
        requirements=StrategyDataRequirements(
            primary_timeframe="1d",
            required_history_bars=1,
            session_bars_from="30m",
            after_close_fill="immediate",
        ),
        capital_weight=1.0,
        calendar=NYSE,
    )
    orders: list[tuple[str, datetime]] = []
    started = False

    async def submit(commands, at: datetime) -> bool:
        grew = False
        for command in commands:
            await coordinator.submit(command.intent)
            orders.append(("buy" if command.intent.side is OrderSide.BUY else "sell", at))
            grew |= command.intent.logical_risk is StrategyRisk.INCREASE
        return grew

    # One tick a second into every half hour, and the runner's fill event
    # after an entry or an add fills: the grown position is protected and
    # managed at once.
    for opened in frame.index[frame.index >= pd.Timestamp(start)]:
        now = opened.to_pydatetime() + CANDLE_CLOSE_GRACE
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
        if not started:
            await driver.start(context)
            # The backtest's capital, which an add is sized and refused against.
            driver.follow_account(1_000.0, at=now)
            started = True
        if await submit(await driver.on_candle_close(context), opened.to_pydatetime()):
            await submit(await driver.protect_position(context, PAIR), opened.to_pydatetime())
    await driver.stop()
    return orders


async def test_live_adds_to_a_session_candle_position_when_its_backtest_does() -> None:
    # A strategy filling after the close manages what it holds then too: an add
    # its backtest buys at a session's close is bought live at that close, and
    # not again at the next open -- over the clocks going back and
    # Thanksgiving's early close.
    frame = _placed("2025-10-13", "2025-12-12")
    start = _open("2025-10-16")

    backtest = await _backtest_orders(frame, start)
    live = await _live_orders(frame, start)

    closes = {
        _close(str(day.date()))
        for day in pd.date_range("2025-10-13", "2025-12-12", freq="D")
        if session_bounds(NYSE, day.date()) is not None
    }
    assert [kind for kind, _at in backtest].count("buy") >= 8
    assert all(at in closes for _kind, at in backtest)
    assert live == backtest


async def test_each_management_callback_is_asked_once_per_session_candle() -> None:
    # The backtest's fill row after a close and the next session's opening row
    # read the same candle; its position is managed on the first of them only.
    frame = _placed("2025-10-13", "2025-12-12")
    _Averaging.asked = []

    await _backtest_orders(frame, _open("2025-10-16"))

    asked = _Averaging.asked
    assert {callback for callback, _bar in asked} == {"adjust", "exit", "stop", "target"}
    assert len(asked) == len(set(asked))

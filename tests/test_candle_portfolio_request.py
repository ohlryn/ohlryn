from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pandas as pd
from _live_driver_fixtures import MemoryTradeStore

from ohlryn.models.trade import PositionSide
from ohlryn.strategy.portfolio import PortfolioWeight, prepare_portfolio_target


class CandleStrategy:
    long_count = 1
    short_count = 1
    timeframe = "1d"
    strategy_id = "candles"
    portfolio_snapshot = None
    _history_bars = 3
    _min_history_bars = 2

    def __init__(self, store, frames):
        self.repository = store
        self.frames = frames
        self.reads = []
        self.ranks = []
        self.dp = SimpleNamespace(get_analyzed_dataframe=self.read)

    def read(self, pair, timeframe, through):
        self.reads.append(pair)
        return self.frames[pair].loc[self.frames[pair].index < through]

    def portfolio_request(self, current_time, instrument_ids):
        from ohlryn.strategy.portfolio import candle_portfolio_request

        return candle_portfolio_request(
            self,
            current_time,
            instrument_ids,
            signal_at=datetime(2026, 9, 21, tzinfo=UTC),
            data_through=datetime(2026, 9, 22, tzinfo=UTC),
            next_rebalance_at=datetime(2026, 10, 6, tzinfo=UTC),
            history_bars=self._history_bars,
            min_history_bars=self._min_history_bars,
            long_count=self.long_count,
            short_count=self.short_count,
            deadband=0,
        )

    async def portfolio_weights(self, request, instrument_ids):
        self.ranks.append(request)
        return (
            PortfolioWeight("A", PositionSide.LONG, 0.5),
            PortfolioWeight("B", PositionSide.SHORT, 0.5),
        )


def frames():
    dates = pd.date_range("2026-09-19", periods=4, tz="UTC")
    return {
        pair: pd.DataFrame({"close": [10, 11, 12, 13], "volume": [5, 8, 9, 20]}, index=dates)
        for pair in ("A", "B")
    }


async def test_candles_are_read_once_per_cycle_even_across_a_restart():
    strategy = CandleStrategy(MemoryTradeStore(), frames())
    now = datetime(2026, 9, 22, tzinfo=UTC)
    target = await prepare_portfolio_target(strategy, now, ("A", "B"))
    assert target is not None
    assert await prepare_portfolio_target(strategy, now + timedelta(days=1), ("A", "B")) == target
    assert strategy.reads == ["A", "B"]
    assert len(strategy.ranks) == 1

    restarted = CandleStrategy(strategy.repository, strategy.frames)
    assert await prepare_portfolio_target(restarted, now, ("A", "B")) == target
    assert restarted.reads == []
    assert restarted.ranks == []


async def test_invalid_window_does_not_read_or_save_a_target():
    import pytest

    from ohlryn.strategy.portfolio import PortfolioTargetError, candle_portfolio_request

    strategy = CandleStrategy(MemoryTradeStore(), frames())
    now = datetime(2026, 9, 22, tzinfo=UTC)
    with pytest.raises(PortfolioTargetError, match="history"):
        candle_portfolio_request(
            strategy,
            now,
            ("A", "B"),
            signal_at=now - timedelta(days=1),
            data_through=now,
            next_rebalance_at=now + timedelta(days=14),
            history_bars=0,
            min_history_bars=2,
            long_count=1,
            short_count=1,
            deadband=0,
        )
    assert strategy.reads == []
    assert await strategy.repository.get_kv("portfolio.target.v1:candles") is None


async def test_a_corrected_signal_bar_does_not_replace_the_decided_target():
    strategy = CandleStrategy(MemoryTradeStore(), frames())
    now = datetime(2026, 9, 22, tzinfo=UTC)
    target = await prepare_portfolio_target(strategy, now, ("A", "B"))
    strategy.frames["A"].loc[now - timedelta(days=1), "close"] += 1
    restarted = CandleStrategy(strategy.repository, strategy.frames)
    assert await prepare_portfolio_target(restarted, now, ("A", "B")) == target
    assert restarted.reads == []
    assert restarted.ranks == []
    assert await strategy.repository.get_kv("portfolio.target.v1:candles") == target.document()


async def test_failed_admission_does_not_cache_incomplete_inputs():
    import pytest

    from ohlryn.strategy.portfolio import PortfolioTargetError

    strategy = CandleStrategy(MemoryTradeStore(), frames())
    now = datetime(2026, 9, 22, tzinfo=UTC)
    rank = strategy.portfolio_weights

    async def fail(request, instrument_ids):
        raise PortfolioTargetError("incomplete ranking")

    strategy.portfolio_weights = fail
    with pytest.raises(PortfolioTargetError, match="incomplete ranking"):
        await prepare_portfolio_target(strategy, now, ("A", "B"))
    strategy.portfolio_weights = rank
    strategy.frames["B"].loc[now - timedelta(days=1), "close"] += 2
    target = await prepare_portfolio_target(strategy, now, ("A", "B"))
    assert strategy.reads == ["A", "B", "A", "B"]
    restarted = CandleStrategy(strategy.repository, strategy.frames)
    assert await prepare_portfolio_target(restarted, now, ("A", "B")) == target


async def test_a_venue_universe_change_between_rebalances_does_not_reopen_the_cycle():
    """A listing or delisting mid-cycle leaves the decided target alone.

    STGUSDT settled on 2026-09-24, inside a 14-day the ranking example cycle decided on
    09-22. The live universe is re-read from the venue, so every tick after the
    next restart hashed a universe that no longer matched the admitted one and
    refused the target -- across 527 instruments, every tick, until 10-06.
    """
    strategy = CandleStrategy(MemoryTradeStore(), {**frames(), "C": frames()["A"]})
    now = datetime(2026, 9, 22, tzinfo=UTC)
    target = await prepare_portfolio_target(strategy, now, ("A", "B", "C"))
    restarted = CandleStrategy(strategy.repository, strategy.frames)
    for universe in (("A", "B"), ("A", "B", "C", "D")):
        later = now + timedelta(days=3)
        assert await prepare_portfolio_target(restarted, later, universe) == target
    assert restarted.reads == []
    assert restarted.ranks == []


async def test_a_target_instrument_leaving_the_universe_still_stops_the_cycle():
    import pytest

    from ohlryn.strategy.portfolio import PortfolioTargetError

    strategy = CandleStrategy(MemoryTradeStore(), frames())
    now = datetime(2026, 9, 22, tzinfo=UTC)
    await prepare_portfolio_target(strategy, now, ("A", "B"))
    restarted = CandleStrategy(strategy.repository, strategy.frames)
    with pytest.raises(PortfolioTargetError, match="outside the analyzed universe"):
        await prepare_portfolio_target(restarted, now + timedelta(days=3), ("A",))


async def test_a_changed_window_waits_for_the_next_cycle():
    strategy = CandleStrategy(MemoryTradeStore(), frames())
    now = datetime(2026, 9, 22, tzinfo=UTC)
    target = await prepare_portfolio_target(strategy, now, ("A", "B"))
    for field, changed in (("_history_bars", 4), ("_min_history_bars", 3)):
        restarted = CandleStrategy(strategy.repository, strategy.frames)
        setattr(restarted, field, changed)
        assert await prepare_portfolio_target(restarted, now, ("A", "B")) == target
        assert restarted.ranks == []
        assert await strategy.repository.get_kv("portfolio.target.v1:candles") == target.document()


def _request(inputs, history_bars=3):
    strategy = CandleStrategy(MemoryTradeStore(), inputs)
    strategy._history_bars = history_bars
    return strategy.portfolio_request(datetime(2026, 9, 22, tzinfo=UTC), ("A", "B"))


def test_the_data_fingerprint_follows_the_window_values_not_their_spelling():
    base = _request(frames())
    floats = frames()
    for frame in floats.values():
        frame["close"] = frame["close"].astype(float)
    assert _request(floats) == base

    changed = frames()
    changed["B"].iloc[-2, 0] = 99
    assert _request(changed).data_fingerprint != base.data_fingerprint

    # Three candles close before the request; a two-bar window leaves the first
    # of them out, so changing it changes nothing the request declares.
    outside = frames()
    outside["B"].iloc[0, 0] = 99
    assert _request(outside, history_bars=2) == _request(frames(), history_bars=2)
    assert _request(outside) != base


def test_a_window_that_cannot_be_decided_is_not_hashed(monkeypatch):
    from ohlryn.strategy import portfolio

    hashed = []
    original = portfolio._window_fingerprint
    monkeypatch.setattr(
        portfolio, "_window_fingerprint", lambda *args: hashed.append(args) or original(*args)
    )
    strategy = CandleStrategy(MemoryTradeStore(), frames())
    strategy._min_history_bars = 4

    assert strategy.portfolio_request(datetime(2026, 9, 22, tzinfo=UTC), ("A", "B")) is None
    assert hashed == []


def test_a_run_that_attests_its_candles_is_not_asked_to_hash_them(monkeypatch):
    from ohlryn.strategy import portfolio

    monkeypatch.setattr(portfolio, "_window_fingerprint", None)
    strategy = CandleStrategy(MemoryTradeStore(), frames())
    portfolio.run_attests_portfolio_inputs(strategy)

    request = strategy.portfolio_request(datetime(2026, 9, 22, tzinfo=UTC), ("A", "B"))
    assert request.data_fingerprint == portfolio.RUN_ATTESTED_DATA

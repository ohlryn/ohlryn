from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pandas as pd

from ohlryn.models.trade import PositionSide
from ohlryn.strategy.portfolio import PortfolioWeight, prepare_portfolio_target
from tests._live_driver_fixtures import MemoryTradeStore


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


async def test_candle_request_reuses_admitted_cycle_but_revalidates_on_restart():
    strategy = CandleStrategy(MemoryTradeStore(), frames())
    now = datetime(2026, 9, 22, tzinfo=UTC)
    target = await prepare_portfolio_target(strategy, now, ("A", "B"))
    assert target is not None
    assert await prepare_portfolio_target(strategy, now + timedelta(days=1), ("A", "B")) == target
    assert strategy.reads == ["A", "B"]
    assert len(strategy.ranks) == 1

    restarted = CandleStrategy(strategy.repository, strategy.frames)
    assert await prepare_portfolio_target(restarted, now, ("A", "B")) == target
    assert restarted.reads == ["A", "B"]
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


async def test_restart_rejects_corrected_signal_without_replacing_saved_target():
    import pytest

    from ohlryn.strategy.portfolio import PortfolioTargetError

    strategy = CandleStrategy(MemoryTradeStore(), frames())
    now = datetime(2026, 9, 22, tzinfo=UTC)
    target = await prepare_portfolio_target(strategy, now, ("A", "B"))
    strategy.frames["A"].loc[now - timedelta(days=1), "close"] += 1
    restarted = CandleStrategy(strategy.repository, strategy.frames)
    with pytest.raises(PortfolioTargetError, match="established cycle"):
        await prepare_portfolio_target(restarted, now, ("A", "B"))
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


async def test_restart_cannot_change_declared_window_or_eligibility():
    import pytest

    from ohlryn.strategy.portfolio import PortfolioTargetError

    strategy = CandleStrategy(MemoryTradeStore(), frames())
    now = datetime(2026, 9, 22, tzinfo=UTC)
    target = await prepare_portfolio_target(strategy, now, ("A", "B"))
    for field, changed in (("_history_bars", 4), ("_min_history_bars", 3)):
        restarted = CandleStrategy(strategy.repository, strategy.frames)
        setattr(restarted, field, changed)
        with pytest.raises(PortfolioTargetError, match="established cycle"):
            await prepare_portfolio_target(restarted, now, ("A", "B"))
        assert restarted.ranks == []
        assert await strategy.repository.get_kv("portfolio.target.v1:candles") == target.document()

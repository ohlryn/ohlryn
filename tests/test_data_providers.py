import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from ohlryn._validation import SpecValidationError
from ohlryn.data import CandleFrame, HistoricalCandleProvider, LiveCandleProvider


def _frame() -> CandleFrame:
    return CandleFrame(
        "BTC-USDT",
        timedelta(hours=1),
        [
            {
                "open_time": datetime(2026, 1, 1, hour, tzinfo=UTC),
                "open": 100 + hour,
                "high": 110 + hour,
                "low": 90 + hour,
                "close": 105 + hour,
                "volume": 10 + hour,
            }
            for hour in range(3)
        ],
    )


def test_live_provider_single_flights_refresh_and_hides_incomplete_candle() -> None:
    class Source:
        def __init__(self) -> None:
            self.calls = 0

        async def fetch_candles(self, instrument_id, timeframe):
            self.calls += 1
            await asyncio.sleep(0)
            return _frame()

    async def exercise() -> None:
        source = Source()
        provider = LiveCandleProvider(
            source,
            clock=lambda: datetime(2026, 1, 1, 2, 30, tzinfo=UTC),
        )

        first, second = await asyncio.gather(
            provider.refresh("BTC-USDT", timedelta(hours=1)),
            provider.refresh("BTC-USDT", timedelta(hours=1)),
        )
        visible = provider.read_current_candles("BTC-USDT", timedelta(hours=1))

        assert source.calls == 1
        assert first is second
        assert visible is not None
        assert [visible.open_time_at(index).hour for index in range(len(visible))] == [0, 1]

    asyncio.run(exercise())


def test_live_provider_merges_by_open_time_and_applies_retention() -> None:
    frames = [
        _frame(),
        CandleFrame(
            "BTC-USDT",
            timedelta(hours=1),
            [
                {
                    "open_time": datetime(2026, 1, 1, hour, tzinfo=UTC),
                    "open": 200 + hour,
                    "high": 210 + hour,
                    "low": 190 + hour,
                    "close": 205 + hour,
                    "volume": 20 + hour,
                }
                for hour in (2, 3)
            ],
        ),
    ]

    class Source:
        async def fetch_candles(self, instrument_id, timeframe):
            return frames.pop(0)

    async def exercise() -> None:
        provider = LiveCandleProvider(
            Source(),
            max_candles=2,
            clock=lambda: datetime(2026, 1, 1, 5, tzinfo=UTC),
        )

        await provider.refresh("BTC-USDT", timedelta(hours=1))
        await provider.refresh("BTC-USDT", timedelta(hours=1))
        result = provider.read_current_candles("BTC-USDT", timedelta(hours=1))

        assert result is not None
        assert [result.open_time_at(index).hour for index in range(len(result))] == [2, 3]
        assert result.open[0] == 202

    asyncio.run(exercise())


def test_live_provider_applies_retention_per_timeframe() -> None:
    """A live strategy's distinct history budgets remain distinct in memory."""

    def frame(timeframe: timedelta) -> CandleFrame:
        return CandleFrame(
            "BTC-USDT",
            timeframe,
            [
                {
                    "open_time": datetime(2026, 1, 1, tzinfo=UTC) + timeframe * index,
                    "open": 100 + index,
                    "high": 110 + index,
                    "low": 90 + index,
                    "close": 105 + index,
                    "volume": 10 + index,
                }
                for index in range(4)
            ],
        )

    class Source:
        async def fetch_candles(self, instrument_id, timeframe):
            return frame(timeframe)

    async def exercise() -> None:
        one_hour = timedelta(hours=1)
        four_hours = timedelta(hours=4)
        provider = LiveCandleProvider(
            Source(),
            max_candles={one_hour: 3, four_hours: 2},
            clock=lambda: datetime(2026, 1, 2, tzinfo=UTC),
        )

        await provider.refresh("BTC-USDT", one_hour)
        await provider.refresh("BTC-USDT", four_hours)

        hourly = provider.read_current_candles("BTC-USDT", one_hour)
        informative = provider.read_current_candles("BTC-USDT", four_hours)
        assert hourly is not None and len(hourly) == 3
        assert informative is not None and len(informative) == 2

    asyncio.run(exercise())


def test_historical_and_live_providers_share_point_in_time_contract() -> None:
    class Source:
        async def fetch_candles(self, instrument_id, timeframe):
            return _frame()

    async def exercise() -> None:
        historical = HistoricalCandleProvider([_frame()])
        live = LiveCandleProvider(
            Source(),
            clock=lambda: datetime(2026, 1, 1, 4, tzinfo=UTC),
        )
        await live.refresh("BTC-USDT", timedelta(hours=1))
        cutoff = datetime(2026, 1, 1, 2, tzinfo=UTC)

        results = [
            provider.read_candles(
                "BTC-USDT",
                timedelta(hours=1),
                as_of=cutoff,
            )
            for provider in (historical, live)
        ]

        assert all(result is not None for result in results)
        assert results[0] == results[1]
        assert [results[0].open_time_at(i).hour for i in range(len(results[0]))] == [0, 1]  # type: ignore[union-attr]

    asyncio.run(exercise())


def test_historical_and_live_point_in_time_reads_require_as_of() -> None:
    class Source:
        async def fetch_candles(self, instrument_id, timeframe):
            return _frame()

    providers = (
        HistoricalCandleProvider([_frame()]),
        LiveCandleProvider(Source()),
    )

    for provider in providers:
        with pytest.raises(TypeError, match="as_of"):
            provider.read_candles("BTC-USDT", timedelta(hours=1))  # type: ignore[call-arg]


def test_historical_and_live_validate_reads_before_missing_key_lookup() -> None:
    class Source:
        async def fetch_candles(self, instrument_id, timeframe):
            return None

    providers = (
        HistoricalCandleProvider(),
        LiveCandleProvider(Source()),
    )

    for provider in providers:
        with pytest.raises(ValueError, match="as_of"):
            provider.read_candles(
                "MISSING",
                timedelta(hours=1),
                as_of=datetime(2026, 1, 1),
            )
        with pytest.raises(ValueError, match="limit"):
            provider.read_candles(
                "MISSING",
                timedelta(hours=1),
                as_of=datetime(2026, 1, 1, tzinfo=UTC),
                limit=0,
            )


def test_cancelling_one_live_refresh_waiter_does_not_cancel_shared_fetch() -> None:
    class Source:
        def __init__(self) -> None:
            self.calls = 0
            self.release = asyncio.Event()

        async def fetch_candles(self, instrument_id, timeframe):
            self.calls += 1
            await self.release.wait()
            return _frame()

    async def exercise() -> None:
        source = Source()
        provider = LiveCandleProvider(source)
        first = asyncio.create_task(provider.refresh("BTC-USDT", timedelta(hours=1)))
        second = asyncio.create_task(provider.refresh("BTC-USDT", timedelta(hours=1)))
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        source.release.set()

        assert await second == _frame()
        assert source.calls == 1

    asyncio.run(exercise())


def test_cancelled_live_refresh_waiter_keeps_single_flight_registered() -> None:
    class Source:
        def __init__(self) -> None:
            self.calls = 0
            self.release = asyncio.Event()

        async def fetch_candles(self, instrument_id, timeframe):
            self.calls += 1
            await self.release.wait()
            return _frame()

    async def exercise() -> None:
        source = Source()
        provider = LiveCandleProvider(source)
        first = asyncio.create_task(provider.refresh("BTC-USDT", timedelta(hours=1)))
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

        replacement = asyncio.create_task(provider.refresh("BTC-USDT", timedelta(hours=1)))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert source.calls == 1

        source.release.set()
        assert await replacement == _frame()

    asyncio.run(exercise())


def test_live_provider_refuses_a_refresh_that_overlaps_what_it_holds() -> None:
    # Each read is a valid frame on its own; interleaved, the half-hour candle
    # overlaps the hour either side of it, and the merge is held to the frame.
    shifted = CandleFrame(
        "BTC-USDT",
        timedelta(hours=1),
        [
            {
                "open_time": datetime(2026, 1, 1, 1, 30, tzinfo=UTC),
                "open": 1,
                "high": 1,
                "low": 1,
                "close": 1,
                "volume": 1,
            }
        ],
    )
    frames = [_frame(), shifted]

    class Source:
        async def fetch_candles(self, instrument_id, timeframe):
            return frames.pop(0)

    async def exercise() -> None:
        provider = LiveCandleProvider(Source())
        await provider.refresh("BTC-USDT", timedelta(hours=1))
        with pytest.raises(SpecValidationError, match="must not overlap"):
            await provider.refresh("BTC-USDT", timedelta(hours=1))

    asyncio.run(exercise())

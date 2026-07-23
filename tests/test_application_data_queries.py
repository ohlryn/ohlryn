from datetime import UTC, datetime, timedelta

import pytest

from ohlryn.application.data_queries import CandleQuery, CandleQueryService
from ohlryn.data import CandleFrame, InMemoryCandleReader


def test_candle_query_delegates_point_in_time_policy_without_server_dto() -> None:
    source = CandleFrame(
        "BTC-USDT",
        timedelta(hours=1),
        [
            {
                "open_time": datetime(2026, 1, 1, hour, tzinfo=UTC),
                "open": 100,
                "high": 110,
                "low": 90,
                "close": 105,
                "volume": 12,
            }
            for hour in range(2)
        ],
    )
    service = CandleQueryService(InMemoryCandleReader([source]))

    result = service.execute(
        CandleQuery(
            instrument_id="BTC-USDT",
            timeframe=timedelta(hours=1),
            as_of=datetime(2026, 1, 1, 1, tzinfo=UTC),
            limit=10,
        )
    )

    assert result.candles is not None
    assert result.candles.candles == (source.candles[0],)


def test_candle_query_rejects_implicit_or_unbounded_inputs() -> None:
    cutoff = datetime(2026, 1, 1, tzinfo=UTC)
    with pytest.raises(ValueError, match="instrument_id"):
        CandleQuery("", timedelta(hours=1), cutoff)
    with pytest.raises(ValueError, match="timeframe"):
        CandleQuery("BTC-USDT", timedelta(0), cutoff)
    with pytest.raises(ValueError, match="as_of"):
        CandleQuery("BTC-USDT", timedelta(hours=1), datetime(2026, 1, 1))
    with pytest.raises(ValueError, match="limit"):
        CandleQuery("BTC-USDT", timedelta(hours=1), cutoff, limit=0)


def test_candle_query_requires_an_explicit_point_in_time_cutoff() -> None:
    with pytest.raises(TypeError, match="as_of"):
        CandleQuery("BTC-USDT", timedelta(hours=1))  # type: ignore[call-arg]

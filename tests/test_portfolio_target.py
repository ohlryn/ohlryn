from dataclasses import replace
from datetime import UTC, datetime

import pytest

from ohlryn.models.trade import PositionSide
from ohlryn.strategy.portfolio import (
    PortfolioRequest,
    PortfolioTargetError,
    PortfolioWeight,
    prepare_portfolio_target,
)
from tests._live_driver_fixtures import MemoryTradeStore


async def test_a_restart_reuses_the_durable_target_without_ranking_again():
    store = MemoryTradeStore()
    calls = []
    pairs = tuple(f"P{i}/USDT:USDT" for i in range(10))
    request = PortfolioRequest(
        signal_at=datetime(2026, 9, 21, tzinfo=UTC),
        revision="code-and-config-v1",
        data_fingerprint="signal-data-v1",
        data_through=datetime(2026, 9, 22, tzinfo=UTC),
        long_count=5,
        short_count=5,
        deadband=0.05,
    )

    class Strategy:
        strategy_id = "portfolio"
        repository = store
        portfolio_snapshot = None

        def portfolio_request(self, current_time, instrument_ids):
            return request

        async def portfolio_weights(self, request, instrument_ids):
            calls.append(instrument_ids)
            return tuple(
                PortfolioWeight(p, PositionSide.LONG if i < 5 else PositionSide.SHORT, 0.1)
                for i, p in enumerate(instrument_ids)
            )

    first = await prepare_portfolio_target(Strategy(), request.data_through, pairs)
    restored = await prepare_portfolio_target(Strategy(), request.data_through, pairs)
    assert restored == first
    assert len(restored.weights) == 10
    assert calls == [pairs]
    for change in ({"revision": "v2"}, {"data_fingerprint": "corrected-data"}):
        request = replace(request, **change)
        changed = await prepare_portfolio_target(Strategy(), request.data_through, pairs)
        assert changed.identity != restored.identity
        restored = changed
    assert len(calls) == 3
    with pytest.raises(PortfolioTargetError, match="fewer or different slots"):
        await prepare_portfolio_target(
            Strategy(), request.data_through, pairs[:-1], capital_weight=0.9
        )
    await store.set_kv("portfolio.target.v1:portfolio", {"version": 7})
    with pytest.raises(PortfolioTargetError, match="invalid saved"):
        await prepare_portfolio_target(Strategy(), request.data_through, pairs)

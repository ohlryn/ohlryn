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
        next_rebalance_at=datetime(2026, 10, 6, tzinfo=UTC),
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
    # Code, config, data and even the signal can move before the next
    # rebalance; the decided cycle is followed, and nothing is ranked again.
    for change in (
        {"revision": "v2"},
        {"data_fingerprint": "corrected-data"},
        {
            "signal_at": datetime(2026, 9, 22, tzinfo=UTC),
            "data_through": datetime(2026, 9, 23, tzinfo=UTC),
        },
    ):
        request = replace(request, **change)
        assert await prepare_portfolio_target(Strategy(), request.data_through, pairs) == first
        assert await store.get_kv("portfolio.target.v1:portfolio") == first.document()
    assert (
        await prepare_portfolio_target(Strategy(), request.data_through, pairs, capital_weight=0.9)
        == first
    )
    assert len(calls) == 1
    with pytest.raises(PortfolioTargetError, match="outside the analyzed universe"):
        await prepare_portfolio_target(Strategy(), request.data_through, pairs[:-1])
    await store.set_kv("portfolio.target.v1:portfolio", {"version": 7})
    with pytest.raises(PortfolioTargetError, match="invalid saved"):
        await prepare_portfolio_target(Strategy(), request.data_through, pairs)


@pytest.mark.parametrize("next_at", [datetime(2026, 9, 22), datetime(2026, 9, 22, tzinfo=UTC)])
def test_next_rebalance_boundary_must_follow_signal_availability(next_at):
    with pytest.raises(PortfolioTargetError, match="next rebalance"):
        PortfolioRequest(
            datetime(2026, 9, 21, tzinfo=UTC),
            "v1",
            "data",
            datetime(2026, 9, 22, tzinfo=UTC),
            5,
            5,
            0.05,
            next_rebalance_at=next_at,
        )

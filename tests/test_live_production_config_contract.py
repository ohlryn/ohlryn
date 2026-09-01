"""The public contract a production bot document carries into live runtime."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import pytest
from _live_driver_fixtures import MemoryEventSink, MemoryRepository, MemoryTradeStore, ReplayVenue

from ohlryn.application.live import (
    LiveContext,
    LiveOrderBook,
    LiveStrategyDriver,
    load_live_run_config,
)
from ohlryn.application.live.position_ledger import LivePositionLedger
from ohlryn.live import (
    InstrumentCatalogEntry,
    InstrumentCatalogSnapshot,
    LiveExecutionCoordinator,
    TimeInForce,
)
from ohlryn.models.trade import OrderType
from ohlryn.strategy import IStrategy

_FIXTURE = Path(__file__).parent / "fixtures" / "live" / "production-config-contract.json"


def test_a_production_document_preserves_every_live_execution_input() -> None:
    """One document keeps schedule, overrides, universe and LIMIT/TIF together."""

    config = load_live_run_config(_FIXTURE)
    (strategy,) = config.strategies

    assert strategy.params_for("BTC/USDT:USDT") == {"lookback": 20, "threshold": 1.5}
    assert strategy.params_for("ETH/USDT:USDT") == {"lookback": 20, "threshold": 2.5}
    assert strategy.parameter_schedule == (
        {
            "start": "2026-09-01T00:00:00+00:00",
            "end": "2026-09-02T00:00:00+00:00",
            "params": {"lookback": 30},
        },
    )
    assert strategy.instrument_universe.source == "exchange"
    assert strategy.instrument_universe.refresh_interval_seconds == 300
    assert config.execution_policy.order_type is OrderType.LIMIT
    assert config.execution_policy.time_in_force is TimeInForce.GTC
    assert config.execution_policy.timeout_seconds == 60


def test_dynamic_universe_resolution_is_fixture_only_and_content_identified() -> None:
    config = load_live_run_config(_FIXTURE)
    universe = config.strategies[0].instrument_universe
    assert universe is not None
    observed = datetime(2026, 9, 1, tzinfo=UTC)
    btc = InstrumentCatalogEntry("BTC/USDT:USDT", "BTCUSDT", "USDT", "perpetual", "trading")
    eth = InstrumentCatalogEntry("ETH/USDT:USDT", "ETHUSDT", "USDT", "perpetual", "trading")
    ignored = InstrumentCatalogEntry("SOL/USDC:USDC", "SOLUSDC", "USDC", "perpetual", "trading")
    first = InstrumentCatalogSnapshot.from_entries([eth, ignored, btc], observed_at=observed)
    reordered = InstrumentCatalogSnapshot.from_entries([btc, eth, ignored], observed_at=observed)
    direct = InstrumentCatalogSnapshot(entries=(ignored, eth, btc), observed_at=observed)

    resolved = universe.resolve(first)

    assert resolved.instrument_ids == ("BTC/USDT:USDT", "ETH/USDT:USDT")
    assert resolved.snapshot_identity == reordered.identity
    assert resolved.snapshot_identity == direct.identity
    assert resolved.snapshot_identity.startswith("sha256:")


@pytest.mark.asyncio
async def test_the_production_fixture_reaches_runtime_and_wire_without_semantic_loss() -> None:
    """Trace the four public inputs through one offline live execution path."""

    config = load_live_run_config(_FIXTURE)
    shared = config.strategies[0]
    seen: dict[str, tuple[int, float]] = {}

    class ProductionStrategy(IStrategy):
        lookback = 10
        threshold = 1.0
        custom_leverage = 1

        async def calculate_indicators(self, pair, dataframe):
            seen[pair] = (self.lookback, self.threshold)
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
            return 100.0

    class RecordingVenue(ReplayVenue):
        def __init__(self, frame: pd.DataFrame) -> None:
            super().__init__(frame, defer_fills=True)
            self.submissions: list[dict[str, object]] = []

        async def create_order(self, **kwargs):
            self.submissions.append(kwargs)
            return await super().create_order(**kwargs)

    opened = pd.date_range("2026-09-01", periods=21, freq="1h", tz="UTC")
    frame = pd.DataFrame(
        {
            "date": opened,
            "open": [100.0] * len(opened),
            "high": [101.0] * len(opened),
            "low": [99.0] * len(opened),
            "close": [100.0] * len(opened),
            "volume": [1.0] * len(opened),
        },
        index=opened,
    )
    venue = RecordingVenue(frame)
    now = opened[-1].to_pydatetime()
    venue.now = now
    repository, sink, store = MemoryRepository(), MemoryEventSink(), MemoryTradeStore()
    coordinator = LiveExecutionCoordinator(venue, repository, sink)
    ledger = LivePositionLedger(store)
    context = LiveContext(
        now=now,
        market=venue,
        order_book=LiveOrderBook(coordinator),
        orders_enabled=True,
        store=store,
        ledger=ledger,
    )
    driver = LiveStrategyDriver(
        strategy_id=shared.strategy_id,
        strategy_type=ProductionStrategy,
        params=shared.params,
        pair_params=shared.pair_params,
        instrument_ids=shared.instrument_ids,
        instrument_universe=shared.instrument_universe,
        requirements=shared.requirements,
        capital_weight=shared.capital_weight,
        calendar=shared.calendar,
        parameter_schedule=shared.parameter_schedule,
        order_policy=config.execution_policy,
    )
    catalog = InstrumentCatalogSnapshot.from_entries(
        [
            InstrumentCatalogEntry("BTC/USDT:USDT", "BTCUSDT", "USDT", "perpetual", "trading"),
            InstrumentCatalogEntry("ETH/USDT:USDT", "ETHUSDT", "USDT", "perpetual", "trading"),
        ],
        observed_at=now,
    )
    driver.resolve_instrument_universe(catalog, now=now)

    await driver.start(context)
    commands = await driver.on_tick(context)
    for command in commands:
        await coordinator.submit(command.intent)
    await driver.stop()

    assert seen == {
        "BTC/USDT:USDT": (30, 1.5),
        "ETH/USDT:USDT": (30, 2.5),
    }
    assert len(commands) == 2
    assert all(command.intent.order_type is OrderType.LIMIT for command in commands)
    assert all(command.intent.time_in_force is TimeInForce.GTC for command in commands)
    assert all(command.intent.timeout.total_seconds() == 60 for command in commands)
    assert all(
        submission["params"] == {"timeInForce": TimeInForce.GTC} for submission in venue.submissions
    )
    assert driver.universe_snapshot_identity == catalog.identity

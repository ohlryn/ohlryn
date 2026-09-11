"""The public contract a production bot document carries into live runtime."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest
from _live_driver_fixtures import MemoryEventSink, MemoryRepository, MemoryTradeStore, ReplayVenue

from ohlryn.application.live import (
    LiveConfigError,
    LiveContext,
    LiveOrderBook,
    LiveStrategyDriver,
    compose_live_run,
    load_live_run_config,
)
from ohlryn.application.live.driven_services import VenueCandleSource
from ohlryn.application.live.position_ledger import LivePositionLedger
from ohlryn.calendar import get_calendar
from ohlryn.live import (
    InstrumentCatalogEntry,
    InstrumentCatalogSnapshot,
    LiveExecutionCoordinator,
    TimeInForce,
)
from ohlryn.models.trade import OrderType
from ohlryn.strategy import IStrategy

_FIXTURE = Path(__file__).parent / "fixtures" / "live" / "production-config-contract.json"
_MIXED_POLICY_FIXTURE = (
    Path(__file__).parent / "fixtures" / "live" / "redacted_7a6a475244eadee5-mixed-policy.json"
)


def test_timeframe_history_budgets_survive_the_public_bot_loader(tmp_path: Path) -> None:
    """Primary and informative series keep their own availability requirement."""

    document = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    document["strategies"][0]["data_requirements"] = {
        "primary_timeframe": "15m",
        "informative_timeframes": ["1h", "4h", "1d"],
        "required_history_bars": {"15m": 6000, "1h": 200, "4h": 150, "1d": 80},
        "event_timing": "closed-candle-only",
    }
    config_path = tmp_path / "bot.json"
    config_path.write_text(json.dumps(document), encoding="utf-8")

    requirements = load_live_run_config(config_path).strategies[0].requirements

    assert dict(requirements.required_history_bars) == {
        "15m": 6000,
        "1h": 200,
        "4h": 150,
        "1d": 80,
    }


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
    assert dict(strategy.requirements.required_history_bars) == {"1h": 20}


@pytest.mark.parametrize(
    ("budgets", "message"),
    [
        ({"1h": 8}, "requires timeframe '4h'"),
        ({"1h": 8, "4h": 2, "1d": 1}, "undeclared timeframe '1d'"),
    ],
)
def test_history_budget_maps_are_closed_over_the_declared_timeframes(
    tmp_path: Path,
    budgets: dict[str, int],
    message: str,
) -> None:
    """Missing and unrelated series fail while the document is loaded."""

    document = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    document["strategies"][0]["data_requirements"] = {
        "primary_timeframe": "1h",
        "informative_timeframes": ["4h"],
        "required_history_bars": budgets,
        "event_timing": "closed-candle-only",
    }
    config_path = tmp_path / "bot.json"
    config_path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(LiveConfigError, match=message):
        load_live_run_config(config_path)


def test_equivalent_timeframe_spellings_are_rejected_before_runtime(
    tmp_path: Path,
) -> None:
    """Duration-keyed live loading cannot preserve two names for one series."""

    document = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    document["strategies"][0]["data_requirements"] = {
        "primary_timeframe": "60m",
        "informative_timeframes": ["1h"],
        "required_history_bars": {"60m": 8, "1h": 2},
        "event_timing": "closed-candle-only",
    }
    config_path = tmp_path / "bot.json"
    config_path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(LiveConfigError, match="same duration"):
        load_live_run_config(config_path)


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


@pytest.mark.asyncio
async def test_redacted_7a6a475244eadee5_mixed_policies_reach_distinct_strategy_orders_on_one_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One shared account can carry distinct policies for sibling strategies."""

    example_workspace = Path(__file__).parents[1] / "examples" / "live-walkthrough" / "workspace"
    workspace = tmp_path / "workspace"
    (workspace / "strategies").mkdir(parents=True)
    (workspace / "demo_venue.py").write_text(
        (example_workspace / "demo_venue.py").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (workspace / "strategies" / "momentum.py").write_text(
        (example_workspace / "strategies" / "momentum.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (workspace / "fixture_venue.py").write_text(
        "from demo_venue import DemoVenue\n"
        "from ohlryn.live import Secret, TimeInForce\n"
        "from ohlryn.models.trade import OrderType\n\n"
        "class FixtureVenue(DemoVenue):\n"
        "    def supported_time_in_force(self, order_type):\n"
        "        return frozenset({TimeInForce.GTC}) if order_type is OrderType.LIMIT "
        "else frozenset()\n\n"
        "def make_connector(api_key: Secret, secret_key: Secret):\n"
        "    return FixtureVenue(api_key=api_key, secret_key=secret_key)\n",
        encoding="utf-8",
    )
    document = json.loads(_MIXED_POLICY_FIXTURE.read_text(encoding="utf-8"))
    document["workspace"]["path"] = str(workspace)
    document["venue"] = {
        **document["venue"],
        "exchange": "fixture",
        "connector": "fixture_venue:make_connector",
    }
    for strategy in document["strategies"]:
        strategy["class_name"] = "MomentumStrategy"
        strategy["data_requirements"]["required_history_bars"] = 20
        strategy["strategy_params"] = {"lookback": 20, "stake_amount": 100.0}
    config_path = tmp_path / "redacted_7a6a475244eadee5.json"
    config_path.write_text(json.dumps(document), encoding="utf-8")
    monkeypatch.setenv("redacted_7a6a475244eadee5_API_KEY", "fixture-api-key")
    monkeypatch.setenv("redacted_7a6a475244eadee5_SECRET_KEY", "fixture-secret-key")
    composition = compose_live_run(load_live_run_config(config_path))

    opened = pd.date_range("2026-09-01", periods=21, freq="1h", tz="UTC")
    closes = [100.0 + index for index in range(len(opened))]
    frame = pd.DataFrame(
        {
            "date": opened,
            "open": [value - 0.5 for value in closes],
            "high": [value + 0.5 for value in closes],
            "low": [value - 1.0 for value in closes],
            "close": closes,
            "volume": [1.0] * len(opened),
        },
        index=opened,
    )
    venue = ReplayVenue(frame, defer_fills=True)
    now = opened[-1].to_pydatetime()
    venue.now = now
    repository, sink, store = MemoryRepository(), MemoryEventSink(), MemoryTradeStore()
    coordinator = LiveExecutionCoordinator(venue, repository, sink)
    context = LiveContext(
        now=now,
        market=venue,
        order_book=LiveOrderBook(coordinator),
        orders_enabled=True,
        store=store,
        ledger=LivePositionLedger(store),
    )

    commands = []
    for driver in composition.strategies:
        await driver.start(context)
        strategy_commands = await driver.on_tick(context)
        commands.extend(strategy_commands)
        for command in strategy_commands:
            await coordinator.submit(command.intent)
        await driver.stop()

    intents = {command.intent.strategy_id: command.intent for command in commands}
    assert set(intents) == {"redacted_880b8ec63dda8675", "paxg-trend"}
    assert intents["redacted_880b8ec63dda8675"].order_type is OrderType.LIMIT
    assert intents["redacted_880b8ec63dda8675"].time_in_force is TimeInForce.GTC
    assert intents["redacted_880b8ec63dda8675"].timeout == timedelta(seconds=60)
    assert intents["paxg-trend"].order_type is OrderType.MARKET
    assert intents["paxg-trend"].time_in_force is None
    assert intents["redacted_880b8ec63dda8675"].client_order_id != intents["paxg-trend"].client_order_id


@pytest.mark.asyncio
async def test_runtime_loads_each_timeframe_at_its_declared_history_budget(
    tmp_path: Path,
) -> None:
    """The public map reaches venue loading without collapsing to one scalar."""

    document = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    strategy = document["strategies"][0]
    strategy.pop("instrument_universe")
    strategy["instrument_ids"] = ["BTC/USDT:USDT"]
    strategy["data_requirements"] = {
        "primary_timeframe": "1h",
        "informative_timeframes": ["4h"],
        "required_history_bars": {"1h": 2, "4h": 8},
        "event_timing": "closed-candle-only",
    }
    config_path = tmp_path / "bot.json"
    config_path.write_text(json.dumps(document), encoding="utf-8")
    config = load_live_run_config(config_path)
    shared = config.strategies[0]

    class HistoryStrategy(IStrategy):
        lookback = 10
        threshold = 1.0

        async def calculate_indicators(self, pair, dataframe):
            return dataframe

        async def calculate_entry_trend(self, pair, dataframe):
            return dataframe

        async def calculate_exit_trend(self, pair, dataframe):
            return dataframe

    class RecordingVenue(ReplayVenue):
        def __init__(self, frame: pd.DataFrame) -> None:
            super().__init__(frame, series=("4h",))
            self.requests: list[tuple[str, str, int]] = []

        async def fetch_ohlcv(self, symbol, timeframe, limit=1000, since=None):
            self.requests.append((symbol, timeframe, limit))
            return await super().fetch_ohlcv(symbol, timeframe, limit=limit, since=since)

    opened = pd.date_range("2026-09-01", periods=9, freq="1h", tz="UTC")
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
    context = LiveContext(
        now=now,
        market=venue,
        order_book=LiveOrderBook(coordinator),
        orders_enabled=False,
        store=store,
        ledger=LivePositionLedger(store),
    )
    driver = LiveStrategyDriver(
        strategy_id=shared.strategy_id,
        strategy_type=HistoryStrategy,
        params=shared.params,
        instrument_ids=shared.instrument_ids,
        requirements=shared.requirements,
        capital_weight=shared.capital_weight,
        calendar=shared.calendar,
    )

    await driver.start(context)
    await driver.on_tick(context)
    await driver.on_tick(context)

    assert venue.requests == [
        ("BTC/USDT:USDT", "1h", 3),
        ("BTC/USDT:USDT", "4h", 9),
        ("BTC/USDT:USDT", "1h", 3),
        ("BTC/USDT:USDT", "4h", 9),
        ("BTC/USDT:USDT", "4h", 9),
    ]


@pytest.mark.asyncio
async def test_runtime_pages_a_history_budget_larger_than_a_venue_request() -> None:
    """Production-sized history is assembled without exceeding a safe page."""

    step = timedelta(minutes=15)
    opened = pd.date_range("2026-01-01", periods=2001, freq=step, tz="UTC")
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
    requests: list[tuple[int, datetime | None]] = []

    class PagedVenue(ReplayVenue):
        async def fetch_ohlcv(self, symbol, timeframe, limit=1000, since=None):
            requests.append((limit, since))
            assert limit <= 1000
            visible = frame
            if since is not None:
                visible = visible[visible.index >= pd.Timestamp(since)]
                return visible.head(limit).copy()
            return visible.tail(limit).copy()

    clock = {"now": opened[-1].to_pydatetime() + timedelta(minutes=7)}
    source = VenueCandleSource(
        PagedVenue(frame, step=step),
        limits={step: 2001},
        labels={step: "15m"},
        calendar=get_calendar("always_open"),
        clock=lambda: clock["now"],
    )

    loaded = await source.fetch_candles("PAXG/USDT:USDT", step)
    refreshed = await source.fetch_candles("PAXG/USDT:USDT", step)

    assert loaded is not None and len(loaded.candles) == 2001
    assert refreshed is not None and len(refreshed.candles) == 1000
    assert [limit for limit, _since in requests] == [1000, 1000, 1, 1000]
    assert [since for _limit, since in requests[:3]] == [
        opened[0].to_pydatetime(),
        opened[1000].to_pydatetime(),
        opened[2000].to_pydatetime(),
    ]
    assert requests[3][1] is None

    future = pd.date_range(opened[-1] + step, periods=1001, freq=step, tz="UTC")
    extension = frame.iloc[: len(future)].copy()
    extension.index = future
    extension["date"] = future
    frame = pd.concat([frame, extension])
    clock["now"] = future[-1].to_pydatetime() + timedelta(minutes=7)

    caught_up = await source.fetch_candles("PAXG/USDT:USDT", step)

    assert caught_up is not None and len(caught_up.candles) == 2001
    assert [limit for limit, _since in requests[-3:]] == [1000, 1000, 1]
    assert requests[-3][1] == opened[1001].to_pydatetime()

    frame = frame.drop(index=frame.index[-100])
    requests.clear()
    incomplete_source = VenueCandleSource(
        PagedVenue(frame, step=step),
        limits={step: 2001},
        labels={step: "15m"},
        calendar=get_calendar("always_open"),
        clock=lambda: clock["now"],
    )

    with pytest.raises(LiveConfigError, match="history is not contiguous"):
        await incomplete_source.fetch_candles("PAXG/USDT:USDT", step)
    assert requests and all(since is not None for _limit, since in requests)


@pytest.mark.asyncio
async def test_runtime_fetches_enough_raw_history_for_a_session_filtered_budget() -> None:
    """A declared budget counts strategy-visible bars, not closed-session source bars."""

    step = timedelta(minutes=15)
    budget = 6001
    opened = pd.date_range("2026-06-01", periods=9000, freq=step, tz="UTC")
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
    requests: list[tuple[int, datetime | None]] = []

    class PagedVenue(ReplayVenue):
        async def fetch_ohlcv(self, symbol, timeframe, limit=1000, since=None):
            requests.append((limit, since))
            assert limit <= 1000
            visible = frame
            if since is not None:
                visible = visible[visible.index >= pd.Timestamp(since)]
                return visible.head(limit).copy()
            return visible.tail(limit).copy()

    clock = opened[-1].to_pydatetime() + timedelta(minutes=7)
    source = VenueCandleSource(
        PagedVenue(frame, step=step),
        limits={step: budget},
        labels={step: "15m"},
        calendar=get_calendar("cme_globex"),
        clock=lambda: clock,
    )

    loaded = await source.fetch_candles("PAXG/USDT:USDT", step)

    assert loaded is not None and len(loaded.candles) == budget
    assert sum(limit for limit, _since in requests) > budget


@pytest.mark.asyncio
async def test_runtime_rejects_an_internal_gap_in_a_single_history_page() -> None:
    """A same-length response cannot hide a missing declared-timeframe candle."""

    step = timedelta(minutes=15)
    opened = pd.date_range("2026-01-01", periods=11, freq=step, tz="UTC")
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
    ).drop(index=opened[5])
    venue = ReplayVenue(frame, step=step)
    venue.now = opened[-1].to_pydatetime()
    source = VenueCandleSource(
        venue,
        limits={step: 10},
        labels={step: "15m"},
        calendar=get_calendar("always_open"),
        clock=lambda: opened[-1].to_pydatetime() + timedelta(minutes=7),
    )

    with pytest.raises(LiveConfigError, match="history is not contiguous"):
        await source.fetch_candles("PAXG/USDT:USDT", step)

"""The public contract a production bot document carries into live runtime."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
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
from ohlryn.application.live.driven_services import VenueCandleSource, _gap_overlaps_open
from ohlryn.application.live.position_ledger import LivePositionLedger
from ohlryn.calendar import get_calendar, intervals_overlap_open
from ohlryn.data import LiveCandleProvider
from ohlryn.live import (
    InstrumentCatalogEntry,
    InstrumentCatalogSnapshot,
    LiveExecutionCoordinator,
    TimeInForce,
)
from ohlryn.models.trade import OrderType
from ohlryn.strategy import IStrategy

_FIXTURE = Path(__file__).parent / "fixtures" / "live" / "production-config-contract.json"
_MIXED_POLICY_FIXTURE = Path(__file__).parent / "fixtures" / "live" / "binance-mixed-policy.json"


def _catalog_entry(
    instrument_id: str, venue_symbol: str, quote: str, contract: str, status: str
) -> InstrumentCatalogEntry:
    return InstrumentCatalogEntry(
        instrument_id,
        venue_symbol,
        quote,
        contract,
        status,
        currency=instrument_id.split("/", 1)[0],
        settlement_currency=quote,
        instrument_type="perpetual",
        multiplier=1,
    )


def test_timeframe_history_budgets_survive_the_public_bot_loader(tmp_path: Path) -> None:
    """Primary and informative series keep their own availability requirement."""

    document = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    document["strategies"][0]["timeframe"] = "15m"
    document["strategies"][0]["live"].update(
        {
            "informative_timeframes": ["1h", "4h", "1d"],
            "required_history_bars": {"15m": 6000, "1h": 200, "4h": 150, "1d": 80},
        }
    )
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
    document["strategies"][0]["timeframe"] = "1h"
    document["strategies"][0]["live"].update(
        {
            "informative_timeframes": ["4h"],
            "required_history_bars": budgets,
        }
    )
    config_path = tmp_path / "bot.json"
    config_path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(LiveConfigError, match=message):
        load_live_run_config(config_path)


def test_equivalent_timeframe_spellings_are_rejected_before_runtime(
    tmp_path: Path,
) -> None:
    """Duration-keyed live loading cannot preserve two names for one series."""

    document = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    document["strategies"][0]["timeframe"] = "60m"
    document["strategies"][0]["live"].update(
        {
            "informative_timeframes": ["1h"],
            "required_history_bars": {"60m": 8, "1h": 2},
        }
    )
    config_path = tmp_path / "bot.json"
    config_path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(LiveConfigError, match="same duration"):
        load_live_run_config(config_path)


def test_dynamic_universe_resolution_is_fixture_only_and_content_identified() -> None:
    config = load_live_run_config(_FIXTURE)
    universe = config.strategies[0].instrument_universe
    assert universe is not None
    observed = datetime(2026, 9, 1, tzinfo=UTC)
    btc = _catalog_entry("BTC/USDT:USDT", "BTCUSDT", "USDT", "perpetual", "trading")
    eth = _catalog_entry("ETH/USDT:USDT", "ETHUSDT", "USDT", "perpetual", "trading")
    ignored = _catalog_entry("SOL/USDC:USDC", "SOLUSDC", "USDC", "perpetual", "trading")
    first = InstrumentCatalogSnapshot.from_entries([eth, ignored, btc], observed_at=observed)
    reordered = InstrumentCatalogSnapshot.from_entries([btc, eth, ignored], observed_at=observed)
    direct = InstrumentCatalogSnapshot(entries=(ignored, eth, btc), observed_at=observed)

    resolved = universe.resolve(first)

    assert resolved.instrument_ids == ("BTC/USDT:USDT", "ETH/USDT:USDT")
    assert resolved.snapshot_identity == reordered.identity
    assert resolved.snapshot_identity == direct.identity
    assert resolved.snapshot_identity.startswith("sha256:")


def test_dynamic_universe_excludes_an_instrument_without_a_complete_live_spec() -> None:
    universe = load_live_run_config(_FIXTURE).strategies[0].instrument_universe
    assert universe is not None
    complete = _catalog_entry("BTC/USDT:USDT", "BTCUSDT", "USDT", "perpetual", "trading")
    incomplete = InstrumentCatalogEntry(
        "UNKNOWN/USDT:USDT", "UNKNOWNUSDT", "USDT", "perpetual", "trading"
    )

    resolved = universe.resolve(InstrumentCatalogSnapshot.from_entries([complete, incomplete]))

    assert resolved.instrument_ids == ("BTC/USDT:USDT",)
    assert [spec.id for spec in resolved.instrument_specs] == ["BTC/USDT:USDT"]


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
            _catalog_entry("BTC/USDT:USDT", "BTCUSDT", "USDT", "perpetual", "trading"),
            _catalog_entry("ETH/USDT:USDT", "ETHUSDT", "USDT", "perpetual", "trading"),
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
async def test_mixed_policies_reach_distinct_strategy_orders_on_one_account(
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
        strategy["live"]["required_history_bars"] = 20
        strategy["strategy_params"] = {"lookback": 20, "stake_amount": 100.0}
    config_path = tmp_path / "binance.json"
    config_path.write_text(json.dumps(document), encoding="utf-8")
    monkeypatch.setenv("OHLRYN_FIXTURE_API_KEY", "fixture-api-key")
    monkeypatch.setenv("OHLRYN_FIXTURE_SECRET_KEY", "fixture-secret-key")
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
    assert set(intents) == {"momentum", "crossover"}
    assert intents["momentum"].order_type is OrderType.LIMIT
    assert intents["momentum"].time_in_force is TimeInForce.GTC
    assert intents["momentum"].timeout == timedelta(seconds=45)
    assert intents["crossover"].order_type is OrderType.MARKET
    assert intents["crossover"].time_in_force is None
    assert intents["momentum"].client_order_id != intents["crossover"].client_order_id


@pytest.mark.asyncio
async def test_runtime_loads_each_timeframe_at_its_declared_history_budget(
    tmp_path: Path,
) -> None:
    """The public map reaches venue loading without collapsing to one scalar."""

    document = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    strategy = document["strategies"][0]
    strategy["live"].pop("instrument_universe")
    strategy["instruments"] = ["BTC/USDT:USDT"]
    strategy["timeframe"] = "1h"
    strategy["live"].update(
        {
            "informative_timeframes": ["4h"],
            "required_history_bars": {"1h": 2, "4h": 8},
        }
    )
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

    # Both legacy declarations are below the common 1000-bar target. The
    # venue page limit is 1000; a leading shortfall is reported, not refused.
    # Startup prefetch is reused by both ticks in the same candle. Refreshes
    # resume when each timeframe advances, as the cadence tests verify.
    assert venue.requests == [
        ("BTC/USDT:USDT", "1h", 1000),
        ("BTC/USDT:USDT", "4h", 1000),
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
    # The paged read is the subject here: three requests, none over a page,
    # each picking up where the last left off. The fourth is the refresh that
    # follows it, and it asks for what has closed since -- nothing, on a clock
    # that has not moved -- plus the overlap.
    assert refreshed is not None and len(refreshed.candles) == 2
    assert [limit for limit, _since in requests] == [1000, 1000, 1, 2]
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


def _bars(opened: pd.DatetimeIndex) -> pd.DataFrame:
    """One flat candle per interval, shaped the way a venue answers."""

    return pd.DataFrame(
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


class _RecordingVenue(ReplayVenue):
    """A venue that publishes up to its own clock and remembers every request.

    Its clock is its own on purpose. A venue that is a few intervals behind the
    run reading it, or a few ahead, is not a venue that has stopped publishing,
    and the two are told apart here by moving one clock and not the other.
    """

    def __init__(
        self,
        published: Callable[[], pd.DataFrame],
        *,
        step: timedelta,
        clock: Callable[[], datetime],
    ) -> None:
        super().__init__(published(), step=step)
        self._published = published
        self._clock = clock
        self.requests: list[tuple[int, datetime | None]] = []

    async def fetch_ohlcv(self, symbol, timeframe, limit=1000, since=None):  # type: ignore[no-untyped-def]
        self.requests.append((limit, since))
        visible = self._published()
        visible = visible[visible.index <= pd.Timestamp(self._clock())]
        if since is not None:
            return visible[visible.index >= pd.Timestamp(since)].head(limit).copy()
        return visible.tail(limit).copy()

    @property
    def asked_for(self) -> list[int]:
        return [limit for limit, _since in self.requests]


def _source(
    venue: ReplayVenue,
    *,
    step: timedelta,
    label: str,
    budget: int,
    calendar_id: str,
    clock: Callable[[], datetime],
) -> VenueCandleSource:
    return VenueCandleSource(
        venue,
        limits={step: budget},
        labels={step: label},
        calendar=get_calendar(calendar_id),
        clock=clock,
    )


@pytest.mark.asyncio
async def test_a_refresh_asks_only_for_the_intervals_that_closed_since_the_last_read() -> None:
    """A run that already holds history pays for the gap, not for the window."""

    step = timedelta(minutes=15)
    opened = pd.date_range("2026-03-01", periods=900, freq=step, tz="UTC")
    published = _bars(opened)
    clock = {"now": opened[600].to_pydatetime() + timedelta(minutes=7)}
    venue = _RecordingVenue(lambda: published, step=step, clock=lambda: clock["now"])
    source = _source(
        venue,
        step=step,
        label="15m",
        budget=500,
        calendar_id="always_open",
        clock=lambda: clock["now"],
    )

    await source.fetch_candles("BTC/USDT:USDT", step)
    clock["now"] += 4 * step
    refreshed = await source.fetch_candles("BTC/USDT:USDT", step)

    assert venue.asked_for == [500, 6]
    # A trailing read, not a paged one: the bars a refresh wants are the newest
    # ones, which is what a venue answers when nothing says where to start.
    assert venue.requests[1][1] is None
    assert refreshed is not None and len(refreshed.candles) == 6


@pytest.mark.asyncio
async def test_a_series_the_venue_publishes_less_of_than_declared_still_refreshes() -> None:
    """Fewer bars than declared is an answer, not an unfinished read."""

    step = timedelta(hours=4)
    opened = pd.date_range("2026-03-01", periods=40, freq=step, tz="UTC")
    published = _bars(opened)
    clock = {"now": opened[-1].to_pydatetime() + timedelta(minutes=7)}
    venue = _RecordingVenue(lambda: published, step=step, clock=lambda: clock["now"])
    source = _source(
        venue,
        step=step,
        label="4h",
        budget=500,
        calendar_id="always_open",
        clock=lambda: clock["now"],
    )

    loaded = await source.fetch_candles("BTC/USDT:USDT", step)
    refreshed = await source.fetch_candles("BTC/USDT:USDT", step)

    assert loaded is not None and len(loaded.candles) == 40
    assert refreshed is not None and len(refreshed.candles) == 2
    # Without the second read being a refresh this is [500, 500], for the life
    # of the run, on every instrument a venue has not been listing for long.
    assert venue.asked_for == [500, 2]


@pytest.mark.asyncio
async def test_a_read_that_stopped_short_of_the_present_is_not_a_cursor() -> None:
    """A venue that has not caught up leaves the declared window to read again."""

    step = timedelta(minutes=15)
    opened = pd.date_range("2026-03-01", periods=900, freq=step, tz="UTC")
    published = _bars(opened)
    clock = {"now": opened[600].to_pydatetime() + timedelta(minutes=7)}
    venue = _RecordingVenue(
        lambda: published,
        step=step,
        clock=lambda: clock["now"] - 5 * step,
    )
    source = _source(
        venue,
        step=step,
        label="15m",
        budget=500,
        calendar_id="always_open",
        clock=lambda: clock["now"],
    )

    await source.fetch_candles("BTC/USDT:USDT", step)
    await source.fetch_candles("BTC/USDT:USDT", step)

    assert venue.asked_for == [500, 500]


@pytest.mark.asyncio
async def test_a_venue_clock_ahead_of_the_run_still_leaves_a_refresh_to_ask_for() -> None:
    """A cursor past this run's present is not a gap it can subtract against."""

    step = timedelta(minutes=15)
    opened = pd.date_range("2026-03-01", periods=900, freq=step, tz="UTC")
    published = _bars(opened)
    clock = {"now": opened[600].to_pydatetime() + timedelta(minutes=7)}
    venue = _RecordingVenue(
        lambda: published,
        step=step,
        clock=lambda: clock["now"] + 2 * step,
    )
    source = _source(
        venue,
        step=step,
        label="15m",
        budget=500,
        calendar_id="always_open",
        clock=lambda: clock["now"],
    )

    await source.fetch_candles("BTC/USDT:USDT", step)
    refreshed = await source.fetch_candles("BTC/USDT:USDT", step)

    assert venue.asked_for == [500, 2]
    assert refreshed is not None and len(refreshed.candles) == 2


@pytest.mark.asyncio
async def test_a_history_this_run_rejected_is_not_recorded_as_read() -> None:
    """A frame refused for its holes leaves nothing behind to refresh from."""

    step = timedelta(minutes=15)
    opened = pd.date_range("2026-03-01", periods=900, freq=step, tz="UTC")
    whole = _bars(opened)
    published = {"frame": whole.drop(index=opened[-3])}
    clock = {"now": opened[-1].to_pydatetime() + timedelta(minutes=7)}
    venue = _RecordingVenue(
        lambda: published["frame"],
        step=step,
        clock=lambda: clock["now"],
    )
    source = _source(
        venue,
        step=step,
        label="15m",
        budget=500,
        calendar_id="always_open",
        clock=lambda: clock["now"],
    )

    with pytest.raises(LiveConfigError, match="history is not contiguous"):
        await source.fetch_candles("BTC/USDT:USDT", step)
    published["frame"] = whole
    loaded = await source.fetch_candles("BTC/USDT:USDT", step)

    assert venue.asked_for == [500, 500]
    assert loaded is not None and len(loaded.candles) == 500


@pytest.mark.asyncio
async def test_a_venue_silent_through_a_closed_session_still_refreshes() -> None:
    """A weekend is not a read that stopped early, and the calendar says so."""

    step = timedelta(hours=1)
    grid = pd.date_range("2026-06-01", "2026-06-12 23:00", freq=step, tz="UTC")
    calendar = get_calendar("us_rth")
    opened = grid[intervals_overlap_open(calendar, grid, step)]
    published = _bars(opened)
    # A Saturday, twenty intervals after the last bar Friday's session closed.
    clock = {"now": opened[-1].to_pydatetime() + 20 * step + timedelta(minutes=7)}
    venue = _RecordingVenue(lambda: published, step=step, clock=lambda: clock["now"])
    source = _source(
        venue,
        step=step,
        label="1h",
        budget=20,
        calendar_id="us_rth",
        clock=lambda: clock["now"],
    )

    loaded = await source.fetch_candles("SPY", step)
    refreshed = await source.fetch_candles("SPY", step)

    assert loaded is not None and len(loaded.candles) == 20
    # Twenty intervals have passed since the newest bar and not one of them
    # could have closed, so the read that ended there ended at the present.
    assert refreshed is not None and len(refreshed.candles) == 22
    assert venue.asked_for[1] == 22
    assert venue.asked_for[0] > 22


@pytest.mark.asyncio
async def test_a_refresh_completes_the_history_the_provider_holds() -> None:
    """What a refresh returns is merged into the window, not put in its place."""

    step = timedelta(minutes=15)
    opened = pd.date_range("2026-03-01", periods=900, freq=step, tz="UTC")
    published = _bars(opened)
    clock = {"now": opened[600].to_pydatetime() + timedelta(minutes=7)}
    venue = _RecordingVenue(lambda: published, step=step, clock=lambda: clock["now"])
    provider = LiveCandleProvider(
        _source(
            venue,
            step=step,
            label="15m",
            budget=500,
            calendar_id="always_open",
            clock=lambda: clock["now"],
        ),
        max_candles={step: 800},
        clock=lambda: clock["now"],
    )

    await provider.refresh("BTC/USDT:USDT", step)
    clock["now"] += 3 * step
    held = await provider.refresh("BTC/USDT:USDT", step)

    assert venue.asked_for == [500, 5]
    assert held is not None
    assert _open_times(held) == list(opened[101:604])


@pytest.mark.asyncio
async def test_a_refresh_after_a_long_gap_reaches_back_past_the_declared_budget() -> None:
    """A gap wider than the window is still closed, because retention is wider."""

    step = timedelta(minutes=15)
    opened = pd.date_range("2026-03-01", periods=900, freq=step, tz="UTC")
    published = _bars(opened)
    clock = {"now": opened[600].to_pydatetime() + timedelta(minutes=7)}
    venue = _RecordingVenue(lambda: published, step=step, clock=lambda: clock["now"])
    provider = LiveCandleProvider(
        _source(
            venue,
            step=step,
            label="15m",
            budget=50,
            calendar_id="always_open",
            clock=lambda: clock["now"],
        ),
        max_candles={step: 800},
        clock=lambda: clock["now"],
    )

    await provider.refresh("BTC/USDT:USDT", step)
    clock["now"] += 100 * step
    held = await provider.refresh("BTC/USDT:USDT", step)

    # Fifty would have closed the near end of the gap and left the rest of it
    # as a hole in the middle of what the provider holds -- which nothing
    # downstream looks for, because the contiguity check reads only the frame
    # that came back.
    assert venue.asked_for == [50, 102]
    assert held is not None
    assert _open_times(held) == list(opened[551:701])


@pytest.mark.asyncio
async def test_a_forgotten_instrument_reloads_without_the_stale_frame_it_left() -> None:
    """A universe rotation's forget keeps a returning instrument's frame whole.

    Reproduces the review-session numbers directly: a 15m series with a 500
    declared budget and 800 retained, and a gap of 1100 intervals -- wider
    than one venue page -- between the instrument's last hold and its next
    read. Left cached, that gap is exactly the one the source cannot ask an
    incremental window across, so the merge below would union the stale
    frame with a fresh declared-window read and leave the span between them
    a hole nothing downstream looks for. ``forget`` empties the frame and
    the source's cursor first, so the merge has no stale frame to union with
    and the instrument reloads cold instead.
    """

    step = timedelta(minutes=15)
    opened = pd.date_range("2026-03-01", periods=2000, freq=step, tz="UTC")
    published = _bars(opened)
    clock = {"now": opened[600].to_pydatetime() + timedelta(minutes=7)}
    venue = _RecordingVenue(lambda: published, step=step, clock=lambda: clock["now"])
    source = _source(
        venue,
        step=step,
        label="15m",
        budget=500,
        calendar_id="always_open",
        clock=lambda: clock["now"],
    )
    provider = LiveCandleProvider(
        source,
        max_candles={step: 800},
        clock=lambda: clock["now"],
    )

    held = await provider.refresh("BTC/USDT:USDT", step)
    assert held is not None and len(held.candles) == 500

    provider.forget("BTC/USDT:USDT")
    assert provider._frames == {}
    assert source._loaded_through == {}

    clock["now"] += 1100 * step
    reloaded = await provider.refresh("BTC/USDT:USDT", step)

    assert venue.asked_for == [500, 500]
    assert reloaded is not None
    opens = _open_times(reloaded)
    # Contiguous: every interval between the frame's oldest and newest bar is
    # present, which a hole -- old bars on one side, new ones on the other,
    # with the 1100-interval gap between them -- would not be.
    assert opens == list(pd.date_range(opens[0], opens[-1], freq=step, tz="UTC"))


def _open_times(frame: object) -> list[datetime]:
    candles = frame.candles  # type: ignore[attr-defined]
    return [candle.open_time for candle in candles]


@pytest.mark.asyncio
async def test_a_refresh_that_does_not_reach_the_held_history_is_refused() -> None:
    """A short read that lands past the cursor takes the cursor down with it."""

    step = timedelta(minutes=15)
    opened = pd.date_range("2026-03-01", periods=900, freq=step, tz="UTC")
    published = _bars(opened)
    clock = {"now": opened[600].to_pydatetime() + timedelta(minutes=7), "skew": step * 0}
    venue = _RecordingVenue(
        lambda: published,
        step=step,
        clock=lambda: clock["now"] + clock["skew"],
    )
    source = _source(
        venue,
        step=step,
        label="15m",
        budget=500,
        calendar_id="always_open",
        clock=lambda: clock["now"],
    )

    await source.fetch_candles("BTC/USDT:USDT", step)
    # The venue's clock runs away from this run's by more than the overlap, so
    # the two bars a refresh asks for are two the held history does not touch.
    clock["skew"] = 5 * step
    with pytest.raises(LiveConfigError, match="does not reach the history this run holds"):
        await source.fetch_candles("BTC/USDT:USDT", step)
    loaded = await source.fetch_candles("BTC/USDT:USDT", step)

    # Refused, and then recovered without help: the third read is a cold one.
    assert venue.asked_for == [500, 2, 500]
    assert loaded is not None and len(loaded.candles) == 500


def test_a_bar_open_off_the_grid_does_not_spin_the_calendar_walk() -> None:
    """The gap walk makes progress on any two instants, or a live tick hangs."""

    step = timedelta(minutes=15)
    start = datetime(2026, 3, 1, tzinfo=UTC)
    # Two bar opens less than one timeframe apart once the walk has stepped off
    # the first: a venue only has to stamp one bar off the grid to produce it.
    previous, current = start, start + step + timedelta(minutes=7)
    answered: list[bool] = []
    walk = threading.Thread(
        target=lambda: answered.append(
            _gap_overlaps_open(previous, current, step, get_calendar("always_open"))
        ),
        daemon=True,
    )
    walk.start()
    walk.join(timeout=10)

    assert not walk.is_alive(), "the calendar gap walk did not terminate"
    assert answered == [True]


# --- 로컬 저장소 시드 ---


def _stored_feather(tmp_path, instrument_id, label, opened, closes):
    """백테스트가 읽는 그 레이아웃에 캔들 파일 하나를 쓴다."""

    from ohlryn.backtest.engine.data import resolve_data_file
    from ohlryn.backtest.engine.market import MarketType

    path = resolve_data_file(
        instrument_id,
        label,
        data_dir=tmp_path / "data",
        exchange="binance",
        market_type=MarketType.CRYPTO,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "date": opened,
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": [1.0] * len(closes),
        }
    ).to_feather(path)
    return path


async def test_a_stored_history_makes_the_first_venue_read_a_refresh(tmp_path) -> None:
    """저장소가 있으면 기동이 창 전체를 거래소에 묻지 않는다.

    한 주소를 여러 봇이 공유하면 기동마다 전 종목의 창을 다시 받는 것이
    거래소 예산을 넘긴다. 저장소는 그 창을 이미 갖고 있으므로, 첫 읽기는
    파일이 쓰인 뒤 마감된 봉만 물으면 된다.
    """

    from ohlryn.application.live.stored_candles import LocalCandleStore
    from ohlryn.backtest.engine.market import MarketType

    step = timedelta(days=1)
    opened = pd.date_range("2024-01-01", periods=30, freq=step, tz="UTC")
    closes = [float(100 + i) for i in range(len(opened))]
    frame = pd.DataFrame(
        {
            "date": opened,
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": [1.0] * len(opened),
        },
        index=opened,
    )
    # 저장소는 마지막 두 봉을 모른다 — 다운로드 이후 마감된 봉이다.
    _stored_feather(tmp_path, "BTC/USDT:USDT", "1d", opened[:-2], closes[:-2])

    requests: list[tuple[int, object]] = []

    class RecordingVenue(ReplayVenue):
        async def fetch_ohlcv(self, symbol, timeframe, limit=1000, since=None):
            requests.append((limit, since))
            visible = frame
            if since is not None:
                visible = visible[visible.index >= pd.Timestamp(since)]
                return visible.head(limit).copy()
            return visible.tail(limit).copy()

    source = VenueCandleSource(
        RecordingVenue(frame, step=step),
        limits={step: 30},
        labels={step: "1d"},
        calendar=get_calendar("always_open"),
        clock=lambda: opened[-1].to_pydatetime() + timedelta(hours=1),
        store=LocalCandleStore(
            directory=tmp_path / "data",
            exchange="binance",
            market_type=MarketType.CRYPTO,
        ),
    )

    loaded = await source.fetch_candles("BTC/USDT:USDT", step)

    assert loaded is not None
    # 저장된 28봉 + 거래소가 채운 2봉 = 선언한 30봉을 다 갖는다.
    assert len(loaded.candles) == 30
    assert loaded.candles[-1].open_time == opened[-1].to_pydatetime()
    # 그리고 거래소에는 창 전체가 아니라 증분만 물었다.
    assert len(requests) == 1
    asked_limit, _asked_since = requests[0]
    assert asked_limit < 30, f"증분이어야 한다, 받은 limit={asked_limit}"


async def test_a_current_stored_history_skips_the_first_venue_read(tmp_path) -> None:
    """마지막 마감 봉까지 저장돼 있으면 기동 중 거래소를 다시 묻지 않는다."""

    from ohlryn.application.live.stored_candles import LocalCandleStore
    from ohlryn.backtest.engine.market import MarketType

    step = timedelta(days=1)
    opened = pd.date_range("2024-01-01", periods=30, freq=step, tz="UTC")
    closes = [float(100 + i) for i in range(len(opened))]
    current_open = opened[-1].to_pydatetime()
    _stored_feather(tmp_path, "BTC/USDT:USDT", "1d", opened[:-1], closes[:-1])
    frame = pd.DataFrame(
        {
            "date": opened,
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": [1.0] * len(opened),
        },
        index=opened,
    )
    requests: list[int] = []

    class RecordingVenue(ReplayVenue):
        async def fetch_ohlcv(self, symbol, timeframe, limit=1000, since=None):
            requests.append(limit)
            return pd.DataFrame()

    source = VenueCandleSource(
        RecordingVenue(frame, step=step),
        limits={step: 30},
        labels={step: "1d"},
        calendar=get_calendar("always_open"),
        clock=lambda: current_open + timedelta(hours=1),
        store=LocalCandleStore(
            directory=tmp_path / "data",
            exchange="binance",
            market_type=MarketType.CRYPTO,
        ),
    )

    loaded = await source.fetch_candles("BTC/USDT:USDT", step)

    assert loaded is not None
    assert len(loaded.candles) == 29
    assert loaded.candles[-1].open_time == opened[-2].to_pydatetime()
    assert requests == []


async def test_a_current_stored_history_refreshes_after_the_next_candle_closes(tmp_path) -> None:
    """Skipping startup does not pin the source after time advances."""

    from ohlryn.application.live.stored_candles import LocalCandleStore
    from ohlryn.backtest.engine.market import MarketType

    step = timedelta(days=1)
    opened = pd.date_range("2024-01-01", periods=30, freq=step, tz="UTC")
    closes = [float(100 + i) for i in range(len(opened))]
    _stored_feather(tmp_path, "BTC/USDT:USDT", "1d", opened[:-1], closes[:-1])
    frame = pd.DataFrame(
        {
            "date": opened,
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": [1.0] * len(opened),
        },
        index=opened,
    )
    now = {"value": opened[-1].to_pydatetime() + timedelta(hours=1)}
    requests: list[int] = []

    class RecordingVenue(ReplayVenue):
        async def fetch_ohlcv(self, symbol, timeframe, limit=1000, since=None):
            requests.append(limit)
            return frame.tail(limit).copy()

    source = VenueCandleSource(
        RecordingVenue(frame, step=step),
        limits={step: 30},
        labels={step: "1d"},
        calendar=get_calendar("always_open"),
        clock=lambda: now["value"],
        store=LocalCandleStore(
            directory=tmp_path / "data",
            exchange="binance",
            market_type=MarketType.CRYPTO,
        ),
    )

    first = await source.fetch_candles("BTC/USDT:USDT", step)
    now["value"] += step
    second = await source.fetch_candles("BTC/USDT:USDT", step)

    assert first is not None and len(first.candles) == 29
    assert requests and requests[0] < 30
    assert second is not None and len(second.candles) < 30
    assert second.candles[-1].open_time == opened[-1].to_pydatetime()


def _seed_before_the_tail_read(store, instrument_id, label, timeframe, limit):
    """기동 seed가 저장 파일 전체를 봉으로 바꾸던 때의 경로 — 동일성 기준."""

    stored = store.read(instrument_id, label, timeframe)
    if stored is None:
        return None
    frame = pd.DataFrame(
        [
            {name: getattr(candle, name) for name in ("open_time", *_OHLCV_COLUMNS)}
            for candle in stored.candles
        ]
    ).rename(columns={"open_time": "date"})
    frame["date"] = pd.to_datetime(frame["date"], utc=True)
    return frame.sort_values("date").iloc[-limit:].reset_index(drop=True)


_OHLCV_COLUMNS = ("open", "high", "low", "close", "volume")


def _write_store_table(tmp_path, label, table):
    from ohlryn.backtest.engine.data import resolve_data_file
    from ohlryn.backtest.engine.market import MarketType

    path = resolve_data_file(
        "BTC/USDT:USDT",
        label,
        data_dir=tmp_path / "data",
        exchange="binance",
        market_type=MarketType.CRYPTO,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    table.reset_index(drop=True).to_feather(path)


def _store_table(periods, *, step, unit="ns", int_volume=False, shuffled=False):
    opened = pd.date_range("2024-01-01", periods=periods, freq=step, tz="UTC").as_unit(unit)
    closes = [100.0 + (i % 97) * 0.5 for i in range(periods)]
    volume = list(range(periods)) if int_volume else [float(i) / 3 for i in range(periods)]
    table = pd.DataFrame(
        {
            "date": opened,
            "open": closes,
            "high": [c + 1.25 for c in closes],
            "low": [c - 0.75 for c in closes],
            "close": closes,
            "volume": volume,
        }
    )
    return table.sample(frac=1.0, random_state=7) if shuffled else table


@pytest.mark.parametrize(
    ("periods", "limit", "table_options"),
    [
        pytest.param(400, 61, {}, id="longer-than-limit"),
        pytest.param(40, 61, {}, id="shorter-than-limit"),
        pytest.param(61, 61, {}, id="exactly-limit"),
        pytest.param(400, 61, {"unit": "ms", "int_volume": True}, id="ms-dates-int-volume"),
        pytest.param(400, 61, {"shuffled": True}, id="unsorted-file"),
    ],
)
def test_a_seed_from_the_stored_tail_is_the_seed_the_whole_file_gave(
    tmp_path, periods, limit, table_options
) -> None:
    """마지막 limit개만 봉으로 바꿔도 seed 표는 행·값·dtype까지 전과 같다."""

    from ohlryn.application.live.stored_candles import LocalCandleStore
    from ohlryn.backtest.engine.market import MarketType

    step = timedelta(minutes=15)
    table = _store_table(periods, step=step, **table_options)
    _write_store_table(tmp_path, "15m", table)
    store = LocalCandleStore(
        directory=tmp_path / "data", exchange="binance", market_type=MarketType.CRYPTO
    )
    source = VenueCandleSource(
        ReplayVenue(table.set_index("date", drop=False).sort_index(), step=step),
        limits={step: limit},
        labels={step: "15m"},
        calendar=get_calendar("always_open"),
        store=store,
    )

    seeded = source._seed("BTC/USDT:USDT", "15m", step, limit)
    expected = _seed_before_the_tail_read(store, "BTC/USDT:USDT", "15m", step, limit)

    assert seeded is not None
    assert len(seeded) == min(periods, limit)
    pd.testing.assert_frame_equal(seeded, expected, check_dtype=True, check_exact=True)


def test_a_seed_for_an_instrument_the_store_never_saw_is_still_none(tmp_path) -> None:
    from ohlryn.application.live.stored_candles import LocalCandleStore
    from ohlryn.backtest.engine.market import MarketType

    step = timedelta(minutes=15)
    store = LocalCandleStore(
        directory=tmp_path / "data", exchange="binance", market_type=MarketType.CRYPTO
    )
    table = _store_table(10, step=step)
    source = VenueCandleSource(
        ReplayVenue(table.set_index("date", drop=False), step=step),
        limits={step: 61},
        labels={step: "15m"},
        calendar=get_calendar("always_open"),
        store=store,
    )

    assert source._seed("BTC/USDT:USDT", "15m", step, 61) is None
    assert _seed_before_the_tail_read(store, "BTC/USDT:USDT", "15m", step, 61) is None


async def test_without_a_store_the_first_read_is_still_the_declared_window(tmp_path) -> None:
    """저장소를 선언하지 않은 문서의 동작은 그대로다."""

    step = timedelta(days=1)
    opened = pd.date_range("2024-01-01", periods=30, freq=step, tz="UTC")
    closes = [float(100 + i) for i in range(len(opened))]
    frame = pd.DataFrame(
        {
            "date": opened,
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": [1.0] * len(opened),
        },
        index=opened,
    )
    requests: list[int] = []

    class RecordingVenue(ReplayVenue):
        async def fetch_ohlcv(self, symbol, timeframe, limit=1000, since=None):
            requests.append(limit)
            return frame.tail(limit).copy()

    source = VenueCandleSource(
        RecordingVenue(frame, step=step),
        limits={step: 30},
        labels={step: "1d"},
        calendar=get_calendar("always_open"),
        clock=lambda: opened[-1].to_pydatetime() + timedelta(hours=1),
    )

    loaded = await source.fetch_candles("BTC/USDT:USDT", step)

    assert loaded is not None and len(loaded.candles) == 30
    assert requests == [30]


async def test_a_forgotten_instrument_returning_seeds_from_the_store_not_the_venue(
    tmp_path,
) -> None:
    """A rotation's forget makes a return cheap when the feather stays fresh.

    The design brief's cost claim for axis B is that a frequently-rotating
    universe does not pay the venue's full window on every return, because
    the shared refresh cron keeps each instrument's feather snapshot within
    about an hour of the present the whole time it is out. Checked here at
    the code level: forget the instrument the way the rotation point does,
    let a fresh store stand in for that cron-refreshed snapshot, and confirm
    the venue is asked for only the handful of bars the snapshot does not
    already have -- not the declared budget again.
    """

    from ohlryn.application.live.stored_candles import LocalCandleStore
    from ohlryn.backtest.engine.market import MarketType

    step = timedelta(minutes=15)
    opened = pd.date_range("2026-03-01", periods=2000, freq=step, tz="UTC")
    published = _bars(opened)
    clock = {"now": opened[600].to_pydatetime() + timedelta(minutes=7)}
    venue = _RecordingVenue(lambda: published, step=step, clock=lambda: clock["now"])
    source = VenueCandleSource(
        venue,
        limits={step: 500},
        labels={step: "15m"},
        calendar=get_calendar("always_open"),
        clock=lambda: clock["now"],
        store=LocalCandleStore(
            directory=tmp_path / "data",
            exchange="binance",
            market_type=MarketType.CRYPTO,
        ),
    )
    provider = LiveCandleProvider(
        source,
        max_candles={step: 800},
        clock=lambda: clock["now"],
    )

    await provider.refresh("BTC/USDT:USDT", step)
    provider.forget("BTC/USDT:USDT")
    clock["now"] += 1100 * step
    # The cron kept writing through the whole time the instrument was out;
    # the snapshot it leaves behind is missing only the last couple of bars.
    _stored_feather(tmp_path, "BTC/USDT:USDT", "15m", opened[:1699], [100.0] * 1699)

    reloaded = await provider.refresh("BTC/USDT:USDT", step)

    assert venue.asked_for[-1] < 10, f"expected a small incremental ask, got {venue.asked_for}"
    assert reloaded is not None
    opens = _open_times(reloaded)
    assert opens == list(pd.date_range(opens[0], opens[-1], freq=step, tz="UTC"))
    assert opens[-1] >= opened[1699].to_pydatetime()


def test_a_document_without_a_data_block_declares_no_store(tmp_path) -> None:
    from ohlryn.application.live.config import _candle_store

    assert _candle_store(None, tmp_path) is None


def test_a_declared_store_resolves_beside_the_document(tmp_path) -> None:
    from ohlryn.application.live.config import _candle_store

    store = _candle_store({"exchange": "binance"}, tmp_path)

    assert store is not None
    assert store.directory == (tmp_path / "data").resolve()
    assert store.exchange == "binance"

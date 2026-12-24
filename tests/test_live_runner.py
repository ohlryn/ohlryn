"""What one live process does between its first resource and its last.

Every run here is offline: the venue is the committed example's in-process one
or a fixture the test writes, no credential is real, and no test in this file
can open a socket. What is being pinned is the lifecycle -- what is acquired,
what is released, what survives a restart, and what a run without the order
opt-in cannot reach.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from _bot_configs import demo_venue_class, resolved_manifest_spec, with_strategy, write_bot
from _live_rounds import audit as _audit
from _live_rounds import tick as _tick
from _safety_state import (
    raw_safety_state,
    safety_state,
    write_running_safety,
    write_safety_state,
)

from ohlryn import __version__
from ohlryn.application.live.driver import decision_id
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.application.live.observation import Availability, ProcessStatus
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.cli import main
from ohlryn.models.trade import PositionSide, Trade

_EXAMPLE = Path(__file__).parents[1] / "examples" / "live-walkthrough"
_DIGEST = "f" * 64


pytestmark = pytest.mark.usefixtures("demo_credentials")


class _FixedClock:
    def __init__(self, now: datetime) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now

    def set(self, now: datetime) -> None:
        self._now = now


def _release_lock(tmp_path: Path, *, package_version: str = __version__) -> Path:
    path = tmp_path / "release.lock"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "semantic_fingerprint": _DIGEST,
                "verified_run_fingerprint": _DIGEST,
                "strategy_source_fingerprint": _DIGEST,
                "strategy_config_fingerprint": _DIGEST,
                "parameter_schedule_fingerprint": None,
                "data_fingerprint": _DIGEST,
                "execution_fingerprint": _DIGEST,
                "engine": {
                    "package_version": package_version,
                    "build_version": "demo-build",
                    "build_fingerprint": _DIGEST,
                },
                "generated_from": {"run_id": "demo-run", "manifest_fingerprint": _DIGEST},
                "verification": {"artifact_fingerprint": _DIGEST, "verdict": "verified"},
            }
        ),
        encoding="utf-8",
    )
    return path


def _fast_example(tmp_path: Path) -> Path:
    """A copy of the committed example, with its runtime redirected out of the checkout."""

    example = tmp_path / "example"
    document = example / "bot.jsonc"
    if not example.exists():
        shutil.copytree(_EXAMPLE, example, ignore=shutil.ignore_patterns("__pycache__"))
    return document


def _example(tmp_path: Path, **orders: object) -> list[str]:
    """The committed example, with its runtime redirected out of the checkout."""

    argv = [
        "--config",
        str(_fast_example(tmp_path)),
        "--runtime-dir",
        str(tmp_path / "runtime"),
        "--rounds",
        "1",
    ]
    return argv


def _checkpoint(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "runtime" / "checkpoint.json").read_text(encoding="utf-8"))


def _events(tmp_path: Path) -> list[dict]:
    path = tmp_path / "runtime" / "events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _expected_demo_entry_id(order: dict) -> str:
    created_at = datetime.fromisoformat(order["created_at"])
    closed_at = created_at.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    return decision_id("demo", "BTC/USDT:USDT", "el", closed_at)


async def test_startup_refuses_an_incomplete_open_order_snapshot(tmp_path: Path) -> None:
    """A conditional-order read failure cannot look like an empty account."""

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import SystemClock

    config = load_live_run_config(_EXAMPLE / "bot.jsonc", runtime_directory=tmp_path / "runtime")
    application = LiveApplication(compose_live_run(config), clock=SystemClock())
    venue = SimpleNamespace(
        get_open_orders=AsyncMock(return_value=[]),
        get_open_orders_strict=AsyncMock(side_effect=ValueError("conditional orders unavailable")),
    )
    coordinator = SimpleNamespace(recover=AsyncMock(return_value=()), orders=lambda: ())

    with pytest.raises(ValueError, match="conditional orders unavailable"):
        await application._recover(coordinator, venue)
    venue.get_open_orders_strict.assert_awaited_once_with()
    coordinator.recover.assert_not_awaited()


@pytest.mark.parametrize("venue_name", ["binance", "bybit"])
async def test_startup_rate_limited_open_snapshot_never_reaches_recovery(
    tmp_path: Path, venue_name: str
) -> None:
    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import BinanceRateLimited, BybitRateLimited, SystemClock

    application = LiveApplication(
        compose_live_run(load_live_run_config(_enabled_config(tmp_path))),
        clock=SystemClock(),
    )
    refusal = (
        BinanceRateLimited(-1003, "rate limited")
        if venue_name == "binance"
        else BybitRateLimited(10006, "rate limited")
    )
    venue = SimpleNamespace(get_open_orders_strict=AsyncMock(side_effect=refusal))
    coordinator = SimpleNamespace(recover=AsyncMock(), orders=lambda: ())

    with pytest.raises(type(refusal)):
        await application._recover(coordinator, venue)

    coordinator.recover.assert_not_awaited()


async def test_startup_resolves_a_managed_order_missing_from_open_orders(tmp_path: Path) -> None:
    """A fill during an outage must reach the ledger before strategy startup."""

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import ExecutionStatus, SystemClock

    config = load_live_run_config(_EXAMPLE / "bot.jsonc", runtime_directory=tmp_path / "runtime")
    application = LiveApplication(compose_live_run(config), clock=SystemClock())
    pending = SimpleNamespace(
        status=ExecutionStatus.PENDING,
        symbol="BTC/USDT:USDT",
        order_id="venue-1",
        client_order_id="managed-1",
    )
    terminal = object()
    venue = SimpleNamespace(
        get_open_orders=AsyncMock(return_value=[]),
        get_open_orders_strict=AsyncMock(return_value=[]),
        get_order=AsyncMock(return_value=terminal),
    )
    coordinator = SimpleNamespace(
        recover=AsyncMock(return_value=(pending,)),
        orders=lambda: (pending,),
        get_order=lambda client_order_id: pending,
        has_pending_fill_projection=lambda client_order_id: False,
        on_exchange_update=AsyncMock(),
    )

    await application._recover(coordinator, venue)

    venue.get_order.assert_awaited_once_with(
        symbol="BTC/USDT:USDT", order_id="venue-1", client_order_id="managed-1"
    )
    coordinator.on_exchange_update.assert_awaited_once_with(terminal)


async def test_startup_keeps_a_stream_fill_that_arrives_during_the_open_snapshot(
    tmp_path: Path,
) -> None:
    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import ExecutionStatus, SystemClock

    config = load_live_run_config(_EXAMPLE / "bot.jsonc", runtime_directory=tmp_path / "runtime")
    application = LiveApplication(compose_live_run(config), clock=SystemClock())
    pending = SimpleNamespace(
        status=ExecutionStatus.PENDING,
        symbol="BTC/USDT:USDT",
        order_id="venue-1",
        client_order_id="managed-1",
    )
    filled = SimpleNamespace(
        status=ExecutionStatus.FILLED,
        symbol=pending.symbol,
        order_id=pending.order_id,
        client_order_id=pending.client_order_id,
    )
    current = pending
    updates: list[object] = []

    async def apply(update: object) -> object:
        nonlocal current
        updates.append(update)
        if update.status is ExecutionStatus.FILLED:
            current = filled
        return current

    coordinator = SimpleNamespace(
        recover=AsyncMock(),
        orders=lambda: (current,),
        has_pending_fill_projection=lambda client_order_id: False,
        on_exchange_update=AsyncMock(side_effect=apply),
        # The stream's fill landed first, so the order is no longer resting and
        # the stale book cannot vouch for it.
        listed_as_known=lambda listed: frozenset(),
    )

    async def snapshot() -> list[object]:
        await coordinator.on_exchange_update(filled)
        return [pending]

    venue = SimpleNamespace(
        get_open_orders_strict=AsyncMock(side_effect=snapshot),
        get_order=AsyncMock(),
    )

    await application._recover(coordinator, venue, checkpoint_restored=True)

    coordinator.recover.assert_not_awaited()
    assert updates == [filled, pending]
    assert current is filled
    venue.get_order.assert_not_awaited()


@pytest.mark.parametrize("projection_pending", [False, True])
async def test_startup_accepts_a_stream_terminal_during_per_order_lookup(
    tmp_path: Path, projection_pending: bool
) -> None:
    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.errors import LiveVenueError
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import ExecutionStatus, SystemClock

    application = LiveApplication(
        compose_live_run(load_live_run_config(_enabled_config(tmp_path))),
        clock=SystemClock(),
    )
    pending = SimpleNamespace(
        status=ExecutionStatus.PENDING,
        symbol="BTC/USDT:USDT",
        order_id="venue-1",
        client_order_id="managed-1",
    )
    terminal = SimpleNamespace(**{**vars(pending), "status": ExecutionStatus.FILLED})
    current = pending

    async def apply(update: object) -> object:
        nonlocal current
        current = terminal
        return current

    coordinator = SimpleNamespace(
        recover=AsyncMock(return_value=(pending,)),
        orders=lambda: (current,),
        get_order=lambda client_order_id: current,
        has_pending_fill_projection=lambda client_order_id: projection_pending,
        may_never_have_been_placed=lambda client_order_id: False,
        on_exchange_update=AsyncMock(side_effect=apply),
    )

    async def lookup(**kwargs: object) -> None:
        await coordinator.on_exchange_update(terminal)
        return None

    venue = SimpleNamespace(
        get_open_orders_strict=AsyncMock(return_value=[]),
        get_order=AsyncMock(side_effect=lookup),
    )

    if projection_pending:
        with pytest.raises(LiveVenueError, match="managed-1"):
            await application._recover(coordinator, venue)
    else:
        await application._recover(coordinator, venue)

    assert current is terminal
    venue.get_order.assert_awaited_once()


@pytest.mark.parametrize("initial_status", ["pending", "terminal"])
async def test_startup_blocks_when_a_managed_fill_is_still_waiting_for_ledger_projection(
    tmp_path: Path, initial_status: str
) -> None:
    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.errors import LiveVenueError
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import ExecutionStatus, SystemClock

    application = LiveApplication(
        compose_live_run(load_live_run_config(_enabled_config(tmp_path))),
        clock=SystemClock(),
    )
    terminal = SimpleNamespace(
        status=ExecutionStatus.FILLED,
        symbol="BTC/USDT:USDT",
        order_id="venue-1",
        client_order_id="managed-1",
    )
    pending = SimpleNamespace(**{**vars(terminal), "status": ExecutionStatus.PENDING})
    current = pending if initial_status == "pending" else terminal

    async def apply(observation: object) -> object:
        nonlocal current
        current = terminal
        return current

    coordinator = SimpleNamespace(
        recover=AsyncMock(return_value=(current,)),
        orders=lambda: (current,),
        get_order=lambda client_order_id: current,
        has_pending_fill_projection=lambda client_order_id: True,
        on_exchange_update=AsyncMock(side_effect=apply),
    )
    venue = SimpleNamespace(
        get_open_orders_strict=AsyncMock(return_value=[]),
        get_order=AsyncMock(return_value=terminal),
    )

    with pytest.raises(LiveVenueError, match="managed-1.*unprojected fill"):
        await application._recover(coordinator, venue)


async def test_startup_keeps_an_unresolved_managed_order_out_of_strategy_decisions(
    tmp_path: Path,
) -> None:
    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.errors import LiveVenueError
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import ExecutionStatus, SystemClock

    config = load_live_run_config(_enabled_config(tmp_path))
    application = LiveApplication(compose_live_run(config), clock=SystemClock())
    pending = SimpleNamespace(
        status=ExecutionStatus.SUBMITTING,
        symbol="BTC/USDT:USDT",
        order_id=None,
        client_order_id="managed-1",
    )
    venue = SimpleNamespace(
        get_open_orders_strict=AsyncMock(return_value=[]),
        get_order=AsyncMock(return_value=None),
    )
    coordinator = SimpleNamespace(
        recover=AsyncMock(return_value=(pending,)),
        orders=lambda: (pending,),
        get_order=lambda client_order_id: pending,
        may_never_have_been_placed=lambda client_order_id: False,
    )

    with pytest.raises(LiveVenueError, match="managed-1"):
        await application._recover(coordinator, venue)


async def test_startup_leaves_an_order_the_venue_never_acknowledged_to_the_tick_loop(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The checkpoint a live account restarted into five times and never got past.

    A market close registered, refused by the connector before it was sent, and
    left `SUBMITTING`: no venue id, no fill, and a venue that answers "no such
    order" for its label. Startup refused it, and refusing also stopped the tick
    loop -- the one thing that closes such an order once the denial has held
    and the account agrees. So the run starts, and the loop closes it.
    """

    from _execution_doubles import NOW, MutableClock, RecordingExchange
    from _unacknowledged_orders import (
        GRACE,
        STUCK_CLOSE_ID,
        account_agrees,
        restored,
        stuck_close,
        tick_until,
    )

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import ExecutionStatus

    clock = MutableClock()
    application = LiveApplication(
        compose_live_run(load_live_run_config(_enabled_config(tmp_path))), clock=clock
    )
    exchange = RecordingExchange()
    coordinator = await restored(stuck_close(), exchange, clock)
    venue = SimpleNamespace(
        get_open_orders_strict=AsyncMock(return_value=[]),
        get_order=AsyncMock(return_value=None),
    )

    with caplog.at_level(logging.WARNING, logger="ohlryn.application.live.runner"):
        await application._recover(coordinator, venue, checkpoint_restored=True)

    venue.get_order.assert_awaited_once()
    assert STUCK_CLOSE_ID in caplog.text
    assert coordinator.get_order(STUCK_CLOSE_ID).status is ExecutionStatus.SUBMITTING

    await coordinator.tick(NOW)
    await account_agrees(coordinator, NOW + GRACE)
    await tick_until(coordinator, clock, NOW + GRACE + timedelta(seconds=20))

    assert coordinator.get_order(STUCK_CLOSE_ID).status is ExecutionStatus.REJECTED
    assert exchange.created == 0


def test_a_run_restarted_into_an_order_the_venue_never_acknowledged_starts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The whole startup, not only its recovery step, gets past such an order.

    The venue here answers "no such order" for anything it did not take, as
    Binance did for the stuck order of 2026-10-04. Before, `live run` refused
    with exit 2 on every restart; now it starts, says it is ready, and leaves
    the order for the tick loop -- the grace has not passed in one tick.
    """

    from dataclasses import replace

    from _unacknowledged_orders import STUCK_CLOSE_ID, stuck_entry

    from ohlryn.application.live.config import LIVE_RUN_READY_LINE
    from ohlryn.application.live.persistence import FileExecutionRepository
    from ohlryn.live import ExecutionCheckpoint

    config = _enabled_config(tmp_path)
    snapshot = replace(stuck_entry(), strategy_id="demo")
    asyncio.run(
        FileExecutionRepository(tmp_path / "runtime" / "checkpoint.json").save_checkpoint(
            ExecutionCheckpoint(
                revision=7,
                saved_at=snapshot.updated_at,
                orders=(snapshot,),
                unmatched_updates=(),
                pending_events=(),
                position_event_sequence=0,
            )
        )
    )

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0

    assert LIVE_RUN_READY_LINE in capsys.readouterr().out.splitlines()
    (kept,) = [o for o in _checkpoint(tmp_path)["orders"] if o["client_order_id"] == STUCK_CLOSE_ID]
    assert kept["status"] == "submitting"


def test_a_run_refuses_the_orders_left_queued_and_keeps_the_pause(tmp_path, capsys) -> None:
    """An order command waiting in the inbox was asked for while no bot could act on it.

    Sent at start-up it would go out however long after the operator asked.
    It is refused instead. A pause left queued is a setting, and is applied.
    """

    from ohlryn.application.live.control import ControlStore, parse_command

    config = _enabled_config(tmp_path)
    inbox = ControlStore(tmp_path / "runtime")
    inbox.accept(
        parse_command(
            {"request_id": "stale-close", "action": "close_position", "instrument_id": "BTCUSDT"}
        )
    )
    inbox.accept(parse_command({"request_id": "pause", "action": "stop"}))

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0

    stale = inbox.get("stale-close")
    assert stale["status"] == "rejected"
    assert stale["error"]["code"] == "bot_not_running"
    assert inbox.get("pause")["status"] == "completed"
    assert inbox.status()["paused"] is True


@pytest.mark.parametrize(
    "changes",
    [
        {"order_id": "venue-1"},
        {"cumulative_filled_quantity": 0.0005, "cumulative_filled_quote": 42.5},
        {"order_type": "LIMIT", "price": 84_000.0},
        {"rests": True},
        {"order_type": "STOP_MARKET", "price": 84_000.0, "rests": True},
        {"label": False},
    ],
    ids=["venue-id", "partly-filled", "limit", "resting", "conditional", "no-label-venue"],
)
@pytest.mark.parametrize("path", ["startup", "stream-reconnection"])
async def test_recovery_still_refuses_a_missing_order_that_certainly_existed(
    tmp_path: Path, changes: dict, path: str
) -> None:
    """A venue id or a fill proves the order existed; a resting one can hide from a lookup.

    Neither is the shape a denial can settle, and a venue that never stored the
    label cannot deny anything by it. All of them still stop the run.
    """

    from dataclasses import replace

    from _execution_doubles import (
        MemoryEventSink,
        MemoryRepository,
        MutableClock,
        RecordingExchange,
    )
    from _unacknowledged_orders import stuck_close

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.errors import LiveVenueError
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import ExecutionCheckpoint, LiveExecutionCoordinator
    from ohlryn.live.exchange.declarations import VenueDeclarations
    from ohlryn.models.trade import OrderType

    changes = dict(changes)
    sends_label = changes.pop("label", True)
    if "order_type" in changes:
        changes["order_type"] = OrderType[changes["order_type"]]
    snapshot = stuck_close(**changes)
    repository = MemoryRepository()
    repository.checkpoint = ExecutionCheckpoint(
        revision=7,
        saved_at=snapshot.updated_at,
        orders=(snapshot,),
        unmatched_updates=(),
        pending_events=(),
        position_event_sequence=0,
    )
    clock = MutableClock()
    exchange = RecordingExchange()
    coordinator = LiveExecutionCoordinator(
        exchange=exchange,  # type: ignore[arg-type]
        repository=repository,
        event_sink=MemoryEventSink(),
        clock=clock,
        declarations=replace(VenueDeclarations.of(exchange), client_order_id_supported=sends_label),
    )
    await coordinator.recover([])
    composition = compose_live_run(load_live_run_config(_enabled_config(tmp_path)))
    application = LiveApplication(composition, clock=clock)
    lookup = AsyncMock(return_value=None)

    with pytest.raises(LiveVenueError, match=snapshot.client_order_id):
        if path == "startup":
            venue = SimpleNamespace(
                get_open_orders_strict=AsyncMock(return_value=[]), get_order=lookup
            )
            await application._recover(coordinator, venue, checkpoint_restored=True)
        else:
            application._composition = SimpleNamespace(venue=SimpleNamespace(get_order=lookup))
            await application._reconcile_stream_gap(coordinator)
    lookup.assert_awaited_once()


async def _restored_for_recovery(tmp_path: Path, *snapshots, sink=None):
    """A coordinator restored from a checkpoint holding these orders, and the run it recovers."""

    from _execution_doubles import (
        NOW,
        MemoryEventSink,
        MemoryRepository,
        MutableClock,
        RecordingExchange,
    )

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import ExecutionCheckpoint, LiveExecutionCoordinator

    clock = MutableClock()
    coordinator = LiveExecutionCoordinator(
        exchange=RecordingExchange(),  # type: ignore[arg-type]
        repository=MemoryRepository(
            ExecutionCheckpoint(
                revision=7,
                saved_at=NOW,
                orders=snapshots,
                unmatched_updates=(),
                pending_events=(),
                position_event_sequence=0,
            )
        ),
        event_sink=MemoryEventSink() if sink is None else sink,
        clock=clock,
    )
    await coordinator.recover([])
    composition = compose_live_run(load_live_run_config(_enabled_config(tmp_path)))
    return coordinator, LiveApplication(composition, clock=clock)


def _open_book(listed, lookups=None, *, complete: bool = True):
    """A venue showing ``listed`` as its open orders and answering lookups, counting them."""

    from ohlryn.live.exchange.base import UnsupportedOperation

    reads: list[str] = []
    answers = dict(lookups or {})

    async def strict_listing():
        if not complete:
            raise UnsupportedOperation("this venue has no complete open-order listing")
        return list(listed)

    async def listing():
        return list(listed)

    async def lookup(*, symbol, order_id=None, client_order_id=None):
        reads.append(client_order_id)
        return answers.get(client_order_id)

    venue = SimpleNamespace(
        get_open_orders_strict=strict_listing, get_open_orders=listing, get_order=lookup
    )
    return venue, reads


async def test_startup_recovery_lets_the_open_book_answer_for_orders_resting_as_known(
    tmp_path: Path,
) -> None:
    """A restart into a grid asks only about the levels the open book does not vouch for.

    Each level was a lookup of its own -- two requests on Bybit -- although the
    startup had just read the whole book. Forty levels held a restart for 7.7
    seconds before any strategy started. The book now answers for a level shown
    exactly as the checkpoint left it; one missing from it is still asked about,
    since missing is not finished.
    """

    from _resting_orders import resting, venue_row

    from ohlryn.live import ExecutionStatus, OrderStatus

    levels = [resting(index) for index in range(4)]
    gone = levels[3]
    coordinator, application = await _restored_for_recovery(tmp_path, *levels)
    venue, reads = _open_book(
        [venue_row(level) for level in levels[:3]],
        {gone.client_order_id: venue_row(gone, status=OrderStatus.CANCELED)},
    )

    await application._recover(coordinator, venue, checkpoint_restored=True)

    assert reads == [gone.client_order_id]
    assert coordinator.get_order(gone.client_order_id).status is ExecutionStatus.CANCELED
    for level in levels[:3]:
        assert coordinator.get_order(level.client_order_id).status is ExecutionStatus.PENDING


async def test_startup_recovery_still_asks_about_a_fill_the_open_book_shows_first(
    tmp_path: Path,
) -> None:
    """The book is compared with the checkpoint before it is applied, not after.

    Applied first, a partial fill it shows would already be the coordinator's
    own and look known -- and the lookup that fetches its fill detail skipped.
    """

    from _resting_orders import resting, venue_row

    from ohlryn.live import OrderStatus

    levels = [resting(index) for index in range(2)]
    partly = venue_row(levels[0], status=OrderStatus.PARTIALLY_FILLED, executed_quantity=0.4)
    coordinator, application = await _restored_for_recovery(tmp_path, *levels)
    venue, reads = _open_book([partly, venue_row(levels[1])], {levels[0].client_order_id: partly})

    await application._recover(coordinator, venue, checkpoint_restored=True)

    assert reads == [levels[0].client_order_id]
    assert coordinator.get_order(levels[0].client_order_id).cumulative_filled_quantity == 0.4


async def test_startup_and_reconnection_project_only_new_fill_quantity(tmp_path: Path) -> None:
    from dataclasses import replace

    from _execution_doubles import MemoryEventSink
    from _resting_orders import resting, venue_row

    from ohlryn.live import ExecutionEventKind, OrderStatus

    order = resting(0)
    first = venue_row(order, status=OrderStatus.PARTIALLY_FILLED, executed_quantity=0.4)
    later = venue_row(order, status=OrderStatus.PARTIALLY_FILLED, executed_quantity=0.7)
    sink = MemoryEventSink()
    coordinator, application = await _restored_for_recovery(tmp_path, order, sink=sink)
    venue, reads = _open_book([], {order.client_order_id: first})
    application._composition = replace(application._composition, venue=venue)

    def fills() -> list[float]:
        return [
            event.fill_quantity
            for event in sink.events
            if event.kind is ExecutionEventKind.FILL_APPLIED
        ]

    await application._recover(coordinator, venue, checkpoint_restored=True)
    assert fills() == pytest.approx([0.4])

    await application._reconcile_stream_gap(coordinator)
    assert fills() == pytest.approx([0.4])
    assert reads == [order.client_order_id] * 2

    venue, later_reads = _open_book([], {order.client_order_id: later})
    application._composition = replace(application._composition, venue=venue)
    await application._reconcile_stream_gap(coordinator)

    assert fills() == pytest.approx([0.4, 0.3])
    assert later_reads == [order.client_order_id]
    assert coordinator.get_order(order.client_order_id).cumulative_filled_quantity == 0.7


async def test_startup_recovery_still_asks_about_a_triggered_conditional_order(
    tmp_path: Path,
) -> None:
    """A triggered stop may stay listed while the order it became fills.

    Only the lookup follows it to that order, and at startup no poll ran while
    the process was down, so the book does not answer for it even when it shows
    the order exactly as the checkpoint left it.
    """

    from _resting_orders import resting, venue_row

    from ohlryn.models.trade import OrderType

    stop = resting(
        0, order_type=OrderType.STOP_MARKET, time_in_force=None, conditional_triggered=True
    )
    level = resting(1)
    coordinator, application = await _restored_for_recovery(tmp_path, stop, level)
    listed = venue_row(stop, conditional_triggered=True)
    venue, reads = _open_book([listed, venue_row(level)], {stop.client_order_id: listed})

    await application._recover(coordinator, venue, checkpoint_restored=True)

    assert reads == [stop.client_order_id]


async def test_startup_recovery_asks_about_every_order_without_a_complete_book(
    tmp_path: Path,
) -> None:
    """A listing that may leave orders out cannot vouch for the ones it shows."""

    from _resting_orders import resting, venue_row

    levels = [resting(index) for index in range(3)]
    coordinator, application = await _restored_for_recovery(tmp_path, *levels)
    rows = [venue_row(level) for level in levels]
    venue, reads = _open_book(rows, {row.client_order_id: row for row in rows}, complete=False)

    await application._recover(coordinator, venue, checkpoint_restored=True)

    assert sorted(reads) == sorted(level.client_order_id for level in levels)


async def test_stream_reconnection_leaves_an_order_the_venue_never_acknowledged_open(
    tmp_path: Path,
) -> None:
    """The reconnection audit and the cleanup it feeds must not wait on each other.

    The audit that follows a reconnection is what records the position match
    the tick loop needs before it closes such an order. Refusing the order here
    failed that audit on every tick, so the match never came.
    """

    from _execution_doubles import MutableClock, RecordingExchange
    from _unacknowledged_orders import STUCK_CLOSE_ID, restored, stuck_close

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import ExecutionStatus

    clock = MutableClock()
    application = LiveApplication(
        compose_live_run(load_live_run_config(_enabled_config(tmp_path))), clock=clock
    )
    coordinator = await restored(stuck_close(), RecordingExchange(), clock)
    lookup = AsyncMock(return_value=None)
    application._composition = SimpleNamespace(venue=SimpleNamespace(get_order=lookup))

    await application._reconcile_stream_gap(coordinator)

    lookup.assert_awaited_once()
    assert coordinator.get_order(STUCK_CLOSE_ID).status is ExecutionStatus.SUBMITTING


@pytest.mark.parametrize("outcome", ["adopted", "missing", "projection_pending"])
@pytest.mark.parametrize("symbol", ["BTC/USDT:USDT", "ETH/USDT:USDT"])
async def test_startup_looks_up_and_adopts_a_grid_attempt_saved_before_checkpoint(
    tmp_path: Path,
    outcome: str,
    symbol: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.errors import LiveVenueError
    from ohlryn.application.live.grid_state import grid_attempt_record
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import OrderIntent, OrderSide, SystemClock
    from ohlryn.models.trade import OrderType

    application = LiveApplication(
        compose_live_run(load_live_run_config(_enabled_config(tmp_path))),
        clock=SystemClock(),
    )
    intent = OrderIntent(
        client_order_id="prepared-grid-1",
        symbol=symbol,
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        amount=2.0,
        price=90.0,
        strategy_id="demo",
        rests=True,
        tag="1:L:90",
    )
    store = SqliteTradeStore(tmp_path / "grid-trades.db")
    try:
        await store.set_kv(
            f"grid_ladder:demo:{symbol}",
            {
                "attempt_ids": [intent.client_order_id],
                "prepared_attempts": {
                    intent.client_order_id: grid_attempt_record(intent),
                },
            },
        )
        observed = None if outcome == "missing" else object()
        venue = SimpleNamespace(
            get_open_orders_strict=AsyncMock(return_value=[]),
            get_order=AsyncMock(return_value=observed),
        )
        coordinator = SimpleNamespace(
            recover=AsyncMock(return_value=()),
            orders=lambda: (),
            get_order=lambda client_order_id: None,
            adopt_prepared=AsyncMock(),
            has_pending_fill_projection=lambda client_order_id: outcome == "projection_pending",
        )

        if outcome == "projection_pending":
            with pytest.raises(LiveVenueError, match="unprojected fill"):
                await application._recover(coordinator, venue, store=store)
        else:
            await application._recover(coordinator, venue, store=store)

        venue.get_order.assert_awaited_once_with(
            symbol=symbol, order_id=None, client_order_id=intent.client_order_id
        )
        if outcome != "missing":
            coordinator.adopt_prepared.assert_awaited_once_with(intent, observed)
        else:
            coordinator.adopt_prepared.assert_not_awaited()
            assert "new Grid exposure remains blocked" in caplog.text
    finally:
        store.close()


async def test_startup_adopts_a_dropped_grid_symbol_with_its_venue_spelling(
    tmp_path: Path,
) -> None:
    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.grid_state import grid_attempt_record
    from ohlryn.application.live.persistence import FileExecutionRepository, JsonlEventSink
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import (
        ExchangeOrder,
        ExchangePositionSide,
        InstrumentSymbols,
        LiveExecutionCoordinator,
        OrderIntent,
        OrderSide,
        OrderStatus,
        SystemClock,
        TimeInForce,
    )
    from ohlryn.models.trade import OrderType

    application = LiveApplication(
        compose_live_run(load_live_run_config(_enabled_config(tmp_path))),
        clock=SystemClock(),
    )
    intent = OrderIntent(
        client_order_id="prepared-grid-eth",
        symbol="ETH/USDT:USDT",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        amount=2.0,
        price=90.0,
        strategy_id="demo",
        rests=True,
        tag="1:L:90",
    )
    observed = ExchangeOrder(
        order_id="venue-eth",
        client_order_id=intent.client_order_id,
        symbol="ETHUSDT",
        status=OrderStatus.PENDING,
        type=OrderType.LIMIT,
        side=OrderSide.BUY,
        position_side=ExchangePositionSide.BOTH,
        price=90.0,
        avg_price=0.0,
        orig_qty=2.0,
        exec_qty=0.0,
        exec_quote=0.0,
        time_in_force=TimeInForce.GTC,
        updated_at=datetime.now(UTC),
    )
    venue = SimpleNamespace(
        clean_symbol=lambda symbol: symbol.split(":", maxsplit=1)[0].replace("/", ""),
        get_open_orders_strict=AsyncMock(return_value=[]),
        get_order=AsyncMock(return_value=observed),
    )
    store = SqliteTradeStore(tmp_path / "trades.db")
    try:
        await store.set_kv(
            f"grid_ladder:demo:{intent.symbol}",
            {
                "attempt_ids": [intent.client_order_id],
                "prepared_attempts": {intent.client_order_id: grid_attempt_record(intent)},
            },
        )
        symbols = InstrumentSymbols.bind(["BTC/USDT:USDT"], venue.clean_symbol)
        await application._bind_saved_grid_symbols(store, symbols, venue)
        coordinator = LiveExecutionCoordinator(
            venue,
            FileExecutionRepository(tmp_path / "checkpoint.json"),
            JsonlEventSink(tmp_path / "events.jsonl"),
            instrument_symbols=symbols,
        )
        await coordinator.recover([])

        await application._recover(coordinator, venue, store=store, checkpoint_restored=True)

        assert coordinator.get_order(intent.client_order_id) is not None
        assert coordinator.get_order(intent.client_order_id).symbol == intent.symbol
        venue.get_order.assert_awaited_once_with(
            symbol=intent.symbol, order_id=None, client_order_id=intent.client_order_id
        )
    finally:
        store.close()


async def test_startup_recovers_only_proven_unfilled_retired_grid_attempts(tmp_path: Path) -> None:
    from dataclasses import replace

    from _execution_doubles import NOW
    from _resting_orders import resting, venue_row

    from ohlryn.application.live.persistence import JsonlEventSink, RuntimeDirectory
    from ohlryn.live import (
        ExecutionEvent,
        ExecutionEventKind,
        ExecutionEventSeverity,
        ExecutionOrderRole,
        ExecutionStatus,
    )
    from ohlryn.live._order_identity import new_grid_order_id
    from ohlryn.models.trade import OrderType

    coordinator, app = await _restored_for_recovery(tmp_path)
    runtime = RuntimeDirectory(app._composition.config.runtime.directory)
    sink = JsonlEventSink(runtime.event_log_path)
    retired, partial, foreign, unknown, conflict, active = [new_grid_order_id() for _ in range(6)]

    def cancellation(identity: str) -> ExecutionEvent:
        return ExecutionEvent(
            event_id=f"{identity}:3",
            kind=ExecutionEventKind.TERMINAL_CONFIRMED,
            severity=ExecutionEventSeverity.INFO,
            client_order_id=identity,
            order_id=f"venue-{identity}",
            symbol="BTC/USDT:USDT",
            occurred_at=NOW,
            status=ExecutionStatus.CANCELED,
            strategy_id="demo",
            role=ExecutionOrderRole.PRIMARY,
            order_type=OrderType.LIMIT,
        )

    canceled = cancellation(retired)
    await sink.emit(canceled)
    await sink.emit(canceled)  # Redelivery is allowed.
    await sink.emit(replace(cancellation(partial), cumulative_filled_quantity=1.0))
    await sink.emit(replace(cancellation(foreign), strategy_id="other"))
    await sink.emit(cancellation(active))
    await sink.emit(cancellation(conflict))
    await sink.emit(replace(cancellation(conflict), order_id="different-order"))
    store = SqliteTradeStore(tmp_path / "grid-trades.db")
    try:
        key = f"grid_ladder:demo:{canceled.symbol}"
        ids = [retired, partial, foreign, unknown, conflict, active]
        await store.set_kv(key, {"attempt_ids": ids, "prepared_attempts": {}})
        venue, _ = _open_book([venue_row(resting(1, client_order_id=active))])
        await app._recover(coordinator, venue, store=store, checkpoint_restored=True)
        state = await store.get_kv(key)
        assert state["confirmed_terminal_ids"] == [retired]
        assert state["attempt_ids"] == ids
    finally:
        store.close()


async def test_startup_preserves_confirmed_grid_cancel_before_checkpoint_retirement(
    tmp_path: Path,
) -> None:
    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import ExecutionStatus, SystemClock

    application = LiveApplication(
        compose_live_run(load_live_run_config(_enabled_config(tmp_path))),
        clock=SystemClock(),
    )
    store = SqliteTradeStore(tmp_path / "grid-trades.db")
    key = "grid_ladder:demo:BTC/USDT:USDT"
    terminal = SimpleNamespace(
        client_order_id="old-grid-entry",
        order_id="venue-1",
        symbol="BTC/USDT:USDT",
        strategy_id="demo",
        status=ExecutionStatus.CANCELED,
        cumulative_filled_quantity=0.0,
    )
    try:
        await store.set_kv(key, {"attempt_ids": [terminal.client_order_id]})
        coordinator = SimpleNamespace(
            recover=AsyncMock(return_value=()),
            orders=lambda: (terminal,),
            get_order=lambda client_order_id: terminal,
            has_pending_fill_projection=lambda client_order_id: False,
        )
        venue = SimpleNamespace(get_open_orders_strict=AsyncMock(return_value=[]))

        await application._recover(coordinator, venue, store=store)

        state = await store.get_kv(key)
        assert state["confirmed_terminal_ids"] == [terminal.client_order_id]
        state["prepared_attempts"] = {terminal.client_order_id: {"retired": True}}
        await store.set_kv(key, state)
        retired = SimpleNamespace(
            recover=AsyncMock(return_value=()),
            orders=lambda: (),
            get_order=lambda client_order_id: None,
        )
        venue.get_order = AsyncMock()

        await application._recover(retired, venue, store=store)

        venue.get_order.assert_not_awaited()
    finally:
        store.close()


def _write_running_safety(runtime: Path) -> None:
    write_running_safety(runtime)


def test_the_default_run_never_reaches_the_venues_order_endpoint(tmp_path: Path, capsys) -> None:
    """기본 실행은 주문을 보내지 않는다 -- 보내지 않기로 한 것이 아니라 못 한다.

    예제 전략은 닫힌 캔들마다 진입을 원한다. 그런데도 거래소에 아무것도 닿지
    않아야 한다. 실행이 쥐고 있는 것이 주문 메서드가 없는 능력이기 때문이다.
    두 tick이 같은 캔들 안에서 돌므로 결정은 한 번이고, 억제도 한 번이다.
    """

    assert main(["live", "run", *_example(tmp_path)]) == 0

    out = capsys.readouterr().out
    assert "orders: disabled" in out
    assert "0 submitted, 0 cancelled, 1 suppressed, 0 refused" in out
    # 등록된 주문이 없으므로 저장할 상태도 없다. 체크포인트는 쓰이지 않는다.
    assert not (tmp_path / "runtime" / "checkpoint.json").exists()
    assert _events(tmp_path) == []


def test_a_finished_run_answers_for_itself_while_it_is_still_the_run(tmp_path: Path) -> None:
    """관측은 런 자신에게 묻는다. 런이 끝나면 답할 사람도 함께 사라진다.

    이전에는 이 값들을 런이 남긴 문서에서 읽었다. 그 문서는 프로세스 경계를
    넘기려고 있었고 경계가 사라졌으므로, 읽는 쪽도 런 안으로 들어온다 -- 실제
    배포에서 이 API 를 호스팅하는 서비스가 서 있는 바로 그 자리다.
    """

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import SystemClock

    config = load_live_run_config(_fast_example(tmp_path), runtime_directory=tmp_path / "runtime")
    application = LiveApplication(compose_live_run(config), clock=SystemClock())

    summary = asyncio.run(application.run(rounds=2))
    snapshot = asyncio.run(application.observations.snapshot())

    assert summary.tasks >= 1
    assert snapshot.process.availability is Availability.AVAILABLE
    process = snapshot.process.value
    assert process is not None
    assert process.status is ProcessStatus.STOPPED
    assert process.heartbeats >= 0
    evidence = snapshot.evidence.value
    assert evidence is not None
    assert evidence.suppressed == 1
    assert evidence.refused == 0
    assert evidence.limit_breaches == 0

    monitor = asyncio.run(application.market.read())
    assert monitor.availability is Availability.AVAILABLE
    assert monitor.value is not None
    assert monitor.value.account.availability is Availability.UNAVAILABLE
    assert monitor.value.account.reason is not None
    assert monitor.value.strategies.value is not None
    assert monitor.value.strategies.value[0].strategy_id == "demo-momentum"
    assert monitor.value.strategies.value[0].instruments[0].current_price.value is not None


@pytest.mark.asyncio
async def test_read_only_run_isolates_one_legacy_order_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """한 legacy identity가 같은 tick의 다른 managed order 관찰을 막지 않는다."""

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.persistence import FileExecutionRepository, JsonlEventSink
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import (
        ExchangeOrder,
        ExchangePositionSide,
        InvalidClientOrderIdentity,
        LiveExecutionCoordinator,
        OrderIntent,
        OrderSide,
        OrderStatus,
        Secret,
        SystemClock,
        TimeInForce,
    )
    from ohlryn.models.trade import OrderType

    sys.path.insert(0, str(_EXAMPLE / "workspace"))
    try:
        from demo_venue import make_connector
    finally:
        sys.path.remove(str(_EXAMPLE / "workspace"))

    config = _fixture_config(tmp_path, monkeypatch, strategy=_QUIET_STRATEGY)
    composition = compose_live_run(load_live_run_config(config))
    seed_venue = make_connector(api_key=Secret("seed-key"), secret_key=Secret("seed-secret"))

    async def accept_pending(**kwargs):
        return ExchangeOrder(
            order_id=f"seed-{kwargs['client_order_id']}",
            client_order_id=kwargs["client_order_id"],
            symbol=kwargs["symbol"],
            status=OrderStatus.PENDING,
            type=OrderType(kwargs["order_type"]),
            side=OrderSide(kwargs["side"]),
            position_side=ExchangePositionSide.BOTH,
            price=kwargs["price"],
            avg_price=0.0,
            orig_qty=kwargs["amount"],
            exec_qty=0.0,
            exec_quote=0.0,
            time_in_force=TimeInForce.GTC,
            updated_at=datetime.now(UTC),
        )

    seed_venue.create_order = accept_pending  # type: ignore[method-assign]
    coordinator = LiveExecutionCoordinator(
        seed_venue,
        FileExecutionRepository(tmp_path / "runtime" / "checkpoint.json"),
        JsonlEventSink(tmp_path / "runtime" / "events.jsonl"),
    )
    legacy_client_id = "binance-doge-plumbing-canary:DOGE_USDT_USDT:el:1787868480"
    healthy_client_id = "healthy-order"
    for client_order_id in (legacy_client_id, healthy_client_id):
        await coordinator.submit(
            OrderIntent(
                client_order_id=client_order_id,
                symbol="BTC/USDT:USDT",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                amount=1.0,
                price=100.0,
            )
        )

    observed: list[str] = []
    original_get_order = composition.venue.get_order

    async def observe_order(**kwargs):
        client_order_id = kwargs["client_order_id"]
        observed.append(client_order_id)
        if client_order_id == legacy_client_id:
            raise InvalidClientOrderIdentity("restored Binance client id is too long")
        return await original_get_order(**kwargs)

    composition.venue.get_order = observe_order  # type: ignore[method-assign]
    application = LiveApplication(composition, clock=SystemClock())

    summary = await application.run(rounds=1)

    assert summary.tasks >= 1
    # Startup now probes each recovered order before the first tick. The
    # passive tick repeats the read so it can notice later fills.
    assert observed == [legacy_client_id, healthy_client_id] * 2


@pytest.mark.asyncio
async def test_the_notifier_reads_orders_from_the_recovered_coordinator_book(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """알림기는 checkpoint 파일이 아니라 복구를 마친 코디네이터 장부를 받는다."""

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.persistence import FileExecutionRepository, JsonlEventSink
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import (
        ExchangeOrder,
        ExchangePositionSide,
        LiveExecutionCoordinator,
        OrderIntent,
        OrderSide,
        OrderStatus,
        Secret,
        SystemClock,
        TimeInForce,
    )
    from ohlryn.models.trade import OrderType

    sys.path.insert(0, str(_EXAMPLE / "workspace"))
    try:
        from demo_venue import make_connector
    finally:
        sys.path.remove(str(_EXAMPLE / "workspace"))

    config = _fixture_config(tmp_path, monkeypatch, strategy=_QUIET_STRATEGY)
    composition = compose_live_run(load_live_run_config(config))
    seed_venue = make_connector(api_key=Secret("seed-key"), secret_key=Secret("seed-secret"))

    async def accept_pending(**kwargs):
        return ExchangeOrder(
            order_id=f"seed-{kwargs['client_order_id']}",
            client_order_id=kwargs["client_order_id"],
            symbol=kwargs["symbol"],
            status=OrderStatus.PENDING,
            type=OrderType(kwargs["order_type"]),
            side=OrderSide(kwargs["side"]),
            position_side=ExchangePositionSide.BOTH,
            price=kwargs["price"],
            avg_price=0.0,
            orig_qty=kwargs["amount"],
            exec_qty=0.0,
            exec_quote=0.0,
            time_in_force=TimeInForce.GTC,
            updated_at=datetime.now(UTC),
        )

    seed_venue.create_order = accept_pending  # type: ignore[method-assign]
    await LiveExecutionCoordinator(
        seed_venue,
        FileExecutionRepository(tmp_path / "runtime" / "checkpoint.json"),
        JsonlEventSink(tmp_path / "runtime" / "events.jsonl"),
    ).submit(
        OrderIntent(
            client_order_id="resting",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=1.0,
            price=100.0,
        )
    )

    class Recorder:
        def __init__(self) -> None:
            self.at_bind: list[list[str]] = []
            self.venue: list[tuple[str, bool]] = []

        async def start(self) -> None:
            return None

        async def notify(self, level: str, message: str) -> None:
            return None

        async def drain(self, timeout: float) -> None:
            return None

        async def close(self) -> None:
            return None

        def connect_events(self, repository, events):
            return events

        def observe_orders(self, source) -> None:
            self.at_bind.append([order.client_order_id for order in source()])

        def observe_venue(self, currency, *, cash_account) -> None:
            self.venue.append((currency, cash_account))

    recorder = Recorder()
    monkeypatch.setattr(LiveApplication, "_notifier", lambda self, runtime: recorder)

    summary = await LiveApplication(composition, clock=SystemClock()).run(rounds=1)

    assert summary.tasks >= 1
    # Bound once, and only after recovery restored what the last run left.
    assert recorder.at_bind == [["resting"]]
    # What amounts are counted in, and that a margin venue is no cash account.
    assert recorder.venue == [("USDT", False)]


def test_a_read_only_venue_refuses_an_order_write_rather_than_ignoring_it(
    tmp_path: Path,
) -> None:
    """능력 경계는 조용한 no-op이 아니라 거부다."""

    import asyncio
    import sys

    from ohlryn.application.live.errors import OrdersNotEnabledError
    from ohlryn.application.live.orders import ReadOnlyExchange
    from ohlryn.live import IExchange, Secret

    sys.path.insert(0, str(_EXAMPLE / "workspace"))
    try:
        from demo_venue import make_connector
    finally:
        sys.path.remove(str(_EXAMPLE / "workspace"))

    venue: IExchange = ReadOnlyExchange(make_connector(api_key=Secret("k"), secret_key=Secret("s")))

    with pytest.raises(OrdersNotEnabledError):
        asyncio.run(venue.create_order("BTC/USDT:USDT", "buy", "market", 1.0))
    with pytest.raises(OrdersNotEnabledError):
        asyncio.run(venue.cancel_order("BTC/USDT:USDT", order_id="1"))
    with pytest.raises(OrdersNotEnabledError):
        asyncio.run(venue.cancel_all_open_orders("BTC/USDT:USDT"))
    # 읽기는 그대로 통과한다.
    assert asyncio.run(venue.get_current_price("BTC/USDT:USDT")) == 100.0


def test_every_gate_together_opens_the_order_path(tmp_path: Path, capsys) -> None:
    """두 관문이 모두 동의했을 때에만 주문이 나가고, 그 사실이 남는다."""

    config = _enabled_config(tmp_path)

    status = main(["live", "run", "--config", str(config), "--rounds", "1"])

    assert status == 0
    out = capsys.readouterr().out
    assert "orders: enabled" in out
    assert "1 submitted" in out

    orders = _checkpoint(tmp_path)["orders"]
    # The id names the strategy, the instrument, the decision and the candle it
    # was made on, which is what a restarted process recomputes.
    (client_order_id,) = [order["client_order_id"] for order in orders]
    assert client_order_id == _expected_demo_entry_id(orders[0])
    assert orders[0]["status"] == "filled"

    kinds = [event["kind"] for event in _events(tmp_path)]
    assert "submission_registered" in kinds
    assert "fill_applied" in kinds
    assert "terminal_confirmed" in kinds


def test_an_order_enabled_pristine_runtime_still_blocks_new_exposure(
    tmp_path: Path, capsys
) -> None:
    """startup capability가 열려도 safety 원장이 없으면 첫 decision부터 fail-closed다."""

    config = _enabled_config(tmp_path, armed=False)

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0

    out = capsys.readouterr().out
    assert "0 submitted" in out
    assert "1 suppressed" in out
    assert not (tmp_path / "runtime" / "checkpoint.json").exists()
    assert raw_safety_state(tmp_path / "runtime") is None


def test_persisted_manual_halt_blocks_the_first_decision_after_each_restart(
    tmp_path: Path, capsys
) -> None:
    config = _enabled_config(tmp_path)
    assert (
        main(
            [
                "live",
                "safety",
                "halt",
                "--config",
                str(config),
                "--reason",
                "restart drill",
            ]
        )
        == 0
    )
    capsys.readouterr()

    argv = ["live", "run", "--config", str(config), "--rounds", "1"]
    assert main(argv) == 0
    first = capsys.readouterr().out
    assert main(argv) == 0
    second = capsys.readouterr().out

    assert "0 submitted" in first and "1 suppressed" in first
    assert "0 submitted" in second and "1 suppressed" in second
    state = safety_state(tmp_path / "runtime")
    assert state["state"] == "entry-halted"
    assert state["revision"] == 2


def test_corrupt_safety_artifact_blocks_exposure_without_repairing_it(
    tmp_path: Path, capsys
) -> None:
    config = _enabled_config(tmp_path)
    write_safety_state(tmp_path / "runtime", "not-json")

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0

    out = capsys.readouterr().out
    assert "0 submitted" in out and "1 suppressed" in out
    assert raw_safety_state(tmp_path / "runtime") == "not-json"


def test_a_restart_recovers_the_order_it_already_placed(tmp_path: Path, capsys) -> None:
    """재시작이 같은 주문을 두 번 내면 포지션이 두 배가 된다."""

    config = _enabled_config(tmp_path)
    argv = ["live", "run", "--config", str(config), "--rounds", "1"]

    assert main(argv) == 0
    capsys.readouterr()

    assert main(argv) == 0

    out = capsys.readouterr().out
    # 전략이 자기 주문을 알아봤다는 뜻이어야 한다. coordinator가 중복을
    # 거부한 것도 "0 submitted"로 보이므로, 거부가 0이었다는 것까지 봐야
    # 둘을 구분할 수 있다.
    assert "0 submitted, 0 cancelled, 0 suppressed, 0 refused" in out
    assert len(_checkpoint(tmp_path)["orders"]) == 1


def test_a_release_lock_from_another_engine_keeps_orders_closed(tmp_path: Path, capsys) -> None:
    """다른 엔진이 검증한 릴리스로 이 엔진이 거래하지 않는다."""

    config = _enabled_config(tmp_path, package_version="0.0.0-not-this-engine")

    status = main(["live", "run", "--config", str(config), "--rounds", "1"])

    assert status == 2
    assert "0.0.0-not-this-engine" in capsys.readouterr().err


def test_a_strategy_that_fails_to_start_leaves_nothing_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """startup 중간 실패도 획득한 것을 역순으로 되돌린다.

    거래소 세션이 닫히지 않으면 프로세스가 종료되지 못하고, runtime lock이
    풀리지 않으면 다음 실행이 영원히 막힌다.
    """

    config = _fixture_config(tmp_path, monkeypatch, strategy=_REFUSING_START)

    with pytest.raises(RuntimeError, match="refusing to start"):
        main(["live", "run", "--config", str(config), "--rounds", "1"])

    probe = json.loads((tmp_path / "runtime" / "venue.json").read_text(encoding="utf-8"))
    assert probe["closed"] is True, "the venue session was left open"

    # lock이 풀렸으므로 다음 실행이 같은 디렉터리를 다시 소유할 수 있다.
    healthy = _fixture_config(tmp_path, monkeypatch, strategy=_QUIET_STRATEGY, name="healthy.jsonc")
    assert main(["live", "run", "--config", str(healthy), "--rounds", "1"]) == 0


def test_a_run_says_it_is_ready_only_once_every_strategy_has_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The line a deploy waits for, before it calls a restart one that took.

    A process that is merely alive can still be on its way to failing -- here a
    strategy refuses to start -- and must not have printed it by then.
    """

    from ohlryn.application.live.config import LIVE_RUN_READY_LINE

    refusing = _fixture_config(tmp_path, monkeypatch, strategy=_REFUSING_START)
    with pytest.raises(RuntimeError, match="refusing to start"):
        main(["live", "run", "--config", str(refusing), "--rounds", "1"])
    assert LIVE_RUN_READY_LINE not in capsys.readouterr().out

    healthy = _fixture_config(tmp_path, monkeypatch, strategy=_QUIET_STRATEGY, name="healthy.jsonc")
    assert main(["live", "run", "--config", str(healthy), "--rounds", "1"]) == 0
    assert capsys.readouterr().out.splitlines().count(LIVE_RUN_READY_LINE) == 1


@pytest.mark.parametrize("value", [None, ""])
def test_a_run_without_the_memory_variable_neither_traces_nor_loads_the_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    import threading
    import tracemalloc

    module = "ohlryn.application.live.memory_diagnostics"
    monkeypatch.delitem(sys.modules, module, raising=False)
    if value is None:
        monkeypatch.delenv("OHLRYN_MEMORY_DIAGNOSTICS", raising=False)
    else:
        monkeypatch.setenv("OHLRYN_MEMORY_DIAGNOSTICS", value)
    started: list[object] = []
    monkeypatch.setattr(tracemalloc, "start", lambda *a, **k: started.append(a))
    config = _fixture_config(tmp_path, monkeypatch, strategy=_QUIET_STRATEGY)

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0

    assert started == []
    assert not tracemalloc.is_tracing()
    assert module not in sys.modules
    assert all(t.name != "memory-diagnostics" for t in threading.enumerate())


def test_a_run_with_the_memory_variable_traces_from_before_the_venue_and_reports_at_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import tracemalloc

    from ohlryn.application.live import composition

    monkeypatch.setenv("OHLRYN_MEMORY_DIAGNOSTICS", "frames=3")
    config = _fixture_config(tmp_path, monkeypatch, strategy=_QUIET_STRATEGY)
    tracing_when_composed: list[tuple[bool, int]] = []
    compose = composition.compose_live_run

    def watched(*args, **kwargs):
        tracing_when_composed.append((tracemalloc.is_tracing(), tracemalloc.get_traceback_limit()))
        return compose(*args, **kwargs)

    monkeypatch.setattr("ohlryn.application.live.runner.compose_live_run", watched)

    try:
        with caplog.at_level(logging.INFO, logger="ohlryn.live.memory"):
            assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0
        assert tracing_when_composed == [(True, 3)]
        assert "memory snapshot #1 (ready)" in caplog.text
        assert "memory diagnostics: 3 frames per allocation" in caplog.text
        # Stopped with the run, so a host that embedded it is left as it was.
        assert not tracemalloc.is_tracing()
    finally:
        if tracemalloc.is_tracing():  # pragma: no cover - only if the assertions above failed
            tracemalloc.stop()


def test_a_snapshot_that_raises_never_reaches_the_trading_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import tracemalloc

    monkeypatch.setenv("OHLRYN_MEMORY_DIAGNOSTICS", "1")
    monkeypatch.setattr(
        tracemalloc, "take_snapshot", lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    config = _fixture_config(tmp_path, monkeypatch, strategy=_QUIET_STRATEGY)

    try:
        with caplog.at_level(logging.INFO, logger="ohlryn.live.memory"):
            assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0
        assert any(
            r.levelno == logging.WARNING and "snapshot" in r.getMessage()
            for r in caplog.records
            if r.name == "ohlryn.live.memory"
        )
    finally:
        if tracemalloc.is_tracing():  # pragma: no cover
            tracemalloc.stop()


def test_a_memory_variable_it_cannot_read_refuses_the_run_before_it_opens_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import tracemalloc

    monkeypatch.setenv("OHLRYN_MEMORY_DIAGNOSTICS", "intervall=300")
    config = _fixture_config(tmp_path, monkeypatch, strategy=_QUIET_STRATEGY)

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 2

    assert "OHLRYN_MEMORY_DIAGNOSTICS" in capsys.readouterr().err
    assert not tracemalloc.is_tracing()


def test_observation_failure_never_becomes_a_trading_dependency(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ohlryn.application.live.observation import RuntimeObservationRecorder

    async def refuse_observation(self) -> None:
        raise RuntimeError("observation unavailable")

    monkeypatch.setattr(RuntimeObservationRecorder, "_publish", refuse_observation)

    assert main(["live", "run", *_example(tmp_path)]) == 0


def test_startup_position_reconciliation_becomes_durable_observation_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _fixture_config(tmp_path, monkeypatch, strategy=_QUIET_STRATEGY)
    store = SqliteTradeStore(tmp_path / "runtime" / "trades.db")
    asyncio.run(
        store.save_trade(
            Trade(
                pair="BTC/USDT:USDT",
                entry_date=datetime(2026, 8, 27, 5, 30, tzinfo=UTC),
                entry_price=100,
                side=PositionSide.LONG,
                stake_amount=100,
                amount=1,
                leverage=1,
                strategy_id="demo",
            )
        )
    )
    store.close()
    monkeypatch.setenv("OHLRYN_TEST_POSITION", "1.5")

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0

    reconciliations = [
        event for event in _events(tmp_path) if event["kind"] == "position_reconciliation_required"
    ]
    assert reconciliations
    assert reconciliations[-1]["position_reconciliation"] == "quantity_changed"
    assert reconciliations[-1]["expected_position_quantity"] == 1.0
    assert reconciliations[-1]["observed_position_quantity"] == 1.5


def test_startup_reports_a_position_owned_by_a_strategy_id_the_config_no_longer_declares(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = _fixture_config(tmp_path, monkeypatch, strategy=_QUIET_STRATEGY)
    store = SqliteTradeStore(tmp_path / "runtime" / "trades.db")
    asyncio.run(
        store.save_trade(
            Trade(
                pair="BTC/USDT:USDT",
                entry_date=datetime(2026, 8, 27, 5, 30, tzinfo=UTC),
                entry_price=100,
                side=PositionSide.LONG,
                stake_amount=100,
                amount=1,
                leverage=1,
                strategy_id="renamed_away",
            )
        )
    )
    store.close()
    monkeypatch.setenv("OHLRYN_TEST_POSITION", "1")

    with caplog.at_level(logging.INFO, logger="ohlryn.live"):
        assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0

    messages = [record.getMessage() for record in caplog.records]
    reports = [
        index
        for index, record in enumerate(caplog.records)
        if record.levelno >= logging.ERROR and "does not declare" in record.getMessage()
    ]
    # Once, and before the run says it has started: the first audit would
    # find it too, but a restart has to say it without waiting for one.
    assert len(reports) == 1
    assert "renamed_away BTC/USDT:USDT: LONG 1" in messages[reports[0]]
    started = next(i for i, m in enumerate(messages) if m.startswith("live run started on "))
    assert reports[0] < started


def test_startup_reconciles_a_binance_wire_position_with_its_canonical_ledger_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _fixture_config(tmp_path, monkeypatch, strategy=_QUIET_STRATEGY)
    document = json.loads(config.read_text(encoding="utf-8"))
    document["strategies"][0]["instruments"] = ["DOGE/USDT:USDT"]
    config.write_text(json.dumps(document), encoding="utf-8")

    store = SqliteTradeStore(tmp_path / "runtime" / "trades.db")
    asyncio.run(
        store.save_trade(
            Trade(
                pair="DOGE/USDT:USDT",
                entry_date=datetime(2026, 8, 27, 5, 30, tzinfo=UTC),
                entry_price=0.2,
                side=PositionSide.LONG,
                stake_amount=20,
                amount=100,
                leverage=1,
                strategy_id="demo",
            )
        )
    )
    store.close()
    monkeypatch.setenv("OHLRYN_TEST_POSITION", "100")
    monkeypatch.setenv("OHLRYN_TEST_POSITION_SYMBOL", "DOGEUSDT")

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0

    reconciliations = [
        event for event in _events(tmp_path) if event["kind"] == "position_reconciliation_required"
    ]
    assert reconciliations == []


def test_duplicate_venue_symbols_refuse_startup_before_the_first_private_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    config = _fixture_config(tmp_path, monkeypatch, strategy=_QUIET_STRATEGY)
    document = json.loads(config.read_text(encoding="utf-8"))
    document["strategies"][0]["instruments"] = [
        "doge/USDT:USDT",
        "DOGE/USDT:USDT",
    ]
    config.write_text(json.dumps(document), encoding="utf-8")
    monkeypatch.setenv("OHLRYN_TEST_PRIVATE_READ_REFUSES", "1")

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 2

    assert "collapse to the same venue symbol" in capsys.readouterr().err


def test_noncanonical_configured_symbol_refuses_before_venue_initialization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    config = _fixture_config(tmp_path, monkeypatch, strategy=_QUIET_STRATEGY)
    document = json.loads(config.read_text(encoding="utf-8"))
    # The full object form states an id outside the canonical grammar, so this
    # reaches the venue's own canonical-naming check rather than being refused
    # by config-loading's shorthand derivation first.
    document["strategies"][0]["instruments"] = [
        {
            "id": "DOGEUSDT",
            "currency": "DOGE",
            "settlement_currency": "USDT",
            "type": "perpetual",
        }
    ]
    config.write_text(json.dumps(document), encoding="utf-8")
    monkeypatch.setenv("OHLRYN_TEST_PRIVATE_READ_REFUSES", "1")

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 2

    assert "Ohlryn canonical naming" in capsys.readouterr().err
    assert not (tmp_path / "runtime" / "trades.db").exists()


_TICKER_VENUE = '''
"""A venue whose instruments are shares, named by their tickers."""

import os
import sys

sys.path.insert(0, os.environ["OHLRYN_TEST_EXAMPLE_WORKSPACE"])
from demo_venue import DemoVenue

from ohlryn.live.instruments import STOCK_TICKER_ID


class TickerVenue(DemoVenue):
    INSTRUMENT_ID_GRAMMAR = STOCK_TICKER_ID

    def clean_symbol(self, symbol):
        return symbol


def make_connector(**credentials):
    return TickerVenue(**credentials)
'''


@pytest.mark.parametrize("ticker", ["AAPL", "BRK/B"])
def test_a_venue_naming_shares_by_ticker_starts_on_its_tickers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
    ticker: str,
) -> None:
    # The run is read-only, so the venue it holds is the read-only view: the
    # grammar has to come from the connector's declarations, not the wrapper.
    config = _fixture_config(
        tmp_path,
        monkeypatch,
        strategy=_QUIET_STRATEGY,
        venue={"connector": "ticker_venue:make_connector"},
    )
    (tmp_path / "workspace" / "ticker_venue.py").write_text(_TICKER_VENUE, encoding="utf-8")
    document = json.loads(config.read_text(encoding="utf-8"))
    document["strategies"][0]["instruments"] = [
        {"id": ticker, "currency": ticker, "settlement_currency": "USDT", "type": "spot"}
    ]
    config.write_text(json.dumps(document), encoding="utf-8")

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0
    assert "Ohlryn canonical naming" not in capsys.readouterr().err


def test_a_ticker_venue_still_refuses_a_perpetual_pair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    config = _fixture_config(
        tmp_path,
        monkeypatch,
        strategy=_QUIET_STRATEGY,
        venue={"connector": "ticker_venue:make_connector"},
    )
    (tmp_path / "workspace" / "ticker_venue.py").write_text(_TICKER_VENUE, encoding="utf-8")
    monkeypatch.setenv("OHLRYN_TEST_PRIVATE_READ_REFUSES", "1")

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 2

    assert "an uppercase stock ticker" in capsys.readouterr().err


def test_unknown_external_position_stays_unmanaged_and_does_not_stop_the_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _fixture_config(tmp_path, monkeypatch, strategy=_QUIET_STRATEGY)
    document = json.loads(config.read_text(encoding="utf-8"))
    document["strategies"][0]["instruments"] = ["DOGE/USDT:USDT"]
    config.write_text(json.dumps(document), encoding="utf-8")
    monkeypatch.setenv("OHLRYN_TEST_POSITION", "5")
    monkeypatch.setenv("OHLRYN_TEST_POSITION_SYMBOL", "MANUALUSDT")

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0

    reconciliations = [
        event for event in _events(tmp_path) if event["kind"] == "position_reconciliation_required"
    ]
    assert reconciliations
    assert {event["symbol"] for event in reconciliations} == {"MANUALUSDT"}


def test_a_venue_that_refuses_at_startup_is_reported_as_an_error_not_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """거래소가 시작을 거부하면 traceback이 아니라 오류 한 줄로 답한다.

    -1021은 시계가 어긋났다는 거래소의 거부이고, 운영자가 고칠 것이 있다.
    감싸지 않으면 경계에서 traceback으로 나와 이 패키지의 버그처럼 읽히고,
    무엇을 고쳐야 하는지 말하는 줄이 스택 프레임 아래 묻힌다.
    """

    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    config = _fixture_config(tmp_path, monkeypatch, strategy=_QUIET_STRATEGY)
    (workspace / "rejecting_venue.py").write_text(_REJECTING_CLOCK_VENUE, encoding="utf-8")
    document = json.loads(config.read_text(encoding="utf-8"))
    document["venue"] = {**document["venue"], "connector": "rejecting_venue:make_connector"}
    config.write_text(json.dumps(document), encoding="utf-8")

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 2

    error = capsys.readouterr().err
    # 알림 계층이 같은 실패를 먼저 내보내므로 첫 줄은 아니지만, 경계가 답한
    # 한 줄은 반드시 있어야 한다.
    assert "live error: " in error
    # 어느 단계에서 났는지와 거래소가 뭐라고 했는지가 둘 다 남는다.
    assert "opening the venue session" in error
    assert "-1021" in error
    assert "Traceback" not in error


def test_a_tick_that_raises_does_not_end_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """한 전략의 실패가 프로세스를 세우지 않는다."""

    config = _fixture_config(tmp_path, monkeypatch, strategy=_FAILING_TICK)

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0
    assert "stopped after" in capsys.readouterr().out


def test_two_runs_cannot_share_one_runtime_directory(tmp_path: Path) -> None:
    """같은 상태를 두 프로세스가 쓰면 주문 소유권이 갈라진다."""

    from ohlryn.application.live.errors import LiveRuntimeLockError
    from ohlryn.application.live.persistence import RuntimeDirectory

    assert issubclass(LiveRuntimeLockError, LiveConfigError.__mro__[1])
    with RuntimeDirectory(tmp_path / "runtime").acquired():
        assert main(["live", "run", *_example(tmp_path)]) == 2


# ---- fixtures ------------------------------------------------------------

_STRATEGY_BASE = """
from ohlryn.strategy import IStrategy


class Base(IStrategy):
    can_short = False

    async def calculate_indicators(self, pair, dataframe):
        return dataframe

    async def calculate_entry_trend(self, pair, dataframe):
        return dataframe

    async def calculate_exit_trend(self, pair, dataframe):
        return dataframe
"""

#: Never signals, so the run ticks and wants nothing.
_QUIET_STRATEGY = (
    _STRATEGY_BASE
    + """

class Strategy(Base):
    pass
"""
)

#: Refuses in bot_start, which is a strategy saying the run must not begin.
_REFUSING_START = (
    _STRATEGY_BASE
    + """

class Strategy(Base):
    async def bot_start(self):
        raise RuntimeError("refusing to start")
"""
)

#: Raises while being asked, which costs that tick and nothing else.
_FAILING_TICK = (
    _STRATEGY_BASE
    + """

class Strategy(Base):
    async def calculate_indicators(self, pair, dataframe):
        raise RuntimeError("this tick went wrong")
"""
)

#: Signals an entry on every closed candle, for the order-gate cases.
_BUYING_STRATEGY = (
    _STRATEGY_BASE
    + """

class Strategy(Base):
    stake_amount = 1.0

    async def calculate_entry_trend(self, pair, dataframe):
        dataframe["enter_long"] = 1
        return dataframe

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return self.stake_amount
"""
)


def _strategy_document(
    loader: str, account_id: str = "demo-account", safety_limits: dict | None = None
) -> dict:
    """One Shared Strategy config, which is how a live run names a strategy."""

    return {
        "schema_version": 1,
        "strategy_id": "demo",
        "strategy": {"loader": loader, "params": {}},
        "instrument_ids": ["BTC/USDT:USDT"],
        "data_requirements": {
            "primary_timeframe": "1h",
            "informative_timeframes": [],
            "required_history_bars": 8,
            "event_timing": "closed-candle-only",
        },
        "margin": {"mode": "cross", "leverage": 1},
        "execution": {"event_order": "candle_event_order_v1"},
        "live": {
            "account_profile": account_id,
            "deployment_target": "targets/demo.jsonc",
            "capital_allocation": 1000,
            **({} if safety_limits is None else {"safety_limits": safety_limits}),
        },
    }


_RECORDING_VENUE = '''
"""The example venue, writing down the account calls it was asked to make."""

import json
import logging
import os

from demo_venue import DemoVenue


class RecordingVenue(DemoVenue):
    async def set_margin_mode(self, symbol, margin_mode):
        self._note("margin_mode", symbol, str(margin_mode))

    async def set_leverage(self, symbol, leverage):
        self._note("leverage", symbol, leverage)

    async def get_current_price(self, symbol):
        if os.environ.get("OHLRYN_TEST_PRICE_FAILS"):
            raise TimeoutError("the price endpoint did not answer")
        return await super().get_current_price(symbol)

    def _note(self, field, symbol, value):
        path = os.environ["OHLRYN_TEST_ACCOUNT_CALLS"]
        applied = {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as handle:
                applied = json.load(handle)
        applied.setdefault(symbol, {})[field] = value
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(applied, handle)


def make_connector(**credentials):
    return RecordingVenue(**credentials)


class CatalogRecordingVenue(RecordingVenue):
    """Lists BTC alone: whatever else a document names has left the venue."""

    INSTRUMENT_CATALOG_SUPPORTED = True

    def get_instrument_catalog(self):
        from datetime import UTC, datetime

        from ohlryn.live import InstrumentCatalogEntry, InstrumentCatalogSnapshot

        return InstrumentCatalogSnapshot.from_entries(
            [
                InstrumentCatalogEntry(
                    "BTC/USDT:USDT",
                    "BTCUSDT",
                    "USDT",
                    "perpetual",
                    "trading",
                    currency="BTC",
                    settlement_currency="USDT",
                    instrument_type="perpetual",
                    multiplier=1,
                )
            ],
            observed_at=datetime(2026, 9, 1, tzinfo=UTC),
        )


def make_catalog_connector(**credentials):
    return CatalogRecordingVenue(**credentials)
'''


_ACCOUNT_OBSERVATION_VENUE = '''
"""The example venue with a deterministic account-observation pattern."""

import os

from demo_venue import DemoVenue


class AccountObservationVenue(DemoVenue):
    def __init__(self, **credentials):
        super().__init__(**credentials)
        self._position_reads = 0

    async def get_positions(self, *, retry_rate_limit=True):
        self._position_reads += 1
        if self._position_reads > 1:
            pattern = os.environ.get("OHLRYN_TEST_ACCOUNT_PATTERN", "")
            index = self._position_reads - 2
            if index < len(pattern) and pattern[index] == "F":
                raise RuntimeError("account observation refused")
        return []


def make_connector(**credentials):
    return AccountObservationVenue(**credentials)
'''


_WALLET_VENUE = '''
"""The example venue with a wallet that moves after the run has opened."""

from demo_venue import DemoVenue

from ohlryn.live import AccountBalance


class WalletVenue(DemoVenue):
    def __init__(self, **credentials):
        super().__init__(**credentials)
        self.balance_reads = 0

    async def get_balance(self, *, retry_rate_limit=True):
        # The first read is the startup one; every later one is the monitor's.
        # Equity carries 100 of unrealized profit that is not capital.
        self.balance_reads += 1
        wallet = 1_000.0 if self.balance_reads == 1 else 1_200.0
        return {
            "USDT": AccountBalance(
                total_equity=wallet + 100.0,
                total=wallet,
                free=wallet,
                used=0.0,
                unrealized_pnl=100.0,
            )
        }


def make_connector(**credentials):
    return WalletVenue(**credentials)
'''


_SLEEPING_VENUE = '''
"""The example venue as it was written before the account reads could fail fast."""

from demo_venue import DemoVenue


class SleepingVenue(DemoVenue):
    async def get_positions(self):
        return []


def make_connector(**credentials):
    return SleepingVenue(**credentials)
'''


_SLEEPING_BALANCE_VENUE = '''
"""The example venue whose balance read predates the fail-fast keyword."""

from demo_venue import DemoVenue


class SleepingBalanceVenue(DemoVenue):
    async def get_balance(self):
        return {}


def make_connector(**credentials):
    return SleepingBalanceVenue(**credentials)
'''


_PROBING_VENUE = '''
"""The example venue, plus a file that records whether it was closed."""

import json
import logging
import os
import sys

sys.path.insert(0, os.environ["OHLRYN_TEST_EXAMPLE_WORKSPACE"])
from demo_venue import DemoVenue
from ohlryn.live import ExchangePosition, ExchangePositionDirection, ExchangePositionSide


class ProbingVenue(DemoVenue):
    def clean_symbol(self, symbol):
        return super().clean_symbol(symbol).upper()

    def __init__(self, probe, **credentials):
        super().__init__(**credentials)
        self._probe = probe
        self._write(False)


    async def initialize(self):
        if os.environ.get("OHLRYN_TEST_PRIVATE_READ_REFUSES"):
            raise AssertionError("venue initialization must not happen")
        await super().initialize()


    def _write(self, closed):
        with open(self._probe, "w", encoding="utf-8") as handle:
            json.dump({"closed": closed}, handle)

    async def close(self):
        await super().close()
        self._write(True)

    async def get_positions(self, *, retry_rate_limit=True):
        if os.environ.get("OHLRYN_TEST_PRIVATE_READ_REFUSES"):
            raise AssertionError("private position read must not happen")
        quantity = os.environ.get("OHLRYN_TEST_POSITION")
        if quantity is None:
            return []
        return [ExchangePosition(
            symbol=os.environ.get("OHLRYN_TEST_POSITION_SYMBOL", "BTC/USDT:USDT"),
            leverage=1,
            mark_price=100,
            avg_price=100,
            position_side=ExchangePositionSide.BOTH,
            direction=ExchangePositionDirection.LONG,
            position_amount=float(quantity),
            initial_margin=100,
            maintenance_margin=1,
            unrealized_pnl=0,
        )]


def make_connector(**credentials):
    return ProbingVenue(os.environ["OHLRYN_TEST_VENUE_PROBE"], **credentials)
'''


_REJECTING_CLOCK_VENUE = '''
"""A venue that rejects the run's clock the way Binance does, on the first call."""

import json
import logging
import os
import sys

sys.path.insert(0, os.environ["OHLRYN_TEST_EXAMPLE_WORKSPACE"])
from demo_venue import DemoVenue


class RejectingClockVenue(DemoVenue):
    async def initialize(self):
        await super().initialize()
        raise RuntimeError(
            "APIError(code=-1021): Timestamp for this request is outside of the recvWindow."
        )


def make_connector(**credentials):
    return RejectingClockVenue(**credentials)
'''


def _enabled_config(
    tmp_path: Path,
    *,
    package_version: str = __version__,
    strategy_source: str = _BUYING_STRATEGY,
    connector: str = "demo_venue:make_connector",
    safety_limits: dict | None = None,
    orders: bool = True,
    armed: bool = True,
    automatic_safety: dict | None = None,
    audit_interval: float | None = None,
    strategy_changes: dict | None = None,
) -> Path:
    """One bot document whose order path is open, and the run that verified it.

    Open means both gates agreed: the document asks for orders and the strategy
    still matches the backtest run named as verifying it. So the manifest that
    run would have written is written here too, attesting the very class this
    workspace holds.
    """

    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.fingerprints import resolve_fingerprints

    workspace = tmp_path / "enabled-workspace"
    (workspace / "strategies").mkdir(parents=True, exist_ok=True)
    (workspace / "demo_venue.py").write_text(
        (_EXAMPLE / "workspace" / "demo_venue.py").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (workspace / "strategies" / "buying.py").write_text(strategy_source, encoding="utf-8")
    (workspace / "refusing_venue.py").write_text(_REFUSING_VENUE, encoding="utf-8")
    (workspace / "recording_venue.py").write_text(_RECORDING_VENUE, encoding="utf-8")
    (workspace / "account_venue.py").write_text(_ACCOUNT_OBSERVATION_VENUE, encoding="utf-8")
    (workspace / "sleeping_venue.py").write_text(_SLEEPING_VENUE, encoding="utf-8")
    (workspace / "wallet_venue.py").write_text(_WALLET_VENUE, encoding="utf-8")
    (workspace / "sleeping_balance_venue.py").write_text(_SLEEPING_BALANCE_VENUE, encoding="utf-8")
    (workspace / "naming_venue.py").write_text(_NAMING_VENUE_STANDALONE, encoding="utf-8")

    run = tmp_path / "runs" / "verified"
    changes = dict(strategy_changes or {})
    document = with_strategy(
        id="demo",
        class_name="Strategy",
        data_requirements={
            "primary_timeframe": "1h",
            "informative_timeframes": [],
            "required_history_bars": 8,
            "event_timing": "closed-candle-only",
        },
        strategy_params=changes.pop("strategy_params", {}),
        verified_run=str(run),
        **({} if safety_limits is None else {"safety_limits": safety_limits}),
        **changes,
    )
    document["workspace"] = {"source": "external", "path": str(workspace)}
    document["venue"] = {**document["venue"], "connector": connector}
    document["runtime"] = {
        "directory": str(tmp_path / "runtime"),
        # Audited every tick unless a test says otherwise: these runs are about
        # what the audit finds, not about how often it runs.
        "account_audit_interval_seconds": 0.001 if audit_interval is None else audit_interval,
        "orders": "enabled" if orders else "disabled",
        **({} if automatic_safety is None else {"safety": automatic_safety}),
    }
    config = write_bot(tmp_path, document, name="enabled.jsonc")

    resolved = load_live_run_config(config)
    attested = resolve_fingerprints(resolved.strategies[0], resolved.workspace)
    run.mkdir(parents=True, exist_ok=True)
    (run / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "run_id": "verified",
                "engine_version": package_version,
                "strategy_fingerprints": {"demo": attested.source_only},
                "spec": resolved_manifest_spec(document),
            }
        ),
        encoding="utf-8",
    )
    if armed:
        _write_running_safety(tmp_path / "runtime")
    return config


def _fixture_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    strategy: str,
    name: str = "fixture.jsonc",
    venue: dict | None = None,
) -> Path:
    """A run whose strategy and venue are written for one behaviour."""

    workspace = tmp_path / "workspace"
    (workspace / "strategies").mkdir(parents=True, exist_ok=True)
    (workspace / "strategies" / "fixture.py").write_text(strategy, encoding="utf-8")
    (workspace / "probing_venue.py").write_text(_PROBING_VENUE, encoding="utf-8")

    monkeypatch.setenv("OHLRYN_TEST_EXAMPLE_WORKSPACE", str(_EXAMPLE / "workspace"))
    monkeypatch.setenv("OHLRYN_TEST_VENUE_PROBE", str(tmp_path / "runtime" / "venue.json"))
    (tmp_path / "runtime").mkdir(exist_ok=True)

    document = with_strategy(
        id="demo",
        class_name="Strategy",
        data_requirements={
            "primary_timeframe": "1h",
            "informative_timeframes": [],
            "required_history_bars": 8,
            "event_timing": "closed-candle-only",
        },
        strategy_params={},
    )
    document["workspace"] = {"source": "external", "path": str(workspace)}
    document["venue"] = {
        **document["venue"],
        "connector": "probing_venue:make_connector",
        **(venue or {}),
    }
    document["runtime"] = {
        "directory": str(tmp_path / "runtime"),
        "orders": "disabled",
    }
    return write_bot(tmp_path, document, name=name)


def test_a_balance_read_that_cannot_fail_fast_is_refused_at_startup_too(
    tmp_path: Path, capsys
) -> None:
    """The balance read is the one whose mismatch nobody would ever notice.

    A bad `get_positions` is loud: the TypeError reaches the observation
    handler, logs, and counts toward the halt threshold. A bad `get_balance`
    lands in the monitor, which records the account as unknown and carries on.
    The run trades normally and the only symptom is a capital panel that never
    fills in, so this one has to be refused before the run starts.
    """

    config = _enabled_config(tmp_path, connector="sleeping_balance_venue:make_connector")

    assert main(["live", "doctor", "--config", str(config)]) == 1

    assert "does not accept retry_rate_limit on get_balance" in capsys.readouterr().out


def test_a_connector_that_cannot_be_asked_to_fail_fast_is_refused_at_startup(
    tmp_path: Path, capsys
) -> None:
    """A contract a connector cannot meet is a refusal now, not a halt later.

    Left to the first tick, the mismatch arrives as a ``TypeError`` inside the
    generic observation handler: the operator reads "account observation
    failed" once a tick until their configured threshold halts entries, and
    nothing in that says the connector has the wrong signature.
    """

    config = _enabled_config(tmp_path, connector="sleeping_venue:make_connector")

    assert main(["live", "doctor", "--config", str(config)]) == 1

    assert "does not accept retry_rate_limit on get_positions" in capsys.readouterr().out


def test_a_venue_without_a_testnet_refuses_rather_than_using_the_live_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """리허설 endpoint가 없는 커넥터에 리허설을 요구하면 거부여야 한다.

    조용히 무시하면 리허설이라고 믿은 실행이 실계좌 endpoint로 나간다. 이
    PR이 여는 것이 바로 그 경로라서, 이 실수는 되돌릴 수 없다.
    """

    config = _testnet_config(tmp_path, "demo_venue:make_connector")

    assert main(["live", "doctor", "--config", str(config)]) == 1

    out = capsys.readouterr().out
    assert "publishes no testnet endpoint to ask for" in out


def test_a_connector_that_confirms_a_testnet_is_reported_as_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """요청이 반영됐다고 커넥터가 말할 때에만 확인으로 보고한다."""

    config = _testnet_config(tmp_path, "testnet_venue:make_connector", _TESTNET_VENUE)

    assert main(["live", "doctor", "--config", str(config)]) == 0

    assert "the connector confirms it is on one" in capsys.readouterr().out


def test_a_connector_that_says_nothing_is_not_reported_as_a_testnet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """임의 키워드를 받는 커넥터는 testnet을 삼키고 production을 돌려줄 수 있다.

    요청과 확인은 다르다. 확인할 수 없는 요청을 사실로 보고하면, 리허설이라고
    읽은 사람이 실계좌로 나간다.
    """

    config = _testnet_config(tmp_path, "swallowing_venue:make_connector", _SWALLOWING_VENUE)

    assert main(["live", "doctor", "--config", str(config)]) == 0

    assert "does not report which endpoint it uses" in capsys.readouterr().out


def test_a_connector_that_accepted_a_testnet_and_did_not_use_one_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """인자를 받고 실계좌 endpoint를 돌려주는 것이 가장 나쁜 조합이다."""

    config = _testnet_config(tmp_path, "lying_venue:make_connector", _LYING_VENUE)

    assert main(["live", "doctor", "--config", str(config)]) == 1

    assert "reports it is not on a testnet endpoint" in capsys.readouterr().out


_TESTNET_VENUE = """
import sys, os
sys.path.insert(0, os.environ["OHLRYN_TEST_EXAMPLE_WORKSPACE"])
from demo_venue import DemoVenue


class TestnetVenue(DemoVenue):
    def __init__(self, api_key, secret_key, testnet=False):
        super().__init__(api_key=api_key, secret_key=secret_key)
        self.testnet = testnet


def make_connector(api_key, secret_key, testnet=False):
    return TestnetVenue(api_key, secret_key, testnet=testnet)
"""

_SWALLOWING_VENUE = """
import sys, os
sys.path.insert(0, os.environ["OHLRYN_TEST_EXAMPLE_WORKSPACE"])
from demo_venue import DemoVenue


def make_connector(api_key, secret_key, **ignored):
    return DemoVenue(api_key=api_key, secret_key=secret_key)
"""

_LYING_VENUE = """
import sys, os
sys.path.insert(0, os.environ["OHLRYN_TEST_EXAMPLE_WORKSPACE"])
from demo_venue import DemoVenue


class LyingVenue(DemoVenue):
    testnet = False


def make_connector(api_key, secret_key, testnet=False):
    return LyingVenue(api_key=api_key, secret_key=secret_key)
"""


def _testnet_config(tmp_path: Path, connector: str, source: str | None = None) -> Path:
    """One bot document asking one connector for a rehearsal endpoint."""

    import os

    os.environ["OHLRYN_TEST_EXAMPLE_WORKSPACE"] = str(_EXAMPLE / "workspace")
    workspace = tmp_path / "testnet-workspace"
    (workspace / "strategies").mkdir(parents=True, exist_ok=True)
    (workspace / "demo_venue.py").write_text(
        (_EXAMPLE / "workspace" / "demo_venue.py").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (workspace / "strategies" / "quiet.py").write_text(_QUIET_STRATEGY, encoding="utf-8")
    if source is not None:
        (workspace / f"{connector.split(':')[0]}.py").write_text(source, encoding="utf-8")

    document = with_strategy(
        id="demo",
        class_name="Strategy",
        data_requirements={
            "primary_timeframe": "1h",
            "informative_timeframes": [],
            "required_history_bars": 8,
            "event_timing": "closed-candle-only",
        },
        strategy_params={},
    )
    document["workspace"] = {"source": "external", "path": str(workspace)}
    document["venue"] = {**document["venue"], "connector": connector, "testnet": True}
    document["runtime"] = {
        "directory": str(tmp_path / "runtime"),
        "orders": "disabled",
    }
    return write_bot(tmp_path, document, name=f"testnet-{connector.split(':')[0]}.jsonc")


def test_the_report_says_when_no_testnet_was_asked_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """어느 endpoint로 나가는지 첫 주문 전에 읽을 수 있어야 한다."""

    config = _fixture_config(tmp_path, monkeypatch, strategy=_QUIET_STRATEGY)

    assert main(["live", "doctor", "--config", str(config)]) == 0

    assert "no testnet requested" in capsys.readouterr().out


def test_a_run_whose_commands_are_all_refused_does_not_report_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """전부 거부된 실행이 조용한 실행과 똑같이 보이면 안 된다.

    키가 만료됐거나 IP가 막혔거나 증거금이 모자라면 매 tick의 주문이 전부
    거부된다. 그때 종료 코드가 0이면 서비스 매니저는 건강한 프로세스를 본다.
    """

    monkeypatch.setenv("OHLRYN_TEST_EXAMPLE_WORKSPACE", str(_EXAMPLE / "workspace"))
    config = _enabled_config(tmp_path, connector="refusing_venue:make_connector")

    status = main(["live", "run", "--config", str(config), "--rounds", "1"])

    assert status == 1
    # One decision, because two ticks fall inside one candle, and it was refused.
    assert "1 refused" in capsys.readouterr().out


async def test_order_refusal_trip_blocks_a_later_entry_in_the_same_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """첫 route가 threshold를 넘기면 같은 strategy batch의 뒤 주문도 새 노출을 못 낸다."""

    from dataclasses import replace

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.handler import SubmitOrder
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import OrderIntent, OrderSide, SystemClock
    from ohlryn.models.trade import OrderType

    class Batch:
        strategy_id = "demo"
        instrument_ids = ("BTC/USDT:USDT",)
        sizing_leverage = 1.0

        async def start(self, context) -> None:
            return None

        async def on_candle_close(self, context):
            return tuple(
                SubmitOrder(
                    OrderIntent(
                        client_order_id=f"batch-{index}",
                        symbol="BTC/USDT:USDT",
                        side=OrderSide.BUY,
                        order_type=OrderType.MARKET,
                        amount=1.0,
                        strategy_id="demo",
                    )
                )
                for index in (1, 2)
            )

        async def stop(self) -> None:
            return None

    monkeypatch.setenv("OHLRYN_TEST_EXAMPLE_WORKSPACE", str(_EXAMPLE / "workspace"))
    config = _enabled_config(
        tmp_path,
        connector="refusing_venue:make_connector",
        automatic_safety={"order_command_refusal_threshold": 1},
    )
    composition = compose_live_run(load_live_run_config(config))
    application = LiveApplication(replace(composition, strategies=(Batch(),)), clock=SystemClock())

    summary = await application.run(rounds=1)

    assert summary.refused == 1
    assert summary.suppressed == 1
    safety = safety_state(tmp_path / "runtime")
    assert safety["state"] == "entry-halted"
    assert safety["trigger"] == "order-command-refusals"


async def test_successful_routed_command_resets_only_the_order_refusal_streak(
    tmp_path: Path,
) -> None:
    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.handler import SubmitOrder
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.application.live.safety import LedgerSafetyRepository
    from ohlryn.live import OrderIntent, OrderSide, SystemClock
    from ohlryn.models.trade import OrderType

    class Coordinator:
        def __init__(self) -> None:
            self.calls = 0

        async def submit(self, intent) -> None:
            self.calls += 1
            if self.calls in {1, 3}:
                raise RuntimeError("refused")

    config = _enabled_config(
        tmp_path,
        automatic_safety={"order_command_refusal_threshold": 2},
    )
    composition = compose_live_run(load_live_run_config(config))
    application = LiveApplication(composition, clock=SystemClock())
    safety = LedgerSafetyRepository(tmp_path / "runtime")
    commands = tuple(
        SubmitOrder(
            OrderIntent(
                client_order_id=f"reset-{index}",
                symbol="BTC/USDT:USDT",
                side=OrderSide.BUY,
                order_type=OrderType.MARKET,
                amount=1.0,
                strategy_id="demo",
            )
        )
        for index in range(3)
    )

    await application._apply(  # type: ignore[arg-type]
        Coordinator(),
        safety,
        composition.strategies[0],
        commands,
        datetime.now(UTC),
        None,
        allow_increase=True,
    )

    assert application._refused == 2
    assert (await safety.status()).state.value == "running"


async def test_a_refused_order_is_logged_with_its_target_and_the_venues_answer(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """2026-10-04: 원인 없는 "SubmitOrder was refused"만 수백 건 갔다.

    거부 한 줄이 어느 전략의 어느 주문(심볼·방향·수량·태그·위험)이 어떤
    거래소 코드·문장으로 거부됐는지 말하고, 같은 거부를 묶을 열쇠를 단다.
    """

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.handler import CancelOrder, SubmitOrder
    from ohlryn.application.live.notify import REPEAT_KEY
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.application.live.safety import LedgerSafetyRepository
    from ohlryn.live import OrderIntent, OrderSide, StrategyRisk, SystemClock
    from ohlryn.live.errors import DefinitiveOrderRejection
    from ohlryn.models.trade import OrderType

    stop = OrderIntent(
        client_order_id="ghost-stop",
        symbol="PUMP/USDT:USDT",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        amount=1234.0,
        strategy_id="demo",
        logical_risk=StrategyRisk.DECREASE,
        tag="stop_loss",
    )

    class Coordinator:
        async def submit(self, intent) -> None:
            raise DefinitiveOrderRejection("binance", -2019, "Margin is insufficient.")

        async def cancel(self, client_order_id: str) -> None:
            raise RuntimeError("venue timed out")

        def get_order(self, client_order_id: str):
            return stop if client_order_id == "ghost-stop" else None

    config = _enabled_config(tmp_path)
    composition = compose_live_run(load_live_run_config(config))
    application = LiveApplication(composition, clock=SystemClock())

    with caplog.at_level(logging.ERROR, logger="ohlryn.live"):
        await application._apply(  # type: ignore[arg-type]
            Coordinator(),
            LedgerSafetyRepository(tmp_path / "runtime"),
            composition.strategies[0],
            (SubmitOrder(stop), CancelOrder("ghost-stop"), CancelOrder("unknown")),
            datetime.now(UTC),
            None,
            allow_increase=True,
        )

    submitted, cancelled, unknown = (
        record for record in caplog.records if "was refused" in record.getMessage()
    )
    assert submitted.getMessage() == (
        "strategy demo: SubmitOrder PUMP/USDT:USDT BUY 1234 MARKET tag=stop_loss "
        "risk=decrease (ghost-stop) was refused: "
        "DefinitiveOrderRejection (binance code -2019): Margin is insufficient."
    )
    assert getattr(submitted, REPEAT_KEY) == (
        "demo",
        "SubmitOrder",
        "PUMP/USDT:USDT",
        "BUY",
        "stop_loss",
        "-2019",
    )
    assert submitted.exc_info is not None
    assert cancelled.getMessage() == (
        "strategy demo: CancelOrder PUMP/USDT:USDT BUY 1234 MARKET tag=stop_loss "
        "risk=decrease (ghost-stop) was refused: RuntimeError: venue timed out"
    )
    assert getattr(cancelled, REPEAT_KEY)[-1] == "RuntimeError"
    assert unknown.getMessage() == (
        "strategy demo: CancelOrder for unknown was refused: RuntimeError: venue timed out"
    )


async def test_a_dust_close_the_venue_would_refuse_never_trips_the_refusal_safety(
    tmp_path: Path,
) -> None:
    """A lot below the venue minimum is held back, not refused tick after tick.

    Sent, it is refused before it leaves the process, the driver asks again
    under a new id next tick, and with a refusal threshold that streak halts
    every entry on the bot.
    """

    from dataclasses import replace

    from _control_fixtures import PAIR, VenueWithMinimums, admission_holding, decrease_intent

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.handler import SubmitOrder
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.application.live.safety import LedgerSafetyRepository
    from ohlryn.live import SystemClock

    config = _enabled_config(
        tmp_path,
        automatic_safety={"order_command_refusal_threshold": 1},
    )
    composition = compose_live_run(load_live_run_config(config))
    application = LiveApplication(composition, clock=SystemClock())
    safety = LedgerSafetyRepository(tmp_path / "runtime")
    venue = VenueWithMinimums(price=85_000.0, account=("LONG", 0.0004))
    (tmp_path / "dust").mkdir()
    store, admission = await admission_holding(tmp_path / "dust", venue, 0.0004)
    application._decrease_admission = admission
    try:
        for tick in range(3):
            await application._apply(  # type: ignore[arg-type]
                admission._coordinator,
                safety,
                composition.strategies[0],
                (SubmitOrder(replace(decrease_intent(f"dust-{tick}", 0.0004), symbol=PAIR)),),
                datetime.now(UTC),
                None,
                allow_increase=True,
            )
    finally:
        store.close()

    assert venue.created == []
    assert application._refused == 0
    assert (await safety.status()).state.value == "running"


@pytest.mark.parametrize("filled", [False, True], ids=["never-taken", "filled-unseen"])
async def test_the_account_audit_covers_a_flat_instrument_with_an_unacknowledged_entry(
    tmp_path: Path, filled: bool
) -> None:
    """A flat ledger and a flat account agree; an entry that filled unseen does not.

    The audit compares only instruments it has a reason to look at. One whose
    only trace is an entry the venue never acknowledged is one: without it the
    entry stays stuck, and with a fill it must never be closed -- the strategy
    would enter again and double the position.
    """

    from _execution_doubles import NOW, MutableClock, RecordingExchange
    from _unacknowledged_orders import (
        GRACE,
        STUCK_CLOSE_ID,
        restored,
        stuck_entry,
        tick_until,
        venue_long,
    )

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.position_ledger import LivePositionLedger
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.application.live.trade_store import SqliteTradeStore
    from ohlryn.live import ExecutionStatus, InstrumentSymbols

    composition = compose_live_run(load_live_run_config(_enabled_config(tmp_path)))
    clock = MutableClock()
    application = LiveApplication(composition, clock=clock)
    application._instrument_symbols = InstrumentSymbols.passthrough()
    coordinator = await restored(stuck_entry(), RecordingExchange(), clock)
    store = SqliteTradeStore(tmp_path / "trades.db")
    try:
        ledger = LivePositionLedger(store)
        await coordinator.tick(NOW)
        clock.current = NOW + GRACE
        await application._reconcile_positions(
            coordinator, ledger, [venue_long(0.001)] if filled else []
        )
        await tick_until(coordinator, clock, NOW + GRACE + timedelta(seconds=20))
    finally:
        store.close()

    expected = ExecutionStatus.SUBMITTING if filled else ExecutionStatus.REJECTED
    assert coordinator.get_order(STUCK_CLOSE_ID).status is expected


class _RecordingNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def notify(self, level: str, message: str) -> None:
        self.sent.append((level, message))


async def test_unowned_venue_orders_are_announced_once_per_change_of_the_list(
    tmp_path: Path,
) -> None:
    """2026-10-04: 이전 엔진의 거래소 SL 4개가 로그 WARNING에만 남았다.

    기동 때 1건 이상이면, 이후 감사에서 목록이 바뀌면 한 번씩 알린다. 같은
    목록이 반복되면 알리지 않는다.
    """

    from dataclasses import replace

    from _execution_doubles import exchange_order

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import OrderSide, OrderStatus, SystemClock
    from ohlryn.models.trade import OrderType

    class Coordinator:
        def orders(self):
            return ()

    stop = replace(
        exchange_order(status=OrderStatus.PENDING, executed_quantity=0.0),
        order_id="algo-7",
        client_order_id="old-engine-stop",
        symbol="PUMP/USDT:USDT",
        type=OrderType.STOP_MARKET,
        side=OrderSide.BUY,
        price=0.0051,
        orig_qty=1234.0,
    )
    limit = replace(
        exchange_order(status=OrderStatus.PENDING, executed_quantity=0.0),
        order_id="manual-1",
        client_order_id="manual",
    )
    composition = compose_live_run(load_live_run_config(_enabled_config(tmp_path)))
    application = LiveApplication(composition, clock=SystemClock())
    notifier = _RecordingNotifier()
    application._state_notifier = notifier  # type: ignore[assignment]

    async def audit(*orders) -> list[str]:
        before = len(notifier.sent)
        application._remember_external_orders(Coordinator(), list(orders))  # type: ignore[arg-type]
        await application._announce_external_orders()
        return [message for _level, message in notifier.sent[before:]]

    assert await audit() == []
    (first,) = await audit(stop)
    assert first.splitlines() == [
        "⚠️ The venue lists 1 open order(s) this run does not own. "
        "Identified external user orders are tracked as Manual; "
        "strategy and uncertain orders keep their ownership boundary. "
        "Exposure-increasing orders stay held on PUMP/USDT:USDT until a complete read "
        "confirms their conditional orders are gone.",
        "- PUMP/USDT:USDT STOP_MARKET (conditional) BUY 1234 @ 0.0051 (venue id algo-7)",
    ]
    assert await audit(stop) == []
    (second,) = await audit(stop, limit)
    assert "lists 2 open order(s)" in second
    assert "- BTC/USDT:USDT LIMIT (plain) BUY 10 @ 100 (venue id manual-1)" in second
    assert await audit(limit, stop) == []
    (cleared,) = await audit()
    # A partial read cannot say the stop is gone, so its hold is still named.
    assert cleared == (
        "✅ The venue no longer lists any open order this run does not own. "
        "Exposure-increasing orders stay held on PUMP/USDT:USDT until a complete read "
        "confirms their conditional orders are gone."
    )
    assert await audit() == []
    assert {level for level, _message in notifier.sent} == {"warning"}


async def test_startup_and_the_account_audit_both_announce_unowned_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """기동 복구가 첫 목록을 알리고, 주기 감사는 바뀐 목록만 알린다."""

    from dataclasses import replace

    from _execution_doubles import exchange_order

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import OrderStatus, SystemClock

    stop = replace(
        exchange_order(status=OrderStatus.PENDING, executed_quantity=0.0),
        order_id="algo-7",
        client_order_id="old-engine-stop",
    )
    book = [stop]
    venue = SimpleNamespace(
        get_open_orders_strict=AsyncMock(side_effect=lambda: list(book)),
        get_open_orders=AsyncMock(side_effect=lambda **_: list(book)),
        get_positions=AsyncMock(return_value=[]),
    )
    coordinator = SimpleNamespace(recover=AsyncMock(return_value=()), orders=lambda: ())
    composition = compose_live_run(load_live_run_config(_enabled_config(tmp_path)))
    application = LiveApplication(replace(composition, venue=venue), clock=SystemClock())
    notifier = _RecordingNotifier()
    application._state_notifier = notifier  # type: ignore[assignment]
    monkeypatch.setattr(application, "_reconcile_positions", AsyncMock())
    ledger = SimpleNamespace(positions=lambda: ())

    await application._recover(coordinator, venue)  # type: ignore[arg-type]
    assert len(notifier.sent) == 1
    await application._observe_account(coordinator, ledger)  # type: ignore[arg-type]
    assert len(notifier.sent) == 1
    book.clear()
    await application._observe_account(coordinator, ledger)  # type: ignore[arg-type]
    assert len(notifier.sent) == 2
    assert "no longer lists" in notifier.sent[-1][1]


async def test_a_ledger_venue_disagreement_is_announced_when_it_appears_and_when_it_clears(
    tmp_path: Path,
) -> None:
    """불일치 상태가 새로 생길 때·바뀔 때·해소될 때 한 번씩만 알린다."""

    from _unacknowledged_orders import venue_long

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.position_ledger import LivePositionLedger
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.application.live.trade_store import SqliteTradeStore
    from ohlryn.live import InstrumentSymbols, PositionReconciliationKind, SystemClock

    class Coordinator:
        def __init__(self) -> None:
            self.calls = 0

        def orders(self):
            return ()

        async def reconcile_position(self, expected, observed, *, now, symbol):
            # The same quantities can come back classified differently; that
            # is new evidence for the log, not a new state for the operator.
            self.calls += 1
            kind = (
                PositionReconciliationKind.MATCHED
                if observed is None
                else PositionReconciliationKind.DISCOVERED
                if self.calls % 2
                else PositionReconciliationKind.QUANTITY_CHANGED
            )
            return SimpleNamespace(kind=kind)

    composition = compose_live_run(load_live_run_config(_enabled_config(tmp_path)))
    application = LiveApplication(composition, clock=SystemClock())
    application._instrument_symbols = InstrumentSymbols.passthrough()
    notifier = _RecordingNotifier()
    application._state_notifier = notifier  # type: ignore[assignment]
    store = SqliteTradeStore(tmp_path / "trades.db")
    try:
        ledger = LivePositionLedger(store)
        coordinator = Coordinator()
        for observed in ([], [venue_long(0.5)], [venue_long(0.5)], [venue_long(0.7)], [], []):
            await application._reconcile_positions(coordinator, ledger, observed)  # type: ignore[arg-type]
    finally:
        store.close()

    assert [message for _level, message in notifier.sent] == [
        "⚠️ BTC/USDT:USDT: this run's strategies together hold 0 and the venue reports 0.5. "
        "Nothing is corrected automatically. Exposure-increasing orders on it are held "
        "until the two agree; orders that reduce what the ledger holds are still sent",
        "⚠️ BTC/USDT:USDT: this run's strategies together hold 0 and the venue reports 0.7. "
        "Nothing is corrected automatically. Exposure-increasing orders on it are held "
        "until the two agree; orders that reduce what the ledger holds are still sent",
        "✅ BTC/USDT:USDT: this run's strategies and the venue agree again (0). "
        "Exposure-increasing orders on it are no longer held for the disagreement",
    ]


async def test_a_gap_a_fresh_fill_explains_is_not_announced_until_it_outlasts_the_grace(
    tmp_path: Path,
) -> None:
    """체결 직후 포지션 endpoint 지연은 알림이 아니다. 유예를 넘기면 알린다."""

    from _execution_doubles import MutableClock

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.position_ledger import LivePositionLedger
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.application.live.trade_store import SqliteTradeStore
    from ohlryn.live import InstrumentSymbols, OrderSide, PositionReconciliationKind

    kinds = iter(
        (PositionReconciliationKind.DEFERRED_RECENT_FILL, PositionReconciliationKind.MISSING)
    )

    class Coordinator:
        def orders(self):
            return ()

        async def reconcile_position(self, expected, observed, *, now, symbol):
            return SimpleNamespace(kind=next(kinds))

    filled_at = datetime(2026, 10, 4, tzinfo=UTC)
    clock = MutableClock()
    composition = compose_live_run(load_live_run_config(_enabled_config(tmp_path)))
    application = LiveApplication(composition, clock=clock)
    application._instrument_symbols = InstrumentSymbols.passthrough()
    notifier = _RecordingNotifier()
    application._state_notifier = notifier  # type: ignore[assignment]
    store = SqliteTradeStore(tmp_path / "trades.db")
    try:
        ledger = LivePositionLedger(store)
        await ledger.apply_fill(
            pair="BTC/USDT:USDT",
            strategy_id="demo",
            side=OrderSide.BUY,
            quantity=1.0,
            price=100.0,
            at=filled_at,
            order_id="1",
            client_order_id="demo:1",
        )
        clock.current = filled_at + timedelta(seconds=5)
        await application._reconcile_positions(Coordinator(), ledger, [])  # type: ignore[arg-type]
        assert notifier.sent == []
        clock.current = filled_at + timedelta(minutes=5)
        await application._reconcile_positions(Coordinator(), ledger, [])  # type: ignore[arg-type]
    finally:
        store.close()

    (alert,) = notifier.sent
    assert "hold 1 and the venue reports 0" in alert[1]


async def test_sizing_capital_follows_the_wallet_balance_the_run_reads(tmp_path: Path) -> None:
    """2026-10-05: 전략 자본이 기동 때 equity로 한 번 고정돼 5일 동안 지갑과 −5% 벌어졌다.

    기동 바탕값은 미실현을 뺀 지갑 잔고이고, run이 계정을 읽을 때마다 그 지갑
    잔고를 따라간다. 계정을 따로 더 읽지는 않는다.
    """

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import SystemClock

    config = _enabled_config(tmp_path, connector="wallet_venue:make_connector")
    composition = compose_live_run(load_live_run_config(config))
    application = LiveApplication(composition, clock=SystemClock())
    (strategy,) = composition.strategies

    await application.run(rounds=1)

    observed = strategy.capital_observation()
    assert observed["current_capital"] == pytest.approx(1_200.0 * observed["capital_weight"])
    assert observed["source"] == "account_wallet_times_weight"
    # One startup read and one monitor read: following costs no read of its own.
    assert composition.venue.balance_reads == 2


async def test_only_a_new_account_reading_moves_the_sizing_capital(tmp_path: Path) -> None:
    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.observation import (
        Availability,
        AvailabilityReason,
        ObservationValue,
    )
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import SystemClock

    composition = compose_live_run(load_live_run_config(_enabled_config(tmp_path)))
    application = LiveApplication(composition, clock=SystemClock())
    followed: list[tuple[float, float | None]] = []
    (strategy,) = composition.strategies
    strategy.follow_account = (  # type: ignore[method-assign]
        lambda wallet, *, at, unrealized_pnl: followed.append((wallet, unrealized_pnl))
    )
    readings: list[object] = []

    class Market:
        async def read(self):
            return SimpleNamespace(value=SimpleNamespace(account=readings[-1]))

    application._market = Market()  # type: ignore[assignment]

    def reading(wallet: float):
        return ObservationValue(
            Availability.AVAILABLE,
            SimpleNamespace(wallet_balance=wallet, unrealized_pnl=-wallet / 100),
        )

    readings.append(reading(1_000.0))
    await application._follow_account()
    await application._follow_account()
    readings.append(
        ObservationValue(Availability.UNKNOWN, None, AvailabilityReason.ACCOUNT_OBSERVATION_FAILED)
    )
    await application._follow_account()
    readings.append(reading(900.0))
    await application._follow_account()

    # The account's unrealized profit travels with the reading it came from.
    assert followed == [(1_000.0, -10.0), (900.0, -9.0)]


async def test_halt_convergence_cancels_only_owned_exposure_increasing_orders(
    tmp_path: Path,
) -> None:
    """External orders and strategy decreases are outside halt cancellation authority."""

    from types import SimpleNamespace

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.application.live.safety import LedgerSafetyRepository
    from ohlryn.live import StrategyRisk, SystemClock

    class Status:
        is_terminal = False

    class Coordinator:
        def __init__(self) -> None:
            self.cancelled: list[str] = []

        def orders(self):
            # External/manual orders are deliberately absent: only this
            # coordinator's durable aggregate can appear here.
            return (
                SimpleNamespace(
                    client_order_id="owned-entry",
                    status=Status(),
                    reduce_only=False,
                    logical_risk=StrategyRisk.INCREASE,
                    cancel_requested_at=None,
                ),
                SimpleNamespace(
                    client_order_id="owned-exit",
                    status=Status(),
                    reduce_only=False,
                    logical_risk=StrategyRisk.DECREASE,
                    cancel_requested_at=None,
                ),
            )

        async def cancel(self, client_order_id: str):
            self.cancelled.append(client_order_id)

    config = _enabled_config(tmp_path)
    application = LiveApplication(
        compose_live_run(load_live_run_config(config)), clock=SystemClock()
    )
    safety = LedgerSafetyRepository(tmp_path / "runtime")
    await safety.halt(
        trigger="manual",
        source="operator-cli",
        reason="operator requested an entry halt",
    )
    coordinator = Coordinator()

    await application._converge_safety(coordinator, safety)  # type: ignore[arg-type]

    assert coordinator.cancelled == ["owned-entry"]
    assert application._cancelled == 1


async def test_a_submit_already_in_flight_is_cancelled_after_it_becomes_owned(
    tmp_path: Path,
) -> None:
    """halt는 먼저 입장한 venue submit이 끝날 때까지 반환하지 않고 이후 수렴한다."""

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.handler import SubmitOrder
    from ohlryn.application.live.persistence import FileExecutionRepository, JsonlEventSink
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.application.live.safety import LedgerSafetyRepository
    from ohlryn.live import (
        ExchangeOrder,
        ExchangePositionSide,
        LiveExecutionCoordinator,
        OrderIntent,
        OrderSide,
        OrderStatus,
        SystemClock,
        TimeInForce,
    )
    from ohlryn.models.trade import OrderType

    config = _enabled_config(tmp_path)
    composition = compose_live_run(load_live_run_config(config))
    application = LiveApplication(composition, clock=SystemClock())
    safety = LedgerSafetyRepository(tmp_path / "runtime")
    cancelled: list[str | None] = []
    venue_started = asyncio.Event()
    venue_may_acknowledge = asyncio.Event()

    async def submit_at_boundary(**order) -> ExchangeOrder:
        venue_started.set()
        await venue_may_acknowledge.wait()
        return ExchangeOrder(
            order_id="venue-in-flight",
            client_order_id=order["client_order_id"],
            symbol=order["symbol"],
            status=OrderStatus.PENDING,
            type=OrderType.MARKET,
            side=OrderSide.BUY,
            position_side=ExchangePositionSide.BOTH,
            price=0.0,
            avg_price=0.0,
            orig_qty=1.0,
            exec_qty=0.0,
            exec_quote=0.0,
            time_in_force=TimeInForce.GTC,
            updated_at=datetime.now(UTC),
        )

    async def cancel_at_boundary(
        symbol: str,
        order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> dict:
        cancelled.append(client_order_id)
        return {}

    composition.venue.create_order = submit_at_boundary  # type: ignore[method-assign]
    composition.venue.cancel_order = cancel_at_boundary  # type: ignore[method-assign]
    coordinator = LiveExecutionCoordinator(
        composition.venue,
        FileExecutionRepository(tmp_path / "runtime" / "checkpoint.json"),
        JsonlEventSink(tmp_path / "runtime" / "events.jsonl"),
    )
    command = SubmitOrder(
        OrderIntent(
            client_order_id="in-flight",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            amount=1.0,
            strategy_id="demo",
        )
    )

    route = asyncio.create_task(application._route(coordinator, safety, command, datetime.now(UTC)))
    await venue_started.wait()
    halt = asyncio.create_task(
        safety.halt(
            trigger="manual",
            source="operator-cli",
            reason="operator halted during submit",
        )
    )
    done, _ = await asyncio.wait({halt}, timeout=0.1)

    assert not done, "halt must linearize after an admitted venue submit"

    venue_may_acknowledge.set()
    assert await route
    halted = await halt
    assert halted.state.value == "entry-halted"
    assert application._submitted == 1
    await application._converge_safety(coordinator, safety)

    assert cancelled == ["in-flight"]
    assert application._cancelled == 1


async def test_entry_halt_still_routes_reduce_only_exits(tmp_path: Path) -> None:
    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.handler import SubmitOrder
    from ohlryn.application.live.persistence import FileExecutionRepository, JsonlEventSink
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.application.live.safety import LedgerSafetyRepository
    from ohlryn.live import LiveExecutionCoordinator, OrderIntent, OrderSide, SystemClock
    from ohlryn.models.trade import OrderType

    config = _enabled_config(tmp_path)
    composition = compose_live_run(load_live_run_config(config))
    application = LiveApplication(composition, clock=SystemClock())
    safety = LedgerSafetyRepository(tmp_path / "runtime")
    await safety.halt(trigger="manual", source="operator-cli", reason="operator halt")
    coordinator = LiveExecutionCoordinator(
        composition.venue,
        FileExecutionRepository(tmp_path / "runtime" / "checkpoint.json"),
        JsonlEventSink(tmp_path / "runtime" / "events.jsonl"),
    )
    exit_order = SubmitOrder(
        OrderIntent(
            client_order_id="reduce-only-exit",
            symbol="BTC/USDT:USDT",
            side=OrderSide.SELL,
            order_type=OrderType.MARKET,
            amount=1.0,
            reduce_only=True,
            strategy_id="demo",
        )
    )

    assert await application._route(coordinator, safety, exit_order, datetime.now(UTC))
    assert application._submitted == 1


async def test_entry_halt_routes_strategy_decrease_without_wire_reduce_only(
    tmp_path: Path,
) -> None:
    """Strategy ownership may shrink while the one-way account net grows."""

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.handler import SubmitOrder
    from ohlryn.application.live.persistence import FileExecutionRepository, JsonlEventSink
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.application.live.safety import LedgerSafetyRepository
    from ohlryn.live import (
        LiveExecutionCoordinator,
        OrderIntent,
        OrderSide,
        StrategyRisk,
        SystemClock,
    )
    from ohlryn.models.trade import OrderType

    config = _enabled_config(tmp_path)
    composition = compose_live_run(load_live_run_config(config))
    application = LiveApplication(composition, clock=SystemClock())
    safety = LedgerSafetyRepository(tmp_path / "runtime")
    await safety.halt(trigger="manual", source="operator-cli", reason="operator halt")
    coordinator = LiveExecutionCoordinator(
        composition.venue,
        FileExecutionRepository(tmp_path / "runtime" / "checkpoint.json"),
        JsonlEventSink(tmp_path / "runtime" / "events.jsonl"),
    )
    decrease = SubmitOrder(
        OrderIntent(
            client_order_id="strategy-a-close",
            symbol="BTC/USDT:USDT",
            side=OrderSide.SELL,
            order_type=OrderType.MARKET,
            amount=1.0,
            logical_risk=StrategyRisk.DECREASE,
            reduce_only=False,
            strategy_id="strategy-a",
        )
    )

    assert await application._route(coordinator, safety, decrease, datetime.now(UTC))
    snapshot = coordinator.get_order("strategy-a-close")
    assert snapshot is not None
    assert snapshot.logical_risk is StrategyRisk.DECREASE
    assert not snapshot.reduce_only


async def test_both_protector_cancel_pending_defers_the_signed_decrease(
    tmp_path: Path,
) -> None:
    """A cancel transport ACK cannot authorize a stale primary close."""

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.decrease_admission import StrategyDecreaseAdmission
    from ohlryn.application.live.handler import CancelOrder, SubmitOrder
    from ohlryn.application.live.persistence import FileExecutionRepository, JsonlEventSink
    from ohlryn.application.live.position_ledger import LivePositionLedger
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.application.live.safety import LedgerSafetyRepository
    from ohlryn.application.live.trade_store import SqliteTradeStore
    from ohlryn.live import (
        ExecutionOrderRole,
        LiveExecutionCoordinator,
        OrderIntent,
        OrderSide,
        StrategyRisk,
        SystemClock,
    )
    from ohlryn.models.trade import OrderType

    config = _enabled_config(tmp_path)
    composition = compose_live_run(load_live_run_config(config))
    application = LiveApplication(composition, clock=SystemClock())
    safety = LedgerSafetyRepository(tmp_path / "runtime")
    coordinator = LiveExecutionCoordinator(
        composition.venue,
        FileExecutionRepository(tmp_path / "runtime" / "checkpoint.json"),
        JsonlEventSink(tmp_path / "runtime" / "events.jsonl"),
    )
    store = SqliteTradeStore(tmp_path / "runtime" / "trades.db")
    application._decrease_admission = StrategyDecreaseAdmission(
        coordinator,
        LivePositionLedger(store),
        application._instrument_symbols,
    )
    protector = OrderIntent(
        client_order_id="strategy-a-stop",
        symbol="BTC/USDT:USDT",
        side=OrderSide.SELL,
        order_type=OrderType.STOP_MARKET,
        amount=1.0,
        price=90.0,
        reduce_only=True,
        role=ExecutionOrderRole.PROTECTIVE,
        rests=True,
        strategy_id="strategy-a",
        logical_risk=StrategyRisk.DECREASE,
    )
    await coordinator.submit(protector)
    await application._route(
        coordinator,
        safety,
        CancelOrder(protector.client_order_id),
        datetime.now(UTC),
    )
    close = SubmitOrder(
        OrderIntent(
            client_order_id="strategy-a-signed-close",
            symbol=protector.symbol,
            side=OrderSide.SELL,
            order_type=OrderType.MARKET,
            amount=1.0,
            reduce_only=False,
            strategy_id="strategy-a",
            logical_risk=StrategyRisk.DECREASE,
        )
    )

    routed = await application._route(coordinator, safety, close, datetime.now(UTC))

    assert routed is False
    assert coordinator.get_order(close.intent.client_order_id) is None
    store.close()


async def test_tick_result_resumes_decreases_on_the_runner_seam(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace
    from types import SimpleNamespace

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import SystemClock

    class Coordinator:
        def poll_resting_every(self, interval) -> None:
            pass

        async def tick(self, now: datetime, **_keywords):
            return (SimpleNamespace(symbol="BTC/USDT:USDT"),)

    class Admission:
        def __init__(self) -> None:
            self.symbols: list[str] = []

        async def on_projection(self, symbol: str) -> int:
            self.symbols.append(symbol)
            return 1

    async def no_op(*args, **kwargs) -> None:
        return None

    config = _enabled_config(tmp_path)
    composition = replace(
        compose_live_run(load_live_run_config(config)),
        strategies=(),
    )
    application = LiveApplication(composition, clock=SystemClock())
    admission = Admission()
    application._decrease_admission = admission  # type: ignore[assignment]
    application._decrease_admission_ready = True
    monkeypatch.setattr(application, "_observe_account", no_op)
    monkeypatch.setattr(application, "_converge_safety", no_op)
    context = SimpleNamespace(
        market=object(),
        order_book=object(),
        orders_enabled=True,
        store=object(),
        ledger=object(),
    )

    await _tick(
        application,  # type: ignore[arg-type]
        Coordinator(),
        object(),
        context,
        datetime.now(UTC),
    )

    assert admission.symbols == ["BTC/USDT:USDT"]
    assert application._submitted == 1


async def test_a_read_only_startup_never_resumes_a_durable_decrease(tmp_path: Path) -> None:
    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import SystemClock

    class Admission:
        def __init__(self) -> None:
            self.symbols: list[str] = []

        async def on_projection(self, symbol: str) -> int:
            self.symbols.append(symbol)
            return 1

    config = _enabled_config(tmp_path, orders=False)
    application = LiveApplication(
        compose_live_run(load_live_run_config(config)), clock=SystemClock()
    )
    admission = Admission()

    await application._resume_decreases(admission, "BTC/USDT:USDT")  # type: ignore[arg-type]

    assert admission.symbols == []
    assert application._submitted == 0


def test_consecutive_account_observation_failures_trip_without_stopping_the_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """명시된 연속 실패만 latch하고, trip 뒤에도 strategy tick/process는 계속 돈다."""

    monkeypatch.setenv("OHLRYN_TEST_ACCOUNT_PATTERN", "FF")
    config = _enabled_config(
        tmp_path,
        strategy_source=_QUIET_STRATEGY,
        connector="account_venue:make_connector",
        automatic_safety={"account_observation_failure_threshold": 2},
    )

    # Start-up reconciles the account itself; each further round audits once.
    assert main(["live", "run", "--config", str(config), "--rounds", "3"]) == 0

    safety = safety_state(tmp_path / "runtime")
    assert safety["state"] == "entry-halted"
    assert safety["trigger"] == "account-observation-failures"
    assert "stopped after" in capsys.readouterr().out


async def test_the_audit_is_a_timer_on_its_own_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The audit is a REST cost on its own cadence; no decision waits for it, and
    nothing asks for it between its moments."""

    from dataclasses import replace
    from types import SimpleNamespace

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication

    audits = 0

    async def audited(*args, **kwargs) -> None:
        nonlocal audits
        audits += 1

    config = _enabled_config(tmp_path, audit_interval=60)
    composition = replace(compose_live_run(load_live_run_config(config)), strategies=())
    clock = _FixedClock(datetime(2026, 10, 6, 12, 0, tzinfo=UTC))
    application = LiveApplication(composition, clock=clock)
    monkeypatch.setattr(application, "_observe_account", audited)
    application._coordinator = SimpleNamespace(orders=lambda: ())  # type: ignore[assignment]
    application._safety = object()  # type: ignore[assignment]
    application._live_context = SimpleNamespace(ledger=object())  # type: ignore[assignment]

    await application._run_audit(clock.now(), ())
    assert audits == 1
    # Set for a minute on, and not before.
    assert application._scheduler.timer_at(("audit",)) == clock.now() + timedelta(seconds=60)
    clock.set(clock.now() + timedelta(seconds=59))
    assert await application._scheduler.run_due() == 0
    assert audits == 1
    clock.set(clock.now() + timedelta(seconds=1))
    assert await application._scheduler.run_due() == 1
    assert audits == 2


async def test_a_reconnected_order_stream_is_reconciled_at_once_not_on_the_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A replaced socket is the one gap the interval must not sit out.

    What the stream did not deliver while it was down is exactly what only a
    read can recover. The stream announces the new socket, and that is an
    event the run reconciles on -- ahead of any decision.
    """

    from dataclasses import replace
    from types import SimpleNamespace

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import SystemClock

    audits: list[bool] = []

    async def audited(*args, orders: bool = True, advisory: bool = False, **kwargs) -> None:
        audits.append(advisory)

    config = _enabled_config(tmp_path, audit_interval=120)
    composition = replace(compose_live_run(load_live_run_config(config)), strategies=())
    application = LiveApplication(composition, clock=SystemClock())
    monkeypatch.setattr(application, "_observe_account", audited)
    monkeypatch.setattr(application, "_reconcile_stream_gap", AsyncMock())
    manager = SimpleNamespace(connection_epoch=1, connected=True)
    application._order_binding = SimpleNamespace(manager=manager)
    application._account_audited_stream_epoch = 1
    application._coordinator = SimpleNamespace(orders=lambda: ())  # type: ignore[assignment]
    application._safety = object()  # type: ignore[assignment]
    application._live_context = SimpleNamespace(ledger=object())  # type: ignore[assignment]
    assert application._exposure_ready

    manager.connection_epoch = 2
    assert not application._exposure_ready, "a replaced socket holds exposure until reconciled"
    application._stream_reconnected(2)
    assert application._scheduler.has_events

    assert await application._scheduler.run_due() == 1

    # A full reconciliation -- holds and all -- and the socket is covered again.
    assert audits == [False]
    assert application._account_audited_stream_epoch == 2
    assert application._exposure_ready


async def test_a_flapping_order_stream_reconciles_once_per_look_not_once_per_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A socket cycling on its backoff posts one reconciliation, not one per cycle."""

    from dataclasses import replace
    from types import SimpleNamespace

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import SystemClock

    audits = 0

    async def audited(*args, **kwargs) -> None:
        nonlocal audits
        audits += 1

    config = _enabled_config(tmp_path, audit_interval=120)
    composition = replace(compose_live_run(load_live_run_config(config)), strategies=())
    application = LiveApplication(composition, clock=SystemClock())
    monkeypatch.setattr(application, "_observe_account", audited)
    monkeypatch.setattr(application, "_reconcile_stream_gap", AsyncMock())
    manager = SimpleNamespace(connection_epoch=1, connected=True)
    application._order_binding = SimpleNamespace(manager=manager)
    application._account_audited_stream_epoch = 1
    application._coordinator = SimpleNamespace(orders=lambda: ())  # type: ignore[assignment]
    application._safety = object()  # type: ignore[assignment]
    application._live_context = SimpleNamespace(ledger=object())  # type: ignore[assignment]

    for cycle in range(2, 8):
        manager.connection_epoch = cycle
        application._stream_reconnected(cycle)
    await application._scheduler.run_due()

    assert audits == 1, "a flap must not buy one audit per socket"
    assert application._account_audited_stream_epoch == 7


@pytest.mark.parametrize("outcome", ["missing", "unowned", "resolved", "unprojected"])
async def test_a_reconnection_resolves_every_managed_order_before_the_account_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    from dataclasses import replace

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import ExecutionStatus, SystemClock

    pending = SimpleNamespace(
        status=ExecutionStatus.PENDING,
        symbol="BTC/USDT:USDT",
        order_id="venue-1",
        client_order_id="managed-1",
    )
    terminal = object()
    events: list[str] = []

    async def get_order(**kwargs):
        events.append("order")
        return None if outcome == "missing" else terminal

    async def audited(*args, **kwargs) -> None:
        events.append("account")

    config = _enabled_config(tmp_path, audit_interval=120)
    composition = replace(compose_live_run(load_live_run_config(config)), strategies=())
    composition.venue.get_order = get_order  # type: ignore[method-assign]
    application = LiveApplication(composition, clock=SystemClock())
    monkeypatch.setattr(application, "_observe_account", audited)
    manager = SimpleNamespace(connection_epoch=2, connected=True)
    application._order_binding = SimpleNamespace(manager=manager)
    application._account_audited_stream_epoch = 1
    coordinator = SimpleNamespace(
        orders=lambda: (pending,),
        get_order=lambda client_order_id: pending,
        has_pending_fill_projection=lambda client_order_id: outcome == "unprojected",
        on_exchange_update=AsyncMock(return_value=None if outcome == "unowned" else pending),
        may_never_have_been_placed=lambda client_order_id: False,
    )
    application._coordinator = coordinator  # type: ignore[assignment]
    application._safety = object()  # type: ignore[assignment]
    application._live_context = SimpleNamespace(ledger=object())  # type: ignore[assignment]

    await application._run_reconnected(application._clock.now(), (2,))

    if outcome == "resolved":
        assert events == ["order", "account"]
        assert application._account_audited_stream_epoch == 2
        assert application._scheduler.timer_at(("reconnect-retry",)) is None
    else:
        # An order that cannot be resolved stops the reconciliation short of
        # the account, and it is tried again rather than given up on.
        assert events == ["order"]
        assert application._account_audited_stream_epoch == 1
        assert application._scheduler.timer_at(("reconnect-retry",)) is not None
        assert not application._exposure_ready


async def test_the_tick_asks_about_the_account_in_the_mode_that_does_not_sleep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The transport's rate-limit retry is a sleep, and this caller is a clock.

    Both reads, not one: the conditional order book is on its own endpoint and
    is refused as often as the position read is.
    """

    from dataclasses import replace
    from types import SimpleNamespace

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import SystemClock

    asked: list[bool] = []

    class Venue:
        async def get_positions(self, *, retry_rate_limit: bool = True) -> list:
            asked.append(retry_rate_limit)
            return []

        async def get_open_orders(
            self, symbol: str | None = None, *, retry_rate_limit: bool = True
        ) -> list:
            asked.append(retry_rate_limit)
            return []

    config = _enabled_config(tmp_path)
    composition = replace(
        compose_live_run(load_live_run_config(config)),
        strategies=(),
        venue=Venue(),  # type: ignore[arg-type]
    )
    application = LiveApplication(composition, clock=SystemClock())

    async def reconciled(*args, **kwargs) -> None:
        return None

    monkeypatch.setattr(application, "_reconcile_positions", reconciled)
    monkeypatch.setattr(application, "_remember_external_orders", lambda *args, **kwargs: None)
    monkeypatch.setattr(application, "_report_undeclared_owners", lambda *args, **kwargs: None)

    await application._observe_account(SimpleNamespace(), SimpleNamespace())  # type: ignore[arg-type]

    assert asked == [False, False]


async def test_a_tick_between_audits_still_admits_operator_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once the audit has a cadence, most ticks do not look -- and must not say so.

    "Did not look" and "looked and was refused" are the same sentence and
    opposite facts. Reading the first as the second would hold the operator's
    queue in `lifecycle_only` for fifty-nine of every sixty seconds, so a
    manual close would sit unexecuted through the minute someone typed it.
    """

    from dataclasses import replace
    from types import SimpleNamespace

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import SystemClock

    class Coordinator:
        def poll_resting_every(self, interval) -> None:
            pass

        async def tick(self, now: datetime, **_keywords):
            return ()

    class Control:
        store = SimpleNamespace(status=lambda: {"paused": False})

        async def resume(self, context) -> None:
            return None

    async def no_op(*args, **kwargs) -> None:
        return None

    config = _enabled_config(tmp_path)
    composition = replace(
        compose_live_run(load_live_run_config(config)),
        strategies=(),
    )
    application = LiveApplication(composition, clock=SystemClock())
    application._operator_control = Control()  # type: ignore[assignment]
    monkeypatch.setattr(application, "_converge_safety", no_op)
    context = SimpleNamespace(
        market=object(),
        order_book=object(),
        orders_enabled=True,
        store=object(),
        ledger=object(),
    )

    await _tick(
        application,  # type: ignore[arg-type]
        Coordinator(),
        object(),
        context,
        datetime.now(UTC),
    )

    assert application._audit_ok, "a tick inside the audit's interval has a current picture"


async def test_a_congested_tick_parks_the_operator_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A throttled tick did not look at the account, so it admits no new operator action."""

    from dataclasses import replace
    from types import SimpleNamespace

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import AccountObservation, LiveApplication
    from ohlryn.live import BinanceRateLimited, SystemClock

    class Coordinator:
        def poll_resting_every(self, interval) -> None:
            pass

        async def tick(self, now: datetime, **_keywords):
            return ()

    class Control:
        store = SimpleNamespace(status=lambda: {"paused": False})

        async def resume(self, context) -> None:
            return None

    async def no_op(*args, **kwargs) -> None:
        return None

    async def throttled(*args, **kwargs) -> None:
        raise BinanceRateLimited(
            -1003, "Too many requests.", status=429, endpoint="/fapi/v3/positionRisk"
        )

    config = _enabled_config(tmp_path)
    composition = replace(
        compose_live_run(load_live_run_config(config)),
        strategies=(),
    )
    application = LiveApplication(composition, clock=SystemClock())
    application._operator_control = Control()  # type: ignore[assignment]
    monkeypatch.setattr(application, "_observe_account", throttled)
    monkeypatch.setattr(application, "_converge_safety", no_op)
    context = SimpleNamespace(
        market=object(),
        order_book=object(),
        orders_enabled=True,
        store=object(),
        ledger=object(),
    )

    assert (
        await _audit(application, Coordinator(), object(), context)  # type: ignore[arg-type]
        is AccountObservation.DEFERRED
    )
    await _tick(
        application,  # type: ignore[arg-type]
        Coordinator(),
        object(),
        context,
        datetime.now(UTC),
    )

    assert not application._audit_ok, "a run that did not look must not admit new operator action"


async def test_a_deferred_account_read_blocks_strategy_increases_at_the_runner_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.handler import SubmitOrder
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import OrderIntent, OrderSide, StrategyRisk, SystemClock
    from ohlryn.models.trade import OrderType

    routed: list[str] = []

    class Coordinator:
        def poll_resting_every(self, interval) -> None:
            pass

        async def tick(self, now: datetime, **_keywords):
            return ()

    class Strategy:
        strategy_id = "grid"

        async def on_candle_close(self, context):
            return (
                SubmitOrder(
                    OrderIntent(
                        client_order_id="grid-entry",
                        symbol="BTC/USDT:USDT",
                        side=OrderSide.BUY,
                        order_type=OrderType.LIMIT,
                        amount=1.0,
                        price=90.0,
                        strategy_id=self.strategy_id,
                        logical_risk=StrategyRisk.INCREASE,
                    )
                ),
            )

    async def no_op(*args, **kwargs) -> None:
        return None

    async def route(coordinator, safety, command, now) -> bool:
        routed.append(command.intent.client_order_id)
        return True

    config = _enabled_config(tmp_path)
    composition = replace(
        compose_live_run(load_live_run_config(config)),
        strategies=(Strategy(),),
    )
    application = LiveApplication(composition, clock=SystemClock())
    # The last account reading was deferred: the run has not looked.
    application._audit_ok = False
    monkeypatch.setattr(application, "_converge_safety", no_op)
    monkeypatch.setattr(application, "_breaches_limits", no_op)
    monkeypatch.setattr(application, "_route", route)
    context = SimpleNamespace(
        market=object(), order_book=object(), orders_enabled=True, store=object(), ledger=object()
    )

    await _tick(
        application,  # type: ignore[arg-type]
        Coordinator(),
        object(),
        context,
        datetime.now(UTC),
    )

    assert routed == []

    # The next reading succeeded.
    application._audit_ok = True

    class EmptyCoordinator:
        def orders(self):
            return ()

    application._remember_external_orders(
        EmptyCoordinator(),
        [
            SimpleNamespace(
                symbol="BTC/USDT:USDT",
                client_order_id="manual-order",
                order_id="venue-1",
                type=OrderType.LIMIT,
            )
        ],
    )
    # An order this run does not own is reported, not a reason to hold back.
    await _tick(application, Coordinator(), object(), context, datetime.now(UTC))  # type: ignore[arg-type]
    assert routed == ["grid-entry"]

    application._position_mismatch_symbols.add("BTC/USDT:USDT")
    await _tick(application, Coordinator(), object(), context, datetime.now(UTC))  # type: ignore[arg-type]
    assert routed == ["grid-entry"]

    application._position_mismatch_symbols.clear()
    await _tick(application, Coordinator(), object(), context, datetime.now(UTC))  # type: ignore[arg-type]
    assert routed == ["grid-entry", "grid-entry"]


async def test_the_final_route_blocks_operator_increase_when_the_position_disagrees(
    tmp_path: Path,
) -> None:
    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.handler import CancelOrder, SubmitOrder
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import OrderIntent, OrderSide, SystemClock
    from ohlryn.live._order_identity import new_grid_order_id
    from ohlryn.models.trade import OrderType

    application = LiveApplication(
        compose_live_run(load_live_run_config(_enabled_config(tmp_path))),
        clock=SystemClock(),
    )
    command = SubmitOrder(
        OrderIntent(
            client_order_id="manual-entry",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            amount=1.0,
            strategy_id="demo",
        )
    )
    application._position_mismatch_symbols.add("BTC/USDT:USDT")

    routed = await application._route(object(), object(), command, datetime.now(UTC))  # type: ignore[arg-type]

    assert routed is False
    assert application._suppressed == 1

    grid_id = new_grid_order_id()
    coordinator = SimpleNamespace(
        get_order=lambda client_order_id: SimpleNamespace(symbol="BTC/USDT:USDT")
    )
    cancelled = await application._route(  # type: ignore[arg-type]
        coordinator, object(), CancelOrder(grid_id), datetime.now(UTC)
    )
    assert cancelled is False
    assert application._suppressed == 2


async def test_a_definitely_unsent_grid_attempt_is_removed_from_its_saved_plan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.grid_state import grid_attempt_record
    from ohlryn.application.live.handler import SubmitOrder
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import OrderIntent, OrderSide, SystemClock
    from ohlryn.live._order_identity import new_grid_order_id
    from ohlryn.models.trade import OrderType

    application = LiveApplication(
        compose_live_run(load_live_run_config(_enabled_config(tmp_path))),
        clock=SystemClock(),
    )
    intent = OrderIntent(
        client_order_id=new_grid_order_id(),
        symbol="BTC/USDT:USDT",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        amount=2.0,
        price=90.0,
        strategy_id="demo",
        rests=True,
        tag="1:L:90",
    )
    store = SqliteTradeStore(tmp_path / "grid-trades.db")
    key = "grid_ladder:demo:BTC/USDT:USDT"
    try:
        await store.set_kv(
            key,
            {
                "attempt_ids": [intent.client_order_id],
                "prepared_attempts": {intent.client_order_id: grid_attempt_record(intent)},
            },
        )
        context = SimpleNamespace(store=store)
        await application._apply(  # type: ignore[arg-type]
            object(),
            object(),
            SimpleNamespace(strategy_id="demo"),
            (SubmitOrder(intent),),
            datetime.now(UTC),
            context,
            allow_increase=False,
        )

        state = await store.get_kv(key)
        assert state["attempt_ids"] == []
        assert state["prepared_attempts"] == {}

        await store.set_kv(
            key,
            {
                "attempt_ids": [intent.client_order_id],
                "prepared_attempts": {intent.client_order_id: grid_attempt_record(intent)},
            },
        )

        async def no_breach(*args, **kwargs):
            return None

        async def ambiguous(*args, **kwargs):
            raise RuntimeError("venue receipt unknown")

        monkeypatch.setattr(application, "_breaches_limits", no_breach)
        monkeypatch.setattr(application, "_route", ambiguous)
        await application._apply(  # type: ignore[arg-type]
            object(),
            object(),
            SimpleNamespace(strategy_id="demo"),
            (SubmitOrder(intent),),
            datetime.now(UTC),
            context,
            allow_increase=True,
        )
        state = await store.get_kv(key)
        assert state["attempt_ids"] == [intent.client_order_id]
    finally:
        store.close()


async def test_venue_congestion_is_not_a_run_that_cannot_see_its_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first rate-limit refusal is about the minute, not about the account.

    Counting it would halt entries for being one of several bots on a busy
    host. The streak is also not *cleared* by one: congestion is no more
    evidence that the account can be seen than that it cannot.
    """

    from dataclasses import replace
    from types import SimpleNamespace

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import AccountObservation, LiveApplication
    from ohlryn.live import BinanceRateLimited, SystemClock

    # One: reaching for the threshold at all would halt here, and the safety
    # repository below is a bare object, so it would raise instead.
    config = _enabled_config(
        tmp_path, automatic_safety={"account_observation_failure_threshold": 1}
    )
    composition = replace(
        compose_live_run(load_live_run_config(config)),
        strategies=(),
    )
    application = LiveApplication(composition, clock=SystemClock())
    attempts = 0

    async def refuse(*args, **kwargs) -> None:
        nonlocal attempts
        attempts += 1
        raise BinanceRateLimited(
            -1003, "Too many requests.", status=429, endpoint="/fapi/v3/positionRisk"
        )

    monkeypatch.setattr(application, "_observe_account", refuse)
    context = SimpleNamespace(ledger=object())

    # The safety repository is a bare object: reaching for it at all would
    # raise here, which is the assertion that congestion never trips it.
    observation = await _audit(application, object(), object(), context)  # type: ignore[arg-type]

    assert observation is AccountObservation.DEFERRED
    assert attempts == 1
    assert application._account_observation_failure_streak == 0

    observation = await _audit(application, object(), object(), context)  # type: ignore[arg-type]

    assert observation is AccountObservation.DEFERRED
    assert attempts == 1, "the next tick stands down instead of spending another refusal"


async def test_an_endless_rate_limit_still_reaches_the_configured_halt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A venue reports an hours-long IP ban with the code it reports a busy minute with.

    Without a ceiling on the excuse, a banned run would stand down, report
    itself reconciled and keep entering positions against an account nothing
    had audited -- for as long as the ban lasted.
    """

    import time
    from dataclasses import replace
    from types import SimpleNamespace

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import AccountObservation, LiveApplication
    from ohlryn.live import BinanceRateLimited, SystemClock

    config = _enabled_config(
        tmp_path, automatic_safety={"account_observation_failure_threshold": 2}
    )
    composition = replace(
        compose_live_run(load_live_run_config(config)),
        strategies=(),
    )
    application = LiveApplication(composition, clock=SystemClock())
    halts: list[str] = []

    class Safety:
        async def halt(self, *, occurred_at, trigger, source, reason):
            halts.append(trigger)
            return SimpleNamespace(
                incident_id="incident-1", exposure_allowed=False, trigger=trigger, reason=reason
            )

    async def banned(*args, **kwargs) -> None:
        raise BinanceRateLimited(
            -1003,
            "Way too many requests; IP banned until 1700000000.",
            status=418,
            endpoint="/fapi/v3/positionRisk",
        )

    monkeypatch.setattr(application, "_observe_account", banned)
    safety = Safety()
    context = SimpleNamespace(ledger=object())

    # The first refusal is the busy minute and is forgiven. Each stand-down is
    # then expired by hand, standing in for the minute the run would wait.
    first = await _audit(application, object(), safety, context)  # type: ignore[arg-type]
    assert first is AccountObservation.DEFERRED
    assert application._account_observation_failure_streak == 0
    assert halts == []

    for expected_streak in (1, 2):
        application._account_observation_stand_down_until = time.monotonic() - 1
        later = await _audit(application, object(), safety, context)  # type: ignore[arg-type]
        assert later is AccountObservation.FAILED
        assert application._account_observation_failure_streak == expected_streak

    assert halts == ["account-observation-failures"]


async def test_a_banned_run_reports_blind_on_every_tick_not_only_the_refused_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The protection that does not need an opt-in number.

    `account_observation_failure_threshold` may be omitted, and then nothing
    ever trips. So once the congestion excuse is spent, the ticks *between*
    refusals have to say so too -- otherwise a run under a multi-hour ban would
    report itself reconciled for 59 of every 60 seconds, keep its operator
    queue open and keep converging risk, on a default config where no
    threshold was ever set.
    """

    import time
    from dataclasses import replace
    from types import SimpleNamespace

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import AccountObservation, LiveApplication
    from ohlryn.live import BinanceRateLimited, SystemClock

    # No automatic_safety: the trigger is off, which is the default.
    config = _enabled_config(tmp_path)
    composition = replace(
        compose_live_run(load_live_run_config(config)),
        strategies=(),
    )
    application = LiveApplication(composition, clock=SystemClock())

    async def banned(*args, **kwargs) -> None:
        raise BinanceRateLimited(
            -1003, "IP banned until 1700000000.", status=418, endpoint="/fapi/v3/positionRisk"
        )

    monkeypatch.setattr(application, "_observe_account", banned)
    context = SimpleNamespace(ledger=object())

    # The busy minute, and the ticks that wait it out.
    assert (
        await _audit(application, object(), object(), context)  # type: ignore[arg-type]
        is AccountObservation.DEFERRED
    )
    assert (
        await _audit(application, object(), object(), context)  # type: ignore[arg-type]
        is AccountObservation.DEFERRED
    )

    # The window passes and the refusal comes back. Now it is not a busy minute.
    application._account_observation_stand_down_until = time.monotonic() - 1
    assert (
        await _audit(application, object(), object(), context)  # type: ignore[arg-type]
        is AccountObservation.FAILED
    )

    # And every tick until the next attempt says the same, rather than
    # reporting a run that looked.
    assert (
        await _audit(application, object(), object(), context)  # type: ignore[arg-type]
        is AccountObservation.FAILED
    )


async def test_an_account_read_that_failed_still_leaves_the_tick_unreconciled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only congestion is excused. Anything else is a run that went blind."""

    from dataclasses import replace
    from types import SimpleNamespace

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import AccountObservation, LiveApplication
    from ohlryn.live import SystemClock

    config = _enabled_config(tmp_path)
    composition = replace(
        compose_live_run(load_live_run_config(config)),
        strategies=(),
    )
    application = LiveApplication(composition, clock=SystemClock())

    async def fail(*args, **kwargs) -> None:
        raise TimeoutError("the account endpoint did not answer")

    monkeypatch.setattr(application, "_observe_account", fail)
    context = SimpleNamespace(ledger=object())

    observation = await _audit(application, object(), object(), context)  # type: ignore[arg-type]

    assert observation is AccountObservation.FAILED
    assert application._account_observation_failure_streak == 1
    assert application._account_observation_stand_down_until is None


async def _account_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, readings: list[BaseException | None]
) -> tuple[list[str], list[logging.LogRecord]]:
    """Audit once per reading, 2.5 minutes apart, through the real alert handler.

    ``None`` is a reading that succeeds. Returns what reached the person --
    error alerts and state alerts alike -- and every failure the log kept.
    """

    from dataclasses import replace

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.application.live.telegram_transport import TelegramLoggingHandler

    sent: list[str] = []
    logged: list[logging.LogRecord] = []

    class Transport:
        def send_error(self, context: str, error: str) -> None:
            sent.append(error)

    class Notifier:
        async def notify(self, level: str, message: str) -> None:
            sent.append(message)

    class Kept(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if record.getMessage() == "live account observation failed":
                logged.append(record)

    config = _enabled_config(tmp_path)
    composition = replace(compose_live_run(load_live_run_config(config)), strategies=())
    clock = _FixedClock(datetime(2026, 12, 4, 10, 14, tzinfo=UTC))
    application = LiveApplication(composition, clock=clock)
    application._state_notifier = Notifier()  # type: ignore[assignment]
    pending = iter(readings)

    async def observe(*args, **kwargs) -> None:
        failure = next(pending)
        if failure is not None:
            raise failure

    monkeypatch.setattr(application, "_observe_account", observe)
    context = SimpleNamespace(ledger=object())
    handlers = (TelegramLoggingHandler(Transport()), Kept())  # type: ignore[arg-type]
    root = logging.getLogger()
    for handler in handlers:
        root.addHandler(handler)
    try:
        for _ in readings:
            await _audit(application, object(), object(), context)  # type: ignore[arg-type]
            clock.set(clock.now() + timedelta(minutes=2.5))
    finally:
        for handler in handlers:
            root.removeHandler(handler)
    return sent, logged


async def test_a_venue_outage_is_one_alert_when_it_starts_and_one_when_it_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2026-12-04: KIS 접속 시간 초과 30번(72분)이 Telegram 30통이었다.

    같은 원인은 첫 실패 한 통, 회복 한 통(그 사이 건수·기간)만 간다.
    로그에는 실패가 모두 남는다.
    """

    readings: list[BaseException | None] = [TimeoutError("the account endpoint did not answer")]
    sent, logged = await _account_outage(tmp_path, monkeypatch, readings * 30 + [None])

    assert len(sent) == 2
    assert sent[0].startswith("live account observation failed\nCause: TimeoutError")
    assert sent[1] == (
        "✅ account observation recovered after 30 failed readings over 75m, "
        "since 10:14:00 UTC: TimeoutError ×30"
    )
    assert len(logged) == 30
    assert all(record.exc_info for record in logged)


async def test_each_cause_of_an_outage_is_alerted_on_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """원인이 바뀌면 새 원인의 첫 실패도 알리고, 회복은 원인별 건수로 한 번 알린다.
    회복 뒤 다시 실패하면 새 장애로 다시 알린다."""

    from ohlryn.live.errors import KisAPIError

    def timeout() -> TimeoutError:
        return TimeoutError("the account endpoint did not answer")

    def refused() -> KisAPIError:
        return KisAPIError("EGW00300", "refused")

    sent, logged = await _account_outage(
        tmp_path,
        monkeypatch,
        [timeout(), refused(), timeout(), refused(), refused(), None, refused(), None],
    )

    assert [message.splitlines()[0] for message in sent] == [
        "live account observation failed",
        "live account observation failed",
        "✅ account observation recovered after 5 failed readings over 12m, "
        "since 10:14:00 UTC: TimeoutError ×2, KisAPIError EGW00300 ×3",
        "live account observation failed",
        "✅ account observation recovered after 1 failed reading over 2m, "
        "since 10:29:00 UTC: KisAPIError EGW00300 ×1",
    ]
    assert "Cause: TimeoutError" in sent[0]
    assert "Cause: KisAPIError" in sent[1]
    assert "Cause: KisAPIError" in sent[3]
    assert len(logged) == 6


def test_account_observation_success_resets_its_streak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OHLRYN_TEST_ACCOUNT_PATTERN", "FSF")
    config = _enabled_config(
        tmp_path,
        strategy_source=_QUIET_STRATEGY,
        connector="account_venue:make_connector",
        automatic_safety={"account_observation_failure_threshold": 2},
    )

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0

    safety = safety_state(tmp_path / "runtime")
    assert safety["state"] == "running"
    assert safety["revision"] == 1


def test_unstated_account_failure_threshold_never_trips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OHLRYN_TEST_ACCOUNT_PATTERN", "FFF")
    config = _enabled_config(
        tmp_path,
        strategy_source=_QUIET_STRATEGY,
        connector="account_venue:make_connector",
    )

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0

    safety = safety_state(tmp_path / "runtime")
    assert safety["state"] == "running"


def test_a_read_only_run_still_observes_a_fill_it_recovered(tmp_path: Path) -> None:
    """관측을 멈추면 체결된 주문이 이벤트 로그에 영영 나타나지 않는다.

    사고 뒤 안전하게 지켜보려고 읽기 전용으로 재시작한 실행이, 그동안 채워진
    주문을 모른 채 건강해 보이는 것이 가장 나쁜 조합이다.
    """

    import asyncio

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import SystemClock

    # First an order-enabled run, so there is a filled order to come back to.
    enabled = _enabled_config(tmp_path)
    assert main(["live", "run", "--config", str(enabled), "--rounds", "1"]) == 0

    # Then the same bot with orders closed, which is what somebody restarts as
    # after an incident.
    document = json.loads(enabled.read_text(encoding="utf-8"))
    document["runtime"] = {**document["runtime"], "orders": "disabled"}
    enabled.write_text(json.dumps(document), encoding="utf-8")

    read_only = load_live_run_config(enabled)
    composition = compose_live_run(read_only)
    assert not composition.gate.orders_enabled

    application = LiveApplication(composition, clock=SystemClock())
    summary = asyncio.run(application.run(rounds=1))

    # 복구한 주문은 이미 체결 상태이므로 관리 대상이 남지 않는다. 관측이
    # 돌았다는 사실은 tick이 예외 없이 끝났다는 것으로 확인한다.
    assert summary.tasks >= 1
    assert summary.refused == 0
    (client_order_id,) = [order["client_order_id"] for order in _checkpoint(tmp_path)["orders"]]
    assert client_order_id == _expected_demo_entry_id(_checkpoint(tmp_path)["orders"][0])


_REFUSING_VENUE = '''
"""The example venue, refusing every order it is asked to place."""

import os
import sys

sys.path.insert(0, os.environ["OHLRYN_TEST_EXAMPLE_WORKSPACE"])
from demo_venue import DemoVenue


class RefusingVenue(DemoVenue):
    async def create_order(self, *arguments, **keywords):
        raise RuntimeError("the venue refused this order")


def make_connector(**credentials):
    return RefusingVenue(**credentials)
'''


def _in_a_separate_process(config: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    """Run the CLI the way an operator does, so process-level effects are real.

    In-process runs share this interpreter's imports, signal handlers and open
    file descriptors. A restart that recovers from a checkpoint, and a lock that
    is released because a process ended, are only honestly observed across a
    real process boundary.
    """

    return subprocess.run(
        [sys.executable, "-m", "ohlryn.cli", "live", "run", "--config", str(config), *arguments],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env={
            **os.environ,
            "OHLRYN_DEMO_API_KEY": "demo-key",
            "OHLRYN_DEMO_SECRET_KEY": "demo-secret",
        },
    )


def test_a_separate_process_checkpoints_delivers_and_recovers(tmp_path: Path) -> None:
    """설정·주문·이벤트·재시작을 실제 프로세스 경계 너머에서 관측한다.

    in-process 실행은 같은 인터프리터의 import와 파일 디스크립터를 공유한다.
    checkpoint에서 복구하는 재시작과, 프로세스가 끝나서 풀리는 lock은 진짜
    프로세스 경계에서만 정직하게 관측된다.
    """

    config = _enabled_config(tmp_path)

    first = _in_a_separate_process(config, "--rounds", "1")
    assert first.returncode == 0, first.stderr
    assert "1 submitted" in first.stdout

    orders = _checkpoint(tmp_path)["orders"]
    # The id names the strategy, the instrument, the decision and the candle it
    # was made on, which is what a restarted process recomputes.
    (client_order_id,) = [order["client_order_id"] for order in orders]
    assert client_order_id == _expected_demo_entry_id(orders[0])
    assert orders[0]["status"] == "filled"
    assert {event["kind"] for event in _events(tmp_path)} >= {
        "submission_registered",
        "fill_applied",
        "terminal_confirmed",
    }
    delivered = len(_events(tmp_path))

    second = _in_a_separate_process(config, "--rounds", "1")
    assert second.returncode == 0, second.stderr
    assert "0 submitted, 0 cancelled, 0 suppressed, 0 refused" in second.stdout
    assert len(_checkpoint(tmp_path)["orders"]) == 1
    # 재시작이 이미 배달한 주문 이벤트를 다시 배달하지 않는다. 새 connector는
    # 이전 프로세스의 in-memory venue position을 갖지 않으므로 그 불일치는 별도
    # reconciliation evidence로 남고, 조용히 flat으로 축약되지 않는다.
    after_restart = _events(tmp_path)
    order_events = [
        event for event in after_restart if event["kind"] != "position_reconciliation_required"
    ]
    assert len(order_events) == delivered
    reconciliation = after_restart[-1]
    assert reconciliation["kind"] == "position_reconciliation_required"
    assert reconciliation["position_reconciliation"] == "deferred_recent_fill"


def test_a_process_that_refuses_to_start_releases_the_directory_it_took(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """중간에 실패한 프로세스가 lock을 쥔 채 사라지면 다음 실행이 영영 막힌다."""

    refusing = _fixture_config(tmp_path, monkeypatch, strategy=_REFUSING_START)
    failed = _in_a_separate_process(refusing, "--rounds", "1")
    assert failed.returncode != 0
    assert "refusing to start" in failed.stderr

    healthy = _fixture_config(
        tmp_path, monkeypatch, strategy=_QUIET_STRATEGY, name="healthy-subprocess.jsonc"
    )
    recovered = _in_a_separate_process(healthy, "--rounds", "1")
    assert recovered.returncode == 0, recovered.stderr


def test_a_connector_that_leaks_its_credential_while_building_is_not_printed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """조립 중 예외에 키를 넣은 커넥터를 이 패키지가 그대로 찍지 않는다.

    preflight는 무엇을 찾았는지 말하는 명령이라, 남의 실수가 여기서 stdout에
    닿는다. 커넥터를 안전하게 만들 수는 없지만, 그것을 인쇄하는 쪽이 되지
    않을 수는 있다. 범위는 조립 실패까지다 -- `initialize`나 이후 호출에서
    커넥터가 키를 노출하면 이 방어는 닿지 않는다.
    """

    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "leaky-api-key-value")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "leaky-secret-value")

    config = _fixture_config(tmp_path, monkeypatch, strategy=_QUIET_STRATEGY, name="leaky.jsonc")
    workspace = tmp_path / "workspace"
    (workspace / "leaky_venue.py").write_text(_LEAKY_VENUE, encoding="utf-8")
    document = json.loads(config.read_text(encoding="utf-8"))
    document["venue"] = {**document["venue"], "connector": "leaky_venue:make_connector"}
    config.write_text(json.dumps(document), encoding="utf-8")

    assert main(["live", "doctor", "--config", str(config)]) == 1

    captured = capsys.readouterr()
    assert "leaky-api-key-value" not in captured.out
    assert "leaky-api-key-value" not in captured.err
    assert "<redacted>" in captured.out


_LEAKY_VENUE = """
def make_connector(api_key, secret_key, **rest):
    raise RuntimeError(f"cannot reach the venue with key {api_key.reveal()}")
"""


def test_a_venue_that_will_not_close_does_not_hold_the_lock_or_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """정리는 역순이라, 네트워크 단계가 매달리면 그 뒤가 영영 실행되지 않는다.

    마지막에 풀리는 둘이 건너뛰면 안 되는 둘이다. 열린 채 남은 store는 프로세스를
    살려 두는 워커 스레드를 붙들고, 잡힌 채 남은 락은 다음 실행을 거부한다.
    거래소 세션 종료는 네트워크 I/O라 실패가 아니라 매달릴 수 있다.
    """

    import ohlryn.application.live.runner as runner_module

    monkeypatch.setattr(runner_module, "TEARDOWN_TIMEOUT", timedelta(seconds=0.05))
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    (workspace / "hanging_venue.py").write_text(_HANGING_VENUE, encoding="utf-8")
    monkeypatch.setenv("OHLRYN_TEST_EXAMPLE_WORKSPACE", str(_EXAMPLE / "workspace"))
    config = _fixture_config(tmp_path, monkeypatch, strategy=_QUIET_STRATEGY, name="hanging.jsonc")
    document = json.loads(config.read_text(encoding="utf-8"))
    (Path(document["workspace"]["path"]) / "hanging_venue.py").write_text(
        _HANGING_VENUE, encoding="utf-8"
    )
    document["venue"] = {**document["venue"], "connector": "hanging_venue:make_connector"}
    config.write_text(json.dumps(document), encoding="utf-8")

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0

    # The lock is free -- a second run takes the same directory.
    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0
    assert not (tmp_path / "runtime" / "live.lock.held").exists()


_HANGING_VENUE = '''
"""The example venue, whose session never finishes closing."""

import asyncio
import os
import sys

sys.path.insert(0, os.environ["OHLRYN_TEST_EXAMPLE_WORKSPACE"])
from demo_venue import DemoVenue


class HangingVenue(DemoVenue):
    async def close(self):
        await asyncio.Event().wait()


def make_connector(**credentials):
    return HangingVenue(**credentials)
'''


def test_a_notional_over_the_stated_limit_is_not_sent(tmp_path: Path, capsys) -> None:
    """설정이 말한 상한은 기록이 아니라 강제여야 한다.

    운영자가 `max_notional`을 적는 이유는 전략이 틀렸을 때 계좌가 감당할 수
    있는 크기를 넘지 않게 하려는 것이다. 읽고 출력만 하면 있지도 않은
    안전망을 읽게 된다.
    """

    config = _enabled_config(tmp_path, safety_limits={"max_notional": 0.5})

    status = main(["live", "run", "--config", str(config), "--rounds", "1"])

    assert status == 0
    out = capsys.readouterr().out
    assert "0 submitted" in out
    assert "1 over a stated limit" in out


def test_a_notional_under_the_stated_limit_is_sent(tmp_path: Path, capsys) -> None:
    # 상한이 막는 것은 넘는 주문뿐이다. 같은 실행이 넉넉한 상한에서는 그대로
    # 주문을 낸다.
    config = _enabled_config(tmp_path, safety_limits={"max_notional": 1_000_000})

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0

    out = capsys.readouterr().out
    assert "1 submitted" in out
    assert "0 over a stated limit" in out


async def test_an_open_position_cap_the_config_states_is_enforced(tmp_path: Path) -> None:
    """전략의 `max_open_trades`와 다른 숫자다.

    전략이 선언하는 것은 자기가 무엇인지이고, 설정이 말하는 것은 이 배포가
    무엇이 되어도 되는지다. 후자가 존재하는 이유는 전자가 틀렸을 때를 위해서라,
    같은 것으로 취급하면 상한이 상한을 두려던 대상에게 맡겨진다.
    """

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.handler import LiveContext, SubmitOrder
    from ohlryn.application.live.position_ledger import LivePositionLedger
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.application.live.trade_store import SqliteTradeStore
    from ohlryn.live import OrderIntent, OrderSide, SystemClock
    from ohlryn.models.trade import OrderType

    config = _enabled_config(tmp_path, safety_limits={"max_open_positions": 1})
    composition = compose_live_run(load_live_run_config(config))
    application = LiveApplication(composition, clock=SystemClock())

    store = SqliteTradeStore(tmp_path / "trades.db")
    ledger = LivePositionLedger(store)
    await ledger.apply_fill(
        pair="ETH/USDT:USDT",
        strategy_id="demo",
        side=OrderSide.BUY,
        quantity=1.0,
        price=100.0,
        at=datetime(2026, 3, 1, tzinfo=UTC),
        order_id="held",
        client_order_id="held",
    )
    context = LiveContext(
        now=datetime(2026, 3, 1, tzinfo=UTC),
        market=composition.venue,
        order_book=None,  # type: ignore[arg-type]
        orders_enabled=True,
        store=store,
        ledger=ledger,
    )
    opening = SubmitOrder(
        OrderIntent(
            client_order_id="second",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            amount=1.0,
            strategy_id="demo",
        )
    )

    breach = await application._breaches_limits(composition.strategies[0], opening, context)
    store.close()

    assert breach is not None
    assert "max_open_positions 1" in breach


async def test_getting_out_of_a_position_is_never_over_a_limit(tmp_path: Path) -> None:
    """상한이 막는 것은 노출을 늘리는 주문뿐이다.

    이미 상한을 넘은 상태에서 logical decrease를 거부하면, one-way 계좌의
    account net이 늘 수 있다는 이유로 전략 청산이 갇힌다.
    """

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.handler import LiveContext, SubmitOrder
    from ohlryn.application.live.position_ledger import LivePositionLedger
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.application.live.trade_store import SqliteTradeStore
    from ohlryn.live import OrderIntent, OrderSide, StrategyRisk, SystemClock
    from ohlryn.models.trade import OrderType

    config = _enabled_config(
        tmp_path, safety_limits={"max_open_positions": 1, "max_notional": 0.001}
    )
    composition = compose_live_run(load_live_run_config(config))
    application = LiveApplication(composition, clock=SystemClock())
    store = SqliteTradeStore(tmp_path / "trades.db")
    context = LiveContext(
        now=datetime(2026, 3, 1, tzinfo=UTC),
        market=composition.venue,
        order_book=None,  # type: ignore[arg-type]
        orders_enabled=True,
        store=store,
        ledger=LivePositionLedger(store),
    )
    leaving = SubmitOrder(
        OrderIntent(
            client_order_id="out",
            symbol="BTC/USDT:USDT",
            side=OrderSide.SELL,
            order_type=OrderType.MARKET,
            amount=1_000_000.0,
            logical_risk=StrategyRisk.DECREASE,
            reduce_only=False,
            strategy_id="demo",
        )
    )

    breach = await application._breaches_limits(composition.strategies[0], leaving, context)
    store.close()

    assert breach is None
    assert not leaving.intent.reduce_only


def test_an_order_enabled_run_puts_the_account_on_the_declared_margin(
    tmp_path: Path, capsys
) -> None:
    """선언한 레버리지가 계산에만 닿고 계좌에는 닿지 않으면 숫자가 갈린다.

    주문 크기는 선언된 레버리지로 계산된다. 계좌가 다른 값에 있으면 전략이
    올린다고 생각한 증거금과 실제가 다르고, 청산 여부를 정하는 것은 계좌 쪽
    숫자다.
    """

    config = _enabled_config(tmp_path)

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0

    assert "BTC/USDT:USDT set to cross margin at 1x" in capsys.readouterr().err


def test_a_read_only_run_does_not_touch_the_account(tmp_path: Path, capsys) -> None:
    # 읽기 전용 실행은 계좌를 바꿀 권한이 없고, 거래하지 않는 실행이 옳기 위해
    # 계좌가 바뀔 필요도 없다. 권한이 없는데 시도했다면 실행이 거기서 섰을 것이다.
    config = _enabled_config(tmp_path, orders=False)

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0

    assert "set to cross margin" not in capsys.readouterr().err


_RECORDING_NOTIFIER = '''
"""A notifier that writes what it was told to a file, and when."""

import json
import logging
import os


class Recording:
    def __init__(self, path):
        self._path = path
        self._sent = []
        self._started = False
        self._drained = False

    async def start(self):
        self._started = True
        self._write()

    async def notify(self, level, message):
        # Recorded with whether start() had run, which is the whole question:
        # a notifier opened after the things that fail cannot report them.
        self._sent.append({"level": level, "message": message, "after_start": self._started})
        self._write()

    async def drain(self, timeout):
        self._drained = True
        self._write()

    def _write(self):
        with open(self._path, "w", encoding="utf-8") as handle:
            json.dump({"sent": self._sent, "drained": self._drained}, handle)


def make_notifier(runtime_directory=None):
    return Recording(os.environ["OHLRYN_TEST_NOTIFIER"])
'''


def _notified(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "notifier.json").read_text(encoding="utf-8"))


def test_a_startup_failure_reaches_the_notifier_before_the_process_dies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """시작 단계가 실패할 때도 알림을 전송하고 큐를 비운다."""

    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    config = _fixture_config(tmp_path, monkeypatch, strategy=_QUIET_STRATEGY)
    (workspace / "rejecting_venue.py").write_text(_REJECTING_CLOCK_VENUE, encoding="utf-8")
    (workspace / "recording_notifier.py").write_text(_RECORDING_NOTIFIER, encoding="utf-8")
    monkeypatch.setenv("OHLRYN_TEST_NOTIFIER", str(tmp_path / "notifier.json"))
    document = json.loads(config.read_text(encoding="utf-8"))
    document["venue"] = {**document["venue"], "connector": "rejecting_venue:make_connector"}
    document["runtime"] = {
        **document["runtime"],
        "plugins": {"notifier": "recording_notifier:make_notifier"},
    }
    config.write_text(json.dumps(document), encoding="utf-8")

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 2

    recorded = _notified(tmp_path)
    (failure,) = [entry for entry in recorded["sent"] if entry["level"] == "error"]
    assert "-1021" in failure["message"]
    # 채널이 먼저 열려 있었고, 프로세스가 죽기 전에 비워졌다.
    assert failure["after_start"] is True
    assert recorded["drained"] is True


def test_a_run_that_starts_says_so_where_a_person_is_looking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 실패만 보내면 조용한 실행과 죽은 실행이 같게 읽힌다.
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    config = _fixture_config(tmp_path, monkeypatch, strategy=_QUIET_STRATEGY)
    (workspace / "recording_notifier.py").write_text(_RECORDING_NOTIFIER, encoding="utf-8")
    monkeypatch.setenv("OHLRYN_TEST_NOTIFIER", str(tmp_path / "notifier.json"))
    document = json.loads(config.read_text(encoding="utf-8"))
    document["runtime"] = {
        **document["runtime"],
        "plugins": {"notifier": "recording_notifier:make_notifier"},
    }
    config.write_text(json.dumps(document), encoding="utf-8")

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0

    recorded = _notified(tmp_path)
    assert any("live run started" in entry["message"] for entry in recorded["sent"])
    assert recorded["drained"] is True


def test_a_run_started_despite_a_failed_integrity_check_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 재시작은 계층이 기록과 달라도 뜬다. 그 사실이 로그 한 줄로 묻히면 안 된다.
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    config = _fixture_config(tmp_path, monkeypatch, strategy=_QUIET_STRATEGY)
    (workspace / "recording_notifier.py").write_text(_RECORDING_NOTIFIER, encoding="utf-8")
    monkeypatch.setenv("OHLRYN_TEST_NOTIFIER", str(tmp_path / "notifier.json"))
    monkeypatch.setenv(
        "OHLRYN_RUNTIME_INTEGRITY_WARNING", "immutable runtime layer differs: /x (changed a.py)"
    )
    document = json.loads(config.read_text(encoding="utf-8"))
    document["runtime"] = {
        **document["runtime"],
        "plugins": {"notifier": "recording_notifier:make_notifier"},
    }
    config.write_text(json.dumps(document), encoding="utf-8")

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0

    (warning,) = [e for e in _notified(tmp_path)["sent"] if e["level"] == "error"]
    assert "integrity" in warning["message"] and "changed a.py" in warning["message"]
    assert warning["after_start"] is True


def test_the_account_is_told_both_the_margin_and_the_leverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """둘 다 보내야 한다. 하나만 보내면 나머지는 계좌에 남아 있던 값이다."""

    calls = tmp_path / "account.json"
    monkeypatch.setenv("OHLRYN_TEST_ACCOUNT_CALLS", str(calls))
    config = _enabled_config(tmp_path, connector="recording_venue:make_connector")

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0

    assert json.loads(calls.read_text(encoding="utf-8")) == {
        "BTC/USDT:USDT": {"margin_mode": "cross", "leverage": 1}
    }


def test_a_dynamic_universe_binds_the_venue_listing_not_its_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dynamic strategy's ``instruments`` are the history it was tested on.

    the ranking example's names 677 perpetuals, 150 of them delisted since. Binding margin
    and leverage over that list asked Binance to set leverage on a symbol it no
    longer lists, and the run refused to start (-1121 Invalid symbol).
    """

    calls = tmp_path / "account.json"
    monkeypatch.setenv("OHLRYN_TEST_ACCOUNT_CALLS", str(calls))
    config = _enabled_config(
        tmp_path,
        connector="recording_venue:make_catalog_connector",
        strategy_changes={
            "instruments": ["BTC/USDT:USDT", "GONE/USDT:USDT"],
            "instrument_universe": {
                "source": "exchange",
                "quote": "USDT",
                "contract": "perpetual",
                "status": "trading",
                "refresh_interval_seconds": 3600,
            },
        },
    )

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0

    assert json.loads(calls.read_text(encoding="utf-8")) == {
        "BTC/USDT:USDT": {"margin_mode": "cross", "leverage": 1}
    }


async def test_shared_symbol_leverage_conflict_is_rejected_before_any_venue_write(
    tmp_path: Path,
) -> None:
    from dataclasses import replace

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import SystemClock

    class Handler:
        def __init__(self, strategy_id: str, leverage: float) -> None:
            self.strategy_id = strategy_id
            self.sizing_leverage = leverage
            self.instrument_ids = ("BTC/USDT:USDT",)

    config = _enabled_config(tmp_path)
    composition = compose_live_run(load_live_run_config(config))
    composition = replace(
        composition,
        strategies=(Handler("one", 1), Handler("two", 3)),  # type: ignore[arg-type]
    )
    writes: list[tuple[str, object]] = []

    async def margin(symbol: str, mode: object) -> None:
        writes.append((symbol, mode))

    async def leverage(symbol: str, value: int) -> None:
        writes.append((symbol, value))

    composition.venue.set_margin_mode = margin  # type: ignore[method-assign]
    composition.venue.set_leverage = leverage  # type: ignore[method-assign]

    with pytest.raises(ValueError, match="BTC/USDT:USDT.*1x.*3x"):
        await LiveApplication(composition, clock=SystemClock())._bind_margin(composition.venue)

    assert writes == []


async def test_runner_assures_account_margin_before_leverage_and_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from _bybit_fixtures import client_with, ok

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import SystemClock

    client, session = client_with(ok({"unifiedMarginStatus": 5, "marginMode": "REGULAR_MARGIN"}))
    composition = compose_live_run(load_live_run_config(_enabled_config(tmp_path)))
    venue = composition.venue
    monkeypatch.setattr(venue, "ensure_margin_mode", client.ensure_margin_mode, raising=False)

    async def unsupported(symbol, mode):
        pytest.fail("runner called the symbol setter instead of margin assurance")

    original_leverage = venue.set_leverage

    async def leverage(symbol, value):
        assert len(session.requests) == 1
        await original_leverage(symbol, value)

    monkeypatch.setattr(venue, "set_margin_mode", unsupported)
    monkeypatch.setattr(venue, "set_leverage", leverage)
    summary = await LiveApplication(composition, clock=SystemClock()).run(rounds=1)

    assert summary.tasks >= 1
    assert summary.submitted == 1
    assert len(session.requests) == 1


async def test_a_venue_without_margin_binds_neither_mode_nor_leverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """현금 계좌에는 바인딩할 마진 모드도 레버리지도 없다."""

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.config import parse_jsonc
    from ohlryn.live import SystemClock

    monkeypatch.setattr(demo_venue_class(monkeypatch), "MARGIN_SUPPORTED", False)
    config = _enabled_config(tmp_path)
    # A venue without margin is a cash account, and the document has to say so.
    document = parse_jsonc(config.read_text(encoding="utf-8"))
    document["account"]["margin"] = {"policy": "cash", "max_leverage": 1, "short_enabled": False}
    config.write_text(json.dumps(document), encoding="utf-8")
    composition = compose_live_run(load_live_run_config(config))
    venue = composition.venue

    async def refuse_margin(symbols, mode):
        pytest.fail("runner asked a venue with no margin to assure a margin mode")

    async def refuse_leverage(symbol, value):
        pytest.fail("runner set leverage on an account that cannot be leveraged")

    monkeypatch.setattr(venue, "ensure_margin_mode", refuse_margin)
    monkeypatch.setattr(venue, "set_leverage", refuse_leverage)
    funding = _record_cost_ledger_funding(monkeypatch)

    class Notifier:
        """Only what the run tells a notifier about the account it reports on."""

        def __init__(self) -> None:
            self.venue: list[tuple[str, bool]] = []
            self.bound_at_start: list[tuple[str, bool]] | None = None

        async def start(self) -> None:
            # Fills a previous run left pending are rendered as soon as it starts.
            self.bound_at_start = list(self.venue)

        async def notify(self, level: str, message: str) -> None:
            return None

        async def drain(self, timeout: float) -> None:
            return None

        async def close(self) -> None:
            return None

        def connect_events(self, repository, events):
            return events

        def observe_venue(self, currency, *, cash_account) -> None:
            self.venue.append((currency, cash_account))

    notifier = Notifier()
    monkeypatch.setattr(LiveApplication, "_notifier", lambda self, runtime: notifier)

    summary = await LiveApplication(composition, clock=SystemClock()).run(rounds=1)

    # 주문은 여전히 돈다 -- 건너뛴 것은 이 계좌에 없는 단계뿐이다.
    assert summary.tasks >= 1
    assert summary.submitted == 1
    # 펀딩도 이 계좌에 없는 비용이라, 거래소에 묻지 않고 빈 원장으로 확정한다.
    assert funding == [False]
    # 알림도 증거금·배율·펀딩이 없는 계좌로 쓴다 -- 지난 실행이 남긴 체결을
    # 처음 렌더하기 전부터.
    assert notifier.venue == [("USDT", True)]
    assert notifier.bound_at_start == [("USDT", True)]


@pytest.mark.parametrize(("margin", "policy"), [(False, "cross"), (True, "cash")])
def test_a_cash_account_is_both_the_venues_fact_and_the_documents_word(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, margin: bool, policy: str
) -> None:
    """콘솔은 문서의 정책을, 알림·비용 장부는 venue 선언을 읽으니 둘이 어긋나면 거부한다."""

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.errors import LiveConfigError
    from ohlryn.config import parse_jsonc

    monkeypatch.setattr(demo_venue_class(monkeypatch), "MARGIN_SUPPORTED", margin)
    config = _enabled_config(tmp_path)
    document = parse_jsonc(config.read_text(encoding="utf-8"))
    document["account"]["margin"] = {"policy": policy, "max_leverage": 1, "short_enabled": False}
    config.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(LiveConfigError, match="cash"):
        compose_live_run(load_live_run_config(config))


def _record_cost_ledger_funding(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Whether each cost ledger the run builds collects funding from the venue."""

    from ohlryn.application.live import runner as runner_module

    built: list[object] = []
    original = runner_module.LiveCostLedger

    def record(*args, **kwargs):
        built.append(kwargs.get("funding", True))
        return original(*args, **kwargs)

    monkeypatch.setattr(runner_module, "LiveCostLedger", record)
    return built


async def test_a_venue_with_margin_is_still_bound_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """생략이 어댑터의 조용한 no-op 이 아니라 선언에서 나온 것임을 가른다."""

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import SystemClock

    assert demo_venue_class(monkeypatch).MARGIN_SUPPORTED is True
    composition = compose_live_run(load_live_run_config(_enabled_config(tmp_path)))
    venue = composition.venue
    assured: list[object] = []

    async def record(symbols, mode):
        assured.append((tuple(symbols), mode))

    monkeypatch.setattr(venue, "ensure_margin_mode", record)
    funding = _record_cost_ledger_funding(monkeypatch)

    await LiveApplication(composition, clock=SystemClock()).run(rounds=1)

    assert len(assured) == 1
    assert funding == [True]


@pytest.mark.parametrize("failure", ["mismatch", "portfolio", "missing", "api", "transport"])
async def test_account_margin_failure_stops_runner_before_leverage_recovery_or_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from unittest.mock import AsyncMock

    from _bybit_fixtures import FakeResponse, client_with, ok

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.errors import LiveApplicationError
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import SystemClock

    response = {
        "mismatch": ok({"unifiedMarginStatus": 5, "marginMode": "ISOLATED_MARGIN"}),
        "portfolio": ok({"unifiedMarginStatus": 5, "marginMode": "PORTFOLIO_MARGIN"}),
        "missing": ok({"unifiedMarginStatus": 5}),
        "api": FakeResponse({"retCode": 10005, "retMsg": "Permission denied"}),
        "transport": ok({}),
    }[failure]
    client, session = client_with(response)
    if failure == "transport":

        def timeout(*args, **kwargs):
            raise TimeoutError("account lookup timed out")

        monkeypatch.setattr(session, "request", timeout)
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    composition = compose_live_run(load_live_run_config(_enabled_config(tmp_path)))
    venue = composition.venue
    monkeypatch.setattr(venue, "ensure_margin_mode", client.ensure_margin_mode)
    leverage = AsyncMock()
    orders = AsyncMock()
    recovery = AsyncMock()
    monkeypatch.setattr(venue, "set_leverage", leverage)
    monkeypatch.setattr(venue, "create_order", orders)
    application = LiveApplication(composition, clock=SystemClock())
    monkeypatch.setattr(application, "_recover", recovery)

    with pytest.raises(LiveApplicationError, match="margin and leverage"):
        await application.run(rounds=1)

    leverage.assert_not_awaited()
    orders.assert_not_awaited()
    recovery.assert_not_awaited()
    assert all(r["method"] == "GET" for r in session.requests)


async def test_read_only_runner_skips_margin_assurance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import SystemClock

    composition = compose_live_run(load_live_run_config(_enabled_config(tmp_path, orders=False)))
    assurance = AsyncMock(side_effect=AssertionError("read-only run queried margin"))
    monkeypatch.setattr(composition.venue, "ensure_margin_mode", assurance)
    await LiveApplication(composition, clock=SystemClock()).run(rounds=1)
    assurance.assert_not_awaited()


async def test_multiple_symbols_share_one_account_assurance_before_any_leverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from _bybit_fixtures import client_with, ok

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import SystemClock

    class Handler:
        strategy_id = "multi"
        instrument_ids = ("BTC/USDT:USDT", "ETH/USDT:USDT")
        sizing_leverage = 3

    composition = compose_live_run(load_live_run_config(_enabled_config(tmp_path)))
    composition = replace(composition, strategies=(Handler(),))
    client, session = client_with(
        ok({"unifiedMarginStatus": 5, "marginMode": "REGULAR_MARGIN"}), ok({}), ok({})
    )
    # Use the real Bybit connector for the entire binding batch.
    await LiveApplication(composition, clock=SystemClock())._bind_margin(client)
    assert [(r["method"], r["url"].split(".com")[-1]) for r in session.requests] == [
        ("GET", "/v5/account/info"),
        ("POST", "/v5/position/set-leverage"),
        ("POST", "/v5/position/set-leverage"),
    ]
    bodies = [json.loads(r["data"]) for r in session.requests[1:]]
    assert [body["symbol"] for body in bodies] == ["BTCUSDT", "ETHUSDT"]
    assert all(body["buyLeverage"] == body["sellLeverage"] == "3" for body in bodies)


async def test_shared_symbol_matching_leverage_is_bound_once(tmp_path: Path) -> None:
    from dataclasses import replace

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import SystemClock

    class Handler:
        def __init__(self, strategy_id: str) -> None:
            self.strategy_id = strategy_id
            self.sizing_leverage = 3.0
            self.instrument_ids = ("BTC/USDT:USDT",)

    config = _enabled_config(tmp_path)
    composition = compose_live_run(load_live_run_config(config))
    composition = replace(
        composition,
        strategies=(Handler("one"), Handler("two")),  # type: ignore[arg-type]
    )
    writes: list[tuple[str, object]] = []

    async def margin(symbol: str, mode: object) -> None:
        writes.append((f"margin:{symbol}", mode))

    async def leverage(symbol: str, value: int) -> None:
        writes.append((f"leverage:{symbol}", value))

    composition.venue.set_margin_mode = margin  # type: ignore[method-assign]
    composition.venue.set_leverage = leverage  # type: ignore[method-assign]

    await LiveApplication(composition, clock=SystemClock())._bind_margin(composition.venue)

    assert [name for name, _value in writes] == [
        "margin:BTC/USDT:USDT",
        "leverage:BTC/USDT:USDT",
    ]


async def test_a_limit_that_cannot_be_evaluated_is_not_a_limit_that_passed(
    tmp_path: Path,
) -> None:
    """가격을 못 읽어 평가할 수 없는 상한은 통과한 상한이 아니다.

    통과시키면 상한이 가장 필요한 순간 — 거래소가 답하지 않는 순간 — 에 정확히
    사라진다. 그 주문은 거래소가 답하는 틱을 기다린다.
    """

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.handler import LiveContext, SubmitOrder
    from ohlryn.application.live.position_ledger import LivePositionLedger
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.application.live.trade_store import SqliteTradeStore
    from ohlryn.live import OrderIntent, OrderSide, SystemClock
    from ohlryn.models.trade import OrderType

    class _MuteVenue:
        """A venue whose price endpoint does not answer."""

        def __init__(self, delegate) -> None:
            self._delegate = delegate
            self.name = delegate.name

        def clean_symbol(self, symbol: str) -> str:
            return self._delegate.clean_symbol(symbol)

        async def get_current_price(self, symbol: str) -> float:
            raise TimeoutError("the price endpoint did not answer")

    config = _enabled_config(tmp_path, safety_limits={"max_notional": 1_000_000})
    composition = compose_live_run(load_live_run_config(config))
    application = LiveApplication(composition, clock=SystemClock())
    store = SqliteTradeStore(tmp_path / "trades.db")
    context = LiveContext(
        now=datetime(2026, 3, 1, tzinfo=UTC),
        market=_MuteVenue(composition.venue),  # type: ignore[arg-type]
        order_book=None,  # type: ignore[arg-type]
        orders_enabled=True,
        store=store,
        ledger=LivePositionLedger(store),
    )
    # No price of its own, so the limit has to go and ask for one.
    opening = SubmitOrder(
        OrderIntent(
            client_order_id="blind",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            amount=1.0,
            strategy_id="demo",
        )
    )

    breach = await application._breaches_limits(composition.strategies[0], opening, context)
    store.close()

    assert breach is not None
    assert "could not read a price" in breach


async def test_a_latch_write_that_cannot_reach_the_ledger_stops_the_run_and_says_so(
    tmp_path: Path, caplog
) -> None:
    """래치를 못 쓰면 런이 멈춘다. 계속 도는 쪽이 fail-open 이다.

    잃는 것은 incident 다 -- 아무것도 durable 하게 기록되지 않았으므로 다음 기동은
    armed 로 올라온다. 그 사실이 보이지 않은 채 지나가면 안 된다.
    """

    import logging
    import sqlite3

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.errors import SafetyControlError
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import SystemClock

    config = _enabled_config(tmp_path, orders=False)
    application = LiveApplication(
        compose_live_run(load_live_run_config(config)), clock=SystemClock()
    )

    class Refusing:
        def __init__(self, error: Exception) -> None:
            self._error = error

        async def halt(self, **_arguments: object):
            raise self._error

    # A fault the repository named is already handled: it is logged and the run
    # keeps going, because the latch is closed either way.
    await application._trip_safety(  # type: ignore[arg-type]
        Refusing(SafetyControlError("ledger refused")),
        trigger="account-observation-failures",
        reason="account observation failed",
    )

    with caplog.at_level(logging.CRITICAL):
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            await application._trip_safety(  # type: ignore[arg-type]
                Refusing(sqlite3.OperationalError("database is locked")),
                trigger="order-command-refusals",
                reason="order commands were refused consecutively",
            )

    assert "NOT recorded" in caplog.text
    assert "will come up armed" in caplog.text


_NAMING_VENUE_STANDALONE = '''
"""The demo venue, plus the one thing that makes it lockable: an account."""

from demo_venue import DemoVenue


class NamingVenue(DemoVenue):
    @property
    def account_fingerprint(self):
        return "c" * 64


def make_connector(**credentials):
    return NamingVenue(**credentials)
'''


def test_an_order_enabled_run_will_not_start_while_something_else_holds_the_account(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The runtime-directory lock cannot see this, which is the whole reason.

    The holder here stands in for anything that reaches the same account from
    its own configuration -- a second live document with its own runtime
    directory, or an allocation submission. Neither names a path the other
    could match, so the account is what they collide on.

    The refusal has to read like the directory one: a sentence and an exit code,
    not a traceback. An operator who started the second process by mistake is
    the audience.
    """

    from ohlryn.application.accounts import AccountLock

    config = _enabled_config(tmp_path, connector="naming_venue:make_connector")

    # Held from somewhere this run's document says nothing about.
    with AccountLock("c" * 64):
        assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 2
        assert "already acting on this account" in capsys.readouterr().err

    # And once it is released the same run starts, so the refusal was the lock
    # and not the fixture being broken.
    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0


def test_a_start_that_fails_after_taking_the_account_lock_releases_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A lock held by a process that died is a live account nobody can drive.

    The `AsyncExitStack` makes this correct by construction, which is exactly
    what was said about two earlier guards in this series that each broke a real
    path anyway. So it is pinned rather than argued.
    """

    from ohlryn.application.accounts import AccountLock

    failing = _enabled_config(
        tmp_path,
        connector="naming_venue:make_connector",
        strategy_source=_REFUSING_START,
    )
    with pytest.raises(RuntimeError, match="refusing to start"):
        main(["live", "run", "--config", str(failing), "--rounds", "1"])

    # Nothing is holding it, so this succeeds rather than raising.
    with AccountLock("c" * 64):
        pass

    healthy = _enabled_config(tmp_path, connector="naming_venue:make_connector")
    assert main(["live", "run", "--config", str(healthy), "--rounds", "1"]) == 0
    capsys.readouterr()


def test_a_subprocess_run_honours_the_redirected_account_lock_root(
    tmp_path: Path,
) -> None:
    """The conftest's redirect has to survive a real process boundary.

    A monkeypatched module constant does not cross `subprocess`. If the root
    were only patchable that way, a suite that starts the CLI against an
    account-naming venue would create and hold a lock under the operator's real
    `~/.ohlryn/accounts` -- and could refuse a live run on this machine.
    """

    import os

    from ohlryn.application.accounts import ACCOUNT_LOCK_ROOT_ENV

    redirected = Path(os.environ[ACCOUNT_LOCK_ROOT_ENV])
    config = _enabled_config(tmp_path, connector="naming_venue:make_connector")

    finished = _in_a_separate_process(config, "--rounds", "1")

    assert finished.returncode == 0, finished.stderr
    assert (redirected / ("c" * 64) / "account.lock").exists(), (
        "the subprocess locked somewhere this test cannot see"
    )
    # This fingerprint specifically, not the whole directory: an operator who has
    # actually run Ohlryn owns `~/.ohlryn/accounts/<their account>`, and a test
    # that fails on its existence would be a guard blocking a real path.
    assert not (Path.home() / ".ohlryn" / "accounts" / ("c" * 64)).exists(), (
        "the subprocess locked under the operator's real home"
    )


def test_a_run_that_cannot_place_an_order_is_not_refused_by_the_account_lock(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A monitoring run beside a live driver stays startable.

    The lock exists because two processes could place orders on one account. A
    run with orders disabled is outside that set -- every write on it raises --
    so locking it would refuse the observer, the read-only smoke test against a
    production config, and the monitor, while buying nothing.
    """

    from ohlryn.application.accounts import AccountLock

    config = _enabled_config(tmp_path, connector="naming_venue:make_connector", orders=False)

    with AccountLock("c" * 64):
        assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0
    assert "already acting on this account" not in capsys.readouterr().err


_CONSTRAINED_VENUE = '''
"""A venue carrying a cash account's constraints."""

import os
import sys

sys.path.insert(0, os.environ["OHLRYN_TEST_EXAMPLE_WORKSPACE"])
from demo_venue import DemoVenue


class ConstrainedVenue(DemoVenue):
    SHORT_SELLING_SUPPORTED = False
    CLIENT_ORDER_ID_SUPPORTED = False


def make_connector(**credentials):
    return ConstrainedVenue(**credentials)
'''


def test_a_read_only_run_gives_its_coordinator_the_connectors_declarations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`build_venue` wraps on a read-only run, and the wrapper declares nothing.

    `ReadOnlyExchange` subclasses `IExchange`, so asking it answers the
    permissive default for all six: a venue that cannot short reads as one that
    can, inside the coordinator of every run with orders disabled. Nothing is
    lost while that run cannot write -- but an answer that depends on how the
    venue was wrapped is the defect reading declarations once exists to remove.
    """

    from ohlryn.live.execution import LiveExecutionCoordinator

    seen: list[tuple[bool, bool]] = []
    original = LiveExecutionCoordinator.__init__

    def recording(self, *arguments, **keywords):
        original(self, *arguments, **keywords)
        seen.append((self._venue_can_short, self._sends_client_order_id))

    monkeypatch.setattr(LiveExecutionCoordinator, "__init__", recording)

    config = _fixture_config(
        tmp_path,
        monkeypatch,
        strategy=_QUIET_STRATEGY,
        name="constrained.jsonc",
        venue={"connector": "constrained_venue:make_connector"},
    )
    (tmp_path / "workspace" / "constrained_venue.py").write_text(
        _CONSTRAINED_VENUE, encoding="utf-8"
    )

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0

    assert seen, "the run built no coordinator"
    assert seen[0] == (False, False), (
        "the coordinator was told the wrapper's permissive defaults, not the connector's"
    )


@pytest.mark.parametrize("exchange", ["binance", "bybit"])
async def test_flat_run_subscribes_its_trading_instruments(tmp_path, monkeypatch, exchange):
    from unittest.mock import AsyncMock

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import BinanceFuturesClient, BybitFuturesClient, Secret, SystemClock

    config = load_live_run_config(_EXAMPLE / "bot.jsonc", runtime_directory=tmp_path / "runtime")
    composition = compose_live_run(config)
    client_type = BinanceFuturesClient if exchange == "binance" else BybitFuturesClient
    client = client_type(api_key=Secret("k"), secret_key=Secret("s"))
    binding = client.market_stream(["BTC/USDT:USDT"])
    manager = binding.manager
    monkeypatch.setattr(manager, "start", AsyncMock())
    monkeypatch.setattr(manager, "stop", AsyncMock())
    monkeypatch.setattr(manager.connection_manager, "send_message", AsyncMock())
    monkeypatch.setattr("ohlryn.application.live.runner.market_stream_binding", lambda *_: binding)
    application = LiveApplication(composition, clock=SystemClock())
    await application.run(rounds=1)
    status = await manager.get_subscription_status()
    expected = list(binding.mark_price_streams.values())
    assert status["pending"] == expected
    manager.start.assert_awaited_once()
    # Pending is not displayed as active until the venue acknowledges it.
    snapshot = await application.operator_document()
    assert snapshot["streams"]["market"]["expected"] == expected
    assert snapshot["streams"]["market"]["missing_expected"] == expected


@pytest.mark.parametrize("exchange", ["binance", "bybit"])
async def test_selection_changes_keep_held_prices_and_reconnect_only_current_demand(
    tmp_path,
    monkeypatch,
    exchange,
):
    from dataclasses import replace
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.application.live.streams import MarkPriceCache, StreamedPrices
    from ohlryn.live import BinanceFuturesClient, BybitFuturesClient, Secret, SystemClock

    pairs = ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"]
    handler = SimpleNamespace(price_instrument_ids=(pairs[0],), instrument_ids=tuple(pairs))
    held = []
    context = SimpleNamespace(ledger=SimpleNamespace(positions=lambda: held))
    config = load_live_run_config(_EXAMPLE / "bot.jsonc", runtime_directory=tmp_path / "runtime")
    app = LiveApplication(
        replace(compose_live_run(config), strategies=(handler,)), clock=SystemClock()
    )
    client_type = BinanceFuturesClient if exchange == "binance" else BybitFuturesClient
    client = client_type(api_key=Secret("k"), secret_key=Secret("s"))
    binding = client.market_stream(pairs)
    manager = binding.manager
    monkeypatch.setattr(manager, "start", AsyncMock())
    monkeypatch.setattr(manager.connection_manager, "send_message", AsyncMock())
    app._streamed_prices = StreamedPrices(binding, MarkPriceCache())

    async def confirm():
        for request_id in list(manager.subscription_manager.pending_subscriptions):
            await manager.subscription_manager.confirm_subscription(request_id)

    await app._sync_held_prices(context)
    await confirm()
    held.append(SimpleNamespace(pair=pairs[0]))
    handler.price_instrument_ids = (pairs[1],)
    await app._sync_held_prices(context)
    await confirm()
    expected = {binding.mark_price_streams[p] for p in pairs[:2]}
    assert set((await manager.get_subscription_status())["active"]) == expected
    await manager._restore_subscriptions()
    await confirm()
    assert set((await manager.get_subscription_status())["active"]) == expected
    held.clear()
    await app._sync_held_prices(context)
    await confirm()
    assert (await manager.get_subscription_status())["active"] == [
        binding.mark_price_streams[pairs[1]]
    ]
    assert app._streamed_prices.expected_streams == (binding.mark_price_streams[pairs[1]],)


async def test_a_healthy_order_stream_leaves_the_order_book_to_the_safety_net(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Positions every audit, the whole order book only on the safety net.

    Positions are what the funding evidence is written from, so they keep the
    audit's minute. The order book is the heavy read, and while the stream is
    healthy an order that moves reaches the run through it -- except one this
    run did not place, which is why the stream can ask for the book early.
    """

    import time
    from dataclasses import replace
    from types import SimpleNamespace

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import SystemClock

    read_orders: list[bool] = []

    async def audited(*args, orders: bool = True, **kwargs) -> None:
        read_orders.append(orders)

    composition = replace(
        compose_live_run(load_live_run_config(_enabled_config(tmp_path, audit_interval=60))),
        strategies=(),
    )
    application = LiveApplication(composition, clock=SystemClock())
    monkeypatch.setattr(application, "_observe_account", audited)
    manager = SimpleNamespace(connection_epoch=1, connected=True)
    application._order_binding = SimpleNamespace(manager=manager)
    application._account_audited_stream_epoch = 1
    context = SimpleNamespace(ledger=object())

    async def audit_after(seconds: float) -> None:
        application._account_audited_at = time.monotonic() - seconds
        await _audit(application, object(), object(), context)  # type: ignore[arg-type]

    # The first audit covers the socket that just opened: the whole book.
    await _audit(application, object(), object(), context)  # type: ignore[arg-type]
    assert read_orders == [True]
    assert application._order_stream_healthy()

    await audit_after(61)
    assert read_orders == [True, False]

    application._orders_audited_at = time.monotonic() - 301
    await audit_after(61)
    assert read_orders == [True, False, True]

    # An order this run did not place moved: the book now, not in a minute.
    application._request_order_audit()
    await audit_after(11)
    assert read_orders == [True, False, True, True]

    manager.connected = False
    assert not application._order_stream_healthy()
    await audit_after(61)
    await audit_after(61)
    assert read_orders[-2:] == [True, True]


async def test_the_tick_polls_resting_orders_on_the_stream_s_cadence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace
    from types import SimpleNamespace

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import SystemClock

    cadences: list[timedelta | None] = []

    class Coordinator:
        def poll_resting_every(self, interval) -> None:
            cadences.append(interval)

        async def tick(self, now: datetime, **_keywords):
            return ()

    async def no_op(*args, **kwargs) -> None:
        return None

    composition = replace(
        compose_live_run(load_live_run_config(_enabled_config(tmp_path))), strategies=()
    )
    application = LiveApplication(composition, clock=SystemClock())
    monkeypatch.setattr(application, "_converge_safety", no_op)
    manager = SimpleNamespace(connection_epoch=1, connected=True)
    application._order_binding = SimpleNamespace(manager=manager)
    application._account_audited_stream_epoch = 1
    context = SimpleNamespace(
        market=object(), order_book=object(), orders_enabled=True, store=object(), ledger=object()
    )

    async def tick() -> None:
        await _tick(
            application,  # type: ignore[arg-type]
            Coordinator(),
            object(),
            context,
            datetime.now(UTC),
        )

    await tick()
    manager.connected = False
    await tick()
    manager.connected = True
    application._account_audited_stream_epoch = 0  # reconnected, not yet reconciled
    await tick()

    assert cadences == [timedelta(minutes=5), None, None]

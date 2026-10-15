"""One strategy file, run twice: as research, and as a live process.

The check the whole slice exists for. Everything between the two runs differs --
the config surface, the data source, what a position is, what an order is -- and
the decisions have to come out the same anyway, because the strategy is the same
strategy.

This drives the real command. The config is read by the real loader, the run is
put together by the real composition, the order gate is the real gate and the
orders are routed through the real coordinator. What is a fixture is the venue,
which lives in this process and reaches no network.
"""

from __future__ import annotations

import json
import re
from datetime import timedelta
from itertools import pairwise
from pathlib import Path

import pytest
from _bot_configs import resolved_manifest_spec, with_strategy, write_bot
from _live_driver_fixtures import EPOCH, PAIR, TIMEFRAME, CrossoverStrategy
from _safety_state import safety_state, write_running_safety
from test_live_strategy_driver import backtest_decisions_sync

from ohlryn.application.live.driver import decision_id
from ohlryn.cli import main
from ohlryn.live import OrderSide

_DIGEST = "f" * 64
_STRATEGY = "Crossover"
_CONNECTOR = "_live_driver_fixtures:make_replay_connector"
#: One tick publishes one candle, so the series is walked in as many ticks as
#: it has candles.
_TICKS = 18
_SUPPRESSED = re.compile(r"client id ([^)\s]+)")


@pytest.fixture(autouse=True)
def _credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "e2e-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "e2e-secret")


#: The strategy source this end-to-end run drives, written into a workspace
#: because that is where a class is found by name -- the same mechanism a
#: backtest uses, so the two modes cannot resolve to different classes.
_CROSSOVER_SOURCE = """
import pandas as pd

from ohlryn.strategy import IStrategy


class Crossover(IStrategy):
    fast = 2
    slow = 4
    can_short = False
    custom_leverage = 1
    stake = 100.0

    async def calculate_indicators(self, pair, dataframe):
        frame = dataframe.copy()
        frame["fast_ma"] = frame["close"].rolling(self.fast).mean()
        frame["slow_ma"] = frame["close"].rolling(self.slow).mean()
        return frame

    async def calculate_entry_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["enter_long"] = (frame["fast_ma"] > frame["slow_ma"]).astype(int)
        return frame

    async def calculate_exit_trend(self, pair, dataframe):
        frame = dataframe.copy()
        frame["exit_long"] = (frame["fast_ma"] < frame["slow_ma"]).astype(int)
        return frame

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return self.stake
"""


def _write(path: Path, document: dict) -> Path:
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _write_running_safety(runtime: Path) -> None:
    write_running_safety(runtime)


def _workspace(tmp_path: Path) -> Path:
    """Where the class this run drives is found, plus the replay connector."""

    workspace = tmp_path / "workspace"
    (workspace / "strategies").mkdir(parents=True, exist_ok=True)
    (workspace / "strategies" / "crossover.py").write_text(_CROSSOVER_SOURCE, encoding="utf-8")
    # Resolved when it is called, not when this module is imported. A module is
    # cached process-wide, so binding the function by value here would make a
    # test that swaps it out after the first import swap nothing at all.
    (workspace / "replay.py").write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(Path(__file__).parent)!r})\n"
        "import _live_driver_fixtures\n"
        "\n"
        "\n"
        "def make_replay_connector(**credentials):\n"
        "    return _live_driver_fixtures.make_replay_connector(**credentials)\n",
        encoding="utf-8",
    )
    return workspace


def _run_config(tmp_path: Path, *, orders: bool, **strategy: object) -> Path:
    """One bot document for this run, verified where the run asks for orders."""

    from ohlryn import __version__
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.fingerprints import resolve_fingerprints

    workspace = _workspace(tmp_path)
    strategy_document: dict[str, object] = {
        "id": "crossover",
        "class_name": "Crossover",
        "instruments": [PAIR],
        "timeframe": TIMEFRAME,
        "informative_timeframes": [],
        "required_history_bars": 64,
        "strategy_params": {"fast": 2, "slow": 4},
    }
    strategy_document.update(strategy)
    document = with_strategy(**strategy_document)
    document["workspace"] = {"source": "external", "path": str(workspace)}
    document["venue"] = {**document["venue"], "connector": "replay:make_replay_connector"}
    document["runtime"] = {
        "directory": str(tmp_path / "runtime"),
        # Audited every tick, stated rather than assumed: these runs are about
        # what the audit *finds*, and a default cadence measured in minutes
        # would let a bounded tick run finish before the second one.
        "account_audit_interval_seconds": 0.001,
        "orders": "enabled" if orders else "disabled",
    }
    if orders:
        run = tmp_path / "runs" / "verified"
        document["strategies"][0]["live"]["verified_run"] = str(run)
        config = write_bot(tmp_path, document)
        resolved = load_live_run_config(config)
        attested = resolve_fingerprints(resolved.strategies[0], resolved.workspace)
        run.mkdir(parents=True, exist_ok=True)
        _write(
            run / "manifest.json",
            {
                "schema_version": 1,
                "run_id": "verified",
                "engine_version": __version__,
                "strategy_fingerprints": {"crossover": attested.source_only},
                "spec": resolved_manifest_spec(document),
            },
        )
        _write_running_safety(tmp_path / "runtime")
        return config
    return write_bot(tmp_path, document)


def _decisions(client_order_ids: list[str]) -> tuple[tuple[str, str], ...]:
    """Turn the client order ids a run produced back into decisions.

    Reading the ids rather than a separate log is deliberate: the id is the
    contract that makes a restart safe, so a check that reads it is a check
    that the contract held.
    """

    known = {
        decision_id("crossover", PAIR, code, EPOCH + timedelta(hours=index)): (
            kind,
            (EPOCH + timedelta(hours=index)).isoformat(),
        )
        for index in range(_TICKS)
        for code, kind in (("el", "enter_long"), ("es", "enter_short"), ("x", "exit"))
    }
    decisions = []
    for client_order_id in client_order_ids:
        try:
            decisions.append(known[client_order_id])
        except KeyError as exc:
            message = f"unknown deterministic client order id: {client_order_id}"
            raise AssertionError(message) from exc
    return tuple(decisions)


def _submitted(tmp_path: Path) -> list[str]:
    """The orders a run registered, from the checkpoint that would recover them."""

    checkpoint = json.loads((tmp_path / "runtime" / "checkpoint.json").read_text(encoding="utf-8"))
    return [order["client_order_id"] for order in checkpoint["orders"]]


def test_the_live_run_decides_what_the_backtest_of_the_same_class_decided(
    tmp_path: Path, capsys
) -> None:
    """The claim, through the command a deployment actually runs.

    Orders are opened here because a decision sequence needs positions to move:
    an account that never fills has nothing to exit, so a run that could not
    trade could only ever show the entries. The venue is offline and in this
    process; what is being proved is the path, not an account.
    """

    config = _run_config(tmp_path, orders=True)

    status = main(["live", "run", "--config", str(config), "--rounds", str(_TICKS)])

    assert status == 0
    captured = capsys.readouterr()
    assert "orders: enabled" in captured.out
    assert _decisions(_submitted(tmp_path)) == backtest_decisions_sync()


def test_a_no_order_run_wants_the_entry_the_backtest_took_and_sends_nothing(
    tmp_path: Path, capsys
) -> None:
    """The default run reaches the same first decision and cannot act on it.

    A read-only account never fills, so it never holds the position an exit
    would close -- what such a run can prove is that the entry it wanted is the
    entry the backtest took, and that nothing left the process.
    """

    config = _run_config(tmp_path, orders=False)

    assert main(["live", "run", "--config", str(config), "--rounds", str(_TICKS)]) == 0

    captured = capsys.readouterr()
    assert "orders: disabled" in captured.out
    entry = next(decision for decision in backtest_decisions_sync() if decision[0] == "enter_long")
    assert _decisions(_SUPPRESSED.findall(captured.out + captured.err))[0] == entry
    assert "0 submitted" in captured.out
    assert not (tmp_path / "runtime" / "checkpoint.json").exists()


def test_the_doctor_answers_for_the_whole_run_without_opening_anything(
    tmp_path: Path, capsys
) -> None:
    """Everything the run would refuse is reachable before it starts."""

    config = _run_config(tmp_path, orders=False)

    assert main(["live", "doctor", "--config", str(config)]) == 0

    out = capsys.readouterr().out
    assert f"strategy 'crossover' -> {_STRATEGY}" in out
    assert f"candles {TIMEFRAME}, 64 bars of history, closed-candle-only" in out
    assert "orders: disabled" in out


def test_the_doctor_reports_each_timeframe_history_budget(tmp_path: Path, capsys) -> None:
    """The offline report says the same per-series requirements runtime will load."""

    config = _run_config(
        tmp_path,
        orders=False,
        data_requirements={
            "primary_timeframe": TIMEFRAME,
            "informative_timeframes": ["4h"],
            "required_history_bars": {TIMEFRAME: 64, "4h": 16},
            "event_timing": "closed-candle-only",
        },
    )

    assert main(["live", "doctor", "--config", str(config)]) == 0

    assert (
        "candles 1h, informative 4h, history 1h=64 bars, 4h=16 bars, closed-candle-only"
    ) in capsys.readouterr().out


def test_the_doctor_reports_the_default_where_nothing_is_declared(tmp_path: Path, capsys) -> None:
    """An absent setting loads the default, and the report says so."""

    config = _run_config(tmp_path, orders=False, informative_timeframes=["4h"])
    document = json.loads(config.read_text(encoding="utf-8"))
    del document["strategies"][0]["required_history_bars"]
    config.write_text(json.dumps(document), encoding="utf-8")

    assert main(["live", "doctor", "--config", str(config)]) == 0

    assert (
        "candles 1h, informative 4h, 1000 bars of history, closed-candle-only"
    ) in capsys.readouterr().out


def test_the_doctor_reports_a_stated_zero_as_zero(tmp_path: Path, capsys) -> None:
    """0 is a statement -- no history before the start -- not a request for the default."""

    config = _run_config(
        tmp_path,
        orders=False,
        data_requirements={
            "primary_timeframe": TIMEFRAME,
            "informative_timeframes": ["4h"],
            "required_history_bars": {TIMEFRAME: 64, "4h": 0},
            "event_timing": "closed-candle-only",
        },
    )

    assert main(["live", "doctor", "--config", str(config)]) == 0

    assert (
        "candles 1h, informative 4h, history 1h=64 bars, 4h=0 bars, closed-candle-only"
    ) in capsys.readouterr().out


def test_the_backtest_and_the_live_run_read_the_same_declaration(tmp_path: Path) -> None:
    """Neither mode restates the other's half of one strategy's meaning."""

    from ohlryn.application.live import load_live_run_config

    config = load_live_run_config(_run_config(tmp_path, orders=False))
    (shared,) = config.strategies

    assert shared.strategy_id == "crossover"
    assert shared.class_name == _STRATEGY
    assert shared.requirements.primary_timeframe == TIMEFRAME
    # One document, so there is no second place the strategy could have been
    # stated differently. That is what this whole shape is for.
    document = json.loads((tmp_path / "bot.jsonc").read_text(encoding="utf-8"))
    assert document["strategies"][0]["class_name"] == "Crossover"


def test_a_run_keeps_what_a_strategy_remembers_in_its_runtime_directory(
    tmp_path: Path,
) -> None:
    """A driven strategy's repository is the run's own durable store.

    A backtest hands a strategy an in-memory one because a backtest ends. A
    live run does not, so what a strategy stores has to be there when it comes
    back -- and it has to be the same `Repository` call either way, or the
    strategy would have to know which mode it is in.
    """

    import sqlite3

    config = _run_config(tmp_path, orders=False)

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0

    database = tmp_path / "runtime" / "trades.db"
    assert database.exists()
    connection = sqlite3.connect(database)
    try:
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    finally:
        connection.close()

    assert {"trades", "strategy_state", "managed_fill_projections"} <= tables


def test_the_store_a_strategy_is_handed_is_the_one_the_run_opened(tmp_path: Path) -> None:
    """Not a copy, and not the in-memory placeholder it was built with."""

    from ohlryn.application.live.trade_store import SqliteTradeStore

    seen: list[object] = []

    class Recording(CrossoverStrategy):
        async def bot_start(self) -> None:
            seen.append(self.repository)

    config = _run_config(tmp_path, orders=False)
    _drive_once(config, Recording)

    assert len(seen) == 1
    assert isinstance(seen[0], SqliteTradeStore)


def _drive_once(config: Path, strategy_type: type) -> None:
    """One tick of a run whose strategy is built here rather than imported."""

    import asyncio
    import dataclasses

    from ohlryn.application.live import (
        LiveStrategyDriver,
        StrategyDataRequirements,
        compose_live_run,
        load_live_run_config,
    )
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import SystemClock

    composition = compose_live_run(load_live_run_config(config))
    driver = LiveStrategyDriver(
        strategy_id="crossover",
        strategy_type=strategy_type,
        params={},
        instrument_ids=(PAIR,),
        requirements=StrategyDataRequirements(primary_timeframe=TIMEFRAME, required_history_bars=8),
        capital_weight=1000.0,
    )
    application = LiveApplication(
        dataclasses.replace(composition, strategies=(driver,)), clock=SystemClock()
    )
    asyncio.run(application.run(rounds=1))


def test_a_venue_position_no_strategy_accounts_for_is_reported_at_startup(
    tmp_path: Path, caplog
) -> None:
    """Neither side is adopted, and the operator is told before anything acts.

    A run whose venue holds something its strategies' ledger does not is a run
    where one of the two is wrong. Silently adopting the venue would attribute
    someone else's position to whichever strategy touched it next.
    """

    import _live_driver_fixtures

    original = _live_driver_fixtures.make_replay_connector

    def with_a_position(**credentials: object):
        venue = original(**credentials)
        venue._apply_fill(PAIR, OrderSide.BUY, 3.0, 100.0)
        return venue

    _live_driver_fixtures.make_replay_connector = with_a_position
    try:
        config = _run_config(tmp_path, orders=False)
        with caplog.at_level("WARNING", logger="ohlryn.live"):
            assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0
    finally:
        _live_driver_fixtures.make_replay_connector = original

    assert any("the venue reports 3" in record.getMessage() for record in caplog.records), [
        record.getMessage() for record in caplog.records
    ]


def test_a_shared_account_blocks_new_exposure_on_an_unowned_symbol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Unowned orders and position quantity block new exposure on their symbol."""

    import sqlite3
    from dataclasses import replace

    import _live_driver_fixtures

    from ohlryn.live import (
        ExchangeOrder,
        ExchangePositionSide,
        OrderStatus,
        TimeInForce,
    )
    from ohlryn.models.trade import OrderType

    other_pair = "MANUAL/USDT:USDT"
    venues = []

    class SharedAccountVenue(_live_driver_fixtures.ReplayVenue):
        def __init__(self) -> None:
            super().__init__(_live_driver_fixtures.candles(), reveals=True)
            self._account_snapshots = 0
            self._position_snapshots = 0
            self.cancelled_client_ids: list[str | None] = []
            self._apply_fill(other_pair, OrderSide.BUY, 2.0, 50.0)
            self._apply_fill(PAIR, OrderSide.BUY, 0.125, 100.0)
            self.orders["manual-startup"] = self._manual_order(
                "manual-startup", OrderType.STOP_MARKET
            )

        async def get_positions(self, *, retry_rate_limit=True):
            self._position_snapshots += 1
            return await super().get_positions()

        def _manual_order(self, client_order_id: str, order_type: OrderType) -> ExchangeOrder:
            return ExchangeOrder(
                order_id=client_order_id,
                client_order_id=client_order_id,
                symbol=PAIR,
                status=OrderStatus.PENDING,
                type=order_type,
                side=OrderSide.BUY,
                position_side=ExchangePositionSide.BOTH,
                price=100.0,
                avg_price=0.0,
                orig_qty=0.25,
                exec_qty=0.0,
                exec_quote=0.0,
                time_in_force=TimeInForce.GTC,
                updated_at=self.now,
            )

        async def get_open_orders(
            self, symbol: str | None = None, *, retry_rate_limit: bool = True
        ) -> list[ExchangeOrder]:
            self._account_snapshots += 1
            if self._account_snapshots == 2:
                self.orders["manual-startup"] = replace(
                    self.orders["manual-startup"], status=OrderStatus.CANCELED
                )
                manual_fill = self._manual_order("manual-fill", OrderType.LIMIT)
                self.orders[manual_fill.client_order_id] = manual_fill
            elif self._account_snapshots == 3:
                manual_cancel = self._manual_order("manual-cancel", OrderType.STOP_MARKET)
                self.orders[manual_cancel.client_order_id] = manual_cancel

            snapshot = await super().get_open_orders(symbol)
            if self._account_snapshots == 2:
                manual_fill = self.orders["manual-fill"]
                self._apply_fill(PAIR, manual_fill.side, manual_fill.orig_qty, 100.0)
                self.orders["manual-fill"] = replace(
                    manual_fill,
                    status=OrderStatus.FILLED,
                    avg_price=100.0,
                    exec_qty=manual_fill.orig_qty,
                    exec_quote=manual_fill.orig_qty * 100.0,
                )
            elif self._account_snapshots == 3:
                self.orders["manual-cancel"] = replace(
                    self.orders["manual-cancel"], status=OrderStatus.CANCELED
                )
            return snapshot

        async def cancel_order(
            self,
            symbol: str,
            order_id: str | None = None,
            client_order_id: str | None = None,
        ) -> dict:
            self.cancelled_client_ids.append(client_order_id)
            return await super().cancel_order(symbol, order_id, client_order_id)

    def shared_account(**credentials: object) -> SharedAccountVenue:
        venue = SharedAccountVenue()
        venues.append(venue)
        return venue

    monkeypatch.setattr(_live_driver_fixtures, "make_replay_connector", shared_account)
    config = _run_config(tmp_path, orders=True)

    assert main(["live", "run", "--config", str(config), "--rounds", str(_TICKS)]) == 0

    (venue,) = venues
    # Start-up reads the account once; each further round audits it once more.
    assert venue._account_snapshots == _TICKS
    assert venue._position_snapshots == _TICKS
    assert venue.orders["manual-startup"].status is OrderStatus.CANCELED
    assert venue.orders["manual-fill"].status is OrderStatus.FILLED
    assert venue.orders["manual-cancel"].status is OrderStatus.CANCELED
    assert not {"manual-startup", "manual-fill", "manual-cancel"} & set(venue.cancelled_client_ids)
    assert _submitted(tmp_path) == []

    # The run reported its own counters as it finished. Nothing external to it
    # keeps them once it is gone -- the observation the API serves lives in the
    # process that is being observed.
    summary = capsys.readouterr().out
    assert "stopped after" in summary
    assert "unmanaged orders observed and left untouched: 3" in summary
    assert safety_state(tmp_path / "runtime")["state"] == "running"
    reconciliations = [
        json.loads(line)
        for line in (tmp_path / "runtime" / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if json.loads(line)["kind"] == "position_reconciliation_required"
    ]
    assert any(event["symbol"] == other_pair for event in reconciliations)
    assert any(event["symbol"] == PAIR for event in reconciliations)

    by_instrument: dict[str, list[tuple[object, ...]]] = {}
    for event in reconciliations:
        by_instrument.setdefault(event["symbol"], []).append(
            (
                event["position_reconciliation"],
                event.get("expected_position_direction"),
                event.get("expected_position_quantity"),
                event.get("observed_position_direction"),
                event.get("observed_position_quantity"),
            )
        )
    assert all(
        previous != current
        for evidence in by_instrument.values()
        for previous, current in pairwise(evidence)
    )
    assert len(by_instrument[PAIR]) >= 2

    with sqlite3.connect(tmp_path / "runtime" / "trades.db") as connection:
        owned_client_ids = {
            row[0] for row in connection.execute("SELECT client_order_id FROM orders")
        }
    assert owned_client_ids == set()
    assert not {"manual-startup", "manual-fill", "manual-cancel"} & owned_client_ids


def test_a_fill_reaches_the_ledger_and_the_event_log_together(tmp_path: Path) -> None:
    """The ledger is fed from the events the log records, so neither can miss one."""

    import json
    import sqlite3

    config = _run_config(tmp_path, orders=True)

    assert main(["live", "run", "--config", str(config), "--rounds", str(_TICKS)]) == 0

    events = [
        json.loads(line)
        for line in (tmp_path / "runtime" / "events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    fills = [event for event in events if event["kind"] == "fill_applied"]

    connection = sqlite3.connect(tmp_path / "runtime" / "trades.db")
    try:
        trades = connection.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
        orders = connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        closed = connection.execute("SELECT COUNT(*) FROM trades WHERE is_open = 0").fetchone()[0]
    finally:
        connection.close()

    assert fills
    # One order row per fill, and a round trip is one trade rather than two.
    assert orders == len(fills)
    assert trades == 2
    assert closed == 2

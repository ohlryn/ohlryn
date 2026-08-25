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
from datetime import UTC, datetime
from pathlib import Path

import pytest
from _bot_configs import with_strategy, write_bot
from _live_driver_fixtures import PAIR, TIMEFRAME, CrossoverStrategy
from test_live_strategy_driver import backtest_decisions_sync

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
    warmup_bars = 4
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
    document = with_strategy(
        id="crossover",
        class_name="Crossover",
        instrument_ids=[PAIR],
        data_requirements={
            "primary_timeframe": TIMEFRAME,
            "informative_timeframes": [],
            "required_history_bars": 64,
            "event_timing": "closed-candle-only",
        },
        strategy_params={"fast": 2, "slow": 4},
        **strategy,
    )
    document["workspace"] = {"source": "external", "path": str(workspace)}
    document["venue"] = {**document["venue"], "connector": "replay:make_replay_connector"}
    document["runtime"] = {
        "directory": str(tmp_path / "runtime"),
        "tick_interval_seconds": 0.001,
        "orders": "enabled" if orders else "disabled",
    }
    if orders:
        run = tmp_path / "runs" / "verified"
        document["strategies"][0]["verified_run"] = str(run)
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
            },
        )
        return config
    return write_bot(tmp_path, document)


def _decisions(client_order_ids: list[str]) -> tuple[tuple[str, str], ...]:
    """Turn the client order ids a run produced back into decisions.

    Reading the ids rather than a separate log is deliberate: the id is the
    contract that makes a restart safe, so a check that reads it is a check
    that the contract held.
    """

    decisions = []
    for client_order_id in client_order_ids:
        _strategy_id, _symbol, decision, epoch = client_order_id.rsplit(":", 3)
        kind = {"el": "enter_long", "es": "enter_short", "x": "exit"}[decision]
        decisions.append((kind, datetime.fromtimestamp(int(epoch), tz=UTC).isoformat()))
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

    status = main(["live", "run", "--config", str(config), "--max-ticks", str(_TICKS)])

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

    assert main(["live", "run", "--config", str(config), "--max-ticks", str(_TICKS)]) == 0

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

    assert main(["live", "run", "--config", str(config), "--max-ticks", "1"]) == 0

    database = tmp_path / "runtime" / "trades.db"
    assert database.exists()
    connection = sqlite3.connect(database)
    try:
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        version = connection.execute("PRAGMA user_version").fetchone()[0]
    finally:
        connection.close()

    assert {"trades", "strategy_state"} <= tables
    assert version == 1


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
    asyncio.run(application.run(max_ticks=1))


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
            assert main(["live", "run", "--config", str(config), "--max-ticks", "1"]) == 0
    finally:
        _live_driver_fixtures.make_replay_connector = original

    assert any("the venue reports 3" in record.getMessage() for record in caplog.records), [
        record.getMessage() for record in caplog.records
    ]


def test_a_fill_reaches_the_ledger_and_the_event_log_together(tmp_path: Path) -> None:
    """The ledger is fed from the events the log records, so neither can miss one."""

    import json
    import sqlite3

    config = _run_config(tmp_path, orders=True)

    assert main(["live", "run", "--config", str(config), "--max-ticks", str(_TICKS)]) == 0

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

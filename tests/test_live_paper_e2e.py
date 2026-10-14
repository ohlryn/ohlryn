"""A paper run, end to end: the real runner, driver, coordinator and ledgers.

The only stand-in is the market the paper book reads -- a candle series
revealed a candle per tick, and the funding a check publishes. Everything that
decides, sizes, protects, records and recovers is the code a funded run runs,
because a paper run differs from one only in the venue object it holds.

The scenario: enter at 100 with a venue stop 5% under and a venue target 10%
over; the price falls through the stop, the strategy enters again, the price
rises through the target, it enters a third time and the process stops
holding. A funding settlement passes while it is stopped, and a second process
recovers the book, agrees with it, and is charged for it.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import _paper_replay
import pytest
from _paper_fixtures import write_paper_bot

from ohlryn.application.live import trade_store
from ohlryn.application.live.composition import compose_live_run
from ohlryn.application.live.config import (
    POSITION_DISAGREEMENT_MARK,
    UNOWNED_VENUE_ORDERS_MARK,
    load_live_run_config,
)
from ohlryn.application.live.paper import _venue as paper_venue
from ohlryn.application.live.runner import LiveApplication
from ohlryn.live import FundingRate, SystemClock

PAIR = "EXAMPLE/USDT:USDT"
STAKE = 100.0

_STRATEGY = """
from ohlryn.strategy import IStrategy


class Bracketed(IStrategy):
    can_short = False
    custom_leverage = 1

    async def calculate_indicators(self, pair, dataframe):
        return dataframe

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

    async def custom_stop_loss(self, current_time, trade, current_rate, side, context):
        return trade.entry_price * 0.95

    async def custom_take_profit(self, current_time, trade, current_rate, side, context):
        return trade.entry_price * 1.10
"""


@pytest.fixture(autouse=True)
def _fresh_market(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("OHLRYN_DEMO_API_KEY", raising=False)
    monkeypatch.delenv("OHLRYN_DEMO_SECRET_KEY", raising=False)
    _paper_replay.BUILT.clear()
    _paper_replay.FUNDING.clear()
    _paper_replay.STATE.update(revealed=4, price=100.0)
    # The book checks a resting order against a price it asks for once a
    # second while none is pushed -- this market pushes none. Shortened so a
    # run of a few hundred milliseconds sees its stops fill; the fill then
    # reaches the run on the book's order stream, as it would in production.
    monkeypatch.setattr(paper_venue, "WATCH_INTERVAL_SECONDS", 0.01)
    # The account audit leaves an unchanged residual in the record once a
    # minute, which is what lets funding find evidence on each side of a
    # settlement. A run measured in milliseconds needs that minute shortened
    # the same way, or the second process writes nothing after the settlement.
    monkeypatch.setattr(trade_store, "_RESIDUAL_EVIDENCE_INTERVAL", timedelta(milliseconds=1))


def _config(tmp_path: Path) -> Path:
    from _safety_state import write_running_safety

    connector = tmp_path / "paper_replay_connector.py"
    connector.write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(Path(__file__).parent)!r})\n"
        "import _paper_replay\n\n\n"
        "def make_connector():\n"
        "    return _paper_replay.make_connector()\n",
        encoding="utf-8",
    )
    config = write_paper_bot(
        tmp_path,
        strategy_source=_STRATEGY,
        class_name="Bracketed",
        strategy={
            "instruments": [PAIR],
            "required_history_bars": 4,
            "stop_loss": "venue",
            "take_profit": "venue",
        },
        connector_source=connector,
        connector_module="paper_replay_venue",
        paper={"starting_balance": 1000, "slippage_bps": 0},
        runtime={"account_audit_interval_seconds": 0.05},
    )
    write_running_safety(tmp_path / "runtime")
    return config


async def _run(config: Path, rounds: int):
    composition = compose_live_run(load_live_run_config(config))
    return await LiveApplication(composition, clock=SystemClock()).run(rounds=rounds)


_APP: dict[str, LiveApplication] = {}


def _decide_now() -> None:
    """Ask the run for the latest closed candle now, as its next close would.

    The run has no periodic tick: a candle is decided when its close comes.
    The check reveals candles faster than the hour they are spaced at, so it
    asks for the round itself and wakes the queue, which is what a bounded
    smoke run does for each of its rounds.
    """

    application = _APP["application"]
    application._schedule_round(datetime.now(tz=UTC))
    application._scheduler.wake()


def _rows(database: Path, query: str) -> list[sqlite3.Row]:
    if not database.exists():
        # Connecting would create it, ahead of the run that owns it.
        raise sqlite3.OperationalError(f"{database.name} does not exist yet")
    connection = sqlite3.connect(database)
    connection.row_factory = sqlite3.Row
    try:
        return connection.execute(query).fetchall()
    finally:
        connection.close()


async def _until(predicate, what: str, *, timeout: float = 30.0) -> None:
    """Wait for the run to have done something, rather than for a number of ticks."""

    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"the run never {what}: {_state()}")
        await asyncio.sleep(0.01)


_RUNTIME: dict[str, Path] = {}


def _state() -> str:
    runtime = _RUNTIME["path"]
    try:
        orders = _rows(
            runtime / "paper_venue.db",
            "SELECT order_id, client_order_id, type, side, status, price, orig_qty, exec_qty "
            "FROM orders",
        )
    except sqlite3.OperationalError:
        orders = []
    return repr(
        {
            "trades": [
                (row["id"], row["is_open"], row["entry_price"], row["exit_price"])
                for row in _trades(runtime)
            ],
            "book": [tuple(row) for row in orders],
        }
    )


def _trades(runtime: Path) -> list[sqlite3.Row]:
    try:
        return _rows(runtime / "trades.db", "SELECT * FROM trades ORDER BY id")
    except sqlite3.OperationalError:  # the run has not created its ledger yet
        return []


def _resting(runtime: Path) -> set[str]:
    try:
        rows = _rows(runtime / "paper_venue.db", "SELECT type FROM orders WHERE status = 'NEW'")
    except sqlite3.OperationalError:  # the book is not open yet
        return set()
    return {row["type"] for row in rows}


async def _open_and_protected(runtime: Path, count: int, *, timeout: float = 30.0) -> None:
    await _until(
        lambda: (
            len(_trades(runtime)) == count
            and _trades(runtime)[-1]["is_open"]
            and _resting(runtime) == {"STOP_MARKET", "TAKE_PROFIT_MARKET"}
        ),
        f"held trade {count} behind a resting stop and target",
        timeout=timeout,
    )


async def _closed(runtime: Path, count: int) -> None:
    await _until(
        lambda: len(_trades(runtime)) == count and not _trades(runtime)[-1]["is_open"],
        f"closed trade {count}",
    )


async def _reentered(runtime: Path, count: int) -> None:
    """Show new candles until the strategy has entered again, as it would live.

    One candle is usually enough. An audit that read the account a moment
    before a fill and compared after it holds the instrument's entries until a
    later audit agrees, and an entry decided in between is not asked again on
    that candle -- the engine's rule, on a funded run as on this one -- so the
    strategy enters on the next.
    """

    for _ in range(4):
        _paper_replay.STATE.update(revealed=_paper_replay.STATE["revealed"] + 1, price=100.0)
        _decide_now()
        try:
            await _open_and_protected(runtime, count, timeout=3.0)
            return
        except AssertionError:
            continue
    await _open_and_protected(runtime, count)


async def _audited_while_held(runtime: Path) -> None:
    """Wait for an account audit to have agreed with the held position.

    Funding is attributed to a trade only between two agreeing audits, one on
    each side of the settlement. A process stopped between a fill and its next
    audit leaves the settlement unattributed -- conservative, and true of a
    funded run too -- so the scenario waits for the audit rather than relying
    on a tick that used to place the target after the stop.
    """

    entered = _trades(runtime)[-1]["entry_date"]

    def agreed() -> bool:
        rows = _rows(
            runtime / "trades.db",
            "SELECT observed_at, residual FROM position_residual_evidence",
        )
        return any(row["observed_at"] >= entered and row["residual"] == 0 for row in rows)

    await _until(agreed, "audited the held position")


async def test_a_paper_run_trades_protects_recovers_and_is_charged_like_a_funded_one(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config = _config(tmp_path)
    runtime = tmp_path / "runtime"
    _RUNTIME["path"] = runtime

    # ---- first process: three entries, a stop and a target ----------------
    # Each step waits for what the run did, not for a number of ticks: a
    # loaded machine skips ticks, and a scenario counted in ticks would then
    # move the price before the run had acted on the last one.
    application = LiveApplication(
        compose_live_run(load_live_run_config(config)), clock=SystemClock()
    )
    _APP["application"] = application
    running = asyncio.create_task(application.run())
    try:
        await _open_and_protected(runtime, 1)
        _paper_replay.STATE.update(price=90.0)  # through the stop
        await _closed(runtime, 1)
        await _reentered(runtime, 2)
        _paper_replay.STATE.update(price=112.0)  # through the target
        await _closed(runtime, 2)
        await _reentered(runtime, 3)
        await _audited_while_held(runtime)
    finally:
        application.stop()
        await running

    trades = _rows(runtime / "trades.db", "SELECT * FROM trades ORDER BY id")
    assert len(trades) == 3, [dict(row) for row in trades]
    stopped, targeted, held = trades
    assert not stopped["is_open"] and not targeted["is_open"] and held["is_open"]
    assert stopped["entry_price"] == pytest.approx(100.0)
    assert stopped["exit_price"] == pytest.approx(90.0)  # the stop, filled at the market
    assert targeted["exit_price"] == pytest.approx(112.0)  # the target, crossed on a gap
    # The venue's own orders closed them: a conditional order the book reported triggered.
    book = runtime / "paper_venue.db"
    conditional = _rows(
        book, "SELECT type, status, conditional_triggered FROM orders WHERE type != 'MARKET'"
    )
    fired = sorted(
        (row["type"], row["status"]) for row in conditional if row["conditional_triggered"]
    )
    assert fired == [("STOP_MARKET", "FILLED"), ("TAKE_PROFIT_MARKET", "FILLED")]
    open_before = _rows(book, "SELECT order_id, type, price FROM orders WHERE status = 'NEW'")
    assert {row["type"] for row in open_before} == {"STOP_MARKET", "TAKE_PROFIT_MARKET"}

    # ---- a settlement passes while nothing runs -----------------------------
    settled = datetime.now(tz=UTC)
    _paper_replay.FUNDING.append(FundingRate("EXAMPLEUSDT", 0.0001, settled, 100.0))
    time.sleep(0.01)

    # ---- second process: the same book, recovered and agreed with ----------
    # Only what the second process says counts here. The first process may
    # have read the book between the venue's watcher filling a stop and the
    # queued order update reaching the ledger, which it reports as an advisory
    # disagreement that a fill just landed explains -- by design, and not what
    # this step is about.
    caplog.clear()
    with caplog.at_level("WARNING", logger="ohlryn.live"):
        second = await _run(config, rounds=5)
    assert second.tasks >= 1
    messages = [record.getMessage() for record in caplog.records]
    assert not any(POSITION_DISAGREEMENT_MARK in message for message in messages), (
        messages,
        _state(),
    )
    assert not any(UNOWNED_VENUE_ORDERS_MARK in message for message in messages), messages
    assert (
        _rows(book, "SELECT order_id, type, price FROM orders WHERE status = 'NEW'") == open_before
    )
    reopened = _rows(runtime / "trades.db", "SELECT * FROM trades ORDER BY id")
    assert [row["id"] for row in reopened] == [row["id"] for row in trades]
    assert reopened[-1]["is_open"]

    # ---- the cost ledger, as the run's worker would reconcile it -----------
    from ohlryn.application.live.cost_ledger import LiveCostLedger
    from ohlryn.application.live.trade_store import SqliteTradeStore

    venue = compose_live_run(load_live_run_config(config)).venue
    await venue.initialize()
    store = SqliteTradeStore(runtime / "trades.db")
    try:
        ledger = LiveCostLedger(
            store, venue, symbols=[PAIR], commission_delay=timedelta(0), concurrency=16
        )
        later = datetime.now(tz=UTC) + timedelta(hours=9)
        while await ledger.reconcile_due_commissions(now=later):
            pass
        await ledger.reconcile_funding(now=later)
    finally:
        store.close()
        await venue.close()

    costs = _rows(runtime / "trades.db", "SELECT id, fees, funding_fee FROM trades ORDER BY id")
    taker = 0.0005
    entry_fee = STAKE * taker
    assert costs[0]["fees"] == pytest.approx(entry_fee + 1.0 * 90.0 * taker)
    assert costs[1]["fees"] == pytest.approx(
        (STAKE / 100.0) * 100.0 * taker + (STAKE / 100.0) * 112.0 * taker, rel=1e-6
    )
    assert costs[2]["funding_fee"] == pytest.approx(held["amount"] * 100.0 * 0.0001)
    assert costs[0]["funding_fee"] == costs[1]["funding_fee"] == 0

    # ---- and nothing of it reached the venue's account half -----------------
    assert _paper_replay.BUILT
    assert all(market.account_calls == [] for market in _paper_replay.BUILT)

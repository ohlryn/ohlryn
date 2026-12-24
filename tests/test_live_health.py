from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from _live_driver_fixtures import PAIR
from test_live_protection_runner import _EnteringWithStop, _Run

from ohlryn.application.live.health import Observation, PriceHealth, RuntimeHealth
from ohlryn.application.live.observation import RunCounters, RuntimeObservationRecorder
from ohlryn.application.live.orders import ReadOnlyExchange
from ohlryn.application.live.runtime_logs import _FILE_FORMAT
from ohlryn.application.live.streams import MarkPriceCache
from ohlryn.application.live.telegram_transport import TelegramLoggingHandler
from ohlryn.application.live.trace_logs import TraceLogHealth
from ohlryn.live import (
    ExchangePosition,
    ExchangePositionDirection,
    ExchangePositionSide,
    ExecutionEvent,
    ExecutionEventKind,
    ExecutionEventSeverity,
    MarkPrice,
)
from ohlryn.live.errors import HistoryBudgetDeferred, HistoryReadDeferred
from ohlryn.live.trace import TraceStage, trace_run, trace_span
from ohlryn.server.console.files import runtime_logs

START = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
pytestmark = pytest.mark.usefixtures("demo_credentials")


class _BotLog:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.handler = logging.FileHandler(path, encoding="utf-8")
        self.handler.setFormatter(logging.Formatter(_FILE_FORMAT))

    def lines(self, level: str | None = None) -> list[str]:
        shown = runtime_logs(self.path, limit=500, cursor=0, level=level)["lines"]
        return [line for line in shown if "[ohlryn.live" in line]

    def messages(self, level: str | None = None) -> list[str]:
        return [
            f"{line.split('] [')[1]} {line.split('] ', 4)[-1]}"
            for line in self.lines(level)
            if "ohlryn.live.health" in line
        ]


@pytest.fixture
def log(tmp_path):
    root = logging.getLogger()
    previous = root.level
    kept = _BotLog(tmp_path / "bot.log")
    root.addHandler(kept.handler)
    root.setLevel(logging.INFO)
    yield kept
    root.removeHandler(kept.handler)
    kept.handler.close()
    root.setLevel(previous)


def _at(seconds: float) -> datetime:
    return START + timedelta(seconds=seconds)


OK = (Observation("prices ok (1)"),)


def test_ten_normal_minutes_are_ten_info_lines(log):
    health = RuntimeHealth()
    for second in range(0, 601, 5):
        health.summarize(_at(second), OK)
    assert log.messages() == ["INFO status | 0 unresolved | prices ok (1)"] * 10


def test_problems_are_said_at_once_stay_at_their_highest_level_and_recover_separately(log):
    health = RuntimeHealth()
    health.summarize(_at(0), OK)
    health.report("stream down", "orders", now=_at(12), level=logging.WARNING)
    health.report("order refused", "demo ETH", now=_at(32), level=logging.ERROR, cause="-2010")
    health.report("order refused", "demo ETH", now=_at(40), level=logging.ERROR, cause="-2010")
    health.report("order refused", "demo ETH", now=_at(45), level=logging.ERROR, cause="-1111")
    health.summarize(_at(60), OK)
    health.recover("stream down", "orders", "connected", now=_at(68))
    health.recover("stream down", "orders", "connected", now=_at(69))
    health.summarize(_at(120), OK)
    health.recover("order refused", "demo ETH", "accepted", now=_at(135))
    health.summarize(_at(180), OK)

    assert log.messages() == [
        "WARNING stream down | orders",
        "ERROR order refused | demo ETH | -2010",
        "ERROR order refused | demo ETH | -1111",
        "ERROR status | 2 unresolved | order refused: demo ETH 28s x3 | "
        "stream down: orders 48s | prices ok (1)",
        "INFO recovered | stream down | orders | connected | WARNING for 56s | 1 unresolved",
        "ERROR status | 1 unresolved | order refused: demo ETH 88s x3 | prices ok (1)",
        "INFO recovered | order refused | demo ETH | accepted | ERROR for 103s | 0 unresolved",
        "INFO status | 0 unresolved | prices ok (1)",
    ]
    assert [line.split()[0] for line in log.messages("ERROR")] == ["ERROR"] * 4
    assert "WARNING stream down | orders" in log.messages("WARNING")


def test_a_worse_level_is_said_at_once_and_an_unconfirmed_minute_is_not_info(log):
    health = RuntimeHealth()
    health.summarize(_at(0), OK)
    health.summarize(_at(60), (Observation("prices unconfirmed", confirmed=False),))
    health.report("safety", "latch", now=_at(61), level=logging.WARNING)
    health.report("safety", "latch", now=_at(62), level=logging.CRITICAL)
    health.summarize(_at(120), OK)
    assert [line.split()[0] for line in log.messages()] == [
        "WARNING",
        "WARNING",
        "CRITICAL",
        "CRITICAL",
    ]


def test_health_lines_never_become_external_alerts():
    sent = []
    handler = TelegramLoggingHandler(SimpleNamespace(send_error=lambda *line: sent.append(line)))
    logger = logging.getLogger("ohlryn.live.health")
    logger.addHandler(handler)
    try:
        health = RuntimeHealth()
        health.summarize(_at(0), OK)
        health.report("order refused", "demo ETH", now=_at(1), level=logging.ERROR)
        health.summarize(_at(60), OK)
    finally:
        logger.removeHandler(handler)
    assert sent == []


def test_prices_are_judged_by_receipt_and_waiting_is_not_a_delay(log):
    health = RuntimeHealth()
    prices = PriceHealth(health)
    assert prices.observe({"BTC": None}, (), _at(0)).confirmed is False
    assert log.messages() == []
    assert prices.observe({"BTC": _at(5)}, (), _at(6)).text == "prices ok (1)"
    assert prices.observe({"BTC": _at(5)}, (), _at(65)).confirmed is True
    assert prices.observe({"BTC": _at(5)}, (), _at(66)).confirmed is False
    assert log.messages() == [
        "WARNING prices delayed | BTC | last received 12:00:05 UTC",
    ]
    assert prices.observe({}, {"BTC"}, _at(70)).text == "prices waiting (market closed)"
    assert health.is_open("prices delayed", "BTC")
    assert prices.observe({"BTC": _at(5)}, (), _at(4000)).confirmed is False
    assert prices.observe({"BTC": _at(4001)}, (), _at(4001)).text == "prices ok (1)"
    assert "recovered | prices delayed | BTC" in log.messages()[-1]


def test_an_unchanged_price_received_again_is_current():
    cache = MarkPriceCache()
    for second in (0, 90):
        cache.record(MarkPrice("BTC", 100.0, 100.0, 0.0, 0, int(_at(second).timestamp() * 1000)))
    assert cache.received_at("BTC", _at(91)) == _at(90)


class _EnteringAboveALevel(_EnteringWithStop):
    async def long_entry_target(self, context, tag):
        return 1_000_000.0


async def _serving(tmp_path, monkeypatch, *, defer_fills: bool = False, **strategy) -> _Run:
    run = _Run(tmp_path, monkeypatch, defer_fills=defer_fills, **strategy)
    app = run.app
    app._coordinator, app._ledger, app._safety = run.coordinator, run.ledger, run.safety
    app._live_context = run.context()
    app._mark_prices = MarkPriceCache()
    app._recorder = RuntimeObservationRecorder()
    await app._recorder.started(
        at=run.now, orders_enabled=True, heartbeat_interval_seconds=30, order_mode="enabled"
    )
    await app._recorder.running(at=run.now)
    app._serving_since = run.now
    app._account_checked()
    app._scheduler.on_failure(app._task_failed)
    app._scheduler.on_success(app._task_succeeded)
    return run


def _advance(run: _Run, seconds: float) -> None:
    run.now += timedelta(seconds=seconds)
    run.clock.set(run.now)
    run.venue.now = run.now


async def _beat(run: _Run) -> None:
    await run.app._recorder.heartbeat(at=run.now, counters=RunCounters())


async def test_eight_failed_audits_recover_on_one_line(tmp_path, monkeypatch, log):
    run = await _serving(tmp_path, monkeypatch)
    alerts: list[str] = []

    class Notifier:
        async def notify(self, level: str, message: str) -> None:
            alerts.append(message)

    run.app._state_notifier = Notifier()

    async def refuse(**_):
        raise TimeoutError("synthetic outage")

    with monkeypatch.context() as outage:
        outage.setattr(run.venue, "get_positions", refuse)
        for _ in range(8):
            await run.app._audit(run.now)
            _advance(run, 10)
    assert run.app._health.is_open("account audit failed", "account")
    await run.app._audit(run.now)

    recoveries = [line for line in log.lines() if "recovered" in line]
    assert len(recoveries) == 1 and "account audit failed" in recoveries[0]
    assert sum("live account observation failed" in line for line in log.lines("ERROR")) == 8
    assert "TimeoutError: synthetic outage" in log.path.read_text(encoding="utf-8")
    assert len([message for message in alerts if message.startswith("✅")]) == 1
    assert "after 8 failed readings" in alerts[-1]


async def test_a_heartbeat_past_three_intervals_is_a_stall_and_its_minute_is_not_info(
    tmp_path, monkeypatch, log
):
    run = await _serving(tmp_path, monkeypatch)
    await _beat(run)
    run.app._observe_health(run.now)
    _advance(run, 90)
    run.app._observe_health(run.now)
    assert not run.app._health.is_open("scheduler stalled", "heartbeat")
    _advance(run, 1)
    run.app._observe_health(run.now)
    assert "WARNING scheduler stalled | heartbeat" in log.messages()[-1]
    _advance(run, 60)
    run.app._observe_health(run.now)
    assert log.messages()[-1].startswith("WARNING status | 2 unresolved")
    await _beat(run)
    run.app._observe_health(run.now)
    assert "recovered | scheduler stalled" in log.messages()[-1]


async def test_an_audit_that_never_answers_is_late_while_the_scheduler_still_beats(
    tmp_path, monkeypatch, log
):
    run = await _serving(tmp_path, monkeypatch)
    await _beat(run)
    run.app._observe_health(run.now)
    _advance(run, 70)
    await _beat(run)
    run.app._observe_health(run.now)
    messages = log.messages()
    assert any(line.startswith("WARNING account audit late") for line in messages)
    assert messages[-1].startswith("WARNING status")
    assert "scheduler ok" in messages[-1]


def _order_event(kind: ExecutionEventKind, now: datetime) -> ExecutionEvent:
    return ExecutionEvent(
        event_id="synthetic:1",
        kind=kind,
        severity=ExecutionEventSeverity.WARNING,
        client_order_id="synthetic",
        order_id=None,
        symbol=PAIR,
        occurred_at=now,
        status=None,
    )


async def test_an_unknown_order_and_a_mismatch_are_resolved_only_by_their_own_evidence(
    tmp_path, monkeypatch, log
):
    run = await _serving(tmp_path, monkeypatch)
    app = run.app
    app._order_event_observed(_order_event(ExecutionEventKind.RECOVERY_REQUIRED, run.now))
    position = ExchangePosition(
        symbol=PAIR,
        direction=ExchangePositionDirection.LONG,
        position_side=ExchangePositionSide.BOTH,
        position_amount=1.0,
        avg_price=100.0,
        mark_price=100.0,
        leverage=1,
        initial_margin=100.0,
        maintenance_margin=1.0,
        unrealized_pnl=0.0,
    )
    await app._reconcile_positions(run.coordinator, run.ledger, [position])
    assert app._health.is_open("position mismatch", PAIR)
    app._order_event_observed(_order_event(ExecutionEventKind.ORDER_ACCEPTED, run.now))
    assert not app._health.is_open("order outcome unknown", "synthetic")
    assert app._health.is_open("position mismatch", PAIR)
    await app._reconcile_positions(run.coordinator, run.ledger, [])
    assert not app._health.is_open("position mismatch", PAIR)
    messages = log.messages()
    assert messages[0].startswith("ERROR order outcome unknown") and "order_key=" in messages[0]
    assert sum("recovered" in line for line in messages) == 2


async def test_a_refused_stop_is_an_error_until_the_venue_takes_it(tmp_path, monkeypatch, log):
    run = await _serving(tmp_path, monkeypatch)
    create_order = run.venue.create_order

    async def refuse_stops(*args, **kwargs):
        if kwargs["order_type"] == "STOP_MARKET":
            raise RuntimeError("synthetic refusal")
        return await create_order(*args, **kwargs)

    await run.driver.start(run.context())
    with monkeypatch.context() as refusing:
        refusing.setattr(run.venue, "create_order", refuse_stops)
        await run.tick()
    refused = run.app._health.problems("order refused")
    assert len(refused) == 1 and refused[0].level == logging.ERROR
    run.app._observe_health(run.now)
    assert run.app._health.problems("order refused") == refused
    run.app._order_accepted(refused[0].subject)
    assert run.app._health.problems("order refused") == ()


async def test_a_stop_the_venue_acknowledged_is_not_reported_missing(tmp_path, monkeypatch, log):
    run = await _serving(tmp_path, monkeypatch, defer_fills=True)
    await run.driver.start(run.context())
    await run.tick()
    (entry,) = run.venue.orders.values()
    await run.fill(entry)
    while await run.app._scheduler.run_due(run.now):
        pass
    (stop,) = run.stops()
    assert run.ledger.positions()
    for _ in range(4):
        run.app._observe_health(run.now)
        _advance(run, 5)
    assert run.app._health.problems("protective stop missing") == ()

    held = run.coordinator.orders()
    without_stop = tuple(order for order in held if order.client_order_id != stop.client_order_id)
    monkeypatch.setattr(run.coordinator, "orders", lambda *_: without_stop)
    for _ in range(4):
        run.app._observe_health(run.now)
        _advance(run, 5)
    (missing,) = run.app._health.problems("protective stop missing")
    assert missing.level == logging.ERROR
    monkeypatch.setattr(run.coordinator, "orders", lambda *_: held)
    run.app._observe_health(run.now)
    assert run.app._health.problems("protective stop missing") == ()


async def test_a_polled_entry_level_without_a_current_price_is_never_info(
    tmp_path, monkeypatch, log
):
    run = await _serving(tmp_path, monkeypatch, strategy_type=_EnteringAboveALevel)
    monkeypatch.setattr(
        "ohlryn.application.live.orders.datetime", SimpleNamespace(now=lambda tz: run.now)
    )
    market = ReadOnlyExchange(run.venue, run.app._mark_prices)
    monkeypatch.setattr(run.driver, "_entry_target_placement", "local")
    await run.driver.start(run.context())
    assert run.app._observe_prices(run.now).text == "prices waiting (nothing watched)"
    await run.tick()
    assert run.driver.entry_watched_instrument_ids == (PAIR,)

    assert not run.app._observe_prices(run.now).confirmed
    _advance(run, 71)
    assert not run.app._observe_prices(run.now).confirmed
    assert run.app._health.is_open("prices delayed", PAIR)

    await run.driver.watch_prices(replace(run.context(), market=market))
    assert run.app._observe_prices(run.now).text == "prices ok (1)"
    assert not run.app._health.is_open("prices delayed", PAIR)
    _advance(run, 65)
    assert run.app._observe_prices(run.now).confirmed
    _advance(run, 235)
    assert not run.app._observe_prices(run.now).confirmed
    assert run.app._health.is_open("prices delayed", PAIR)


async def test_a_failed_task_recovers_when_the_same_work_runs(tmp_path, monkeypatch, log):
    from ohlryn.application.live.schedule import Priority

    run = await _serving(tmp_path, monkeypatch)
    outcomes = [RuntimeError("synthetic"), None]

    async def work(now, payloads):
        if (failure := outcomes.pop(0)) is not None:
            raise failure

    for expected in (True, False):
        run.app._scheduler.post(
            ("synthetic",), work, priority=Priority.MAINTENANCE, label="monitor"
        )
        await run.app._scheduler.run_due(run.now)
        assert run.app._health.is_open("task failed", "monitor") is expected


async def test_budget_deferrals_warn_only_after_a_full_rotation_without_progress(
    tmp_path, monkeypatch, log
):
    run = await _serving(tmp_path, monkeypatch)
    app = run.app
    tracked = {"A", "B", "C"}

    def audit(pages_by_symbol):
        for symbol in tracked:
            deferral = HistoryBudgetDeferred("ip_weight")
            deferral.pages_saved = pages_by_symbol.get(symbol, 0)
            app._history_deferred(symbol, deferral)
        app._observe_history_progress(tracked)

    for _ in range(3):
        audit({})
    assert log.messages() == []
    audit({"A": 1})
    assert app._health.is_open("order history stalled", "account")
    audit({"A": 1, "B": 1, "C": 1})
    assert not app._health.is_open("order history stalled", "account")

    app._history_deferred("A", HistoryReadDeferred("invalid_evidence"))
    assert app._health.is_open("order history failed", "A")


async def test_lost_trace_records_are_reported_outside_the_trace(tmp_path, monkeypatch, log):
    run = await _serving(tmp_path, monkeypatch)
    trace = run.app._trace_log = TraceLogHealth()
    trace.dropped = 3
    run.app._observe_trace_log(run.now)
    assert log.messages() == ["WARNING trace log | records lost | 3 records"]
    trace.written = 1
    run.app._observe_trace_log(run.now)
    assert run.app._health.is_open("trace log", "records lost")
    _advance(run, 60)
    run.app._observe_trace_log(run.now)
    assert not run.app._health.is_open("trace log", "records lost")


async def test_a_watch_whose_strategy_failed_is_recorded_as_an_error(tmp_path, monkeypatch, log):
    run = await _serving(tmp_path, monkeypatch)

    async def broken(context):
        raise RuntimeError("synthetic")

    records = []
    with monkeypatch.context() as failing:
        failing.setattr(run.driver, "watch_prices", broken)
        with trace_run(records.append), trace_span(TraceStage.SCHEDULED_WORK):
            await run.app._run_price_watch(run.now, ())
    assert records[-1]["error.type"] == "strategy_exception"
    assert len(run.app._health.problems("strategy failed")) == 1
    await run.app._run_price_watch(run.now, ())
    assert run.app._health.problems("strategy failed") == ()


async def test_a_startup_that_has_not_finished_is_not_info(tmp_path, monkeypatch, log):
    run = _Run(tmp_path, monkeypatch, defer_fills=False)
    run.app._observe_health(run.now)
    _advance(run, 60)
    run.app._observe_health(run.now)
    assert log.messages() == ["WARNING status | 0 unresolved | starting"]

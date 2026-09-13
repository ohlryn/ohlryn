import logging
from datetime import UTC, datetime, timedelta

from ohlryn.application.live.observation import Availability, AvailabilityReason
from ohlryn.application.live.operator_observation import (
    OperatorObservationReader,
    OperatorObservationRecorder,
    RuntimeLogHandler,
)

NOW = datetime(2026, 9, 13, tzinfo=UTC)


def snapshot(value=1):
    return {
        "captured_at": NOW,
        "strategies": [
            {
                "strategy_id": "alpha",
                "charts": {"price": {"ma": {"color": "blue"}}},
                "instruments": [
                    {
                        "instrument_id": "BTC/USDT:USDT",
                        "timeframe": "1h",
                        "as_of": NOW,
                        "columns": ["date", "close", "ma", "enter_long"],
                        "rows": [
                            {
                                "date": NOW - timedelta(hours=1),
                                "close": 100,
                                "ma": value,
                                "enter_long": True,
                            }
                        ],
                    }
                ],
            }
        ],
        "streams": {},
        "risk": {"enabled": False, "status": "disabled", "strategies": []},
        "capital": {"availability": "unknown", "account": None, "strategies": []},
    }


async def test_snapshot_and_causal_history_are_readonly_and_versioned(tmp_path):
    runtime = tmp_path / "runtime"
    reader = OperatorObservationReader(runtime)
    assert (await reader.read()).reason is AvailabilityReason.RUNTIME_MISSING
    runtime.mkdir()
    assert (await reader.read()).reason is AvailabilityReason.ARTIFACT_NOT_RECORDED
    assert list(runtime.iterdir()) == []
    writer = OperatorObservationRecorder(runtime)
    await writer.publish(snapshot(float("nan")))
    result = await reader.read()
    assert result.reason is AvailabilityReason.OBSERVATION_NOT_RECORDED
    assert result.value["strategies"][0]["instruments"][0]["rows"][0]["ma"] is None
    changed = snapshot(2)
    changed["captured_at"] = NOW + timedelta(seconds=5)
    await writer.publish(changed)
    history = await reader.read_history(
        strategy_id="alpha",
        instrument_id="BTC/USDT:USDT",
        timeframe="1h",
        since=NOW - timedelta(hours=1),
        as_of=NOW,
        limit=0,
    )
    assert len(history.value["rows"]) == 1
    assert history.value["rows"][0]["ma"] is None
    latest = await reader.read_history(
        strategy_id="alpha", instrument_id="BTC/USDT:USDT", timeframe="1h", limit=0
    )
    assert latest.value["rows"][0]["ma"] == 2
    excluded = await reader.read_history(
        strategy_id="alpha",
        instrument_id="BTC/USDT:USDT",
        timeframe="1h",
        before=NOW - timedelta(hours=1),
        limit=0,
    )
    assert excluded.value["rows"] == []


async def test_runtime_logs_redact_secrets_and_keep_rotation_cursors(tmp_path):
    handler = RuntimeLogHandler(tmp_path, secrets=("fixture-sensitive-token",), max_entries=2)
    for index in range(3):
        record = logging.LogRecord(
            "strategy.alpha",
            logging.ERROR,
            "fixture",
            1,
            "event %s api_key=hidden fixture-sensitive-token",
            (index,),
            None,
        )
        handler.emit(record)
    reader = OperatorObservationReader(tmp_path)
    logs = await reader.read_logs(cursor="0", limit=1)
    assert logs.value["truncated"] is True
    assert len(logs.value["entries"]) == 1
    assert "fixture-sensitive-token" not in str(logs.value)
    assert "hidden" not in str(logs.value)
    following = await reader.read_logs(cursor=logs.value["next_cursor"], limit=20)
    assert len(following.value["entries"]) == 1
    assert following.value["entries"][0]["message"].startswith("event 2")
    handler.close()


async def test_actual_driver_publishes_dynamic_charts_and_causal_analyzed_rows(monkeypatch):
    from _live_driver_fixtures import CrossoverStrategy
    from test_live_strategy_driver import _drive

    from ohlryn.application.live.driver import LiveStrategyDriver

    class Charts(CrossoverStrategy):
        charts = {"price": {"fast_ma": {"color": "blue"}}}

        async def bot_start(self):
            self.charts["price"]["slow_ma"] = {"color": "red"}

    observed = []
    original = LiveStrategyDriver.on_tick

    async def capture(self, context):
        commands = await original(self, context)
        observed.append(self.operator_observation(context))
        return commands

    monkeypatch.setattr(LiveStrategyDriver, "on_tick", capture)
    await _drive(strategy_type=Charts)
    result = observed[-1]
    assert "slow_ma" in result["charts"]["price"]
    instrument = result["instruments"][0]
    assert "fast_ma" in instrument["columns"]
    assert "enter_long" in instrument["columns"]
    assert instrument["rows"]
    for row in instrument["rows"]:
        assert datetime.fromisoformat(row["date"]) + timedelta(hours=1) <= datetime.fromisoformat(
            instrument["as_of"]
        )
    assert result["capital"]["current_capital"] == 0.0
    assert result["capital"]["basis_at"] is not None


async def test_logs_tail_minimum_severity_and_failed_storage_never_prints_secret(tmp_path, capsys):
    handler = RuntimeLogHandler(tmp_path)
    for severity in (logging.WARNING, logging.ERROR, logging.CRITICAL):
        handler.emit(logging.LogRecord("fixture", severity, "", 0, "message", (), None))
    reader = OperatorObservationReader(tmp_path)
    tail = await reader.read_logs(limit=1)
    assert tail.value["entries"][0]["level"] == "CRITICAL"
    errors = await reader.read_logs(cursor="0", level="ERROR")
    assert [entry["level"] for entry in errors.value["entries"]] == ["ERROR", "CRITICAL"]
    handler.path = tmp_path / "absent" / "operator.db"
    handler.emit(logging.LogRecord("fixture", logging.ERROR, "", 0, "raw-private-value", (), None))
    assert "raw-private-value" not in capsys.readouterr().err
    assert handler.dropped_records == 1


def test_runner_publishes_actual_analysis_capital_and_runtime_logs(tmp_path, monkeypatch):
    import asyncio

    from test_live_runner import _example

    from ohlryn.cli import main

    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "demo-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "demo-secret")
    root = logging.getLogger()
    before = tuple(root.handlers)
    assert main(["live", "run", *_example(tmp_path)]) == 0
    assert tuple(root.handlers) == before
    reader = OperatorObservationReader(tmp_path / "runtime")
    observed = asyncio.run(reader.read())
    assert observed.value is not None
    assert observed.value["strategies"][0]["instruments"][0]["rows"]
    assert observed.value["capital"]["availability"] == "unavailable"
    assert observed.value["capital"]["account"] is None
    assert observed.value["risk"] == {"enabled": False, "status": "disabled", "strategies": []}
    assert observed.value["streams"]["market"]["availability"] == "unavailable"
    logs = asyncio.run(reader.read_logs(limit=500))
    assert logs.value["entries"]
    assert "demo-secret" not in str(logs.value)


async def test_cost_history_keeps_unreconciled_funding_unknown(tmp_path):
    from test_live_performance import _closed_trade

    from ohlryn.application.live.trade_store import SqliteTradeStore

    store = SqliteTradeStore(tmp_path / "trades.db")
    await _closed_trade(
        store, pair="BTC/USDT:USDT", strategy_id="alpha", pnl=20, fees=1.5, funding=-0.25, at=NOW
    )
    store.close()
    result = await OperatorObservationReader(tmp_path).read_costs()
    assert result.value["entries"][0]["commission"] is None
    assert result.value["entries"][0]["funding"] is None
    assert result.value["entries"][0]["observed_funding"] == -0.25
    assert result.value["entries"][0]["funding_availability"] == "unknown"


async def test_history_pagination_preserves_as_of_and_same_candle_revision(tmp_path):
    writer = OperatorObservationRecorder(tmp_path)
    document = snapshot()
    original = document["strategies"][0]["instruments"][0]["rows"][0]
    document["strategies"][0]["instruments"][0]["rows"] = [
        {**original, "date": NOW - timedelta(hours=index), "close": index} for index in (3, 2, 1)
    ]
    await writer.publish(document)
    reader = OperatorObservationReader(tmp_path)
    first = (
        await reader.read_history(
            strategy_id="alpha", instrument_id="BTC/USDT:USDT", timeframe="1h", limit=1
        )
    ).value
    document["captured_at"] = NOW + timedelta(seconds=5)
    document["strategies"][0]["instruments"][0]["rows"][1]["close"] = 900
    await writer.publish(document)
    second = (
        await reader.read_history(
            strategy_id="alpha",
            instrument_id="BTC/USDT:USDT",
            timeframe="1h",
            limit=1,
            as_of=datetime.fromisoformat(first["as_of"]),
            before=datetime.fromisoformat(first["next_cursor"]),
        )
    ).value
    assert second["rows"][0]["close"] == 2


async def test_corrupt_and_unsupported_are_distinct(tmp_path):
    import sqlite3

    writer = OperatorObservationRecorder(tmp_path)
    await writer.publish(snapshot())
    with sqlite3.connect(writer.path) as connection:
        connection.execute("UPDATE snapshot SET payload='broken'")
    reader = OperatorObservationReader(tmp_path)
    assert (await reader.read()).reason is AvailabilityReason.ARTIFACT_CORRUPT
    with sqlite3.connect(writer.path) as connection:
        connection.execute("UPDATE metadata SET value='99' WHERE key='version'")
    assert (await reader.read()).reason is AvailabilityReason.ARTIFACT_UNSUPPORTED


async def test_logs_redact_json_credentials_and_authorization_headers(tmp_path):
    handler = RuntimeLogHandler(tmp_path)
    handler.emit(
        logging.LogRecord(
            "fixture",
            logging.ERROR,
            "",
            0,
            'header Authorization: Bearer exposed-token data {"password": "exposed password"}',
            (),
            None,
        )
    )
    logs = await OperatorObservationReader(tmp_path).read_logs()
    assert "exposed" not in logs.value["entries"][0]["message"]


async def test_failed_projection_does_not_look_fresh_beside_healthy_ticks(tmp_path):
    from ohlryn.application.live.observation import RunCounters, RuntimeObservationRecorder

    writer = OperatorObservationRecorder(tmp_path)
    await writer.publish(snapshot())
    process = RuntimeObservationRecorder(tmp_path)
    await process.started(at=NOW, orders_enabled=False, tick_interval_seconds=5)
    await process.tick_started(at=NOW + timedelta(seconds=16))
    await process.tick_completed(at=NOW + timedelta(seconds=16), counters=RunCounters())
    reader = OperatorObservationReader(tmp_path)
    stale = await reader.read(captured_at=NOW + timedelta(seconds=16))
    assert stale.reason is AvailabilityReason.RUNTIME_STALE
    assert stale.value is not None
    history = await reader.read_history(
        strategy_id="alpha", instrument_id="BTC/USDT:USDT", timeframe="1h"
    )
    assert history.availability is Availability.AVAILABLE
    updated = snapshot()
    updated["captured_at"] = NOW + timedelta(seconds=16)
    await writer.publish(updated)
    assert (
        await reader.read(captured_at=NOW + timedelta(seconds=16))
    ).availability is Availability.AVAILABLE


async def test_selection_records_actual_ranked_candidates_and_selected_side(monkeypatch):
    from test_live_strategy_driver import _tick_ranking

    from ohlryn.application.live.driver import LiveStrategyDriver

    observed = []
    original = LiveStrategyDriver.on_tick

    async def capture(self, context):
        commands = await original(self, context)
        observed.append(self.operator_observation(context))
        return commands

    monkeypatch.setattr(LiveStrategyDriver, "on_tick", capture)
    await _tick_ranking(instruments=("AAA/USDT:USDT", "ZZZ/USDT:USDT"))
    selection = observed[-1]["selection"]
    assert selection["capability"] == "cross_sectional"
    assert selection["dynamic_universe"] is False
    assert [row["instrument_id"] for row in selection["candidates"]] == [
        "ZZZ/USDT:USDT",
        "AAA/USDT:USDT",
    ]
    assert selection["selected"][0]["side"] == "long"
    assert selection["selected"][0]["instrument_id"] == "ZZZ/USDT:USDT"


def test_a_missing_instant_is_published_as_null_and_a_naive_one_is_still_refused():
    """분석 행의 결측 시각은 관측의 정상 상태다 — 발행을 멈출 이유가 아니다.

    상위 timeframe을 붙이면 대응 봉이 없는 구간의 시각 열이 비는데, pandas는 그걸
    `NaT`로 표현하고 `NaT`는 `datetime`의 서브클래스다. 그것을 계약 위반으로 다루면
    행 하나가 그 run의 관측 발행 전체를 멈추고, 화면은 포지션까지 잃는다. 같은 함수가
    비유한 float를 이미 null로 바꾸는 것과 같은 이유로 결측 시각도 null이다.

    모르는 시각과 없는 시각은 다르다. tz 없는 실제 시각은 계속 거부한다 — 그건 어느
    순간을 가리키는지 말하지 않은 값이다.
    """
    import pandas as pd
    import pytest

    from ohlryn.application.live.operator_observation import json_value

    assert json_value(pd.NaT) is None
    assert json_value({"date_1d": pd.NaT, "close": 1.5}) == {"date_1d": None, "close": 1.5}
    assert json_value([pd.NaT, datetime(2026, 9, 13, tzinfo=UTC)]) == [
        None,
        "2026-09-13T00:00:00.000000+00:00",
    ]

    with pytest.raises(ValueError, match="timezone"):
        json_value(datetime(2026, 9, 13))

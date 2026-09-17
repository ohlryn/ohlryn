"""Integration against the pinned native recorder/reader, without a live venue."""

from datetime import timedelta

import pytest

from tests.test_server_console import (
    client_for,
    publish_market,
)
from tests.test_server_console import (
    runtime as runtime,
)


@pytest.mark.asyncio
async def test_native_publication_reaches_http_without_mutating_runtime(runtime):  # noqa: F811 - shared pytest fixture
    from ohlryn.application.live.operator_observation import json_value
    from ohlryn.application.live.runtime_logs import RUNTIME_LOG_NAME
    from tests.test_server_console import _CURRENT, _SOURCES, rows_accessor

    path, root, now = runtime
    await publish_market(root, now)
    row = {
        "date": now - timedelta(hours=1),
        "open": 100,
        "high": 112,
        "low": 99,
        "close": 110,
        "volume": 9,
        "band": float("nan"),
        "enter_long": True,
    }
    snapshot = {
        "captured_at": now,
        "strategies": [
            {
                "strategy_id": "fixture",
                "charts": {"main_plot": {"band": {"color": "blue"}}},
                "instruments": [
                    {
                        "instrument_id": "BTC/USDT:USDT",
                        "timeframe": "1h",
                        "as_of": now,
                        "columns": list(row),
                    }
                ],
                "selection": {
                    "capability": "candle",
                    "dynamic_universe": False,
                    "instruments": ["BTC/USDT:USDT"],
                    "selected": [],
                    "candidates": [],
                    "held": [],
                },
            }
        ],
        "streams": {},
        "risk": {"enabled": False, "status": "disabled", "strategies": []},
    }

    # run이 들고 있는 그 문서다. 발행해서 다시 읽는 단계가 없어졌다. driver가
    # 하는 것과 같은 모양 맞추기를 거친다 — 시각은 문서 안에서 ISO 문자열이다.
    # 행은 그 문서에 없다. 문서는 분석의 모양만 싣고 창은 물을 때 잘린다.
    def publish() -> None:
        _CURRENT["document"] = json_value(snapshot)
        _SOURCES["analyzed_rows"] = rows_accessor({("fixture", "BTC/USDT:USDT"): json_value([row])})

    publish()
    # 로그는 런타임이 자기 디렉터리에 직접 쓰는 파일에서 온다. 그 파일을 누가
    # 어떤 규칙으로 쓰는지 -- 자격증명을 가리는 것을 포함해 -- 는 실행기의 몫이고,
    # 여기서 고정하는 것은 라우트가 그 파일을 요청한 레벨대로 서빙한다는 것이다.
    (root / RUNTIME_LOG_NAME).write_text(
        "[t] [INFO] routine tick\n[t] [CRITICAL] callback failed token=[REDACTED]\n",
        encoding="utf-8",
    )
    paths = ("checkpoint.json", "trades.db")
    before = {name: (root / name).read_bytes() for name in paths}
    async with client_for(path) as client:
        response = await client.get("/api/v1/console/BTCUSDT/candles?limit=0&config=fixture")
        assert response.status_code == 200, response.text
        assert response.json()[0]["indicators"] == {"band": None}
        assert response.json()[0]["signals"]["enter_long"] is True
        detail = await client.get("/api/v1/console/BTCUSDT/detail?config=fixture")
        assert detail.json()["chart_config"] == snapshot["strategies"][0]["charts"]
        logs = await client.get("/api/v1/console/logs?level=ERROR")
        assert logs.status_code == 200, logs.text
        assert "[CRITICAL]" in logs.json()["lines"][0]
        # INFO 줄은 걸러진다 -- 요청한 레벨이 서빙되는 것을 고정한다.
        assert logs.json()["lines"] == ["[t] [CRITICAL] callback failed token=[REDACTED]"]
        assert (await client.get("/api/v1/console/risk_status?config=fixture")).json()[
            "enabled"
        ] is False
    assert before == {name: (root / name).read_bytes() for name in paths}

    # 다음 tick은 같은 봉을 고쳐 쓴다 — 같은 봉이 두 번 생기지 않는다.
    row["band"] = 107
    snapshot["captured_at"] = now + timedelta(seconds=1)
    publish()
    async with client_for(path) as client:
        response = await client.get(
            f"/api/v1/console/BTCUSDT/candles?since={int(row['date'].timestamp())}&config=fixture"
        )
        assert len(response.json()) == 1
        assert response.json()[0]["indicators"] == {"band": 107}


@pytest.mark.asyncio
async def test_native_capital_window_reaches_performance_with_no_lifetime_denominator(runtime):  # noqa: F811
    from ohlryn.application.live.trade_store import SqliteTradeStore
    from tests.test_server_console import fill_trade

    path, root, now = runtime
    await fill_trade(root, now, close=True)
    store = SqliteTradeStore(root / "trades.db")

    def snapshot(at, equity):
        return {
            "captured_at": at,
            "strategies": [],
            "capital": {
                "captured_at": at,
                "account": {
                    "baseline_at": now,
                    "baseline_equity": 1000,
                    "currency": "USDT",
                    "total_equity": equity,
                },
                "cashflows": {
                    "availability": "available",
                    "value": {"observed_from": now, "observed_to": at, "flows": []},
                },
            },
        }

    try:
        await store.record_capital(snapshot(now, 1000)["capital"])
        await store.record_capital(snapshot(now + timedelta(seconds=1), 1045)["capital"])
    finally:
        store.close()
    # After the series, deliberately. A bot that has been running already has
    # one, and the baseline the run measures from is adopted out of it rather
    # than certified afresh from today's balance -- which is what keeps a
    # published return curve continuous across the upgrade.
    await publish_market(root, now)
    async with client_for(path) as client:
        response = await client.get("/api/v1/console/performance")
    assert response.status_code == 200, response.text
    value = response.json()
    assert value["initial_capital"] is None
    assert value["roi_pct"] is None
    assert value["account_capital"]["metrics"]["profit_on_baseline_pct"] == 4.5
    assert value["account_capital"]["metrics"]["return_from"].startswith(now.date().isoformat())


@pytest.mark.asyncio
async def test_native_import_restores_only_the_certified_capital_scope(runtime):  # noqa: F811
    from ohlryn.application.live.capital import capital_evidence_digest
    from ohlryn.application.live.trade_store import SqliteTradeStore
    from tests.test_server_console import fill_trade

    path, root, now = runtime
    await publish_market(root, now)
    await fill_trade(root, now, close=True)
    writer = SqliteTradeStore(root / "trades.db")
    for strategy_id, amount in ((None, 1000), ("fixture", 400)):
        evidence = {
            "runtime_identity": "fixture-runtime",
            "exchange": "fixture",
            "amount": amount,
            "currency": "USDT",
            "effective_at": (now - timedelta(days=1)).isoformat(),
            "history_scope": "full_history",
            "source_reference": "fixture-opening-ledger",
            **({"strategy_id": strategy_id} if strategy_id else {}),
        }
        evidence["evidence_sha256"] = capital_evidence_digest(evidence)
        await writer.import_capital_evidence(
            evidence,
            runtime_identity="fixture-runtime",
            exchange="fixture",
            currency="USDT",
            strategy_ids={"fixture"},
            earliest_trade_at=now - timedelta(hours=2),
            now=now,
        )
    writer.close()
    # 조회가 원장을 건드리지 않는다는 성질은 그대로다. 파일이 바뀌었을 뿐이다.
    before = (root / "trades.db").read_bytes()
    async with client_for(path) as client:
        whole = (await client.get("/api/v1/console/performance")).json()
        selected = (await client.get("/api/v1/console/performance?strategy_id=fixture")).json()
        pair = (await client.get("/api/v1/console/performance?pair=BTC/USDT:USDT")).json()
    assert whole["initial_capital"] == 1000
    assert whole["roi_pct"] == 2
    assert whole["account_capital"]["basis"]["certification"] == "operator_attested"
    assert selected["initial_capital"] == 400
    assert selected["roi_pct"] == 5
    assert "account_capital" not in selected
    assert pair["initial_capital"] is None and pair["roi_pct"] is None
    assert before == (root / "trades.db").read_bytes()

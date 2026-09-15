"""The v1 server exposes one isolated bot runtime through read-only endpoints."""

import asyncio
import base64
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from ohlryn.application.live.observation import RunCounters, RuntimeObservationRecorder
from ohlryn.application.live.safety import UNINITIALIZED_INCIDENT_ID, FileSafetyRepository
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.server import create_app
from ohlryn.server.dto import SnapshotDTO

_REPOSITORY = Path(__file__).parents[1]


def _auth_subprotocol(token: str) -> str:
    encoded = base64.urlsafe_b64encode(token.encode()).decode().rstrip("=")
    return f"ohlryn.auth.{encoded}"


def test_single_bot_server_is_addressed_by_its_endpoint_url(tmp_path) -> None:
    client = TestClient(create_app("canary", tmp_path / "runtime"))

    response = client.get("/api/v1/snapshot")

    assert response.status_code == 200
    assert response.json()["runtime_id"] == "canary"
    assert client.get("/api/v1/runtimes/canary/snapshot").status_code == 404


def test_monitor_auth_requires_the_same_bearer_token_before_endpoint_access(tmp_path) -> None:
    token = "monitor-access-token-for-tests-32"
    client = TestClient(create_app("canary", tmp_path / "private-runtime", access_token=token))

    missing = client.get("/api/v1/snapshot")
    wrong = client.get(
        "/api/v1/snapshot",
        headers={"Authorization": "Bearer wrong-token"},
    )
    correct = client.get(
        "/api/v1/snapshot",
        headers={"Authorization": f"Bearer {token}"},
    )

    assert missing.status_code == 401
    assert wrong.status_code == 401
    assert missing.json() == wrong.json() == {"detail": "authentication required"}
    assert missing.headers["www-authenticate"] == "Bearer"
    assert correct.status_code == 200
    assert token not in missing.text
    assert token not in wrong.text


def test_explicit_browser_origin_can_preflight_and_read_an_authenticated_endpoint(
    tmp_path,
) -> None:
    token = "monitor-access-token-for-tests-32"
    origin = "http://127.0.0.1:5173"
    client = TestClient(
        create_app(
            "canary",
            tmp_path / "private-runtime",
            access_token=token,
            allowed_origins=[origin],
        )
    )

    preflight = client.options(
        "/api/v1/snapshot",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "Authorization",
        },
    )
    response = client.get(
        "/api/v1/snapshot",
        headers={
            "Origin": origin,
            "Authorization": f"Bearer {token}",
        },
    )

    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == origin
    assert "authorization" in preflight.headers["access-control-allow-headers"].casefold()
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == origin


def test_unlisted_browser_origin_receives_no_cross_origin_read_permission(tmp_path) -> None:
    token = "monitor-access-token-for-tests-32"
    client = TestClient(
        create_app(
            "canary",
            tmp_path / "private-runtime",
            access_token=token,
            allowed_origins=["http://127.0.0.1:5173"],
        )
    )

    preflight = client.options(
        "/api/v1/snapshot",
        headers={
            "Origin": "https://unlisted.example.test",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "Authorization",
        },
    )
    response = client.get(
        "/api/v1/snapshot",
        headers={
            "Origin": "https://unlisted.example.test",
            "Authorization": f"Bearer {token}",
        },
    )

    assert preflight.status_code == 400
    assert "access-control-allow-origin" not in preflight.headers
    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers


@pytest.mark.parametrize(
    "origin",
    [
        "*",
        "null",
        "file:///private/monitor",
        "https://user:password@monitor.example.test",
        "https://monitor.example.test/path",
        "https://monitor.example.test?query=secret",
        "https://monitor.example.test#fragment",
    ],
)
def test_browser_origin_allowlist_refuses_values_that_are_not_http_origins(
    tmp_path,
    origin: str,
) -> None:
    with pytest.raises(ValueError, match="browser origin"):
        create_app("canary", tmp_path / "runtime", allowed_origins=[origin])


def test_monitor_auth_rejects_websocket_before_sending_a_snapshot(tmp_path) -> None:
    token = "monitor-access-token-for-tests-32"
    client = TestClient(create_app("canary", tmp_path / "private-runtime", access_token=token))

    for protocols in (None, ["ohlryn.monitor.v1", _auth_subprotocol("wrong-token")]):
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect(
                "/api/v1/ws",
                subprotocols=protocols,
            ):
                pass
        assert closed.value.code == 4401
        assert closed.value.reason == "authentication required"

    with client.websocket_connect(
        "/api/v1/ws",
        subprotocols=["ohlryn.monitor.v1", _auth_subprotocol(token)],
    ) as websocket:
        assert websocket.accepted_subprotocol == "ohlryn.monitor.v1"
        assert websocket.receive_json()["type"] == "snapshot"


def test_websocket_requires_an_allowlisted_browser_origin_without_blocking_non_browser_clients(
    tmp_path,
) -> None:
    token = "monitor-access-token-for-tests-32"
    origin = "http://127.0.0.1:5173"
    client = TestClient(
        create_app(
            "canary",
            tmp_path / "private-runtime",
            access_token=token,
            allowed_origins=[origin],
        )
    )
    protocols = ["ohlryn.monitor.v1", _auth_subprotocol(token)]

    with client.websocket_connect(
        "/api/v1/ws",
        subprotocols=protocols,
        headers={"Origin": origin},
    ) as websocket:
        assert websocket.receive_json()["type"] == "snapshot"

    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect(
            "/api/v1/ws",
            subprotocols=protocols,
            headers={"Origin": "https://unlisted.example.test"},
        ):
            pass
    assert closed.value.code == 4403
    assert closed.value.reason == "origin not allowed"

    with client.websocket_connect("/api/v1/ws", subprotocols=protocols) as websocket:
        assert websocket.receive_json()["type"] == "snapshot"


def test_websocket_same_origin_fallback_does_not_accept_a_different_browser_port(
    tmp_path,
) -> None:
    client = TestClient(create_app("canary", tmp_path / "runtime"))

    with client.websocket_connect(
        "/api/v1/ws",
        headers={"Origin": "http://testserver"},
    ) as websocket:
        assert websocket.receive_json()["type"] == "snapshot"

    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect(
            "/api/v1/ws",
            headers={"Origin": "http://testserver:9999"},
        ):
            pass
    assert closed.value.code == 4403


@pytest.mark.parametrize("token", ["too-short", "not safe even when it is long enough"])
def test_monitor_auth_refuses_weak_or_header_unsafe_server_tokens(
    tmp_path,
    token: str,
) -> None:
    with pytest.raises(ValueError, match="monitor access token"):
        create_app("canary", tmp_path / "runtime", access_token=token)


def test_rest_snapshot_preserves_application_availability_and_hides_the_path(tmp_path) -> None:
    runtime = tmp_path / "private-account-name"
    app = create_app("canary", runtime)

    response = TestClient(app).get("/api/v1/snapshot")

    assert response.status_code == 200
    payload = response.json()
    assert payload["api_version"] == "v1"
    assert payload["runtime_id"] == "canary"
    assert payload["revision"] == "unavailable:runtime-missing"
    for name in ("process", "orders", "strategies", "evidence"):
        assert payload[name] == {
            "availability": "unavailable",
            "reason": "runtime-missing",
            "value": None,
        }
    assert payload["safety"] == {
        "artifact_status": "missing",
        "schema_version": None,
        "revision": 0,
        "state": "entry-halted",
        "incident_id": "uninitialized",
        "occurred_at": None,
        "trigger": "initialization-required",
        "source": "safety-control",
        "reason": "safety state is not initialized",
        "exposure_allowed": False,
    }
    assert str(tmp_path) not in response.text
    assert "private-account-name" not in response.text


def test_runtime_registration_rejects_path_like_ids_and_requests_cannot_supply_paths(
    tmp_path,
) -> None:
    with pytest.raises(ValueError, match="runtime id"):
        create_app("../account", tmp_path)

    client = TestClient(create_app("canary", tmp_path / "runtime"))
    response = client.get(
        "/api/v1/snapshot",
        params={"path": "/etc/passwd", "account_id": "private-account"},
    )

    assert response.status_code == 200
    assert client.get("/api/v1/runtimes/not-registered/snapshot").status_code == 404
    assert "/etc/passwd" not in response.text
    assert "private-account" not in response.text


def test_server_rejects_non_finite_poll_intervals(tmp_path) -> None:
    with pytest.raises(ValueError, match="poll interval"):
        create_app("canary", tmp_path, poll_interval_seconds=float("nan"))


def test_performance_is_a_registered_runtime_read_model_with_explicit_availability(
    tmp_path,
) -> None:
    runtime = tmp_path / "private-runtime"
    runtime.mkdir()
    client = TestClient(create_app("canary", runtime))

    missing = client.get("/api/v1/performance")

    assert missing.status_code == 200
    assert missing.json() == {
        "availability": "unknown",
        "reason": "artifact-not-recorded",
        "value": None,
    }
    store = SqliteTradeStore(runtime / "trades.db")
    store.close()

    available = client.get("/api/v1/performance")

    assert available.status_code == 200
    assert available.json()["value"]["closed_trade_count"] == 0
    assert available.json()["value"]["net_realized_pnl"] == {
        "availability": "available",
        "reason": None,
        "value": 0.0,
    }
    assert "private-runtime" not in available.text
    assert client.get("/api/v1/runtimes/missing/performance").status_code == 404
    assert client.post("/api/v1/performance").status_code == 405


def test_diagnostics_projects_only_public_event_fields_for_a_registered_runtime(
    tmp_path,
) -> None:
    runtime = tmp_path / "private-runtime"
    runtime.mkdir()
    event = {
        "event_id": "event-1",
        "kind": "fill_applied",
        "severity": "info",
        "client_order_id": "client-1",
        "order_id": "venue-1",
        "symbol": "BTC/USDT:USDT",
        "occurred_at": "2026-08-01T00:00:00+00:00",
        "status": "filled",
        "strategy_id": "momentum",
        "fill_quantity": 0.25,
        "fill_price": 60_000.0,
        "raw_venue_payload": {"api_key": "must-not-leak"},
    }
    (runtime / "events.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")
    client = TestClient(create_app("canary", runtime))

    response = client.get(
        "/api/v1/diagnostics",
        params={"limit": 1, "level": "info"},
    )

    assert response.status_code == 200
    assert response.json()["value"]["total_events"] == 1
    assert response.json()["value"]["events"][0]["instrument_id"] == "BTC/USDT:USDT"
    assert response.json()["value"]["next_cursor"] is None
    assert "must-not-leak" not in response.text
    assert client.get("/api/v1/runtimes/missing/diagnostics").status_code == 404
    assert client.post("/api/v1/diagnostics").status_code == 405


def test_market_projection_exposes_account_and_candles_without_runtime_paths(tmp_path) -> None:
    runtime = tmp_path / "private-runtime"
    runtime.mkdir()
    (runtime / "monitor.json").write_text(
        json.dumps(
            {
                "version": 1,
                "captured_at": "2026-08-28T12:00:00+00:00",
                "account": {
                    "availability": "available",
                    "reason": None,
                    "value": {
                        "currency": "USDT",
                        "baseline_at": "2026-08-01T12:00:00+00:00",
                        "baseline_equity": 10000,
                        "total_equity": 10250,
                        "wallet_balance": 10000,
                        "free": 8000,
                        "used": 2000,
                        "unrealized_pnl": 250,
                    },
                },
                "cash_flows": {
                    "availability": "available",
                    "reason": None,
                    "value": {
                        "observed_from": "2026-07-29T12:00:00+00:00",
                        "observed_to": "2026-08-28T12:00:00+00:00",
                        "flows": [
                            {
                                "event_id": "transfer-1",
                                "kind": "deposit",
                                "amount": 500,
                                "asset": "USDT",
                                "event_time": "2026-08-27T12:00:00+00:00",
                            }
                        ],
                    },
                },
                "strategies": {
                    "availability": "available",
                    "reason": None,
                    "value": [
                        {
                            "strategy_id": "momentum",
                            "primary_timeframe": "1h",
                            "capital_weight": 0.5,
                            "universe_snapshot_identity": None,
                            "instruments": [
                                {
                                    "instrument_id": "BTC/USDT:USDT",
                                    "current_price": {
                                        "availability": "available",
                                        "reason": None,
                                        "value": 60100,
                                    },
                                    "candles": [
                                        {
                                            "open_time": "2026-08-28T11:00:00+00:00",
                                            "open": 59500,
                                            "high": 60200,
                                            "low": 59000,
                                            "close": 60000,
                                            "volume": 25,
                                        }
                                    ],
                                }
                            ],
                        }
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    client = TestClient(create_app("canary", runtime))

    response = client.get("/api/v1/market")

    assert response.status_code == 200
    assert response.json()["value"]["account"]["value"]["total_equity"] == 10250
    assert response.json()["value"]["cash_flows"]["value"]["flows"][0]["kind"] == "deposit"
    assert (
        response.json()["value"]["strategies"]["value"][0]["instruments"][0]["current_price"][
            "value"
        ]
        == 60100
    )
    assert "private-runtime" not in response.text
    assert client.get("/api/v1/runtimes/missing/market").status_code == 404
    assert client.post("/api/v1/market").status_code == 405


def test_legacy_runtime_path_websocket_is_not_exposed(tmp_path) -> None:
    client = TestClient(create_app("canary", tmp_path / "private-runtime"))

    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect("/api/v1/runtimes/not-registered/ws"):
            pass

    assert "private-runtime" not in closed.value.reason


def test_websocket_starts_with_the_rest_revision_then_sends_a_revision_delta(tmp_path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    recorder = RuntimeObservationRecorder(runtime, run_id="ws-run")
    at = datetime.now(UTC)
    asyncio.run(recorder.started(at=at, orders_enabled=False, tick_interval_seconds=5))
    asyncio.run(recorder.running(at=at))
    client = TestClient(create_app("canary", runtime, poll_interval_seconds=0.001))

    with client.websocket_connect("/api/v1/ws") as websocket:
        initial = websocket.receive_json()
        assert initial["type"] == "snapshot"
        assert initial["snapshot"]["revision"] == "ws-run:2"

        asyncio.run(recorder.tick_started(at=at))
        asyncio.run(
            recorder.tick_completed(
                at=at,
                counters=RunCounters(refused=1, limit_breaches=2),
            )
        )
        deltas = [websocket.receive_json()]
        if deltas[-1]["revision"] != "ws-run:4":
            deltas.append(websocket.receive_json())

    delta = deltas[-1]
    assert delta["type"] == "delta"
    assert delta["runtime_id"] == "canary"
    assert delta["revision"] == "ws-run:4"
    assert deltas[0]["from_revision"] == "ws-run:2"
    assert all(
        deltas[index]["from_revision"] == deltas[index - 1]["revision"]
        for index in range(1, len(deltas))
    )
    assert {"process", "evidence"} <= set(delta["changes"])
    assert delta["changes"]["process"]["reason"] is None
    assert delta["changes"]["evidence"]["value"]["refused"] == 1
    assert delta["changes"]["evidence"]["value"]["limit_breaches"] == 2


def test_safety_incident_changes_the_v1_revision_without_adding_a_write_route(tmp_path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    recorder = RuntimeObservationRecorder(runtime, run_id="safety-run")
    at = datetime(2026, 8, 27, 5, 30, tzinfo=UTC)
    asyncio.run(recorder.started(at=at, orders_enabled=True, tick_interval_seconds=5))
    asyncio.run(recorder.running(at=at))
    safety = FileSafetyRepository(runtime)
    asyncio.run(safety.rearm(UNINITIALIZED_INCIDENT_ID))
    client = TestClient(create_app("canary", runtime))

    running = client.get("/api/v1/snapshot").json()
    asyncio.run(
        safety.halt(
            trigger="manual",
            source="operator-cli",
            reason="operator drill",
            occurred_at=at,
        )
    )
    halted = client.get("/api/v1/snapshot").json()

    assert running["safety"]["state"] == "running"
    assert halted["safety"]["state"] == "entry-halted"
    assert halted["safety"]["reason"] == "operator drill"
    assert running["revision"] != halted["revision"]
    assert client.post("/api/v1/safety/halt").status_code == 404


def test_rest_ignores_secret_like_fields_that_are_not_in_the_public_read_model(tmp_path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    at = datetime(2026, 8, 27, 5, 30, tzinfo=UTC)
    recorder = RuntimeObservationRecorder(runtime, run_id="public-run")
    asyncio.run(recorder.started(at=at, orders_enabled=False, tick_interval_seconds=5))
    asyncio.run(recorder.running(at=at))
    document = json.loads((runtime / "observation.json").read_text(encoding="utf-8"))
    document.update(
        credential="secret-value",
        account_id="private-account",
        private_strategy_config={"threshold": 17},
        raw_venue_payload={"api_key": "also-secret"},
    )
    (runtime / "observation.json").write_text(json.dumps(document), encoding="utf-8")

    response = TestClient(create_app("canary", runtime)).get("/api/v1/snapshot")

    assert response.status_code == 200
    assert response.json()["process"]["value"]["status"] == "running"
    for secret in ("secret-value", "private-account", "threshold", "also-secret"):
        assert secret not in response.text


def test_live_runner_imports_without_loading_the_optional_server_stack() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import ohlryn.application.live.runner; "
            "assert 'ohlryn.server' not in sys.modules; assert 'fastapi' not in sys.modules",
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr


def test_server_module_documents_a_local_only_registered_runtime_command() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "ohlryn.server", "--help"],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0
    assert "--runtime ID=PATH" in result.stdout
    assert "--host HOST" in result.stdout
    assert "--auth-token-env" in result.stdout
    assert "--allow-origin" in result.stdout


def test_server_cli_refuses_an_unauthenticated_non_loopback_bind(
    monkeypatch,
    capsys,
) -> None:
    from ohlryn.server import __main__ as server_main

    monkeypatch.setattr(server_main.uvicorn, "run", lambda *args, **kwargs: None)

    with pytest.raises(SystemExit):
        server_main.main(["--runtime", "canary=/tmp/runtime", "--host", "0.0.0.0"])

    assert "non-loopback" in capsys.readouterr().err


def test_server_cli_refuses_registering_multiple_bot_runtimes(
    monkeypatch,
    capsys,
) -> None:
    from ohlryn.server import __main__ as server_main

    monkeypatch.setattr(server_main.uvicorn, "run", lambda *args, **kwargs: None)

    with pytest.raises(SystemExit):
        server_main.main(
            [
                "--runtime",
                "bot-a=/tmp/bot-a",
                "--runtime",
                "bot-b=/tmp/bot-b",
            ]
        )

    assert "exactly one" in capsys.readouterr().err


def test_server_cli_reads_monitor_auth_from_the_named_environment_variable(
    monkeypatch,
) -> None:
    from ohlryn.server import __main__ as server_main

    calls: list[tuple[object, str, int]] = []
    monkeypatch.setenv("TEST_OHLRYN_MONITOR_TOKEN", "monitor-access-token-for-tests-32")
    monkeypatch.setattr(
        server_main.uvicorn,
        "run",
        lambda app, *, host, port: calls.append((app, host, port)),
    )

    result = server_main.main(
        [
            "--runtime",
            "canary=/tmp/runtime",
            "--host",
            "0.0.0.0",
            "--auth-token-env",
            "TEST_OHLRYN_MONITOR_TOKEN",
        ]
    )

    assert result == 0
    assert len(calls) == 1
    assert calls[0][1:] == ("0.0.0.0", 8000)


def test_server_cli_allows_the_named_web_ui_origins_to_read_the_bot_endpoint(
    monkeypatch,
) -> None:
    from ohlryn.server import __main__ as server_main

    apps: list[object] = []
    monkeypatch.setattr(
        server_main.uvicorn,
        "run",
        lambda app, *, host, port: apps.append(app),
    )

    result = server_main.main(
        [
            "--runtime",
            "canary=/tmp/runtime",
            "--allow-origin",
            "http://127.0.0.1:5173",
            "--allow-origin",
            "http://localhost:5173",
        ]
    )

    assert result == 0
    assert len(apps) == 1
    response = TestClient(apps[0]).options(
        "/api/v1/snapshot",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "Authorization",
        },
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"


def test_server_cli_reports_an_invalid_browser_origin_as_a_usage_error(
    monkeypatch,
    capsys,
) -> None:
    from ohlryn.server import __main__ as server_main

    monkeypatch.setattr(server_main.uvicorn, "run", lambda *args, **kwargs: None)

    with pytest.raises(SystemExit) as stopped:
        server_main.main(
            [
                "--runtime",
                "canary=/tmp/runtime",
                "--allow-origin",
                "*",
            ]
        )

    assert stopped.value.code == 2
    assert "browser origin" in capsys.readouterr().err


def test_published_v1_fixture_is_valid_and_contains_no_private_surface() -> None:
    fixture = _REPOSITORY / "docs" / "examples" / "live-observation-v1.json"

    snapshot = SnapshotDTO.model_validate_json(fixture.read_text(encoding="utf-8"))
    payload = snapshot.model_dump(mode="json")

    assert snapshot.api_version == "v1"
    assert snapshot.strategies.value is not None
    assert snapshot.strategies.value[0].trades[0].actual_fee.reason == ("actual-fee-not-recorded")
    forbidden = {
        "path",
        "credential",
        "credentials",
        "account_id",
        "raw_venue_payload",
        "private_strategy_config",
    }

    def keys(value: object) -> set[str]:
        if isinstance(value, dict):
            return set(value) | {nested for child in value.values() for nested in keys(child)}
        if isinstance(value, list):
            return {nested for child in value for nested in keys(child)}
        return set()

    assert keys(payload).isdisjoint(forbidden)


def test_v1_snapshot_dto_refuses_another_api_version() -> None:
    fixture = _REPOSITORY / "docs" / "examples" / "live-observation-v1.json"
    document = json.loads(fixture.read_text(encoding="utf-8"))
    document["api_version"] = "v2"

    with pytest.raises(ValueError, match="api_version"):
        SnapshotDTO.model_validate(document)


def test_v1_snapshot_dto_refuses_fields_outside_the_public_contract() -> None:
    fixture = _REPOSITORY / "docs" / "examples" / "live-observation-v1.json"
    document = json.loads(fixture.read_text(encoding="utf-8"))
    document["account_id"] = "must-not-be-accepted"

    with pytest.raises(ValueError, match="account_id"):
        SnapshotDTO.model_validate(document)


def test_a_run_hosting_this_server_is_read_instead_of_the_files_it_writes(tmp_path) -> None:
    """run이 자기 상태를 넘기면 API는 그 파일이 아니라 그 run을 읽는다.

    관측 문서를 깨뜨려 두 경로를 갈라놓는다. 파일을 읽는 앱은 할 말이 없어지고,
    run을 읽는 앱은 그대로 답한다 -- 그것이 "네이티브 API는 파일 리더를 쓰지
    않는다"의 관측 가능한 형태다.
    """

    from ohlryn.application.live.observation import (
        RuntimeObservationReader,
        RuntimeObservationRecorder,
    )

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    at = datetime(2026, 9, 15, 5, 30, tzinfo=UTC)
    recorder = RuntimeObservationRecorder(runtime, run_id="hosted")
    asyncio.run(recorder.started(at=at, orders_enabled=True, tick_interval_seconds=5))
    asyncio.run(recorder.running(at=at))
    asyncio.run(recorder.tick_started(at=at))
    (runtime / "observation.json").write_text("{ not json", encoding="utf-8")

    hosted = TestClient(
        create_app(
            "canary",
            runtime,
            observations=RuntimeObservationReader(
                runtime, recorded=recorder.observation, orders=lambda: ()
            ),
        )
    ).get("/api/v1/snapshot")
    from_files = TestClient(create_app("canary", runtime)).get("/api/v1/snapshot")

    assert hosted.status_code == 200
    payload = hosted.json()
    assert payload["process"]["value"]["status"] == "updating"
    assert payload["orders"] == {"availability": "available", "reason": None, "value": []}
    assert payload["evidence"]["availability"] == "available"

    assert from_files.json()["orders"] == {
        "availability": "unavailable",
        "reason": "artifact-corrupt",
        "value": None,
    }

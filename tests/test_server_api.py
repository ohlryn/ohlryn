"""The v1 server exposes one isolated bot runtime through read-only endpoints."""

import asyncio
import base64
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from _hosted_observation import hosted_app
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from ohlryn.application.live.monitoring import (
    AccountCashFlowHistory,
    AccountCashFlowObservation,
    AccountMonitorObservation,
    InstrumentMonitorObservation,
    MonitorCandle,
    RuntimeMonitorSnapshot,
    StrategyMonitorObservation,
)
from ohlryn.application.live.observation import (
    Availability,
    ObservationValue,
    RunCounters,
    RuntimeObservationRecorder,
)
from ohlryn.application.live.safety import UNINITIALIZED_INCIDENT_ID, LedgerSafetyRepository
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.server.dto import SnapshotDTO

_REPOSITORY = Path(__file__).parents[1]


def _auth_subprotocol(token: str) -> str:
    encoded = base64.urlsafe_b64encode(token.encode()).decode().rstrip("=")
    return f"ohlryn.auth.{encoded}"


def test_single_bot_server_is_addressed_by_its_endpoint_url(tmp_path) -> None:
    client = TestClient(hosted_app("canary", tmp_path / "runtime"))

    response = client.get("/api/v1/snapshot")

    assert response.status_code == 200
    assert response.json()["runtime_id"] == "canary"
    assert client.get("/api/v1/runtimes/canary/snapshot").status_code == 404


def test_monitor_auth_requires_the_same_bearer_token_before_endpoint_access(tmp_path) -> None:
    token = "monitor-access-token-for-tests-32"
    client = TestClient(hosted_app("canary", tmp_path / "private-runtime", access_token=token))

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
        hosted_app(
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
        hosted_app(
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
        hosted_app("canary", tmp_path / "runtime", allowed_origins=[origin])


def test_monitor_auth_rejects_websocket_before_sending_a_snapshot(tmp_path) -> None:
    token = "monitor-access-token-for-tests-32"
    client = TestClient(hosted_app("canary", tmp_path / "private-runtime", access_token=token))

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
        hosted_app(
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
    client = TestClient(hosted_app("canary", tmp_path / "runtime"))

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
        hosted_app("canary", tmp_path / "runtime", access_token=token)


def test_rest_snapshot_preserves_application_availability_and_hides_the_path(tmp_path) -> None:
    runtime = tmp_path / "private-account-name"
    app = hosted_app("canary", runtime)

    response = TestClient(app).get("/api/v1/snapshot")

    assert response.status_code == 200
    payload = response.json()
    assert payload["api_version"] == "v1"
    assert payload["runtime_id"] == "canary"
    assert payload["revision"] == "unavailable:observation-not-recorded"
    for name in ("process", "orders", "strategies", "evidence"):
        assert payload[name] == {
            "availability": "unknown",
            "reason": "observation-not-recorded",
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
        hosted_app("../account", tmp_path)

    client = TestClient(hosted_app("canary", tmp_path / "runtime"))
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
        hosted_app("canary", tmp_path, poll_interval_seconds=float("nan"))


def test_performance_is_a_registered_runtime_read_model_with_explicit_availability(
    tmp_path,
) -> None:
    runtime = tmp_path / "private-runtime"
    runtime.mkdir()
    client = TestClient(hosted_app("canary", runtime))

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


def test_market_projection_exposes_account_and_candles_without_runtime_paths(tmp_path) -> None:
    runtime = tmp_path / "private-runtime"
    runtime.mkdir()
    at = datetime(2026, 8, 28, 12, tzinfo=UTC)
    captured = RuntimeMonitorSnapshot(
        captured_at=at,
        account=ObservationValue(
            Availability.AVAILABLE,
            AccountMonitorObservation(
                currency="USDT",
                baseline_at=datetime(2026, 8, 1, 12, tzinfo=UTC),
                baseline_equity=10_000,
                total_equity=10_250,
                wallet_balance=10_000,
                free=8_000,
                used=2_000,
                unrealized_pnl=250,
            ),
        ),
        cash_flows=ObservationValue(
            Availability.AVAILABLE,
            AccountCashFlowHistory(
                observed_from=datetime(2026, 7, 29, 12, tzinfo=UTC),
                observed_to=at,
                flows=(
                    AccountCashFlowObservation(
                        event_id="transfer-1",
                        kind="deposit",
                        amount=500,
                        asset="USDT",
                        event_time=datetime(2026, 8, 27, 12, tzinfo=UTC),
                    ),
                ),
            ),
        ),
        strategies=ObservationValue(
            Availability.AVAILABLE,
            (
                StrategyMonitorObservation(
                    strategy_id="momentum",
                    primary_timeframe="1h",
                    capital_weight=0.5,
                    universe_snapshot_identity=None,
                    instruments=(
                        InstrumentMonitorObservation(
                            instrument_id="BTC/USDT:USDT",
                            current_price=ObservationValue(Availability.AVAILABLE, 60_100),
                            candles=(
                                MonitorCandle(
                                    open_time=datetime(2026, 8, 28, 11, tzinfo=UTC),
                                    open=59_500,
                                    high=60_200,
                                    low=59_000,
                                    close=60_000,
                                    volume=25,
                                ),
                            ),
                        ),
                    ),
                ),
            ),
        ),
    )
    client = TestClient(hosted_app("canary", runtime, market=captured))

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


def test_a_run_that_has_not_captured_a_market_yet_says_so(tmp_path) -> None:
    client = TestClient(hosted_app("canary", tmp_path / "runtime"))

    response = client.get("/api/v1/market")

    assert response.status_code == 200
    assert response.json() == {
        "availability": "unknown",
        "reason": "observation-not-recorded",
        "value": None,
    }


def test_legacy_runtime_path_websocket_is_not_exposed(tmp_path) -> None:
    client = TestClient(hosted_app("canary", tmp_path / "private-runtime"))

    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect("/api/v1/runtimes/not-registered/ws"):
            pass

    assert "private-runtime" not in closed.value.reason


def test_websocket_starts_with_the_rest_revision_then_sends_a_revision_delta(tmp_path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    recorder = RuntimeObservationRecorder(run_id="ws-run")
    at = datetime.now(UTC)
    asyncio.run(recorder.started(at=at, orders_enabled=False, tick_interval_seconds=5))
    asyncio.run(recorder.running(at=at))
    client = TestClient(
        hosted_app("canary", runtime, recorder=recorder, poll_interval_seconds=0.001)
    )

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
    recorder = RuntimeObservationRecorder(run_id="safety-run")
    at = datetime(2026, 8, 27, 5, 30, tzinfo=UTC)
    asyncio.run(recorder.started(at=at, orders_enabled=True, tick_interval_seconds=5))
    asyncio.run(recorder.running(at=at))
    safety = LedgerSafetyRepository(runtime)
    asyncio.run(safety.rearm(UNINITIALIZED_INCIDENT_ID))
    client = TestClient(hosted_app("canary", runtime, recorder=recorder))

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

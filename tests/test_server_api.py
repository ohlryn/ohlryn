"""The v1 server exposes registered observation snapshots and nothing else."""

import asyncio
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
from ohlryn.server import create_app
from ohlryn.server.dto import SnapshotDTO

_REPOSITORY = Path(__file__).parents[1]


def test_rest_snapshot_preserves_application_availability_and_hides_the_path(tmp_path) -> None:
    runtime = tmp_path / "private-account-name"
    app = create_app({"canary": runtime})

    response = TestClient(app).get("/api/v1/runtimes/canary/snapshot")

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
        create_app({"../account": tmp_path})

    client = TestClient(create_app({"canary": tmp_path / "runtime"}))
    response = client.get(
        "/api/v1/runtimes/not-registered/snapshot",
        params={"path": "/etc/passwd", "account_id": "private-account"},
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "runtime is not registered"}
    assert "/etc/passwd" not in response.text
    assert "private-account" not in response.text


def test_server_rejects_non_finite_poll_intervals(tmp_path) -> None:
    with pytest.raises(ValueError, match="poll interval"):
        create_app({"canary": tmp_path}, poll_interval_seconds=float("nan"))


def test_unregistered_websocket_closes_without_disclosing_registration(tmp_path) -> None:
    client = TestClient(create_app({"canary": tmp_path / "private-runtime"}))

    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect("/api/v1/runtimes/not-registered/ws"):
            pass

    assert closed.value.code == 4404
    assert closed.value.reason == "runtime is not registered"
    assert "private-runtime" not in closed.value.reason


def test_websocket_starts_with_the_rest_revision_then_sends_a_revision_delta(tmp_path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    recorder = RuntimeObservationRecorder(runtime, run_id="ws-run")
    at = datetime(2026, 8, 27, 5, 30, tzinfo=UTC)
    asyncio.run(recorder.started(at=at, orders_enabled=False, tick_interval_seconds=5))
    asyncio.run(recorder.running(at=at))
    client = TestClient(create_app({"canary": runtime}, poll_interval_seconds=0.001))

    with client.websocket_connect("/api/v1/runtimes/canary/ws") as websocket:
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
    client = TestClient(create_app({"canary": runtime}))

    running = client.get("/api/v1/runtimes/canary/snapshot").json()
    asyncio.run(
        safety.halt(
            trigger="manual",
            source="operator-cli",
            reason="operator drill",
            occurred_at=at,
        )
    )
    halted = client.get("/api/v1/runtimes/canary/snapshot").json()

    assert running["safety"]["state"] == "running"
    assert halted["safety"]["state"] == "entry-halted"
    assert halted["safety"]["reason"] == "operator drill"
    assert running["revision"] != halted["revision"]
    assert client.post("/api/v1/runtimes/canary/safety/halt").status_code == 404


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

    response = TestClient(create_app({"canary": runtime})).get("/api/v1/runtimes/canary/snapshot")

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

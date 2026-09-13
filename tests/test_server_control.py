"""A monitor credential cannot acquire the explicit operator write capability."""

import pytest
from fastapi.testclient import TestClient
from test_server_basic_auth import basic

from ohlryn.server import create_app

TOKEN = "monitor-access-token-for-tests-32"


def client_for(tmp_path, **kwargs):
    return TestClient(
        create_app(
            "bot",
            tmp_path / "runtime",
            basic_username="operator",
            basic_password="fixture:password",
            access_token=TOKEN,
            control_directory=tmp_path / "control",
            allowed_origins=["http://localhost:5173"],
            **kwargs,
        )
    )


def test_command_requires_explicit_control_opt_in_and_basic_pair(tmp_path):
    client = TestClient(
        create_app("bot", tmp_path, basic_username="operator", basic_password="fixture:password")
    )
    assert (
        client.post(
            "/api/v1/commands", headers=basic(), json={"request_id": "x", "action": "stop"}
        ).status_code
        == 404
    )
    with pytest.raises(ValueError, match="Basic"):
        create_app(
            "bot", tmp_path / "runtime", access_token=TOKEN, control_directory=tmp_path / "control"
        )
    assert not (tmp_path / "control").exists()


def test_basic_commands_have_durable_receipts_and_bearer_remains_read_only(tmp_path):
    client = client_for(tmp_path)
    body = {"request_id": "x", "action": "stop"}
    bearer = {"Authorization": f"Bearer {TOKEN}"}
    assert client.post("/api/v1/commands", headers=bearer, json=body).status_code == 403
    assert client.post("/api/v1/commands", json=body).status_code == 401
    receipt = client.post("/api/v1/commands", headers=basic(), json=body)
    assert receipt.status_code == 202 and receipt.json()["status"] == "queued"
    replay = client.post("/api/v1/commands", headers=basic(), json=body)
    assert replay.status_code == 200 and replay.json() == receipt.json()
    assert client.get("/api/v1/commands/x", headers=bearer).json() == receipt.json()
    assert client.get("/api/v1/commands/missing", headers=basic()).status_code == 404
    assert (
        client.post(
            "/api/v1/commands", headers=basic(), json={**body, "action": "start"}
        ).status_code
        == 409
    )
    assert client.get("/api/v1/control/status", headers=basic()).json()["paused"] is False
    assert not (tmp_path / "runtime").exists()


def test_cross_origin_commands_require_exact_origin_and_json(tmp_path):
    client = client_for(tmp_path)
    body = {"request_id": "x", "action": "stop"}
    for origin in ("http://evil.invalid", "http://localhost:5174", "null"):
        assert (
            client.post(
                "/api/v1/commands", headers={**basic(), "Origin": origin}, json=body
            ).status_code
            == 403
        )
    accepted = client.post(
        "/api/v1/commands", headers={**basic(), "Origin": "http://localhost:5173"}, json=body
    )
    assert accepted.status_code == 202
    assert accepted.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert (
        client.post(
            "/api/v1/commands", headers=basic(), content='{"request_id":"form","action":"stop"}'
        ).status_code
        == 415
    )
    assert (
        client.post(
            "/api/v1/commands", headers={**basic(), "Content-Type": "application/json"}, content="{"
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/commands",
            headers=basic(),
            json={"request_id": "unsafe", "action": "stop", "runtime_path": "/other"},
        ).status_code
        == 422
    )
    preflight = client.options(
        "/api/v1/commands",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "Authorization, Content-Type",
        },
    )
    assert preflight.status_code == 200


def test_huge_numeric_payload_and_oversized_body_are_refused(tmp_path):
    client = client_for(tmp_path)
    assert (
        client.post(
            "/api/v1/commands",
            headers=basic(),
            json={
                "request_id": "huge",
                "action": "manual_add",
                "instrument_id": "BTC/USDT:USDT",
                "stake_amount": 10**400,
            },
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/commands",
            headers={**basic(), "Content-Type": "application/json"},
            content=" " * 16385,
        ).status_code
        == 413
    )


async def test_http_receipt_runs_real_canonical_cancel_and_deferred_close(tmp_path):
    from test_live_decrease_admission import PAIR, _order
    from test_live_operator_control import setup_control

    from ohlryn.live import OrderStatus
    from ohlryn.models.trade import OrderType

    store, ledger, venue, coordinator, admission, context, inbox, control = await setup_control(
        tmp_path
    )
    client = client_for(tmp_path)
    try:
        response = client.post(
            "/api/v1/commands", headers=basic(), json={"request_id": "http-stop", "action": "stop"}
        )
        assert response.json()["status"] == "queued"
        await control.consume(context)
        assert client.get("/api/v1/control/status", headers=basic()).json()["paused"] is True
        assert (
            client.get("/api/v1/commands/http-stop", headers=basic()).json()["status"]
            == "completed"
        )
        response = client.post(
            "/api/v1/commands",
            headers=basic(),
            json={"request_id": "http-close", "action": "close_position", "instrument_id": PAIR},
        )
        assert response.status_code == 202
        await control.consume(context)
        receipt = client.get("/api/v1/commands/http-close", headers=basic()).json()
        assert receipt["result"]["outcomes"][0]["status"] == "deferred"
        assert venue.cancelled == ["venue-1"]
        assert ledger.position(PAIR, "strategy-a").current_amount == 1
        await coordinator.on_exchange_update(_order(status=OrderStatus.CANCELED, executed=0))
        assert await admission.on_projection(PAIR) == 1
        client_id = receipt["result"]["outcomes"][0]["client_order_id"]
        await coordinator.on_exchange_update(
            _order(
                client_order_id=client_id,
                order_id="venue-2",
                order_type=OrderType.MARKET,
                status=OrderStatus.FILLED,
                executed=1,
            )
        )
        assert ledger.position(PAIR, "strategy-a") is None
        assert len(venue.created) == 2
        # Replayed HTTP request does not become another close after fill.
        assert (
            client.post(
                "/api/v1/commands",
                headers=basic(),
                json={
                    "request_id": "http-close",
                    "action": "close_position",
                    "instrument_id": PAIR,
                },
            ).status_code
            == 200
        )
        await control.consume(context)
        assert len(venue.created) == 2
    finally:
        client.close()
        store.close()


def test_evidence_body_limit_and_public_runtime_identity(tmp_path):
    client = client_for(tmp_path)
    state = client.get("/api/v1/control/status", headers=basic()).json()
    assert len(state["runtime_identity"]) == 64
    command = {
        "request_id": "evidence",
        "action": "import_capital_baseline",
        "evidence": {"source_reference": "x" * 20000},
    }
    assert client.post("/api/v1/commands", headers=basic(), json=command).status_code == 202
    command["evidence"]["source_reference"] = "x" * 1048576
    assert client.post("/api/v1/commands", headers=basic(), json=command).status_code == 413
    body = '{"request_id":"normal","action":"stop"}' + " " * 20000
    assert (
        client.post(
            "/api/v1/commands",
            headers={**basic(), "Content-Type": "application/json"},
            content=body,
        ).status_code
        == 413
    )

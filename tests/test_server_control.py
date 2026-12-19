"""A monitor credential reads; an operator credential commands."""

from _hosted_observation import basic, hosted_app
from fastapi.testclient import TestClient

TOKEN = "monitor-access-token-for-tests-32"


def client_for(tmp_path, **kwargs):
    return TestClient(
        hosted_app(
            "bot",
            tmp_path / "runtime",
            basic_username="operator",
            basic_password="fixture:password",
            access_token=TOKEN,
            allowed_origins=["http://localhost:5173"],
            **kwargs,
        )
    )


def test_a_bearer_only_deployment_cannot_be_commanded(tmp_path):
    """Basic 자격증명이 운영자의 신원이다. Bearer는 읽기 전용이다.

    별도 opt-in 플래그는 두지 않는다 — 기존 UI가 조회에도 같은 Basic 쌍으로
    로그인하므로 그 플래그는 로그인하는 모든 배포에서 참이어야 했고, 항상 참인
    스위치는 틀릴 수만 있는 스위치다.
    """
    commandable = TestClient(
        hosted_app("bot", tmp_path, basic_username="operator", basic_password="fixture:password")
    )
    assert (
        commandable.post(
            "/api/v1/commands", headers=basic(), json={"request_id": "x", "action": "stop"}
        ).status_code
        == 202
    )

    read_only = TestClient(hosted_app("bot", tmp_path / "readonly", access_token=TOKEN))
    assert (
        read_only.post(
            "/api/v1/commands",
            headers={"Authorization": f"Bearer {TOKEN}"},
            json={"request_id": "x", "action": "stop"},
        ).status_code
        == 404
    )
    # 조회만 하는 배포는 인박스를 만들지도 않는다.
    assert not (tmp_path / "readonly" / "trades.db").exists()


def test_basic_commands_have_durable_receipts_and_bearer_remains_read_only(tmp_path):
    client = client_for(tmp_path)
    body = {"request_id": "x", "action": "stop"}
    bearer = {"Authorization": f"Bearer {TOKEN}"}
    assert client.post("/api/v1/commands", headers=bearer, json=body).status_code == 403
    assert client.post("/api/v1/commands", json=body).status_code == 401
    receipt = client.post("/api/v1/commands", headers=basic(), json=body)
    # Pausing needs nothing a tick holds, so the request itself carries it out.
    assert receipt.status_code == 202 and receipt.json()["status"] == "completed"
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
    assert client.get("/api/v1/control/status", headers=basic()).json()["paused"] is True
    # 인박스는 그 명령이 만들 주문과 같은 파일에 있다. 별도 commands.db는 없다.
    assert (tmp_path / "runtime" / "trades.db").exists()
    assert not list((tmp_path / "runtime").glob("commands.db"))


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
    """The request carries the command out through the bot's own order interface.

    No tick reads the inbox: the receipt the request returns is the outcome.
    """

    import httpx
    from _control_fixtures import PAIR, setup_control, venue_order

    from ohlryn.live import OrderStatus
    from ohlryn.models.trade import OrderType

    store, ledger, venue, coordinator, admission, context, inbox, control = await setup_control(
        tmp_path
    )

    async def carry_out(request_id):
        await control.execute(request_id, context)

    app = hosted_app(
        "bot",
        tmp_path / "runtime",
        basic_username="operator",
        basic_password="fixture:password",
        access_token=TOKEN,
        operator_commands=carry_out,
    )
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://bot")
    try:
        response = await client.post(
            "/api/v1/commands", headers=basic(), json={"request_id": "http-stop", "action": "stop"}
        )
        assert response.json()["status"] == "completed"
        assert (await client.get("/api/v1/control/status", headers=basic())).json()["paused"]

        # A close takes risk off, so a paused bot still carries it out.
        response = await client.post(
            "/api/v1/commands",
            headers=basic(),
            json={"request_id": "http-close", "action": "close_position", "instrument_id": PAIR},
        )
        assert response.status_code == 202
        receipt = response.json()
        assert receipt["result"]["outcomes"][0]["status"] == "deferred"
        assert venue.cancelled == ["venue-1"]
        assert ledger.position(PAIR, "strategy-a").current_amount == 1
        await coordinator.on_exchange_update(venue_order(status=OrderStatus.CANCELED, executed=0))
        assert await admission.on_projection(PAIR) == 1
        client_id = receipt["result"]["outcomes"][0]["client_order_id"]
        await coordinator.on_exchange_update(
            venue_order(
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
        replay = await client.post(
            "/api/v1/commands",
            headers=basic(),
            json={"request_id": "http-close", "action": "close_position", "instrument_id": PAIR},
        )
        assert replay.status_code == 200
        assert len(venue.created) == 2
    finally:
        await client.aclose()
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


def test_a_pause_takes_effect_when_it_is_accepted_not_on_the_next_tick(tmp_path):
    """No run is ticking here at all, and the pause still holds once the request returns.

    The command is written to the inbox first and carried out from it, so it
    is as durable as before; what changed is only that it no longer waits up to
    a tick interval -- two, when a tick overran -- for the loop to read it.
    """

    client = client_for(tmp_path)

    stopped = client.post(
        "/api/v1/commands", headers=basic(), json={"request_id": "s", "action": "stop"}
    )
    paused = client.get("/api/v1/control/status", headers=basic()).json()["paused"]
    started = client.post(
        "/api/v1/commands", headers=basic(), json={"request_id": "r", "action": "start"}
    )

    assert stopped.json()["result"]["paused"] is True
    assert paused is True
    assert started.json()["status"] == "completed"
    assert client.get("/api/v1/control/status", headers=basic()).json()["paused"] is False


def test_an_order_command_with_no_bot_to_carry_it_out_is_refused(tmp_path):
    """An API serving no running bot refuses an order at once rather than holding it.

    Held, it would be sent whenever a bot next opened this inbox -- minutes or
    hours after the operator asked, which is not what they asked for. A pause
    needs no bot and still applies.
    """

    client = client_for(tmp_path)

    receipt = client.post(
        "/api/v1/commands",
        headers=basic(),
        json={"request_id": "c", "action": "cancel_order", "client_order_id": "ohg_x"},
    )
    client.post("/api/v1/commands", headers=basic(), json={"request_id": "s", "action": "stop"})

    assert receipt.json()["status"] == "rejected"
    assert receipt.json()["error"]["code"] == "bot_not_running"
    assert client.get("/api/v1/control/status", headers=basic()).json()["paused"] is True


def test_a_pause_the_inbox_is_too_busy_to_apply_now_is_left_for_the_run(tmp_path, monkeypatch):
    """The request still answers, with the receipt as it stands; the next tick applies it."""

    import sqlite3

    from ohlryn.application.live.control import ControlStore

    def busy(self):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(ControlStore, "drain_lifecycle", busy)
    client = client_for(tmp_path)

    response = client.post(
        "/api/v1/commands", headers=basic(), json={"request_id": "s", "action": "stop"}
    )

    assert response.status_code == 202
    assert response.json()["status"] == "queued"


def test_a_pause_done_before_the_inbox_got_busy_reads_as_done(tmp_path, monkeypatch):
    """The receipt says what happened, not what the error suggests."""

    import sqlite3

    from ohlryn.application.live.control import ControlStore

    real = ControlStore._apply_next_lifecycle
    calls = []

    def first_then_busy(self):
        calls.append(None)
        if len(calls) > 1:
            raise sqlite3.OperationalError("database is locked")
        return real(self)

    monkeypatch.setattr(ControlStore, "_apply_next_lifecycle", first_then_busy)
    client = client_for(tmp_path)

    response = client.post(
        "/api/v1/commands", headers=basic(), json={"request_id": "s", "action": "stop"}
    )

    assert response.json()["status"] == "completed"


def test_api_trace_separates_http_and_command_results(tmp_path):
    from ohlryn.live.trace import TraceStage, trace_run

    app = client_for(tmp_path).app

    @app.get("/api/v1/fixture/{key}")
    async def fixture(key: str):
        if key == "unavailable":
            from ohlryn.server.console.router import _unavailable

            raise _unavailable("market", "runtime-stale")
        raise RuntimeError(key)

    records = []
    with trace_run(records.append), TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/api/v1/commands/private-key").status_code == 401
        assert client.get("/api/v1/snapshot", headers=basic()).status_code == 200
        assert client.get("/api/v1/fixture/unavailable", headers=basic()).status_code == 503
        assert client.get("/api/v1/fixture/private-key", headers=basic()).status_code == 500
        assert (
            client.post(
                "/api/v1/commands",
                headers=basic(),
                json={"request_id": "private-key", "action": "stop"},
            ).status_code
            == 202
        )

    requests = [row for row in records if row["stage"] == TraceStage.HTTP_REQUEST]
    assert [row["attributes"]["http.response.status_code"] for row in requests] == [
        401,
        200,
        503,
        500,
        202,
    ]
    assert requests[0]["attributes"]["http.route"] == "/api/v1/commands/{request_id}"
    assert requests[2]["attributes"]["ohlryn.api.unavailable_reason"] == "runtime-stale"
    assert requests[3]["attributes"]["http.response.started"] == 0
    receipt = next(row for row in records if row["stage"] == TraceStage.API_COMMAND)
    assert receipt["attributes"]["ohlryn.command.status"] == "completed"
    assert receipt["parent_span_id"] == requests[-1]["span_id"]
    assert "private-key" not in repr(records)

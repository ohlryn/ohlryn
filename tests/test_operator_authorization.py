import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from test_server_basic_auth import basic

from ohlryn.server import create_app, require_operator


def app_for(tmp_path, enabled):
    app = create_app(
        "bot",
        tmp_path,
        basic_username="operator",
        basic_password="fixture:password",
        access_token="monitor-access-token-for-tests-32",
        operator_writes_enabled=enabled,
        allowed_origins=["http://localhost:5173"],
    )

    @app.post("/api/v1/addon", dependencies=[Depends(require_operator)])
    async def post():
        return {"ok": True}

    @app.delete("/api/v1/addon", dependencies=[Depends(require_operator)])
    async def delete():
        return {"ok": True}

    return TestClient(app)


def test_addon_operator_dependency_requires_optin_basic_origin_and_json(tmp_path):
    denied = app_for(tmp_path, False)
    assert denied.post("/api/v1/addon", headers=basic(), json={}).status_code == 403
    client = app_for(tmp_path, True)
    assert (
        client.post(
            "/api/v1/addon",
            headers={"Authorization": "Bearer monitor-access-token-for-tests-32"},
            json={},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/addon", headers={**basic(), "Origin": "http://evil.invalid"}, json={}
        ).status_code
        == 403
    )
    assert client.post("/api/v1/addon", headers=basic(), content="{}").status_code == 415
    assert (
        client.post(
            "/api/v1/addon", headers={**basic(), "Origin": "http://localhost:5173"}, json={}
        ).status_code
        == 200
    )
    assert client.delete("/api/v1/addon", headers=basic()).status_code == 200
    assert (
        client.request("DELETE", "/api/v1/addon", headers=basic(), content="{}").status_code == 415
    )
    assert (
        client.options(
            "/api/v1/addon",
            headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "DELETE"},
        ).status_code
        == 200
    )


def test_operator_optin_requires_basic_credentials(tmp_path):
    with pytest.raises(ValueError, match="Basic"):
        create_app("bot", tmp_path, operator_writes_enabled=True)

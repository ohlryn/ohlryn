import pytest
from _hosted_observation import hosted_app
from fastapi import Depends
from fastapi.testclient import TestClient
from test_server_basic_auth import basic

from ohlryn.server import require_operator


def app_for(tmp_path, *, credentials=True):
    app = hosted_app(
        "bot",
        tmp_path,
        basic_username="operator" if credentials else None,
        basic_password="fixture:password" if credentials else None,
        access_token="monitor-access-token-for-tests-32",
        allowed_origins=["http://localhost:5173"],
    )

    @app.post("/api/v1/addon", dependencies=[Depends(require_operator)])
    async def post():
        return {"ok": True}

    @app.delete("/api/v1/addon", dependencies=[Depends(require_operator)])
    async def delete():
        return {"ok": True}

    return TestClient(app)


def test_addon_operator_dependency_requires_basic_origin_and_json(tmp_path):
    # 자격증명을 선언하지 않은 배포에는 운영자가 없다. Basic 헤더를 지어내도
    # 대조할 상대가 없으므로 인증 단계에서 거부된다 — 권한 이전에 신원이 없다.
    denied = app_for(tmp_path / "readonly", credentials=False)
    assert denied.post("/api/v1/addon", headers=basic(), json={}).status_code == 401
    client = app_for(tmp_path)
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


def test_writes_asked_for_outright_must_still_name_who_is_asking(tmp_path):
    """제어는 자격증명을 따라가지만, 명시적으로 요청한 쓰기는 여전히 신원을 요구한다."""
    with pytest.raises(ValueError, match="Basic"):
        hosted_app("bot", tmp_path, operator_writes_enabled=True)

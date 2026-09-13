"""Explicit Basic credentials authorize observation without enabling controls."""

import base64

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from ohlryn.server import create_app


def basic(username="operator", password="fixture:password"):
    encoded = base64.b64encode(f"{username}:{password}".encode()).decode()
    return {"Authorization": f"Basic {encoded}"}


def test_basic_credentials_authorize_read_only_api_alongside_bearer(tmp_path):
    token = "monitor-access-token-for-tests-32"
    client = TestClient(
        create_app(
            "canary",
            tmp_path,
            access_token=token,
            basic_username="operator",
            basic_password="fixture:password",
        )
    )
    assert client.get("/api/v1/snapshot", headers=basic()).status_code == 200
    assert (
        client.get("/api/v1/snapshot", headers={"Authorization": f"Bearer {token}"}).status_code
        == 200
    )
    for headers in ({}, basic(password="wrong"), basic(username="wrong")):
        refused = client.get("/api/v1/snapshot", headers=headers)
        assert refused.status_code == 401
        assert refused.json() == {"detail": "authentication required"}
        assert "Basic" in refused.headers["www-authenticate"]
        assert "Bearer" in refused.headers["www-authenticate"]
        assert "fixture:password" not in refused.text
    assert client.post("/api/v1/snapshot", headers=basic()).status_code == 405
    assert (
        client.post("/api/v1/control", headers=basic(), json={"action": "start"}).status_code == 404
    )


@pytest.mark.parametrize(
    "username,password",
    [
        (None, "secret"),
        ("operator", None),
        ("", "secret"),
        ("operator", ""),
        ("a:b", "secret"),
        ("operator", "secret\n"),
    ],
)
def test_partial_or_invalid_basic_configuration_is_refused_without_echo(
    tmp_path, username, password
):
    with pytest.raises(ValueError, match="Basic authentication") as caught:
        create_app("canary", tmp_path, basic_username=username, basic_password=password)
    assert "secret" not in str(caught.value)


@pytest.mark.parametrize(
    "authorization",
    [
        "Basic !!!",
        "Basic bm9jb2xvbg==",
        "Basic /zpw",
        "Digest anything",
        "Basic",
        "Basic b3BlcmF0b3I6\n",
        "Basic b3BlcmF0b3I6cGFzcwo=",
    ],
)
def test_malformed_basic_headers_are_unauthorized(tmp_path, authorization):
    client = TestClient(
        create_app("canary", tmp_path, basic_username="operator", basic_password="secret")
    )
    assert (
        client.get("/api/v1/snapshot", headers={"Authorization": authorization}).status_code == 401
    )


def test_utf8_basic_credentials_and_password_colons_are_supported(tmp_path):
    client = TestClient(
        create_app("canary", tmp_path, basic_username="운영자", basic_password="암호:é")
    )
    assert client.get("/api/v1/snapshot", headers=basic("운영자", "암호:é")).status_code == 200


def test_basic_only_also_protects_websocket_and_does_not_change_bearer_subprotocol(tmp_path):
    token = "monitor-access-token-for-tests-32"
    for bearer in (None, token):
        client = TestClient(
            create_app(
                "canary",
                tmp_path,
                access_token=bearer,
                basic_username="operator",
                basic_password="fixture:password",
            )
        )
        with pytest.raises(WebSocketDisconnect) as caught:
            with client.websocket_connect("/api/v1/ws"):
                pass
        assert caught.value.code == 4401
        with client.websocket_connect("/api/v1/ws", headers=basic()) as socket:
            assert socket.receive_json()["type"] == "snapshot"
        if bearer:
            auth = "ohlryn.auth." + base64.urlsafe_b64encode(token.encode()).decode().rstrip("=")
            with client.websocket_connect(
                "/api/v1/ws", subprotocols=["ohlryn.monitor.v1", auth]
            ) as socket:
                assert socket.accepted_subprotocol == "ohlryn.monitor.v1"
                assert socket.receive_json()["type"] == "snapshot"


def test_cli_explicit_basic_env_pair_supports_non_loopback_and_exact_localhost_origin(
    tmp_path, monkeypatch
):
    from ohlryn.server import __main__ as server_main

    apps = []
    monkeypatch.setenv("FIXTURE_USERNAME", "operator")
    monkeypatch.setenv("FIXTURE_PASSWORD", "fixture:password")
    monkeypatch.setattr(server_main.uvicorn, "run", lambda app, **kwargs: apps.append(app))
    assert (
        server_main.main(
            [
                "--runtime",
                f"canary={tmp_path}",
                "--host",
                "0.0.0.0",
                "--auth-username-env",
                "FIXTURE_USERNAME",
                "--auth-password-env",
                "FIXTURE_PASSWORD",
                "--allow-origin",
                "http://localhost:5173",
            ]
        )
        == 0
    )
    client = TestClient(apps[0])
    preflight = client.options(
        "/api/v1/snapshot",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "Authorization",
        },
    )
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == "http://localhost:5173"
    response = client.get(
        "/api/v1/snapshot", headers={**basic(), "Origin": "http://localhost:5173"}
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert (
        "access-control-allow-origin"
        not in client.get(
            "/api/v1/snapshot", headers={**basic(), "Origin": "http://localhost:5174"}
        ).headers
    )


@pytest.mark.parametrize(
    "options,missing_env",
    [
        (["--auth-username-env", "FIXTURE_USERNAME"], None),
        (["--auth-password-env", "FIXTURE_PASSWORD"], None),
        (
            ["--auth-username-env", "FIXTURE_USERNAME", "--auth-password-env", "FIXTURE_PASSWORD"],
            "FIXTURE_PASSWORD",
        ),
        (
            ["--auth-username-env", "FIXTURE_USERNAME", "--auth-password-env", "FIXTURE_PASSWORD"],
            "FIXTURE_USERNAME",
        ),
    ],
)
def test_cli_partial_basic_configuration_refuses_even_with_valid_bearer(
    tmp_path, monkeypatch, capsys, options, missing_env
):
    from ohlryn.server import __main__ as server_main

    monkeypatch.setenv("FIXTURE_USERNAME", "operator")
    monkeypatch.setenv("FIXTURE_PASSWORD", "private-password")
    monkeypatch.setenv("FIXTURE_TOKEN", "monitor-access-token-for-tests-32")
    if missing_env:
        monkeypatch.delenv(missing_env)
    monkeypatch.setattr(
        server_main.uvicorn,
        "run",
        lambda *args, **kwargs: pytest.fail("invalid auth must not start"),
    )
    with pytest.raises(SystemExit):
        server_main.main(
            ["--runtime", f"canary={tmp_path}", "--auth-token-env", "FIXTURE_TOKEN", *options]
        )
    assert "private-password" not in capsys.readouterr().err


def test_cli_never_uses_ambient_legacy_password_without_explicit_configuration(
    tmp_path, monkeypatch
):
    from ohlryn.server import __main__ as server_main

    monkeypatch.setenv("WEB_USERNAME", "ambient-user")
    monkeypatch.setenv("WEB_PASSWORD", "ambient-password")
    apps = []
    monkeypatch.setattr(server_main.uvicorn, "run", lambda app, **kwargs: apps.append(app))
    assert server_main.main(["--runtime", f"canary={tmp_path}"]) == 0
    assert apps[0].state.monitor_auth_enabled is False
    assert TestClient(apps[0]).get("/api/v1/snapshot").status_code == 200


def test_wrong_username_does_not_skip_password_digest_comparison(monkeypatch):
    from ohlryn.server import auth

    comparisons = []
    compare = auth.hmac.compare_digest

    def recorded(left, right):
        comparisons.append((len(left), len(right)))
        return compare(left, right)

    monkeypatch.setattr(auth.hmac, "compare_digest", recorded)
    assert not auth.basic_is_authorized(
        basic(username="wrong")["Authorization"], "operator", "fixture:password"
    )
    assert comparisons == [(32, 32), (32, 32)]


def test_basic_scheme_is_case_insensitive_and_accepts_multiple_separator_spaces(tmp_path):
    client = TestClient(
        create_app("canary", tmp_path, basic_username="operator", basic_password="fixture:password")
    )
    encoded = basic()["Authorization"].split(" ", 1)[1]
    assert (
        client.get("/api/v1/snapshot", headers={"Authorization": f"bAsIc   {encoded}"}).status_code
        == 200
    )

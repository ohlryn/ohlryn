"""``ohlryn reference refresh``: one bot's reference, run from its own release.

Deploy's reference timer runs this command. Its exit status is the only thing
the service manager sees, and its log lines are the only record in the journal,
so both are pinned here. ``refresh_bot`` itself is replaced: what it computes
is covered by the producer's own tests.
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from ohlryn.application.root import OHLRYN_ROOT_ENV
from ohlryn.cli import main


@pytest.fixture(autouse=True)
def _remove_cli_logging_handler_after_test():
    from ohlryn.application.live.runtime_logs import OWNED

    yield
    logger = logging.getLogger("ohlryn")
    for handler in [item for item in logger.handlers if getattr(item, OWNED, False)]:
        logger.removeHandler(handler)


def _document(tmp_path: Path) -> Path:
    path = tmp_path / "release" / "payload" / "bot.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        '// a bot document\n{"strategies": [{"id": "alpha"}, {"id": "beta"}]}\n',
        encoding="utf-8",
    )
    return path


def _result(strategy_id: str, *, success: bool, state: str, reason: str = "", warnings: tuple = ()):
    from ohlryn.application.reference.producer import ReferenceRefreshResult

    return ReferenceRefreshResult(
        "bot-a", strategy_id, state, reason, success, 0.0, warnings=warnings
    )


def _fake_refresh(monkeypatch: pytest.MonkeyPatch, results=(), error: Exception | None = None):
    calls: list[dict] = []

    def refresh_bot(document, runtime_id, reference_dir, **kwargs):
        calls.append(
            {
                "document": document,
                "runtime_id": runtime_id,
                "reference_dir": reference_dir,
                **kwargs,
            }
        )
        if error is not None:
            raise error
        for result in results:
            kwargs["result_sink"](result)
        return {result.strategy_id: result.success for result in results}

    monkeypatch.setattr("ohlryn.application.reference.producer.refresh_bot", refresh_bot)
    return calls


def _refresh(config: Path, *extra: str) -> int:
    return main(["reference", "refresh", "--config", str(config), "--bot", "bot-a", *extra])


def test_refresh_writes_under_the_root_by_runtime_id_and_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "server-root"
    monkeypatch.setenv(OHLRYN_ROOT_ENV, str(root))
    config = _document(tmp_path)
    calls = _fake_refresh(
        monkeypatch,
        [
            _result("alpha", success=True, state="refreshed"),
            _result("beta", success=True, state="skipped", reason="not due"),
        ],
    )

    with caplog.at_level(logging.INFO, logger="ohlryn.reference"):
        assert _refresh(config) == 0

    (call,) = calls
    assert call["document"] == {"strategies": [{"id": "alpha"}, {"id": "beta"}]}
    assert call["runtime_id"] == "bot-a"
    assert call["reference_dir"] == root / "reference" / "bot-a"
    assert call["reference_dir"].is_dir()
    assert call["data_directory"] == root / "data"
    assert call["config_root"] == config.parent
    messages = [record.getMessage() for record in caplog.records]
    assert "reference bot-a/alpha: refreshed" in messages
    assert "reference bot-a/beta: skipped (not due)" in messages
    assert "reference refresh completed for bot-a: alpha=refreshed, beta=skipped" in messages


def test_root_flag_overrides_ohlryn_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(OHLRYN_ROOT_ENV, str(tmp_path / "ignored"))
    calls = _fake_refresh(monkeypatch, [_result("alpha", success=True, state="refreshed")])

    assert _refresh(_document(tmp_path), "--root", str(tmp_path / "stated")) == 0

    assert calls[0]["reference_dir"] == tmp_path / "stated" / "reference" / "bot-a"
    assert calls[0]["data_directory"] == tmp_path / "stated" / "data"


def test_any_failed_strategy_fails_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(OHLRYN_ROOT_ENV, str(tmp_path / "root"))
    _fake_refresh(
        monkeypatch,
        [
            _result("alpha", success=True, state="refreshed"),
            _result("beta", success=False, state="failed", reason="no candles"),
        ],
    )

    with caplog.at_level(logging.INFO, logger="ohlryn.reference"):
        assert _refresh(_document(tmp_path)) == 1

    errors = [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]
    assert errors == [
        "reference bot-a/beta: failed (no candles)",
        "reference refresh failed for bot-a: beta",
    ]


def test_a_refresh_that_raises_fails_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(OHLRYN_ROOT_ENV, str(tmp_path / "root"))
    _fake_refresh(monkeypatch, error=RuntimeError("exchange unreachable"))

    with caplog.at_level(logging.INFO, logger="ohlryn.reference"):
        assert _refresh(_document(tmp_path)) == 1

    assert "reference refresh failed for bot-a: exchange unreachable" in caplog.messages


def test_nothing_to_refresh_is_still_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(OHLRYN_ROOT_ENV, str(tmp_path / "root"))
    _fake_refresh(monkeypatch, [])

    with caplog.at_level(logging.INFO, logger="ohlryn.reference"):
        assert _refresh(_document(tmp_path)) == 0

    assert "reference refresh for bot-a: nothing to refresh" in caplog.messages


def test_an_unreadable_document_fails_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(OHLRYN_ROOT_ENV, str(tmp_path / "root"))
    calls = _fake_refresh(monkeypatch, [])

    with caplog.at_level(logging.INFO, logger="ohlryn.reference"):
        assert _refresh(tmp_path / "missing.json") == 1

    assert calls == []
    assert any("reference refresh failed for bot-a" in message for message in caplog.messages)


def test_the_monitor_reads_references_where_the_refresh_writes_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ohlryn.application.live.deploy import ServingSettings
    from ohlryn.server.deployment import serving_attachment

    root = tmp_path / "server-root"
    monkeypatch.setenv(OHLRYN_ROOT_ENV, str(root))
    captured: dict = {}

    def create_app(serving_id, runtime_directory, **kwargs):
        captured.update(kwargs, serving_id=serving_id)
        return object()

    monkeypatch.setattr("ohlryn.server.app.create_app", create_app)
    serving = ServingSettings(
        id="bot-a",
        host="127.0.0.1",
        port=8015,
        allow_origins=("http://127.0.0.1:5173",),
        token_env=None,
        username_env=None,
        password_env=None,
        operator_writes=False,
    )
    config = SimpleNamespace(
        runtime=SimpleNamespace(directory=tmp_path / "runtime"),
        config_path=tmp_path / "bot.json",
        live_path=None,
        workspace=None,
    )
    application = SimpleNamespace(
        observations=None,
        market=None,
        operator_document=None,
        analyzed_rows=None,
        operator_command=None,
        manual_market=lambda: None,
    )

    serving_attachment(serving, config)(application)  # type: ignore[arg-type]

    assert captured["reference_directory"] == root / "reference" / "bot-a"


def test_local_generated_bot_monitor_reads_namespaced_reference_outside_project_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ohlryn.application.live.deploy import ServingSettings
    from ohlryn.server.deployment import serving_attachment

    monkeypatch.delenv(OHLRYN_ROOT_ENV, raising=False)
    storage = tmp_path / "storage"
    bot_directory = storage / ".ohlryn/bots/bot-a"
    bot_directory.mkdir(parents=True)
    bot_config = bot_directory / "bot-a.json"
    bot_config.write_text("{}")
    captured: dict = {}

    def create_app(serving_id, runtime_directory, **kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr("ohlryn.server.app.create_app", create_app)
    serving = ServingSettings(
        id="bot-a",
        host="127.0.0.1",
        port=8015,
        allow_origins=("http://127.0.0.1:5173",),
        token_env=None,
        username_env=None,
        password_env=None,
        operator_writes=False,
    )
    config = SimpleNamespace(
        runtime=SimpleNamespace(directory=bot_directory),
        config_path=bot_config,
        live_path=None,
        workspace=None,
    )
    application = SimpleNamespace(
        observations=None,
        market=None,
        operator_document=None,
        analyzed_rows=None,
        operator_command=None,
        manual_market=lambda: None,
    )

    serving_attachment(serving, config)(application)  # type: ignore[arg-type]

    assert captured["reference_directory"] == storage / ".ohlryn/reference/bot-a"


def test_a_refresh_that_went_on_without_its_vendor_succeeds_and_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(OHLRYN_ROOT_ENV, str(tmp_path / "root"))
    warning = "vendor refresh: eodhd refused; the broker filled from the vendor history"
    _fake_refresh(
        monkeypatch, [_result("alpha", success=True, state="refreshed", warnings=(warning,))]
    )

    with caplog.at_level(logging.INFO, logger="ohlryn.reference"):
        assert _refresh(_document(tmp_path)) == 0

    warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warned == [f"reference bot-a/alpha: {warning}"]

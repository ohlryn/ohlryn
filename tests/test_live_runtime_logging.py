"""What a live run's own log carries, and what it must never carry.

The contract moved here from the host that used to own it: the engine writes the
file now, because the two facts the log needs -- which directory outlives
releases and which values are this run's credentials -- are facts only the engine
holds. A bot started without a host would otherwise keep no log and print its
keys into the journal, and the second of those is not a choice.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from _bot_configs import bot, write_bot

from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.runtime_logs import (
    RUNTIME_LOG_NAME,
    configure_runtime_logging,
)

_SECRET = "super-secret-key"
_TOKEN = "telegram-bot-token"


@pytest.fixture
def restore_logging():
    """Put every logger this test touched back, so one test cannot bleed into another."""

    root = logging.getLogger()
    named = logging.getLogger("ohlryn")
    before = list(root.handlers), root.level, list(named.handlers), named.level
    yield
    for handler in list(root.handlers):
        if handler not in before[0]:
            handler.close()
            root.removeHandler(handler)
    root.setLevel(before[1])
    for handler in list(named.handlers):
        if handler not in before[2]:
            named.removeHandler(handler)
    named.setLevel(before[3])


def _configured(tmp_path: Path, monkeypatch, **document) -> Path:
    """One resolved run with its credentials in the environment, logging installed."""

    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", _SECRET)
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "other-secret")
    config = load_live_run_config(write_bot(tmp_path, bot(**document) if document else None))
    configure_runtime_logging(config, level="INFO")
    return config.runtime.directory / RUNTIME_LOG_NAME


def _flushed(path: Path) -> str:
    for handler in logging.getLogger().handlers:
        handler.flush()
    return path.read_text(encoding="utf-8")


def test_the_run_writes_its_own_log_beside_the_state_it_keeps(
    tmp_path: Path, monkeypatch, restore_logging
) -> None:
    """파일 위치는 런타임 디렉터리다 -- 릴리스마다 바뀌는 코드 옆이 아니다."""

    log_file = _configured(tmp_path, monkeypatch)
    logging.getLogger("fixture").info("started")

    assert log_file == tmp_path / "runtime" / RUNTIME_LOG_NAME
    assert "started" in _flushed(log_file)


def test_the_credentials_this_run_was_handed_never_reach_the_log(
    tmp_path: Path, monkeypatch, restore_logging
) -> None:
    """설정이 이름을 말하고, 이 모듈이 값을 찾는다 -- 호출자가 목록을 모으지 않는다.

    호출자가 비밀 목록을 조립해야 했다면 불완전하게 조립할 수도 있었다.
    """

    log_file = _configured(tmp_path, monkeypatch)
    logging.getLogger("fixture").info(f"connecting with {_SECRET} and api_key=other")

    written = _flushed(log_file)
    assert _SECRET not in written
    assert "other-secret" not in written
    assert "api_key=[REDACTED]" in written


def test_a_notifier_token_is_a_credential_too(tmp_path: Path, monkeypatch, restore_logging) -> None:
    """텔레그램 토큰도 계좌 키와 같은 등급이다 -- 새면 남이 봇 대신 말한다."""

    monkeypatch.setenv("OHLRYN_TELEGRAM_TOKEN", _TOKEN)
    monkeypatch.setenv("OHLRYN_TELEGRAM_CHAT", "chat")
    monkeypatch.setenv("OHLRYN_TELEGRAM_SERVER", "server")
    log_file = _configured(
        tmp_path,
        monkeypatch,
        runtime={
            "directory": "runtime",
            "tick_interval_seconds": 0.001,
            "orders": "disabled",
            "notifier": {
                "type": "telegram",
                "token_env": "OHLRYN_TELEGRAM_TOKEN",
                "chat_id_env": "OHLRYN_TELEGRAM_CHAT",
                "server_name_env": "OHLRYN_TELEGRAM_SERVER",
            },
        },
    )
    logging.getLogger("fixture").info(f"notify via {_TOKEN}")

    assert _TOKEN not in _flushed(log_file)


def test_an_exception_is_cleaned_too(tmp_path: Path, monkeypatch, restore_logging) -> None:
    """traceback 텍스트는 포맷된 뒤에야 존재한다 -- 그래서 포맷 시점에 지운다."""

    log_file = _configured(tmp_path, monkeypatch)
    try:
        raise RuntimeError(f"failed with {_SECRET}")
    except RuntimeError:
        logging.getLogger("fixture").exception("call failed")

    assert _SECRET not in _flushed(log_file)


def test_configuring_twice_does_not_write_every_line_twice(
    tmp_path: Path, monkeypatch, restore_logging
) -> None:
    """두 번 세우면 한 줄이 두 번 찍힌다 -- 일을 두 번 한 것처럼 읽힌다."""

    log_file = _configured(tmp_path, monkeypatch)
    config = load_live_run_config(write_bot(tmp_path))
    configure_runtime_logging(config, level="INFO")
    logging.getLogger("fixture").info("once")

    assert _flushed(log_file).count("once") == 1


def test_handlers_installed_by_something_else_are_left_alone(
    tmp_path: Path, monkeypatch, restore_logging
) -> None:
    """자기가 세운 것만 치운다 -- 남의 핸들러를 걷어내면 그쪽 로그가 조용히 사라진다."""

    other = logging.StreamHandler()
    logging.getLogger().addHandler(other)
    try:
        _configured(tmp_path, monkeypatch)
        config = load_live_run_config(write_bot(tmp_path))
        configure_runtime_logging(config, level="INFO")
        assert other in logging.getLogger().handlers
    finally:
        logging.getLogger().removeHandler(other)


def test_the_cli_narration_is_taken_over_rather_than_doubled(
    tmp_path: Path, monkeypatch, restore_logging, capsys
) -> None:
    """CLI 는 설정을 읽기 전에 서술을 시작한다 -- 그걸 남겨두면 모든 줄이 두 번이다.

    같은 표식을 공유해서 인수이지 두 번째 사본이 아니게 만든다.
    """

    from ohlryn.cli import _route_diagnostics_to_stderr

    _route_diagnostics_to_stderr()
    log_file = _configured(tmp_path, monkeypatch)
    capsys.readouterr()
    logging.getLogger("ohlryn.fixture").info("narrated")

    assert not logging.getLogger("ohlryn").handlers
    assert capsys.readouterr().err.count("narrated") == 1
    assert _flushed(log_file).count("narrated") == 1


def test_the_level_asked_for_is_the_level_that_applies(
    tmp_path: Path, monkeypatch, restore_logging
) -> None:
    """CLI 가 ohlryn 로거에 INFO 를 걸어두면 WARNING 을 요청해도 INFO 가 남는다.

    설정이 동작하지 않는 것과 같으므로, 그 로거의 레벨을 되돌린다.
    """

    from ohlryn.cli import _route_diagnostics_to_stderr

    _route_diagnostics_to_stderr()
    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", _SECRET)
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "other-secret")
    config = load_live_run_config(write_bot(tmp_path))
    configure_runtime_logging(config, level="WARNING")
    log_file = config.runtime.directory / RUNTIME_LOG_NAME

    logging.getLogger("ohlryn.fixture").info("quiet")
    logging.getLogger("ohlryn.fixture").warning("loud")

    written = _flushed(log_file)
    assert "quiet" not in written
    assert "loud" in written


def test_embedding_the_runner_does_not_take_over_the_host_logging(
    tmp_path: Path, monkeypatch, restore_logging
) -> None:
    """``run_live_application`` 을 라이브러리로 부른 호스트의 로깅은 건드리지 않는다.

    호스트가 자기 핸들러를 세워 뒀다면 그 줄이 어디로 갈지는 호스트의 결정이다.
    레벨을 요청하지 않으면 이 함수는 로깅을 세우지 않는다 -- 기본값을 "INFO" 로
    되돌리면 그 결정을 조용히 빼앗는다.
    """

    import inspect

    from ohlryn.application.live.runner import run_live_application

    assert inspect.signature(run_live_application).parameters["log_level"].default is None

    root = logging.getLogger()
    config = load_live_run_config(write_bot(tmp_path))
    log_file = (config.runtime.directory / RUNTIME_LOG_NAME).resolve()

    # 명령이 하는 것: 레벨을 요청하면 세운다. 핸들러 수로 재지 않는다 -- 같은
    # 워커에서 앞서 세운 run 의 핸들러를 걷어 내고 새로 다니, 수는 그대로일 수 있다.
    configure_runtime_logging(config, level="INFO")
    assert any(
        Path(getattr(handler, "baseFilename", "")).resolve() == log_file
        for handler in root.handlers
    )


def test_a_credential_too_short_to_match_does_not_shred_the_log(
    tmp_path: Path, monkeypatch, restore_logging
) -> None:
    """한 글자짜리 비밀은 로그를 지키지 못하고 로그를 부순다.

    자격 증명이 `s` 이면 "Task was destroyed" 가
    "Ta[REDACTED][REDACTED] wa[REDACTED] de[REDACTED]troyed" 가 된다 -- 사고를
    설명했을 줄이 아무도 읽을 수 없는 유일한 줄이 된다. 그 길이의 값은 맞춰서
    지울 수 없고, 지울 수 있는 척하면 비밀은 못 지키면서 로그만 잃는다.

    (실측으로 발견: 가이드를 따라 봇을 띄워 보다가 짧은 자리표시자 값을
    export 했더니 로그 전체가 이렇게 나왔다.)
    """

    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "s")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "p")
    config = load_live_run_config(write_bot(tmp_path))
    configure_runtime_logging(config, level="INFO")
    log_file = config.runtime.directory / RUNTIME_LOG_NAME

    logging.getLogger("fixture").info("Task was destroyed but it is pending")

    written = _flushed(log_file)
    assert "Task was destroyed but it is pending" in written


def test_the_run_says_which_credentials_it_cannot_remove(
    tmp_path: Path, monkeypatch, restore_logging
) -> None:
    """조용히 사라진 보호는 애초에 주장하지 않은 것보다 나쁘다.

    이름을 말한다 -- 이름은 비밀이 아니고, 들은 운영자는 값을 길게 바꿀 수 있다.
    """

    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "s")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "a-long-enough-secret")
    config = load_live_run_config(write_bot(tmp_path))
    configure_runtime_logging(config, level="INFO")

    written = _flushed(config.runtime.directory / RUNTIME_LOG_NAME)
    assert "OHLRYN_DEMO_API_KEY" in written
    assert "cannot be removed from logs" in written
    # 긴 쪽은 여전히 지켜지고, 경고에 이름이 오르지도 않는다.
    assert "OHLRYN_DEMO_SECRET_KEY" not in written


def test_a_short_credential_is_still_removed_where_it_is_labelled(
    tmp_path: Path, monkeypatch, restore_logging
) -> None:
    """맞추기는 포기해도 모양 규칙은 남는다 -- api_key= 필드는 값이 무엇이든 지워진다."""

    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "s")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "p")
    config = load_live_run_config(write_bot(tmp_path))
    configure_runtime_logging(config, level="INFO")
    log_file = config.runtime.directory / RUNTIME_LOG_NAME

    logging.getLogger("fixture").info("calling with api_key=s and password=p")

    written = _flushed(log_file)
    assert "api_key=[REDACTED]" in written
    assert "password=[REDACTED]" in written

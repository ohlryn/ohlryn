"""실행 중인 봇이 남긴 로그 파일을 화면이 이어서 읽는 계약.

`operator.db`에 쌓던 것을 파일로 옮겼다. 파일은 `/logs`가 서빙하고 재시작을
건너 남는다. 여기서 고정하는 것은 커서가 줄을 빠뜨리지도 겹치지도 않는가다.

그 파일을 누가 어떤 규칙으로 쓰는지는 실행기의 몫이라 여기 있지 않다. 이쪽은
이미 쓰인 텍스트를 읽는 편이고, 그래서 읽는 쪽 계약만 텍스트로 세운다.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ohlryn.application.live.runtime_logs import RUNTIME_LOG_NAME
from ohlryn.server.console.files import runtime_logs


@pytest.fixture
def log_file(tmp_path: Path) -> Path:
    return tmp_path / RUNTIME_LOG_NAME


def test_a_cursor_walks_the_file_without_skipping_or_repeating(log_file: Path) -> None:
    """이어 읽기가 줄을 빠뜨리지도, 같은 줄을 두 번 주지도 않는다."""

    log_file.write_text(
        "[t] [INFO] first\n[t] [INFO] second\n",
        encoding="utf-8",
    )

    first = runtime_logs(log_file, limit=500, cursor=0, level=None)
    assert first["lines"] == ["[t] [INFO] first", "[t] [INFO] second"]
    assert first["cursor_kind"] == "byte_offset"

    with log_file.open("a", encoding="utf-8") as sink:
        sink.write("[t] [INFO] third\n")

    second = runtime_logs(log_file, limit=500, cursor=first["cursor"], level=None)
    assert second["lines"] == ["[t] [INFO] third"]
    assert runtime_logs(log_file, limit=500, cursor=second["cursor"], level=None)["lines"] == []


def test_a_line_still_being_written_is_left_for_the_next_read(log_file: Path) -> None:
    """쓰는 중인 줄을 지금 주면 한 레코드가 두 줄로 도착한다."""

    log_file.write_text("[t] [INFO] complete\n[t] [INFO] half", encoding="utf-8")

    first = runtime_logs(log_file, limit=500, cursor=0, level=None)
    assert first["lines"] == ["[t] [INFO] complete"]

    with log_file.open("a", encoding="utf-8") as sink:
        sink.write("-written\n")

    assert runtime_logs(log_file, limit=500, cursor=first["cursor"], level=None)["lines"] == [
        "[t] [INFO] half-written"
    ]


def test_rotation_restarts_rather_than_going_silent(log_file: Path) -> None:
    """자정에 파일이 새로 시작하면 낡은 오프셋은 끝 너머를 가리킨다.

    아무것도 돌려주지 않으면 화면이 조용히 멈춘 것처럼 보인다. 한 화면을 다시
    보여 주는 쪽이 낫다.
    """

    log_file.write_text("[t] [INFO] after rotation\n", encoding="utf-8")

    result = runtime_logs(log_file, limit=500, cursor=10_000_000, level=None)

    assert result["lines"] == ["[t] [INFO] after rotation"]


def test_a_traceback_travels_with_the_record_it_belongs_to(log_file: Path) -> None:
    """traceback 줄에는 level이 없다. 위 레코드가 남으면 같이 남는다."""

    log_file.write_text(
        "[t] [INFO] routine\n[t] [ERROR] exploded\nTraceback (most recent call last):\n  File x\n",
        encoding="utf-8",
    )

    assert runtime_logs(log_file, limit=500, cursor=0, level="ERROR")["lines"] == [
        "[t] [ERROR] exploded",
        "Traceback (most recent call last):",
        "  File x",
    ]
    # routine이 걸러지면 그 뒤 traceback도 딸려 나오지 않는다.
    assert "routine" not in "".join(
        runtime_logs(log_file, limit=500, cursor=0, level="ERROR")["lines"]
    )

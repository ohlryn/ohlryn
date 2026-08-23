"""The live chapter is held to the commands it shows.

A guide is worth having only while its examples reproduce. The live chapter has
no artifact to read numbers back out of, so what is pinned instead is the pair
of commands it tells a reader to paste: they run, offline, and print what the
page says they print.

The other check here is about danger rather than accuracy. An order-enabled
example that named a committed config would be a copy-paste away from a run
that tries to trade, so no such example may name one.
"""

from __future__ import annotations

import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_REPOSITORY = Path(__file__).parents[1]
_GUIDE = _REPOSITORY / "docs" / "guide"
_EXAMPLE = _REPOSITORY / "examples" / "live-walkthrough"
_PAGES = (_GUIDE / "live-trading.md", _GUIDE / "live-trading.ko.md")


def _blocks(page: Path) -> list[str]:
    return re.findall(r"```[a-zA-Z]*\n(.*?)```", page.read_text(encoding="utf-8"), re.S)


@pytest.fixture
def demo_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(_REPOSITORY)
    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "demo-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "demo-secret")


def test_the_doctor_output_the_chapter_shows_is_the_one_it_prints(
    demo_environment: None, capsys
) -> None:
    """붙여넣은 출력이 지금 코드가 내는 것과 같아야 한다.

    이 검사가 없으면 필드 이름 하나가 움직여도 문서만 조용히 거짓이 된다.
    """

    from ohlryn.cli import main

    assert main(["live", "doctor", "--config", "examples/live-walkthrough/config.jsonc"]) == 0
    printed = capsys.readouterr().out.strip()

    for page in _PAGES:
        documented = next(block for block in _blocks(page) if block.startswith("Ohlryn ")).strip()
        assert documented == printed, f"{page.name}: 문서의 doctor 출력이 실제와 다르다"


def test_the_run_the_chapter_shows_runs_and_stops_where_it_says(
    demo_environment: None,
) -> None:
    """가이드의 no-order 실행을 그대로 실행해 본다. 별도 프로세스로 돈다."""

    command = next(
        line
        for line in _blocks(_PAGES[0])
        for line in line.splitlines()
        if line.startswith("ohlryn live run ")
    )
    arguments = shlex.split(command)[1:]

    runtime = _EXAMPLE / "runtime"
    shutil.rmtree(runtime, ignore_errors=True)
    try:
        finished = subprocess.run(
            [sys.executable, "-m", "ohlryn.cli", *arguments],
            cwd=_REPOSITORY,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    finally:
        shutil.rmtree(runtime, ignore_errors=True)

    assert finished.returncode == 0, finished.stderr
    documented = next(
        block.strip() for block in _blocks(_PAGES[0]) if block.startswith("stopped after ")
    )
    assert documented in finished.stdout
    # 주문이 억제됐다는 진단은 실제로 나오는 문장이어야 한다.
    suppressed = next(
        block.strip() for block in _blocks(_PAGES[0]) if block.startswith("orders are disabled: ")
    )
    assert suppressed in finished.stderr


def test_no_order_enabled_example_names_a_config_this_repository_ships() -> None:
    """실주문 예시는 붙여넣으면 도는 설정을 가리켜서는 안 된다."""

    committed = {path.name for path in (_REPOSITORY / "examples").rglob("*.jsonc")}
    for page in sorted((_REPOSITORY / "docs").rglob("*.md")):
        for block in _blocks(page):
            for line in block.splitlines():
                if "--enable-orders" not in line:
                    continue
                tokens = shlex.split(line)
                for index, token in enumerate(tokens):
                    if token != "--config":
                        continue
                    named = Path(tokens[index + 1])
                    assert not (_REPOSITORY / named).exists(), (
                        f"{page.name}: order-enabled 예시가 커밋된 설정 {named}를 가리킨다"
                    )
                    assert named.name not in committed or named.parent == Path("."), (
                        f"{page.name}: order-enabled 예시가 커밋된 예제를 가리킨다"
                    )


def test_the_chapter_states_what_the_release_lock_check_does_not_do() -> None:
    """검증 한계가 문서에 없으면 독자는 하지 않은 검사를 한 것으로 읽는다."""

    from ohlryn.application.live.release_lock import DEFERRED_CHECKS

    for page in _PAGES:
        body = " ".join(page.read_text(encoding="utf-8").split())
        assert "component fingerprint" in body, page.name
        assert "release-lock.schema.json" in body, page.name
    assert any("fingerprints are not recomputed" in check for check in DEFERRED_CHECKS)

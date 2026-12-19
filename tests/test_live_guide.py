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

from ohlryn import __version__

_REPOSITORY = Path(__file__).parents[1]
_GUIDE = _REPOSITORY / "docs" / "guide"
_EXAMPLE = _REPOSITORY / "examples" / "live-walkthrough"
_PAGES = (_GUIDE / "live-trading.md", _GUIDE / "live-trading.ko.md")
_SAFETY_PAGES = (_GUIDE / "live-safety.md", _GUIDE / "live-safety.ko.md")
_CANARY_PAGES = (_GUIDE / "mainnet-canary.md", _GUIDE / "mainnet-canary.ko.md")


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

    assert main(["live", "doctor", "--config", "examples/live-walkthrough/bot.jsonc"]) == 0
    printed = capsys.readouterr().out.strip()

    for page in _PAGES:
        documented = next(block for block in _blocks(page) if block.startswith("Ohlryn ")).strip()
        assert documented.replace("Ohlryn <version>", f"Ohlryn {__version__}", 1) == printed, (
            f"{page.name}: 문서의 doctor 출력이 실제와 다르다"
        )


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


def test_no_pasteable_example_points_at_a_document_that_would_trade() -> None:
    """붙여넣으면 도는 예시가 주문을 켠 문서를 가리켜서는 안 된다.

    주문은 이제 문서가 켠다. 그래서 위험한 것은 플래그가 붙은 명령이 아니라
    `runtime.orders: "enabled"`를 말하는 커밋된 설정이고, 문서 안의 `live
    run` 예시가 그런 파일을 이름으로 부르면 독자가 복사해 실행할 수 있다.
    """

    from ohlryn.config import parse_jsonc

    for page in sorted((_REPOSITORY / "docs").rglob("*.md")):
        for block in _blocks(page):
            for line in block.splitlines():
                if "live run" not in line or "--config" not in line:
                    continue
                tokens = shlex.split(line)
                named = Path(tokens[tokens.index("--config") + 1])
                committed = _REPOSITORY / named
                if not committed.exists():
                    continue
                document = parse_jsonc(committed.read_text(encoding="utf-8"))
                mode = document.get("runtime", {}).get("orders", "disabled")
                assert mode != "enabled", (
                    f"{page.name}: 붙여넣으면 거래하는 설정 {named}를 가리킨다"
                )


def test_the_chapter_states_what_verifying_a_run_does_not_prove() -> None:
    """검증 한계가 문서에 없으면 독자는 하지 않은 검사를 한 것으로 읽는다."""

    from ohlryn.application.live.verified import DEFERRED_CHECKS

    for page in _SAFETY_PAGES:
        body = " ".join(page.read_text(encoding="utf-8").split())
        assert "verified_run" in body, page.name
        assert "build receipt" in body, page.name
        assert "candidate.json" in body, page.name
    # The guide's two limits are the ones the code declares deferred: a legacy
    # run rests on the operator, and a candidate does not attest a full
    # backtest on the target's dependencies.
    assert any("candidate evidence" in check for check in DEFERRED_CHECKS)
    assert any("full backtest on target dependencies" in check for check in DEFERRED_CHECKS)


def test_both_live_guides_publish_the_safety_control_and_recovery_contract() -> None:
    required = (
        "ohlryn live safety status --config",
        "ohlryn live safety halt --config",
        "ohlryn live safety re-arm --config",
        "account_observation_failure_threshold",
        "order_command_refusal_threshold",
        "uninitialized",
        "reduce-only",
        "external",
        "/api/v1/snapshot",
    )
    for page in _SAFETY_PAGES:
        body = page.read_text(encoding="utf-8")
        for phrase in required:
            assert phrase in body, f"{page.name}: {phrase!r}가 빠졌다"


def test_canary_runbook_keeps_production_and_control_outside_the_api_gate() -> None:
    """관측 API의 healthy 값이 production 주문 승인으로 읽혀서는 안 된다."""

    required = (
        "/api/v1/snapshot",
        "runtime-stale",
        "actual-fee-not-recorded",
        "circuit breaker",
        "BLOCKED",
    )
    for page in _CANARY_PAGES:
        body = page.read_text(encoding="utf-8")
        for phrase in required:
            assert phrase in body, f"{page.name}: {phrase!r}가 빠졌다"
        assert "127.0.0.1" in body

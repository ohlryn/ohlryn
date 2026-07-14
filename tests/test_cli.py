from __future__ import annotations

from ohlryn.cli import main


def test_doctor_reports_ok(capsys) -> None:
    """doctor 명령이 설치 상태를 확인하고 성공 코드를 반환한다."""
    assert main(["doctor"]) == 0

    out = capsys.readouterr().out
    assert "Ohlryn" in out
    assert "status: ok" in out

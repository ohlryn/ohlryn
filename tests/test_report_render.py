"""렌더러 계층은 교체 가능한 확장점이다.

무엇을 재는지는 정의 레지스트리가, 어떻게 보이는지는 렌더러가 소유한다.
이 경계가 지켜지는지 -- 렌더러를 바꿔도 수치가 바뀌지 않는지 -- 를 검사한다.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ohlryn.backtest import ArtifactReader
from ohlryn.backtest.report_render import (
    DEFAULT_RENDERER,
    RENDERERS,
    SUMMARY_REPORTS,
    render,
    renderer_names,
)
from ohlryn.cli import main

_EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.fixture(scope="module")
def model(tmp_path_factory):
    output = tmp_path_factory.mktemp("runs")
    assert (
        main(
            [
                "backtest",
                "--config",
                str(_EXAMPLES / "guide-walkthrough" / "config.jsonc"),
                "--output",
                str(output),
                "--run-id",
                "walkthrough",
                "--created-at",
                "2026-07-01T00:00:00Z",
                "--no-report",
            ]
        )
        == 0
    )
    return ArtifactReader().read(output / "walkthrough")


def test_the_default_renderer_is_one_of_the_registered_ones() -> None:
    """기본값이 레지스트리 밖을 가리키면 CLI가 기동하자마자 깨진다."""
    assert DEFAULT_RENDERER in RENDERERS
    assert DEFAULT_RENDERER in renderer_names()


def test_every_registered_renderer_draws_the_same_run(model) -> None:
    """이름만 알면 그릴 수 있어야 한다. 등록이 곧 사용 가능이다."""
    for name in renderer_names():
        lines = list(render(name, model, []))
        assert lines, name
        assert all(isinstance(line, str) for line in lines), name


def test_an_unknown_renderer_names_the_ones_that_exist(model) -> None:
    """모르는 이름은 조용히 기본값으로 떨어지지 않는다."""
    with pytest.raises(KeyError) as caught:
        list(render("nope", model, []))
    for name in renderer_names():
        assert name in str(caught.value)


def test_swapping_the_renderer_does_not_change_what_was_measured(model) -> None:
    """표현을 바꾼 것이 측정을 바꾸면 안 된다.

    vector 요약의 ROI와 plain이 찍는 ROI는 같은 하나의 수치여야 한다.
    """
    vector = "\n".join(render("vector", model, []))
    plain = "\n".join(render("plain", model, list(SUMMARY_REPORTS)))
    # vector는 `ROI  14.24%`로, plain은 `roi  14.24 percent`로 같은 값을 그린다.
    assert "ROI" in vector and "roi" in plain
    roi = next(line for line in plain.splitlines() if line.strip().startswith("roi "))
    value = roi.split()[1]
    assert f"{value}%" in vector


def test_the_plain_renderer_falls_back_to_the_summary_sets(model) -> None:
    """묶음을 지정하지 않아도 답할 것이 있다."""
    lines = "\n".join(render("plain", model, []))
    for definition_id in SUMMARY_REPORTS:
        assert f"{definition_id} (USDT)" in lines


def test_the_cli_draws_with_the_renderer_it_was_given(tmp_path: Path, capsys) -> None:
    """`--renderer`가 실제로 출력 형태를 고른다."""
    assert (
        main(
            [
                "backtest",
                "--config",
                str(_EXAMPLES / "guide-walkthrough" / "config.jsonc"),
                "--output",
                str(tmp_path),
                "--renderer",
                "plain",
            ]
        )
        == 0
    )

    out = capsys.readouterr().out
    assert "generic-summary (USDT)" in out
    # vector 레이아웃의 표식은 나오지 않는다.
    assert "월간 수익률" not in out
    assert "Time Range:" not in out


def test_the_cli_refuses_a_renderer_it_does_not_have(tmp_path: Path) -> None:
    """오타가 조용히 다른 그림을 그리게 두지 않는다."""
    with pytest.raises(SystemExit) as caught:
        main(
            [
                "backtest",
                "--config",
                str(_EXAMPLES / "guide-walkthrough" / "config.jsonc"),
                "--output",
                str(tmp_path),
                "--renderer",
                "nope",
            ]
        )
    assert caught.value.code == 2

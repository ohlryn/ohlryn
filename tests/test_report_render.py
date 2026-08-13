"""렌더러 계층은 교체 가능한 확장점이다.

무엇을 재는지는 정의 레지스트리가, 어떻게 보이는지는 렌더러가 소유한다.
이 경계가 지켜지는지 -- 렌더러를 바꿔도 수치가 바뀌지 않는지 -- 를 검사한다.
"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ohlryn.backtest import (
    ArtifactReader,
    EquityPoint,
    ReportBenchmark,
    SpecValidationError,
)
from ohlryn.backtest.report_render import (
    DEFAULT_RENDERER,
    RENDERERS,
    SUMMARY_REPORTS,
    render,
    render_statistical_validation,
    render_yearly_report_table,
    renderer_names,
)
from ohlryn.cli import build_parser, main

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
    assert DEFAULT_RENDERER == "summary-grid"
    assert DEFAULT_RENDERER in RENDERERS
    assert DEFAULT_RENDERER in renderer_names()
    assert renderer_names() == ("plain", "summary-grid")


def test_specialized_terminal_renderers_are_public_backtest_contracts() -> None:
    """소비자는 구현 모듈 경로가 아니라 public backtest 표면을 쓴다."""
    from ohlryn.backtest import (
        disable_colors as public_disable_colors,
    )
    from ohlryn.backtest import (
        render_statistical_validation as public_statistical_validation,
    )
    from ohlryn.backtest import (
        render_yearly_report_table as public_yearly_report_table,
    )

    assert public_disable_colors is not None
    assert public_statistical_validation is render_statistical_validation
    assert public_yearly_report_table is render_yearly_report_table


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

    summary grid의 ROI와 plain이 찍는 ROI는 같은 하나의 수치여야 한다.
    """
    summary_grid = "\n".join(render("summary-grid", model, []))
    plain = "\n".join(render("plain", model, list(SUMMARY_REPORTS)))
    # summary grid는 `ROI  13.84%`로, plain은 `roi  13.84 percent`로 같은 값을 그린다.
    assert "ROI" in summary_grid and "roi" in plain
    roi = next(line for line in plain.splitlines() if line.strip().startswith("roi "))
    value = roi.split()[1]
    assert f"{value}%" in summary_grid


def test_the_plain_renderer_falls_back_to_the_summary_sets(model) -> None:
    """묶음을 지정하지 않아도 답할 것이 있다."""
    lines = "\n".join(render("plain", model, []))
    for definition_id in SUMMARY_REPORTS:
        assert f"{definition_id} (USDT)" in lines


def test_the_summary_grid_uses_english_and_numeric_period_labels(model) -> None:
    """영문 제목과 숫자 월·연도는 승인된 고정폭 셀 경계를 지킨다."""
    lines = list(render("summary-grid", model, []))
    start = lines.index("Monthly Returns")
    grid = lines[start : start + 6]

    assert grid == [
        "Monthly Returns",
        "-" * 124,
        "      | Total  |   01   |   02   |   03   |   04   |   05   |   06   |"
        "   07   |   08   |   09   |   10   |   11   |   12   |",
        "-" * 124,
        "2026  | 13.84% |  0.0%  | 1.22%  | 1.87%  | 4.53%  | 1.77%  | 3.77%  |"
        "        |        |        |        |        |        |",
        "-" * 124,
    ]
    assert {len(line) for line in grid[1:]} == {124}


def test_only_the_monthly_grid_changes_around_the_existing_output(model) -> None:
    """요약·비용과 named set은 grid label 변경의 영향을 받지 않는다."""
    lines = list(render("summary-grid", model, ["generic-summary"]))
    start = lines.index("Monthly Returns")

    assert lines[:start] == [
        "",
        "Time Range: 2026-01-01T00:00:00.000000Z ~ 2026-06-29T00:00:00.000000Z",
        "  ROI                 13.84% │   MDD                 -1.07%",
        "  CAGR                30.27% │   Trade MDD           -0.32%",
        "  Win Rate             80.0% │   Calmar               95.27",
        "  Market In Time      77.65% │   Underwater             21d",
        "                             │   Trades                   5",
        "  Commission: -23.3 │ Funding: -121.1 │ Slippage: -7.2 │ P&L Impact: -151.7",
        "",
    ]
    assert lines[start + 6 :] == [
        "",
        "generic-summary (USDT)",
        "  period_start       2026-01-01T00:00:00.000000Z",
        "  period_end         2026-06-29T00:00:00.000000Z",
        "  roi                13.84 percent",
        "  mtm_mdd            -1.07 percent",
        "  trade_count        5",
        "  cost_total         151.69",
        "  liquidation_count  0",
    ]


def test_statistical_validation_draws_only_from_the_canonical_model(model) -> None:
    """승률·CAGR·benchmark가 하나의 model에 있으면 legacy 검정을 그린다."""
    benchmarked = replace(
        model,
        benchmark=ReportBenchmark("redacted_0b5fba314f889c17", "Buy & Hold", 10.0),
    )

    assert list(render_statistical_validation(benchmarked)) == [
        "",
        "\033[1m\033[34m통계적 검증\033[0m",
        "  Win Rate 검정: 80.0% vs H₀=50%  p=0.3750  [\033[31m비유의\033[0m]"
        " — 거래 수 부족 또는 엣지 미약",
        "  CAGR 95% CI:   [\033[32m12.2%\033[0m ~ \033[32m55.2%\033[0m]"
        "  점추정: 32.0% — 순서 무관 양의 수익",
        "  Buy & Hold:    \033[32m10.0%\033[0m  Alpha: \033[32m+3.8%\033[0m — 시장 대비 초과 수익",
    ]


def test_a_report_benchmark_must_be_a_finite_named_comparison() -> None:
    """renderer model에 실리는 benchmark는 출처·표시명·유한 값을 진술한다."""
    with pytest.raises(SpecValidationError, match="benchmark id"):
        ReportBenchmark("", "Buy & Hold", 10.0)
    with pytest.raises(SpecValidationError, match="benchmark label"):
        ReportBenchmark("redacted_0b5fba314f889c17", "", 10.0)
    with pytest.raises(SpecValidationError, match="benchmark return"):
        ReportBenchmark("redacted_0b5fba314f889c17", "Buy & Hold", float("nan"))


def test_statistical_validation_reports_an_unscored_run_without_inventing_values(model) -> None:
    """거래가 없으면 유의성·CAGR 구간을 숫자로 지어내지 않는다."""
    unscored = replace(model, trades=(), orders=())

    assert list(render_statistical_validation(unscored)) == [
        "",
        "\033[1m\033[34m통계적 검증\033[0m",
        "  Win Rate 검정: \033[33m거래 없음\033[0m",
        "  CAGR 95% CI:   \033[33m거래 없음\033[0m",
    ]


def test_yearly_report_table_is_derived_from_canonical_ledgers(model) -> None:
    """연도별 수익·낙폭·거래 통계는 legacy dict 없이도 같은 표가 된다."""
    lines = list(render_yearly_report_table(model))

    assert lines[:5] == [
        "",
        "\033[1m\033[34m연간 수익률\033[0m",
        "+-------+----------+--------+---------+-------+---------+---------+-------+-------+---------+---------+---------+---------+",
        "|\033[1m\033[34m Year  \033[0m|\033[1m\033[34mAnnual(%) \033[0m|"
        "\033[1m\033[34mLong(%) \033[0m|\033[1m\033[34mShort(%) \033[0m|"
        "\033[1m\033[34mMDD(%) \033[0m|\033[1m\033[34mL.MDD(%) \033[0m|"
        "\033[1m\033[34mT.MDD(%) \033[0m|\033[1m\033[34mTrades \033[0m|"
        "\033[1m\033[34mWin(%) \033[0m|\033[1m\033[34mL.Trades \033[0m|"
        "\033[1m\033[34mL.Win(%) \033[0m|\033[1m\033[34mS.Trades \033[0m|"
        "\033[1m\033[34mS.Win(%) \033[0m|",
        "+-------+----------+--------+---------+-------+---------+---------+-------+-------+---------+---------+---------+---------+",
    ]
    assert lines[5] == (
        "| 2026  |     \033[33m13.8%\033[0m|   \033[33m14.0%\033[0m|"
        "     \033[91m0.0%\033[0m|  \033[32m-1.1%\033[0m|    \033[32m-1.2%\033[0m|"
        "    \033[32m-0.3%\033[0m|      \033[36m5\033[0m|  \033[1m\033[92m80.0%\033[0m|"
        "        \033[36m5\033[0m|    \033[1m\033[92m80.0%\033[0m|        \033[36m0\033[0m|"
        "     \033[31m0.0%\033[0m|"
    )
    assert lines[6] == lines[2]


def test_yearly_order_returns_keep_the_requested_price_convention(model) -> None:
    """체결 slippage는 legacy 연도별 방향 수익률의 가격 기준을 바꾸지 않는다."""
    baseline = list(render_yearly_report_table(model))
    distorted_fills = replace(
        model,
        orders=tuple(
            replace(order, fill_price=float(order.requested_price) + 1_000)
            if order.effect in {"reduce", "close"} and order.requested_price is not None
            else order
            for order in model.orders
        ),
    )

    assert list(render_yearly_report_table(distorted_fills)) == baseline


@pytest.mark.parametrize(
    ("mark", "expected"),
    [(0.0, "nan%"), (-10.0, "-inf%")],
)
def test_yearly_report_preserves_unmeasurable_intrabar_legacy_text(model, mark, expected) -> None:
    """0 peak의 intrabar 낙폭은 기존 터미널이 표시하던 non-finite 문자를 유지한다."""
    equity = (
        EquityPoint(datetime(2024, 12, 31, tzinfo=UTC), 100.0, 100.0, 100.0),
        EquityPoint(datetime(2025, 1, 1, tzinfo=UTC), 0.0, mark, 0.0),
        EquityPoint(datetime(2025, 1, 2, tzinfo=UTC), 0.0, mark, 0.0),
    )
    unmeasurable = replace(model, equity=equity, trades=(), orders=(), costs=())

    year = next(
        line
        for line in render_yearly_report_table(unmeasurable)
        if line.startswith("| 2025")
    )

    assert expected in year


def test_colors_can_be_disabled_without_changing_table_text(model, monkeypatch) -> None:
    """plain 출력은 ANSI만 제거하고 표의 값·간격은 유지한다."""
    import ohlryn.backtest.report_render as report_render

    color_names = (
        "RESET",
        "BOLD",
        "GREEN",
        "LIGHT_GREEN",
        "RED",
        "LIGHT_RED",
        "YELLOW",
        "ORANGE",
        "BLUE",
        "CYAN",
        "HEADER",
    )
    for name in color_names:
        monkeypatch.setattr(report_render, name, getattr(report_render, name))

    colored = list(report_render.render_yearly_report_table(model))
    report_render.disable_colors()
    plain = list(report_render.render_yearly_report_table(model))

    assert "\033[" in "\n".join(colored)
    assert "\033[" not in "\n".join(plain)
    ansi_escape = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
    assert plain[2:] == [ansi_escape.sub("", line) for line in colored[2:]]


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
    # summary-grid 레이아웃의 표식은 나오지 않는다.
    assert "월간 수익률" not in out
    assert "Monthly Returns" not in out
    assert "Time Range:" not in out


def test_the_cli_help_describes_the_layout_without_naming_a_consumer(capsys) -> None:
    """공개 CLI help는 레이아웃의 형태만 설명한다."""
    with pytest.raises(SystemExit) as caught:
        build_parser().parse_args(["backtest", "--help"])

    assert caught.value.code == 0
    help_text = capsys.readouterr().out
    normalized = " ".join(help_text.split())
    assert "summary-grid" in normalized
    assert "two-column summary" in normalized
    assert "year-by-month returns grid" in normalized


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

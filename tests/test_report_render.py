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
    BACKTEST_RENDERER,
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
                "--data",
                str(_EXAMPLES / "guide-walkthrough" / "data"),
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
    assert BACKTEST_RENDERER == "backtest-report"
    for name in (DEFAULT_RENDERER, BACKTEST_RENDERER):
        assert name in RENDERERS
        assert name in renderer_names()
    assert renderer_names() == ("backtest-report", "plain", "summary-grid")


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


def test_the_summary_grid_uses_english_month_labels(model) -> None:
    """영문 월 이름은 고정폭 셀 경계를 지킨다."""
    lines = list(render("summary-grid", model, []))
    start = lines.index("Monthly Returns")
    grid = lines[start : start + 6]

    assert grid == [
        "Monthly Returns",
        "-" * 124,
        "      | Total  |  Jan   |  Feb   |  Mar   |  Apr   |  May   |  Jun   |"
        "  Jul   |  Aug   |  Sep   |  Oct   |  Nov   |  Dec   |",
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
        "  Win Rate             80.0% │   Calmar               28.33",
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
        benchmark=ReportBenchmark("example_benchmark", "Buy & Hold", 10.0),
    )

    assert list(render_statistical_validation(benchmarked)) == [
        "",
        "\033[1m\033[34mStatistical checks\033[0m",
        "  Win Rate test: 80.0% vs H₀=50%  p=0.3750  [\033[33mnot significant\033[0m]"
        " — too few trades or a weak edge",
        "  CAGR 95% CI:   [\033[33m12.2%\033[0m ~ \033[33m55.2%\033[0m]"
        "  point estimate: 32.0% — above zero, but only 5 trades",
        "  Buy & Hold:    \033[32m10.0%\033[0m  Alpha: \033[32m+3.8%\033[0m"
        " — outperformed the benchmark",
    ]


def test_a_report_benchmark_must_be_a_finite_named_comparison() -> None:
    """renderer model에 실리는 benchmark는 출처·표시명·유한 값을 진술한다."""
    with pytest.raises(SpecValidationError, match="benchmark id"):
        ReportBenchmark("", "Buy & Hold", 10.0)
    with pytest.raises(SpecValidationError, match="benchmark label"):
        ReportBenchmark("example_benchmark", "", 10.0)
    with pytest.raises(SpecValidationError, match="benchmark return"):
        ReportBenchmark("example_benchmark", "Buy & Hold", float("nan"))


def test_statistical_validation_reports_an_unscored_run_without_inventing_values(model) -> None:
    """거래가 없으면 유의성·CAGR 구간을 숫자로 지어내지 않는다."""
    unscored = replace(model, trades=(), orders=())

    assert list(render_statistical_validation(unscored)) == [
        "",
        "\033[1m\033[34mStatistical checks\033[0m",
        "  Win Rate test: \033[33mno scored trades\033[0m",
        "  CAGR 95% CI:   \033[33munavailable\033[0m",
    ]


@pytest.mark.parametrize(
    ("wins", "losses", "expected"),
    [(1, 0, "not significant"), (7, 0, "above 50%"), (4, 18, "below 50%")],
)
def test_win_rate_test_uses_unrounded_net_results_and_reports_direction(
    model, wins, losses, expected
) -> None:
    trades = tuple(
        replace(model.trades[0], trade_id=f"trade-{index}", gross_pnl=0.001, net_pnl=pnl)
        for index, pnl in enumerate([0.0001] * wins + [-0.001] * losses)
    )
    lines = _plain(render_statistical_validation(replace(model, trades=trades, orders=())))

    assert f"Win Rate test: {wins / (wins + losses):.1%} " in lines[2]
    assert f"[{expected}]" in lines[2]
    if len(trades) == 1:
        assert lines[3].endswith("— only 1 trade")


def test_yearly_report_table_is_derived_from_canonical_ledgers(model) -> None:
    """연도별 수익·낙폭·거래 통계는 legacy dict 없이도 같은 표가 된다."""
    lines = list(render_yearly_report_table(model))

    assert lines[:5] == [
        "",
        "\033[1m\033[34mYearly returns\033[0m",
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


def test_yearly_win_rate_counts_net_results_in_the_closing_year(model) -> None:
    trade = replace(
        model.trades[0],
        opened_at=datetime(2025, 12, 31, tzinfo=UTC),
        closed_at=datetime(2026, 1, 2, tzinfo=UTC),
        side="long",
        gross_pnl=1,
        net_pnl=-1,
    )
    lines = _plain(render_yearly_report_table(replace(model, trades=(trade,), orders=())))
    row = next(line for line in lines if line.startswith("| 2026"))
    assert [cell.strip() for cell in row.split("|")[8:12]] == ["1", "0.0%", "1", "0.0%"]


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
        line for line in render_yearly_report_table(unmeasurable) if line.startswith("| 2025")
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
                "--data",
                str(_EXAMPLES / "guide-walkthrough" / "data"),
                "--renderer",
                "plain",
            ]
        )
        == 0
    )

    out = capsys.readouterr().out
    assert "generic-summary (USDT)" in out
    # summary-grid 레이아웃의 표식은 나오지 않는다.
    assert "Monthly returns" not in out
    assert "Monthly Returns" not in out
    assert "Time Range:" not in out


def test_the_cli_help_describes_the_layout_without_naming_a_consumer(capsys) -> None:
    """공개 CLI help는 레이아웃의 형태만 설명한다."""
    with pytest.raises(SystemExit) as caught:
        build_parser().parse_args(["backtest", "--help"])

    assert caught.value.code == 0
    help_text = capsys.readouterr().out
    normalized = " ".join(help_text.split())
    # argparse may break a hyphenated name across lines, so the words are checked apart.
    assert "for a candle backtest" in normalized
    assert "summary-grid for an allocation run" in normalized
    assert "month grid" in normalized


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


def _plain(lines) -> list[str]:
    return [re.sub(r"\x1b\[[0-9;]*m", "", line) for line in lines]


def _regrouped(model, instruments: list[str], strategies: list[str]):
    """The walkthrough run with its trades spread over the named instruments and strategies."""
    trades = tuple(
        replace(
            trade,
            instrument_id=instruments[index % len(instruments)],
            strategy_id=strategies[index % len(strategies)],
        )
        for index, trade in enumerate(model.trades)
    )
    return replace(model, trades=trades)


def test_backtest_report_draws_the_judged_report_in_order(model) -> None:
    """요약 → 통계 검증 → 연간표 → 월간 격자. 승률은 순손익을 쓰고 비용을 나눈다."""
    from ohlryn.backtest.report_definitions import REPORT_DEFINITIONS

    lines = _plain(render("backtest-report", model, []))
    text = "\n".join(lines)
    order = [
        text.index(title)
        for title in ("Time Range:", "Statistical checks", "Yearly returns", "Monthly returns")
    ]
    assert order == sorted(order)
    assert lines[0] == "Time Range: 2026-01-01 00:00:00+00:00 ~ 2026-06-29 00:00:00+00:00"

    net = REPORT_DEFINITIONS.build("trade-quality", model).metrics["win_rate"].value
    r_multiple = (
        REPORT_DEFINITIONS.build("gross-r-multiple", model).metrics["annualized_r_multiple"].value
    )
    assert f"Win Rate {round(net, 2)}%".replace(" ", "") in text.replace(" ", "")
    assert f"R Multiple {round(r_multiple, 2)}R".replace(" ", "") in text.replace(" ", "")

    costs = {"commission": 0.0, "slippage": 0.0, "funding": 0.0}
    for record in model.costs:
        costs[str(record.component)] += float(record.amount)
    cost_line = (
        f"  Commission: {-costs['commission']:+.1f} │ Slippage: {-costs['slippage']:+.1f}"
        f" │ Funding: {-costs['funding']:+.1f} │ P&L Impact: {-sum(costs.values()):+.1f}"
    )
    assert cost_line in lines
    assert any(re.search(r"Calmar\s+28\.33$", line) for line in lines)


def test_backtest_report_draws_instrument_and_strategy_tables_with_a_total(model) -> None:
    """종목·전략이 둘 이상이면 성적 표와 Total 행을 그린다."""
    regrouped = _regrouped(model, ["AAA/USDT:USDT", "BBB/USDT:USDT"], ["alpha", "beta"])
    lines = _plain(render("backtest-report", regrouped, []))
    for title, first in (
        ("By pair, after costs", "Pair"),
        ("By strategy, after costs", "Strategy"),
    ):
        start = lines.index(title)
        table = lines[start + 1 : start + 9]
        assert table[1].strip("|").split("|")[0].strip() == first
        assert [row.split("|")[1].strip() for row in table[3:5]] in (
            ["AAA/USDT:USDT", "BBB/USDT:USDT"],
            ["alpha", "beta"],
        )
        total = table[6]
        assert total.split("|")[1].strip() == "Total"
        assert total.split("|")[2].strip() == str(len(model.trades))


def test_backtest_report_uses_net_pnl_for_group_and_total_profit_factor(model) -> None:
    lines = _plain(render(BACKTEST_RENDERER, model, []))
    for title, lossless_name in (
        ("By pair, after costs", "DEMOPERP/USDT:USDT"),
        ("By strategy, after costs", "crossover-perp"),
    ):
        table = lines[lines.index(title) + 4 :][:4]
        lossless = next(row for row in table if row.startswith(f"|{lossless_name}"))
        total = next(row for row in table if row.startswith("|Total"))
        assert [cell.strip() for cell in lossless.split("|")[3:6]] == [
            "100.0%",
            "+1,347.5",
            "no loss",
        ]
        assert [cell.strip() for cell in total.split("|")[3:6]] == ["80.0%", "+2,767.5", "233.44"]


def test_backtest_report_names_a_crowded_instrument_table_instead_of_drawing_it(model) -> None:
    """종목이 30개를 넘으면 행을 생략하고 개수만 적는다."""
    many = replace(model, trades=tuple(model.trades) * 7)
    crowded = _regrouped(many, [f"P{index:02d}/USDT:USDT" for index in range(31)], ["alpha"])
    assert "By pair, after costs (31 pairs — individual rows omitted)" in _plain(
        render("backtest-report", crowded, [])
    )


def test_backtest_report_distinguishes_unbounded_growth_and_unavailable_win_rate(
    model,
) -> None:
    from types import SimpleNamespace

    from ohlryn.backtest.report_render import _stored

    for reason in ("growth-exceeds-representable-range", "running-capital-reaches-zero"):
        unbounded = SimpleNamespace(state="unavailable", reason=reason, value=None)
        assert _stored(unbounded, 2) == float("inf")
    assert _stored(SimpleNamespace(state="unavailable", reason="no-trades", value=None), 2) is None

    lines = _plain(render("backtest-report", replace(model, trades=(), orders=()), []))
    win_rate = next(line for line in lines if "Win Rate" in line.split("│")[0])
    assert win_rate.split("│")[0].split()[-1] == "—"

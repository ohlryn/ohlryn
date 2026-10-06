"""같은 전략이 두 엔진을 지나간다 — 명령 하나, 스키마 둘."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import pytest

from ohlryn.allocation import AllocationContext, IAllocationStrategy

_STRATEGY = (
    "from collections.abc import Mapping\n"
    "\n"
    "\n"
    "class EqualWeight:\n"
    "    def compute_weights(self, context) -> Mapping[str, float]:\n"
    "        symbols = sorted(context.price_data)\n"
    "        return {symbol: 1 / len(symbols) for symbol in symbols}\n"
)


def _workspace(tmp_path: Path) -> Path:
    strategies = tmp_path / "workspace" / "strategies"
    strategies.mkdir(parents=True)
    (strategies / "equal_weight.py").write_text(_STRATEGY, encoding="utf-8")
    return tmp_path / "workspace"


def _candles(tmp_path: Path, symbols: tuple[str, ...]) -> Path:
    directory = tmp_path / "candles"
    directory.mkdir(parents=True, exist_ok=True)
    dates = pd.date_range("2024-01-01", periods=500, freq="D", tz="UTC")
    for index, symbol in enumerate(symbols, start=1):
        prices = [100.0 + index * (step % 30) * 0.1 for step in range(len(dates))]
        pd.DataFrame(
            {
                "date": dates,
                "open": prices,
                "high": [p * 1.01 for p in prices],
                "low": [p * 0.99 for p in prices],
                "close": prices,
                "volume": 1_000.0,
            }
        ).to_feather(directory / f"{symbol}.feather")
    return directory


def _document(tmp_path: Path, **changes) -> Path:
    document = {
        "allocation": {
            "workspace": str(_workspace(tmp_path)),
            "strategy": "EqualWeight",
            "universe": ["SPY", "QQQ"],
            "data": {"directory": str(_candles(tmp_path, ("SPY", "QQQ")))},
            "initial_capital": 10_000.0,
        }
    }
    document["allocation"].update(changes)
    path = tmp_path / "allocation-backtest.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def test_the_backtest_command_runs_an_allocation_document(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """운영자에게 백테스트는 하나의 개념이다 — 어느 엔진인지는 문서가 말한다."""

    from ohlryn.cli import main

    exit_code = main(["backtest", "--config", str(_document(tmp_path))])

    assert exit_code == 0
    captured = capsys.readouterr()
    assert "strategy: EqualWeight" in captured.out
    assert "rebalances:" in captured.out
    # 아직 artifact 를 쓰지 않는다는 것을 말한다. 다른 형식을 지금 만들면
    # ohlryn report 가 못 읽고 나중에 도로 걷어내야 한다.
    assert "no run artifact was written" in captured.out


def test_an_allocation_run_is_drawn_with_the_candle_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """두 엔진이 같은 리포트를 지난다 — 같은 전략의 두 실행이 비교 가능해야 한다."""

    from ohlryn.cli import main

    assert main(["backtest", "--config", str(_document(tmp_path))]) == 0
    out = capsys.readouterr().out

    # summary-grid 가 그린 것들. 이 줄들이 없으면 allocation 은 자기만의
    # 두 번째 리포트 표면을 가진 것이고, 그러면 두 ROI 가 언젠가 갈린다.
    assert "Time Range:" in out
    assert "ROI" in out
    assert "CAGR" in out
    assert "MDD" in out
    assert "Monthly Returns" in out
    # 커미션은 엔진이 리밸런스마다 실제로 물리는 비용이고, 캔들 런과 같은
    # cost 원장 이름으로 합산된다.
    assert "Commission:" in out


def test_the_summary_and_the_equity_line_read_the_same_series(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """ROI 는 equity 줄의 두 끝에서 나온 값이어야 한다."""

    import re

    from ohlryn.cli import main

    assert main(["backtest", "--config", str(_document(tmp_path))]) == 0
    out = capsys.readouterr().out

    equity = re.search(r"equity: ([\d,.]+) -> ([\d,.]+) USD", out)
    roi = re.search(r"ROI\s+([-\d.]+)%", out)
    assert equity is not None and roi is not None
    opened = float(equity.group(1).replace(",", ""))
    closed = float(equity.group(2).replace(",", ""))
    # 문서가 적은 initial_capital 이 아니라 커브의 첫 마크에서 읽어야 맞는다.
    assert round((closed / opened - 1) * 100, 2) == float(roi.group(1))


def test_allocation_bare_report_opens_only_after_publication(tmp_path, monkeypatch, capsys):
    from ohlryn.cli import main

    opened = []

    def open_view(artifact, **kwargs):
        assert (artifact / "manifest.json").is_file()
        opened.append(artifact)

    monkeypatch.setattr("ohlryn.backtest.report_session.open_report_session", open_view)
    assert (
        main(
            [
                "backtest",
                "--config",
                str(_document(tmp_path)),
                "--report",
                "--output",
                str(tmp_path / "runs"),
                "--run-id",
                "allocation",
            ]
        )
        == 0
    )
    assert opened == [tmp_path / "runs/allocation"]
    assert "Reopen report:" in capsys.readouterr().out


def test_the_axes_an_allocation_run_never_opened_are_declined_not_zeroed(
    tmp_path: Path,
) -> None:
    """현금 포트폴리오에 없는 축만 거절한다 — 거래는 이제 그 축이 아니다.

    이 테스트는 2026-09-19 까지 `trades` 도 `NOT_APPLICABLE` 로 고정하고
    있었고 그 근거가 "리밸런스는 왕복 거래를 닫지 않는다" 였다. 엔진이
    종목별 체결을 기록하게 되면서 그것이 틀렸음이 드러났다 — 아무것도 없는
    데서 열려 아무것도 없는 데로 닫힌 보유가 정확히 왕복 거래다.

    남는 둘은 여전히 없다: 레버리지가 없으니 강제 청산이 없고, 세션 가격에
    비중을 채우니 수락·거절될 주문이 없다.
    """

    from ohlryn.backtest.allocation.report import project_allocation_run
    from ohlryn.backtest.allocation.run import execute, load_strategy, read_request
    from ohlryn.backtest.reporting import DatasetState

    request = read_request(json.loads(_document(tmp_path).read_text()))
    model = project_allocation_run(
        execute(request, load_strategy(request)),
        run_id="unpublished",
        reporting_currency="USD",
    )

    # 열린 축이다. 이 런은 두 종목을 끝까지 들고 있어 닫힌 왕복이 없는데,
    # **비어 있는 것과 축이 없는 것은 다르다** — 전자는 "이 전략은 아무것도
    # 청산하지 않았다" 라는 측정값이고 후자는 "여기엔 측정할 것이 없다" 다.
    assert model.trades_availability.state is DatasetState.PRESENT
    assert model.trades == ()
    assert model.liquidations_availability.state is DatasetState.NOT_APPLICABLE
    assert model.orders_availability.state is DatasetState.NOT_APPLICABLE
    # 지분은 실제로 있다.
    assert model.equity_availability.state is DatasetState.PRESENT
    assert model.costs_availability.state is DatasetState.PRESENT
    assert model.costs and all(record.component == "commission" for record in model.costs)
    # 쓰이지 않았으므로 증명할 것이 없다.
    assert model.source.published is False


def test_one_report_does_not_answer_the_same_question_two_ways(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """한 리포트가 같은 질문에 두 가지로 답하면 안 된다.

    이 테스트는 `trades` 가 축 자체로 없던 시절에 쓰였고, 그때 지킬 것은
    "요약은 0 건이라고 하고 trade-quality 는 해당 없음이라고 한다" 를 막는
    것이었다. 이제 축이 열렸으므로 지킬 것이 뒤집힌다 — 어느 쪽도 "해당
    없음" 이라고 말하면 안 된다. 두 축은 여전히 없고, 그 둘은 그렇게 말해야
    한다.
    """

    from ohlryn.cli import main

    assert (
        main(
            [
                "backtest",
                "--config",
                str(_document(tmp_path)),
                "--renderer",
                "plain",
                "--output",
                str(tmp_path / "runs"),
                "--run-id",
                "allocation",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        main(["report", str(tmp_path / "runs/allocation"), "--definition", "generic-summary"]) == 0
    )
    out = capsys.readouterr().out

    # 거래는 측정된다. 0 건이라도 그것은 측정값이다.
    assert "trade_count" in out
    assert "trade_count        not_applicable" not in out
    assert "no round-trip trade" not in out, "없어진 축을 아직 없다고 말한다"
    # 정말 없는 둘은 여전히 그렇게 말한다.
    assert "no leverage" in out or "liquidation" in out


def test_no_report_keeps_the_answer_and_drops_the_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """아무것도 publish 하지 않으므로, 요약을 끄면 명령이 통째로 조용해지면 안 된다."""

    from ohlryn.cli import main

    assert main(["backtest", "--config", str(_document(tmp_path)), "--no-report"]) == 0
    out = capsys.readouterr().out

    assert "strategy: EqualWeight" in out
    assert "no run artifact was written" in out
    assert "--output went unused" not in out
    assert "Monthly Returns" not in out


def test_an_output_root_is_answered_rather_than_ignored(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from ohlryn.cli import main

    assert (
        main(
            [
                "backtest",
                "--config",
                str(_document(tmp_path)),
                "--output",
                str(tmp_path / "runs"),
            ]
        )
        == 0
    )

    out = capsys.readouterr().out
    # 어디에 쓸지 물은 운영자는 이제 어디에 썼는지를 답으로 받는다. 이
    # 테스트는 2026-09-19 까지 그 반대를 고정했고, 그때의 정답은 "아무것도
    # 안 쓴다고 **말은 한다**" 였다 -- 플래그를 조용히 무시하지 않는 것이
    # 지킬 것이었기 때문이다. 이제 지킬 것은 실제로 쓰는 것이다.
    assert "no run artifact was written" not in out
    assert "--output went unused" not in out
    assert "run_id: " in out and "artifact: " in out

    published = next((tmp_path / "runs").glob("*/manifest.json")).parent
    assert (published / "data" / "equity.parquet").exists()

    # 그리고 쓴 것을 이 레포의 독자가 다시 읽는다. 쓸 수는 있고 읽을 수는
    # 없는 영수증은 영수증이 아니다.
    from ohlryn.backtest import ArtifactReader, DatasetState

    model = ArtifactReader().read(published)
    assert model.equity_availability.state is DatasetState.PRESENT
    assert model.trades_availability.state is DatasetState.PRESENT
    assert model.source.reporting_currency == "USD"


def test_without_an_output_root_the_run_still_says_it_left_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """어디에 쓸지 묻지 않았어도 남긴 것이 없다는 사실은 그대로다."""

    from ohlryn.cli import main

    assert main(["backtest", "--config", str(_document(tmp_path))]) == 0

    out = capsys.readouterr().out
    assert out.count("no run artifact was written") == 1
    assert not (tmp_path / "runs").exists()


def test_a_commented_document_reaches_the_allocation_engine(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """이 레포의 config 는 전부 .jsonc 다 — 라우팅이 엔진보다 엄격하면 안 된다."""

    from ohlryn.cli import main

    path = tmp_path / "allocation.jsonc"
    path.write_text(
        "{\n"
        "  // 어느 계좌를 보는지 적어 두는 자리\n"
        '  "allocation": {\n'
        f'    "workspace": "{_workspace(tmp_path)}",\n'
        '    "strategy": "EqualWeight",\n'
        '    "universe": ["SPY", "QQQ"],\n'
        f'    "data": {{"directory": "{_candles(tmp_path, ("SPY", "QQQ"))}"}},\n'
        "  }\n"
        "}\n",
        encoding="utf-8",
    )

    assert main(["backtest", "--config", str(path)]) == 0
    out = capsys.readouterr().out
    # 주석 하나로 캔들 엔진에 떨어지면 "unknown top-level field: allocation" 이
    # 나온다 — 아는 필드인데, 거기까지 못 간 것이다.
    assert "strategy: EqualWeight" in out


def test_a_candle_document_still_reaches_the_candle_engine(tmp_path: Path) -> None:
    """기존 config 는 새 필드를 배우지 않아도 그대로 돈다."""

    from ohlryn.backtest.allocation.run import is_allocation_document

    assert is_allocation_document({"strategies": [], "instruments": []}) is False
    assert is_allocation_document({"allocation": {}}) is True


def test_a_document_that_is_both_is_named_rather_than_ranked(tmp_path: Path) -> None:
    from ohlryn.backtest.allocation.run import AllocationBacktestError, read_request

    # 우선순위 규칙을 배우게 하는 대신 실수라고 말한다.
    with pytest.raises(AllocationBacktestError, match="cannot be both"):
        read_request({"allocation": {}, "strategies": []})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("initial_capital", "10k"),
        ("commission_rate", None),
        ("frequency", 7),
        ("currency", None),
    ],
)
def test_a_malformed_field_is_named_whichever_one_it_is(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], field: str, value: object
) -> None:
    """같은 문서, 같은 종류의 실수인데 어느 키냐로 exit code 가 갈리면 안 된다."""

    from ohlryn.cli import main

    assert main(["backtest", "--config", str(_document(tmp_path, **{field: value}))]) == 2
    err = capsys.readouterr().err
    assert field in err
    # float() 이 새어 나가면 'could not convert string to float' 에 exit 1 이다.
    assert "could not convert" not in err


def test_a_universe_the_candle_directory_cannot_fill_is_named(tmp_path: Path) -> None:
    from ohlryn.backtest.allocation.run import (
        AllocationBacktestError,
        load_price_data,
        read_request,
    )

    document = json.loads(_document(tmp_path, universe=["SPY", "QQQ", "IWM"]).read_text())

    # 조용히 빼면 아무도 요청하지 않은 포트폴리오의 수익률을 보고한다.
    with pytest.raises(AllocationBacktestError, match="IWM"):
        load_price_data(read_request(document))


def test_the_same_strategy_object_serves_both_engines(tmp_path: Path) -> None:
    """이 프레임워크의 주장을 한 줄로 고정한다."""

    from ohlryn.application.allocation.document import load_strategy as load_for_live
    from ohlryn.application.allocation.document import read_request as read_live
    from ohlryn.backtest.allocation.run import execute, load_price_data
    from ohlryn.backtest.allocation.run import load_strategy as load_for_backtest
    from ohlryn.backtest.allocation.run import read_request as read_backtest

    backtest_request = read_backtest(json.loads(_document(tmp_path).read_text()))
    live_document = tmp_path / "live.json"
    live_document.write_text(
        json.dumps(
            {
                "account": {
                    "credentials": {
                        "app_key_env": "K",
                        "app_secret_env": "S",
                        "account_no_env": "A",
                    },
                    "expected_account_fingerprint": "a" * 64,
                    "state_directory": str(tmp_path / "state"),
                },
                "strategy": {
                    "workspace": str(tmp_path / "workspace"),
                    "name": "EqualWeight",
                    "universe": ["SPY", "QQQ"],
                },
                "plan": {"capital_utilization_pct": 95, "rebalance_tolerance_pct": 1},
            }
        ),
        encoding="utf-8",
    )

    backtest_strategy = load_for_backtest(backtest_request)
    live_strategy = load_for_live(read_live(live_document))

    # 두 경로가 같은 소스의 같은 전략을 찾는다. 객체가 같을 수는 없다 --
    # 실제로도 두 프로세스다 -- 이므로 같은 것은 계약과 답이다.
    assert type(backtest_strategy).__name__ == type(live_strategy).__name__ == "EqualWeight"
    assert isinstance(live_strategy, IAllocationStrategy)

    context = AllocationContext(
        as_of=datetime(2025, 1, 31, tzinfo=UTC),
        price_data=load_price_data(backtest_request),
        params={},
    )
    assert backtest_strategy.compute_weights(context) == live_strategy.compute_weights(context)

    # 그리고 라이브가 로드한 그 객체가 백테스트 엔진에 그대로 들어간다.
    assert execute(backtest_request, live_strategy) is not None

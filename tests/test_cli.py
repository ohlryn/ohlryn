from __future__ import annotations

import json
import re
import shlex
from pathlib import Path
from types import SimpleNamespace

import pytest
from _example_artifact import assert_example_artifact

from ohlryn import __version__
from ohlryn.application.root import OHLRYN_ROOT_ENV
from ohlryn.cli import DEPLOY_ENV, build_parser, main

_EXAMPLES = Path(__file__).parents[1] / "examples"
_EXAMPLE = _EXAMPLES / "engine-backtest"
# Each committed example, and the identity its published golden was taken under.
_COMMITTED_EXAMPLES = {
    "engine-backtest": ("example-run", "2026-01-02T00:00:00Z"),
    "guide-walkthrough": ("walkthrough", "2026-07-01T00:00:00Z"),
}


def test_deploy_commands_default_to_ohlryn_deploy_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ohlryn.cli as cli

    manifest = tmp_path / "operator.toml"
    monkeypatch.setenv(DEPLOY_ENV, str(manifest))
    # The default is resolved when the command runs, not when the parser is built.
    seen: list[Path] = []
    for name in (
        "run_deploy_dispatch_command",
        "run_rollback_command",
        "run_build_candidate_command",
        "run_prune_candidates_command",
    ):
        monkeypatch.setattr(cli, name, lambda args: seen.append(args.manifest) or 0)

    assert main(["deploy", "plan", "--bot", "alpha"]) == 0
    assert main(["deploy", "apply", "--bot", "alpha"]) == 0
    assert main(["rollback", "--bot", "alpha", "--to", "abc"]) == 0
    assert main(["build-candidate", "--bot", "alpha"]) == 0
    assert main(["prune-candidates"]) == 0
    assert seen == [manifest] * 5
    assert main(["deploy", "plan", "--deploy", "named.toml"]) == 0
    assert seen[-1] == Path("named.toml")


def test_build_candidate_engine_selects_the_backtest_backend_like_backtest_and_wfa() -> None:
    default = build_parser().parse_args(["build-candidate", "--bot", "alpha"])
    rust = build_parser().parse_args(["build-candidate", "--bot", "alpha", "--engine", "rust"])
    source = f"git+https://example.com/ohlryn.git@{'a' * 40}"
    pinned = build_parser().parse_args(
        ["build-candidate", "--bot", "alpha", "--engine-source", source]
    )

    assert (default.engine, default.engine_source) == ("python", None)
    assert rust.engine == "rust"
    assert (pinned.engine, pinned.engine_source) == ("python", source)


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (f"git+https://example.com/ohlryn.git@{'a' * 40}", "use --engine-source"),
        ("java", "invalid choice: 'java'"),
    ],
)
def test_build_candidate_engine_refuses_a_source_or_unknown_backend(
    value: str, message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as raised:
        build_parser().parse_args(["build-candidate", "--bot", "alpha", "--engine", value])

    assert raised.value.code == 2
    assert message in capsys.readouterr().err


def test_build_candidate_engine_rust_without_a_provider_is_refused_not_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store = tmp_path / "store"
    bot = SimpleNamespace(name="demo", is_local=True, candidate_root=store, repository=tmp_path)
    monkeypatch.setattr(
        "ohlryn.application.live.deploy.load_deploy_manifest",
        lambda _path: SimpleNamespace(bot=lambda _name: bot, candidate_backtest=True),
    )

    argv = ["build-candidate", "--deploy", str(tmp_path / "deploy.toml"), "--bot", "demo"]
    assert main([*argv, "--engine", "rust"]) == 2

    captured = capsys.readouterr()
    assert "--engine rust" in captured.err
    assert "'rust' is not installed" in captured.err
    assert "does not fall back to python" in captured.err
    assert "no candidate was sealed" in captured.err
    assert captured.out == ""
    assert not store.exists()


def test_build_candidate_names_an_external_backend_and_offers_its_deploy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ohlryn.application.live.build_candidate import BuiltCandidate

    bot = SimpleNamespace(is_local=True, candidate_root=tmp_path)
    monkeypatch.setattr(
        "ohlryn.application.live.deploy.load_deploy_manifest",
        lambda _path: SimpleNamespace(bot=lambda _name: bot, candidate_backtest=True),
    )
    requested = {}

    def build(_bot, **options):
        requested.update(options)
        summary = {"reports": [], "backend": {"name": "test.rust", "version": "0.1.0"}}
        return BuiltCandidate("capsule-digest", "candidate-digest", summary)

    monkeypatch.setattr("ohlryn.application.live.build_candidate.build_candidate_for_bot", build)

    argv = ["build-candidate", "--deploy", str(tmp_path / "deploy.toml"), "--bot", "demo"]
    assert main([*argv, "--engine", "rust"]) == 0

    out = capsys.readouterr().out
    assert requested["backend"] == "rust"
    assert "Verification backtest (local, test.rust 0.1.0; a check, not a forecast):" in out
    assert "--bot demo --candidate candidate-digest" in out


def test_deploy_history_reads_every_remote_bot_or_one_selected_bot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    remote_a = SimpleNamespace(name="bot-a", server="primary", is_local=False)
    remote_b = SimpleNamespace(name="bot-b", server="primary", is_local=False)
    local = SimpleNamespace(name="local-a", server=None, is_local=True)
    server = SimpleNamespace(name="primary", managed_root=Path("/srv/ohlryn/runtime"))
    bots = {bot.name: bot for bot in (remote_a, remote_b, local)}
    manifest = SimpleNamespace(
        bots=bots,
        bot=lambda name: bots[name],
        server=lambda name: server if name == "primary" else None,
    )
    monkeypatch.setattr(
        "ohlryn.application.live.deploy.load_deploy_manifest", lambda _path: manifest
    )
    calls: list[str] = []

    def events(_server, _root, bot: str) -> list[dict]:
        calls.append(bot)
        return [
            {
                "kind": "installed-release-registry-event",
                "schema_version": 1,
                "bot": bot,
                "action": "activate",
                "candidate_digest": ("a" if bot == "bot-a" else "b") * 64,
                "recorded_at": (
                    "2026-09-28T00:00:02Z" if bot == "bot-a" else "2026-09-28T00:00:01Z"
                ),
                "state": {},
            }
        ]

    monkeypatch.setattr(
        "ohlryn.application.live.remote_materialize.read_remote_registry_events", events
    )
    manifest_path = tmp_path / "deploy.toml"

    assert main(["deploy", "history", "--deploy", str(manifest_path)]) == 0

    assert calls == ["bot-a", "bot-b"]
    output = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [event["bot"] for event in output] == ["bot-b", "bot-a"]

    calls.clear()
    assert (
        main(
            [
                "deploy",
                "history",
                "--deploy",
                str(manifest_path),
                "--bot",
                "bot-a",
            ]
        )
        == 0
    )
    assert calls == ["bot-a"]


def test_doctor_reports_ok(capsys) -> None:
    """doctor 명령이 설치 상태를 확인하고 성공 코드를 반환한다."""
    assert main(["doctor"]) == 0

    out = capsys.readouterr().out
    assert "Ohlryn" in out
    assert "status: ok" in out


def test_doctor_names_every_input_a_run_reads(capsys) -> None:
    """doctor가 'ok'라고 답하려면 런이 실제로 여는 것을 확인했어야 한다.

    이 명령의 유일한 쓸모는 백테스트를 돌리기 전에 설치가 온전한지 답하는
    것이다. 아무것도 열어보지 않고 ok를 내면, 첫 런이 임포트에서 죽는
    설치를 건강하다고 보고하게 된다.
    """
    assert main(["doctor"]) == 0

    out = capsys.readouterr().out
    for reader in ("pandas", "numpy", "pandas_market_calendars", "pyarrow"):
        assert reader in out


def test_doctor_fails_when_a_reader_a_run_needs_is_missing(capsys, monkeypatch) -> None:
    """읽을 수 없는 형식이 있으면 ok가 아니다."""
    from ohlryn import cli

    monkeypatch.setattr(cli, "_import_module", _refusing_import({"pyarrow"}))

    assert main(["doctor"]) == 1

    out = capsys.readouterr().out
    assert "status: error" in out
    assert "pyarrow" in out
    # 무엇이 없는지 말했으면 어떻게 채우는지도 말해야 한다.
    assert "pip install" in out


def test_doctor_checks_a_config_without_running_it(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    """실행 전에 거부될 것은 실행 없이 물어볼 수 있어야 한다.

    이 명령이 생기기 전에는 6개월치 백테스트를 다 돌린 뒤에야 오타 하나로
    거부당하는지 알 수 있었다.
    """
    walkthrough = _EXAMPLES / "guide-walkthrough"
    monkeypatch.setenv(OHLRYN_ROOT_ENV, str(walkthrough))

    assert main(["doctor", "--config", str(walkthrough / "config.jsonc")]) == 0

    out = capsys.readouterr().out
    assert "status: ok" in out
    # 전략과 그 전략이 여는 파일이 이름으로 나온다.
    assert "crossover-spot" in out
    assert "DEMO_USDT-1d.feather" in out
    assert "passed the capability preflight" in out
    # 아무것도 발행하지 않는다.
    assert not list(tmp_path.iterdir())


def test_doctor_checks_each_strategys_effective_candle_source(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    config = _walkthrough_config(
        tmp_path,
        lambda document: document["strategies"][0].update(data={"exchange": "bybit"}),
    )
    bybit = config.parent / "data" / "bybit"
    bybit.mkdir()
    shutil.copyfile(
        config.parent / "data" / "demo-venue" / "DEMO_USDT-1d.feather",
        bybit / "DEMO_USDT-1d.feather",
    )
    monkeypatch.setenv(OHLRYN_ROOT_ENV, str(config.parent))

    assert main(["doctor", "--config", str(config)]) == 0

    out = capsys.readouterr().out
    assert "bybit/DEMO_USDT-1d.feather" in out
    assert "demo-venue/futures/DEMOPERP_USDT_USDT-1d-futures.feather" in out


@pytest.mark.parametrize("venue", ["binance", "bybit"])
def test_committed_mixed_source_example_runs_and_doctor_names_fx(
    venue: str, tmp_path: Path, capsys
) -> None:
    example = _EXAMPLES / "mixed-source-backtest"
    config = example / f"{venue}-us.jsonc"
    data = example / "data"

    assert main(["doctor", "--config", str(config), "--data", str(data)]) == 0
    check = capsys.readouterr().out
    assert "FX USD->USDT: fixed_rate, rate 1" in check
    assert f"/{venue}/futures/" in check
    assert "/stocks/us/1d/AAPL.parquet" in check

    assert (
        main(
            [
                "backtest",
                "--config",
                str(config),
                "--data",
                str(data),
                "--output",
                str(tmp_path),
                "--run-id",
                f"{venue}-us",
                "--created-at",
                "2026-01-08T00:00:00Z",
                "--no-report",
            ]
        )
        == 0
    )
    manifest = json.loads((tmp_path / f"{venue}-us" / "manifest.json").read_text())
    assert manifest["reporting_currency"] == "USDT"
    assert manifest["spec"]["account"]["fx_conversion"]["rates"][0]["rate"] == 1
    assert set(manifest["data_fingerprints"]) == {"AAPL", "BTC/USDT:USDT"}


def test_committed_signal_inputs_example_runs_and_doctor_lists_each_layer(
    tmp_path: Path, capsys
) -> None:
    example = _EXAMPLES / "signal-inputs"
    config = example / "binance-fund-signals.jsonc"
    data = example / "data"

    assert main(["doctor", "--config", str(config), "--data", str(data)]) == 0
    check = capsys.readouterr().out
    assert "signal  SPY" in check
    assert "/eodhd/us/1d/SPY.parquet  (eodhd)" in check
    assert "/kis/us/1d/TLT.parquet  (kis)" in check

    assert (
        main(
            [
                "backtest",
                "--config",
                str(config),
                "--data",
                str(data),
                "--output",
                str(tmp_path),
                "--run-id",
                "signals",
                "--created-at",
                "2026-04-01T00:00:00Z",
                "--no-report",
            ]
        )
        == 0
    )
    manifest = json.loads((tmp_path / "signals" / "manifest.json").read_text())
    # The funds are read, never traded: only the contracts carry fingerprints.
    assert set(manifest["data_fingerprints"]) == {"SPY/USDT:USDT", "TLT/USDT:USDT"}
    assert set(manifest["input_sources"]) == {"signal:us:eodhd:SPY:1d", "signal:us:eodhd:TLT:1d"}
    layers = manifest["input_sources"]["signal:us:eodhd:SPY:1d"]["layers"]
    assert [layer["source"] for layer in layers] == ["eodhd", "kis"]


def test_doctor_names_the_candle_file_a_config_points_at_but_does_not_have(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    """경로는 venue·종목 id·timeframe 셋으로 조립된다.

    셋 중 하나가 디렉터리와 다르게 적히는 것이 가장 흔한 실수이고, 해결책은
    엔진이 무엇을 열려 했는지 보여주는 것뿐이다.
    """
    config = _walkthrough_config(tmp_path, lambda document: _retime(document, "4h"))
    monkeypatch.setenv(OHLRYN_ROOT_ENV, str(config.parent))

    assert main(["doctor", "--config", str(config)]) == 1

    out = capsys.readouterr().out
    assert "MISSING" in out
    assert "DEMO_USDT-4h.feather" in out
    assert "status: error" in out


def test_doctor_names_the_candles_session_candles_are_built_from(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    """세션 봉 전략은 일봉 파일 말고 세션 봉을 만드는 원천 봉 파일도 읽는다."""

    def sessions(document: dict) -> None:
        for strategy in document["strategies"]:
            strategy.update(calendar="nyse_rth", session_bars_from="30m")

    config = _walkthrough_config(tmp_path, sessions)
    monkeypatch.setenv(OHLRYN_ROOT_ENV, str(config.parent))

    assert main(["doctor", "--config", str(config)]) == 1

    out = capsys.readouterr().out
    assert "ok      DEMO/USDT" in out and "DEMO_USDT-1d.feather" in out
    assert "MISSING DEMO/USDT" in out and "DEMO_USDT-30m.feather" in out


def test_doctor_reports_a_refusal_the_run_would_have_reached(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _walkthrough_config(
        tmp_path,
        lambda document: document["strategies"][0].update(strategy_params={"fast_ma": 10}),
    )
    monkeypatch.setenv(OHLRYN_ROOT_ENV, str(config.parent))

    assert main(["doctor", "--config", str(config)]) == 1

    out = capsys.readouterr().out
    assert "refused: strategy 'crossover-spot' sets fast_ma" in out
    assert "Traceback" not in out


def _retime(document: dict, timeframe: str) -> None:
    for strategy in document["strategies"]:
        strategy["timeframe"] = timeframe


def _walkthrough_config(tmp_path: Path, mutate) -> Path:
    import shutil

    from ohlryn.config import parse_jsonc

    source = _EXAMPLES / "guide-walkthrough"
    root = tmp_path / "example"
    shutil.copytree(source, root, ignore=shutil.ignore_patterns("expected"))
    document = json.loads(json.dumps(parse_jsonc((source / "config.jsonc").read_text("utf-8"))))
    mutate(document)
    config = root / "config.json"
    config.write_text(json.dumps(document), encoding="utf-8")
    return config


@pytest.mark.parametrize("example", sorted(_COMMITTED_EXAMPLES))
def test_backtest_publishes_the_committed_example(example: str, tmp_path: Path, capsys) -> None:
    """커밋된 예제는 어느 디렉터리에서 실행하든 자기 골든을 재생산한다.

    가이드가 인용하는 수치는 전부 이 아티팩트에서 나온다. 재현되지 않으면
    가이드가 존재하지 않는 런을 서술하는 것이다.
    """
    root = _EXAMPLES / example
    run_id, created_at = _COMMITTED_EXAMPLES[example]

    exit_code = main(
        [
            "backtest",
            "--config",
            str(root / "config.jsonc"),
            "--output",
            str(tmp_path),
            "--data",
            str(root / "data"),
            "--run-id",
            run_id,
            "--created-at",
            created_at,
        ]
    )

    assert exit_code == 0
    assert f"run_id: {run_id}" in capsys.readouterr().out

    assert_example_artifact(tmp_path / run_id, root / "expected", engine_version=__version__)


def test_backtest_reads_the_machine_root_data_not_the_config_checkout(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    config = _walkthrough_config(tmp_path, lambda _document: None)
    config_data = config.parent / "data"
    shared_root = tmp_path / "ohlryn"
    shutil.copytree(config_data, shared_root / "data")
    shutil.rmtree(config_data)
    monkeypatch.setenv(OHLRYN_ROOT_ENV, str(shared_root))

    exit_code = main(
        ["backtest", "--config", str(config), "--output", str(tmp_path / "runs"), "--no-report"]
    )

    assert exit_code == 0, capsys.readouterr().err


def test_the_walkthrough_data_is_what_its_generator_writes(tmp_path: Path) -> None:
    """예제 데이터는 커밋된 바이트이자 재생성 가능한 산출물이다.

    생성기가 다른 것을 쓰기 시작하면, 다음 사람이 그걸 돌려 골든을 깨뜨리고
    원인을 자기 변경에서 찾게 된다. 단, writer release는 입력의 일부가 아니다.
    """
    import importlib.util
    import json
    import shutil

    import pyarrow.feather as feather

    root = _EXAMPLES / "guide-walkthrough"
    staged = tmp_path / "guide-walkthrough"
    shutil.copytree(root, staged)
    shutil.rmtree(staged / "data")

    spec = importlib.util.spec_from_file_location("_walkthrough_make_data", staged / "make_data.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.main()

    for committed in sorted((root / "data").rglob("*.feather")):
        regenerated = staged / "data" / committed.relative_to(root / "data")
        pandas_metadata = json.loads(feather.read_table(regenerated).schema.metadata[b"pandas"])
        assert "version" not in pandas_metadata["creator"]
        assert regenerated.read_bytes() == committed.read_bytes(), committed.name


def test_a_refused_capability_is_reported_as_an_error_not_a_traceback(
    tmp_path: Path, capsys
) -> None:
    """capability preflight 거부는 이 제품의 대표 fail-closed 게이트다.

    거부 사유는 정확한데 전달이 traceback이면, 사용자는 자기가 무엇을
    잘못했는지가 아니라 엔진 내부 프레임 30줄을 먼저 읽는다.
    """
    config, _ = _example_with_strategy(
        tmp_path,
        class_name="FilteringStrategy",
        source=_STRATEGY_USING_AN_UNSUPPORTED_CALLBACK,
    )

    exit_code = main(
        [
            "backtest",
            "--config",
            str(config),
            "--output",
            str(tmp_path / "runs"),
            "--data",
            str(config.parent / "data"),
        ]
    )

    assert exit_code == 2
    captured = capsys.readouterr()
    assert captured.err.startswith("backtest error: ")
    assert "strategy.filters" in captured.err
    assert "unsupported" in captured.err
    assert "Traceback" not in captured.err


def test_a_broken_schedule_is_reported_as_an_error_not_a_traceback(tmp_path: Path, capsys) -> None:
    """구간 계약 위반도 같은 경계에서 답한다."""
    config, _ = _example_with_strategy(
        tmp_path,
        class_name="ExampleStrategy",
        source=(_EXAMPLE / "workspace" / "strategies" / "example.py").read_text(encoding="utf-8"),
        strategy_extra={
            "parameter_schedule": [
                {
                    "start": "2026-01-01T05:00:00Z",
                    "end": "2026-01-01T09:00:00Z",
                    "params": {"stake_amount": 100.0},
                },
                {
                    "start": "2026-01-01T00:00:00Z",
                    "end": "2026-01-01T04:00:00Z",
                    "params": {"stake_amount": 200.0},
                },
            ]
        },
    )

    exit_code = main(
        [
            "backtest",
            "--config",
            str(config),
            "--output",
            str(tmp_path / "runs"),
            "--data",
            str(config.parent / "data"),
        ]
    )

    assert exit_code == 2
    captured = capsys.readouterr()
    assert captured.err.startswith("backtest error: ")
    assert "Traceback" not in captured.err


def test_engine_diagnostics_stay_off_the_machine_readable_stream(tmp_path: Path, capsys) -> None:
    """런 진단은 stdout의 기계 판독 요약과 섞이지 않는다.

    stdout은 `run_id`/`trades`/`artifact` 세 줄이 전부여야 파이프로 읽힌다.
    """
    config, _ = _example_with_strategy(
        tmp_path,
        class_name="ExampleStrategy",
        source=(_EXAMPLE / "workspace" / "strategies" / "example.py").read_text(encoding="utf-8"),
        account_cash=10,
    )

    assert (
        main(
            [
                "backtest",
                "--config",
                str(config),
                "--output",
                str(tmp_path / "runs"),
                "--data",
                str(config.parent / "data"),
            ]
        )
        == 0
    )

    captured = capsys.readouterr()
    identity = captured.out.splitlines()[:3]
    assert [line.split(":", 1)[0] for line in identity] == ["run_id", "trades", "artifact"]
    assert "capital" in captured.err.lower()
    # 진단은 요약과도 섞이지 않는다.
    assert "capital" not in captured.out.lower()


def test_a_finished_run_prints_how_it_did(tmp_path: Path, capsys) -> None:
    """백테스트는 성과를 묻는 명령이다. 그 답을 두 번째 명령 뒤에 두지 않는다."""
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
                "--run-id",
                "walkthrough",
                "--created-at",
                "2026-07-01T00:00:00Z",
            ]
        )
        == 0
    )

    out = capsys.readouterr().out
    # 무엇을 벌었고, 어떻게 거래했고, 어떻게 자랐고, 얼마나 빠졌는가.
    for label in ("ROI", "CAGR", "Win Rate", "Market In Time", "MDD", "Trades"):
        assert label in out, label
    # 요약이 답이다. 묶음별 원자료를 함께 쏟아 놓지 않는다.
    assert "generic-summary" not in out
    assert "trade-quality" not in out
    # 판정에 쓰는 전체 리포트가 순서대로 나온다: 요약, 통계 검증, 연간표, 월간 격자.
    sections = [
        out.index(title)
        for title in ("Time Range:", "Statistical checks", "Yearly returns", "Monthly returns")
    ]
    assert sections == sorted(sections)
    assert "R Multiple" in out
    assert "Commission: -23.3 │ Slippage: -7.2 │ Funding: -121.1" in out
    assert "P&L Impact:" in out
    # 월별 성적은 목록이 아니라 연×월 격자다 -- 나쁜 달을 읽지 않고 보게 한다.
    plain = re.sub(r"\x1b\[[0-9;]*m", "", out)
    grid = [line for line in plain.splitlines() if line.startswith("2026  |")]
    assert len(grid) == 1
    # 총합 + 12개월, 그리고 관측이 없는 달은 값이 아니라 공백이다.
    assert grid[0].count("|") == 14
    assert grid[0].startswith("2026  | 13.84% |  0.0%  | 1.22%")
    assert grid[0].endswith("|        |")
    assert shlex.split(out.splitlines()[-1].removeprefix("Open report: ")) == [
        "ohlryn",
        "report",
        str(tmp_path / "walkthrough"),
        "--open",
        "--data",
        str(_EXAMPLES / "guide-walkthrough" / "data"),
    ]


def test_backtest_report_is_boolean_and_old_named_metric_arguments_are_rejected(capsys) -> None:
    assert build_parser().parse_args(["backtest", "--config", "a.json", "--report"]).report is True
    with pytest.raises(SystemExit) as raised:
        build_parser().parse_args(
            ["backtest", "--config", "a.json", "--report", "gross-attribution"]
        )
    assert raised.value.code == 2
    assert "argument CONFIG: not allowed with argument --config" in capsys.readouterr().err


def test_a_run_can_publish_without_printing_a_metric_set(tmp_path: Path, capsys) -> None:
    """기계가 읽는 쪽은 아티팩트다. 요약을 끄고도 런은 그대로 발행된다."""
    assert (
        main(
            [
                "backtest",
                "--config",
                str(_EXAMPLE / "config.jsonc"),
                "--output",
                str(tmp_path),
                "--data",
                str(_EXAMPLE / "data"),
                "--no-report",
            ]
        )
        == 0
    )

    captured = capsys.readouterr()
    assert "generic-summary" not in captured.out
    assert captured.out.count("\n") == 3
    assert "Open report: ohlryn report " in captured.err


def test_viewer_failure_preserves_finished_artifact_and_prints_reopen_command(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    def fail(*args, **kwargs):
        raise OSError("opener failed")

    monkeypatch.setattr("ohlryn.backtest.report_session.open_report_session", fail)
    exit_code = main(
        [
            "backtest",
            "--config",
            str(_EXAMPLE / "config.jsonc"),
            "--output",
            str(tmp_path),
            "--data",
            str(_EXAMPLE / "data"),
            "--report",
            "--no-report",
            "--run-id",
            "view",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 0
    assert (tmp_path / "view/manifest.json").is_file()
    assert "artifact:" in captured.out
    assert "opener failed" in captured.err
    assert "Retry: ohlryn report" in captured.err and "--open --data" in captured.err
    assert "ROI" not in captured.out


def test_report_lists_every_registered_metric_set(capsys) -> None:
    """등록된 definition은 CLI에서 열거된다 — Python을 열지 않고도 무엇이 있는지 안다."""
    from ohlryn.backtest import REPORT_DEFINITIONS

    assert main(["report", "--list"]) == 0

    listed = capsys.readouterr().out.split()
    assert listed == list(REPORT_DEFINITIONS.definition_ids())


def test_report_builds_a_metric_set_over_a_published_artifact(tmp_path: Path, capsys) -> None:
    """아티팩트는 정본 원자료이고 리포트는 그 위의 질의다."""
    _publish_example(tmp_path)
    capsys.readouterr()

    assert main(["report", str(tmp_path / "example-run"), "--definition", "generic-summary"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert [report["definition_id"] for report in payload] == ["generic-summary"]
    assert payload[0]["run_id"] == "example-run"
    assert payload[0]["metrics"]["trade_count"]["value"] == 2


def test_report_keeps_each_metric_s_availability(tmp_path: Path, capsys) -> None:
    """3-state를 스칼라로 좁히면 '측정하지 못했다'와 '0이었다'가 한 값이 된다."""
    _publish_example(tmp_path)
    capsys.readouterr()

    assert (
        main(
            [
                "report",
                str(tmp_path / "example-run"),
                "--definition",
                "trade-quality",
            ]
        )
        == 0
    )

    metrics = json.loads(capsys.readouterr().out)[0]["metrics"]
    assert {"state", "value", "unit", "reason"} == set(next(iter(metrics.values())))
    states = {metric["state"] for metric in metrics.values()}
    assert states <= {"present", "not_applicable", "unavailable"}


def test_report_without_a_definition_builds_every_registered_set(tmp_path: Path, capsys) -> None:
    from ohlryn.backtest import REPORT_DEFINITIONS

    _publish_example(tmp_path)
    capsys.readouterr()

    assert main(["report", str(tmp_path / "example-run")]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert [report["definition_id"] for report in payload] == list(
        REPORT_DEFINITIONS.definition_ids()
    )


@pytest.mark.parametrize(
    "argv, expected",
    [
        (["report", "/nonexistent-artifact"], "run artifact path"),
        (["report"], "state the artifact directory"),
    ],
)
def test_report_refusals_are_errors_not_tracebacks(argv, expected, capsys) -> None:
    assert main(argv) == 2

    err = capsys.readouterr().err
    assert err.startswith("report error: ")
    assert expected in err
    assert "Traceback" not in err


def test_report_refuses_an_unregistered_definition(tmp_path: Path, capsys) -> None:
    _publish_example(tmp_path)
    capsys.readouterr()

    assert main(["report", str(tmp_path / "example-run"), "--definition", "nope"]) == 2

    assert "unknown report definition" in capsys.readouterr().err


def _publish_example(tmp_path: Path) -> None:
    assert (
        main(
            [
                "backtest",
                "--config",
                str(_EXAMPLE / "config.jsonc"),
                "--output",
                str(tmp_path),
                "--data",
                str(_EXAMPLE / "data"),
                "--run-id",
                "example-run",
                "--created-at",
                "2026-01-02T00:00:00Z",
            ]
        )
        == 0
    )


_STRATEGY_USING_AN_UNSUPPORTED_CALLBACK = """
from __future__ import annotations

from ohlryn.strategy import IStrategy


class FilteringStrategy(IStrategy):
    can_short = False

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = 0
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = 0
        return rows

    async def apply_filters(self, *args, **kwargs):
        return None
"""


def _refusing_import(missing: set[str]):
    import importlib

    def _import(name: str):
        if name in missing:
            raise ImportError(f"No module named {name!r}")
        return importlib.import_module(name)

    return _import


def _example_with_strategy(
    tmp_path: Path,
    *,
    class_name: str,
    source: str,
    strategy_extra: dict | None = None,
    account_cash: int | None = None,
) -> tuple[Path, Path]:
    """Copy the committed example into ``tmp_path`` with one thing changed."""

    import shutil

    root = tmp_path / "example"
    shutil.copytree(_EXAMPLE, root, ignore=shutil.ignore_patterns("expected"))
    (root / "workspace" / "strategies" / "example.py").write_text(source, encoding="utf-8")

    from ohlryn.config import parse_jsonc

    config = json.loads(json.dumps(parse_jsonc((_EXAMPLE / "config.jsonc").read_text("utf-8"))))
    config["strategies"][0]["class_name"] = class_name
    config["strategies"][0].update(strategy_extra or {})
    if account_cash is not None:
        config["account"]["initial_cash"] = account_cash
    path = root / "config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path, root


@pytest.mark.parametrize("argv", [["--version"], []])
def test_the_parser_answers_without_a_subcommand(argv: list[str]) -> None:
    """`--version`은 종료하고, 인자 없는 호출은 도움말을 낸다."""
    if argv == ["--version"]:
        with pytest.raises(SystemExit) as exit_info:
            main(argv)
        assert exit_info.value.code == 0
    else:
        assert main(argv) == 0


def test_doctor_refuses_a_missing_declared_informative_series(tmp_path, capsys):
    from ohlryn.config import parse_jsonc

    example = _EXAMPLES / "guide-walkthrough"
    document = parse_jsonc((example / "config.jsonc").read_text())
    document["workspace"]["path"] = str(example / "workspace")
    document["strategies"][0]["informative_timeframes"] = ["4d"]
    config = tmp_path / "config.json"
    config.write_text(json.dumps(document))
    assert main(["doctor", "--config", str(config), "--data", str(example / "data")]) == 1
    assert "4d" in capsys.readouterr().out


def test_bare_report_preserves_the_entire_default_terminal_result_table(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(
        "ohlryn.backtest.report_session.open_report_session", lambda *args, **kwargs: None
    )
    assert (
        main(
            [
                "backtest",
                "--config",
                str(_EXAMPLES / "guide-walkthrough/config.jsonc"),
                "--data",
                str(_EXAMPLES / "guide-walkthrough/data"),
                "--output",
                str(tmp_path),
                "--report",
                "--plain",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    for section in (
        "Time Range:",
        "Statistical checks",
        "Yearly returns",
        "Monthly returns",
        "Commission:",
        "P&L Impact:",
    ):
        assert section in out
    assert "crossover-spot" in out and "crossover-perp" in out
    assert "DEMO/USDT" in out and "DEMOPERP/USDT:USDT" in out
    assert "\x1b[" not in out

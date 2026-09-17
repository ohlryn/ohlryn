"""What `ohlryn live` answers before it is allowed to trade anything.

Every test here runs offline. The venue is a plugin the test supplies, no
credential is real, and nothing in this file can open a socket.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from _bot_configs import SERVING, with_strategy, write_bot, write_manifest, write_split_bot
from _safety_state import raw_safety_state, safety_state

from ohlryn.cli import main
from ohlryn.server.deployment import CredentialMissing

_DEMO_PLUGIN = '''
"""An in-process venue and strategy, for a run that must not reach a network."""

from datetime import UTC, datetime, timedelta

from ohlryn.live import (
    ExchangeOrder,
    IExchange,
    InstrumentCatalogEntry,
    InstrumentCatalogSnapshot,
    OrderStatus,
    TimeInForce,
)
from ohlryn.models.trade import OrderType


class DemoVenue(IExchange):
    name = "demo"
    REQUIRED_CREDENTIALS = ("api_key", "secret_key")
    INSTRUMENT_CATALOG_SUPPORTED = True

    def __init__(self, **credentials):
        self.credentials = credentials
        self.calls = []

    async def initialize(self):
        self.calls.append("initialize")

    async def close(self):
        self.calls.append("close")

    def get_min_order_quantity(self, symbol): return 0.001
    def get_min_notional_value(self, symbol): return 5.0
    def get_price_precision(self, symbol): return 2
    def get_instrument_catalog(self):
        return InstrumentCatalogSnapshot.from_entries([
            InstrumentCatalogEntry("BTC/USDT:USDT", "BTCUSDT", "USDT", "perpetual", "trading"),
            InstrumentCatalogEntry("ETH/USDT:USDT", "ETHUSDT", "USDT", "perpetual", "trading"),
        ], observed_at=datetime(2026, 9, 1, tzinfo=UTC))
    def supported_time_in_force(self, order_type):
        return frozenset({TimeInForce.GTC}) if order_type is OrderType.LIMIT else frozenset()

    async def set_leverage(self, symbol, leverage): return None
    async def set_margin_mode(self, symbol, margin_mode): return None
    async def get_balance(self, *, retry_rate_limit=True): return {}
    async def get_positions(self, *, retry_rate_limit=True): return []
    async def get_position(self, symbol): return None

    async def fetch_ohlcv(self, symbol, timeframe, limit=1000, since=None):
        import pandas as pd
        opened = datetime.now(tz=UTC).replace(minute=0, second=0, microsecond=0)
        dates = [opened - timedelta(hours=offset) for offset in reversed(range(limit))]
        return pd.DataFrame({
            "date": pd.DatetimeIndex(dates),
            "open": [100.0] * limit,
            "high": [101.0] * limit,
            "low": [99.0] * limit,
            "close": [100.0] * limit,
            "volume": [1.0] * limit,
        })

    async def get_current_price(self, symbol): return 100.0

    async def create_order(self, symbol, side, order_type, amount, client_order_id=None,
                           price=None, params=None, reduce_only=False):
        self.calls.append("create_order")
        raise AssertionError("the demo venue must never be asked to write")

    async def cancel_order(self, symbol, order_id=None, client_order_id=None):
        self.calls.append("cancel_order")
        raise AssertionError("the demo venue must never be asked to write")

    async def cancel_all_open_orders(self, symbol):
        self.calls.append("cancel_all_open_orders")
        raise AssertionError("the demo venue must never be asked to write")

    async def get_open_orders(self, symbol=None, *, retry_rate_limit=True): return []
    async def get_order(self, symbol, order_id=None, client_order_id=None): return None
    async def get_orders(self, symbol, start_date=None, end_date=None, limit=500): return []
    async def get_executions(self, symbol, order_id): return []


def make_connector(**credentials):
    return DemoVenue(**credentials)
'''


_DEMO_STRATEGY = '''
"""The strategy that run drives, in the workspace a class is found by name in."""

from ohlryn.strategy import IStrategy


class DemoStrategy(IStrategy):
    can_short = False

    async def calculate_indicators(self, pair, dataframe):
        return dataframe

    async def calculate_entry_trend(self, pair, dataframe):
        return dataframe

    async def calculate_exit_trend(self, pair, dataframe):
        return dataframe
'''


def _offline_run(tmp_path: Path, *, config: dict | None = None) -> Path:
    """One bot document, and the in-process venue and strategy it names.

    One file where there used to be three. The plugin goes into a workspace
    because that is where a class is found by name, which is how both modes
    find one.
    """

    workspace = tmp_path / "workspace"
    (workspace / "strategies").mkdir(parents=True, exist_ok=True)
    (workspace / "demo.py").write_text(_DEMO_PLUGIN, encoding="utf-8")
    (workspace / "strategies" / "demo_strategy.py").write_text(_DEMO_STRATEGY, encoding="utf-8")

    document = with_strategy(
        id="demo",
        class_name="DemoStrategy",
        data_requirements={
            "primary_timeframe": "1h",
            "informative_timeframes": [],
            "required_history_bars": 8,
            "event_timing": "closed-candle-only",
        },
        strategy_params={},
    )
    document["workspace"] = {"source": "external", "path": str(workspace)}
    document["venue"] = {**document["venue"], "connector": "demo:make_connector"}
    if config is not None:
        document.update(config)
    return write_bot(tmp_path, document, name="bot.jsonc")


def _offline_split_run(tmp_path: Path, **live_changes) -> tuple[Path, Path]:
    """The same offline bot, stated as a strategy document and a live document.

    The live document goes in its own directory, because that is where a
    deployment keeps it and because it is the arrangement that would expose a
    path resolved against the wrong file.
    """

    single = _offline_run(tmp_path)
    document = json.loads(single.read_text(encoding="utf-8"))
    # Removed so nothing in the test directory is a bot document but the pair.
    # A leftover single file is the one thing that could make a split test pass
    # for the wrong reason.
    single.unlink()
    return write_split_bot(tmp_path, document, live_directory=tmp_path / "deploy", **live_changes)


def test_live_run_logs_where_the_live_document_says(tmp_path: Path, monkeypatch) -> None:
    """런타임 디렉터리를 라이브 문서가 소유하므로 로그도 그 문서를 따라간다.

    두 변경이 각자 고정하지 못하는 조합이다 -- 문서 분리는 디렉터리가 어디서
    오는지를, 로깅 소유는 로그가 그 디렉터리로 가는지를 따로 고정한다. 합쳐진
    경로는 여기서만 지나간다.
    """

    from ohlryn.application.live.runtime_logs import RUNTIME_LOG_NAME

    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "demo-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "demo-secret")
    strategy, live = _offline_split_run(tmp_path, runtime={"directory": str(tmp_path / "state")})

    exit_code = main(
        [
            "live",
            "run",
            "--config",
            str(strategy),
            "--live",
            str(live),
            "--log-level",
            "INFO",
            "--max-ticks",
            "1",
        ]
    )

    assert exit_code == 0
    written = (tmp_path / "state" / RUNTIME_LOG_NAME).read_text(encoding="utf-8")
    assert "live run started" in written
    # 해석된 credential 은 실제로 로그를 지난 줄에도 없다.
    assert "demo-key" not in written
    assert "demo-secret" not in written


def _deployed(tmp_path: Path, **serving) -> Path:
    """The offline bot, stated as a split pair plus a manifest that serves it."""

    strategy, live = _offline_split_run(tmp_path)
    return write_manifest(
        tmp_path,
        bots={
            "bot-a": {
                "config": strategy.name,
                "live": str(live.relative_to(tmp_path)),
                "serving": {**SERVING, **serving},
            }
        },
    )


def test_live_run_serves_the_screen_the_manifest_asks_for(tmp_path: Path, monkeypatch) -> None:
    """A1 -- 매니페스트와 봇 이름만으로 봇이 뜨고 화면이 붙는다.

    설정값 플래그가 하나도 없다. 포트·origin·토큰 env 이름이 모두 문서에 있다.
    """

    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "demo-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "demo-secret")
    monkeypatch.setenv("OHLRYN_CONSOLE_TOKEN", "console-token-value-32-chars-long")
    manifest = _deployed(tmp_path)

    served: list[object] = []

    class _Recording:
        """Stands in for the transport, so the test needs no socket."""

        def __init__(self, app, *, host, port):
            served.append((app, host, port))

        async def serve(self) -> None:
            return None

    monkeypatch.setattr("ohlryn.server.service.ApiService", _Recording)

    exit_code = main(
        ["live", "run", "--deploy", str(manifest), "--bot", "bot-a", "--max-ticks", "1"]
    )

    assert exit_code == 0
    assert len(served) == 1
    app, host, port = served[0]
    assert (host, port) == ("127.0.0.1", 8014)
    # 엔진의 관측 API 와 화면의 읽기 라우트가 둘 다 한 앱에 있다 -- 한 프로세스가
    # 자기 API 와 자기 화면을 서빙한다는 것이 이 작업의 목적이다.
    #
    # 스키마에 대고 묻는다. `app.routes` 는 FastAPI 의 내부 표현이고, 0.141 부터
    # `include_router` 가 라우트를 펼쳐 담는 대신 경로가 없는 중첩 노드 하나로
    # 담는다. 그 노드를 헤집으면 이 단언은 다음 번 내부 변경에 또 깨진다.
    paths = set(app.openapi()["paths"])
    assert "/api/v1/snapshot" in paths
    assert any(path.startswith("/api/v1/console/") for path in paths)


def test_a_screen_that_cannot_be_served_stops_the_run_before_it_trades(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """serving 을 적었는데 포트를 못 잡으면 거래를 시작하지 않는다.

    "화면 없이 거래만" 은 serving 블록을 빼는 것으로 이미 말할 수 있으므로,
    적었다는 것은 화면도 필요하다고 말한 것이다. 못 지키면 조용히 다른 쪽이
    되는 대신 거절한다 -- 아무도 볼 수 없는 채로 도는 봇은 그 로그를 읽는
    수단까지 같이 죽어 있다.
    """

    import socket

    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "a-long-enough-demo-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "a-long-enough-demo-secret")
    monkeypatch.setenv("OHLRYN_CONSOLE_TOKEN", "console-token-value-32-chars-long")
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    holder.bind(("127.0.0.1", 0))
    holder.listen(1)
    try:
        manifest = _deployed(tmp_path, host="127.0.0.1", port=holder.getsockname()[1])

        # max-ticks 는 상한일 뿐이다 -- 올바른 동작은 틱을 하나도 돌지 않는다.
        # 없으면 이 테스트가 실패해야 할 자리에서 영원히 매달린다.
        exit_code = main(
            ["live", "run", "--deploy", str(manifest), "--bot", "bot-a", "--max-ticks", "1"]
        )

        captured = capsys.readouterr()
    finally:
        holder.close()

    assert exit_code == 2
    assert "could not take 127.0.0.1:" in captured.err
    # 틱이 돌지 않았다는 증거: 실행이 자기 시작을 알리는 줄이 없다.
    assert "live run started" not in captured.out + captured.err
    # 원장도 열리지 않았다 -- 런타임 디렉터리를 잡기 전에 거절했다.
    assert not (tmp_path / "runtime" / "trades.db").exists()


def test_live_run_without_a_manifest_serves_nothing(tmp_path: Path, monkeypatch) -> None:
    """서빙은 요청해야 생긴다 -- --config 하나로 돌던 실행이 갑자기 포트를 열지 않는다."""

    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "demo-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "demo-secret")
    config = _offline_run(tmp_path)

    def _refuse(*args, **kwargs):
        raise AssertionError("a run without serving must not build a transport")

    monkeypatch.setattr("ohlryn.server.service.ApiService", _refuse)

    assert main(["live", "run", "--config", str(config), "--max-ticks", "1"]) == 0


def test_a_credential_the_environment_does_not_hold_refuses_before_serving(
    tmp_path: Path, monkeypatch
) -> None:
    """변수가 비어 있어서 인증 없이 떠버리는 것은 아무도 눈치채지 못하는 실패다."""

    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "demo-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "demo-secret")
    monkeypatch.delenv("OHLRYN_CONSOLE_TOKEN", raising=False)
    manifest = _deployed(tmp_path)

    with pytest.raises(CredentialMissing, match="OHLRYN_CONSOLE_TOKEN"):
        main(["live", "run", "--deploy", str(manifest), "--bot", "bot-a", "--max-ticks", "1"])


def test_the_manifest_and_the_flags_are_not_mixed(tmp_path: Path, capsys) -> None:
    """둘이 섞이면 유닛 파일을 읽는 사람이 어느 쪽이 이겼는지 알 수 없다."""

    manifest = _deployed(tmp_path)
    config = tmp_path / "bot.jsonc"

    assert (
        main(["live", "run", "--deploy", str(manifest), "--bot", "bot-a", "--config", str(config)])
        == 2
    )
    assert "drop --config" in capsys.readouterr().err

    assert main(["live", "run", "--deploy", str(manifest)]) == 2
    assert "needs --bot" in capsys.readouterr().err

    assert main(["live", "run", "--bot", "bot-a"]) == 2
    assert "pass --deploy too" in capsys.readouterr().err

    assert main(["live", "run"]) == 2
    assert "--config, or --deploy with --bot" in capsys.readouterr().err


def test_a_disabled_bot_is_not_started(tmp_path: Path, capsys) -> None:
    """꺼둔 선언을 무시하고 띄우면 그 선언이 아무 뜻도 없게 된다."""

    strategy, live = _offline_split_run(tmp_path)
    manifest = write_manifest(
        tmp_path,
        bots={"bot-a": {"config": strategy.name, "enabled": False}},
    )

    assert main(["live", "run", "--deploy", str(manifest), "--bot", "bot-a"]) == 2
    assert "enabled=false" in capsys.readouterr().err


def test_live_doctor_answers_for_a_whole_manifest(tmp_path: Path, capsys) -> None:
    """한 봇에게는 물을 수 없는 질문 -- 두 봇이 한 계좌를 읽는가."""

    strategy, first = _offline_split_run(tmp_path)
    second = tmp_path / "deploy" / "live-b.jsonc"
    document = json.loads(first.read_text(encoding="utf-8"))
    document["runtime"]["directory"] = str(tmp_path / "runtime-b")
    second.write_text(json.dumps(document), encoding="utf-8")
    manifest = write_manifest(
        tmp_path,
        bots={
            "bot-a": {"config": strategy.name, "live": "deploy/live.jsonc", "serving": SERVING},
            "bot-b": {"config": strategy.name, "live": "deploy/live-b.jsonc"},
        },
    )

    assert main(["live", "doctor", "--deploy", str(manifest)]) == 1

    out = capsys.readouterr().out
    assert "bot bot-a: local, 127.0.0.1:8014" in out
    assert "bot bot-b: local, no screen" in out
    assert "read the same credentials" in out
    assert "status: error" in out


def test_live_safety_refuses_the_pair_live_run_would_refuse(tmp_path: Path) -> None:
    """운영자 도구와 실행이 같은 쌍을 같게 판정해야 한다.

    safety 가 라이브 문서만 읽으면, 두 문서가 runtime 을 양쪽에 적은 잘못된
    쌍에서도 래치는 내려간다. 그러면 운영자는 멈췄다고 믿고 봇은 애초에 뜨지
    않는다 -- 가장 나쁜 종류의 어긋남이다.
    """

    strategy, live = _offline_split_run(tmp_path)
    document = json.loads(strategy.read_text(encoding="utf-8"))
    document["runtime"] = json.loads(live.read_text(encoding="utf-8"))["runtime"]
    strategy.write_text(json.dumps(document), encoding="utf-8")

    assert main(["live", "safety", "status", "--config", str(strategy), "--live", str(live)]) == 2
    assert main(["live", "run", "--config", str(strategy), "--live", str(live)]) == 2


def test_live_doctor_answers_for_a_split_pair_and_names_both_halves(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """두 문서로 나뉘어도 doctor 의 답은 같고, 어느 계좌였는지 보고에 남는다.

    보고가 전략 문서만 적으면 읽는 사람이 이 실행이 어느 계좌를 조립했는지 알
    수 없다. 두 번째 파일이 존재하는 이유가 바로 그 구분이다.
    """

    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "demo-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "demo-secret")
    strategy, live = _offline_split_run(tmp_path)

    assert main(["live", "doctor", "--config", str(strategy), "--live", str(live)]) == 0

    out = capsys.readouterr().out
    assert "venue: demo futures one-way" in out
    assert "orders: disabled" in out
    assert "strategy 'demo'" in out
    assert "status: ok" in out
    assert f"live: {live.resolve()}" in out
    assert "demo-key" not in out
    assert "demo-secret" not in out


def test_live_run_drives_a_split_pair(tmp_path: Path, monkeypatch) -> None:
    """나뉜 두 문서로 실제로 틱이 돈다. 설정값 플래그는 필요하지 않다."""

    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "demo-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "demo-secret")
    strategy, live = _offline_split_run(tmp_path)

    exit_code = main(
        ["live", "run", "--config", str(strategy), "--live", str(live), "--max-ticks", "1"]
    )

    assert exit_code == 0
    # 원장은 라이브 문서가 말한 곳에 있다 -- 전략 문서 옆이 아니다.
    assert (tmp_path / "runtime" / "trades.db").exists()


def test_live_safety_latches_the_runtime_the_live_document_names(tmp_path: Path, capsys) -> None:
    """런타임 디렉터리를 라이브 문서가 소유하므로 safety 도 그 문서를 받아야 한다.

    받지 못하면 운영자의 halt 가 엉뚱한 디렉터리의 래치를 건드리고, 정작 도는
    프로세스는 멈추지 않는다. 그래서 디렉터리 이름을 전략 문서 옆이 아닌 곳으로
    두고, 래치가 정확히 그곳에 내려앉는지를 본다.
    """

    ledger = tmp_path / "deploy" / "state"
    strategy, live = _offline_split_run(tmp_path, runtime={"directory": str(ledger)})

    exit_code = main(
        [
            "live",
            "safety",
            "halt",
            "--config",
            str(strategy),
            "--live",
            str(live),
            "--reason",
            "operator drill",
        ]
    )

    assert exit_code == 0
    assert "state: entry-halted" in capsys.readouterr().out
    assert raw_safety_state(ledger) is not None
    assert raw_safety_state(tmp_path / "runtime") is None


def test_live_safety_status_is_fail_closed_for_a_pristine_runtime(tmp_path: Path, capsys) -> None:
    """status는 config가 가리킨 runtime만 읽고 초기화 전 차단 incident를 보여 준다."""

    config = _offline_run(tmp_path)

    assert main(["live", "safety", "status", "--config", str(config)]) == 0

    out = capsys.readouterr().out
    assert "state: entry-halted" in out
    assert "artifact: missing" in out
    assert "incident-id: uninitialized" in out
    assert "exposure: blocked" in out
    assert raw_safety_state(tmp_path / "runtime") is None


def test_live_safety_cli_initializes_halts_and_rejects_a_stale_rearm(
    tmp_path: Path, capsys
) -> None:
    """CLI 복구는 status가 보여 준 exact incident에 묶이고 자동으로 arm하지 않는다."""

    config = _offline_run(tmp_path)
    assert (
        main(
            [
                "live",
                "safety",
                "re-arm",
                "--config",
                str(config),
                "--incident-id",
                "uninitialized",
            ]
        )
        == 0
    )
    assert "state: running" in capsys.readouterr().out

    assert (
        main(
            [
                "live",
                "safety",
                "halt",
                "--config",
                str(config),
                "--reason",
                "operator drill",
            ]
        )
        == 0
    )
    halted = capsys.readouterr().out
    assert "state: entry-halted" in halted
    assert "reason: operator drill" in halted

    assert (
        main(
            [
                "live",
                "safety",
                "re-arm",
                "--config",
                str(config),
                "--incident-id",
                "uninitialized",
            ]
        )
        == 2
    )
    assert "stale safety incident" in capsys.readouterr().err


def test_live_safety_halt_rejects_control_characters_in_public_reason(
    tmp_path: Path, capsys
) -> None:
    config = _offline_run(tmp_path)

    result = main(
        [
            "live",
            "safety",
            "halt",
            "--config",
            str(config),
            "--reason",
            "operator note\nstate: running",
        ]
    )

    assert result == 2
    assert "control characters" in capsys.readouterr().err
    assert raw_safety_state(tmp_path / "runtime") is None


def test_concurrent_operator_processes_do_not_lose_a_newer_halt(tmp_path: Path) -> None:
    config = _offline_run(tmp_path)
    assert (
        main(
            [
                "live",
                "safety",
                "re-arm",
                "--config",
                str(config),
                "--incident-id",
                "uninitialized",
            ]
        )
        == 0
    )

    processes = [
        subprocess.Popen(
            [
                sys.executable,
                "-m",
                "ohlryn.cli",
                "live",
                "safety",
                "halt",
                "--config",
                str(config),
                "--reason",
                f"concurrent halt {index}",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for index in range(4)
    ]
    completed = [process.communicate(timeout=30) + (process.returncode,) for process in processes]

    assert all(returncode == 0 for _stdout, _stderr, returncode in completed), completed
    state = safety_state(tmp_path / "runtime")
    assert state["revision"] == 5
    assert state["state"] == "entry-halted"


def test_live_doctor_answers_for_a_config_without_reaching_a_venue(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """설정이 실행 직전에 물을 것을 실행 없이 먼저 묻는다.

    이 명령의 유일한 쓸모는 라이브 프로세스를 띄우기 전에 답하는 것이다.
    네트워크·주문·secret 없이 config, 전략, 계좌 참조, 주문 모드를 확인한다.
    """

    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "demo-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "demo-secret")
    config = _offline_run(tmp_path)

    assert main(["live", "doctor", "--config", str(config)]) == 0

    out = capsys.readouterr().out
    assert "orders: disabled" in out
    assert "strategy 'demo'" in out
    assert "venue: demo futures one-way" in out
    assert "status: ok" in out
    # 해석된 credential은 어디에도 나타나지 않는다.
    assert "demo-key" not in out
    assert "demo-secret" not in out


def test_live_doctor_reports_a_supported_limit_policy_without_opening_the_venue(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "demo-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "demo-secret")
    config = _offline_run(
        tmp_path,
        config={
            "execution_policy": {
                "event_order": "candle_event_order_v1",
                "orders": {
                    "order_type": "LIMIT",
                    "time_in_force": "GTC",
                    "timeout_seconds": 60,
                },
            }
        },
    )

    assert main(["live", "doctor", "--config", str(config)]) == 0
    out = capsys.readouterr().out
    assert "primary orders LIMIT/GTC, timeout 60s; no retry or MARKET fallback" in out


def test_live_doctor_reports_each_strategy_effective_order_policy(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "demo-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "demo-secret")
    config = _offline_run(
        tmp_path,
        config={
            "execution_policy": {
                "event_order": "candle_event_order_v1",
                "orders": {"order_type": "MARKET", "timeout_seconds": 60},
            }
        },
    )
    document = json.loads(config.read_text(encoding="utf-8"))
    inherited = {**document["strategies"][0], "id": "inherited-market"}
    overridden = {
        **document["strategies"][0],
        "id": "overridden-limit",
        "execution_policy": {
            "orders": {
                "order_type": "LIMIT",
                "time_in_force": "GTC",
                "timeout_seconds": 60,
            }
        },
    }
    document["strategies"] = [overridden, inherited]
    config.write_text(json.dumps(document), encoding="utf-8")

    assert main(["live", "doctor", "--config", str(config)]) == 0
    out = capsys.readouterr().out
    assert "strategy 'overridden-limit'" in out
    assert "effective primary orders LIMIT/GTC, timeout 60s" in out
    assert "strategy 'inherited-market'" in out
    assert "effective primary orders MARKET, timeout 60s" in out


def test_live_doctor_validates_each_strategy_policy_against_the_venue(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "demo-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "demo-secret")
    config = _offline_run(
        tmp_path,
        config={
            "execution_policy": {
                "event_order": "candle_event_order_v1",
                "orders": {"order_type": "MARKET", "timeout_seconds": 60},
            }
        },
    )
    document = json.loads(config.read_text(encoding="utf-8"))
    document["strategies"][0]["execution_policy"] = {
        "orders": {
            "order_type": "LIMIT",
            "time_in_force": "FOK",
            "timeout_seconds": 60,
        }
    }
    config.write_text(json.dumps(document), encoding="utf-8")

    assert main(["live", "doctor", "--config", str(config)]) == 1
    out = capsys.readouterr().out
    assert "strategy 'demo'" in out
    assert "does not support LIMIT/FOK" in out


def test_live_doctor_refuses_an_unsupported_limit_tif_before_any_order(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "demo-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "demo-secret")
    config = _offline_run(
        tmp_path,
        config={
            "execution_policy": {
                "event_order": "candle_event_order_v1",
                "orders": {
                    "order_type": "LIMIT",
                    "time_in_force": "FOK",
                    "timeout_seconds": 60,
                },
            }
        },
    )

    assert main(["live", "doctor", "--config", str(config)]) == 1
    assert "does not support LIMIT/FOK" in capsys.readouterr().out


def test_live_doctor_accepts_a_dynamic_universe_without_querying_the_exchange(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "demo-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "demo-secret")
    config = _offline_run(tmp_path)
    document = json.loads(config.read_text(encoding="utf-8"))
    strategy = document["strategies"][0]
    strategy.pop("instruments")
    strategy["instrument_universe"] = {
        "source": "exchange",
        "quote": "USDT",
        "contract": "perpetual",
        "status": "trading",
        "refresh_interval_seconds": 300,
    }
    config.write_text(json.dumps(document), encoding="utf-8")

    assert main(["live", "doctor", "--config", str(config)]) == 0
    out = capsys.readouterr().out
    assert "instruments exchange catalog where quote=USDT" in out
    assert "dynamic price streams are bound after the exchange catalog is resolved" in out

    assert main(["live", "run", "--config", str(config), "--max-ticks", "1"]) == 0


def test_live_doctor_refuses_an_invalid_parameter_schedule_before_runtime(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "demo-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "demo-secret")
    config = _offline_run(tmp_path)
    document = json.loads(config.read_text(encoding="utf-8"))
    document["strategies"][0]["parameter_schedule"] = [
        {
            "start": "2026-09-02T00:00:00Z",
            "end": "2026-09-01T00:00:00Z",
            "params": {"can_short": False},
        }
    ]
    config.write_text(json.dumps(document), encoding="utf-8")

    assert main(["live", "doctor", "--config", str(config)]) == 1
    assert "must start before it ends" in capsys.readouterr().out


def test_live_doctor_says_what_verifying_a_run_did_not_prove(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """검증 한계를 말하지 않는 preflight는 하지 않은 검사를 한 것처럼 읽힌다.

    이 릴리스는 전략이 가리킨 백테스트 실행의 manifest를 읽어 소스 지문을
    대조하고 component를 다시 계산한다. 하지 않는 것은 build receipt와
    verification receipt를 읽는 일이다 — Ohlryn은 둘 다 발행하지 않으므로
    'verified'는 운영자가 검증한 실행을 가리켰다는 뜻이다.
    """

    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "demo-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "demo-secret")
    run = tmp_path / "runs" / "verified"
    run.mkdir(parents=True)
    config = _offline_run(tmp_path)
    document = json.loads(config.read_text(encoding="utf-8"))
    document["strategies"][0]["verified_run"] = str(run)
    document["runtime"]["orders"] = "enabled"
    config.write_text(json.dumps(document), encoding="utf-8")

    # The run it names has no manifest, so assembling the bot refuses rather
    # than opening the gate on the strength of a path being written down.
    assert main(["live", "doctor", "--config", str(config)]) == 1

    out = capsys.readouterr().out
    assert "cannot read the verified run's manifest" in out
    assert "status: error" in out


def test_a_dependency_the_host_does_not_have_is_named_as_the_reason(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """새 기계로의 첫 배포가 실패하는 가장 흔한 이유가 이것이다.

    로더는 import 하지 못한 파일마다 이유를 기록하는데, `select` 는 찾은 이름만
    답한다 -- 파일 하나짜리 워크스페이스가 import 에 실패하면 그 답이
    `<none>` 이다. 배포하는 사람은 그걸 "클래스 이름을 잘못 적었다" 로 읽는다.
    백테스트 쪽(`assembly.py`)은 같은 진단을 읽고 이유를 말한다.
    """

    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "demo-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "demo-secret")
    config = _offline_run(tmp_path)
    strategy = tmp_path / "workspace" / "strategies" / "demo_strategy.py"
    lines = strategy.read_text(encoding="utf-8").splitlines(keepends=True)
    # `from __future__` 뒤에 넣는다. 앞에 넣으면 SyntaxError 가 나서 이 테스트가
    # 의존성 누락이 아니라 다른 것을 시험하게 된다.
    future = [n for n, line in enumerate(lines) if line.startswith("from __future__")]
    lines.insert(future[0] + 1 if future else 0, "\nimport a_library_nobody_installed  # noqa\n")
    strategy.write_text("".join(lines), encoding="utf-8")

    assert main(["live", "doctor", "--config", str(config)]) == 1

    out = capsys.readouterr().out
    assert "did not import" in out
    assert "No module named 'a_library_nobody_installed'" in out
    assert "status: error" in out


def test_a_file_for_another_bot_that_does_not_import_is_named_but_not_fatal(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """워크스페이스는 통째로 실리므로 다른 봇의 전략 파일이 함께 온다.

    그중 하나가 import 되지 않는다고 멀쩡한 봇을 막으면 안 된다 -- 이유로 이름
    붙일 값어치는 있어도 거절할 값어치는 없다. 백테스트 쪽은 더 엄한 선택을
    하는데, 거기서는 모든 소스가 조립 중인 그 실행의 것이다.
    """

    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "demo-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "demo-secret")
    config = _offline_run(tmp_path)
    other = tmp_path / "workspace" / "strategies" / "another_bots_strategy.py"
    other.write_text("import a_library_nobody_installed  # noqa\n", encoding="utf-8")

    assert main(["live", "doctor", "--config", str(config)]) == 0

    out = capsys.readouterr().out
    assert "status: ok" in out


def test_live_doctor_refuses_a_loader_that_does_not_name_a_strategy(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """workspace에 없는 클래스를 가리키면 첫 tick이 아니라 여기서 알아야 한다."""

    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "demo-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "demo-secret")
    config = _offline_run(tmp_path)
    document = json.loads(config.read_text(encoding="utf-8"))
    document["strategies"][0]["class_name"] = "NotAStrategy"
    config.write_text(json.dumps(document), encoding="utf-8")

    assert main(["live", "doctor", "--config", str(config)]) == 1

    out = capsys.readouterr().out
    # Named, with what the workspace does hold, rather than found at a tick.
    assert "could not be loaded" in out
    assert "status: error" in out

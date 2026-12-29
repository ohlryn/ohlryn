"""What `ohlryn live` answers before it is allowed to trade anything.

Every test here runs offline. The venue is a plugin the test supplies, no
credential is real, and nothing in this file can open a socket.
"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from _bot_configs import SERVING, with_strategy, write_bot, write_manifest, write_split_bot
from _safety_state import raw_safety_state, safety_state

from ohlryn.cli import main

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
            InstrumentCatalogEntry(
                "BTC/USDT:USDT",
                "BTCUSDT",
                "USDT",
                "perpetual",
                "trading",
                currency="BTC",
                settlement_currency="USDT",
                instrument_type="perpetual",
                multiplier=1,
            ),
            InstrumentCatalogEntry(
                "ETH/USDT:USDT",
                "ETHUSDT",
                "USDT",
                "perpetual",
                "trading",
                currency="ETH",
                settlement_currency="USDT",
                instrument_type="perpetual",
                multiplier=1,
            ),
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


@pytest.mark.usefixtures("demo_credentials")
def test_live_run_logs_where_the_bot_document_says(tmp_path: Path, monkeypatch) -> None:
    """런타임 디렉터리를 라이브 문서가 소유하므로 로그도 그 문서를 따라간다.

    두 변경이 각자 고정하지 못하는 조합이다 -- 문서 분리는 디렉터리가 어디서
    오는지를, 로깅 소유는 로그가 그 디렉터리로 가는지를 따로 고정한다. 합쳐진
    경로는 여기서만 지나간다.
    """

    from ohlryn.application.live.runtime_logs import RUNTIME_LOG_NAME
    from ohlryn.application.live.trace_logs import TRACE_LOG_NAME

    config = _offline_run(tmp_path)
    document = json.loads(config.read_text(encoding="utf-8"))
    document["runtime"]["directory"] = str(tmp_path / "state")
    config.write_text(json.dumps(document), encoding="utf-8")

    exit_code = main(
        [
            "live",
            "run",
            "--config",
            str(config),
            "--log-level",
            "INFO",
            "--rounds",
            "1",
        ]
    )

    assert exit_code == 0
    written = (tmp_path / "state" / RUNTIME_LOG_NAME).read_text(encoding="utf-8")
    assert "live run started" in written
    # 해석된 credential 은 실제로 로그를 지난 줄에도 없다.
    assert "demo-key" not in written
    assert "demo-secret" not in written
    traces = (tmp_path / "state" / TRACE_LOG_NAME).read_text(encoding="utf-8").splitlines()
    (run,) = (trace for trace in map(json.loads, traces) if trace["stage"] == "live.run")
    assert run["outcome"] == "ok"
    assert run["parent_span_id"] is None


def _deployed(tmp_path: Path, **serving) -> Path:
    """The offline bot plus a manifest that serves it."""

    config = _offline_run(tmp_path)
    return write_manifest(
        tmp_path,
        bots={
            "bot-a": {
                "config": config.name,
                "serving": {**SERVING, **serving},
            }
        },
    )


@pytest.mark.usefixtures("demo_credentials")
def test_live_run_without_a_manifest_serves_nothing(tmp_path: Path, monkeypatch) -> None:
    """서빙은 요청해야 생긴다 -- --config 하나로 돌던 실행이 갑자기 포트를 열지 않는다."""

    config = _offline_run(tmp_path)

    def _refuse(*args, **kwargs):
        raise AssertionError("a run without serving must not build a transport")

    monkeypatch.setattr("ohlryn.server.service.ApiService", _refuse)

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0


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
    (tmp_path / "bot-b.env").write_bytes((tmp_path / "bot-a.env").read_bytes())

    assert main(["live", "doctor", "--deploy", str(manifest)]) == 1

    out = capsys.readouterr().out
    assert "bot bot-a: local, 127.0.0.1:8010" in out
    assert "bot bot-b: local, 127.0.0.1:8011" in out
    assert "same binance API key" in out
    assert "status: error" in out


def test_live_run_from_manifest_refuses_a_cross_bot_account_collision(
    tmp_path: Path, capsys
) -> None:
    strategy, _live = _offline_split_run(tmp_path)
    manifest = write_manifest(
        tmp_path,
        bots={
            "bot-a": {"config": strategy.name},
            "bot-b": {"config": strategy.name},
        },
    )
    (tmp_path / "bot-b.env").write_bytes((tmp_path / "bot-a.env").read_bytes())

    assert main(["live", "run", "--deploy", str(manifest), "--bot", "bot-a"]) == 2
    error = capsys.readouterr().err
    assert "same binance API key" in error
    assert "bot-a-key" not in error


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


@pytest.mark.usefixtures("demo_credentials")
def test_live_doctor_refuses_a_split_pair(tmp_path: Path, monkeypatch, capsys) -> None:
    """두 문서로 나뉘어도 doctor 의 답은 같고, 어느 계좌였는지 보고에 남는다.

    보고가 전략 문서만 적으면 읽는 사람이 이 실행이 어느 계좌를 조립했는지 알
    수 없다. 두 번째 파일이 존재하는 이유가 바로 그 구분이다.
    """

    strategy, live = _offline_split_run(tmp_path)

    assert main(["live", "doctor", "--config", str(strategy), "--live", str(live)]) == 1

    out = capsys.readouterr().out
    assert "live sidecar is no longer supported" in out
    assert "status: error" in out
    assert "demo-key" not in out
    assert "demo-secret" not in out


@pytest.mark.usefixtures("demo_credentials")
def test_live_run_refuses_a_split_pair(tmp_path: Path, monkeypatch) -> None:
    """나뉜 두 문서로 실제로 틱이 돈다. 설정값 플래그는 필요하지 않다."""

    strategy, live = _offline_split_run(tmp_path)

    exit_code = main(
        ["live", "run", "--config", str(strategy), "--live", str(live), "--rounds", "1"]
    )

    assert exit_code == 2
    assert not (tmp_path / "runtime" / "trades.db").exists()


def test_live_safety_refuses_a_removed_live_sidecar(tmp_path: Path, capsys) -> None:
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

    assert exit_code == 2
    assert "live sidecar is no longer supported" in capsys.readouterr().err
    assert raw_safety_state(ledger) is None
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


@pytest.mark.usefixtures("demo_credentials")
def test_live_doctor_answers_for_a_config_without_reaching_a_venue(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """설정이 실행 직전에 물을 것을 실행 없이 먼저 묻는다.

    이 명령의 유일한 쓸모는 라이브 프로세스를 띄우기 전에 답하는 것이다.
    네트워크·주문·secret 없이 config, 전략, 계좌 참조, 주문 모드를 확인한다.
    """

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


def test_a_deployed_release_that_cannot_load_its_server_fails_the_doctor(
    tmp_path: Path, monkeypatch
) -> None:
    config = tmp_path / "bot.json"
    monkeypatch.setenv("OHLRYN_RUNTIME_CAPSULE_DIGEST", "a" * 64)
    monkeypatch.setitem(sys.modules, "ohlryn.server.app", None)

    with pytest.raises(ImportError):
        main(["live", "doctor", "--config", str(config)])


@pytest.mark.usefixtures("demo_credentials")
def test_live_doctor_reports_a_supported_limit_policy_without_opening_the_venue(
    tmp_path: Path, monkeypatch, capsys
) -> None:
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


@pytest.mark.usefixtures("demo_credentials")
def test_live_doctor_reports_each_strategy_effective_order_policy(
    tmp_path: Path, monkeypatch, capsys
) -> None:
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
        "live": {
            **document["strategies"][0]["live"],
            "execution_policy": {
                "orders": {
                    "order_type": "LIMIT",
                    "time_in_force": "GTC",
                    "timeout_seconds": 60,
                }
            },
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


@pytest.mark.usefixtures("demo_credentials")
def test_live_doctor_validates_each_strategy_policy_against_the_venue(
    tmp_path: Path, monkeypatch, capsys
) -> None:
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
    document["strategies"][0]["live"]["execution_policy"] = {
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


@pytest.mark.usefixtures("demo_credentials")
def test_live_doctor_refuses_an_unsupported_limit_tif_before_any_order(
    tmp_path: Path, monkeypatch, capsys
) -> None:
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


@pytest.mark.usefixtures("demo_credentials")
def test_live_doctor_accepts_a_dynamic_universe_without_querying_the_exchange(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    config = _offline_run(tmp_path)
    document = json.loads(config.read_text(encoding="utf-8"))
    strategy = document["strategies"][0]
    strategy["live"]["instrument_universe"] = {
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

    assert main(["live", "run", "--config", str(config), "--rounds", "1"]) == 0


@pytest.mark.usefixtures("demo_credentials")
def test_live_doctor_refuses_an_invalid_parameter_schedule_before_runtime(
    tmp_path: Path, monkeypatch, capsys
) -> None:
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


@pytest.mark.usefixtures("demo_credentials")
def test_live_doctor_says_what_verifying_a_run_did_not_prove(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """검증 한계를 말하지 않는 preflight는 하지 않은 검사를 한 것처럼 읽힌다.

    이 릴리스는 전략이 가리킨 백테스트 실행의 manifest를 읽어 소스 지문을
    대조하고 component를 다시 계산한다. 하지 않는 것은 build receipt와
    verification receipt를 읽는 일이다 — Ohlryn은 둘 다 발행하지 않으므로
    'verified'는 운영자가 검증한 실행을 가리켰다는 뜻이다.
    """

    run = tmp_path / "runs" / "verified"
    run.mkdir(parents=True)
    config = _offline_run(tmp_path)
    document = json.loads(config.read_text(encoding="utf-8"))
    document["strategies"][0]["live"]["verified_run"] = str(run)
    document["runtime"]["orders"] = "enabled"
    config.write_text(json.dumps(document), encoding="utf-8")

    # The run it names has no manifest, so assembling the bot refuses rather
    # than opening the gate on the strength of a path being written down.
    assert main(["live", "doctor", "--config", str(config)]) == 1

    out = capsys.readouterr().out
    assert "cannot read the verified run's manifest" in out
    assert "status: error" in out


@pytest.mark.usefixtures("demo_credentials")
def test_a_dependency_the_host_does_not_have_is_named_as_the_reason(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """새 기계로의 첫 배포가 실패하는 가장 흔한 이유가 이것이다.

    로더는 import 하지 못한 파일마다 이유를 기록하는데, `select` 는 찾은 이름만
    답한다 -- 파일 하나짜리 워크스페이스가 import 에 실패하면 그 답이
    `<none>` 이다. 배포하는 사람은 그걸 "클래스 이름을 잘못 적었다" 로 읽는다.
    백테스트 쪽(`assembly.py`)은 같은 진단을 읽고 이유를 말한다.
    """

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


@pytest.mark.usefixtures("demo_credentials")
def test_a_file_for_another_bot_that_does_not_import_is_named_but_not_fatal(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """워크스페이스는 통째로 실리므로 다른 봇의 전략 파일이 함께 온다.

    그중 하나가 import 되지 않는다고 멀쩡한 봇을 막으면 안 된다 -- 이유로 이름
    붙일 값어치는 있어도 거절할 값어치는 없다. 백테스트 쪽은 더 엄한 선택을
    하는데, 거기서는 모든 소스가 조립 중인 그 실행의 것이다.
    """

    config = _offline_run(tmp_path)
    other = tmp_path / "workspace" / "strategies" / "another_bots_strategy.py"
    other.write_text("import a_library_nobody_installed  # noqa\n", encoding="utf-8")

    assert main(["live", "doctor", "--config", str(config)]) == 0

    out = capsys.readouterr().out
    assert "status: ok" in out


@pytest.mark.usefixtures("demo_credentials")
def test_live_doctor_refuses_a_loader_that_does_not_name_a_strategy(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """workspace에 없는 클래스를 가리키면 첫 tick이 아니라 여기서 알아야 한다."""

    config = _offline_run(tmp_path)
    document = json.loads(config.read_text(encoding="utf-8"))
    document["strategies"][0]["class_name"] = "NotAStrategy"
    config.write_text(json.dumps(document), encoding="utf-8")

    assert main(["live", "doctor", "--config", str(config)]) == 1

    out = capsys.readouterr().out
    # Named, with what the workspace does hold, rather than found at a tick.
    assert "could not be loaded" in out
    assert "status: error" in out


# -- the safety latch through a running bot ---------------------------------------


def _running(tmp_path: Path):
    """Hold the runtime directory the way a running bot does."""

    from ohlryn.application.live.persistence import RuntimeDirectory

    return RuntimeDirectory(tmp_path / "runtime").acquired()


def test_live_safety_writes_the_ledger_directly_when_no_bot_runs(tmp_path: Path, capsys) -> None:
    from ohlryn.cli import _running_bot_api

    config = _offline_run(tmp_path)
    assert (
        main(
            ["live", "safety", "re-arm", "--config", str(config), "--incident-id", "uninitialized"]
        )
        == 0
    )

    assert _running_bot_api(tmp_path / "runtime") is None


def test_live_safety_halt_goes_through_the_running_bots_api(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A running bot latches the halt itself, cancelling its resting entries in the same moment."""

    import json

    import httpx

    config = _offline_run(tmp_path)
    assert (
        main(
            ["live", "safety", "re-arm", "--config", str(config), "--incident-id", "uninitialized"]
        )
        == 0
    )
    capsys.readouterr()
    (tmp_path / "runtime" / "api.json").write_text(
        json.dumps(
            {
                "host": "127.0.0.1",
                "port": 8765,
                "username_env": "TEST_WEB_USERNAME",
                "password_env": "TEST_WEB_PASSWORD",
                "operator_writes": True,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("TEST_WEB_USERNAME", "operator")
    monkeypatch.setenv("TEST_WEB_PASSWORD", "secret")
    posted: list[dict] = []

    def post(url, *, json, auth, headers, timeout):
        posted.append({"url": url, "json": json, "auth": auth})
        safety = {
            "artifact_status": "available",
            "revision": 2,
            "state": "entry-halted",
            "incident_id": "abc123",
            "occurred_at": "2026-10-13T12:00:00+00:00",
            "trigger": "manual",
            "source": "operator-api",
            "reason": json["reason"],
            "exposure_allowed": False,
        }
        return httpx.Response(
            202,
            json={
                "request_id": json["request_id"],
                "status": "completed",
                "result": {"outcomes": [], "safety": safety},
            },
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", post)

    with _running(tmp_path):
        assert (
            main(["live", "safety", "halt", "--config", str(config), "--reason", "operator drill"])
            == 0
        )

    out = capsys.readouterr().out
    assert "state: entry-halted" in out
    assert "source: operator-api" in out
    (request,) = posted
    assert request["url"] == "http://127.0.0.1:8765/api/v1/commands"
    assert request["auth"] == ("operator", "secret")
    assert request["json"]["action"] == "safety_halt"
    assert request["json"]["reason"] == "operator drill"
    # The ledger was the bot's to write, not this command's.
    assert safety_state(tmp_path / "runtime")["state"] == "running"


def test_live_safety_halt_with_a_running_bot_and_no_api_writes_the_ledger_and_says_so(
    tmp_path: Path, capsys
) -> None:
    config = _offline_run(tmp_path)
    assert (
        main(
            ["live", "safety", "re-arm", "--config", str(config), "--incident-id", "uninitialized"]
        )
        == 0
    )
    capsys.readouterr()

    with _running(tmp_path):
        assert (
            main(["live", "safety", "halt", "--config", str(config), "--reason", "operator drill"])
            == 0
        )

    captured = capsys.readouterr()
    assert "state: entry-halted" in captured.out
    assert "internal sweep" in captured.err
    assert safety_state(tmp_path / "runtime")["state"] == "entry-halted"


def test_live_safety_halt_without_operator_credentials_writes_the_ledger_anyway(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A halt is never refused for want of a channel; a re-arm, which reopens exposure, is."""

    import json

    config = _offline_run(tmp_path)
    assert (
        main(
            ["live", "safety", "re-arm", "--config", str(config), "--incident-id", "uninitialized"]
        )
        == 0
    )
    capsys.readouterr()
    (tmp_path / "runtime" / "api.json").write_text(
        json.dumps(
            {
                "host": "127.0.0.1",
                "port": 8765,
                "username_env": "TEST_WEB_USERNAME",
                "password_env": "TEST_WEB_PASSWORD",
                "operator_writes": True,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("TEST_WEB_USERNAME", raising=False)

    with _running(tmp_path):
        assert (
            main(["live", "safety", "halt", "--config", str(config), "--reason", "operator drill"])
            == 0
        )
    captured = capsys.readouterr()
    assert "could not be asked to halt" in captured.err and "TEST_WEB_USERNAME" in captured.err
    assert "state: entry-halted" in captured.out
    assert safety_state(tmp_path / "runtime")["state"] == "entry-halted"

    incident = safety_state(tmp_path / "runtime")["incident_id"]
    with _running(tmp_path):
        assert (
            main(["live", "safety", "re-arm", "--config", str(config), "--incident-id", incident])
            == 2
        )
    assert "TEST_WEB_USERNAME" in capsys.readouterr().err
    assert safety_state(tmp_path / "runtime")["state"] == "entry-halted"


def _api_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    (tmp_path / "runtime" / "api.json").write_text(
        json.dumps(
            {
                "host": "127.0.0.1",
                "port": 8765,
                "username_env": "TEST_WEB_USERNAME",
                "password_env": "TEST_WEB_PASSWORD",
                "operator_writes": True,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("TEST_WEB_USERNAME", "operator")
    monkeypatch.setenv("TEST_WEB_PASSWORD", "secret")


def _unreachable_api(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    def unreachable(url, **kwargs):
        raise httpx.ConnectError("connection refused", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", unreachable)


def _ledger_answers(monkeypatch: pytest.MonkeyPatch, *states) -> None:
    """Have the safety ledger answer `status()` with these states, in order, then the last."""

    from ohlryn.application.live.safety import LedgerSafetyRepository

    answers = list(states)

    async def status(self):
        return answers.pop(0) if len(answers) > 1 else answers[0]

    monkeypatch.setattr(LedgerSafetyRepository, "status", status)


def test_live_safety_halt_reports_a_halt_the_bot_landed_before_its_answer_was_lost(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A halt the bot carried out, its answer lost, is reported as landed and not written again."""

    from ohlryn.application.live.safety import SafetyArtifactStatus, SafetyStateName, SafetyStatus

    config = _offline_run(tmp_path)
    assert (
        main(
            ["live", "safety", "re-arm", "--config", str(config), "--incident-id", "uninitialized"]
        )
        == 0
    )
    capsys.readouterr()
    _api_record(tmp_path, monkeypatch)
    _unreachable_api(monkeypatch)
    open_before = SafetyStatus(
        artifact_status=SafetyArtifactStatus.AVAILABLE,
        revision=1,
        state=SafetyStateName.RUNNING,
        incident_id=None,
        occurred_at=None,
        trigger=None,
        source=None,
        reason=None,
    )
    closed_by_bot = replace(
        open_before,
        revision=2,
        state=SafetyStateName.ENTRY_HALTED,
        incident_id="bot-latched",
        trigger="manual",
        source="operator-api",
        reason="operator drill",
    )
    _ledger_answers(monkeypatch, open_before, closed_by_bot)

    with _running(tmp_path):
        assert (
            main(["live", "safety", "halt", "--config", str(config), "--reason", "operator drill"])
            == 0
        )

    captured = capsys.readouterr()
    assert "the ledger shows the halt landed" in captured.err
    assert "written directly" not in captured.err
    assert "incident-id: bot-latched" in captured.out
    # Reported, not written: the real ledger is untouched.
    assert safety_state(tmp_path / "runtime")["state"] == "running"


def test_live_safety_halt_on_a_latch_already_closed_still_records_this_halt(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A latch closed under an earlier incident says nothing about this halt: it is written."""

    config = _offline_run(tmp_path)
    assert (
        main(
            ["live", "safety", "re-arm", "--config", str(config), "--incident-id", "uninitialized"]
        )
        == 0
    )
    assert main(["live", "safety", "halt", "--config", str(config), "--reason", "earlier"]) == 0
    before = safety_state(tmp_path / "runtime")
    capsys.readouterr()
    _api_record(tmp_path, monkeypatch)
    _unreachable_api(monkeypatch)

    with _running(tmp_path):
        assert (
            main(["live", "safety", "halt", "--config", str(config), "--reason", "operator drill"])
            == 0
        )

    captured = capsys.readouterr()
    assert "the ledger shows the halt landed" not in captured.err
    assert "written directly" in captured.err
    after = safety_state(tmp_path / "runtime")
    assert after["state"] == "entry-halted"
    assert after["incident_id"] != before["incident_id"]
    assert after["reason"] == "operator drill"


def test_live_safety_rearm_is_not_a_false_failure_when_the_bot_already_rearmed(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-arm whose answer was lost is read off the ledger before it is called a failure."""

    from ohlryn.application.live.safety import SafetyArtifactStatus, SafetyStateName, SafetyStatus

    config = _offline_run(tmp_path)
    assert (
        main(
            ["live", "safety", "re-arm", "--config", str(config), "--incident-id", "uninitialized"]
        )
        == 0
    )
    assert main(["live", "safety", "halt", "--config", str(config), "--reason", "earlier"]) == 0
    capsys.readouterr()
    _api_record(tmp_path, monkeypatch)
    _unreachable_api(monkeypatch)
    closed_before = SafetyStatus(
        artifact_status=SafetyArtifactStatus.AVAILABLE,
        revision=2,
        state=SafetyStateName.ENTRY_HALTED,
        incident_id="abc",
        occurred_at=None,
        trigger="manual",
        source="operator-cli",
        reason="earlier",
    )
    reopened_by_bot = replace(
        closed_before, revision=3, state=SafetyStateName.RUNNING, incident_id=None, reason=None
    )
    _ledger_answers(monkeypatch, closed_before, reopened_by_bot)

    with _running(tmp_path):
        assert (
            main(["live", "safety", "re-arm", "--config", str(config), "--incident-id", "abc"]) == 0
        )

    captured = capsys.readouterr()
    assert "the ledger shows the re-arm landed" in captured.err
    assert "state: running" in captured.out


def test_live_safety_rearm_whose_answer_was_lost_and_did_not_land_is_a_failure(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _offline_run(tmp_path)
    assert (
        main(
            ["live", "safety", "re-arm", "--config", str(config), "--incident-id", "uninitialized"]
        )
        == 0
    )
    assert main(["live", "safety", "halt", "--config", str(config), "--reason", "earlier"]) == 0
    incident = safety_state(tmp_path / "runtime")["incident_id"]
    capsys.readouterr()
    _api_record(tmp_path, monkeypatch)
    _unreachable_api(monkeypatch)

    with _running(tmp_path):
        assert (
            main(["live", "safety", "re-arm", "--config", str(config), "--incident-id", incident])
            == 2
        )

    assert "did not answer" in capsys.readouterr().err
    assert safety_state(tmp_path / "runtime")["state"] == "entry-halted"


def test_live_safety_halt_names_the_request_when_the_bots_receipt_is_malformed(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A completed receipt whose safety state cannot be read is reported with its request id,
    not as a bare traceback, and the halt still lands in the ledger."""

    import json

    import httpx

    config = _offline_run(tmp_path)
    assert (
        main(
            ["live", "safety", "re-arm", "--config", str(config), "--incident-id", "uninitialized"]
        )
        == 0
    )
    capsys.readouterr()
    (tmp_path / "runtime" / "api.json").write_text(
        json.dumps(
            {
                "host": "127.0.0.1",
                "port": 8765,
                "username_env": "TEST_WEB_USERNAME",
                "password_env": "TEST_WEB_PASSWORD",
                "operator_writes": True,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("TEST_WEB_USERNAME", "operator")
    monkeypatch.setenv("TEST_WEB_PASSWORD", "secret")
    request_ids: list[str] = []

    def post(url, *, json, auth, headers, timeout):
        request_ids.append(json["request_id"])
        safety = {
            "artifact_status": "available",
            "revision": 2,
            "state": "entry-halted",
            "incident_id": "abc123",
            "occurred_at": 1760356800,  # an epoch number, not an ISO string
        }
        return httpx.Response(
            202,
            json={
                "request_id": json["request_id"],
                "status": "completed",
                "result": {"outcomes": [], "safety": safety},
            },
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", post)
    with _running(tmp_path):
        assert (
            main(["live", "safety", "halt", "--config", str(config), "--reason", "operator drill"])
            == 0
        )

    captured = capsys.readouterr()
    (request_id,) = request_ids
    assert "safety state is malformed" in captured.err
    assert request_id in captured.err
    assert safety_state(tmp_path / "runtime")["state"] == "entry-halted"


def test_live_safety_halt_writes_the_ledger_when_the_bots_api_does_not_answer(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    import httpx

    config = _offline_run(tmp_path)
    assert (
        main(
            ["live", "safety", "re-arm", "--config", str(config), "--incident-id", "uninitialized"]
        )
        == 0
    )
    capsys.readouterr()
    (tmp_path / "runtime" / "api.json").write_text(
        json.dumps(
            {
                "host": "127.0.0.1",
                "port": 8765,
                "username_env": "TEST_WEB_USERNAME",
                "password_env": "TEST_WEB_PASSWORD",
                "operator_writes": True,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("TEST_WEB_USERNAME", "operator")
    monkeypatch.setenv("TEST_WEB_PASSWORD", "secret")

    def unreachable(url, **kwargs):
        raise httpx.ConnectError("connection refused", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", unreachable)
    with _running(tmp_path):
        assert (
            main(["live", "safety", "halt", "--config", str(config), "--reason", "operator drill"])
            == 0
        )

    captured = capsys.readouterr()
    assert "did not answer" in captured.err
    assert safety_state(tmp_path / "runtime")["state"] == "entry-halted"

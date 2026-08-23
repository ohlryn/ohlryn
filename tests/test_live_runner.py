"""What one live process does between its first resource and its last.

Every run here is offline: the venue is the committed example's in-process one
or a fixture the test writes, no credential is real, and no test in this file
can open a socket. What is being pinned is the lifecycle -- what is acquired,
what is released, what survives a restart, and what a run without the order
opt-in cannot reach.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from ohlryn import __version__
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.cli import main

_EXAMPLE = Path(__file__).parents[1] / "examples" / "live-walkthrough"
_DIGEST = "f" * 64


@pytest.fixture(autouse=True)
def _demo_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "demo-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "demo-secret")


def _release_lock(tmp_path: Path, *, package_version: str = __version__) -> Path:
    path = tmp_path / "release.lock"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "semantic_fingerprint": _DIGEST,
                "verified_run_fingerprint": _DIGEST,
                "strategy_source_fingerprint": _DIGEST,
                "strategy_config_fingerprint": _DIGEST,
                "parameter_schedule_fingerprint": None,
                "data_fingerprint": _DIGEST,
                "execution_fingerprint": _DIGEST,
                "engine": {
                    "package_version": package_version,
                    "build_version": "demo-build",
                    "build_fingerprint": _DIGEST,
                },
                "generated_from": {"run_id": "demo-run", "manifest_fingerprint": _DIGEST},
                "verification": {"artifact_fingerprint": _DIGEST, "verdict": "verified"},
            }
        ),
        encoding="utf-8",
    )
    return path


def _example(tmp_path: Path, **orders: object) -> list[str]:
    """The committed example, with its runtime redirected out of the checkout."""

    argv = [
        "--config",
        str(_EXAMPLE / "config.jsonc"),
        "--runtime-dir",
        str(tmp_path / "runtime"),
        "--max-ticks",
        "2",
    ]
    return argv


def _checkpoint(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "runtime" / "checkpoint.json").read_text(encoding="utf-8"))


def _events(tmp_path: Path) -> list[dict]:
    path = tmp_path / "runtime" / "events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_the_default_run_never_reaches_the_venues_order_endpoint(tmp_path: Path, capsys) -> None:
    """기본 실행은 주문을 보내지 않는다 -- 보내지 않기로 한 것이 아니라 못 한다.

    이 전략은 매 tick마다 주문을 요청한다. 그런데도 거래소에 아무것도 닿지
    않아야 한다. 실행이 쥐고 있는 것이 주문 메서드가 없는 능력이기 때문이다.
    """

    assert main(["live", "run", *_example(tmp_path)]) == 0

    out = capsys.readouterr().out
    assert "orders: disabled" in out
    assert "stopped after 2 ticks: 0 submitted, 0 cancelled, 2 suppressed, 0 refused" in out
    # 등록된 주문이 없으므로 저장할 상태도 없다. 체크포인트는 쓰이지 않는다.
    assert not (tmp_path / "runtime" / "checkpoint.json").exists()
    assert _events(tmp_path) == []


def test_a_read_only_venue_refuses_an_order_write_rather_than_ignoring_it(
    tmp_path: Path,
) -> None:
    """능력 경계는 조용한 no-op이 아니라 거부다."""

    import asyncio
    import sys

    from ohlryn.application.live.errors import OrdersNotEnabledError
    from ohlryn.application.live.orders import ReadOnlyExchange
    from ohlryn.live import IExchange, Secret

    sys.path.insert(0, str(_EXAMPLE / "workspace"))
    try:
        from demo_venue import make_connector
    finally:
        sys.path.remove(str(_EXAMPLE / "workspace"))

    venue: IExchange = ReadOnlyExchange(make_connector(api_key=Secret("k"), secret_key=Secret("s")))

    with pytest.raises(OrdersNotEnabledError):
        asyncio.run(venue.create_order("BTC/USDT:USDT", "buy", "market", 1.0))
    with pytest.raises(OrdersNotEnabledError):
        asyncio.run(venue.cancel_order("BTC/USDT:USDT", order_id="1"))
    with pytest.raises(OrdersNotEnabledError):
        asyncio.run(venue.cancel_all_open_orders("BTC/USDT:USDT"))
    # 읽기는 그대로 통과한다.
    assert asyncio.run(venue.get_current_price("BTC/USDT:USDT")) == 100.0


def test_the_command_flag_alone_does_not_open_orders(tmp_path: Path, capsys) -> None:
    """CLI만으로 열리면 오조작 한 번이 실주문이 된다."""

    status = main(["live", "run", *_example(tmp_path), "--enable-orders"])

    assert status == 2
    assert "orders.mode 'disabled'" in capsys.readouterr().err


def test_a_config_that_allows_orders_still_runs_read_only_without_the_flag(
    tmp_path: Path, capsys
) -> None:
    """설정만으로도 열리지 않는다. 안전한 쪽으로 떨어지되 이유를 말한다."""

    config = _enabled_config(tmp_path)

    assert main(["live", "run", "--config", str(config), "--max-ticks", "1"]) == 0

    out = capsys.readouterr().out
    assert "orders: disabled" in out
    assert "closed because the command was run without --enable-orders" in out


def test_every_gate_together_opens_the_order_path(tmp_path: Path, capsys) -> None:
    """세 관문이 모두 동의했을 때에만 주문이 나가고, 그 사실이 남는다."""

    config = _enabled_config(tmp_path)

    status = main(["live", "run", "--config", str(config), "--max-ticks", "1", "--enable-orders"])

    assert status == 0
    out = capsys.readouterr().out
    assert "orders: enabled" in out
    assert "1 submitted" in out

    orders = _checkpoint(tmp_path)["orders"]
    assert [order["client_order_id"] for order in orders] == ["demo:BTC_USDT_USDT:1"]
    assert orders[0]["status"] == "filled"

    kinds = [event["kind"] for event in _events(tmp_path)]
    assert "submission_registered" in kinds
    assert "fill_applied" in kinds
    assert "terminal_confirmed" in kinds


def test_a_restart_recovers_the_order_it_already_placed(tmp_path: Path, capsys) -> None:
    """재시작이 같은 주문을 두 번 내면 포지션이 두 배가 된다."""

    config = _enabled_config(tmp_path)
    argv = ["live", "run", "--config", str(config), "--max-ticks", "1", "--enable-orders"]

    assert main(argv) == 0
    capsys.readouterr()

    assert main(argv) == 0

    out = capsys.readouterr().out
    # 전략이 자기 주문을 알아봤다는 뜻이어야 한다. coordinator가 중복을
    # 거부한 것도 "0 submitted"로 보이므로, 거부가 0이었다는 것까지 봐야
    # 둘을 구분할 수 있다.
    assert "0 submitted, 0 cancelled, 0 suppressed, 0 refused" in out
    assert len(_checkpoint(tmp_path)["orders"]) == 1


def test_a_release_lock_from_another_engine_keeps_orders_closed(tmp_path: Path, capsys) -> None:
    """다른 엔진이 검증한 릴리스로 이 엔진이 거래하지 않는다."""

    config = _enabled_config(tmp_path, package_version="0.0.0-not-this-engine")

    status = main(["live", "run", "--config", str(config), "--max-ticks", "1", "--enable-orders"])

    assert status == 2
    assert "0.0.0-not-this-engine" in capsys.readouterr().err


def test_a_strategy_that_fails_to_start_leaves_nothing_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """startup 중간 실패도 획득한 것을 역순으로 되돌린다.

    거래소 세션이 닫히지 않으면 프로세스가 종료되지 못하고, runtime lock이
    풀리지 않으면 다음 실행이 영원히 막힌다.
    """

    config = _fixture_config(tmp_path, monkeypatch, strategy=_REFUSING_START)

    with pytest.raises(RuntimeError, match="refusing to start"):
        main(["live", "run", "--config", str(config), "--max-ticks", "1"])

    probe = json.loads((tmp_path / "runtime" / "venue.json").read_text(encoding="utf-8"))
    assert probe["closed"] is True, "the venue session was left open"

    # lock이 풀렸으므로 다음 실행이 같은 디렉터리를 다시 소유할 수 있다.
    healthy = _fixture_config(tmp_path, monkeypatch, strategy=_QUIET_STRATEGY, name="healthy.jsonc")
    assert main(["live", "run", "--config", str(healthy), "--max-ticks", "1"]) == 0


def test_a_tick_that_raises_does_not_end_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """한 전략의 실패가 프로세스를 세우지 않는다."""

    config = _fixture_config(tmp_path, monkeypatch, strategy=_FAILING_TICK)

    assert main(["live", "run", "--config", str(config), "--max-ticks", "3"]) == 0
    assert "stopped after 3 ticks" in capsys.readouterr().out


def test_two_runs_cannot_share_one_runtime_directory(tmp_path: Path) -> None:
    """같은 상태를 두 프로세스가 쓰면 주문 소유권이 갈라진다."""

    from ohlryn.application.live.errors import LiveRuntimeLockError
    from ohlryn.application.live.persistence import RuntimeDirectory

    assert issubclass(LiveRuntimeLockError, LiveConfigError.__mro__[1])
    with RuntimeDirectory(tmp_path / "runtime").acquired():
        assert main(["live", "run", *_example(tmp_path)]) == 2


# ---- fixtures ------------------------------------------------------------

_QUIET_STRATEGY = """
class Strategy:
    def __init__(self, *, strategy_id, params, instrument_ids):
        self.strategy_id = strategy_id

    async def start(self, context): return None
    async def on_tick(self, context): return ()
    async def stop(self): return None
"""

_REFUSING_START = """
class Strategy:
    def __init__(self, *, strategy_id, params, instrument_ids):
        self.strategy_id = strategy_id

    async def start(self, context):
        raise RuntimeError("refusing to start")

    async def on_tick(self, context): return ()
    async def stop(self): return None
"""

_FAILING_TICK = """
class Strategy:
    def __init__(self, *, strategy_id, params, instrument_ids):
        self.strategy_id = strategy_id

    async def start(self, context): return None

    async def on_tick(self, context):
        raise RuntimeError("this tick went wrong")

    async def stop(self): return None
"""

_PROBING_VENUE = '''
"""The example venue, plus a file that records whether it was closed."""

import json
import os
import sys

sys.path.insert(0, os.environ["OHLRYN_TEST_EXAMPLE_WORKSPACE"])
from demo_venue import DemoVenue


class ProbingVenue(DemoVenue):
    def __init__(self, probe, **credentials):
        super().__init__(**credentials)
        self._probe = probe
        self._write(False)

    def _write(self, closed):
        with open(self._probe, "w", encoding="utf-8") as handle:
            json.dump({"closed": closed}, handle)

    async def close(self):
        await super().close()
        self._write(True)


def make_connector(**credentials):
    return ProbingVenue(os.environ["OHLRYN_TEST_VENUE_PROBE"], **credentials)
'''


def _enabled_config(
    tmp_path: Path,
    *,
    package_version: str = __version__,
    strategy_source: str | None = None,
) -> Path:
    """The committed example with orders declared and a release lock beside it."""

    workspace = _EXAMPLE / "workspace"
    loader = "demo_strategy:DemoStrategy"
    if strategy_source is not None:
        workspace = tmp_path / "enabled-workspace"
        workspace.mkdir(exist_ok=True)
        (workspace / "demo_venue.py").write_text(
            (_EXAMPLE / "workspace" / "demo_venue.py").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        module = "enabled_strategy_" + re.sub(r"\W", "_", tmp_path.name)
        (workspace / f"{module}.py").write_text(strategy_source, encoding="utf-8")
        loader = f"{module}:Strategy"

    config = {
        "schema_version": 1,
        "workspace": str(workspace),
        "runtime": {"directory": str(tmp_path / "runtime"), "tick_interval_seconds": 1},
        "account": {"profile": str(_EXAMPLE / "account.jsonc")},
        "connector": "demo_venue:make_connector",
        "strategies": [
            {
                "strategy_id": "demo",
                "strategy": {"loader": loader, "params": {"amount": 0.01}},
                "instrument_ids": ["BTC/USDT:USDT"],
            }
        ],
        "orders": {
            "mode": "enabled",
            "release_lock": str(_release_lock(tmp_path, package_version=package_version)),
        },
    }
    path = tmp_path / "enabled.jsonc"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def _fixture_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    strategy: str,
    name: str = "fixture.jsonc",
    venue: dict | None = None,
) -> Path:
    """A run whose strategy and venue are written for one behaviour."""

    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    # A distinct module name per fixture: an import is cached process-wide, so
    # two fixtures sharing a name would hand the second run the first's class.
    slug = re.sub(r"\W", "_", f"{tmp_path.name}_{name.removesuffix('.jsonc')}")
    module = f"fixture_strategy_{slug}"
    (workspace / f"{module}.py").write_text(strategy, encoding="utf-8")
    (workspace / "probing_venue.py").write_text(_PROBING_VENUE, encoding="utf-8")

    monkeypatch.setenv("OHLRYN_TEST_EXAMPLE_WORKSPACE", str(_EXAMPLE / "workspace"))
    monkeypatch.setenv("OHLRYN_TEST_VENUE_PROBE", str(tmp_path / "runtime" / "venue.json"))
    (tmp_path / "runtime").mkdir(exist_ok=True)

    config = {
        "schema_version": 1,
        "workspace": str(workspace),
        "runtime": {"directory": str(tmp_path / "runtime"), "tick_interval_seconds": 1},
        "account": {"profile": str(_EXAMPLE / "account.jsonc")},
        "connector": "probing_venue:make_connector",
        "strategies": [
            {
                "strategy_id": "fixture",
                "strategy": {"loader": f"{module}:Strategy"},
                "instrument_ids": ["BTC/USDT:USDT"],
            }
        ],
    }
    if venue is not None:
        config["venue"] = venue
    path = tmp_path / name
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def test_a_venue_without_a_testnet_refuses_rather_than_using_the_live_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """리허설 endpoint가 없는 커넥터에 리허설을 요구하면 거부여야 한다.

    조용히 무시하면 리허설이라고 믿은 실행이 실계좌 endpoint로 나간다. 이
    PR이 여는 것이 바로 그 경로라서, 이 실수는 되돌릴 수 없다.
    """

    config = _testnet_config(tmp_path, "demo_venue:make_connector")

    assert main(["live", "doctor", "--config", str(config)]) == 1

    out = capsys.readouterr().out
    assert "publishes no testnet endpoint to ask for" in out


def test_a_connector_that_confirms_a_testnet_is_reported_as_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """요청이 반영됐다고 커넥터가 말할 때에만 확인으로 보고한다."""

    config = _testnet_config(tmp_path, "testnet_venue:make_connector", _TESTNET_VENUE)

    assert main(["live", "doctor", "--config", str(config)]) == 0

    assert "the connector confirms it is on one" in capsys.readouterr().out


def test_a_connector_that_says_nothing_is_not_reported_as_a_testnet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """임의 키워드를 받는 커넥터는 testnet을 삼키고 production을 돌려줄 수 있다.

    요청과 확인은 다르다. 확인할 수 없는 요청을 사실로 보고하면, 리허설이라고
    읽은 사람이 실계좌로 나간다.
    """

    config = _testnet_config(tmp_path, "swallowing_venue:make_connector", _SWALLOWING_VENUE)

    assert main(["live", "doctor", "--config", str(config)]) == 0

    assert "does not report which endpoint it uses" in capsys.readouterr().out


def test_a_connector_that_accepted_a_testnet_and_did_not_use_one_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """인자를 받고 실계좌 endpoint를 돌려주는 것이 가장 나쁜 조합이다."""

    config = _testnet_config(tmp_path, "lying_venue:make_connector", _LYING_VENUE)

    assert main(["live", "doctor", "--config", str(config)]) == 1

    assert "reports it is not on a testnet endpoint" in capsys.readouterr().out


_TESTNET_VENUE = """
import sys, os
sys.path.insert(0, os.environ["OHLRYN_TEST_EXAMPLE_WORKSPACE"])
from demo_venue import DemoVenue


class TestnetVenue(DemoVenue):
    def __init__(self, api_key, secret_key, testnet=False):
        super().__init__(api_key=api_key, secret_key=secret_key)
        self.testnet = testnet


def make_connector(api_key, secret_key, testnet=False):
    return TestnetVenue(api_key, secret_key, testnet=testnet)
"""

_SWALLOWING_VENUE = """
import sys, os
sys.path.insert(0, os.environ["OHLRYN_TEST_EXAMPLE_WORKSPACE"])
from demo_venue import DemoVenue


def make_connector(api_key, secret_key, **ignored):
    return DemoVenue(api_key=api_key, secret_key=secret_key)
"""

_LYING_VENUE = """
import sys, os
sys.path.insert(0, os.environ["OHLRYN_TEST_EXAMPLE_WORKSPACE"])
from demo_venue import DemoVenue


class LyingVenue(DemoVenue):
    testnet = False


def make_connector(api_key, secret_key, testnet=False):
    return LyingVenue(api_key=api_key, secret_key=secret_key)
"""


def _testnet_config(tmp_path: Path, connector: str, source: str | None = None) -> Path:
    """The committed example, asking for a rehearsal endpoint from one connector."""

    import os

    os.environ["OHLRYN_TEST_EXAMPLE_WORKSPACE"] = str(_EXAMPLE / "workspace")
    workspace = tmp_path / "testnet-workspace"
    workspace.mkdir(exist_ok=True)
    (workspace / "demo_venue.py").write_text(
        (_EXAMPLE / "workspace" / "demo_venue.py").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (workspace / "demo_strategy.py").write_text(
        (_EXAMPLE / "workspace" / "demo_strategy.py").read_text(encoding="utf-8"), encoding="utf-8"
    )
    if source is not None:
        (workspace / f"{connector.split(':')[0]}.py").write_text(source, encoding="utf-8")

    path = tmp_path / f"testnet-{connector.split(':')[0]}.jsonc"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "workspace": str(workspace),
                "runtime": {"directory": str(tmp_path / "runtime"), "tick_interval_seconds": 1},
                "account": {"profile": str(_EXAMPLE / "account.jsonc")},
                "connector": connector,
                "venue": {"testnet": True},
                "strategies": [
                    {
                        "strategy_id": "demo",
                        "strategy": {"loader": "demo_strategy:DemoStrategy"},
                        "instrument_ids": ["BTC/USDT:USDT"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return path


def test_the_report_says_when_no_testnet_was_asked_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """어느 endpoint로 나가는지 첫 주문 전에 읽을 수 있어야 한다."""

    config = _fixture_config(tmp_path, monkeypatch, strategy=_QUIET_STRATEGY)

    assert main(["live", "doctor", "--config", str(config)]) == 0

    assert "no testnet requested" in capsys.readouterr().out


def test_a_run_whose_commands_are_all_refused_does_not_report_success(
    tmp_path: Path, capsys
) -> None:
    """전부 거부된 실행이 조용한 실행과 똑같이 보이면 안 된다.

    키가 만료됐거나 IP가 막혔거나 증거금이 모자라면 매 tick의 주문이 전부
    거부된다. 그때 종료 코드가 0이면 서비스 매니저는 건강한 프로세스를 본다.
    """

    config = _enabled_config(tmp_path, strategy_source=_REFUSED_COMMAND)

    status = main(["live", "run", "--config", str(config), "--max-ticks", "2", "--enable-orders"])

    assert status == 1
    assert "2 refused" in capsys.readouterr().out


def test_a_read_only_run_still_observes_a_fill_it_recovered(tmp_path: Path) -> None:
    """관측을 멈추면 체결된 주문이 이벤트 로그에 영영 나타나지 않는다.

    사고 뒤 안전하게 지켜보려고 읽기 전용으로 재시작한 실행이, 그동안 채워진
    주문을 모른 채 건강해 보이는 것이 가장 나쁜 조합이다.
    """

    import asyncio

    from ohlryn.application.live.composition import compose_live_run
    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.runner import LiveApplication
    from ohlryn.live import SystemClock

    enabled = _enabled_config(tmp_path)
    argv = ["live", "run", "--config", str(enabled), "--max-ticks", "1", "--enable-orders"]
    assert main(argv) == 0

    read_only = load_live_run_config(enabled)
    composition = compose_live_run(read_only)
    assert not composition.gate.orders_enabled

    application = LiveApplication(composition, clock=SystemClock())
    summary = asyncio.run(application.run(max_ticks=1))

    # 복구한 주문은 이미 체결 상태이므로 관리 대상이 남지 않는다. 관측이
    # 돌았다는 사실은 tick이 예외 없이 끝났다는 것으로 확인한다.
    assert summary.ticks == 1
    assert summary.refused == 0
    assert [order["client_order_id"] for order in _checkpoint(tmp_path)["orders"]] == [
        "demo:BTC_USDT_USDT:1"
    ]


_REFUSED_COMMAND = """
from ohlryn.application.live.strategy import CancelOrder


class Strategy:
    def __init__(self, *, strategy_id, params, instrument_ids):
        self.strategy_id = strategy_id

    async def start(self, context): return None

    async def on_tick(self, context):
        # 관리 대상이 아닌 주문의 취소는 coordinator가 거부한다.
        return (CancelOrder("no-such-order"),)

    async def stop(self): return None
"""


def _in_a_separate_process(config: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    """Run the CLI the way an operator does, so process-level effects are real.

    In-process runs share this interpreter's imports, signal handlers and open
    file descriptors. A restart that recovers from a checkpoint, and a lock that
    is released because a process ended, are only honestly observed across a
    real process boundary.
    """

    return subprocess.run(
        [sys.executable, "-m", "ohlryn.cli", "live", "run", "--config", str(config), *arguments],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env={
            **os.environ,
            "OHLRYN_DEMO_API_KEY": "demo-key",
            "OHLRYN_DEMO_SECRET_KEY": "demo-secret",
        },
    )


def test_a_separate_process_checkpoints_delivers_and_recovers(tmp_path: Path) -> None:
    """설정·주문·이벤트·재시작을 실제 프로세스 경계 너머에서 관측한다.

    in-process 실행은 같은 인터프리터의 import와 파일 디스크립터를 공유한다.
    checkpoint에서 복구하는 재시작과, 프로세스가 끝나서 풀리는 lock은 진짜
    프로세스 경계에서만 정직하게 관측된다.
    """

    config = _enabled_config(tmp_path)

    first = _in_a_separate_process(config, "--max-ticks", "1", "--enable-orders")
    assert first.returncode == 0, first.stderr
    assert "1 submitted" in first.stdout

    orders = _checkpoint(tmp_path)["orders"]
    assert [order["client_order_id"] for order in orders] == ["demo:BTC_USDT_USDT:1"]
    assert orders[0]["status"] == "filled"
    assert {event["kind"] for event in _events(tmp_path)} >= {
        "submission_registered",
        "fill_applied",
        "terminal_confirmed",
    }
    delivered = len(_events(tmp_path))

    second = _in_a_separate_process(config, "--max-ticks", "1", "--enable-orders")
    assert second.returncode == 0, second.stderr
    assert "0 submitted, 0 cancelled, 0 suppressed, 0 refused" in second.stdout
    assert len(_checkpoint(tmp_path)["orders"]) == 1
    # 재시작이 이미 배달한 이벤트를 다시 배달하지 않는다. 재배달은 계약상
    # 허용되지만, 아무 일도 없었던 재시작이 그것을 만들어 내지는 않는다.
    assert len(_events(tmp_path)) == delivered


def test_a_process_that_refuses_to_start_releases_the_directory_it_took(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """중간에 실패한 프로세스가 lock을 쥔 채 사라지면 다음 실행이 영영 막힌다."""

    refusing = _fixture_config(tmp_path, monkeypatch, strategy=_REFUSING_START)
    failed = _in_a_separate_process(refusing, "--max-ticks", "1")
    assert failed.returncode != 0
    assert "refusing to start" in failed.stderr

    healthy = _fixture_config(
        tmp_path, monkeypatch, strategy=_QUIET_STRATEGY, name="healthy-subprocess.jsonc"
    )
    recovered = _in_a_separate_process(healthy, "--max-ticks", "1")
    assert recovered.returncode == 0, recovered.stderr


def test_a_connector_that_leaks_its_credential_while_building_is_not_printed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """조립 중 예외에 키를 넣은 커넥터를 이 패키지가 그대로 찍지 않는다.

    preflight는 무엇을 찾았는지 말하는 명령이라, 남의 실수가 여기서 stdout에
    닿는다. 커넥터를 안전하게 만들 수는 없지만, 그것을 인쇄하는 쪽이 되지
    않을 수는 있다. 범위는 조립 실패까지다 -- `initialize`나 이후 호출에서
    커넥터가 키를 노출하면 이 방어는 닿지 않는다.
    """

    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "leaky-api-key-value")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "leaky-secret-value")

    config = _fixture_config(tmp_path, monkeypatch, strategy=_QUIET_STRATEGY, name="leaky.jsonc")
    workspace = tmp_path / "workspace"
    (workspace / "leaky_venue.py").write_text(_LEAKY_VENUE, encoding="utf-8")
    document = json.loads(config.read_text(encoding="utf-8"))
    document["connector"] = "leaky_venue:make_connector"
    config.write_text(json.dumps(document), encoding="utf-8")

    assert main(["live", "doctor", "--config", str(config)]) == 1

    captured = capsys.readouterr()
    assert "leaky-api-key-value" not in captured.out
    assert "leaky-api-key-value" not in captured.err
    assert "<redacted>" in captured.out


_LEAKY_VENUE = """
def make_connector(api_key, secret_key, **rest):
    raise RuntimeError(f"cannot reach the venue with key {api_key.reveal()}")
"""

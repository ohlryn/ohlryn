"""The gate in front of an order write, proved at the boundary itself.

The runner also refuses to route an order command on a read-only run, and that
belt is worth having -- but a test that only exercises the runner cannot tell a
capability boundary from a well-behaved caller. So these ask the boundary
directly: what does the object the run holds do when it is asked to write, and
what does the gate decide for each combination of the three things that have to
agree.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ohlryn import __version__
from ohlryn.application.live.composition import compose_live_run
from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.errors import LiveConfigError, OrdersNotEnabledError
from ohlryn.application.live.orders import OrderAuthorization, decide_order_gate
from ohlryn.cli import main

_EXAMPLE = Path(__file__).parents[1] / "examples" / "live-walkthrough"
_DIGEST = "b" * 64


@pytest.fixture(autouse=True)
def _demo_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "demo-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "demo-secret")


def _gate(*, config: bool, command: bool, lock: str | None) -> object:
    return decide_order_gate(
        account_id="demo-account",
        config_requested=config,
        command_requested=command,
        release_semantic_fingerprint=lock,
    )


def test_no_two_of_the_three_gates_open_the_order_path() -> None:
    """셋 중 둘까지는 어떤 조합이어도 열리지 않는다.

    이 표가 없으면 「관문 세 개」는 우연히 세 개인 상태가 된다. 한 관문의
    판정을 지워도 나머지 둘이 늘 함께 참인 테스트만 있으면 아무것도 깨지지
    않기 때문이다.
    """

    assert not _gate(config=False, command=False, lock=None).orders_enabled
    assert not _gate(config=True, command=False, lock=None).orders_enabled
    assert not _gate(config=True, command=False, lock=_DIGEST).orders_enabled
    assert not _gate(config=False, command=False, lock=_DIGEST).orders_enabled
    # 설정이 허용하고 명령이 요구했는데 lock이 없으면 여전히 닫혀 있고,
    # 무엇이 닫았는지도 말한다. 이유를 보지 않으면 관문 하나를 지워도
    # 다른 관문이 늘 함께 닫혀 있어 표가 통과해 버린다.
    without_lock = _gate(config=True, command=True, lock=None)
    assert not without_lock.orders_enabled
    assert without_lock.reasons == ("no verified release lock was accepted",)
    assert _gate(config=True, command=False, lock=None).reasons == (
        "the command was run without --enable-orders",
        "no verified release lock was accepted",
    )

    opened = _gate(config=True, command=True, lock=_DIGEST)
    assert opened.orders_enabled
    assert opened.reasons == ()
    assert isinstance(opened.authorization, OrderAuthorization)


def test_the_gate_refuses_a_command_that_contradicts_its_config() -> None:
    """어느 쪽도 말하지 않은 실행으로 조용히 내려가지 않는다."""

    with pytest.raises(LiveConfigError, match="--enable-orders"):
        _gate(config=False, command=True, lock=_DIGEST)


def test_an_authorization_cannot_be_built_outside_the_gate() -> None:
    """능력의 증거를 아무 데서나 만들 수 있으면 그것은 증거가 아니다."""

    with pytest.raises(TypeError, match="decide_order_gate"):
        OrderAuthorization(account_id="demo-account", release_semantic_fingerprint=_DIGEST)


async def test_a_read_only_run_is_handed_a_venue_that_cannot_write() -> None:
    """실행이 쥔 객체 자체가 쓰기를 못 해야 한다.

    runner가 주문 명령을 라우팅하지 않는다는 사실만으로는, 능력 경계와
    「행실 바른 호출자」를 구분할 수 없다.
    """

    composition = compose_live_run(load_live_run_config(_EXAMPLE / "config.jsonc"))

    assert not composition.gate.orders_enabled
    with pytest.raises(OrdersNotEnabledError):
        await composition.venue.create_order("BTC/USDT:USDT", "buy", "market", 0.01)
    with pytest.raises(OrdersNotEnabledError):
        await composition.venue.cancel_all_open_orders("BTC/USDT:USDT")
    # 읽기는 그대로다. 거부는 능력의 부재이지 연결의 부재가 아니다.
    assert await composition.venue.get_current_price("BTC/USDT:USDT") == 100.0


_PROBING_STRATEGY = '''
"""Tries to write straight at the venue it was handed, and records what happened."""

import json
import os


class Strategy:
    def __init__(self, *, strategy_id, params, instrument_ids):
        self.strategy_id = strategy_id
        self.symbol = instrument_ids[0]

    async def start(self, context):
        return None

    async def on_tick(self, context):
        try:
            await context.market.create_order(self.symbol, "buy", "market", 0.01)
        except Exception as error:
            outcome = type(error).__name__
        else:
            outcome = "accepted"
        with open(os.environ["OHLRYN_TEST_MARKET_PROBE"], "w", encoding="utf-8") as handle:
            json.dump({"outcome": outcome}, handle)
        return ()

    async def stop(self):
        return None
'''


def test_even_an_authorized_run_hands_its_strategy_a_read_only_venue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """주문이 열린 실행에서도 전략은 직접 쓸 수 없다.

    주문 식별과 누적 체결 워터마크는 coordinator의 것이다. 전략이 직접 쓰면
    화해되지 않는 두 번째 장부가 생긴다.
    """

    probe = tmp_path / "market-probe.json"
    monkeypatch.setenv("OHLRYN_TEST_MARKET_PROBE", str(probe))

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "probing_strategy.py").write_text(_PROBING_STRATEGY, encoding="utf-8")

    lock = tmp_path / "release.lock"
    lock.write_text(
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
                    "package_version": __version__,
                    "build_version": "demo",
                    "build_fingerprint": _DIGEST,
                },
                "generated_from": {"run_id": "demo-run", "manifest_fingerprint": _DIGEST},
                "verification": {"artifact_fingerprint": _DIGEST, "verdict": "verified"},
            }
        ),
        encoding="utf-8",
    )

    config = tmp_path / "live.jsonc"
    config.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "workspace": str(workspace),
                "runtime": {
                    "directory": str(tmp_path / "runtime"),
                    "tick_interval_seconds": 1,
                },
                "account": {"profile": str(_EXAMPLE / "account.jsonc")},
                "connector": f"{_venue_module(workspace)}:make_connector",
                "strategies": [
                    {
                        "strategy_id": "probe",
                        "strategy": {"loader": "probing_strategy:Strategy"},
                        "instrument_ids": ["BTC/USDT:USDT"],
                    }
                ],
                "orders": {"mode": "enabled", "release_lock": str(lock)},
            }
        ),
        encoding="utf-8",
    )

    status = main(["live", "run", "--config", str(config), "--max-ticks", "1", "--enable-orders"])

    assert status == 0
    assert json.loads(probe.read_text(encoding="utf-8"))["outcome"] == "OrdersNotEnabledError"


def _venue_module(workspace: Path) -> str:
    """Copy the example venue in beside the fixture strategy, under its own name."""

    source = (_EXAMPLE / "workspace" / "demo_venue.py").read_text(encoding="utf-8")
    (workspace / "gate_probe_venue.py").write_text(source, encoding="utf-8")
    return "gate_probe_venue"

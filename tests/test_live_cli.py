"""What `ohlryn live` answers before it is allowed to trade anything.

Every test here runs offline. The venue is a plugin the test supplies, no
credential is real, and nothing in this file can open a socket.
"""

from __future__ import annotations

import json
from pathlib import Path

from ohlryn.cli import main

_DEMO_PLUGIN = '''
"""An in-process venue and strategy, for a run that must not reach a network."""

from ohlryn.live import ExchangeOrder, IExchange, OrderStatus


class DemoVenue(IExchange):
    name = "demo"
    REQUIRED_CREDENTIALS = ("api_key", "secret_key")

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

    async def set_leverage(self, symbol, leverage): return None
    async def set_margin_mode(self, symbol, margin_mode): return None
    async def get_balance(self): return {}
    async def get_positions(self): return []
    async def get_position(self, symbol): return None

    async def fetch_ohlcv(self, symbol, timeframe, limit=1000, since=None):
        import pandas as pd
        return pd.DataFrame(columns=["date", "open", "high", "low", "close", "volume"])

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

    async def get_open_orders(self, symbol=None): return []
    async def get_order(self, symbol, order_id=None, client_order_id=None): return None
    async def get_orders(self, symbol, start_date=None, end_date=None, limit=500): return []
    async def get_executions(self, symbol, order_id): return []


def make_connector(**credentials):
    return DemoVenue(**credentials)


class DemoStrategy:
    def __init__(self, strategy_id, params, instrument_ids):
        self.strategy_id = strategy_id
        self.params = params
        self.instrument_ids = instrument_ids

    async def start(self, context): return None
    async def on_tick(self, context): return ()
    async def stop(self): return None
'''


def _offline_run(tmp_path: Path, *, config: dict | None = None) -> Path:
    """Write a complete offline live run: workspace plugin, account, config."""

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "demo.py").write_text(_DEMO_PLUGIN, encoding="utf-8")

    (tmp_path / "account.jsonc").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "account_id": "demo-account",
                "exchange": "demo",
                "market": "futures",
                "position_mode": "one-way",
                "credentials": {
                    "api_key_env": "OHLRYN_DEMO_API_KEY",
                    "secret_key_env": "OHLRYN_DEMO_SECRET_KEY",
                },
            }
        ),
        encoding="utf-8",
    )

    document = {
        "schema_version": 1,
        "workspace": "workspace",
        "runtime": {"directory": "runtime", "tick_interval_seconds": 1},
        "account": {"profile": "account.jsonc"},
        "connector": "demo:make_connector",
        "strategies": [
            {
                "strategy_id": "demo",
                "strategy": {"loader": "demo:DemoStrategy"},
                "instrument_ids": ["BTC/USDT:USDT"],
            }
        ],
    }
    if config is not None:
        document.update(config)
    path = tmp_path / "live.jsonc"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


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
    assert "account: demo-account" in out
    assert "status: ok" in out
    # 해석된 credential은 어디에도 나타나지 않는다.
    assert "demo-key" not in out
    assert "demo-secret" not in out


def test_live_doctor_says_what_the_release_lock_check_did_not_prove(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """검증 한계를 말하지 않는 preflight는 하지 않은 검사를 한 것처럼 읽힌다.

    이 릴리스는 lock의 모양·판정·엔진 동일성까지만 확인하고, 검증된
    RunArtifact로부터 fingerprint를 다시 계산하지는 않는다.
    """

    from ohlryn import __version__

    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "demo-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "demo-secret")
    digest = "a" * 64
    lock = tmp_path / "release.lock"
    lock.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "semantic_fingerprint": digest,
                "verified_run_fingerprint": digest,
                "strategy_source_fingerprint": digest,
                "strategy_config_fingerprint": digest,
                "parameter_schedule_fingerprint": None,
                "data_fingerprint": digest,
                "execution_fingerprint": digest,
                "engine": {
                    "package_version": __version__,
                    "build_version": "demo",
                    "build_fingerprint": digest,
                },
                "generated_from": {"run_id": "demo-run", "manifest_fingerprint": digest},
                "verification": {"artifact_fingerprint": digest, "verdict": "verified"},
            }
        ),
        encoding="utf-8",
    )
    config = _offline_run(
        tmp_path, config={"orders": {"mode": "enabled", "release_lock": "release.lock"}}
    )

    assert main(["live", "doctor", "--config", str(config), "--enable-orders"]) == 0

    out = capsys.readouterr().out
    assert "orders: enabled" in out
    assert "not checked: component fingerprints are not recomputed" in out


def test_live_doctor_refuses_a_strategy_that_does_not_answer_the_contract(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """tick 루프가 부를 메서드가 없으면 첫 tick이 아니라 여기서 알아야 한다."""

    monkeypatch.setenv("OHLRYN_DEMO_API_KEY", "demo-key")
    monkeypatch.setenv("OHLRYN_DEMO_SECRET_KEY", "demo-secret")
    config = _offline_run(tmp_path)
    workspace = tmp_path / "workspace"
    (workspace / "broken.py").write_text(
        "class NotAStrategy:\n"
        "    def __init__(self, **keywords):\n"
        "        self.strategy_id = keywords['strategy_id']\n",
        encoding="utf-8",
    )
    document = json.loads(config.read_text(encoding="utf-8"))
    document["strategies"][0]["strategy"]["loader"] = "broken:NotAStrategy"
    config.write_text(json.dumps(document), encoding="utf-8")

    assert main(["live", "doctor", "--config", str(config)]) == 1

    out = capsys.readouterr().out
    assert "does not answer the live strategy contract" in out
    assert "status: error" in out

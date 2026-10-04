"""One bot document, for the tests that need one written to disk.

Every live test used to assemble three or four files -- a run config, an account
profile, a strategy config and sometimes a release lock -- and each of them had
its own copy of the shape. One builder here instead, so a change to the document
lands in one place rather than in seven.
"""

from __future__ import annotations

import copy
import json
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest

_EXAMPLE = Path(__file__).parents[1] / "examples" / "live-walkthrough"

#: The demo venue and strategy the committed example ships, which every test
#: that only needs *a* runnable bot can borrow.
BOT: dict[str, Any] = {
    "workspace": {"source": "external", "path": str(_EXAMPLE / "workspace")},
    "account": {
        "settlement_currency": "USDT",
        "initial_cash": 10000,
        "margin": {"policy": "cross", "max_leverage": 1, "short_enabled": False},
    },
    "venue": {
        "exchange": "demo",
        "market": "futures",
        "position_mode": "one-way",
        "connector": "demo_venue:make_connector",
        "credentials": {
            "api_key_env": "OHLRYN_DEMO_API_KEY",
            "secret_key_env": "OHLRYN_DEMO_SECRET_KEY",
        },
    },
    "execution_policy": {"event_order": "candle_event_order_v1"},
    "cost_model": {
        "commission": {"enabled": True, "model": "proportional", "rate": 0.0005},
        "slippage": {"enabled": False, "model": "none", "rate": 0},
        "funding": {"enabled": False},
    },
    "mark_policy": {"policy": "position_worst"},
    "liquidation_policy": {"maintenance_margin_rate": 0.005},
    "data": {"exchange": "demo"},
    "runtime": {
        "directory": "runtime",
        "tick_interval_seconds": 0.001,
        "orders": "disabled",
    },
    "strategies": [
        {
            "id": "demo-momentum",
            "class_name": "MomentumStrategy",
            "instruments": ["BTC/USDT:USDT"],
            "timeframe": "1h",
            "live": {
                "informative_timeframes": [],
                "required_history_bars": 200,
            },
            "strategy_params": {"lookback": 20, "stake_amount": 100.0},
            "capital_weight": 1.0,
            "calendar": "always_open",
        }
    ],
}


def bot(**overrides: Any) -> dict[str, Any]:
    """The demo bot, with whatever this test states differently."""

    document = copy.deepcopy(BOT)
    document.update(copy.deepcopy(overrides))
    return document


def with_strategy(**changes: Any) -> dict[str, Any]:
    """The demo bot whose one strategy states these fields differently."""

    document = copy.deepcopy(BOT)
    changes = copy.deepcopy(changes)
    requirements = changes.pop("data_requirements", None)
    if requirements is not None:
        changes["timeframe"] = requirements["primary_timeframe"]
        changes["informative_timeframes"] = requirements.get("informative_timeframes", [])
        changes["required_history_bars"] = requirements["required_history_bars"]
    live_fields = {
        "informative_timeframes",
        "required_history_bars",
        "instrument_universe",
        "safety_limits",
        "verified_run",
        "stop_loss",
        "take_profit",
        "entry_lead_seconds",
        "execution_policy",
    }
    strategy = document["strategies"][0]
    strategy.update({key: value for key, value in changes.items() if key not in live_fields})
    strategy["live"].update({key: value for key, value in changes.items() if key in live_fields})
    return document


def resolved_manifest_spec(document: dict[str, Any]) -> dict[str, Any]:
    """The ``spec`` a published run artifact would embed for this document.

    A run artifact resolves each strategy's authoring ``instruments`` into
    plain ``instrument_ids`` (see ``ohlryn.config._resolve_strategy_instruments``),
    so a fixture standing in for one must make the same substitution rather
    than reuse the authoring document verbatim.
    """

    spec = copy.deepcopy(document)
    for strategy in spec.get("strategies", []):
        if not isinstance(strategy, dict):
            continue
        strategy.pop("live", None)
        if "instruments" not in strategy:
            continue
        declared = strategy.pop("instruments")
        strategy["instrument_ids"] = [
            item if isinstance(item, str) else item["id"] for item in declared
        ]
    return spec


def write_bot(
    tmp_path: Path, document: dict[str, Any] | None = None, name: str = "bot.jsonc"
) -> Path:
    """Write one bot document, pointing its runtime inside the test's directory."""

    resolved = copy.deepcopy(BOT if document is None else document)
    resolved.setdefault("runtime", {})["directory"] = str(tmp_path / "runtime")
    path = tmp_path / name
    path.write_text(json.dumps(resolved), encoding="utf-8")
    return path


#: The blocks a live document owns. Kept here as data so a test that splits the
#: demo bot cannot drift from what the loader closes the live document to.
LIVE_BLOCKS = ("venue", "runtime")


def write_split_bot(
    tmp_path: Path,
    document: dict[str, Any] | None = None,
    *,
    name: str = "strategy.jsonc",
    live_name: str = "live.jsonc",
    live_directory: Path | None = None,
    **live_changes: Any,
) -> tuple[Path, Path]:
    """Write the same bot as two documents: the strategy half and the live half.

    The split is a move, not a copy: every live block leaves the strategy
    document, so the pair states each field exactly once and a test cannot pass
    because the value it checks was written twice.
    """

    tmp_path.mkdir(parents=True, exist_ok=True)
    resolved = copy.deepcopy(BOT if document is None else document)
    live: dict[str, Any] = {}
    for block in LIVE_BLOCKS:
        if block in resolved:
            live[block] = resolved.pop(block)
    live.setdefault("runtime", {})["directory"] = str(tmp_path / "runtime")
    live.update(copy.deepcopy(live_changes))
    strategy_path = tmp_path / name
    strategy_path.write_text(json.dumps(resolved), encoding="utf-8")
    live_root = tmp_path if live_directory is None else live_directory
    live_root.mkdir(parents=True, exist_ok=True)
    live_path = live_root / live_name
    live_path.write_text(json.dumps(live), encoding="utf-8")
    return strategy_path, live_path


def write_manifest(
    tmp_path: Path,
    *,
    bots: dict[str, Any] | None = None,
    servers: dict[str, Any] | None = None,
    name: str = "deploy.toml",
) -> Path:
    """One v2 deploy manifest, translating old fixture shorthand at the test boundary."""

    tmp_path.mkdir(parents=True, exist_ok=True)
    resolved_bots: dict[str, Any] = {}
    for index, (bot_name, entry) in enumerate((bots or {}).items()):
        declared = copy.deepcopy(entry)
        environment = tmp_path / f"{bot_name}.env"
        environment.write_text(
            "EXCHANGE=binance\n"
            f"BINANCE_API_KEY={bot_name}-key\n"
            f"BINANCE_SECRET_KEY={bot_name}-secret\n"
            "WEB_USERNAME=operator\n"
            "WEB_PASSWORD=password\n"
            "TELEGRAM_TOKEN=telegram-token\n"
            "TELEGRAM_CHAT_ID=telegram-chat\n"
            "SERVER_NAME=test-server\n",
            encoding="utf-8",
        )
        environment.chmod(0o600)
        config = declared.get("config", "strategy.jsonc")
        resolved_bots[bot_name] = {
            "server": declared.get("server", "local"),
            "strategies": declared.get("strategies", [config]),
            "environment_file": declared.get("environment_file", environment.name),
            "monitor_port": declared.get("monitor_port", 8010 + index),
            "notifications": declared.get("notifications", "telegram"),
            "enabled": declared.get("enabled", True),
        }
    document: dict[str, Any] = {
        "repository": str(tmp_path),
        "monitor": {
            "host": "127.0.0.1",
            "allow_origin": "http://127.0.0.1:5173",
        },
        "bots": resolved_bots,
    }
    if servers is not None:
        document["servers"] = servers
    path = tmp_path / name
    path.write_text(_toml(document), encoding="utf-8")
    return path


def _toml(document: dict[str, Any]) -> str:
    lines: list[str] = []

    def scalar(value: Any) -> str:
        if isinstance(value, str):
            return json.dumps(value)
        if isinstance(value, bool):
            return str(value).lower()
        if isinstance(value, (int, float)):
            return str(value)
        if isinstance(value, list):
            return "[" + ", ".join(scalar(item) for item in value) + "]"
        raise TypeError(f"unsupported TOML fixture value: {value!r}")

    def table(path: tuple[str, ...], value: dict[str, Any]) -> None:
        if path:
            lines.append("[" + ".".join(path) + "]")
        for key, item in value.items():
            if not isinstance(item, dict):
                lines.append(f"{key} = {scalar(item)}")
        for key, item in value.items():
            if isinstance(item, dict):
                lines.append("")
                table((*path, key), item)

    table((), document)
    return "\n".join(lines) + "\n"


#: One serving block that satisfies the loader, for tests about something else.
SERVING: dict[str, Any] = {
    "port": 8014,
    "auth": {"token_env": "OHLRYN_CONSOLE_TOKEN"},
}


def demo_venue_class(monkeypatch: pytest.MonkeyPatch) -> type:
    """The example's demo connector class -- the one a composed run loads.

    A run puts its workspace on the import path only while it resolves the
    connector, so ``demo_venue`` was importable here only when an earlier test
    on the same worker had composed a run first: alone, or first on its xdist
    worker, the import failed. The workspace goes on the path for this test,
    and the module this returns is the one composition then finds cached.
    """

    monkeypatch.syspath_prepend(str(_EXAMPLE / "workspace"))
    return import_module("demo_venue").DemoVenue

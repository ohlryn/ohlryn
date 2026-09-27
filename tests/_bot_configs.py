"""One bot document, for the tests that need one written to disk.

Every live test used to assemble three or four files -- a run config, an account
profile, a strategy config and sometimes a release lock -- and each of them had
its own copy of the shape. One builder here instead, so a change to the document
lands in one place rather than in seven.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

_EXAMPLE = Path(__file__).parents[1] / "examples" / "live-walkthrough"

#: The demo venue and strategy the committed example ships, which every test
#: that only needs *a* runnable bot can borrow.
BOT: dict[str, Any] = {
    "schema_version": 1,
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
        "tick_interval_seconds": 1,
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
    live: dict[str, Any] = {"schema_version": resolved["schema_version"]}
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
    name: str = "ohlryn-deploy.jsonc",
) -> Path:
    """One deploy manifest, for the tests that need documents placed somewhere."""

    document: dict[str, Any] = {"schema_version": 1, "bots": bots or {}}
    if servers is not None:
        document["servers"] = servers
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / name
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


#: One serving block that satisfies the loader, for tests about something else.
SERVING: dict[str, Any] = {
    "port": 8014,
    "auth": {"token_env": "OHLRYN_CONSOLE_TOKEN"},
}

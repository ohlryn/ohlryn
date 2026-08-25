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
    "instruments": [
        {
            "id": "BTC/USDT:USDT",
            "currency": "BTC",
            "settlement_currency": "USDT",
            "type": "perpetual",
            "multiplier": 1,
        }
    ],
    "execution_policy": {"event_order": "candle_event_order_v1"},
    "cost_model": {
        "commission": {"enabled": True, "model": "proportional", "rate": 0.0005},
        "slippage": {"enabled": False, "model": "none", "rate": 0},
        "funding": {"enabled": False},
    },
    "mark_policy": {"policy": "position_worst"},
    "liquidation_policy": {"maintenance_margin_rate": 0.005},
    "data": {"dir": "data", "exchange": "demo", "market_type": "crypto"},
    "runtime": {
        "directory": "runtime",
        "tick_interval_seconds": 1,
        "orders": "disabled",
    },
    "strategies": [
        {
            "id": "demo-momentum",
            "class_name": "MomentumStrategy",
            "instrument_ids": ["BTC/USDT:USDT"],
            "data_requirements": {
                "primary_timeframe": "1h",
                "informative_timeframes": [],
                "required_history_bars": 200,
                "event_timing": "closed-candle-only",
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
    document["strategies"][0].update(copy.deepcopy(changes))
    return document


def write_bot(
    tmp_path: Path, document: dict[str, Any] | None = None, name: str = "bot.jsonc"
) -> Path:
    """Write one bot document, pointing its runtime inside the test's directory."""

    resolved = copy.deepcopy(BOT if document is None else document)
    resolved.setdefault("runtime", {})["directory"] = str(tmp_path / "runtime")
    path = tmp_path / name
    path.write_text(json.dumps(resolved), encoding="utf-8")
    return path

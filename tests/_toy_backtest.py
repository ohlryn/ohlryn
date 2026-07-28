"""Shared toy backtest input builder for the integration test suites."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

# Candle open times run off this UTC epoch so a toy run may span more than
# one day; short runs keep their historical timestamps.
_TOY_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)

ENTRY_ONLY_STRATEGY = """
from ohlryn.strategy import IStrategy

class ToyStrategy(IStrategy):
    can_short = False

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows.loc[rows.index[-1], "enter_long"] = len(rows) == 1
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows.loc[rows.index[-1], "exit_long"] = False
        return rows
""".lstrip()


def entry_and_exit_strategy(exit_on_prefix_length: int) -> str:
    return ENTRY_ONLY_STRATEGY.replace(
        'rows.loc[rows.index[-1], "exit_long"] = False',
        f'rows.loc[rows.index[-1], "exit_long"] = len(rows) == {exit_on_prefix_length}',
    )


def build_inputs(
    tmp_path: Path,
    *,
    candles: list[dict[str, float]],
    strategy_source: str = ENTRY_ONLY_STRATEGY,
    strategy_extra: dict[str, object] | None = None,
    stake_amount: int | float = 99,
    margin_policy: str = "cash",
    leverage: int | float = 1,
    naked_short: bool = False,
    direction: str = "long_only",
    maintenance_margin_rate: float = 0,
    slippage_rate: float = 0,
    calendar_id: str = "always_open",
    start: datetime = _TOY_EPOCH,
):
    """Write one complete toy workspace/config/data set and return its run inputs."""

    from ohlryn.backtest import BacktestRunInputs
    from ohlryn.calendar import get_calendar

    calendar = get_calendar(calendar_id)

    workspace = tmp_path / "workspace"
    strategies = workspace / "strategies"
    strategies.mkdir(parents=True)
    (strategies / "toy.py").write_text(strategy_source, encoding="utf-8")
    strategy_payload: dict[str, object] = {
        "id": "toy",
        "class_name": "ToyStrategy",
        "instrument_ids": ["TOY-USDT"],
        "timeframe": "1h",
        "direction": direction,
        "stake_amount": stake_amount,
    }
    strategy_payload.update(strategy_extra or {})
    config = {
        "schema_version": 1,
        "account": {
            "settlement_currency": "USDT",
            "initial_cash": 1000,
            "margin": {
                "policy": margin_policy,
                "leverage": leverage,
                "borrow_enabled": False,
                "naked_short_enabled": naked_short,
            },
        },
        "instruments": [
            {
                "id": "TOY-USDT",
                "currency": "TOY",
                "settlement_currency": "USDT",
                "type": "spot",
                "multiplier": 1,
                "tick_size": 0.01,
                "quantity_step": 0.01,
            }
        ],
        "cost_model": {
            "commission": {"enabled": True, "model": "proportional", "rate": 0.001},
            "slippage": (
                {"enabled": True, "model": "proportional", "rate": slippage_rate}
                if slippage_rate
                else {"enabled": False, "model": "none", "rate": 0}
            ),
            "funding": {"enabled": False, "model": "none", "rate": 0},
        },
        "calendar": {
            "id": calendar.id.value,
            "kind": calendar.kind.value,
            "version": calendar.version,
            "timezone": calendar.timezone.key,
        },
        "execution_policy": {"event_order": "candle_event_order_v1"},
        "mark_policy": {"policy": "position_worst"},
        "liquidation_policy": {"maintenance_margin_rate": maintenance_margin_rate},
        "data": {"format": "ohlryn-candle-frame-json-v1"},
        "workspace": {"source": "external"},
        "report": {"format": "run-artifact-v1"},
        "strategies": [strategy_payload],
    }
    config_path = tmp_path / "config.jsonc"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    data = {
        "schema_version": 1,
        "instrument_id": "TOY-USDT",
        "timeframe": "1h",
        "candles": [
            {
                "open_time": (start + timedelta(hours=hour))
                .isoformat()
                .replace("+00:00", "Z"),
                "volume": 10,
                **candle,
            }
            for hour, candle in enumerate(candles)
        ],
    }
    data_path = tmp_path / "candles.json"
    data_path.write_text(json.dumps(data), encoding="utf-8")
    return BacktestRunInputs(
        config_path=config_path,
        workspace_path=workspace,
        strategy_class_name="ToyStrategy",
        data_path=data_path,
        output_root=tmp_path / "output",
        run_id="toy-run",
        created_at=datetime(2026, 1, 2, tzinfo=UTC),
        build_version="test-build",
        seed=7,
    )

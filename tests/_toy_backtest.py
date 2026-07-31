"""Shared toy backtest input builder for the integration test suites."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

# Candle open times run off this UTC epoch so a toy run may span more than
# one day; short runs keep their historical timestamps.
_TOY_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)

# Signals are a function of each row's own position, never of how many rows the
# callback happens to receive. A strategy that reads its argument's length reads
# the clock, which is exactly what a frame-wide callback pass no longer carries,
# so a length-dependent toy would mean something different in the two paths the
# causality suite compares.
ENTRY_ONLY_STRATEGY = """
from ohlryn.strategy import IStrategy

class ToyStrategy(IStrategy):
    can_short = False

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [position == 0 for position in range(len(rows))]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = False
        return rows
""".lstrip()


def entry_and_exit_strategy(exit_on_candle: int) -> str:
    """Exit on the 1-indexed candle ``exit_on_candle``, whatever the frame length."""

    return ENTRY_ONLY_STRATEGY.replace(
        'rows["exit_long"] = False',
        f'rows["exit_long"] = [position + 1 == {exit_on_candle} for position in range(len(rows))]',
    )


def _instrument_declaration(instrument_id: str) -> dict[str, object]:
    return {
        "id": instrument_id,
        "currency": instrument_id.split("-")[0],
        "settlement_currency": "USDT",
        "type": "spot",
        "multiplier": 1,
        "tick_size": 0.01,
        "quantity_step": 0.01,
    }


def _candle_document(
    instrument_id: str,
    timeframe: str,
    candles: list[dict[str, float]],
    start: datetime,
    hours: list[int] | None = None,
) -> dict[str, object]:
    """One candle document. ``hours`` places the rows on a sparse timeline."""

    offsets = hours if hours is not None else list(range(len(candles)))
    return {
        "schema_version": 1,
        "instrument_id": instrument_id,
        "timeframe": timeframe,
        "candles": [
            {
                "open_time": (start + timedelta(hours=hour)).isoformat().replace("+00:00", "Z"),
                "volume": 10,
                **candle,
            }
            for hour, candle in zip(offsets, candles, strict=True)
        ],
    }


def build_multi_instrument_inputs(
    tmp_path: Path,
    *,
    candles_by_instrument: dict[str, list[dict[str, float]]],
    hours_by_instrument: dict[str, list[int]] | None = None,
    strategy_source: str = ENTRY_ONLY_STRATEGY,
    strategy_extra: dict[str, object] | None = None,
    strategies: list[dict[str, object]] | None = None,
    declaration_order: list[str] | None = None,
    stake_amount: int | float = 99,
    initial_cash: int | float = 1000,
    margin_policy: str = "cash",
    leverage: int | float = 1,
    naked_short: bool = False,
    maintenance_margin_rate: float = 0,
    mark_policy: str = "position_worst",
    calendar_id: str = "always_open",
    start: datetime = _TOY_EPOCH,
    write_data_directory: bool = True,
):
    """Write one workspace/config plus a per-instrument candle data directory.

    ``declaration_order`` controls only how the configuration happens to list
    its instruments, which is what a traversal-order test needs to vary.
    """

    from ohlryn.backtest import BacktestRunInputs
    from ohlryn.calendar import get_calendar

    calendar = get_calendar(calendar_id)
    instrument_ids = declaration_order or sorted(candles_by_instrument)

    workspace = tmp_path / "workspace"
    strategy_dir = workspace / "strategies"
    strategy_dir.mkdir(parents=True)
    (strategy_dir / "toy.py").write_text(strategy_source, encoding="utf-8")

    def _payload(overrides: dict[str, object]) -> dict[str, object]:
        payload: dict[str, object] = {
            "id": "toy",
            "class_name": "ToyStrategy",
            "instrument_ids": list(instrument_ids),
            "timeframe": "1h",
            "direction": "long_only",
            "stake_amount": stake_amount,
        }
        payload.update(strategy_extra or {})
        payload.update(overrides)
        return payload

    strategy_payloads = [_payload(overrides) for overrides in (strategies or [{}])]
    config = {
        "schema_version": 1,
        "account": {
            "settlement_currency": "USDT",
            "initial_cash": initial_cash,
            "margin": {
                "policy": margin_policy,
                "leverage": leverage,
                "borrow_enabled": False,
                "naked_short_enabled": naked_short,
            },
        },
        "instruments": [_instrument_declaration(name) for name in instrument_ids],
        "cost_model": {
            "commission": {"enabled": True, "model": "proportional", "rate": 0.001},
            "slippage": {"enabled": False, "model": "none", "rate": 0},
            "funding": {"enabled": False, "model": "none", "rate": 0},
        },
        "calendar": {
            "id": calendar.id.value,
            "kind": calendar.kind.value,
            "version": calendar.version,
            "timezone": calendar.timezone.key,
        },
        "execution_policy": {"event_order": "candle_event_order_v1"},
        "mark_policy": {"policy": mark_policy},
        "liquidation_policy": {"maintenance_margin_rate": maintenance_margin_rate},
        "data": {"format": "ohlryn-candle-frame-json-v1"},
        "workspace": {"source": "external"},
        "report": {"format": "run-artifact-v1"},
        "strategies": strategy_payloads,
    }
    config_path = tmp_path / "config.jsonc"
    config_path.write_text(json.dumps(config), encoding="utf-8")

    if write_data_directory:
        data_path = tmp_path / "candles"
        data_path.mkdir()
        for instrument_id, candles in candles_by_instrument.items():
            (data_path / f"{instrument_id}.json").write_text(
                json.dumps(
                    _candle_document(
                        instrument_id,
                        "1h",
                        candles,
                        start,
                        (hours_by_instrument or {}).get(instrument_id),
                    )
                ),
                encoding="utf-8",
            )
    else:
        only_id = next(iter(candles_by_instrument))
        data_path = tmp_path / "candles.json"
        data_path.write_text(
            json.dumps(
                _candle_document(only_id, "1h", candles_by_instrument[only_id], start)
            ),
            encoding="utf-8",
        )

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
    data_format: str = "ohlryn-candle-frame-json-v1",
):
    """Write one complete toy workspace/config/data set and return its run inputs.

    ``data_format`` selects the storage the config declares. A tabular format
    writes one feather/parquet document per instrument into a directory, which
    is the shape a run needs before it can declare a market series.
    """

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
        "data": {"format": data_format},
        "workspace": {"source": "external"},
        "report": {"format": "run-artifact-v1"},
        "strategies": [strategy_payload],
    }
    config_path = tmp_path / "config.jsonc"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    if data_format == "ohlryn-candle-frame-json-v1":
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
    else:
        import pandas as pd

        storage = data_format.removeprefix("ohlryn-candle-frame-").removesuffix("-v1")
        data_path = tmp_path / "candles"
        data_path.mkdir()
        table = pd.DataFrame(
            {
                "date": [start + timedelta(hours=hour) for hour in range(len(candles))],
                "volume": [10.0] * len(candles),
                **{
                    name: [float(candle[name]) for candle in candles]
                    for name in ("open", "high", "low", "close")
                },
            }
        )
        getattr(table, f"to_{storage}")(data_path / f"TOY-USDT.{storage}")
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


def open_interest_series(
    instrument_id: str = "BTC-USDT",
    count: int = 3,
    timeframe: timedelta = timedelta(hours=4),
    start: datetime = _TOY_EPOCH,
):
    """One validated open-interest series for the market-series suites."""

    import pandas as pd

    from ohlryn.data import MarketSeriesFrame

    return MarketSeriesFrame(
        instrument_id,
        "open_interest",
        timeframe,
        pd.DataFrame(
            {
                "date": [start + timeframe * step for step in range(count)],
                "open_interest": [1000.0 + step for step in range(count)],
            }
        ),
    )

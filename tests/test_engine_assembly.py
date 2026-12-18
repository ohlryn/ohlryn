"""What a specification is allowed to say, and what the engine receives from it.

The checks here are about the seam rather than about simulation: given a
document, is the engine configured to run what the document describes, and is a
document that says something this runtime cannot honour refused rather than run.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import pytest

from ohlryn.backtest.engine.artifact import (
    EngineArtifactError,
    build_engine_artifact,
    publish_engine_run,
)
from ohlryn.backtest.engine.assembly import (
    EngineAssemblyError,
    WorkspaceCatalog,
    build_engine,
    load_workspace_catalog,
)
from ohlryn.backtest.engine.data import MissingSeriesError
from ohlryn.backtest.report_definitions import REPORT_DEFINITIONS
from ohlryn.backtest.reporting import ArtifactReader
from ohlryn.backtest.spec import MarginPolicy
from ohlryn.config import (
    SpecValidationError,
    load_backtest_spec,
    load_backtest_spec_file,
    resolve_backtest_document,
)
from ohlryn.models.trade import PositionSide

_PAIR = "EXAMPLE/USDT"
_STRATEGY = '''
from ohlryn.strategy import IStrategy


class ExampleStrategy(IStrategy):
    can_short = False
    custom_leverage = 1
    # Declared empty and keyed by whole numbers: the strategy is the only thing
    # that knows the key type, because the document can only spell keys as text.
    weekday_weights: dict = {}
    per_instrument: dict = {"SEED/USDT": 1.0}
    # One declaration of each shape a document can spell, so the type a
    # parameter must arrive as has somewhere to be read from.
    entry_on: int = 1
    threshold: float = 0.5
    enabled: bool = True
    label: str = "base"

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = 0
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = 0
        return rows

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        return 10.0


class ShortingStrategy(ExampleStrategy):
    """The same strategy, except that it takes one short."""

    can_short = True

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = 0
        rows["enter_short"] = [int(position == 1) for position in range(len(rows))]
        return rows


class EnteringStrategy(ExampleStrategy):
    """Enter long on every pair at its second candle and hold."""

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [int(position == 1) for position in range(len(rows))]
        return rows


class AlwaysEnteringStrategy(ExampleStrategy):
    """Signal a long entry on every candle."""

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = 1
        return rows


class RuntimeLeverageStrategy(ExampleStrategy):
    """Raise leverage only after assembly has validated the declared value."""

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [int(position == 1) for position in range(len(rows))]
        return rows

    async def custom_stake_amount(self, current_time, pair, current_rate, side):
        self.custom_leverage = 5
        return await super().custom_stake_amount(current_time, pair, current_rate, side)
'''


def _shorting(document: dict) -> dict:
    """Point the document's one strategy at the class that takes a short."""

    document["strategies"][0]["class_name"] = "ShortingStrategy"
    return document


def _spec_document(**overrides) -> dict:
    document = {
        "schema_version": 1,
        "account": {
            "settlement_currency": "USDT",
            "initial_cash": 5000,
            "margin": {
                "policy": "cross",
                "max_leverage": 1,
                "short_enabled": False,
            },
        },
        "cost_model": {
            "commission": {"enabled": True, "model": "proportional", "rate": 0.0007},
            "slippage": {"enabled": True, "model": "proportional", "rate": 0.0003},
            "funding": {"enabled": False},
        },
        "execution_policy": {"event_order": "candle_event_order_v1"},
        "mark_policy": {"policy": "position_worst"},
        "liquidation_policy": {"maintenance_margin_rate": 0.004},
        "data": {"exchange": "example-venue"},
        "workspace": {"source": "external", "path": "workspace"},
        "strategies": [
            {
                "id": "example",
                "class_name": "ExampleStrategy",
                "instruments": [
                    {
                        "id": _PAIR,
                        "currency": "EXAMPLE",
                        "settlement_currency": "USDT",
                        "type": "spot",
                        "multiplier": 1,
                    }
                ],
                "timeframe": "1h",
                "calendar": "always_open",
            }
        ],
    }
    document.update(overrides)
    return document


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """A config directory with candles and strategy sources beside it."""

    strategies = tmp_path / "workspace" / "strategies"
    strategies.mkdir(parents=True)
    (strategies / "example.py").write_text(_STRATEGY, encoding="utf-8")

    candles = tmp_path / "data" / "example-venue"
    candles.mkdir(parents=True)
    frame = pd.DataFrame(
        {
            "date": pd.date_range("2026-01-01", periods=6, freq="1h", tz="UTC"),
            "open": [100.0] * 6,
            "high": [101.0] * 6,
            "low": [99.0] * 6,
            "close": [100.0] * 6,
            "volume": [10.0] * 6,
        }
    )
    frame.to_feather(candles / "EXAMPLE_USDT-1h.feather")
    return tmp_path


def _build(root: Path, document: dict):
    path = root / "config.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return build_engine(load_backtest_spec(path.read_text(encoding="utf-8")), config_root=root)


def test_the_engine_is_configured_from_the_document_it_was_given(workspace: Path) -> None:
    engine = _build(workspace, _spec_document())

    assert engine.executor.initial_capital == 5000
    assert engine.margin_mode is MarginPolicy.CROSS
    assert engine.maintenance_margin_rate == 0.004
    assert engine.data_provider.exchange == "example-venue"
    assert engine.applies_funding_fee is False
    assert engine.pair_session_map == {_PAIR: "always_open"}
    assert list(engine.strategy_map) == [(_PAIR, "example")]


def test_strategy_data_exchange_overrides_run_default_for_stock_candles(
    workspace: Path,
) -> None:
    document = _spec_document()
    document["account"]["settlement_currency"] = "USD"
    document["strategies"][0]["instruments"] = [
        {
            "id": "AAPL",
            "currency": "AAPL",
            "settlement_currency": "USD",
            "type": "spot",
        }
    ]
    document["strategies"][0]["data"] = {"exchange": "us"}
    document["strategies"][0]["timeframe"] = "1d"
    document["strategies"].append(
        {
            "id": "coin",
            "class_name": "ExampleStrategy",
            "instruments": [
                {
                    "id": "EXAMPLE/USD",
                    "currency": "EXAMPLE",
                    "settlement_currency": "USD",
                    "type": "spot",
                }
            ],
            "timeframe": "1d",
            "calendar": "always_open",
        }
    )
    stock_dir = workspace / "data" / "stocks" / "us" / "1d"
    stock_dir.mkdir(parents=True)
    frame = pd.DataFrame(
        {
            "date": pd.date_range("2026-01-02", periods=3, freq="1D", tz="UTC"),
            "open": [100.0, 101.0, 102.0],
            "high": [101.0, 102.0, 103.0],
            "low": [99.0, 100.0, 101.0],
            "close": [100.0, 101.0, 102.0],
            "adjusted_close": [100.0, 101.0, 102.0],
            "volume": [10.0, 10.0, 10.0],
        }
    )
    frame.to_parquet(stock_dir / "AAPL.parquet")
    frame.drop(columns="adjusted_close").to_feather(
        workspace / "data" / "example-venue" / "EXAMPLE_USD-1d.feather"
    )

    engine = _build(workspace, document)

    assert engine.pair_market_map["AAPL"] == ("stock", "us")
    assert engine.pair_market_map["EXAMPLE/USD"] == ("crypto", "example-venue")
    assert engine.pair_session_map == {"AAPL": "nyse_rth", "EXAMPLE/USD": "always_open"}
    assert engine.strategy_session_map[("AAPL", "example")] == "always_open"
    assert engine.start_date == pd.Timestamp("2026-01-02", tz="UTC").to_pydatetime()
    assert len(engine.data_provider.load_ohlcv_data("AAPL", "1d")) == 1
    assert len(engine.data_provider.load_ohlcv_data("EXAMPLE/USD", "1d")) == 3


async def test_external_fx_rate_is_applied_and_attested_in_actual_stock_run(
    workspace: Path,
) -> None:
    strategies = workspace / "workspace" / "strategies" / "example.py"
    strategies.write_text(
        _STRATEGY
        + """
class EnterOnceStrategy(ExampleStrategy):
    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [0, 1, 0, 0]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [0, 0, 1, 0]
        return rows
""",
        encoding="utf-8",
    )
    stock_dir = workspace / "data" / "stocks" / "us" / "1h"
    stock_dir.mkdir(parents=True)
    pd.DataFrame(
        {
            "date": pd.date_range("2026-01-02T14:30:00Z", periods=4, freq="1h"),
            "open": [100.0, 100.0, 110.0, 110.0],
            "high": [101.0, 101.0, 111.0, 111.0],
            "low": [99.0, 99.0, 109.0, 109.0],
            "close": [100.0, 100.0, 110.0, 110.0],
            "volume": [10.0] * 4,
        }
    ).to_parquet(stock_dir / "AAPL.parquet")
    fx_dir = workspace / "data" / "fx"
    fx_dir.mkdir()
    (fx_dir / "usd-usdt.csv").write_text(
        "observed_at,available_at,rate\n"
        "2026-01-02T14:00:00Z,2026-01-02T14:01:00Z,1.1\n"
        "2026-01-02T17:00:00Z,2026-01-02T17:01:00Z,1.2\n",
        encoding="utf-8",
    )
    document = _spec_document()
    document["account"]["initial_cash"] = 30_000_000
    document["account"]["fx_conversion"] = {
        "model": "external_series",
        "rates": [
            {
                "from_currency": "USD",
                "to_currency": "USDT",
                "series": "fx/usd-usdt",
                "max_age_seconds": 86400,
            }
        ],
    }
    document["strategies"][0].update(
        {
            "class_name": "EnterOnceStrategy",
            "data": {"exchange": "us"},
            "timeframe": "1h",
            "instruments": [
                {"id": "AAPL", "currency": "AAPL", "settlement_currency": "USD", "type": "spot"}
            ],
        }
    )
    engine = _build(workspace, document)
    assert engine.strategy_map[("AAPL", "example")].dp.exchange == "us"
    assert engine.strategy_map[("AAPL", "example")].dp.market_type.value == "stock"
    await engine.run_async()
    artifact = build_engine_artifact(
        engine,
        spec=load_backtest_spec(json.dumps(document)),
        run_id="fx-stock-run",
        created_at=datetime(2026, 1, 3, tzinfo=UTC),
    )
    assert "fx:USD/USDT:fx/usd-usdt" in artifact.manifest.series_fingerprints
    orders = artifact.orders.records
    assert len(orders) == 2
    assert orders[0]["native_currency"] == "USD"
    assert orders[0]["reporting_currency"] == "USDT"
    assert orders[0]["fx_rate"] == 1.1
    assert orders[1]["fx_rate"] == 1.2
    assert orders[0]["account_notional"] == pytest.approx(orders[0]["native_notional"] * 1.1)
    assert artifact.trades.records[0]["native_gross_pnl"] != artifact.trades.records[0]["gross_pnl"]
    publication = publish_engine_run(
        engine,
        spec=load_backtest_spec(json.dumps(document)),
        output_root=workspace / "results",
        run_id="fx-stock-published",
        created_at=datetime(2026, 1, 3, tzinfo=UTC),
    )
    assert publication.report["reconciliation_delta"] == pytest.approx(0, abs=1e-7)
    assert publication.report["net_profit"] == pytest.approx(
        publication.report["final_equity"] - 30_000_000
    )
    assert publication.report["strategy_contributions"]["example"] == pytest.approx(
        publication.report["net_profit"]
    )
    model = ArtifactReader().read(publication.artifact_path)
    account_mdd = REPORT_DEFINITIONS.build("generic-summary", model).metrics["mtm_mdd"].value
    trade_mdd = REPORT_DEFINITIONS.build("drawdown-profile", model).metrics["realized_mdd"].value
    assert trade_mdd == pytest.approx(account_mdd)
    assert trade_mdd == pytest.approx(publication.report["trade_mdd"], abs=1e-10)
    final_equity = publication.report["final_equity"]
    engine.executor.equity_curve[-1]["equity"] = final_equity + 32 * math.ulp(final_equity)
    rounded = publish_engine_run(
        engine,
        spec=load_backtest_spec(json.dumps(document)),
        output_root=workspace / "results",
        run_id="fx-stock-rounded",
        created_at=datetime(2026, 1, 3, tzinfo=UTC),
    )
    assert rounded.report["reconciliation_delta"] - publication.report[
        "reconciliation_delta"
    ] == pytest.approx(32 * math.ulp(final_equity), abs=1e-12)
    engine.executor.equity_curve[-1]["equity"] = final_equity + 0.01
    with pytest.raises(EngineArtifactError, match="does not reconcile"):
        build_engine_artifact(
            engine,
            spec=load_backtest_spec(json.dumps(document)),
            run_id="missing-cent",
            created_at=datetime(2026, 1, 3, tzinfo=UTC),
        )
    engine.executor.equity_curve[-1]["equity"] = final_equity
    engine.repository.trades.clear()
    with pytest.raises(EngineArtifactError, match="does not reconcile"):
        build_engine_artifact(
            engine,
            spec=load_backtest_spec(json.dumps(document)),
            run_id="missing-trade",
            created_at=datetime(2026, 1, 3, tzinfo=UTC),
        )


async def test_stock_signal_pair_uses_strategy_source_and_is_fingerprinted(
    workspace: Path,
) -> None:
    strategies = workspace / "workspace" / "strategies" / "example.py"
    strategies.write_text(
        _STRATEGY
        + """
class SignalPairStrategy(ExampleStrategy):
    signal_pair = "SPY"

    async def calculate_indicators(self, pair, dataframe):
        self.dp.load_ohlcv_data(self.signal_pair, self.timeframe)
        return dataframe.copy()
""",
        encoding="utf-8",
    )
    stock_dir = workspace / "data" / "stocks" / "us" / "1h"
    stock_dir.mkdir(parents=True)
    for pair in ("AAPL", "SPY"):
        pd.DataFrame(
            {
                "date": pd.date_range("2026-01-02T14:30:00Z", periods=3, freq="1h"),
                "open": [100.0] * 3,
                "high": [101.0] * 3,
                "low": [99.0] * 3,
                "close": [100.0] * 3,
                "volume": [1.0] * 3,
            }
        ).to_parquet(stock_dir / f"{pair}.parquet")
    document = _spec_document()
    document["account"]["settlement_currency"] = "USD"
    document["strategies"][0].update(
        {
            "class_name": "SignalPairStrategy",
            "data": {"exchange": "us"},
            "instruments": [
                {"id": "AAPL", "currency": "AAPL", "settlement_currency": "USD", "type": "spot"}
            ],
        }
    )
    engine = _build(workspace, document)
    await engine.run_async()
    assert engine.data_provider.pair_market_map["SPY"] == ("stock", "us")
    artifact = build_engine_artifact(
        engine,
        spec=load_backtest_spec(json.dumps(document)),
        run_id="signal-pair",
        created_at=datetime(2026, 1, 3, tzinfo=UTC),
    )
    assert "aux:stock:us:SPY:1h" in artifact.manifest.series_fingerprints
    (stock_dir / "SPY.parquet").unlink()
    with pytest.raises(MissingSeriesError, match="auxiliary candle series.*SPY"):
        await _build(workspace, document).run_async()

    oi_path = workspace / "data" / "us" / "futures" / "SPY-1h-oi.feather"
    oi_path.parent.mkdir(parents=True)
    pd.DataFrame(
        {
            "date": pd.date_range("2026-01-02T14:30:00Z", periods=3, freq="1h"),
            "open_interest": [1.0] * 3,
        }
    ).to_feather(oi_path)
    strategies.write_text(
        _STRATEGY
        + """
class SignalPairStrategy(ExampleStrategy):
    signal_pair = "SPY"

    async def calculate_indicators(self, pair, dataframe):
        self.dp.load_oi_data(self.signal_pair, self.timeframe)
        self.dp.load_ohlcv_data(self.signal_pair, self.timeframe)
        return dataframe.copy()
""",
        encoding="utf-8",
    )
    with pytest.raises(MissingSeriesError, match="auxiliary candle series.*SPY"):
        await _build(workspace, document).run_async()


async def test_stock_daily_close_signal_fills_at_next_nyse_open(workspace: Path) -> None:
    strategies = workspace / "workspace" / "strategies" / "example.py"
    strategies.write_text(
        _STRATEGY
        + """
class DailySignalStrategy(ExampleStrategy):
    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [0, 1, 0, 0]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [0, 0, 1, 0]
        return rows
""",
        encoding="utf-8",
    )
    stock_dir = workspace / "data" / "stocks" / "us" / "1d"
    stock_dir.mkdir(parents=True)
    pd.DataFrame(
        {
            "date": pd.to_datetime(
                [
                    "2026-01-02T00:00:00Z",
                    "2026-01-05T00:00:00Z",
                    "2026-01-06T00:00:00Z",
                    "2026-01-07T00:00:00Z",
                ]
            ),
            "open": [100.0, 100.0, 110.0, 111.0],
            "high": [101.0, 101.0, 111.0, 112.0],
            "low": [99.0, 99.0, 109.0, 110.0],
            "close": [100.0, 100.0, 110.0, 111.0],
            "adjusted_close": [100.0, 100.0, 110.0, 111.0],
            "volume": [1.0] * 4,
        }
    ).to_parquet(stock_dir / "AAPL.parquet")
    document = _spec_document()
    document["account"]["settlement_currency"] = "USD"
    document["strategies"][0].update(
        {
            "class_name": "DailySignalStrategy",
            "data": {"exchange": "us"},
            "timeframe": "1d",
            "calendar": "nyse_rth",
            "instruments": [
                {"id": "AAPL", "currency": "AAPL", "settlement_currency": "USD", "type": "spot"}
            ],
        }
    )
    engine = _build(workspace, document)
    await engine.run_async()
    trade = engine.repository.trades[0]
    assert trade.entry_date == datetime(2026, 1, 6, 14, 30, tzinfo=UTC)
    assert trade.exit_date == datetime(2026, 1, 7, 14, 30, tzinfo=UTC)
    assert trade.entry_price == pytest.approx(110.033)


async def test_daily_stock_close_updates_weekend_mark_without_creating_a_fill(
    workspace: Path,
) -> None:
    stock_dir = workspace / "data" / "stocks" / "us" / "1d"
    stock_dir.mkdir(parents=True)
    pd.DataFrame(
        {
            "date": pd.to_datetime(["2026-01-02T00:00:00Z", "2026-01-05T00:00:00Z"]),
            "open": [100.0, 110.0],
            "high": [106.0, 111.0],
            "low": [99.0, 109.0],
            "close": [105.0, 110.0],
            "adjusted_close": [105.0, 110.0],
            "volume": [1.0, 1.0],
        }
    ).to_parquet(stock_dir / "AAPL.parquet")
    document = _spec_document()
    document["account"]["settlement_currency"] = "USD"
    document["strategies"][0].update(
        {
            "data": {"exchange": "us"},
            "timeframe": "1d",
            "calendar": "nyse_rth",
            "instruments": [
                {"id": "AAPL", "currency": "AAPL", "settlement_currency": "USD", "type": "spot"}
            ],
        }
    )
    engine = _build(workspace, document)
    position = await engine.executor.open_position(
        "AAPL",
        PositionSide.LONG,
        100.0,
        datetime(2026, 1, 2, 14, 30, tzinfo=UTC),
        100.0,
        strategy_id="example",
    )
    assert position is not None
    _trades, curve = await engine.run_async()
    friday_close = datetime(2026, 1, 2, 21, tzinfo=UTC)
    assert friday_close in curve.index
    assert (
        curve.loc[friday_close, "equity"]
        > curve.loc[datetime(2026, 1, 2, 14, 30, tzinfo=UTC), "equity"]
    )
    assert all(order.timestamp != friday_close for order in position.orders)


@pytest.mark.parametrize(
    ("protection", "level", "low", "high", "exit_tag"),
    [
        ("stop_loss", 95.0, 90.0, 101.0, "stop_loss"),
        ("take_profit", 105.0, 99.0, 110.0, "take_profit"),
    ],
)
async def test_daily_protection_uses_next_market_open_after_range_is_available(
    workspace: Path,
    protection: str,
    level: float,
    low: float,
    high: float,
    exit_tag: str,
) -> None:
    stock_dir = workspace / "data" / "stocks" / "us" / "1d"
    stock_dir.mkdir(parents=True)
    pd.DataFrame(
        {
            "date": pd.to_datetime(["2026-01-02T00:00:00Z", "2026-01-05T00:00:00Z"]),
            "open": [100.0, 101.0],
            "high": [high, 102.0],
            "low": [low, 100.0],
            "close": [100.0, 101.0],
            "adjusted_close": [100.0, 101.0],
            "volume": [1.0, 1.0],
        }
    ).to_parquet(stock_dir / "AAPL.parquet")
    document = _spec_document()
    document["account"]["settlement_currency"] = "USD"
    document["strategies"][0].update(
        {
            "data": {"exchange": "us"},
            "timeframe": "1d",
            "calendar": "nyse_rth",
            "instruments": [
                {"id": "AAPL", "currency": "AAPL", "settlement_currency": "USD", "type": "spot"}
            ],
        }
    )
    engine = _build(workspace, document)
    position = await engine.executor.open_position(
        "AAPL",
        PositionSide.LONG,
        100.0,
        datetime(2026, 1, 2, 14, 30, tzinfo=UTC),
        100.0,
        strategy_id="example",
        **{protection: level},
    )
    assert position is not None
    await engine.run_async()
    trade = engine.repository.trades[0]
    assert trade.exit_date == datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
    assert trade.get_custom_data("exit_tag") == exit_tag
    assert trade.get_custom_data("protection_observed_at") == "2026-01-02T21:00:00+00:00"


@pytest.mark.parametrize(
    ("protection", "level", "exit_tag"),
    [("stop_loss", 95.0, "stop_loss"), ("take_profit", 105.0, "take_profit")],
)
@pytest.mark.parametrize("placement", ["venue", "local"])
async def test_submitted_stock_protection_acts_outside_the_strategy_only_at_the_venue(
    workspace: Path,
    protection: str,
    level: float,
    exit_tag: str,
    placement: str,
) -> None:
    # A protection resting at the venue fills on the market's candles whether
    # or not the strategy's session is open. One the strategy watches itself
    # does not act while that session is closed.
    stock_dir = workspace / "data" / "stocks" / "us" / "1h"
    stock_dir.mkdir(parents=True)
    pd.DataFrame(
        {
            "date": pd.date_range("2026-01-02T14:30:00Z", periods=3, freq="1h"),
            "open": [100.0] * 3,
            "high": [101.0, 110.0, 101.0],
            "low": [99.0, 90.0, 99.0],
            "close": [100.0] * 3,
            "volume": [1.0] * 3,
        }
    ).to_parquet(stock_dir / "AAPL.parquet")
    document = _spec_document()
    document["account"]["settlement_currency"] = "USD"
    document["strategies"][0].update(
        {
            "data": {"exchange": "us"},
            "calendar": "off_us_rth",
            "instruments": [
                {"id": "AAPL", "currency": "AAPL", "settlement_currency": "USD", "type": "spot"}
            ],
            "live": {protection: placement},
        }
    )
    engine = _build(workspace, document)
    position = await engine.executor.open_position(
        "AAPL",
        PositionSide.LONG,
        100.0,
        datetime(2026, 1, 2, 14, 30, tzinfo=UTC),
        100.0,
        strategy_id="example",
        **{protection: level},
    )
    assert position is not None
    await engine.run_async()
    trade = engine.repository.trades[0]
    if placement == "venue":
        assert trade.get_custom_data("exit_tag") == exit_tag
        assert trade.exit_date == datetime(2026, 1, 2, 15, 30, tzinfo=UTC)
    else:
        assert trade.get_custom_data("exit_tag") != exit_tag


async def test_crypto_continues_after_stock_source_ends_before_weekend(workspace: Path) -> None:
    strategies = workspace / "workspace" / "strategies" / "example.py"
    strategies.write_text(
        _STRATEGY
        + """
class WeekendCryptoStrategy(ExampleStrategy):
    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [1, 0, 0, 0]
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = [0, 0, 1, 0]
        return rows
""",
        encoding="utf-8",
    )
    stock_dir = workspace / "data" / "stocks" / "us" / "1h"
    stock_dir.mkdir(parents=True)
    pd.DataFrame(
        {
            "date": pd.to_datetime(["2026-01-02T14:30:00Z", "2026-01-02T15:30:00Z"]),
            "open": [100.0, 100.0],
            "high": [101.0, 101.0],
            "low": [99.0, 99.0],
            "close": [100.0, 100.0],
            "volume": [1.0, 1.0],
        }
    ).to_parquet(stock_dir / "AAPL.parquet")
    pd.DataFrame(
        {
            "date": pd.date_range("2026-01-03T00:00:00Z", periods=4, freq="1h"),
            "open": [10.0, 10.0, 11.0, 12.0],
            "high": [11.0, 11.0, 12.0, 13.0],
            "low": [9.0, 9.0, 10.0, 11.0],
            "close": [10.0, 10.0, 11.0, 12.0],
            "volume": [1.0] * 4,
        }
    ).to_feather(workspace / "data" / "example-venue" / "EXAMPLE_USD-1h.feather")
    document = _spec_document()
    document["account"]["settlement_currency"] = "USD"
    document["strategies"][0].update(
        {
            "data": {"exchange": "us"},
            "calendar": "nyse_rth",
            "instruments": [
                {"id": "AAPL", "currency": "AAPL", "settlement_currency": "USD", "type": "spot"}
            ],
        }
    )
    document["strategies"].append(
        {
            "id": "crypto",
            "class_name": "WeekendCryptoStrategy",
            "timeframe": "1h",
            "calendar": "always_open",
            "instruments": [
                {
                    "id": "EXAMPLE/USD",
                    "currency": "EXAMPLE",
                    "settlement_currency": "USD",
                    "type": "spot",
                }
            ],
        }
    )
    engine = _build(workspace, document)
    assert engine.end_date == datetime(2026, 1, 3, 3, tzinfo=UTC)
    stock = await engine.executor.open_position(
        "AAPL",
        PositionSide.LONG,
        100.0,
        datetime(2026, 1, 2, 14, 30, tzinfo=UTC),
        100.0,
        strategy_id="example",
    )
    assert stock is not None
    await engine.run_async()
    crypto = next(trade for trade in engine.repository.trades if trade.pair == "EXAMPLE/USD")
    stock = next(trade for trade in engine.repository.trades if trade.pair == "AAPL")
    assert crypto.entry_date.date().isoformat() == "2026-01-03"
    assert stock.is_open
    assert all(order.timestamp.date().isoformat() == "2026-01-02" for order in stock.orders)


@pytest.mark.parametrize("override", [{"exchange": ""}, {"market_type": "stock"}, "us", None])
def test_invalid_strategy_data_override_is_refused(workspace: Path, override: object) -> None:
    document = _spec_document()
    document["strategies"][0]["data"] = override

    with pytest.raises((EngineAssemblyError, SpecValidationError), match="data"):
        _build(workspace, document)


def test_strategy_exchange_is_canonicalized_like_run_exchange(workspace: Path) -> None:
    document = _spec_document()
    document["strategies"][0]["data"] = {"exchange": " bybit "}

    spec = load_backtest_spec(json.dumps(document))

    assert spec.snapshot()["strategies"][0]["data"] == {"exchange": "bybit"}


def test_one_instrument_cannot_silently_select_two_sources(workspace: Path) -> None:
    document = _spec_document()
    second = dict(document["strategies"][0])
    second["id"] = "other-source"
    second["data"] = {"exchange": "bybit"}
    document["strategies"].append(second)

    with pytest.raises(EngineAssemblyError, match="conflicting data sources"):
        _build(workspace, document)


def test_first_strategys_calendar_does_not_trim_shared_instrument_for_others(
    workspace: Path,
) -> None:
    # Friday afternoon into the evening: cme_globex closes for the weekend at
    # 17:00 New York, 22:00 UTC, three hours in.
    pd.DataFrame(
        {
            "date": pd.date_range("2026-01-02T19:00", periods=6, freq="1h", tz="UTC"),
            "open": [100.0] * 6,
            "high": [101.0] * 6,
            "low": [99.0] * 6,
            "close": [100.0] * 6,
            "volume": [10.0] * 6,
        }
    ).to_feather(workspace / "data" / "example-venue" / "EXAMPLE_USDT-1h.feather")
    document = _spec_document()
    document["strategies"][0]["calendar"] = "cme_globex"
    second = dict(document["strategies"][0])
    second["id"] = "always-open"
    second["calendar"] = "always_open"
    document["strategies"].append(second)

    engine = _build(workspace, document)

    assert len(engine.strategy_map[(_PAIR, "always-open")].dp.load_ohlcv_data(_PAIR, "1h")) == 6
    assert len(engine.strategy_map[(_PAIR, "example")].dp.load_ohlcv_data(_PAIR, "1h")) == 3


def test_missing_override_candle_is_refused_before_simulation(workspace: Path) -> None:
    document = _spec_document()
    second = dict(document["strategies"][0])
    second["id"] = "other-source"
    second["instruments"] = [
        {
            "id": "SECOND/USDT",
            "currency": "SECOND",
            "settlement_currency": "USDT",
            "type": "spot",
        }
    ]
    second["data"] = {"exchange": "bybit"}
    document["strategies"].append(second)

    with pytest.raises(EngineAssemblyError, match="bybit/SECOND_USDT-1h.feather"):
        _build(workspace, document)


def test_live_universe_does_not_replace_the_backtest_instrument_snapshot(
    workspace: Path,
) -> None:
    document = _spec_document()
    strategy = document["strategies"][0]
    strategy["live"] = {
        "instrument_universe": {
            "source": "exchange",
            "quote": "USDT",
            "contract": "perpetual",
            "status": "trading",
            "refresh_interval_seconds": 300,
        }
    }

    spec = load_backtest_spec(json.dumps(document))
    engine = build_engine(spec, config_root=workspace)

    assert list(engine.strategy_map) == [(_PAIR, "example")]
    assert "live" not in spec.snapshot()["strategies"][0]


def test_duplicate_strategy_ids_fail_before_strategy_or_candle_io(tmp_path: Path) -> None:
    document = _spec_document()
    document["strategies"] = [document["strategies"][0], dict(document["strategies"][0])]

    with pytest.raises(SpecValidationError, match="duplicate strategy id: example"):
        _build(tmp_path, document)


def test_disabled_cost_components_are_configured_as_no_cost(workspace: Path) -> None:
    # An enabled component states a rate; a disabled one states none, and the
    # engine takes a number either way.
    document = _spec_document()
    document["cost_model"]["commission"] = {"enabled": False, "model": "none", "rate": 0}
    engine = _build(workspace, document)

    assert engine.executor.commission_rate == 0.0
    assert engine.executor.slippage_rate == 0.0003


def test_engine_carries_strategy_cost_overrides_into_fill_execution(workspace: Path) -> None:
    document = _spec_document()
    expensive = dict(document["strategies"][0])
    expensive["id"] = "expensive"
    expensive["cost_model"] = {
        "commission": {"enabled": True, "model": "proportional", "rate": 0.02},
        "slippage": {"enabled": True, "model": "proportional", "rate": 0.03},
        "funding": {"enabled": True},
    }
    document["strategies"].append(expensive)

    engine = _build(workspace, document)

    assert engine.executor.cost_model_for("example").commission.rate == 0.0007
    assert engine.executor.cost_model_for("expensive").commission.rate == 0.02
    assert engine.executor.cost_model_for("expensive").slippage.rate == 0.03
    assert engine.funding_enabled_for("expensive") is True
    assert engine.funding_enabled_for("example") is False


def test_an_unstated_window_is_read_from_the_candles(workspace: Path) -> None:
    engine = _build(workspace, _spec_document())

    assert engine.start_date == pd.Timestamp("2026-01-01", tz="UTC").to_pydatetime()


def _hourly(hours: int) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": pd.date_range("2026-01-01", periods=hours, freq="1h", tz="UTC"),
            "open": [100.0] * hours,
            "high": [101.0] * hours,
            "low": [99.0] * hours,
            "close": [100.0] * hours,
            "volume": [10.0] * hours,
        }
    )


def test_session_window_includes_the_market_candle_after_the_last_close(workspace: Path) -> None:
    candles = workspace / "data" / "example-venue"
    # The last daily timestamp is midnight. The final session closes at 21:00 UTC.
    daily = _hourly(2)
    daily["date"] = pd.date_range("2026-01-01", periods=2, freq="1D", tz="UTC")
    daily.to_feather(candles / "EXAMPLE_USDT-1d.feather")
    market = _hourly(14)
    market["date"] = pd.date_range("2026-01-02T14:30Z", periods=14, freq="30min")
    market.to_feather(candles / "EXAMPLE_USDT-30m.feather")
    document = _spec_document()
    document["strategies"][0].update(
        timeframe="1d", calendar="nyse_rth", session_bars_from="30m", after_close_fill="immediate"
    )

    engine = _build(workspace, document)

    assert engine.start_date == pd.Timestamp("2026-01-02T14:30Z")
    assert engine.data_provider.end_date == pd.Timestamp("2026-01-02T21:00Z")


def test_a_delisted_pair_neither_shortens_the_run_nor_stays_open(workspace: Path) -> None:
    # A universe that lists a delisted instrument has one pair whose candles
    # stop long before the rest. The run goes on to the newest candle and
    # closes that pair out at its last price, rather than ending where it
    # stopped.
    candles = workspace / "data" / "example-venue"
    _hourly(72).to_feather(candles / "EXAMPLE_USDT-1h.feather")
    _hourly(6).to_feather(candles / "DELISTED_USDT-1h.feather")
    document = _spec_document()
    document["account"]["margin"] = {"policy": "cross"}
    document["strategies"][0]["class_name"] = "EnteringStrategy"
    document["strategies"][0]["instruments"].append(
        {
            "id": "DELISTED/USDT",
            "currency": "DELISTED",
            "settlement_currency": "USDT",
            "type": "spot",
            "multiplier": 1,
        }
    )

    engine = _run(workspace, document)

    assert engine.data_provider.end_date == pd.Timestamp("2026-01-03T23:00", tz="UTC")
    exits = {
        trade.pair: (trade.get_custom_data("exit_tag"), trade.exit_date)
        for trade in engine.repository.trades
    }
    # DELISTED's last candle is 05:00; the step after it closes the position.
    assert exits == {
        "DELISTED/USDT": ("pair_inactive", pd.Timestamp("2026-01-01T06:00", tz="UTC")),
        "EXAMPLE/USDT": ("end_of_data", pd.Timestamp("2026-01-03T23:00", tz="UTC")),
    }


def _four_hourly(start: str, bars: int) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": pd.date_range(start, periods=bars, freq="4h", tz="UTC"),
            "open": [100.0] * bars,
            "high": [101.0] * bars,
            "low": [99.0] * bars,
            "close": [100.0] * bars,
            "volume": [10.0] * bars,
        }
    )


def _second_group(document: dict, pair: str, class_name: str) -> dict:
    """Add a 4h strategy on ``pair`` at the document's one venue."""

    document["strategies"].append(
        {
            "id": "coarse",
            "class_name": class_name,
            "instruments": [
                {
                    "id": f"{pair}/USDT",
                    "currency": pair,
                    "settlement_currency": "USDT",
                    "type": "spot",
                    "multiplier": 1,
                }
            ],
            "timeframe": "4h",
            "calendar": "always_open",
        }
    )
    return document


def test_a_late_listing_in_another_timeframe_does_not_cut_the_run(workspace: Path) -> None:
    # One venue: EXAMPLE on 1h from the first day, LATE on 4h listed a day
    # later. The 1h strategy keeps its first day, and LATE trades only from its
    # own first candle.
    candles = workspace / "data" / "example-venue"
    _hourly(72).to_feather(candles / "EXAMPLE_USDT-1h.feather")
    _four_hourly("2026-01-02", 12).to_feather(candles / "LATE_USDT-4h.feather")
    document = _spec_document()
    document["account"]["margin"] = {"policy": "cross"}
    document["strategies"][0]["class_name"] = "EnteringStrategy"
    _second_group(document, "LATE", "EnteringStrategy")

    engine = _run(workspace, document)

    assert engine.start_date == pd.Timestamp("2026-01-01", tz="UTC").to_pydatetime()
    assert engine.data_provider.end_date == pd.Timestamp("2026-01-03T23:00", tz="UTC")
    entries = {trade.pair: trade.entry_date for trade in engine.repository.trades}
    assert entries == {
        "EXAMPLE/USDT": pd.Timestamp("2026-01-01T02:00", tz="UTC"),
        # LATE's first candle is 2026-01-02 00:00; it signals on its second.
        "LATE/USDT": pd.Timestamp("2026-01-02T08:00", tz="UTC"),
    }


def test_a_timeframe_whose_candles_end_early_is_closed_there_not_reentered(
    workspace: Path,
) -> None:
    # The end is the union too. EARLY's 4h candles stop at 20:00 on the first
    # day while EXAMPLE's 1h run on for two more; EARLY is closed at the next
    # step, as a delisted pair within one group is, and never entered again.
    candles = workspace / "data" / "example-venue"
    _hourly(72).to_feather(candles / "EXAMPLE_USDT-1h.feather")
    _four_hourly("2026-01-01", 6).to_feather(candles / "EARLY_USDT-4h.feather")
    document = _spec_document()
    document["account"]["margin"] = {"policy": "cross"}
    document["strategies"][0]["class_name"] = "EnteringStrategy"
    _second_group(document, "EARLY", "AlwaysEnteringStrategy")

    engine = _run(workspace, document)

    assert engine.data_provider.end_date == pd.Timestamp("2026-01-03T23:00", tz="UTC")
    early = [trade for trade in engine.repository.trades if trade.pair == "EARLY/USDT"]
    assert [(trade.get_custom_data("exit_tag"), trade.exit_date) for trade in early] == [
        ("pair_inactive", pd.Timestamp("2026-01-01T21:00", tz="UTC"))
    ]
    assert all(trade.entry_date <= pd.Timestamp("2026-01-01T20:00", tz="UTC") for trade in early)


def _settled(traded_hours: int, hours: int) -> pd.DataFrame:
    """Candles that stop trading after ``traded_hours`` and are then quoted flat.

    Binance keeps answering a settled contract's klines with its last price and
    no volume, for as long as anyone asks: AGIX, settled in June 2024, still
    has a daily candle for every day since.
    """

    frame = _hourly(hours)
    frame.loc[traded_hours:, ["open", "high", "low", "close"]] = 100.5
    frame.loc[traded_hours:, "volume"] = 0.0
    return frame


def test_a_settled_pair_quoted_flat_is_delisted_where_trading_stopped(workspace: Path) -> None:
    # The same run as a pair whose candles stop, and it must end the same way.
    # Read as quoted, the flat tail keeps the contract trading at a frozen
    # price: the position stays open to the end and a strategy may still enter.
    candles = workspace / "data" / "example-venue"
    _hourly(72).to_feather(candles / "EXAMPLE_USDT-1h.feather")
    _settled(6, 72).to_feather(candles / "SETTLED_USDT-1h.feather")
    document = _spec_document()
    document["account"]["margin"] = {"policy": "cross"}
    document["strategies"][0]["class_name"] = "EnteringStrategy"
    document["strategies"][0]["instruments"].append(
        {
            "id": "SETTLED/USDT",
            "currency": "SETTLED",
            "settlement_currency": "USDT",
            "type": "spot",
            "multiplier": 1,
        }
    )

    engine = _run(workspace, document)

    assert engine.data_provider.end_date == pd.Timestamp("2026-01-03T23:00", tz="UTC")
    exits = {
        trade.pair: (trade.get_custom_data("exit_tag"), trade.exit_date)
        for trade in engine.repository.trades
    }
    assert exits == {
        "SETTLED/USDT": ("pair_inactive", pd.Timestamp("2026-01-01T06:00", tz="UTC")),
        "EXAMPLE/USDT": ("end_of_data", pd.Timestamp("2026-01-03T23:00", tz="UTC")),
    }


def test_a_stated_window_governs(workspace: Path) -> None:
    # Stated separately from the derived case: a start read off the files would
    # equal the file's own first candle, so only a stated start that differs
    # from it can show which one was used.
    document = _spec_document()
    document["data"]["start"] = "2026-01-01T02:00:00Z"
    document["data"]["end"] = "2026-01-01T04:00:00Z"

    engine = _build(workspace, document)

    derived = pd.Timestamp("2026-01-01", tz="UTC").to_pydatetime()
    assert engine.start_date == pd.Timestamp("2026-01-01T02:00", tz="UTC").to_pydatetime()
    assert engine.start_date != derived
    assert engine.data_provider.end_date == pd.Timestamp("2026-01-01T04:00", tz="UTC")


def test_a_stated_start_governs_even_without_a_stated_end(workspace: Path) -> None:
    # The two are decided independently, so a document may pin one end and let
    # the files answer for the other.
    document = _spec_document()
    document["data"]["start"] = "2026-01-01T03:00:00Z"

    engine = _build(workspace, document)

    assert engine.start_date == pd.Timestamp("2026-01-01T03:00", tz="UTC").to_pydatetime()
    assert engine.data_provider.end_date == pd.Timestamp("2026-01-01T05:00", tz="UTC")


def test_a_stated_end_governs_even_without_a_stated_start(workspace: Path) -> None:
    document = _spec_document()
    document["data"]["end"] = "2026-01-01T03:00:00Z"

    engine = _build(workspace, document)

    assert engine.start_date == pd.Timestamp("2026-01-01", tz="UTC").to_pydatetime()
    assert engine.data_provider.end_date == pd.Timestamp("2026-01-01T03:00", tz="UTC")


@pytest.mark.parametrize("stated", ["start", "end"])
def test_a_half_stated_window_with_no_candle_file_says_so(workspace: Path, stated: str) -> None:
    # Reading only the open bound must still notice there is nothing to read.
    document = _spec_document()
    document["data"][stated] = "2026-01-01T03:00:00Z"
    (workspace / "elsewhere" / "example-venue").mkdir(parents=True)

    with pytest.raises(EngineAssemblyError, match="window"):
        build_engine(
            load_backtest_spec(json.dumps(document)),
            config_root=workspace,
            data_dir=workspace / "elsewhere",
        )


def test_the_history_a_strategy_reads_sets_the_warmup_a_late_start_loads(
    workspace: Path,
) -> None:
    def runs(history):
        document = _spec_document()
        document["strategies"][0]["required_history_bars"] = history
        return _build(workspace, document).strategy_runs[0].required_history_bars

    assert runs(1500) == {"1h": 1500}
    with pytest.raises(SpecValidationError, match="undeclared timeframe"):
        runs({"1h": 1500, "4h": 300})
    with pytest.raises(SpecValidationError, match="requires timeframe"):
        runs({})


def test_a_window_that_does_not_advance_is_refused(workspace: Path) -> None:
    document = _spec_document()
    document["data"]["start"] = "2026-01-01T04:00:00Z"
    document["data"]["end"] = "2026-01-01T04:00:00Z"

    with pytest.raises(EngineAssemblyError, match="before"):
        _build(workspace, document)


def test_a_whole_number_keyed_mapping_survives_the_document(workspace: Path) -> None:
    # A document can only spell keys as text, and the strategy is the only thing
    # that knows they mean whole numbers. Handing the engine the frozen
    # specification value skips that narrowing silently: the strategy would look
    # up integers, find nothing, and run with its weighting doing nothing.
    document = _spec_document()
    document["strategies"][0]["strategy_params"] = {
        "weekday_weights": {"0": 0.7, "4": 1.3},
        "per_instrument": {"EXAMPLE/USDT": 2.0},
    }

    engine = _build(workspace, document)

    strategy = engine.strategy_map[(_PAIR, "example")]
    assert strategy.weekday_weights == {0: 0.7, 4: 1.3}
    # A mapping keyed by something that is not a whole number is left alone.
    assert strategy.per_instrument == {"EXAMPLE/USDT": 2.0}


def test_injected_parameters_are_not_the_specification_s_own_objects(workspace: Path) -> None:
    # The document stays immutable, so what reaches the strategy has to be a
    # detached value rather than the specification's frozen one.
    document = _spec_document()
    document["strategies"][0]["strategy_params"] = {"per_instrument": {"EXAMPLE/USDT": 2.0}}

    engine = _build(workspace, document)

    strategy = engine.strategy_map[(_PAIR, "example")]
    strategy.per_instrument["EXAMPLE/USDT"] = 99.0
    assert strategy.per_instrument["EXAMPLE/USDT"] == 99.0


@pytest.mark.parametrize(
    ("profile", "field"),
    [("data", "format"), ("data", "layout"), ("workspace", "loader")],
)
def test_a_profile_field_this_runtime_does_not_read_is_refused(
    workspace: Path, profile: str, field: str
) -> None:
    document = _spec_document()
    document[profile][field] = "anything"

    with pytest.raises((EngineAssemblyError, SpecValidationError), match=field):
        _build(workspace, document)


@pytest.mark.parametrize("field", ["direction", "stake_amount", "stop_loss_rate", "grid_levels"])
def test_a_strategy_field_this_runtime_does_not_read_is_refused(
    workspace: Path, field: str
) -> None:
    # These name a declarative surface this runtime has no stage for. Passing them
    # through would run a strategy nobody configured: a declared stop loss the
    # loop never applies is worse than a rejected document.
    document = _spec_document()
    document["strategies"][0][field] = 1

    with pytest.raises((EngineAssemblyError, SpecValidationError), match=field):
        _build(workspace, document)


def test_a_strategy_missing_a_field_the_engine_needs_is_refused(workspace: Path) -> None:
    document = _spec_document()
    del document["strategies"][0]["timeframe"]

    with pytest.raises((EngineAssemblyError, SpecValidationError), match="timeframe"):
        _build(workspace, document)


async def test_a_cash_account_document_runs_and_publishes(workspace: Path) -> None:
    (workspace / "workspace" / "strategies" / "example.py").write_text(
        _STRATEGY
        + """
class HoldStrategy(ExampleStrategy):
    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = [int(i == 1) for i in range(len(rows))]
        return rows
""",
        encoding="utf-8",
    )
    document = _spec_document()
    document["account"]["margin"] = {"policy": "cash"}
    # The document's own rule for a cash account: nothing to maintain.
    document["liquidation_policy"] = {"maintenance_margin_rate": 0}
    document["strategies"][0]["class_name"] = "HoldStrategy"

    engine = _build(workspace, document)
    assert engine.margin_mode is MarginPolicy.CASH
    await engine.run_async()
    publication = publish_engine_run(
        engine,
        spec=load_backtest_spec(json.dumps(document)),
        output_root=workspace / "results",
        run_id="cash-run",
        created_at=datetime(2026, 1, 3, tzinfo=UTC),
    )

    assert len(publication.artifact.trades.records) == 1
    assert publication.report["status"] == "completed"
    model = ArtifactReader().read(publication.artifact_path)
    summary = REPORT_DEFINITIONS.build("generic-summary", model)
    assert summary.metrics["liquidation_count"].value == 0


def test_a_run_with_no_candle_file_says_so(workspace: Path) -> None:
    document = _spec_document()
    (workspace / "elsewhere" / "example-venue").mkdir(parents=True)

    with pytest.raises(EngineAssemblyError, match="window"):
        build_engine(
            load_backtest_spec(json.dumps(document)),
            config_root=workspace,
            data_dir=workspace / "elsewhere",
        )


def test_a_declared_location_resolves_beside_its_config(tmp_path: Path, workspace: Path) -> None:
    # Relative locations follow the config, not the working directory: the same
    # document in a directory without those inputs cannot find them.
    empty = tmp_path / "elsewhere-entirely"
    empty.mkdir()

    with pytest.raises(EngineAssemblyError):
        _build(empty, _spec_document())

    assert list(_build(workspace, _spec_document()).strategy_map) == [(_PAIR, "example")]


def test_an_overridden_location_wins_over_the_document(tmp_path: Path, workspace: Path) -> None:
    document = _spec_document()
    document["workspace"]["path"] = "nowhere"
    path = tmp_path / "config.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    engine = build_engine(
        load_backtest_spec(path.read_text(encoding="utf-8")),
        config_root=tmp_path,
        data_dir=workspace / "data",
        workspace_path=workspace / "workspace",
    )

    assert list(engine.strategy_map) == [(_PAIR, "example")]


def _run(root: Path, document: dict):
    engine = _build(root, document)
    engine.run()
    return engine


def test_a_long_only_strategy_is_not_refused_by_a_short_ban(workspace: Path) -> None:
    # `can_short` is strategy capability, not proof that this run will request a
    # short. Refusing on the configured value would block an ordinary long-only
    # run before any fill exists to judge.
    document = _spec_document()
    document["account"]["margin"]["short_enabled"] = False
    document["strategies"][0]["strategy_params"] = {"can_short": True}

    assert list(_build(workspace, document).strategy_map) == [(_PAIR, "example")]


def test_a_strategy_that_shorts_in_an_account_that_permits_it_runs(workspace: Path) -> None:
    document = _shorting(_spec_document())
    document["account"]["margin"]["short_enabled"] = True

    engine = _run(workspace, document)

    assert [trade.side.value for trade in engine.repository.trades] == [-1]


def test_an_unrestricted_margin_account_allows_a_short_fill(workspace: Path) -> None:
    document = _shorting(_spec_document())
    document["account"]["margin"] = {"policy": "cross"}

    engine = _run(workspace, document)

    assert [trade.side.value for trade in engine.repository.trades] == [-1]


def test_a_short_fill_is_refused_when_the_account_forbids_naked_shorts(
    workspace: Path,
) -> None:
    document = _shorting(_spec_document())
    document["account"]["margin"]["short_enabled"] = False
    engine = _build(workspace, document)

    with pytest.raises(SpecValidationError, match="short_enabled"):
        engine.run()

    assert engine.repository.trades == []
    assert engine.executor.recorded_cost_events() == ()


def test_a_strategy_above_the_permitted_leverage_is_refused(workspace: Path) -> None:
    # The declared leverage is a ceiling, not a setting: the strategy states
    # what it applies and the account states how far it may go.
    document = _spec_document()
    document["account"]["margin"]["max_leverage"] = 1
    document["strategies"][0]["strategy_params"] = {"custom_leverage": 5}

    with pytest.raises(EngineAssemblyError, match="leverage 5"):
        _build(workspace, document)


def test_a_runtime_leverage_change_cannot_exceed_the_account_limit(workspace: Path) -> None:
    document = _spec_document()
    document["account"]["margin"]["max_leverage"] = 3
    document["strategies"][0]["class_name"] = "RuntimeLeverageStrategy"
    engine = _build(workspace, document)

    with pytest.raises(SpecValidationError, match="leverage.*account.*limit"):
        engine.run()

    assert engine.repository.trades == []
    assert engine.executor.recorded_cost_events() == ()


def test_an_unrestricted_margin_account_allows_runtime_leverage(workspace: Path) -> None:
    document = _spec_document()
    document["account"]["margin"] = {"policy": "cross"}
    document["strategies"][0]["class_name"] = "RuntimeLeverageStrategy"

    engine = _run(workspace, document)

    assert [trade.leverage for trade in engine.repository.trades] == [5]


def test_a_per_instrument_override_is_held_to_the_same_ceiling(workspace: Path) -> None:
    # A base within the ceiling says nothing about an override above it.
    document = _spec_document()
    document["account"]["margin"]["max_leverage"] = 3
    document["strategies"][0]["strategy_params"] = {"custom_leverage": 2}
    document["strategies"][0]["pair_params"] = {_PAIR: {"custom_leverage": 9}}

    with pytest.raises(EngineAssemblyError, match=f"on {_PAIR}"):
        _build(workspace, document)


def test_a_strategy_within_the_permitted_leverage_runs(workspace: Path) -> None:
    document = _shorting(_spec_document())
    document["account"]["margin"]["short_enabled"] = True
    document["account"]["margin"]["max_leverage"] = 5
    document["strategies"][0]["strategy_params"] = {"custom_leverage": 5}

    engine = _run(workspace, document)

    assert len(engine.repository.trades) == 1


@pytest.mark.parametrize(
    ("policy", "netted"), [("position_worst", False), ("underlying_netting", True)]
)
def test_the_mark_policy_decides_whether_an_underlying_nets(
    workspace: Path, policy: str, netted: bool
) -> None:
    document = _spec_document()
    document["mark_policy"] = {"policy": policy}

    engine = _build(workspace, document)

    assert engine.portfolio_margin is netted


def test_a_calendar_object_is_refused_at_the_config_boundary(workspace: Path) -> None:
    document = _spec_document()
    document["strategies"][0]["calendar"] = {
        "id": "always_open",
        "kind": "custom_weekly",
        "version": "99",
        "timezone": "Asia/Seoul",
    }

    with pytest.raises(SpecValidationError, match="calendar must be a non-empty string"):
        _build(workspace, document)


def test_an_unknown_calendar_is_refused(workspace: Path) -> None:
    document = _spec_document()
    document["strategies"][0]["calendar"] = "mars_open"

    with pytest.raises(SpecValidationError, match="unknown trading calendar"):
        _build(workspace, document)


def test_a_24_hour_daily_strategy_on_a_session_calendar_is_refused_before_its_candles(
    workspace: Path,
) -> None:
    # Its decisions open at 00:00 UTC, which regular hours never contain: run,
    # it would succeed with no trades. No 1d candles exist here, so the refusal
    # comes from the declaration rather than from anything read.
    document = _spec_document()
    document["strategies"][0].update({"timeframe": "1d", "calendar": "nyse_rth"})

    with pytest.raises(
        EngineAssemblyError, match="strategy 'example': its 1d candles open at 00:00 UTC"
    ):
        _build(workspace, document)


def test_an_hourly_strategy_across_the_session_open_is_refused(workspace: Path) -> None:
    # A 24-hour market's 14:00 UTC candle holds the half hour before the 09:30
    # open, and in summer it is the 13:00 one that does.
    document = _spec_document()
    document["strategies"][0]["calendar"] = "nyse_rth"

    with pytest.raises(
        EngineAssemblyError, match="strategy 'example': its 1h candles run across the nyse_rth"
    ):
        _build(workspace, document)


def test_a_run_wide_calendar_is_refused_so_one_field_has_one_home(workspace: Path) -> None:
    # The field moved onto the strategy. A document still stating it for the run
    # is told where it went rather than having one of the two quietly win.
    document = _spec_document()
    document["calendar"] = "always_open"

    with pytest.raises(SpecValidationError, match="stated by each strategy"):
        _build(workspace, document)


def test_two_strategies_may_work_one_instrument_on_their_own_calendars(
    workspace: Path,
) -> None:
    """한 종목을 두 전략이 서로 다른 세션으로 다룰 수 있다.

    calendar는 "이 전략이 언제 행동하는가"이지 "시장에 봉이 있는가"가 아니다.
    한 전략은 장중을, 다른 전략은 같은 날의 나머지를 다루는 것은 시장에 대한
    의견 충돌이 아니라 두 전략에 대한 진술이다. 공유 소스는 둘이 합의한 것만
    거르고 각 전략의 view가 자기 것으로 좁힌다 — 필터는 봉을 지울 수는 있어도
    되살릴 수는 없기 때문이다.
    """
    document = _spec_document()
    second = dict(document["strategies"][0])
    second["id"] = "second"
    second["calendar"] = "cme_globex"
    document["strategies"] = [document["strategies"][0], second]

    engine = _build(workspace, document)
    pair = document["strategies"][0]["instruments"][0]["id"]
    assert engine.strategy_session_map[(pair, "example")] == "always_open"
    assert engine.strategy_session_map[(pair, "second")] == "cme_globex"
    # 공유 소스는 가장 넓은 집합을 서빙하고, 좁히는 일은 각 전략이 한다.
    assert engine.data_provider.pair_session_map[pair] == "always_open"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("capital_weight", "half"),
        ("capital_weight", 0),
        ("class_name", 7),
        ("timeframe", ""),
        ("strategy_params", ["not", "a", "mapping"]),
    ],
)
def test_a_malformed_strategy_field_is_refused_rather_than_raised_through(
    workspace: Path, field: str, value: object
) -> None:
    # The document's own schema checks only that a payload is a mapping, so a
    # wrongly typed field would otherwise surface as whatever the engine raised
    # when it reached it -- a traceback rather than a refusal.
    document = _spec_document()
    document["strategies"][0][field] = value

    with pytest.raises((EngineAssemblyError, SpecValidationError), match=field):
        _build(workspace, document)


def test_a_workspace_source_this_runtime_cannot_read_is_refused(workspace: Path) -> None:
    document = _spec_document()
    document["workspace"]["source"] = "installed"

    with pytest.raises(EngineAssemblyError, match="external"):
        _build(workspace, document)


def test_an_unstated_window_takes_the_widest_bound_each_side(workspace: Path) -> None:
    # One venue in two timeframes is two groups, and the run walks their union
    # as it does for two venues: neither group's history is cut to the other's.
    frame = pd.DataFrame(
        {
            "date": pd.date_range("2026-01-01T01:00", periods=3, freq="4h", tz="UTC"),
            "open": [100.0] * 3,
            "high": [101.0] * 3,
            "low": [99.0] * 3,
            "close": [100.0] * 3,
            "volume": [10.0] * 3,
        }
    )
    frame.to_feather(workspace / "data" / "example-venue" / "EXAMPLE_USDT-4h.feather")
    document = _spec_document()
    document["strategies"].append(
        {
            "id": "coarse",
            "class_name": "ExampleStrategy",
            "instruments": [document["strategies"][0]["instruments"][0]],
            "timeframe": "4h",
        }
    )

    engine = _build(workspace, document)

    # 1h holds 00:00..05:00 and 4h holds 01:00..09:00.
    assert engine.start_date == pd.Timestamp("2026-01-01T00:00", tz="UTC").to_pydatetime()
    assert engine.data_provider.end_date == pd.Timestamp("2026-01-01T09:00", tz="UTC")


def test_an_unstated_window_ignores_pair_timeframes_no_strategy_reads(workspace: Path) -> None:
    # SECOND's 1h file starts before anything read and EXAMPLE's 4h file ends
    # first, so either one counted would move a bound.
    candles = workspace / "data" / "example-venue"
    hourly = pd.DataFrame(
        {
            "date": pd.date_range("2025-12-31T22:00", periods=2, freq="1h", tz="UTC"),
            "open": [100.0] * 2,
            "high": [101.0] * 2,
            "low": [99.0] * 2,
            "close": [100.0] * 2,
            "volume": [10.0] * 2,
        }
    )
    four_hourly = hourly.iloc[:1].copy()
    four_hourly["date"] = pd.date_range("2026-01-01T01:00", periods=1, freq="4h", tz="UTC")
    four_hourly.to_feather(candles / "EXAMPLE_USDT-4h.feather")
    hourly.to_feather(candles / "SECOND_USDT-1h.feather")
    second_four_hourly = pd.concat([four_hourly] * 3, ignore_index=True)
    second_four_hourly["date"] = pd.date_range("2026-01-01T01:00", periods=3, freq="4h", tz="UTC")
    second_four_hourly.to_feather(candles / "SECOND_USDT-4h.feather")

    document = _spec_document()
    document["strategies"].append(
        {
            "id": "coarse",
            "class_name": "ExampleStrategy",
            "instruments": [
                {
                    "id": "SECOND/USDT",
                    "currency": "SECOND",
                    "settlement_currency": "USDT",
                    "type": "spot",
                    "multiplier": 1,
                }
            ],
            "timeframe": "4h",
        }
    )

    engine = _build(workspace, document)

    # EXAMPLE 1h holds 00:00..05:00 and SECOND 4h holds 01:00..09:00.
    assert engine.start_date == pd.Timestamp("2026-01-01T00:00", tz="UTC").to_pydatetime()
    assert engine.data_provider.end_date == pd.Timestamp("2026-01-01T09:00", tz="UTC")


def test_a_schedule_window_is_held_to_the_permitted_leverage(workspace: Path) -> None:
    # A schedule replaces parameters part-way through a run, so a window that
    # lifts leverage past the ceiling would otherwise pass a check that only
    # ever read the opening parameters.
    document = _spec_document()
    document["account"]["margin"]["max_leverage"] = 3
    document["strategies"][0]["strategy_params"] = {"custom_leverage": 2}
    document["strategies"][0]["parameter_schedule"] = [
        {
            "start": "2026-01-01T00:00:00Z",
            "end": "2026-01-01T03:00:00Z",
            "params": {"custom_leverage": 2},
        },
        {
            "start": "2026-01-01T03:00:00Z",
            "end": "2026-01-01T06:00:00Z",
            "params": {"custom_leverage": 8},
        },
    ]

    with pytest.raises(EngineAssemblyError, match="leverage 8"):
        _build(workspace, document)


def test_a_declared_external_fx_series_must_exist_before_simulation(workspace: Path) -> None:
    document = _spec_document()
    document["account"]["fx_conversion"] = {
        "model": "external_series",
        "rates": [{"from_currency": "USD", "to_currency": "USDT", "series": "usd-usdt"}],
    }

    with pytest.raises(EngineAssemblyError, match="FX series is missing"):
        _build(workspace, document)


def test_a_mixin_beside_the_contract_is_still_attested(workspace: Path) -> None:
    # `IStrategy` is not last in the ancestry once a mixin is present, so a
    # boundary drawn by position would drop the mixin -- skipping a class
    # someone wrote rather than refusing it.
    from ohlryn.backtest.engine.artifact import _attested_ancestors
    from ohlryn.strategy import IStrategy

    class Base(IStrategy):
        pass

    class Mixin:
        pass

    class Composed(Base, Mixin):
        pass

    attested = _attested_ancestors(Composed)

    assert Mixin in attested
    assert IStrategy in attested
    assert not set(attested) & (set(IStrategy.__mro__) - {IStrategy})


def _with_params(document: dict, **payload) -> dict:
    document["strategies"][0].update(payload)
    return document


def test_a_declared_parameter_reaches_the_strategy(workspace: Path) -> None:
    document = _with_params(_spec_document(), strategy_params={"entry_on": 3})

    engine = _build(workspace, document)

    assert engine.strategy_map[(_PAIR, "example")].entry_on == 3


@pytest.mark.parametrize(
    ("params", "attribute", "expected"),
    [
        ({"entry_on": 3}, "entry_on", 3),
        ({"threshold": 0.25}, "threshold", 0.25),
        # A whole number satisfies a declaration made with a fractional one.
        ({"threshold": 1}, "threshold", 1),
        ({"enabled": False}, "enabled", False),
        ({"label": "other"}, "label", "other"),
        ({"per_instrument": {"AAA/USDT": 2}}, "per_instrument", {"AAA/USDT": 2}),
    ],
)
def test_every_declared_shape_is_configurable(
    workspace: Path, params: dict, attribute: str, expected: object
) -> None:
    # The refusals below are only correct if they let each declared shape
    # through, so each one is stated as a value that must arrive.
    document = _with_params(_spec_document(), strategy_params=params)

    engine = _build(workspace, document)

    assert getattr(engine.strategy_map[(_PAIR, "example")], attribute) == expected


def test_a_parameter_the_strategy_does_not_declare_is_refused(workspace: Path) -> None:
    # A typo, or a key left over from an older revision, would otherwise attach
    # an attribute nothing reads and let the run report the class default as if
    # it were the configured one.
    document = _with_params(_spec_document(), strategy_params={"entry_onn": 3})

    with pytest.raises(EngineAssemblyError, match="does not declare"):
        _build(workspace, document)


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"entry_on": 2.5}, "not an integer"),
        ({"entry_on": True}, "not an integer"),
        ({"enabled": 1}, "not a boolean"),
        ({"threshold": "0.25"}, "not a number"),
        ({"threshold": True}, "not a number"),
        ({"label": 3}, "not a string"),
        ({"weekday_weights": [1, 2]}, "not an object"),
    ],
)
def test_a_parameter_of_the_wrong_declared_type_is_refused(
    workspace: Path, params: dict, expected: str
) -> None:
    # The class default carries the type as well as the value. A value of the
    # wrong one reaches the strategy and then fails to match anything it is
    # compared against, which is a run that trades nothing and reports no error.
    document = _with_params(_spec_document(), strategy_params=params)

    with pytest.raises(EngineAssemblyError, match=expected):
        _build(workspace, document)


def test_a_parameter_cannot_replace_a_callable(workspace: Path) -> None:
    document = _with_params(_spec_document(), strategy_params={"calculate_indicators": 1})

    with pytest.raises(EngineAssemblyError, match="cannot replace the callable"):
        _build(workspace, document)


def test_a_private_attribute_cannot_be_set(workspace: Path) -> None:
    document = _with_params(_spec_document(), strategy_params={"_secret": 1})

    with pytest.raises(EngineAssemblyError, match="private attribute"):
        _build(workspace, document)


def test_an_override_for_an_instrument_the_strategy_does_not_trade_is_refused(
    workspace: Path,
) -> None:
    # Silently ignored, the override reads as applied and the instrument it
    # names runs on the base parameters instead.
    document = _with_params(_spec_document(), pair_params={"GHOST/USDT": {"entry_on": 2}})

    with pytest.raises(EngineAssemblyError, match="does not trade"):
        _build(workspace, document)


def test_an_override_is_held_to_the_same_declaration_rule(workspace: Path) -> None:
    document = _with_params(_spec_document(), pair_params={_PAIR: {"entry_onn": 2}})

    with pytest.raises(EngineAssemblyError, match="does not declare"):
        _build(workspace, document)


def test_a_schedule_window_is_held_to_the_same_declaration_rule(
    workspace: Path,
) -> None:
    # A window replaces parameters part-way through a run, so it is the third
    # way a value reaches a strategy and carries the same way of being wrong.
    document = _with_params(
        _spec_document(),
        parameter_schedule=[
            {
                "start": "2026-01-01T00:00:00Z",
                "end": "2026-01-01T04:00:00Z",
                "params": {"entry_onn": 2},
            }
        ],
    )

    with pytest.raises(EngineAssemblyError, match="does not declare"):
        _build(workspace, document)


_SMUGGLED = [
    {
        "start": "2026-01-01T00:00:00Z",
        "end": "2026-01-01T04:00:00Z",
        "params": {"entry_on": 7},
    }
]


@pytest.mark.parametrize(
    "payload",
    [
        {"strategy_params": {"param_schedule": _SMUGGLED}},
        {"pair_params": {_PAIR: {"param_schedule": _SMUGGLED}}},
        {
            "parameter_schedule": [
                {
                    "start": "2026-01-01T00:00:00Z",
                    "end": "2026-01-01T04:00:00Z",
                    "params": {"param_schedule": _SMUGGLED},
                }
            ]
        },
    ],
)
def test_a_schedule_cannot_be_smuggled_in_as_an_ordinary_parameter(
    workspace: Path, payload: dict
) -> None:
    """`parameter_schedule` is the one place a schedule is stated.

    The strategy contract declares `param_schedule` as an ordinary attribute, so
    a document naming it under any of the three surfaces that carry parameters
    would be assigned like any other value -- past the window checks, and over
    whatever the declared field had already put there.

    All three are refused, because a schedule reaching a strategy this way
    changes what the run trades while reporting nothing: stating one in both
    `parameter_schedule` and an instrument's overrides runs to completion with
    the override winning, and which one won is decided by assignment order.
    """

    document = _with_params(_spec_document(), **payload)

    with pytest.raises(EngineAssemblyError, match="parameter_schedule"):
        _build(workspace, document)


@pytest.mark.parametrize("override", [[1, 2], 5, "entry_on"])
def test_an_override_that_is_not_an_object_is_refused(workspace: Path, override: object) -> None:
    """The outer field being an object says nothing about what is under each key.

    Left unchecked these reach the parameter walk as-is: a string is iterated
    character by character and refused for setting a private attribute, which is
    a confident answer to a question nobody asked. Forgetting the braces around
    an override is an ordinary mistake and deserves to be named.
    """

    document = _with_params(_spec_document(), pair_params={_PAIR: override})

    with pytest.raises(EngineAssemblyError, match="must be an object"):
        _build(workspace, document)


@pytest.mark.parametrize(
    ("schedule", "message"),
    [
        # A mapping and a string are both iterable, so a walk that only checked
        # each element would step through keys or characters and report on
        # "window 0" -- naming something the document does not contain.
        (None, "parameter_schedule must be a list of windows"),
        ({"params": {"entry_on": 2}}, "parameter_schedule must be a list of windows"),
        ("every-hour", "parameter_schedule must be a list of windows"),
        (["nope"], "parameter_schedule window 0 must be an object"),
        (
            [{"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T04:00:00Z", "params": [1]}],
            "parameter_schedule window 0 params must be an object",
        ),
    ],
)
def test_a_schedule_that_is_not_a_list_of_windows_is_refused(
    workspace: Path, schedule: object, message: str
) -> None:
    """A window this layer cannot read must be refused, never skipped.

    Skipping one silently is the worse half: the run assembles, reports nothing
    wrong, and then fails inside the loop where the document that caused it is
    no longer in view -- or, for a mapping, walks its keys and drops the whole
    schedule while the configuration still says a schedule is in force.
    """

    document = _with_params(_spec_document(), parameter_schedule=schedule)

    with pytest.raises(EngineAssemblyError, match=message):
        _build(workspace, document)


@pytest.mark.parametrize(
    ("params", "attribute", "expected"),
    [
        # A list default: the branch a legitimate sequence parameter takes.
        ({"indicator_param_keys": ["threshold"]}, "indicator_param_keys", ["threshold"]),
        # A default of None states no type, so it constrains nothing.
        ({"max_position_adjustments": 3}, "max_position_adjustments", 3),
    ],
)
def test_a_declared_default_that_is_a_sequence_or_none_still_configures(
    workspace: Path, params: dict, attribute: str, expected: object
) -> None:
    # The two branches most likely to refuse a legitimate configuration, and the
    # two the shape check above does not reach.
    document = _with_params(_spec_document(), strategy_params=params)

    engine = _build(workspace, document)

    assert getattr(engine.strategy_map[(_PAIR, "example")], attribute) == expected


@pytest.mark.parametrize(
    ("window", "message"),
    [
        ({"params": {"entry_on": 2}}, "window 0 requires field: end"),
        ({"start": "2026-01-01T00:00:00Z", "params": {"entry_on": 2}}, "requires field: end"),
        (
            {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T04:00:00Z"},
            "requires field: params",
        ),
        (
            {
                "start": "2026-01-01T00:00:00Z",
                "end": "2026-01-01T04:00:00Z",
                "parameters": {"entry_on": 2},
                "effects": {"entry_on": "recompute-indicators"},
            },
            "does not read",
        ),
    ],
)
def test_a_window_missing_or_exceeding_what_a_window_is_gets_refused(
    workspace: Path, window: dict, message: str
) -> None:
    """Assembly checks the runtime value even if a caller skips JSON Schema.

    The specification does not model the window fields. A window short of the fields that
    make it one reaches the loop and dies there on a `KeyError`, where the
    document that caused it is out of view.

    The last case is the canonical schedule document's own window vocabulary
    (`parameters`/`effects`) pasted into the inline field, which reads exactly
    like a working schedule and applies nothing.
    """

    document = _with_params(_spec_document(), parameter_schedule=[window])

    with pytest.raises(EngineAssemblyError, match=message):
        _build(workspace, document)


def test_a_well_formed_schedule_still_assembles_and_runs(workspace: Path) -> None:
    """The control for everything this surface now refuses.

    Five refusals guard the schedule field, and each is only correct while the
    sanctioned way of stating one still works. Assembly returning is not enough
    to show that: the schedule is assigned onto the strategy after the checks
    have read the payload, and the loop reads it off the instance, so the run
    itself is what proves the two halves still meet.
    """

    document = _spec_document()
    document["strategies"][0]["parameter_schedule"] = [
        {
            "start": "2026-01-01T00:00:00Z",
            "end": "2026-01-01T03:00:00Z",
            "params": {"entry_on": 2},
        },
        {
            "start": "2026-01-01T03:00:00Z",
            "end": "2026-01-01T06:00:00Z",
            "params": {"entry_on": 5},
        },
    ]

    engine = _build(workspace, document)
    strategy = engine.strategy_map[(_PAIR, "example")]
    assert len(strategy.param_schedule) == 2

    engine.run()

    # The last window holds past its end, so the value it put in effect is the
    # one the run finished on rather than the class default of 1.
    assert strategy.entry_on == 5


def test_default_schedule_file_assembles_the_same_run_as_inline(workspace: Path) -> None:
    windows = [
        {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T03:00:00Z", "params": {"entry_on": 2}},
        {"start": "2026-01-01T03:00:00Z", "end": "2026-01-01T06:00:00Z", "params": {"entry_on": 5}},
    ]
    inline = _spec_document()
    inline["strategies"][0]["parameter_schedule"] = windows
    expected = _build(workspace, inline)
    expected.run()

    document = _spec_document()
    path = workspace / "config.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    (workspace / "config.schedule.json").write_text(json.dumps(windows), encoding="utf-8")
    resolved = load_backtest_spec_file(path)
    actual = build_engine(resolved, config_root=workspace)
    actual.run()

    assert resolved.fingerprint() == load_backtest_spec(json.dumps(inline)).fingerprint()
    assert (
        actual.strategy_map[(_PAIR, "example")].entry_on
        == expected.strategy_map[(_PAIR, "example")].entry_on
    )


def test_inline_default_and_explicit_files_have_identical_run_results_and_schedule_identity(
    workspace: Path,
) -> None:
    windows = [
        {
            "start": "2026-01-01T00:00:00Z",
            "end": "2026-01-01T06:00:00Z",
            "params": {
                "entry_on": 2,
                "enabled": True,
                "threshold": 0.5,
                "per_instrument": {"SEED/USDT": 1.25},
                "indicator_param_keys": ["threshold"],
            },
            "source": "wfa",
        }
    ]
    inline = _spec_document()
    inline["strategies"][0]["parameter_schedule"] = windows
    default = _spec_document()
    follower = _spec_document()
    follower["strategies"][0]["parameter_schedule"] = {"file": "config.schedule.json"}
    (workspace / "config.schedule.json").write_text(json.dumps(windows), encoding="utf-8")
    paths = []
    for name, document in (("inline", inline), ("config", default), ("follower", follower)):
        path = workspace / f"{name}.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        paths.append(path)
    resolved_values = resolve_backtest_document(paths[1]).document["strategies"][0][
        "parameter_schedule"
    ][0]["params"]
    assert [
        type(resolved_values[key])
        for key in ("entry_on", "enabled", "threshold", "per_instrument", "indicator_param_keys")
    ] == [int, bool, float, dict, list]

    artifacts = []
    for path in paths:
        spec = load_backtest_spec_file(path)
        engine = build_engine(spec, config_root=workspace)
        engine.run()
        artifacts.append(
            build_engine_artifact(
                engine,
                spec=spec,
                run_id="schedule-parity",
                created_at=datetime(2026, 1, 2, tzinfo=UTC),
            )
        )

    assert len({artifact.manifest.spec_fingerprint for artifact in artifacts}) == 1
    assert (
        len({tuple(artifact.manifest.schedule_fingerprints.items()) for artifact in artifacts}) == 1
    )
    assert all(artifact.trades.records == artifacts[0].trades.records for artifact in artifacts)
    assert all(artifact.equity.records == artifacts[0].equity.records for artifact in artifacts)
    assert [artifact.manifest.schedule_sources["example"]["source"] for artifact in artifacts] == [
        "inline",
        "default_file",
        "file",
    ]
    assert (
        len(
            {
                artifact.manifest.schedule_sources["example"]["content_hash"]
                for artifact in artifacts
            }
        )
        == 1
    )
    assert artifacts[0].manifest.schedule_sources["example"]["path"] is None
    assert all(
        artifact.manifest.schedule_sources["example"]["path"]
        == str(workspace / "config.schedule.json")
        for artifact in artifacts[1:]
    )


def test_committed_file_schedule_example_matches_an_inline_run() -> None:
    root = Path(__file__).parents[1] / "examples" / "schedule-file-reference"
    document = json.loads((root / "source.json").read_text(encoding="utf-8"))
    windows = json.loads((root / "source.schedule.json").read_text(encoding="utf-8"))
    document["strategies"][0]["parameter_schedule"] = windows
    resolved = resolve_backtest_document(root / "source.json")
    assert resolved.document["strategies"][0]["parameter_schedule"] == windows
    assert resolved.schedule_sources["crossover-spot"]["source"] == "default_file"
    specs = [
        load_backtest_spec(json.dumps(document)),
        load_backtest_spec_file(root / "source.json"),
        load_backtest_spec_file(root / "follower.json"),
    ]
    artifacts = []
    for spec in specs:
        engine = build_engine(
            spec,
            config_root=root,
            data_dir=root.parent / "guide-walkthrough" / "data",
        )
        engine.run()
        artifacts.append(
            build_engine_artifact(
                engine,
                spec=spec,
                run_id="file-example",
                created_at=datetime(2026, 7, 1, tzinfo=UTC),
            )
        )

    assert artifacts[0].trades.records
    assert all(artifact.trades.records == artifacts[0].trades.records for artifact in artifacts)
    assert all(artifact.equity.records == artifacts[0].equity.records for artifact in artifacts)
    assert (
        len({artifact.manifest.schedule_fingerprints["crossover-spot"] for artifact in artifacts})
        == 1
    )


@pytest.mark.parametrize(
    ("declaration", "file_text", "message"),
    [
        ({"file": "missing.json"}, None, "cannot read parameter_schedule file"),
        ({"file": "windows.json"}, "{broken", "cannot read parameter_schedule file"),
        ({"file": "windows.json"}, "null", "must contain a JSON array"),
        ({"file": "windows.json"}, '[{"start": "2026-01-01"}]', "requires field"),
        ({"path": "windows.json"}, None, "reference must"),
    ],
)
def test_invalid_schedule_file_reference_is_refused_before_assembly(
    workspace: Path, declaration: dict, file_text: str | None, message: str
) -> None:
    document = _spec_document()
    document["strategies"][0]["parameter_schedule"] = declaration
    path = workspace / "config.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    if file_text is not None:
        (workspace / "windows.json").write_text(file_text, encoding="utf-8")

    with pytest.raises(EngineAssemblyError, match=message):
        load_backtest_spec_file(path)


def test_inline_schedule_conflicts_with_adjacent_default_file(workspace: Path) -> None:
    document = _spec_document()
    document["strategies"][0]["parameter_schedule"] = [_window(entry_on=2)]
    path = workspace / "config.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    (workspace / "config.schedule.json").write_text("[]", encoding="utf-8")

    with pytest.raises(EngineAssemblyError, match="conflicts with default file"):
        load_backtest_spec_file(path)


def test_explicit_reference_selects_its_file_even_when_a_default_exists(workspace: Path) -> None:
    document = _spec_document()
    document["strategies"][0]["parameter_schedule"] = {"file": "chosen.json"}
    path = workspace / "config.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    (workspace / "config.schedule.json").write_text(json.dumps([_window(entry_on=2)]))
    (workspace / "chosen.json").write_text(json.dumps([_window(entry_on=5)]))

    spec = load_backtest_spec_file(path)
    engine = build_engine(spec, config_root=workspace)

    assert engine.strategy_map[(_PAIR, "example")].param_schedule[0]["params"]["entry_on"] == 5
    assert spec.schedule_sources["example"]["source"] == "file"


def test_default_schedule_file_is_refused_for_multiple_strategies(workspace: Path) -> None:
    document = _spec_document()
    document["strategies"].append({**document["strategies"][0], "id": "second"})
    path = workspace / "config.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    (workspace / "config.schedule.json").write_text("[]", encoding="utf-8")

    with pytest.raises(EngineAssemblyError, match="requires one strategy"):
        load_backtest_spec_file(path)


def test_multiple_strategies_can_each_name_a_schedule_file(workspace: Path) -> None:
    document = _spec_document()
    document["strategies"][0]["parameter_schedule"] = {"file": "shared.json"}
    document["strategies"].append({**document["strategies"][0], "id": "second"})
    path = workspace / "config.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    (workspace / "shared.json").write_text(json.dumps([_window(entry_on=2)]), encoding="utf-8")

    spec = load_backtest_spec_file(path)
    engine = build_engine(spec, config_root=workspace)

    assert set(spec.schedule_sources) == {"example", "second"}
    assert len(engine.strategy_map) == 2


_CONTRACTED_STRATEGY = '''
from types import MappingProxyType

from ohlryn.strategy import IStrategy


class ContractedStrategy(IStrategy):
    """A strategy that publishes which of its parameters a schedule may move."""

    can_short = False
    custom_leverage = 1
    entry_on: int = 1
    threshold: float = 0.5
    enabled: bool = True
    # The legacy list says the opposite of the contract for both keys, so a run
    # that consulted it rather than the contract is visible in the effect.
    indicator_param_keys = ["threshold"]
    parameter_contracts = MappingProxyType({
        "entry_on": {
            "kind": "number",
            "schedulable": True,
            "effect": "recompute-indicators",
        },
        "threshold": {
            "kind": "number",
            "schedulable": False,
            "effect": "runtime-only",
        },
        "enabled": {"kind": "boolean", "schedulable": True, "effect": "runtime-only"},
    })

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["enter_long"] = 0
        return rows

    async def calculate_exit_trend(self, pair, dataframe):
        rows = dataframe.copy()
        rows["exit_long"] = 0
        return rows
'''


@pytest.fixture
def contracted_workspace(workspace: Path) -> Path:
    (workspace / "workspace" / "strategies" / "contracted.py").write_text(
        _CONTRACTED_STRATEGY, encoding="utf-8"
    )
    return workspace


def _contracted(document: dict, windows: list[dict]) -> dict:
    document["strategies"][0]["class_name"] = "ContractedStrategy"
    document["strategies"][0]["parameter_schedule"] = windows
    return document


def _window(**params) -> dict:
    return {
        "start": "2026-01-01T00:00:00Z",
        "end": "2026-01-01T04:00:00Z",
        "params": params,
    }


def test_a_schedule_is_held_to_the_scheduling_contract_the_strategy_declares(
    contracted_workspace: Path,
) -> None:
    """`parameter_contracts` states which parameters a schedule may move.

    Without this the declaration is a comment: a strategy stating a parameter is
    not schedulable is scheduled anyway, and the run reports the swapped values
    as though its author had allowed them.
    """

    document = _contracted(_spec_document(), [_window(threshold=0.9)])

    with pytest.raises(EngineAssemblyError, match="not schedulable"):
        _build(contracted_workspace, document)


def test_a_parameter_the_contract_does_not_name_is_not_schedulable(
    contracted_workspace: Path,
) -> None:
    """Declaring contracts is a closed statement, not a list of exceptions.

    `can_short` is an ordinary configurable attribute the fixture never gives a
    contract. Left open, a class that carefully listed which parameters a
    schedule may move has every parameter it forgot moved anyway.
    """

    document = _contracted(_spec_document(), [_window(can_short=True)])

    with pytest.raises(EngineAssemblyError, match="does not declare a scheduling contract"):
        _build(contracted_workspace, document)


def test_a_scheduled_value_is_held_to_the_declared_kind(
    contracted_workspace: Path,
) -> None:
    document = _contracted(_spec_document(), [_window(enabled=1)])

    with pytest.raises(EngineAssemblyError, match="not a boolean"):
        _build(contracted_workspace, document)


def test_a_schedulable_parameter_still_runs(contracted_workspace: Path) -> None:
    """The contract narrows what a schedule may do; it does not forbid schedules."""

    document = _contracted(_spec_document(), [_window(entry_on=3)])

    engine = _build(contracted_workspace, document)

    assert engine.strategy_map[(_PAIR, "example")].param_schedule == [_window(entry_on=3)]


def test_the_declared_contract_owns_the_effect_the_legacy_list_guessed(
    contracted_workspace: Path,
) -> None:
    """`indicator_param_keys` is source compatibility, not authority.

    The fixture's list names `threshold` and omits `entry_on`, which is the
    opposite of both contracts, so a schedule built from the list would rebuild
    indicator state for the wrong parameter.
    """

    from ohlryn.backtest.engine.schedule_params import build_parameter_schedule
    from ohlryn.strategy import IStrategy, StrategyLoader, WorkspaceStrategySource

    catalog = StrategyLoader(IStrategy).load(
        WorkspaceStrategySource(contracted_workspace / "workspace")
    )
    strategy_cls = catalog.select("ContractedStrategy")

    schedule = build_parameter_schedule(
        [_window(entry_on=3)],
        strategy_id="example",
        indicator_param_keys=strategy_cls.indicator_param_keys,
        parameter_contracts=strategy_cls.parameter_contracts,
    )

    assert schedule.entries[0].effects == {"entry_on": "recompute-indicators"}


def test_a_strategy_without_contracts_keeps_the_legacy_effect_list(
    workspace: Path,
) -> None:
    """Nothing is narrowed for a class that publishes no contracts."""

    from ohlryn.backtest.engine.schedule_params import build_parameter_schedule

    schedule = build_parameter_schedule(
        [_window(entry_on=3, threshold=0.9)],
        strategy_id="example",
        indicator_param_keys=["threshold"],
        parameter_contracts={},
    )

    assert schedule.entries[0].effects == {
        "entry_on": "runtime-only",
        "threshold": "recompute-indicators",
    }


def test_the_funding_switch_reaches_the_run_without_a_policy_rate(workspace: Path) -> None:
    document = _spec_document()
    document["cost_model"]["funding"] = {"enabled": True}

    engine = _build(workspace, document)

    assert engine.applies_funding_fee is True
    assert not hasattr(engine, "funding_rate")


def test_disabled_funding_reaches_the_run_without_opening_a_series(workspace: Path) -> None:
    engine = _build(workspace, _spec_document())

    assert engine.applies_funding_fee is False


def test_strategies_on_different_instruments_may_state_different_sessions(
    workspace: Path,
) -> None:
    """세션은 전략이 진술한다 — 종목이 겹치지 않으면 한 run이 둘을 함께 걷는다.

    타임라인은 자료가 실제로 있는 순간들의 합집합이고, 그 순간에 봉이 없는 종목은
    그 step에서 건너뛴다. 그래서 루프가 타임라인을 둘 들 필요가 없다. 종목을 공유하는
    두 전략이 세션을 달리하는 것은 여전히 모순이며 위 검사가 막는다.
    """
    document = _spec_document()
    first = document["strategies"][0]
    second = dict(first)
    second["id"] = "second"
    second["calendar"] = "cme_globex"
    second["instruments"] = [
        {
            "id": "ETH/USDT:USDT",
            "currency": "ETH",
            "settlement_currency": "USDT",
            "type": "spot",
            "multiplier": 1,
        }
    ]
    document["strategies"] = [first, second]

    engine = _build(workspace, document)
    sessions = engine.pair_session_map
    assert sessions[first["instruments"][0]["id"]] == "always_open"
    # A 24-hour instrument is priced around the clock whatever calendar the
    # one strategy trading it declares; that calendar bounds the strategy.
    assert sessions["ETH/USDT:USDT"] == "always_open"
    assert engine.strategy_session_map[("ETH/USDT:USDT", "second")] == "cme_globex"


def _build_from(root: Path, document: dict, **options):
    path = root / "config.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    spec = load_backtest_spec(path.read_text(encoding="utf-8"))
    return build_engine(spec, config_root=root, **options)


def test_a_run_from_a_loaded_catalog_is_the_run_from_the_workspace(workspace: Path) -> None:
    document = _shorting(_spec_document())
    document["account"]["margin"]["short_enabled"] = True
    catalog = load_workspace_catalog(workspace / "workspace")

    loaded_trades, loaded_curve = _build_from(workspace, document).run()
    injected_trades, injected_curve = _build_from(
        workspace, document, strategy_catalog=catalog
    ).run()
    again_trades, again_curve = _build_from(workspace, document, strategy_catalog=catalog).run()

    assert loaded_trades, "the run must trade for the comparison to mean anything"
    assert injected_trades == loaded_trades
    assert again_trades == loaded_trades
    pd.testing.assert_frame_equal(injected_curve, loaded_curve)
    pd.testing.assert_frame_equal(again_curve, loaded_curve)


def test_a_loaded_catalog_is_not_loaded_again(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ohlryn.strategy import StrategyLoader

    catalog = load_workspace_catalog(workspace / "workspace")

    def refuse(*_args, **_kwargs):
        raise AssertionError("the workspace was loaded again")

    monkeypatch.setattr(StrategyLoader, "load", refuse)
    engine = _build_from(workspace, _spec_document(), strategy_catalog=catalog)

    assert list(engine.strategy_map) == [(_PAIR, "example")]


def test_a_catalog_follows_the_workspace_a_run_is_pointed_at(
    workspace: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    moved = tmp_path_factory.mktemp("moved") / "workspace"
    (moved / "strategies").mkdir(parents=True)
    (moved / "strategies" / "example.py").write_text(_STRATEGY, encoding="utf-8")
    catalog = load_workspace_catalog(moved)

    with pytest.raises(EngineAssemblyError, match="loaded from"):
        _build_from(workspace, _spec_document(), strategy_catalog=catalog)
    engine = _build_from(
        workspace, _spec_document(), workspace_path=moved, strategy_catalog=catalog
    )
    assert list(engine.strategy_map) == [(_PAIR, "example")]


def test_a_catalog_is_matched_to_the_workspace_by_where_it_resolves(workspace: Path) -> None:
    # Both spellings name one directory; neither side may be compared as text.
    document = _spec_document()
    document["workspace"]["path"] = "data/../workspace"
    catalog = load_workspace_catalog(workspace / "workspace" / "strategies" / "..")

    engine = _build_from(workspace, document, strategy_catalog=catalog)
    overridden = _build_from(
        workspace,
        _spec_document(),
        workspace_path=workspace / "data" / ".." / "workspace",
        strategy_catalog=catalog,
    )

    assert list(engine.strategy_map) == [(_PAIR, "example")]
    assert list(overridden.strategy_map) == [(_PAIR, "example")]


def test_only_a_catalog_the_loader_built_is_accepted(workspace: Path) -> None:
    catalog = load_workspace_catalog(workspace / "workspace")

    with pytest.raises(EngineAssemblyError, match="load_workspace_catalog"):
        _build_from(workspace, _spec_document(), strategy_catalog=catalog.catalog)


def test_a_broken_source_is_refused_the_same_way_with_a_catalog(workspace: Path) -> None:
    (workspace / "workspace" / "strategies" / "broken.py").write_text(
        "raise RuntimeError('not a strategy')\n", encoding="utf-8"
    )
    catalog = load_workspace_catalog(workspace / "workspace")

    with pytest.raises(EngineAssemblyError) as loaded:
        _build_from(workspace, _spec_document())
    with pytest.raises(EngineAssemblyError) as injected:
        _build_from(workspace, _spec_document(), strategy_catalog=catalog)

    assert "every strategy source must load cleanly" in str(loaded.value)
    assert str(injected.value) == str(loaded.value)


def test_a_workspace_that_cannot_be_read_fails_to_load_as_a_catalog(tmp_path: Path) -> None:
    with pytest.raises(EngineAssemblyError, match="strategy load failed"):
        load_workspace_catalog(tmp_path / "missing")


def test_a_catalog_records_the_workspace_it_was_read_from(workspace: Path) -> None:
    catalog = load_workspace_catalog(workspace / "workspace")

    assert type(catalog) is WorkspaceCatalog
    assert catalog.workspace == (workspace / "workspace").resolve()
    assert "ExampleStrategy" in catalog.catalog.names


@pytest.mark.parametrize(
    ("live", "stopped"),
    [
        ({"stop_loss": "local"}, False),
        ({"stop_loss": "venue"}, True),
        ({"stop_loss": "local", "take_profit": "venue"}, False),
    ],
)
async def test_a_crypto_stop_acts_outside_the_strategy_calendar_only_at_the_venue(
    workspace: Path, live: dict, stopped: bool
) -> None:
    # PAXG trades around the clock while its strategy keeps CME hours. The
    # wick after the session closes marks the position either way; a stop the
    # strategy watches does not act on it, while one resting at the venue fills.
    candles = workspace / "data" / "example-venue"
    hours = pd.date_range("2026-01-02T14:00", periods=10, freq="1h", tz="UTC")
    lows = [99.0] * 10
    lows[8] = 50.0  # Friday 22:00, after cme_globex closed for the weekend at 17:00 New York
    pd.DataFrame(
        {
            "date": hours,
            "open": [100.0] * 10,
            "high": [101.0] * 10,
            "low": lows,
            "close": [100.0] * 10,
            "volume": [10.0] * 10,
        }
    ).to_feather(candles / "EXAMPLE_USDT-1h.feather")
    document = _spec_document()
    document["strategies"][0]["calendar"] = "cme_globex"
    document["strategies"][0]["live"] = live

    engine = _build(workspace, document)
    position = await engine.executor.open_position(
        _PAIR,
        PositionSide.LONG,
        100.0,
        datetime(2026, 1, 2, 15, 0, tzinfo=UTC),
        100.0,
        strategy_id="example",
        stop_loss=90.0,
    )
    assert position is not None
    await engine.run_async()

    trade = engine.repository.trades[0]
    assert engine.pair_session_map[_PAIR] == "always_open"
    assert (trade.get_custom_data("exit_tag") == "stop_loss") is stopped


def test_strategy_cannot_request_a_timeframe_absent_from_its_config(workspace: Path):
    source = workspace / "workspace" / "strategies" / "example.py"
    source.write_text(
        _STRATEGY.replace(
            "        return dataframe.copy()",
            '        self.dp.load_ohlcv_data(pair, "4h")\n        return dataframe.copy()',
            1,
        )
    )
    # Even stored data must not authorize an undeclared request.
    stored = workspace / "data" / "example-venue"
    pd.read_feather(stored / "EXAMPLE_USDT-1h.feather").iloc[::4].to_feather(
        stored / "EXAMPLE_USDT-4h.feather"
    )
    engine = _build(workspace, _spec_document())
    with pytest.raises(ValueError, match="undeclared.*4h"):
        engine.run()

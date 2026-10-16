"""Public strategy source-compatibility contract."""

import asyncio
import inspect
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar, get_origin, get_type_hints

import pytest


def test_compatibility_import_reexports_the_canonical_strategy_class():
    from ohlryn.strategy import IStrategy
    from ohlryn.strategy.interface import IStrategy as CompatibilityIStrategy

    assert CompatibilityIStrategy is IStrategy


def test_required_signal_callbacks_remain_abstract():
    from ohlryn.strategy import IStrategy

    assert inspect.isabstract(IStrategy)
    assert IStrategy.__abstractmethods__ == {
        "calculate_indicators",
        "calculate_entry_trend",
        "calculate_exit_trend",
    }
    with pytest.raises(TypeError, match="abstract"):
        IStrategy(None, None, None, None)


def test_required_signal_callbacks_use_dataframe_input_and_return_contract():
    import pandas as pd

    from ohlryn.strategy import IStrategy

    for callback_name in (
        "calculate_indicators",
        "calculate_entry_trend",
        "calculate_exit_trend",
    ):
        callback = getattr(IStrategy, callback_name)
        annotations = get_type_hints(callback)
        assert annotations["dataframe"] is pd.DataFrame
        assert annotations["return"] is pd.DataFrame


def test_trade_initializes_the_callback_visible_position_view():
    from ohlryn.models.trade import PositionSide, Trade

    trade = Trade(
        pair="TOY/USD",
        entry_date=datetime(2026, 1, 1, tzinfo=UTC),
        entry_price=25.0,
        side=PositionSide.LONG,
        stake_amount=100.0,
        amount=4.0,
        leverage=1,
    )

    assert trade.current_amount == 4.0
    assert trade.current_stake_amount == 100.0
    assert trade.current_average_price == 25.0
    assert trade.max_stake_amount == 100.0
    assert trade.orders == []
    assert trade.calculate_unrealized_pnl(30.0) == 20.0
    assert trade.calculate_unrealized_pnl_pct(30.0) == 20.0


def test_public_callback_and_class_attribute_surface_is_complete():
    from ohlryn.strategy import IStrategy

    callbacks = {
        name
        for name, value in inspect.getmembers(IStrategy, inspect.isfunction)
        if not name.startswith("_")
    }
    assert callbacks == {
        "adjust_trade_position",
        "after_close_position",
        "bot_end",
        "bot_start",
        "calculate_entry_trend",
        "calculate_exit_trend",
        "calculate_indicators",
        "confirm_trade_entry",
        "custom_exit",
        "custom_stake_amount",
        "custom_stop_loss",
        "custom_take_profit",
        "get_adjust_order",
        "get_capital",
        "get_entry_order",
        "get_exit_order",
        "get_grid_entries_cache",
        "grid_entries",
        "long_entry_target",
        "rank_candidates",
        "portfolio_request",
        "portfolio_rebalance_due",
        "portfolio_weights",
        "short_entry_target",
    }
    assert {
        name: getattr(IStrategy, name)
        for name in (
            "custom_leverage",
            "can_short",
            "position_adjustment_enable",
            "portfolio_rebalance_enable",
            "portfolio_snapshot",
            "max_position_adjustments",
            "exit_profit_only",
            "max_open_trades",
            "param_schedule",
            "parameter_contracts",
            "indicator_param_keys",
            "charts",
        )
    } == {
        "custom_leverage": 1,
        "can_short": True,
        "position_adjustment_enable": False,
        "portfolio_rebalance_enable": False,
        "portfolio_snapshot": None,
        "max_position_adjustments": None,
        "exit_profit_only": False,
        "max_open_trades": None,
        "param_schedule": [],
        "parameter_contracts": {},
        "indicator_param_keys": [],
        "charts": {},
    }
    # Retired: the history a run loads is the required_history_bars setting.
    assert not hasattr(IStrategy, "warmup_bars")
    # Retired: the engine judges a strategy's state for a checkpoint itself.
    for name in ("checkpoint_state_version", "export_backtest_state", "restore_backtest_state"):
        assert not hasattr(IStrategy, name)


@pytest.mark.parametrize(
    "declaration",
    [
        {"checkpoint_state_version": 1},
        {"export_backtest_state": lambda self: {}},
        {"restore_backtest_state": lambda self, state: None},
    ],
)
def test_a_strategy_still_declaring_checkpoint_hooks_is_refused(declaration):
    from _engine_backtest import _build, _BuyingStrategy

    from ohlryn.strategy.capabilities import RetiredDeclarationError

    (name,) = declaration
    strategy = type("OldCheckpointing", (_BuyingStrategy,), declaration)
    # Nothing would call them, and the class would read as if they decided.
    with pytest.raises(RetiredDeclarationError, match=f"declares {name} = .*bot_start"):
        _build(strategy, [100.0, 101.0])


def test_parameter_contracts_are_safe_class_level_strategy_declarations():
    from ohlryn.strategy import IStrategy, ParameterContract

    annotation = get_type_hints(IStrategy)["parameter_contracts"]
    assert get_origin(annotation) is ClassVar
    assert "ParameterContract" in str(annotation)
    assert IStrategy.parameter_contracts == {}
    with pytest.raises(TypeError):
        IStrategy.parameter_contracts["shared-mutation"] = {
            "kind": "number",
            "schedulable": True,
            "effect": "runtime-only",
        }

    class Strategy(IStrategy):
        parameter_contracts: ClassVar[dict[str, ParameterContract]] = {
            "lookback": {
                "kind": "number",
                "schedulable": True,
                "effect": "recompute-indicators",
            }
        }

        async def calculate_indicators(self, pair, dataframe):
            return dataframe

        async def calculate_entry_trend(self, pair, dataframe):
            return dataframe

        async def calculate_exit_trend(self, pair, dataframe):
            return dataframe

    strategy = Strategy("1h", object(), object(), object())

    assert "parameter_contracts" in Strategy.__dict__
    assert "parameter_contracts" not in strategy.__dict__
    assert strategy.parameter_contracts is Strategy.parameter_contracts
    assert IStrategy.parameter_contracts == {}


def test_callback_domain_compatibility_imports_preserve_identity():
    import ohlryn.strategy as canonical
    import ohlryn.strategy.interface as compatibility

    for name in (
        "DataProvider",
        "IStrategy",
        "ParameterContract",
        "Repository",
        "TradeExecutor",
    ):
        assert getattr(compatibility, name) is getattr(canonical, name)


def test_strategy_contract_documents_parameter_metadata_ownership_and_extraction():
    repository = Path(__file__).parents[1]
    strategy_contract = " ".join(
        (repository / "docs" / "strategy-contract.md").read_text(encoding="utf-8").split()
    )
    for statement in (
        "Annotated[int, ScheduleEffect.RECOMPUTE_INDICATORS]",
        "Annotated[float, ScheduleEffect.RUNTIME_ONLY]",
        "resolve_parameter_contracts(MomentumStrategy)",
        "reads inherited annotations and the selected subclass's current defaults",
        "backtest and live validation, indicator reuse, and release fingerprints",
        "JSONC and schedule files cannot redefine them",
        "A class may use either that mapping or `Annotated` declarations",
        "ScheduledParam::unscheduled",
    ):
        assert statement in strategy_contract


def test_parameter_contract_declaration_is_supported_without_claiming_consumers():
    from ohlryn.strategy.capabilities import CapabilityState, load_capability_manifest

    manifest = load_capability_manifest()

    assert manifest.capabilities["strategy.contract"].state is CapabilityState.SUPPORTED
    assert "Annotated schedule declarations" in manifest.capabilities["strategy.contract"].notes
    assert "parameter_contracts" in manifest.capabilities["strategy.contract"].notes
    assert manifest.capabilities["config.backtest_spec"].state is CapabilityState.SUPPORTED
    assert (
        "deployment resolution is unsupported and withdrawn"
        in manifest.capabilities["config.backtest_spec"].notes.lower()
    )
    # A search now consumes these declarations rather than only the engine, and
    # it copies the effect they state instead of deciding one.
    orchestration = manifest.capabilities["wfa.orchestration"]
    assert orchestration.state is CapabilityState.SUPPORTED
    assert "not authority for parameter behavior" in orchestration.notes


def test_optional_callbacks_keep_neutral_source_compatible_defaults():
    from ohlryn.models.trade import EntryTargetContext, PositionSide
    from ohlryn.strategy import IStrategy

    class Executor:
        current_capital = 250.0

        def get_capital(self, strategy_id=None):
            return self.current_capital

        def has_position(self, pair):
            return False

    class Strategy(IStrategy):
        async def calculate_indicators(self, pair, dataframe):
            return dataframe

        async def calculate_entry_trend(self, pair, dataframe):
            return dataframe

        async def calculate_exit_trend(self, pair, dataframe):
            return dataframe

    strategy = Strategy("1h", Executor(), object(), object())
    now = datetime(2026, 1, 1, tzinfo=UTC)
    entry_context = EntryTargetContext(
        time=now,
        pair="TOY/USD",
        market_price=10.0,
        candle_open=9.5,
    )

    async def exercise_defaults():
        assert await strategy.confirm_trade_entry(now, "TOY/USD", PositionSide.LONG)
        assert await strategy.custom_stake_amount(now, "TOY/USD", 10.0, PositionSide.LONG) == 250.0
        assert await strategy.long_entry_target(entry_context, None) == 10.0
        assert await strategy.short_entry_target(entry_context, None) == 10.0
        assert await strategy.custom_exit(now, "TOY/USD", object(), 10.0) is False
        assert await strategy.grid_entries(now, "TOY/USD") == []

    asyncio.run(exercise_defaults())


def test_mutable_class_defaults_are_isolated_per_strategy_instance():
    from ohlryn.strategy import IStrategy

    class Strategy(IStrategy):
        param_schedule = [{"start": "2026-01-01", "params": {"window": 10}}]
        indicator_param_keys = ["window"]
        charts = {"main": {"window": {"color": "blue"}}}

        async def calculate_indicators(self, pair, dataframe):
            return dataframe

        async def calculate_entry_trend(self, pair, dataframe):
            return dataframe

        async def calculate_exit_trend(self, pair, dataframe):
            return dataframe

    first = Strategy("1h", object(), object(), object())
    second = Strategy("1h", object(), object(), object())
    first.param_schedule[0]["params"]["window"] = 20
    first.indicator_param_keys.append("threshold")
    first.charts["main"]["window"]["color"] = "red"

    assert second.param_schedule[0]["params"]["window"] == 10
    assert second.indicator_param_keys == ["window"]
    assert second.charts["main"]["window"]["color"] == "blue"
    assert Strategy.param_schedule[0]["params"]["window"] == 10


def test_data_provider_keeps_optional_market_data_out_of_minimal_contract() -> None:
    from ohlryn.strategy import (
        DataProvider,
        FundingRateProvider,
        OpenInterestProvider,
        TakerVolumeProvider,
    )

    assert not hasattr(DataProvider, "load_oi_data")
    assert not hasattr(DataProvider, "load_taker_volume_data")
    assert not hasattr(DataProvider, "get_current_candle_open")
    assert hasattr(OpenInterestProvider, "load_oi_data")
    assert hasattr(TakerVolumeProvider, "load_taker_volume_data")
    assert hasattr(FundingRateProvider, "load_funding_rate_data")
    assert "dataframes" not in DataProvider.__annotations__
    assert "start_date" not in DataProvider.__annotations__
    assert "end_date" not in DataProvider.__annotations__


def _capital_strategy(executor):
    from ohlryn.strategy import IStrategy

    class Strategy(IStrategy):
        async def calculate_indicators(self, pair, dataframe):
            return dataframe

        async def calculate_entry_trend(self, pair, dataframe):
            return dataframe

        async def calculate_exit_trend(self, pair, dataframe):
            return dataframe

    strategy = Strategy("1h", executor, object(), object())
    strategy.strategy_id = "A"
    return strategy


def test_get_capital_names_its_basis_and_means_the_same_in_a_backtest_and_live() -> None:
    """A strategy chooses realized or marked capital by asking, in either engine.

    Both answers are weighted shares; the marked one includes the entire
    account's unrealized profit before weighting. `executor.current_capital` stays
    the whole account in both engines.
    """

    import asyncio

    from ohlryn.application.live.driven_services import DriverTradeExecutor
    from ohlryn.backtest.engine.market import MarketType
    from ohlryn.backtest.engine.positions import EnsemblePositionManager
    from ohlryn.backtest.engine.repository import InMemoryRepository
    from ohlryn.models.trade import PositionSide

    async def backtest_executor() -> EnsemblePositionManager:
        manager = EnsemblePositionManager(
            initial_capital=2_000.0,
            commission_rate=0.0,
            slippage_rate=0.0,
            market_type=MarketType.CRYPTO,
            repository=InMemoryRepository(),
            strategy_weights={"A": 0.5, "B": 0.5},
        )
        await manager.open_position(
            "BTC/USDT", PositionSide.LONG, 100.0, datetime(2024, 1, 1), 200.0, strategy_id="A"
        )
        manager.mark({"BTC/USDT": 110.0})
        return manager

    backtest = asyncio.run(backtest_executor())
    live = DriverTradeExecutor(2_000.0, 0.5)
    (held,) = [trade for trade in backtest.current_trades.values() if trade is not None]
    live.observe("BTC/USDT", held)
    live.mark({"BTC/USDT": 110.0})
    live.account_unrealized_pnl = 20.0

    for executor in (backtest, live):
        strategy = _capital_strategy(executor)
        assert executor.current_capital == pytest.approx(2_000.0)
        assert strategy.get_capital() == pytest.approx(1_000.0)
        assert strategy.get_capital(include_unrealized=True) == pytest.approx(1_000.0 + 10.0)


@pytest.mark.parametrize("other_mark", [70.0, 20.0])
def test_account_equity_weights_all_owners_profit_in_both_engines(other_mark) -> None:
    import asyncio

    from ohlryn.application.live.driven_services import DriverTradeExecutor
    from ohlryn.backtest.engine.market import MarketType
    from ohlryn.backtest.engine.positions import EnsemblePositionManager
    from ohlryn.backtest.engine.repository import InMemoryRepository
    from ohlryn.models.trade import PositionSide

    async def build():
        manager = EnsemblePositionManager(
            initial_capital=2000,
            commission_rate=0,
            slippage_rate=0,
            market_type=MarketType.CRYPTO,
            repository=InMemoryRepository(),
            strategy_weights={"A": 0.3, "B": 0.7},
        )
        await manager.open_position(
            "BTC/USDT", PositionSide.LONG, 100, datetime(2024, 1, 1), 200, strategy_id="A"
        )
        await manager.open_position(
            "ETH/USDT", PositionSide.LONG, 50, datetime(2024, 1, 1), 300, strategy_id="B"
        )
        manager.mark({"BTC/USDT": 110, "ETH/USDT": other_mark})
        return manager

    backtest = asyncio.run(build())
    total_pnl = 20 + 6 * (other_mark - 50)
    live = DriverTradeExecutor(2000, 0.3)
    live.account_unrealized_pnl = total_pnl  # Includes every strategy and manual holdings.
    live.observe("BTC/USDT", backtest.get_position("BTC/USDT", strategy_id="A"))
    live.mark({"BTC/USDT": 110})
    for executor in (backtest, live):
        strategy = _capital_strategy(executor)
        assert strategy.get_capital(include_unrealized=True) == pytest.approx(
            (2000 + total_pnl) * 0.3
        )
        assert strategy.get_capital() == pytest.approx(600)
        assert executor.get_equity("A") == pytest.approx(620)


def test_live_account_equity_requires_a_finite_account_observation() -> None:
    from ohlryn.application.live.driven_services import DriverTradeExecutor

    executor = DriverTradeExecutor(2000)
    for pnl in (None, float("nan"), float("inf")):
        executor.account_unrealized_pnl = pnl
        with pytest.raises(ValueError, match="account equity"):
            executor.get_capital(include_unrealized=True)
    executor.account_unrealized_pnl = -125
    assert executor.get_capital("A", include_unrealized=True) == 1875


@pytest.mark.parametrize("basis", ["realised", "equity", "", True, None])
def test_portfolio_capital_basis_rejects_unsupported_config_values(basis):
    from ohlryn.backtest.engine.parameters import (
        StrategyParameterError,
        validate_strategy_parameters,
    )
    from ohlryn.strategy.target import PortfolioStrategy

    with pytest.raises(StrategyParameterError, match="capital_basis"):
        validate_strategy_parameters(PortfolioStrategy, {"capital_basis": basis}, label="portfolio")

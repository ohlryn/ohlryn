"""What a specification is allowed to say, and what the engine receives from it.

The checks here are about the seam rather than about simulation: given a
document, is the engine configured to run what the document describes, and is a
document that says something this runtime cannot honour refused rather than run.
"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from ohlryn.backtest.engine.assembly import EngineAssemblyError, build_engine
from ohlryn.backtest.spec import MarginPolicy
from ohlryn.config import load_backtest_spec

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
                "leverage": 1,
                "naked_short_enabled": False,
            },
        },
        "instruments": [
            {
                "id": _PAIR,
                "currency": "EXAMPLE",
                "settlement_currency": "USDT",
                "type": "spot",
                "multiplier": 1,
                "tick_size": 0.01,
                "quantity_step": 0.001,
            }
        ],
        "cost_model": {
            "commission": {"enabled": True, "model": "proportional", "rate": 0.0007},
            "slippage": {"enabled": True, "model": "proportional", "rate": 0.0003},
            "funding": {"enabled": False, "model": "none", "rate": 0},
        },
        "calendar": {
            "id": "always_open",
            "kind": "always_open",
            "version": "1",
            "timezone": "UTC",
        },
        "execution_policy": {"event_order": "candle_event_order_v1"},
        "mark_policy": {"policy": "position_worst"},
        "liquidation_policy": {"maintenance_margin_rate": 0.004},
        "data": {"dir": "data", "exchange": "example-venue", "market_type": "crypto"},
        "workspace": {"source": "external", "path": "workspace"},
        "report": {"format": "run-artifact-v1"},
        "strategies": [
            {
                "id": "example",
                "class_name": "ExampleStrategy",
                "instrument_ids": [_PAIR],
                "timeframe": "1h",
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


def test_disabled_cost_components_are_configured_as_no_cost(workspace: Path) -> None:
    # An enabled component states a rate; a disabled one states none, and the
    # engine takes a number either way.
    document = _spec_document()
    document["cost_model"]["commission"] = {"enabled": False, "model": "none", "rate": 0}
    engine = _build(workspace, document)

    assert engine.executor.commission_rate == 0.0
    assert engine.executor.slippage_rate == 0.0003


def test_an_unstated_window_is_read_from_the_candles(workspace: Path) -> None:
    engine = _build(workspace, _spec_document())

    assert engine.start_date == pd.Timestamp("2026-01-01", tz="UTC").to_pydatetime()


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

    with pytest.raises(EngineAssemblyError, match=field):
        _build(workspace, document)


@pytest.mark.parametrize(
    "field", ["direction", "stake_amount", "stop_loss_rate", "grid_levels"]
)
def test_a_strategy_field_this_runtime_does_not_read_is_refused(
    workspace: Path, field: str
) -> None:
    # These belong to the narrow tracer's declarative surface. Passing them
    # through would run a strategy nobody configured: a declared stop loss the
    # loop never applies is worse than a rejected document.
    document = _spec_document()
    document["strategies"][0][field] = 1

    with pytest.raises(EngineAssemblyError, match=field):
        _build(workspace, document)


def test_a_strategy_missing_a_field_the_engine_needs_is_refused(workspace: Path) -> None:
    document = _spec_document()
    del document["strategies"][0]["timeframe"]

    with pytest.raises(EngineAssemblyError, match="timeframe"):
        _build(workspace, document)


def test_cash_margin_is_refused_rather_than_run_without_liquidation(workspace: Path) -> None:
    document = _spec_document()
    document["account"]["margin"] = {
        "policy": "cash",
        "leverage": 1,
        "naked_short_enabled": False,
    }
    # The document's own rule for a cash account; the point here is what happens
    # after it is satisfied.
    document["liquidation_policy"] = {"maintenance_margin_rate": 0}

    with pytest.raises(EngineAssemblyError, match="cross or isolated"):
        _build(workspace, document)


def test_a_run_with_no_candle_file_says_so(workspace: Path) -> None:
    document = _spec_document()
    document["data"]["dir"] = "elsewhere"
    (workspace / "elsewhere" / "example-venue").mkdir(parents=True)

    with pytest.raises(EngineAssemblyError, match="window"):
        _build(workspace, document)


def test_a_declared_location_resolves_beside_its_config(tmp_path: Path, workspace: Path) -> None:
    # Relative locations follow the config, not the working directory: the same
    # document in a directory without those inputs cannot find them.
    empty = tmp_path / "elsewhere-entirely"
    empty.mkdir()

    with pytest.raises(EngineAssemblyError):
        _build(empty, _spec_document())

    assert list(_build(workspace, _spec_document()).strategy_map) == [(_PAIR, "example")]


def test_an_overridden_location_wins_over_the_document(tmp_path: Path, workspace: Path) -> None:
    from ohlryn.backtest.engine.assembly import build_engine as build

    document = _spec_document()
    document["data"]["dir"] = "nowhere"
    document["workspace"]["path"] = "nowhere"
    path = tmp_path / "config.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    engine = build(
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
    # `can_short` permits shorts by default, so a strategy that never mentions
    # it has declared no intent to take one. Refusing on that would block the
    # ordinary long-only run.
    document = _spec_document()
    document["account"]["margin"]["naked_short_enabled"] = False

    assert list(_build(workspace, document).strategy_map) == [(_PAIR, "example")]


def test_a_strategy_that_shorts_in_an_account_that_permits_it_runs(workspace: Path) -> None:
    document = _shorting(_spec_document())
    document["account"]["margin"]["naked_short_enabled"] = True

    engine = _run(workspace, document)

    assert [trade.side.value for trade in engine.repository.trades] == [-1]


def test_a_strategy_above_the_permitted_leverage_is_refused(workspace: Path) -> None:
    # The declared leverage is a ceiling, not a setting: the strategy states
    # what it applies and the account states how far it may go.
    document = _spec_document()
    document["account"]["margin"]["leverage"] = 1
    document["strategies"][0]["strategy_params"] = {"custom_leverage": 5}

    with pytest.raises(EngineAssemblyError, match="leverage 5"):
        _build(workspace, document)


def test_a_per_instrument_override_is_held_to_the_same_ceiling(workspace: Path) -> None:
    # A base within the ceiling says nothing about an override above it.
    document = _spec_document()
    document["account"]["margin"]["leverage"] = 3
    document["strategies"][0]["strategy_params"] = {"custom_leverage": 2}
    document["strategies"][0]["pair_params"] = {_PAIR: {"custom_leverage": 9}}

    with pytest.raises(EngineAssemblyError, match=f"on {_PAIR}"):
        _build(workspace, document)


def test_a_strategy_within_the_permitted_leverage_runs(workspace: Path) -> None:
    document = _shorting(_spec_document())
    document["account"]["margin"]["naked_short_enabled"] = True
    document["account"]["margin"]["leverage"] = 5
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


def test_a_calendar_that_contradicts_itself_is_refused(workspace: Path) -> None:
    # Only the whole declaration can disagree with itself. Resolved by name
    # alone, this document would have run around the clock while its manifest
    # attested a custom weekly calendar in another timezone.
    document = _spec_document()
    document["calendar"] = {
        "id": "always_open",
        "kind": "custom_weekly",
        "version": "99",
        "timezone": "Asia/Seoul",
    }

    with pytest.raises(EngineAssemblyError, match="calendar"):
        _build(workspace, document)


def test_an_unknown_calendar_is_refused(workspace: Path) -> None:
    document = _spec_document()
    document["calendar"] = {
        "id": "mars_open",
        "kind": "always_open",
        "version": "1",
        "timezone": "UTC",
    }

    with pytest.raises(EngineAssemblyError, match="calendar"):
        _build(workspace, document)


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

    with pytest.raises(EngineAssemblyError, match=field):
        _build(workspace, document)


def test_a_workspace_source_this_runtime_cannot_read_is_refused(workspace: Path) -> None:
    document = _spec_document()
    document["workspace"]["source"] = "installed"

    with pytest.raises(EngineAssemblyError, match="external"):
        _build(workspace, document)


def test_an_unstated_window_takes_the_narrowest_bound_each_side(workspace: Path) -> None:
    # A second timeframe that stops earlier decides the end: past it that pair
    # has run out, and a run reaching further would trade a shrinking universe.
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
            "instrument_ids": [_PAIR],
            "timeframe": "4h",
        }
    )

    engine = _build(workspace, document)

    # 1h holds 00:00..05:00 and 4h holds 01:00..09:00.
    assert engine.start_date == pd.Timestamp("2026-01-01T01:00", tz="UTC").to_pydatetime()
    assert engine.data_provider.end_date == pd.Timestamp("2026-01-01T05:00", tz="UTC")


def test_a_schedule_window_is_held_to_the_permitted_leverage(workspace: Path) -> None:
    # A schedule replaces parameters part-way through a run, so a window that
    # lifts leverage past the ceiling would otherwise pass a check that only
    # ever read the opening parameters.
    document = _spec_document()
    document["account"]["margin"]["leverage"] = 3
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


def test_a_declared_currency_conversion_is_refused(workspace: Path) -> None:
    # Declared unsupported and previously accepted anyway: the run converted
    # nothing while its manifest attested a conversion.
    document = _spec_document()
    document["account"]["fx_conversion"] = {
        "model": "external_series",
        "rates": [{"from_currency": "USD", "to_currency": "USDT", "series": "usd-usdt"}],
    }

    with pytest.raises(EngineAssemblyError, match="converts nothing"):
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

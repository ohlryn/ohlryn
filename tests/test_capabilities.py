"""Machine-readable capability contract."""

import json
from importlib.resources import files
from pathlib import Path

import pytest


def _bundled_payload():
    manifest_path = files("ohlryn.strategy").joinpath("capabilities.json")
    return json.loads(manifest_path.read_text(encoding="utf-8"))


def test_bundled_manifest_distinguishes_current_and_private_capabilities():
    from ohlryn.strategy.capabilities import CapabilityState, load_capability_manifest

    manifest = load_capability_manifest()

    assert manifest.schema_version == 1
    assert manifest.state_for("strategy.contract") is CapabilityState.SUPPORTED
    loader = manifest.capabilities["loader.workspace"]
    assert loader.state is CapabilityState.SUPPORTED
    assert "explicit class selection" in loader.notes
    assert "trusted local Python" in loader.notes
    assert "Generic deterministic discovery" in loader.notes
    assert manifest.state_for("backtest.event_driven") is CapabilityState.SUPPORTED
    event_driven = manifest.capabilities["backtest.event_driven"]
    assert "canonical physical Python modules or regular packages" in event_driven.notes
    assert "namespace, symlinked, and non-source" in event_driven.notes
    assert "naked-short permission and leverage ceiling" in event_driven.notes
    assert "trusted strategy changes at runtime" in event_driven.notes
    assert "fail the run rather than becoming skipped entries" in event_driven.notes
    assert manifest.state_for("wfa.fitness.ess") is CapabilityState.PRIVATE_EXTENSION
    cost_model = manifest.capabilities["cost.model"]
    assert cost_model.state is CapabilityState.SUPPORTED
    assert "Funding under cash margin remains unsupported" in cost_model.notes
    cash_margin = manifest.capabilities["margin.cash"]
    # The kernel still composes cash settlement; no runtime executes it, and a
    # manifest that kept saying "supported" would promise a path that refuses.
    assert cash_margin.state is CapabilityState.UNSUPPORTED
    assert "exact leverage 1" in cash_margin.notes
    assert "refuses a cash account at construction" in cash_margin.notes
    cross_margin = manifest.capabilities["margin.cross"]
    assert cross_margin.state is CapabilityState.SUPPORTED
    assert "wipes equity to exactly zero" in cross_margin.notes
    assert "account_stopped" in cross_margin.notes
    isolated_margin = manifest.capabilities["margin.isolated"]
    assert isolated_margin.state is CapabilityState.SUPPORTED
    assert "forced closes at the liquidation price" in isolated_margin.notes
    assert "without safe-stop skips" in isolated_margin.notes
    run_artifact = manifest.capabilities["report.run_artifact"]
    assert run_artifact.state is CapabilityState.SUPPORTED
    assert "RunArtifact" in run_artifact.notes
    assert "Release workflows remain later work" in run_artifact.notes
    seeded = manifest.capabilities["randomness.seeded"]
    assert seeded.state is CapabilityState.SUPPORTED
    assert "explicit seed" in seeded.notes
    calendar = manifest.capabilities["calendar.trading"]
    for calendar_id in ("always_open", "us_rth", "nyse_rth", "cme_globex", "off_us_rth"):
        assert calendar_id in calendar.notes
    assert "Every profile is executed" in calendar.notes
    assert "filtering candles into the calendar at load time" in calendar.notes


def test_the_public_docs_match_the_capability_states_they_qualify() -> None:
    repository = Path(__file__).resolve().parents[1]
    document = (repository / "docs" / "backtest-engine.md").read_text(encoding="utf-8")
    strategy_contract = (repository / "docs" / "strategy-contract.md").read_text(encoding="utf-8")
    rows = {}
    for line in document.splitlines():
        if not line.startswith("| `"):
            continue
        capability_id, state, qualification = [cell.strip() for cell in line.strip("|").split("|")]
        rows[capability_id.strip("`")] = (state.strip("`"), qualification)

    payload = _bundled_payload()["capabilities"]
    expected_qualifications = {
        "strategy.callback.lifecycle": "`bot_start` only",
        "margin.cash": "no executable path resolves a cash liquidation",
        "calendar.trading": "five profiles, load-time interval-overlap filtering",
        "cost.model": "market entry and exit fills only",
    }
    for capability_id, qualification in expected_qualifications.items():
        assert rows[capability_id] == (payload[capability_id]["state"], qualification)
    configuration = (repository / "docs" / "config-and-account.md").read_text(encoding="utf-8")
    assert "Candles are filtered into the declared profile at load time" in configuration
    assert "Proportional cost application is owned at" in configuration
    assert "canonical non-symlink strategy tree" in strategy_contract
    assert "Namespace packages;\nfile, directory, helper," in document
    assert "A\ncolliding unsupported local candidate never falls through" in document


def test_manifest_rejects_an_unknown_state():
    from ohlryn.strategy.capabilities import ManifestValidationError, validate_capability_manifest

    payload = _bundled_payload()
    payload["capabilities"]["strategy.contract"]["state"] = "planned"

    with pytest.raises(ManifestValidationError, match="planned"):
        validate_capability_manifest(payload)


@pytest.mark.parametrize("invalid_version", [True, 1.0])
def test_manifest_requires_integer_schema_version(invalid_version):
    from ohlryn.strategy.capabilities import ManifestValidationError, validate_capability_manifest

    payload = _bundled_payload()
    payload["schema_version"] = invalid_version

    with pytest.raises(ManifestValidationError, match="schema_version"):
        validate_capability_manifest(payload)


def test_manifest_rejects_unknown_and_missing_capability_ids():
    from ohlryn.strategy.capabilities import ManifestValidationError, validate_capability_manifest

    with_unknown = _bundled_payload()
    with_unknown["capabilities"]["strategy.contrcat"] = with_unknown["capabilities"].pop(
        "strategy.contract"
    )
    with pytest.raises(ManifestValidationError, match="strategy.contrcat"):
        validate_capability_manifest(with_unknown)

    with_missing = _bundled_payload()
    del with_missing["capabilities"]["strategy.contract"]
    with pytest.raises(ManifestValidationError, match="strategy.contract"):
        validate_capability_manifest(with_missing)


def test_preflight_rejects_unknown_and_unavailable_capabilities():
    from ohlryn.strategy.capabilities import (
        UnavailableCapabilityError,
        UnknownCapabilityError,
        require_capabilities,
    )

    with pytest.raises(UnknownCapabilityError, match="strategy.unknown"):
        require_capabilities(["strategy.unknown"])
    with pytest.raises(UnavailableCapabilityError, match="strategy.filters.*unsupported"):
        require_capabilities(["strategy.filters"])


def test_strategy_preflight_detects_required_and_overridden_callbacks():
    from ohlryn.strategy import IStrategy
    from ohlryn.strategy.capabilities import capabilities_for_strategy_type

    class redacted_22519de132dfa21e(IStrategy):
        position_adjustment_enable = True

        async def calculate_indicators(self, pair, dataframe):
            return dataframe

        async def calculate_entry_trend(self, pair, dataframe):
            return dataframe

        async def calculate_exit_trend(self, pair, dataframe):
            return dataframe

        async def grid_entries(self, current_time, pair):
            return []

    assert capabilities_for_strategy_type(redacted_22519de132dfa21e) == frozenset(
        {
            "strategy.contract",
            "strategy.callback.signals",
            "strategy.callback.position_adjustment",
            "strategy.callback.grid",
        }
    )


def test_strategy_preflight_rejects_unknown_explicit_capability():
    from ohlryn.strategy import IStrategy
    from ohlryn.strategy.capabilities import UnknownCapabilityError, preflight_strategy

    class Strategy(IStrategy):
        required_capabilities = frozenset({"private.guess"})

        async def calculate_indicators(self, pair, dataframe):
            return dataframe

        async def calculate_entry_trend(self, pair, dataframe):
            return dataframe

        async def calculate_exit_trend(self, pair, dataframe):
            return dataframe

    with pytest.raises(UnknownCapabilityError, match="private.guess"):
        preflight_strategy(Strategy)


def test_instance_preflight_rejects_non_empty_legacy_filters_first():
    from ohlryn.strategy import IStrategy
    from ohlryn.strategy.capabilities import UnavailableCapabilityError, preflight_strategy

    class Strategy(IStrategy):
        async def calculate_indicators(self, pair, dataframe):
            return dataframe

        async def calculate_entry_trend(self, pair, dataframe):
            return dataframe

        async def calculate_exit_trend(self, pair, dataframe):
            return dataframe

    strategy = Strategy("1h", object(), object(), object(), filters=[("legacy", "long_enter")])

    with pytest.raises(UnavailableCapabilityError, match="strategy.filters"):
        preflight_strategy(strategy)


def test_instance_preflight_includes_constructor_required_capabilities():
    from ohlryn.strategy import IStrategy
    from ohlryn.strategy.capabilities import UnavailableCapabilityError, preflight_strategy

    class Strategy(IStrategy):
        async def calculate_indicators(self, pair, dataframe):
            return dataframe

        async def calculate_entry_trend(self, pair, dataframe):
            return dataframe

        async def calculate_exit_trend(self, pair, dataframe):
            return dataframe

    strategy = Strategy("1h", object(), object(), object())
    strategy.required_capabilities = frozenset({"strategy.callback.orders"})

    with pytest.raises(UnavailableCapabilityError, match="strategy.callback.orders"):
        preflight_strategy(strategy)


def test_a_retired_callback_is_detected_on_a_base_the_strategy_inherits():
    # The shape this guard is for: source written against the older contract
    # keeps the name on a base, and the strategy that runs declares only its
    # signals. Asking what the class itself defines would see nothing.
    from ohlryn.strategy import IStrategy
    from ohlryn.strategy.capabilities import capabilities_for_strategy_type

    class FilteringBase(IStrategy):
        async def apply_filters(self, pair, dataframe):
            return dataframe

    class Strategy(FilteringBase):
        async def calculate_indicators(self, pair, dataframe):
            return dataframe

        async def calculate_entry_trend(self, pair, dataframe):
            return dataframe

        async def calculate_exit_trend(self, pair, dataframe):
            return dataframe

    assert "strategy.filters" in capabilities_for_strategy_type(Strategy)


def test_preflight_refuses_a_strategy_written_against_a_retired_callback():
    # Dropping the callback from the contract is what makes this necessary: the
    # name no longer resolves to anything the run calls, so a class still
    # defining it would be run with that code never reached.
    from ohlryn.strategy import IStrategy
    from ohlryn.strategy.capabilities import UnavailableCapabilityError, preflight_strategy

    class FilteringStrategy(IStrategy):
        async def calculate_indicators(self, pair, dataframe):
            return dataframe

        async def calculate_entry_trend(self, pair, dataframe):
            return dataframe

        async def calculate_exit_trend(self, pair, dataframe):
            return dataframe

        async def apply_filters(self, pair, dataframe):
            return dataframe

    with pytest.raises(UnavailableCapabilityError, match="strategy.filters"):
        preflight_strategy(FilteringStrategy)


def test_instance_preflight_sees_a_retired_callback_bound_at_construction():
    from ohlryn.strategy import IStrategy
    from ohlryn.strategy.capabilities import UnavailableCapabilityError, preflight_strategy

    class Strategy(IStrategy):
        async def calculate_indicators(self, pair, dataframe):
            return dataframe

        async def calculate_entry_trend(self, pair, dataframe):
            return dataframe

        async def calculate_exit_trend(self, pair, dataframe):
            return dataframe

    strategy = Strategy("1h", object(), object(), object())
    strategy.apply_filters = lambda pair, dataframe: dataframe

    with pytest.raises(UnavailableCapabilityError, match="strategy.filters"):
        preflight_strategy(strategy)

"""Machine-readable capability contract."""

import json
from importlib.resources import files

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
    assert manifest.state_for("backtest.event_driven") is CapabilityState.UNSUPPORTED
    assert manifest.state_for("wfa.fitness.ess") is CapabilityState.PRIVATE_EXTENSION
    cost_model = manifest.capabilities["cost.model"]
    assert cost_model.state is CapabilityState.UNSUPPORTED
    assert "accounting kernel" in cost_model.notes
    assert "engine settlement" in cost_model.notes
    for capability_id in ("margin.cash", "margin.cross", "margin.isolated"):
        margin = manifest.capabilities[capability_id]
        assert margin.state is CapabilityState.UNSUPPORTED
        assert "risk kernel" in margin.notes
        assert "engine" in margin.notes
    run_artifact = manifest.capabilities["report.run_artifact"]
    assert run_artifact.state is CapabilityState.UNSUPPORTED
    assert "RunArtifact" in run_artifact.notes
    assert "engine" in run_artifact.notes
    seeded = manifest.capabilities["randomness.seeded"]
    assert seeded.state is CapabilityState.UNSUPPORTED
    assert "seed resolver" in seeded.notes
    assert "engine wiring" in seeded.notes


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
    with pytest.raises(UnavailableCapabilityError, match="backtest.event_driven.*unsupported"):
        require_capabilities(["backtest.event_driven"])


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

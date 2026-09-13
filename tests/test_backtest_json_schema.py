"""Published JSON Schema authoring contract for backtest inputs."""

from __future__ import annotations

import copy
import json
from importlib.resources import files
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry
from referencing.jsonschema import DRAFT202012

from ohlryn.config import SpecValidationError, compose_backtest_spec, load_backtest_spec

SCHEMA_BASE_URI = "https://ohlryn.github.io/ohlryn/schemas/backtest/v1/"
SCHEMA_FILENAMES = (
    "common.schema.json",
    "complete-config.schema.json",
    "profile.schema.json",
    "strategy-config.schema.json",
)
FIXTURE_ROOT = Path(__file__).parent / "fixtures" / "backtest_schema"
SURFACE_SCHEMAS = {
    "complete": "complete-config.schema.json",
    "profile": "profile.schema.json",
    "strategy": "strategy-config.schema.json",
}


def _schema_resource(filename: str):
    return files("ohlryn").joinpath("schemas", "backtest", "v1", filename)


def _load_schema(filename: str) -> dict[str, object]:
    value = json.loads(_schema_resource(filename).read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def _offline_registry() -> Registry:
    resources = []
    for filename in SCHEMA_FILENAMES:
        schema = _load_schema(filename)
        resources.append((schema["$id"], DRAFT202012.create_resource(schema)))
    return Registry().with_resources(resources)


def _walk_refs(value: object):
    if isinstance(value, dict):
        if "$ref" in value:
            yield value["$ref"]
        for item in value.values():
            yield from _walk_refs(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_refs(item)


def _runtime_accepts(surface: str, payload: dict[str, object]) -> bool:
    profile = (FIXTURE_ROOT / "valid" / "profile.json").read_text(encoding="utf-8")
    neutral_strategy = json.dumps(
        {"schema_version": 1, "strategy": {"instruments": ["BTC/USDT:USDT"]}}
    )
    text = json.dumps(payload)
    try:
        if surface == "complete":
            load_backtest_spec(text)
        elif surface == "profile":
            compose_backtest_spec(text, [neutral_strategy])
        elif surface == "strategy":
            compose_backtest_spec(profile, [text])
        else:
            raise AssertionError(f"unknown fixture surface: {surface}")
    except SpecValidationError:
        return False
    return True


def test_published_v1_schemas_are_valid_draft_2020_12_resources() -> None:
    for filename in SCHEMA_FILENAMES:
        schema = _load_schema(filename)
        assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
        assert schema["$id"] == f"{SCHEMA_BASE_URI}{filename}"
        Draft202012Validator.check_schema(schema)

    registry = _offline_registry()
    for filename in SCHEMA_FILENAMES:
        assert registry.contents(f"{SCHEMA_BASE_URI}{filename}") == _load_schema(filename)


def test_schema_roots_match_the_exact_config_authoring_surfaces() -> None:
    common = _load_schema("common.schema.json")
    profile_fields = common["$defs"]["profileFields"]
    profile_names = {
        "schema_version",
        "account",
        "cost_model",
        "execution_policy",
        "mark_policy",
        "liquidation_policy",
        "data",
        "workspace",
    }
    assert set(profile_fields["properties"]) == profile_names
    # ``execution_policy`` is not required: it has one legal event order, so
    # demanding it made an author type a word they could not choose.
    assert set(profile_fields["required"]) == profile_names - {
        "data",
        "workspace",
        "execution_policy",
    }

    complete = _load_schema("complete-config.schema.json")
    assert complete["unevaluatedProperties"] is False
    assert complete["allOf"][1]["required"] == ["strategies"]
    assert set(complete["allOf"][1]["properties"]) == {"strategies"}

    profile = _load_schema("profile.schema.json")
    assert profile["unevaluatedProperties"] is False
    strategy = _load_schema("strategy-config.schema.json")
    assert set(strategy["properties"]) == {"schema_version", "strategy"}
    assert set(strategy["required"]) == {"schema_version", "strategy"}
    assert strategy["additionalProperties"] is False

    for definition in (
        "margin",
        "fxRate",
        "fxConversion",
        "account",
        "instrument",
        "signedCostComponent",
        "costModel",
        "executionPolicy",
    ):
        assert common["$defs"][definition]["additionalProperties"] is False
    for definition in ("strategyPayload", "jsonObject"):
        assert common["$defs"][definition]["additionalProperties"] is True
    # fundingCost/markPolicy/liquidationPolicy each also accept a scalar
    # shorthand, so the closed object shape lives on their anyOf's object
    # branch rather than on the definition itself.
    assert common["$defs"]["fundingCost"]["anyOf"][0]["additionalProperties"] is False
    assert common["$defs"]["fundingCost"]["anyOf"][1]["type"] == "boolean"
    assert common["$defs"]["markPolicy"]["anyOf"][0]["additionalProperties"] is False
    assert common["$defs"]["liquidationPolicy"]["anyOf"][0]["additionalProperties"] is False

    instrument = common["$defs"]["instrument"]
    assert set(instrument["required"]) == {
        "id",
        "currency",
        "settlement_currency",
        "type",
    }
    # A contract multiplier is declared only by an instrument that has one. No
    # supported venue publishes it, so requiring it would make every document
    # assert a contract convention it was never told about.
    assert instrument["properties"]["multiplier"]["type"] == ["number", "null"]
    assert set(instrument["properties"]) == set(instrument["required"]) | {"multiplier"}
    assert common["$defs"]["calendar"] == {
        "enum": ["always_open", "us_rth", "nyse_rth", "cme_globex", "off_us_rth"]
    }

    margin = common["$defs"]["margin"]
    assert margin["required"] == ["policy"]
    assert set(margin["properties"]) == {"policy", "max_leverage", "short_enabled"}


def test_schema_and_runtime_accept_open_margin_permissions_by_default() -> None:
    payload = json.loads((FIXTURE_ROOT / "valid" / "complete.json").read_text(encoding="utf-8"))
    payload["account"]["margin"] = {"policy": "cross"}
    payload["liquidation_policy"]["maintenance_margin_rate"] = 0.01
    validator = Draft202012Validator(
        _load_schema("complete-config.schema.json"), registry=_offline_registry()
    )

    assert validator.is_valid(payload)
    assert _runtime_accepts("complete", payload)


@pytest.mark.parametrize(
    ("policy", "field"),
    [("cash", "max_leverage"), ("cross", "short_enabled")],
)
def test_schema_and_runtime_reject_explicit_null_permissions(policy: str, field: str) -> None:
    payload = json.loads((FIXTURE_ROOT / "valid" / "complete.json").read_text(encoding="utf-8"))
    payload["account"]["margin"]["policy"] = policy
    payload["account"]["margin"][field] = None
    if policy == "cross":
        payload["liquidation_policy"]["maintenance_margin_rate"] = 0.01
    validator = Draft202012Validator(
        _load_schema("complete-config.schema.json"), registry=_offline_registry()
    )

    assert not validator.is_valid(payload)
    assert not _runtime_accepts("complete", payload)


@pytest.mark.parametrize(
    ("field", "value"),
    [("leverage", 3), ("naked_short_enabled", False)],
)
def test_schema_and_runtime_reject_removed_margin_permission_names(
    field: str, value: object
) -> None:
    payload = json.loads((FIXTURE_ROOT / "valid" / "complete.json").read_text(encoding="utf-8"))
    payload["account"]["margin"] = {"policy": "cross", field: value}
    payload["liquidation_policy"]["maintenance_margin_rate"] = 0.01
    validator = Draft202012Validator(
        _load_schema("complete-config.schema.json"), registry=_offline_registry()
    )

    assert not validator.is_valid(payload)
    assert not _runtime_accepts("complete", payload)


def test_entry_schemas_resolve_only_from_the_offline_relative_ref_registry() -> None:
    registry = _offline_registry()
    for filename in SCHEMA_FILENAMES:
        refs = list(_walk_refs(_load_schema(filename)))
        assert all(isinstance(ref, str) and "://" not in ref for ref in refs)

    for filename in SURFACE_SCHEMAS.values():
        schema = _load_schema(filename)
        assert list(Draft202012Validator(schema, registry=registry).iter_errors({}))


def test_fixture_manifest_records_schema_and_runtime_validation_boundaries() -> None:
    manifest = json.loads((FIXTURE_ROOT / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 1
    assert {entry["surface"] for entry in manifest["fixtures"]} == set(SURFACE_SCHEMAS)
    assert any(
        entry["schema_valid"] and not entry["runtime_valid"] for entry in manifest["fixtures"]
    )
    assert any(not entry["schema_valid"] for entry in manifest["fixtures"])

    registry = _offline_registry()
    validators = {
        surface: Draft202012Validator(_load_schema(filename), registry=registry)
        for surface, filename in SURFACE_SCHEMAS.items()
    }
    for entry in manifest["fixtures"]:
        assert set(entry) == {"file", "surface", "schema_valid", "runtime_valid", "reason"}
        assert isinstance(entry["reason"], str) and entry["reason"].strip()
        payload = json.loads((FIXTURE_ROOT / entry["file"]).read_text(encoding="utf-8"))
        schema_valid = not list(validators[entry["surface"]].iter_errors(payload))
        assert schema_valid is entry["schema_valid"], entry["file"]
        assert _runtime_accepts(entry["surface"], payload) is entry["runtime_valid"], entry["file"]


def _mutate_runtime_policy_case(payload: dict[str, object], case: str) -> None:
    margin = payload["account"]["margin"]
    costs = payload["cost_model"]
    match case:
        case "cash-leverage":
            margin["max_leverage"] = 2
        case "cross-zero-maintenance":
            margin["policy"] = "cross"
            payload["liquidation_policy"]["maintenance_margin_rate"] = 0
        case "isolated-netting":
            margin["policy"] = "isolated"
            payload["mark_policy"]["policy"] = "underlying_netting"
            payload["liquidation_policy"]["maintenance_margin_rate"] = 0.01
        case "commission-model":
            costs["commission"]["model"] = "fixed_rate"
        case "disabled-rate":
            costs["funding"]["rate"] = 0.001
        case "negative-slippage":
            costs["slippage"]["rate"] = -0.001
        case "funding-model":
            costs["funding"].update({"enabled": True, "model": "proportional", "rate": 0.001})
        case _:
            raise AssertionError(f"unknown policy case: {case}")


@pytest.mark.parametrize(
    "case",
    [
        "cash-leverage",
        "cross-zero-maintenance",
        "isolated-netting",
        "commission-model",
        "disabled-rate",
        "negative-slippage",
        "funding-model",
    ],
)
def test_schema_matches_expressible_runtime_margin_cost_and_risk_policy(case: str) -> None:
    payload = json.loads((FIXTURE_ROOT / "valid" / "complete.json").read_text(encoding="utf-8"))
    _mutate_runtime_policy_case(payload, case)
    validator = Draft202012Validator(
        _load_schema("complete-config.schema.json"), registry=_offline_registry()
    )
    assert not validator.is_valid(payload)
    assert not _runtime_accepts("complete", payload)


def test_schema_accepts_the_runtime_isolated_policy_combination() -> None:
    payload = json.loads((FIXTURE_ROOT / "valid" / "complete.json").read_text(encoding="utf-8"))
    isolated = copy.deepcopy(payload)
    isolated["account"]["margin"].update(
        {
            "policy": "isolated",
            "max_leverage": 3,
            "short_enabled": True,
        }
    )
    isolated["liquidation_policy"]["maintenance_margin_rate"] = 0.01
    validator = Draft202012Validator(
        _load_schema("complete-config.schema.json"), registry=_offline_registry()
    )
    assert validator.is_valid(isolated)
    assert _runtime_accepts("complete", isolated)


@pytest.mark.parametrize(
    ("surface", "fixture"),
    [("complete", "complete.json"), ("profile", "profile.json")],
)
def test_schema_and_runtime_accept_explicit_null_fx_conversion(surface: str, fixture: str) -> None:
    payload = json.loads((FIXTURE_ROOT / "valid" / fixture).read_text(encoding="utf-8"))
    payload["account"]["fx_conversion"] = None
    validator = Draft202012Validator(
        _load_schema(SURFACE_SCHEMAS[surface]), registry=_offline_registry()
    )
    assert validator.is_valid(payload)
    assert _runtime_accepts(surface, payload)


def test_schema_documentation_names_all_three_surfaces_and_runtime_only_checks() -> None:
    documentation = (Path(__file__).parents[1] / "docs" / "backtest-config-schema.md").read_text(
        encoding="utf-8"
    )
    normalized = " ".join(documentation.split())
    for fact in (
        "complete-config.schema.json",
        "profile.schema.json",
        "strategy-config.schema.json",
        "importlib.resources",
        "JSONC",
        "1.0",
        "duplicate",
        "non-finite",
        "registry ID",
        "cross-strategy metadata agreement",
        "FX route",
        "composition order",
        "fingerprint",
    ):
        assert fact in documentation
    assert "Complete config" in documentation
    assert "Profile config" in documentation
    assert "Strategy config" in documentation
    assert "Profile config plus one or more ordered Strategy config files" in documentation
    assert "Repeated strategy config" not in documentation
    assert "Edit-time authoring lane" in documentation
    assert "Authoritative runtime lane" in documentation
    assert "install a compatible JSON Schema validator" in normalized

    offline_section = documentation.split("## Offline validation example", 1)[1].split("\n## ", 1)[
        0
    ]
    example = offline_section.split("```python", 1)[1].split("```", 1)[0]
    assert "..." not in example
    exec(compile(example, "docs/backtest-config-schema.md", "exec"), {})


def test_the_published_schema_closes_the_instrument_type_vocabulary():
    """The document surface refuses a type the runtime records but never reads.

    Closing it in the schema and not only in the runtime is what makes an
    authoring tool reject `perp` before a run is ever assembled.
    """

    validator = Draft202012Validator(
        _load_schema("complete-config.schema.json"), registry=_offline_registry()
    )
    document = json.loads((FIXTURE_ROOT / "valid" / "complete.json").read_text(encoding="utf-8"))
    assert validator.is_valid(document)

    document["strategies"][0]["instruments"][0]["type"] = "perp"

    assert not validator.is_valid(document)

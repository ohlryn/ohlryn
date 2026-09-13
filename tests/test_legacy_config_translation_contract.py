"""Test-only contract for private legacy-config translation adapters."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import unicodedata
from collections.abc import Mapping, Sequence
from importlib.resources import files
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, ValidationError
from referencing import Registry
from referencing.jsonschema import DRAFT202012

from ohlryn.config import (
    MAX_INTEGER_DIGITS,
    SpecValidationError,
    compose_backtest_spec,
    load_backtest_spec,
)

REPOSITORY = Path(__file__).parents[1]
CONTRACT_ROOT = Path(__file__).parent / "fixtures" / "legacy_config_translation"
CONTRACT_PATH = CONTRACT_ROOT / "contract.json"
CASES_PATH = CONTRACT_ROOT / "cases.json"
DOCUMENTATION_PATH = REPOSITORY / "spec" / "legacy-config-translation-contract.md"
TEST_CONTRACT_SCHEMA_PATH = CONTRACT_ROOT / "test-contract.schema.json"
SCHEMA_NAMES = (
    "common.schema.json",
    "complete-config.schema.json",
    "profile.schema.json",
    "strategy-config.schema.json",
)
DISPOSITIONS = {
    "map",
    "strategy-payload",
    "target-promotion",
    "explicit-context",
    "private",
    "reject",
}
RAW_TOP_LEVEL_NAMES = {
    "apply_funding_fee",
    "capital_weight",
    "commission_rate",
    "config",
    "custom_leverage",
    "end_date",
    "exchange",
    "filters",
    "informative_timeframes",
    "initial_capital",
    "is_end",
    "is_start",
    "limit_capital_usdt",
    "live_data",
    "maintenance_margin_rate",
    "margin_mode",
    "market_type",
    "n_seconds_before_close",
    "oos_end",
    "oos_start",
    "pair_params",
    "pair_universe",
    "pairs",
    "param_grid",
    "param_schedule",
    "param_schedule_file",
    "portfolio_margin",
    "risk_manager",
    "rth_only",
    "session",
    "slippage_rate",
    "start_date",
    "stoploss_on_exchange",
    "strategies",
    "strategy_name",
    "strategy_params",
    "strategy_path",
    "timeframe",
    "wfa",
}
RAW_REFERENCE_HEAD = "06b916383a292bd733826d2df4c56f924d6db4cb"
RAW_SORTED_NAMES_SHA256 = "6e4b8812736fc6e8edfcfe1a15b0b7e55318251a4316360f7c3fa99b0127d922"
CANONICAL_MAX_INTEGER_ABS = 10**MAX_INTEGER_DIGITS - 1
PRIVATE_NESTED_SCHEDULE_KEYS = frozenset({"param_schedule", "param_schedule_file"})


class TranslationFailure(Exception):
    """Safe test-only failure record; source values never enter the message."""

    def __init__(self, category: str, path: str, source_id: str | None = None) -> None:
        self.category = category
        self.path = path
        self.source_id = source_id
        super().__init__(category)

    def record(self) -> dict[str, object]:
        return {"category": self.category, "path": self.path, "source_id": self.source_id}


def _load_json(path: Path) -> dict[str, object]:
    value = _strict_load_json(path.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def _strict_load_json(text: str) -> object:
    def reject_constant(value: str) -> None:
        raise ValueError(f"non-finite JSON constant: {value}")

    def finite_float(value: str) -> float:
        parsed = float(value)
        if not math.isfinite(parsed):
            raise ValueError("non-finite JSON number")
        return parsed

    def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key: {key}")
            result[key] = value
        return result

    value = json.loads(
        text,
        object_pairs_hook=unique_object,
        parse_constant=reject_constant,
        parse_float=finite_float,
    )
    _require_utf8_json(value)
    return value


def _require_utf8_json(value: object) -> None:
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, list):
        for item in value:
            _require_utf8_json(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            key.encode("utf-8")
            _require_utf8_json(item)


def _schema_registry() -> tuple[dict[str, dict[str, object]], Registry]:
    schema_root = files("ohlryn").joinpath("schemas", "backtest", "v1")
    schemas = {
        name: json.loads(schema_root.joinpath(name).read_text(encoding="utf-8"))
        for name in SCHEMA_NAMES
    }
    registry = Registry().with_resources(
        (schema["$id"], DRAFT202012.create_resource(schema)) for schema in schemas.values()
    )
    return schemas, registry


def _test_contract_validator() -> Draft202012Validator:
    schema = _load_json(TEST_CONTRACT_SCHEMA_PATH)
    _, registry = _schema_registry()
    return Draft202012Validator(schema, registry=registry)


def _require_exact_integer_version(value: object, path: str) -> None:
    if type(value) is not int:
        raise ValueError(f"{path} must be exact integer 1")


def _validate_test_document(value: object) -> None:
    _test_contract_validator().validate(value)
    if isinstance(value, dict):
        for field in ("contract_schema_version", "case_schema_version", "contract_version"):
            if field in value and type(value[field]) is not int:
                raise ValueError(f"{field} must be exact integer 1")
        for index, version in enumerate(value.get("supported_contract_versions", [])):
            _require_exact_integer_version(version, f"supported_contract_versions[{index}]")
        if "error_categories" in value:
            cases = _load_json(CASES_PATH)
            expected_categories = {
                case["expected_error"]["category"] for case in cases["failure_cases"]
            }
            if set(value["error_categories"]) != expected_categories:
                raise ValueError("contract and fixture error categories must match")
        if "contract_version" in value:
            _validate_envelope_stable_keys(value)
        if "base_envelope" in value:
            _require_exact_integer_version(
                value["base_envelope"]["contract_version"],
                "base_envelope.contract_version",
            )
            for name, output in value["expected_outputs"].items():
                _require_exact_integer_version(
                    output["schema_version"],
                    f"expected_outputs.{name}.schema_version",
                )
            _validate_envelope_stable_keys(value["base_envelope"])
            allowed_categories = set(_load_json(CONTRACT_PATH)["error_categories"])
            expected_categories = {
                case["expected_error"]["category"] for case in value["failure_cases"]
            }
            if expected_categories != allowed_categories:
                raise ValueError("contract and fixture error categories must match")
            for case in value["failure_cases"]:
                source_id = case["expected_error"]["source_id"]
                if source_id is not None and not _is_stable_source_id(source_id):
                    raise ValueError("expected error source_id must be a stable source_id")


def _validate_envelope_stable_keys(envelope: Mapping[str, object]) -> None:
    for record in envelope["strategy_records"]:
        if not _is_stable_source_id(record["source_id"]):
            raise ValueError("strategy record source_id must be a stable source_id")
    for field in ("strategy_instruments", "strategy_markets", "strategy_source_fields"):
        for key in envelope["adapter_context"][field]:
            if not _is_stable_source_id(key):
                raise ValueError(f"{field} key must be a stable source_id")
    profile_fields = envelope["adapter_context"]["profile_source_fields"]
    if profile_fields != sorted(set(profile_fields)):
        raise ValueError("profile_source_fields must be sorted and unique")
    for source_id, fields in envelope["adapter_context"]["strategy_source_fields"].items():
        if fields != sorted(set(fields)):
            raise ValueError(f"strategy_source_fields for {source_id} must be sorted and unique")


def _resolved_expected_output(value: Mapping[str, object]) -> dict[str, object]:
    """Project the translator's authored output into ohlryn's resolved shape.

    ``load_backtest_spec`` folds each strategy's own ``instruments`` into one
    deduplicated top-level registry and replaces the strategy's authored
    ``instruments`` with the resolved ``instrument_ids`` -- the same
    resolution ``ohlryn.config._resolve_strategy_instruments`` performs. This
    mirrors that so the canonical snapshot can be compared directly.
    """

    expected = copy.deepcopy(dict(value))
    expected["calendar"] = {
        "id": "always_open",
        "kind": "always_open",
        "version": "1",
        "timezone": "UTC",
    }
    registry: dict[str, dict[str, object]] = {}
    resolved_strategies = []
    for strategy in expected["strategies"]:
        strategy = dict(strategy)
        declared_instruments = strategy.pop("instruments")
        instrument_ids = []
        for instrument in declared_instruments:
            registry[instrument["id"]] = instrument
            instrument_ids.append(instrument["id"])
        strategy["instrument_ids"] = instrument_ids
        resolved_strategies.append(strategy)
    expected["strategies"] = resolved_strategies
    expected["instruments"] = list(registry.values())
    return expected


def _at_path(root: object, path: Sequence[str | int]) -> object:
    current = root
    for component in path:
        current = current[component]
    return current


def _materialize_case(base: Mapping[str, object], case: Mapping[str, object]) -> dict[str, object]:
    envelope = copy.deepcopy(dict(base))
    for mutation in case["mutations"]:
        path = mutation["path"]
        parent = _at_path(envelope, path[:-1])
        leaf = path[-1]
        if mutation["op"] == "set":
            parent[leaf] = copy.deepcopy(mutation["value"])
        elif mutation["op"] == "delete":
            del parent[leaf]
        else:
            raise AssertionError("fixture mutation op must be set or delete")

    root_key_order = case.get("root_key_order")
    if root_key_order is not None:
        assert set(root_key_order) == set(envelope)
        envelope = {key: envelope[key] for key in root_key_order}
    return envelope


def _materialize_source_id(specification: Mapping[str, object]) -> object:
    encoding = specification["encoding"]
    if encoding in {"literal", "json"}:
        return specification["value"]
    if encoding == "repeat":
        return specification["unit"] * specification["count"]
    if encoding == "surrogate":
        return chr(int(specification["codepoint"], 16))
    raise AssertionError("unknown source-id fixture encoding")


def _replace_single_source_id(envelope: dict[str, object], source_id: object) -> None:
    old_source_id = envelope["strategy_records"][0]["source_id"]
    envelope["strategy_records"][0]["source_id"] = source_id
    for field in ("strategy_instruments", "strategy_markets", "strategy_source_fields"):
        bindings = envelope["adapter_context"][field]
        bindings[source_id] = bindings.pop(old_source_id)


def _normalize_integral_floats_recursively(value: object) -> object:
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, list):
        return [_normalize_integral_floats_recursively(item) for item in value]
    if isinstance(value, dict):
        return {key: _normalize_integral_floats_recursively(item) for key, item in value.items()}
    return copy.deepcopy(value)


def _is_bounded_finite_number(value: object) -> bool:
    """Accept JSON-style numbers without coercing hostile integers to floats."""

    if type(value) is int:
        return abs(value) <= CANONICAL_MAX_INTEGER_ABS
    if type(value) is float:
        return math.isfinite(value)
    return False


def _project_raw_semantics_test_only(
    base_envelope: Mapping[str, object],
    raw_input: Mapping[str, object],
    contract: Mapping[str, object],
) -> dict[str, object]:
    """Project audited legacy fields without becoming a runtime legacy loader."""

    semantics = {entry["name"]: entry for entry in contract["raw_top_level_semantics"]}
    unknown = sorted(set(raw_input) - set(semantics))
    if unknown:
        _fail("unknown_root", f"$.raw.{unknown[0]}")

    source_id = base_envelope["strategy_records"][0]["source_id"]
    envelope = copy.deepcopy(dict(base_envelope))
    profile = envelope["profile"]
    payload = envelope["strategy_records"][0]["payload"]
    adapter_context = envelope["adapter_context"]

    unsupported_explicit_context = {
        "pair_universe",
        "market_type",
        "portfolio_margin",
        "rth_only",
        "session",
    }
    for name in sorted(raw_input):
        disposition = semantics[name]["disposition"]
        if disposition == "private":
            _fail("private_boundary", f"$.raw.{name}", source_id)
        if disposition == "reject":
            _fail("ownership_conflict", f"$.raw.{name}", source_id)
        if name in unsupported_explicit_context:
            _fail("unsupported_heterogeneity", f"$.raw.{name}", source_id)

    direct_profile_targets = {"initial_capital": ("account", "initial_cash")}
    for name, target_path in direct_profile_targets.items():
        if name not in raw_input:
            continue
        value = raw_input[name]
        if not _is_bounded_finite_number(value) or value < 0:
            _fail("invalid_record", f"$.raw.{name}", source_id)
        target = profile
        for component in target_path[:-1]:
            target = target[component]
        target[target_path[-1]] = copy.deepcopy(value)

    for name, component_name in (
        ("commission_rate", "commission"),
        ("slippage_rate", "slippage"),
    ):
        if name not in raw_input:
            continue
        rate = raw_input[name]
        if not _is_bounded_finite_number(rate) or (name == "slippage_rate" and rate < 0):
            _fail("invalid_record", f"$.raw.{name}", source_id)
        profile["cost_model"][component_name] = {
            "enabled": rate != 0,
            "model": "proportional" if rate != 0 else "none",
            "rate": copy.deepcopy(rate) if rate != 0 else 0,
        }

    if "apply_funding_fee" in raw_input:
        enabled = raw_input["apply_funding_fee"]
        if type(enabled) is not bool:
            _fail("invalid_record", "$.raw.apply_funding_fee", source_id)
        profile["cost_model"]["funding"] = {"enabled": enabled}

    if "margin_mode" in raw_input:
        margin_mode = raw_input["margin_mode"]
        if margin_mode not in {"cash", "cross", "isolated"}:
            _fail("invalid_record", "$.raw.margin_mode", source_id)
        profile["account"]["margin"] = {
            "policy": margin_mode,
            "max_leverage": 1,
            "short_enabled": False,
        }
        if margin_mode == "cash":
            profile["liquidation_policy"]["maintenance_margin_rate"] = 0
        adapter_context["profile_field_origins"]["account.margin"] = "legacy-translation"
    if "maintenance_margin_rate" in raw_input:
        rate = raw_input["maintenance_margin_rate"]
        if not _is_bounded_finite_number(rate) or rate < 0 or rate >= 1:
            _fail("invalid_record", "$.raw.maintenance_margin_rate", source_id)
        profile["liquidation_policy"]["maintenance_margin_rate"] = copy.deepcopy(rate)
        adapter_context["profile_field_origins"]["liquidation_policy"] = "legacy-translation"

    direct_payload_fields = {
        "strategy_name",
        "strategy_params",
        "pair_params",
        "filters",
        "capital_weight",
    }
    for name in sorted(direct_payload_fields & set(raw_input)):
        payload[name] = copy.deepcopy(raw_input[name])
    if "informative_timeframes" in raw_input:
        payload["data_requirements"] = {
            "informative_timeframes": copy.deepcopy(raw_input["informative_timeframes"])
        }
    if "custom_leverage" in raw_input:
        strategy_params = payload.setdefault("strategy_params", {})
        if not isinstance(strategy_params, dict):
            _fail("invalid_record", "$.raw.strategy_params", source_id)
        strategy_params.setdefault("custom_leverage", raw_input["custom_leverage"])
    strategy_params = payload.get("strategy_params")
    if isinstance(strategy_params, dict) and "custom_leverage" in strategy_params:
        strategy_params["custom_leverage"] = _normalize_integral_floats_recursively(
            strategy_params["custom_leverage"]
        )
    if isinstance(strategy_params, dict):
        nested_schedule_keys = sorted(PRIVATE_NESTED_SCHEDULE_KEYS & set(strategy_params))
        if nested_schedule_keys:
            _fail(
                "private_boundary",
                f"$.raw.strategy_params.{nested_schedule_keys[0]}",
                source_id,
            )

    if "timeframe" in raw_input:
        timeframe = copy.deepcopy(raw_input["timeframe"])
        profile["data"]["timeframe"] = timeframe
        adapter_context["strategy_markets"][source_id]["timeframe"] = timeframe
    if "pairs" in raw_input:
        adapter_context["strategy_instruments"][source_id] = copy.deepcopy(raw_input["pairs"])
    profile_fields = {
        "initial_capital",
        "commission_rate",
        "slippage_rate",
        "apply_funding_fee",
        "margin_mode",
        "maintenance_margin_rate",
    }
    current_profile_fields = set(adapter_context["profile_source_fields"])
    adapter_context["profile_source_fields"] = sorted(
        current_profile_fields | (set(raw_input) & profile_fields)
    )
    current_strategy_fields = set(adapter_context["strategy_source_fields"][source_id])
    adapter_context["strategy_source_fields"][source_id] = sorted(
        current_strategy_fields | (set(raw_input) - profile_fields)
    )
    return envelope


def _fail(category: str, path: str, source_id: str | None = None) -> None:
    raise TranslationFailure(category, path, source_id)


def _require_mapping(
    value: object, category: str, path: str, source_id: str | None = None
) -> dict[str, object]:
    if not isinstance(value, dict):
        _fail(category, path, source_id)
    return value


def _reject_unexpected_fields(
    value: Mapping[str, object],
    allowed: set[str],
    path: str,
    source_id: str | None = None,
) -> None:
    unexpected = sorted(set(value) - allowed)
    if unexpected:
        _fail("invalid_record", f"{path}.{unexpected[0]}", source_id)


def _require_fields(
    value: Mapping[str, object],
    required: set[str],
    path: str,
    source_id: str | None = None,
) -> None:
    missing = sorted(required - set(value))
    if missing:
        _fail("missing_required", f"{path}.{missing[0]}", source_id)


def _is_stable_source_id(value: object) -> bool:
    if type(value) is not str or not value or value != value.strip():
        return False
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return len(encoded) <= 4096 and not any(
        unicodedata.category(character) == "Cc" for character in value
    )


def _validate_raw_provenance(
    fields: object,
    *,
    path: str,
    source_id: str | None,
    owner: str,
    contract: Mapping[str, object],
) -> None:
    if not isinstance(fields, list) or (owner == "strategy" and not fields):
        _fail("missing_context", path, source_id)
    if any(type(field) is not str for field in fields):
        _fail("invalid_record", path, source_id)
    if fields != sorted(set(fields)):
        _fail("invalid_record", path, source_id)

    semantics = {
        entry["name"]: entry["disposition"] for entry in contract["raw_top_level_semantics"]
    }
    profile_fields = {
        "initial_capital",
        "commission_rate",
        "slippage_rate",
        "apply_funding_fee",
        "margin_mode",
        "maintenance_margin_rate",
    }
    strategy_fields = {
        name
        for name, disposition in semantics.items()
        if disposition in {"strategy-payload", "target-promotion"}
    } | {"timeframe", "pairs"}
    unsupported_explicit_context = {
        "pair_universe",
        "market_type",
        "portfolio_margin",
        "rth_only",
        "session",
    }
    allowed = profile_fields if owner == "profile" else strategy_fields
    for index, field in enumerate(fields):
        field_path = f"{path}[{index}]"
        disposition = semantics.get(field)
        if disposition is None:
            _fail("invalid_record", field_path, source_id)
        if disposition == "private":
            _fail("private_boundary", field_path, source_id)
        if disposition == "reject":
            _fail("ownership_conflict", field_path, source_id)
        if field in unsupported_explicit_context:
            _fail("unsupported_heterogeneity", field_path, source_id)
        if field not in allowed:
            _fail("ownership_conflict", field_path, source_id)


def _validate_closed_profile(profile: dict[str, object], contract: Mapping[str, object]) -> None:
    profile_fields = set(contract["profile_owned_fields"])
    _reject_unexpected_fields(profile, profile_fields, "$.profile")
    _require_fields(profile, profile_fields, "$.profile")

    account = _require_mapping(profile["account"], "invalid_record", "$.profile.account")
    _reject_unexpected_fields(
        account,
        {"settlement_currency", "initial_cash", "initial_capital", "margin", "fx_conversion"},
        "$.profile.account",
    )
    _require_fields(
        account, {"settlement_currency", "margin", "fx_conversion"}, "$.profile.account"
    )
    margin = _require_mapping(account["margin"], "invalid_record", "$.profile.account.margin")
    margin_fields = {"policy", "max_leverage", "short_enabled"}
    _reject_unexpected_fields(margin, margin_fields, "$.profile.account.margin")
    _require_fields(margin, margin_fields, "$.profile.account.margin")
    fx_conversion = account["fx_conversion"]
    if fx_conversion is not None:
        fx = _require_mapping(fx_conversion, "invalid_record", "$.profile.account.fx_conversion")
        fx_fields = {"model", "rates"}
        _reject_unexpected_fields(fx, fx_fields, "$.profile.account.fx_conversion")
        _require_fields(fx, fx_fields, "$.profile.account.fx_conversion")
        rates = fx["rates"]
        if not isinstance(rates, list):
            _fail("invalid_record", "$.profile.account.fx_conversion.rates")
        rate_fields = {"from_currency", "to_currency", "series"}
        for index, rate_value in enumerate(rates):
            path = f"$.profile.account.fx_conversion.rates[{index}]"
            rate = _require_mapping(rate_value, "invalid_record", path)
            _reject_unexpected_fields(rate, rate_fields, path)
            _require_fields(rate, rate_fields, path)

    cost_model = _require_mapping(profile["cost_model"], "invalid_record", "$.profile.cost_model")
    cost_fields = {"commission", "slippage", "funding"}
    _reject_unexpected_fields(cost_model, cost_fields, "$.profile.cost_model")
    _require_fields(cost_model, cost_fields, "$.profile.cost_model")
    for component_name in ("commission", "slippage"):
        path = f"$.profile.cost_model.{component_name}"
        component = _require_mapping(cost_model[component_name], "invalid_record", path)
        component_fields = {"enabled", "model", "rate"}
        _reject_unexpected_fields(component, component_fields, path)
        _require_fields(component, component_fields, path)
    funding_path = "$.profile.cost_model.funding"
    funding = _require_mapping(cost_model["funding"], "invalid_record", funding_path)
    _reject_unexpected_fields(funding, {"enabled"}, funding_path)
    _require_fields(funding, {"enabled"}, funding_path)

    calendar = profile["calendar"]
    if not isinstance(calendar, str) or not calendar.strip():
        _fail("invalid_record", "$.profile.calendar")

    typed_profile_fields = {
        "execution_policy": {"event_order"},
        "mark_policy": {"policy"},
        "liquidation_policy": {"maintenance_margin_rate"},
    }
    for field, exact_fields in typed_profile_fields.items():
        path = f"$.profile.{field}"
        record = _require_mapping(profile[field], "invalid_record", path)
        _reject_unexpected_fields(record, exact_fields, path)
        _require_fields(record, exact_fields, path)
    data = _require_mapping(profile["data"], "invalid_record", "$.profile.data")
    if "timeframe" not in data:
        _fail("missing_required", "$.profile.data.timeframe")
    for field in ("timeframe", "start_date", "end_date"):
        if field in data and (
            not isinstance(data[field], str) or not data[field] or not data[field].strip()
        ):
            _fail("invalid_record", f"$.profile.data.{field}")
    for field in ("workspace", "data"):
        _require_mapping(profile[field], "invalid_record", f"$.profile.{field}")

    policy = margin["policy"]
    maintenance_rate = profile["liquidation_policy"]["maintenance_margin_rate"]
    if policy == "cash" and maintenance_rate != 0:
        _fail(
            "invalid_record",
            "$.profile.liquidation_policy.maintenance_margin_rate",
        )


def _translate_test_only(
    envelope: Mapping[str, object], contract: Mapping[str, object]
) -> dict[str, object]:
    """Exercise the contract without creating a runtime adapter or public API."""

    version = envelope.get("contract_version")
    if type(version) is not int or version not in contract["supported_contract_versions"]:
        _fail("invalid_contract", "$.contract_version")

    normalized_fields = set(contract["normalized_envelope_fields"])
    raw_semantics = {
        entry["name"]: entry["disposition"] for entry in contract["raw_top_level_semantics"]
    }
    known_roots = normalized_fields | set(raw_semantics) | set(contract["profile_owned_fields"])
    unknown_roots = sorted(set(envelope) - known_roots)
    if unknown_roots:
        _fail("unknown_root", f"$.{unknown_roots[0]}")
    for name in sorted(set(envelope) - normalized_fields):
        disposition = raw_semantics.get(name, "reject")
        if disposition == "private":
            _fail("private_boundary", f"$.{name}")
        _fail("ownership_conflict", f"$.{name}")

    if "profile" not in envelope:
        _fail("missing_required", "$.profile")
    if "strategy_records" not in envelope:
        _fail("missing_required", "$.strategy_records")
    if "adapter_context" not in envelope:
        _fail("missing_context", "$.adapter_context")

    profile = copy.deepcopy(_require_mapping(envelope["profile"], "invalid_record", "$.profile"))
    _validate_closed_profile(profile, contract)

    account = _require_mapping(profile["account"], "invalid_record", "$.profile.account")
    if "initial_capital" in account and "initial_cash" in account:
        _fail("alias_conflict", "$.profile.account.initial_capital")
    if "initial_capital" in account:
        account["initial_cash"] = account.pop("initial_capital")
    if "initial_cash" not in account:
        _fail("missing_required", "$.profile.account.initial_cash")

    records = envelope["strategy_records"]
    if not isinstance(records, list) or not records:
        _fail("invalid_record", "$.strategy_records")
    source_ids: list[str] = []
    normalized_records: list[tuple[str, dict[str, object]]] = []
    translator_owned_strategy_fields = {"id", "instruments"}
    profile_owned_fields = set(contract["profile_owned_fields"])
    for index, value in enumerate(records):
        path = f"$.strategy_records[{index}]"
        record = _require_mapping(value, "invalid_record", path)
        if set(record) != set(contract["strategy_record_fields"]):
            if "source_id" not in record:
                _fail("missing_source_id", f"{path}.source_id")
            candidate = record.get("source_id")
            safe_source_id = candidate if _is_stable_source_id(candidate) else None
            _fail("invalid_record", path, safe_source_id)
        source_id = record["source_id"]
        if not _is_stable_source_id(source_id):
            _fail("missing_source_id", f"{path}.source_id")
        if source_id in source_ids:
            _fail("duplicate_source_id", f"{path}.source_id", source_id)
        payload = _require_mapping(record["payload"], "invalid_record", f"{path}.payload")
        forbidden = sorted(set(payload) & (profile_owned_fields | translator_owned_strategy_fields))
        if forbidden:
            _fail("ownership_conflict", f"{path}.payload.{forbidden[0]}", source_id)
        source_ids.append(source_id)
        normalized_records.append((source_id, copy.deepcopy(payload)))

    context = _require_mapping(envelope["adapter_context"], "invalid_record", "$.adapter_context")
    context_fields = set(contract["adapter_context_fields"])
    unexpected_context = sorted(set(context) - context_fields)
    if unexpected_context:
        _fail("invalid_record", f"$.adapter_context.{unexpected_context[0]}")
    missing_context = sorted(context_fields - set(context))
    if missing_context:
        _fail("missing_context", f"$.adapter_context.{missing_context[0]}")
    instrument_bindings = _require_mapping(
        context["strategy_instruments"],
        "invalid_record",
        "$.adapter_context.strategy_instruments",
    )
    market_bindings = _require_mapping(
        context["strategy_markets"], "invalid_record", "$.adapter_context.strategy_markets"
    )
    strategy_source_bindings = _require_mapping(
        context["strategy_source_fields"],
        "invalid_record",
        "$.adapter_context.strategy_source_fields",
    )
    for binding_name, bindings in (
        ("strategy_instruments", instrument_bindings),
        ("strategy_markets", market_bindings),
        ("strategy_source_fields", strategy_source_bindings),
    ):
        if any(not _is_stable_source_id(key) for key in bindings):
            _fail("invalid_record", f"$.adapter_context.{binding_name}")
        missing = [source_id for source_id in source_ids if source_id not in bindings]
        if missing:
            _fail("missing_context", f"$.adapter_context.{binding_name}.{missing[0]}", missing[0])
        extras = sorted(set(bindings) - set(source_ids))
        if extras:
            _fail(
                "unresolved_reference",
                f"$.adapter_context.{binding_name}.{extras[0]}",
                extras[0],
            )

    _validate_raw_provenance(
        context["profile_source_fields"],
        path="$.adapter_context.profile_source_fields",
        source_id=None,
        owner="profile",
        contract=contract,
    )
    for source_id in source_ids:
        _validate_raw_provenance(
            strategy_source_bindings[source_id],
            path=f"$.adapter_context.strategy_source_fields.{source_id}",
            source_id=source_id,
            owner="strategy",
            contract=contract,
        )

    origin_path = "$.adapter_context.profile_field_origins"
    origins = _require_mapping(context["profile_field_origins"], "invalid_record", origin_path)
    required_origins = {"account.margin", "mark_policy", "liquidation_policy"}
    if set(origins) - required_origins:
        _fail("invalid_record", origin_path)
    missing_origins = sorted(required_origins - set(origins))
    if missing_origins:
        _fail("missing_context", f"{origin_path}.{missing_origins[0]}")
    profile_source_fields = set(context["profile_source_fields"])
    expected_origins = {
        "account.margin": (
            "legacy-translation" if "margin_mode" in profile_source_fields else "explicit-profile"
        ),
        "mark_policy": "explicit-profile",
        "liquidation_policy": (
            "legacy-translation"
            if "maintenance_margin_rate" in profile_source_fields
            else "explicit-profile"
        ),
    }
    for field in sorted(required_origins):
        if origins[field] != expected_origins[field]:
            _fail("invalid_record", f"{origin_path}.{field}")

    expected_market = {
        "calendar_id": profile["calendar"],
        "timeframe": profile["data"].get("timeframe"),
    }

    instrument_fields = {"id", "currency", "settlement_currency", "type", "multiplier"}
    instrument_required_fields = {"id", "currency", "settlement_currency", "type"}
    instrument_registry: dict[str, dict[str, object]] = {}

    strategies = []
    for source_id, payload in normalized_records:
        declared_instruments = instrument_bindings[source_id]
        if not isinstance(declared_instruments, list) or not declared_instruments:
            _fail(
                "missing_context",
                f"$.adapter_context.strategy_instruments.{source_id}",
                source_id,
            )
        seen_instrument_ids: set[str] = set()
        resolved_instruments: list[dict[str, object]] = []
        for index, instrument_value in enumerate(declared_instruments):
            path = f"$.adapter_context.strategy_instruments.{source_id}[{index}]"
            instrument = _require_mapping(instrument_value, "invalid_record", path, source_id)
            _reject_unexpected_fields(instrument, instrument_fields, path, source_id)
            _require_fields(instrument, instrument_required_fields, path, source_id)
            instrument_id = instrument["id"]
            if not isinstance(instrument_id, str) or not instrument_id.strip():
                _fail("invalid_record", f"{path}.id", source_id)
            if instrument_id in seen_instrument_ids:
                _fail("unresolved_reference", path, source_id)
            seen_instrument_ids.add(instrument_id)
            # Sharing an id across strategies is allowed, but only when every
            # strategy's declaration resolves to identical metadata -- a
            # mismatch is the document contradicting itself.
            existing = instrument_registry.get(instrument_id)
            if existing is not None and existing != instrument:
                _fail("unresolved_reference", path, source_id)
            instrument_registry[instrument_id] = instrument
            resolved_instruments.append(copy.deepcopy(instrument))
        market = _require_mapping(
            market_bindings[source_id],
            "invalid_record",
            f"$.adapter_context.strategy_markets.{source_id}",
        )
        market_path = f"$.adapter_context.strategy_markets.{source_id}"
        if "session" in market:
            _fail("unsupported_heterogeneity", f"{market_path}.session", source_id)
        market_fields = set(contract["strategy_market_fields"])
        unexpected_market = sorted(set(market) - market_fields)
        if unexpected_market:
            _fail("invalid_record", f"{market_path}.{unexpected_market[0]}", source_id)
        missing_market = sorted(market_fields - set(market))
        if missing_market:
            _fail("missing_context", f"{market_path}.{missing_market[0]}", source_id)
        for dimension in ("calendar_id", "timeframe"):
            if market.get(dimension) != expected_market[dimension]:
                _fail(
                    "unsupported_heterogeneity",
                    f"$.adapter_context.strategy_markets.{source_id}.{dimension}",
                    source_id,
                )
        # The canonical document states the calendar on the strategy, so the
        # per-strategy market binding the legacy input already carried is what
        # the output writes -- rather than the profile-level field it agreed with.
        strategies.append(
            {
                "id": source_id,
                "instruments": resolved_instruments,
                **payload,
                "calendar": market["calendar_id"],
            }
        )

    output = {
        "schema_version": 1,
        **{name: value for name, value in profile.items() if name != "calendar"},
        "strategies": strategies,
    }
    try:
        load_backtest_spec(json.dumps(output, allow_nan=False))
    except (SpecValidationError, OverflowError, ValueError):
        raise TranslationFailure("invalid_record", "$.canonical_output") from None
    return output


def test_legacy_translation_contract_artifacts_are_present() -> None:
    expected = (CONTRACT_PATH, CASES_PATH, TEST_CONTRACT_SCHEMA_PATH, DOCUMENTATION_PATH)

    assert all(path.is_file() for path in expected)
    assert "legacy-config-translation-contract.md" in (REPOSITORY / "spec" / "README.md").read_text(
        encoding="utf-8"
    )


def test_contract_is_closed_and_separates_raw_audit_from_normalized_envelope() -> None:
    contract = _load_json(CONTRACT_PATH)
    assert set(contract) == {
        "contract_schema_version",
        "contract_id",
        "stability",
        "target",
        "supported_contract_versions",
        "raw_reference",
        "raw_top_level_semantics",
        "migration_divergences",
        "normalized_envelope_fields",
        "profile_owned_fields",
        "strategy_record_fields",
        "adapter_context_fields",
        "strategy_market_fields",
        "safe_aliases",
        "source_id_policy",
        "unsupported_dimensions",
        "error_record",
        "error_categories",
    }
    assert contract["normalized_envelope_fields"] == [
        "contract_version",
        "profile",
        "strategy_records",
        "adapter_context",
    ]
    assert contract["safe_aliases"] == [
        {
            "scope": "normalized-envelope-compatibility",
            "alias_path": "profile.account.initial_capital",
            "canonical_path": "profile.account.initial_cash",
            "conflict_policy": "reject-even-when-equal",
            "evidence": (
                "direct account-capital semantic rename without discovery or shape inference"
            ),
        }
    ]


def test_source_identity_and_failure_taxonomy_are_explicit_and_safe() -> None:
    contract = _load_json(CONTRACT_PATH)
    policy = contract["source_id_policy"]
    assert all(
        policy[field] for field in ("required", "non_empty", "trimmed", "control_free", "unique")
    )
    assert policy["nullable"] is False
    assert policy["max_utf8_bytes"] == 4096
    assert policy["guidance_scope"] == "non-executable-private-pre-boundary"
    assert policy["legacy_generation"] == ("generate-once-persist-private-migration-manifest-reuse")
    assert set(policy["forbidden_derivations"]) == {
        "per-run-random-uuid",
        "parameter-hash",
        "filename-only",
        "class-name-only",
    }
    assert contract["error_record"] == {
        "required_fields": ["category", "path", "source_id"],
        "source_id": "required-nullable-stable-key",
    }
    assert len(contract["error_categories"]) == len(set(contract["error_categories"]))


def test_source_id_fixture_matrix_matches_run_manifest_stable_key_boundary() -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)
    for case in cases["source_id_cases"]:
        envelope = copy.deepcopy(cases["base_envelope"])
        source_id = _materialize_source_id(case["value"])
        _replace_single_source_id(envelope, source_id)
        if case["expectation"] == "valid":
            translated = _translate_test_only(envelope, contract)
            assert translated["strategies"][0]["id"] == source_id
        else:
            with pytest.raises(TranslationFailure) as captured:
                _translate_test_only(envelope, contract)
            assert captured.value.record() == {
                "category": "missing_source_id",
                "path": "$.strategy_records[0].source_id",
                "source_id": None,
            }


def test_success_cases_resolve_through_schema_load_and_compose_with_fingerprint_parity() -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)
    schemas, registry = _schema_registry()
    validator = Draft202012Validator(schemas["complete-config.schema.json"], registry=registry)

    for case in cases["success_cases"]:
        envelope = _materialize_case(cases["base_envelope"], case)
        translated = _translate_test_only(envelope, contract)
        expected = cases["expected_outputs"][case["expected_output"]]
        assert translated == expected, case["name"]
        validator.validate(expected)

        loaded = load_backtest_spec(json.dumps(expected))
        profile = {key: value for key, value in expected.items() if key != "strategies"}
        strategy_documents = [
            json.dumps({"schema_version": 1, "strategy": strategy})
            for strategy in expected["strategies"]
        ]
        composed = compose_backtest_spec(json.dumps(profile), strategy_documents)
        assert composed == loaded
        assert composed.fingerprint() == loaded.fingerprint()
        assert json.loads(loaded.canonical_json_bytes()) == _resolved_expected_output(expected)
        assert loaded.fingerprint() == cases["expected_fingerprints"][case["expected_output"]]

        source_ids = [record["source_id"] for record in envelope["strategy_records"]]
        assert source_ids and all(
            source_id and source_id == source_id.strip() for source_id in source_ids
        )
        assert len(source_ids) == len(set(source_ids))
        assert [strategy.payload["id"] for strategy in loaded.strategies] == source_ids


def test_equivalent_key_orders_and_safe_alias_have_identical_outputs() -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)
    groups: dict[str, list[tuple[dict[str, object], str]]] = {}
    for case in cases["success_cases"]:
        if case["equivalence_group"] is None:
            continue
        output = _translate_test_only(_materialize_case(cases["base_envelope"], case), contract)
        fingerprint = load_backtest_spec(json.dumps(output)).fingerprint()
        groups.setdefault(case["equivalence_group"], []).append((output, fingerprint))

    assert groups
    for members in groups.values():
        assert len(members) >= 2
        assert all(member == members[0] for member in members[1:])


def test_failure_cases_return_only_safe_structured_error_records() -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)
    for case in cases["failure_cases"]:
        envelope = _materialize_case(cases["base_envelope"], case)
        with pytest.raises(TranslationFailure) as captured:
            _translate_test_only(envelope, contract)
        error = captured.value
        assert error.record() == case["expected_error"], case["name"]
        assert set(error.record()) == set(contract["error_record"]["required_fields"])
        assert str(error) == error.category


def test_fixture_matrix_covers_required_success_and_failure_boundaries() -> None:
    cases = _load_json(CASES_PATH)
    success_names = {case["name"] for case in cases["success_cases"]}
    failure_names = {case["name"] for case in cases["failure_cases"]}
    assert {
        "single-record",
        "multi-strategy-global-profile-provenance",
        "explicit-profile-ownership",
        "safe-initial-capital-alias",
        "reordered-root-keys",
    } <= success_names
    assert {
        "unknown-root",
        "missing-contract-version",
        "unsupported-contract-version",
        "strategy-profile-ownership-override",
        "multiple-global-account-owners",
        "canonical-and-alias-conflict-even-equal",
        "duplicate-source-id",
        "missing-source-id-cannot-infer-from-implementation",
        "empty-source-id",
        "unresolved-instrument",
        "missing-explicit-adapter-context",
        "missing-explicit-profile-value",
        "heterogeneous-timeframe-unsupported",
        "dangling-context-reference",
        "unexpected-profile-field",
        "unexpected-account-field",
        "unexpected-adapter-context-field",
        "unexpected-strategy-market-field",
        "missing-strategy-timeframe",
        "duplicate-instrument-reference",
        "source-session-semantics-unsupported",
        "normalized-provenance-portfolio-margin-unsupported",
        "margin-provenance-requires-origin",
        "normalized-provenance-rejected-limit-capital",
        "normalized-private-workflow-field-cannot-affect-profile",
        "changed-margin-profile-requires-explicit-origin",
        "private-strategy-path-semantic",
        "private-legacy-strategies-indirection",
        "raw-portfolio-margin-is-not-normalized-envelope",
    } <= failure_names


def test_contract_is_test_only_not_a_packaged_authoring_schema() -> None:
    schema_root = files("ohlryn").joinpath("schemas", "backtest", "v1")
    assert sorted(path.name for path in schema_root.iterdir()) == sorted(SCHEMA_NAMES)
    assert CONTRACT_ROOT.is_relative_to(REPOSITORY / "tests")
    assert not CONTRACT_ROOT.is_relative_to(REPOSITORY / "ohlryn")


def test_raw_legacy_top_level_audit_classifies_the_exact_39_reference_names() -> None:
    contract = _load_json(CONTRACT_PATH)
    raw_semantics = contract["raw_top_level_semantics"]

    assert len(raw_semantics) == 39
    assert {entry["name"] for entry in raw_semantics} == RAW_TOP_LEVEL_NAMES
    assert all(
        set(entry) == {"name", "disposition", "target", "owner", "reason"}
        for entry in raw_semantics
    )
    assert {entry["disposition"] for entry in raw_semantics} <= DISPOSITIONS
    dispositions = {entry["name"]: entry["disposition"] for entry in raw_semantics}
    assert dispositions["initial_capital"] == "map"
    assert dispositions["margin_mode"] == "map"
    assert dispositions["maintenance_margin_rate"] == "map"
    assert dispositions["apply_funding_fee"] == "map"
    assert dispositions["portfolio_margin"] == "explicit-context"
    documentation = DOCUMENTATION_PATH.read_text(encoding="utf-8")
    assert all(f"`{name}`" in documentation for name in RAW_TOP_LEVEL_NAMES)
    for statement in (
        "first-file/global ownership",
        "No public legacy default",
        "normalized-envelope compatibility alias",
        "non-executable private pre-boundary",
        "Session is never compared to inferred calendar metadata",
        "nullable, not optional",
        "un-packaged Draft 2020-12",
    ):
        assert statement in documentation


def test_repo_test_contract_schema_exists_and_is_valid_draft_2020_12() -> None:
    schema = _load_json(TEST_CONTRACT_SCHEMA_PATH)

    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    Draft202012Validator.check_schema(schema)
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)
    for document in (contract, cases, cases["base_envelope"]):
        _validate_test_document(document)


@pytest.mark.parametrize(
    "mutation",
    [
        ("contract-root",),
        ("raw-semantic",),
        ("migration-divergence",),
        ("cases-root",),
        ("success-case",),
        ("profile",),
        ("account",),
        ("adapter-context",),
        ("strategy-market",),
        ("case-exclusivity",),
        ("contract-version",),
        ("cases-version",),
        ("envelope-version",),
    ],
    ids=lambda value: value[0],
)
def test_repo_test_contract_schema_rejects_root_nested_case_and_version_mutations(
    mutation: tuple[str],
) -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)
    name = mutation[0]
    if name == "contract-root":
        document = copy.deepcopy(contract)
        document["unexpected"] = True
    elif name == "raw-semantic":
        document = copy.deepcopy(contract)
        document["raw_top_level_semantics"][0]["unexpected"] = True
    elif name == "migration-divergence":
        document = copy.deepcopy(contract)
        document["migration_divergences"][0]["unexpected"] = True
    elif name == "cases-root":
        document = copy.deepcopy(cases)
        document["unexpected"] = True
    elif name == "success-case":
        document = copy.deepcopy(cases)
        document["success_cases"][0]["unexpected"] = True
    elif name == "profile":
        document = copy.deepcopy(cases["base_envelope"])
        document["profile"]["unexpected"] = True
    elif name == "account":
        document = copy.deepcopy(cases["base_envelope"])
        document["profile"]["account"]["unexpected"] = True
    elif name == "adapter-context":
        document = copy.deepcopy(cases["base_envelope"])
        document["adapter_context"]["unexpected"] = True
    elif name == "strategy-market":
        document = copy.deepcopy(cases["base_envelope"])
        document["adapter_context"]["strategy_markets"]["source-one"]["unexpected"] = True
    elif name == "case-exclusivity":
        document = copy.deepcopy(cases)
        document["success_cases"][0]["expected_error"] = {
            "category": "invalid_record",
            "path": "$.example",
            "source_id": None,
        }
    elif name == "contract-version":
        document = copy.deepcopy(contract)
        document["contract_schema_version"] = 1.0
    elif name == "cases-version":
        document = copy.deepcopy(cases)
        document["case_schema_version"] = 2
    elif name == "envelope-version":
        document = copy.deepcopy(cases["base_envelope"])
        document["contract_version"] = 1.0
    else:
        raise AssertionError("unknown schema mutation")

    with pytest.raises((ValueError, ValidationError)):
        _validate_test_document(document)


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity", "1e9999"])
def test_strict_test_contract_json_rejects_non_finite_numbers(constant: str) -> None:
    with pytest.raises(ValueError):
        _strict_load_json(f'{{"value": {constant}}}')


def test_strict_test_contract_json_rejects_duplicate_binding_keys() -> None:
    duplicate_binding = (
        '{"strategy_instruments": {"source-one": ["SYNTH-A"], "source-one": ["SYNTH-A"]}}'
    )
    with pytest.raises(ValueError, match="duplicate JSON key: source-one"):
        _strict_load_json(duplicate_binding)


@pytest.mark.parametrize(
    "invalid_source_id",
    ["bad\x00id", "x" * 4097, "\ud800", 7],
    ids=["control", "oversized", "malformed-utf8", "non-string"],
)
def test_translation_rejects_source_ids_outside_run_manifest_stable_key_boundary(
    invalid_source_id: object,
) -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)
    envelope = copy.deepcopy(cases["base_envelope"])
    envelope["strategy_records"][0]["source_id"] = invalid_source_id

    with pytest.raises(TranslationFailure) as captured:
        _translate_test_only(envelope, contract)

    assert captured.value.record() == {
        "category": "missing_source_id",
        "path": "$.strategy_records[0].source_id",
        "source_id": None,
    }


@pytest.mark.parametrize(
    ("mutation_path", "value", "expected"),
    [
        (
            ["adapter_context", "strategy_markets", "source-one", "unexpected"],
            True,
            {
                "category": "invalid_record",
                "path": "$.adapter_context.strategy_markets.source-one.unexpected",
                "source_id": "source-one",
            },
        ),
        (
            ["adapter_context", "strategy_instruments", "source-one"],
            [
                {
                    "id": "SYNTH-A",
                    "currency": "ASSET",
                    "settlement_currency": "UNIT",
                    "type": "synthetic",
                    "multiplier": 1,
                },
                {
                    "id": "SYNTH-A",
                    "currency": "ASSET",
                    "settlement_currency": "UNIT",
                    "type": "synthetic",
                    "multiplier": 1,
                },
            ],
            {
                "category": "unresolved_reference",
                "path": "$.adapter_context.strategy_instruments.source-one[1]",
                "source_id": "source-one",
            },
        ),
        (
            ["adapter_context", "strategy_markets", "source-one", "session"],
            "always_open",
            {
                "category": "unsupported_heterogeneity",
                "path": "$.adapter_context.strategy_markets.source-one.session",
                "source_id": "source-one",
            },
        ),
    ],
    ids=["unexpected-market-field", "duplicate-instrument-ref", "session-semantic"],
)
def test_translation_closes_nested_context_and_rejects_session_semantics(
    mutation_path: list[str], value: object, expected: dict[str, object]
) -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)
    envelope = copy.deepcopy(cases["base_envelope"])
    parent = _at_path(envelope, mutation_path[:-1])
    parent[mutation_path[-1]] = value

    with pytest.raises(TranslationFailure) as captured:
        _translate_test_only(envelope, contract)

    assert captured.value.record() == expected


def test_representable_raw_semantics_have_accurate_executable_targets() -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)
    semantics = {entry["name"]: entry for entry in contract["raw_top_level_semantics"]}

    assert semantics["custom_leverage"]["disposition"] == "strategy-payload"
    assert semantics["custom_leverage"]["target"] == (
        "strategy_records[].payload.strategy_params.custom_leverage"
    )
    assert semantics["informative_timeframes"]["disposition"] == "target-promotion"
    assert semantics["informative_timeframes"]["target"] == (
        "strategy_records[].payload.data_requirements.informative_timeframes"
    )
    assert semantics["n_seconds_before_close"]["disposition"] == "private"
    assert semantics["param_schedule"]["disposition"] == "private"
    assert semantics["commission_rate"]["target"] == "profile.cost_model.commission"
    assert semantics["slippage_rate"]["target"] == "profile.cost_model.slippage"

    covered_fields: set[str] = set()
    for case in cases["raw_projection_cases"]:
        covered_fields.update(case["raw_input"])
        envelope = _project_raw_semantics_test_only(
            cases["base_envelope"], case["raw_input"], contract
        )
        expected_origins = copy.deepcopy(
            cases["base_envelope"]["adapter_context"]["profile_field_origins"]
        )
        if "margin_mode" in case["raw_input"]:
            expected_origins["account.margin"] = "legacy-translation"
        if "maintenance_margin_rate" in case["raw_input"]:
            expected_origins["liquidation_policy"] = "legacy-translation"
        assert envelope["adapter_context"]["profile_field_origins"] == expected_origins
        translated = _translate_test_only(envelope, contract)
        assert translated["data"] == case["expected_profile_data"], case["name"]
        assert translated["strategies"][0] == {
            "id": "source-one",
            "instruments": [
                {
                    "id": "SYNTH-A",
                    "currency": "ASSET",
                    "settlement_currency": "UNIT",
                    "type": "synthetic",
                    "multiplier": 1,
                }
            ],
            **case["expected_strategy_payload"],
            # Written onto the strategy, which is where the canonical document
            # states it.
            "calendar": "always_open",
        }, case["name"]
        assert translated["account"]["initial_cash"] == 1200
        assert translated["cost_model"]["commission"]["rate"] == 0
        assert translated["cost_model"]["slippage"]["rate"] == 0
        if "margin_mode" in case["raw_input"]:
            assert translated["account"]["margin"]["policy"] == case["raw_input"]["margin_mode"]
        if "maintenance_margin_rate" in case["raw_input"]:
            assert (
                translated["liquidation_policy"]["maintenance_margin_rate"]
                == case["raw_input"]["maintenance_margin_rate"]
            )
        loaded = load_backtest_spec(json.dumps(translated))
        assert json.loads(loaded.canonical_json_bytes()) == _resolved_expected_output(translated)

    for case in cases["raw_unsupported_cases"]:
        covered_fields.add(case["field"])
        with pytest.raises(TranslationFailure) as captured:
            _project_raw_semantics_test_only(
                cases["base_envelope"], {case["field"]: True}, contract
            )
        assert captured.value.record() == {
            "category": case["category"],
            "path": f"$.raw.{case['field']}",
            "source_id": "source-one",
        }

    active_fields = {
        name
        for name, entry in semantics.items()
        if entry["disposition"]
        in {"map", "strategy-payload", "target-promotion", "explicit-context"}
    }
    assert covered_fields == active_fields


def test_informative_timeframes_is_an_explicit_accepted_migration_divergence() -> None:
    contract = _load_json(CONTRACT_PATH)

    assert contract["migration_divergences"] == [
        {
            "id": "informative-timeframes-target-promotion",
            "raw_field": "informative_timeframes",
            "classification": "accepted-divergence",
            "legacy_behavior": "pinned-python-backtest-no-op",
            "target_behavior": "StrategyDataRequirements.informative_timeframes",
            "evidence": (
                "vector-backtester@06b916383a292bd733826d2df4c56f924d6db4cb:"
                "scripts/backtest.py::parse_config_files"
            ),
        }
    ]

    cases = _load_json(CASES_PATH)
    envelope = _project_raw_semantics_test_only(
        cases["base_envelope"], {"informative_timeframes": ["2h"]}, contract
    )
    output = _translate_test_only(envelope, contract)
    assert output["strategies"][0]["data_requirements"] == {"informative_timeframes": ["2h"]}


def test_open_profile_objects_and_strategy_payload_preserve_neutral_extensions() -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)
    envelope = copy.deepcopy(cases["base_envelope"])
    envelope["profile"]["data"]["neutral_extension"] = {"nested": [1, True, None]}
    envelope["profile"]["workspace"]["neutral_extension"] = {"value": "workspace"}
    envelope["strategy_records"][0]["payload"]["neutral_extension"] = {"value": "payload"}

    translated = _translate_test_only(envelope, contract)
    loaded = load_backtest_spec(json.dumps(translated))
    reordered_loaded = load_backtest_spec(json.dumps(translated, sort_keys=True))

    assert json.loads(loaded.canonical_json_bytes()) == _resolved_expected_output(translated)
    assert loaded.fingerprint() == reordered_loaded.fingerprint()
    assert loaded.fingerprint() == (
        "6a19831e0e6977f1c6c7acc0cb1546ea10b3cce01174cf56fb21766e3e796259"
    )
    assert translated["data"]["neutral_extension"]["nested"] == [1, True, None]
    assert translated["workspace"]["neutral_extension"]["value"] == "workspace"
    assert translated["strategies"][0]["neutral_extension"]["value"] == "payload"


def test_margin_declaration_provenance_must_match_profile_origins() -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)
    envelope = copy.deepcopy(cases["base_envelope"])
    envelope["adapter_context"]["profile_source_fields"] = ["margin_mode"]

    with pytest.raises(TranslationFailure) as captured:
        _translate_test_only(envelope, contract)

    assert captured.value.record() == {
        "category": "invalid_record",
        "path": "$.adapter_context.profile_field_origins.account.margin",
        "source_id": None,
    }


@pytest.mark.parametrize("source_id", [" spaced", "😀" * 4096], ids=["spaced", "emoji-bytes"])
def test_custom_document_validator_rejects_schema_accepted_unstable_source_ids(
    source_id: str,
) -> None:
    cases = _load_json(CASES_PATH)
    envelope = copy.deepcopy(cases["base_envelope"])
    _replace_single_source_id(envelope, source_id)
    assert _test_contract_validator().is_valid(envelope)

    with pytest.raises(ValueError, match="stable source_id"):
        _validate_test_document(envelope)


def test_invalid_context_binding_keys_are_sanitized_in_safe_failure_records() -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)
    binding_values = {
        "strategy_instruments": [
            {
                "id": "SYNTH-A",
                "currency": "ASSET",
                "settlement_currency": "UNIT",
                "type": "synthetic",
                "multiplier": 1,
            }
        ],
        "strategy_markets": {"calendar_id": "calendar-neutral", "timeframe": "1h"},
        "strategy_source_fields": ["strategy_name"],
    }
    for case in cases["context_key_cases"]:
        invalid_key = _materialize_source_id(case["value"])
        for binding_name, value in binding_values.items():
            envelope = copy.deepcopy(cases["base_envelope"])
            envelope["adapter_context"][binding_name][invalid_key] = value

            with pytest.raises(TranslationFailure) as captured:
                _translate_test_only(envelope, contract)

            assert captured.value.record() == {
                "category": "invalid_record",
                "path": f"$.adapter_context.{binding_name}",
                "source_id": None,
            }, f"{case['name']}:{binding_name}"


@pytest.mark.parametrize("document_name", ["cases", "contract"])
def test_cross_document_validator_rejects_error_taxonomy_drift(document_name: str) -> None:
    cases = _load_json(CASES_PATH)
    if document_name == "cases":
        drifted = copy.deepcopy(cases)
        drifted["failure_cases"][0]["expected_error"]["category"] = "taxonomy-drift"
    else:
        drifted = copy.deepcopy(_load_json(CONTRACT_PATH))
        drifted["error_categories"].remove("unknown_root")

    with pytest.raises(ValueError, match="error categor"):
        _validate_test_document(drifted)


def test_raw_audit_pin_records_reference_head_and_sorted_name_digest() -> None:
    contract = _load_json(CONTRACT_PATH)
    reference = contract["raw_reference"]
    sorted_names = "".join(f"{name}\n" for name in sorted(RAW_TOP_LEVEL_NAMES))

    assert reference["repo_identity"] == "vector-backtester"
    assert reference["reference_head"] == RAW_REFERENCE_HEAD
    assert reference["sorted_names_sha256"] == RAW_SORTED_NAMES_SHA256
    assert hashlib.sha256(sorted_names.encode()).hexdigest() == RAW_SORTED_NAMES_SHA256


def test_provenance_is_split_by_semantic_owner_and_tracks_profile_origins() -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)

    assert contract["adapter_context_fields"] == [
        "strategy_instruments",
        "strategy_markets",
        "profile_source_fields",
        "strategy_source_fields",
        "profile_field_origins",
    ]
    assert cases["base_envelope"]["adapter_context"] == {
        "strategy_instruments": {
            "source-one": [
                {
                    "id": "SYNTH-A",
                    "currency": "ASSET",
                    "settlement_currency": "UNIT",
                    "type": "synthetic",
                    "multiplier": 1,
                }
            ]
        },
        "strategy_markets": {"source-one": {"calendar_id": "always_open", "timeframe": "1h"}},
        "profile_source_fields": [],
        "strategy_source_fields": {"source-one": ["strategy_name", "timeframe"]},
        "profile_field_origins": {
            "account.margin": "explicit-profile",
            "mark_policy": "explicit-profile",
            "liquidation_policy": "explicit-profile",
        },
    }
    assert "multi-strategy-global-profile-provenance" in {
        case["name"] for case in cases["success_cases"]
    }


def test_pinned_raw_semantics_match_execution_ownership() -> None:
    contract = _load_json(CONTRACT_PATH)
    semantics = {entry["name"]: entry for entry in contract["raw_top_level_semantics"]}

    assert semantics["start_date"]["disposition"] == "private"
    assert semantics["end_date"]["disposition"] == "private"
    assert semantics["maintenance_margin_rate"]["disposition"] == "map"
    assert semantics["maintenance_margin_rate"]["target"] == (
        "profile.liquidation_policy.maintenance_margin_rate"
    )


@pytest.mark.parametrize(
    "field",
    ["n_seconds_before_close", "param_schedule", "param_schedule_file"],
)
def test_untyped_top_level_strategy_controls_remain_private(field: str) -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)

    with pytest.raises(TranslationFailure) as captured:
        _project_raw_semantics_test_only(cases["base_envelope"], {field: {}}, contract)

    assert captured.value.record() == {
        "category": "private_boundary",
        "path": f"$.raw.{field}",
        "source_id": "source-one",
    }


@pytest.mark.parametrize("field", sorted(PRIVATE_NESTED_SCHEDULE_KEYS))
def test_nested_legacy_schedule_sources_wait_for_shared_schedule_contract(field: str) -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)
    semantics = {entry["name"]: entry for entry in contract["raw_top_level_semantics"]}

    assert semantics["param_schedule"]["disposition"] == "private"
    assert "strategy_params.param_schedule" in semantics["param_schedule"]["reason"]
    assert semantics["param_schedule_file"]["disposition"] == "private"
    assert "strategy_params.param_schedule_file" in semantics["param_schedule_file"]["reason"]

    with pytest.raises(TranslationFailure) as captured:
        _project_raw_semantics_test_only(
            cases["base_envelope"],
            {"strategy_params": {field: "legacy-schedule-source"}},
            contract,
        )

    assert captured.value.record() == {
        "category": "private_boundary",
        "path": f"$.raw.strategy_params.{field}",
        "source_id": "source-one",
    }


def test_custom_leverage_alias_normalizes_integral_float_without_margin_effect() -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)
    base = cases["base_envelope"]

    top_level = _project_raw_semantics_test_only(base, {"custom_leverage": 5.0}, contract)
    top_level_output = _translate_test_only(top_level, contract)
    assert top_level_output["strategies"][0]["strategy_params"]["custom_leverage"] == 5
    assert type(top_level_output["strategies"][0]["strategy_params"]["custom_leverage"]) is int
    assert top_level_output["account"]["margin"] == base["profile"]["account"]["margin"]

    nested = _project_raw_semantics_test_only(
        base,
        {
            "custom_leverage": 3.0,
            "strategy_params": {"custom_leverage": 7.0},
        },
        contract,
    )
    nested_output = _translate_test_only(nested, contract)
    assert nested_output["strategies"][0]["strategy_params"]["custom_leverage"] == 7
    assert type(nested_output["strategies"][0]["strategy_params"]["custom_leverage"]) is int
    assert nested_output["account"]["margin"] == base["profile"]["account"]["margin"]


def test_cost_rate_projection_constructs_native_coupled_components() -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)
    for case in cases["cost_projection_cases"]:
        envelope = _project_raw_semantics_test_only(
            cases["base_envelope"], case["raw_input"], contract
        )
        output = _translate_test_only(envelope, contract)

        assert output["cost_model"]["commission"] == case["expected_commission"]
        assert output["cost_model"]["slippage"] == case["expected_slippage"]
        loaded = load_backtest_spec(json.dumps(output))
        assert json.loads(loaded.canonical_json_bytes()) == _resolved_expected_output(output)


@pytest.mark.parametrize("enabled", [False, True])
def test_funding_switch_projection_maps_without_inventing_policy_defaults(enabled: bool) -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)
    envelope = _project_raw_semantics_test_only(
        cases["base_envelope"], {"apply_funding_fee": enabled}, contract
    )
    output = _translate_test_only(envelope, contract)

    assert output["cost_model"]["funding"] == {"enabled": enabled}
    assert envelope["adapter_context"]["profile_source_fields"] == ["apply_funding_fee"]


@pytest.mark.parametrize("value", [0, 1, "true", None])
def test_funding_switch_projection_rejects_non_boolean_values(value: object) -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)

    with pytest.raises(TranslationFailure) as captured:
        _project_raw_semantics_test_only(
            cases["base_envelope"], {"apply_funding_fee": value}, contract
        )

    assert captured.value.record() == {
        "category": "invalid_record",
        "path": "$.raw.apply_funding_fee",
        "source_id": "source-one",
    }


def test_margin_declaration_projection_constructs_native_specs_without_runtime_behavior() -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)
    envelope = _project_raw_semantics_test_only(
        cases["base_envelope"],
        {"margin_mode": "cross", "maintenance_margin_rate": 0.01},
        contract,
    )
    output = _translate_test_only(envelope, contract)

    assert output["account"]["margin"] == {
        "policy": "cross",
        "max_leverage": 1,
        "short_enabled": False,
    }
    assert output["liquidation_policy"] == {"maintenance_margin_rate": 0.01}
    assert envelope["adapter_context"]["profile_field_origins"] == {
        "account.margin": "legacy-translation",
        "mark_policy": "explicit-profile",
        "liquidation_policy": "legacy-translation",
    }
    loaded = load_backtest_spec(json.dumps(output))
    assert json.loads(loaded.canonical_json_bytes()) == _resolved_expected_output(output)


@pytest.mark.parametrize(
    ("raw_input", "path"),
    [
        ({"margin_mode": "portfolio"}, "$.raw.margin_mode"),
        ({"margin_mode": True}, "$.raw.margin_mode"),
        ({"maintenance_margin_rate": -0.001}, "$.raw.maintenance_margin_rate"),
        ({"maintenance_margin_rate": 1}, "$.raw.maintenance_margin_rate"),
        ({"maintenance_margin_rate": math.inf}, "$.raw.maintenance_margin_rate"),
    ],
    ids=[
        "unknown-margin-mode",
        "boolean-margin-mode",
        "negative-maintenance",
        "one-maintenance",
        "nonfinite-maintenance",
    ],
)
def test_invalid_margin_declaration_projection_returns_safe_failure(
    raw_input: dict[str, object],
    path: str,
) -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)

    with pytest.raises(TranslationFailure) as captured:
        _project_raw_semantics_test_only(cases["base_envelope"], raw_input, contract)

    assert captured.value.record() == {
        "category": "invalid_record",
        "path": path,
        "source_id": "source-one",
    }


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("slippage_rate", -0.001),
        ("commission_rate", True),
        ("commission_rate", math.inf),
        ("commission_rate", 10**MAX_INTEGER_DIGITS),
        ("commission_rate", 10**600),
        ("slippage_rate", 10**MAX_INTEGER_DIGITS),
        ("slippage_rate", 10**600),
    ],
    ids=[
        "negative-slippage",
        "boolean-commission",
        "nonfinite-commission",
        "canonical-bound-commission-integer",
        "600-digit-commission-integer",
        "canonical-bound-slippage-integer",
        "600-digit-slippage-integer",
    ],
)
def test_invalid_cost_rate_projection_returns_safe_failure(field: str, value: object) -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)

    with pytest.raises(TranslationFailure) as captured:
        _project_raw_semantics_test_only(cases["base_envelope"], {field: value}, contract)

    assert captured.value.record() == {
        "category": "invalid_record",
        "path": f"$.raw.{field}",
        "source_id": "source-one",
    }


@pytest.mark.parametrize(
    "value",
    [-1, math.inf, True, 10**MAX_INTEGER_DIGITS, 10**600],
    ids=["negative", "nonfinite", "boolean", "canonical-bound", "600-digit"],
)
def test_invalid_initial_capital_projection_returns_safe_failure(value: object) -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)

    with pytest.raises(TranslationFailure) as captured:
        _project_raw_semantics_test_only(
            cases["base_envelope"], {"initial_capital": value}, contract
        )

    assert captured.value.record() == {
        "category": "invalid_record",
        "path": "$.raw.initial_capital",
        "source_id": "source-one",
    }


@pytest.mark.parametrize(
    "field",
    ["initial_capital", "commission_rate", "slippage_rate"],
)
def test_numeric_projection_at_canonical_limit_always_native_loads(field: str) -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)
    value = 10**MAX_INTEGER_DIGITS - 1

    envelope = _project_raw_semantics_test_only(cases["base_envelope"], {field: value}, contract)
    output = _translate_test_only(envelope, contract)
    loaded = load_backtest_spec(json.dumps(output))

    assert json.loads(loaded.canonical_json_bytes()) == _resolved_expected_output(output)


@pytest.mark.parametrize(
    "raw_input",
    [
        {"strategy_params": {"nested": 10**MAX_INTEGER_DIGITS}},
        {"pair_params": {"nested": [10**600]}},
        {"capital_weight": 10**MAX_INTEGER_DIGITS},
        {"custom_leverage": 10**600},
    ],
    ids=["strategy-params", "pair-params", "capital-weight", "custom-leverage"],
)
def test_open_payload_numeric_mismatch_is_a_structured_translation_failure(
    raw_input: dict[str, object],
) -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)
    envelope = _project_raw_semantics_test_only(cases["base_envelope"], raw_input, contract)

    with pytest.raises(TranslationFailure) as captured:
        _translate_test_only(envelope, contract)

    assert captured.value.record() == {
        "category": "invalid_record",
        "path": "$.canonical_output",
        "source_id": None,
    }
    assert captured.value.__cause__ is None


@pytest.mark.parametrize(
    "version_path",
    [
        "contract.supported_contract_versions",
        "cases.case_schema_version",
        "cases.base_envelope.contract_version",
        "cases.expected_outputs.schema_version",
    ],
)
def test_custom_validator_rejects_float_at_every_semantic_version_path(
    version_path: str,
) -> None:
    if version_path == "contract.supported_contract_versions":
        document = copy.deepcopy(_load_json(CONTRACT_PATH))
        document["supported_contract_versions"] = [1.0]
    else:
        document = copy.deepcopy(_load_json(CASES_PATH))
        if version_path == "cases.case_schema_version":
            document["case_schema_version"] = 1.0
        elif version_path == "cases.base_envelope.contract_version":
            document["base_envelope"]["contract_version"] = 1.0
        else:
            document["expected_outputs"]["single"]["schema_version"] = 1.0

    assert _test_contract_validator().is_valid(document)
    with pytest.raises(ValueError, match="exact integer"):
        _validate_test_document(document)


def test_raw_name_schema_contract_and_audit_set_have_exact_parity() -> None:
    schema = _load_json(TEST_CONTRACT_SCHEMA_PATH)
    contract = _load_json(CONTRACT_PATH)

    assert (
        set(schema["$defs"]["rawFieldName"]["enum"])
        == {entry["name"] for entry in contract["raw_top_level_semantics"]}
        == RAW_TOP_LEVEL_NAMES
    )


def test_cash_profile_rejects_nonzero_maintenance_margin_safely() -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)
    envelope = copy.deepcopy(cases["base_envelope"])
    envelope["profile"]["liquidation_policy"]["maintenance_margin_rate"] = 0.01

    with pytest.raises(TranslationFailure) as captured:
        _translate_test_only(envelope, contract)

    assert captured.value.record() == {
        "category": "invalid_record",
        "path": "$.profile.liquidation_policy.maintenance_margin_rate",
        "source_id": None,
    }


@pytest.mark.parametrize(
    ("binding", "fields", "path", "source_id"),
    [
        (
            "profile_source_fields",
            ["strategy_name"],
            "$.adapter_context.profile_source_fields[0]",
            None,
        ),
        (
            "strategy_source_fields",
            ["initial_capital"],
            "$.adapter_context.strategy_source_fields.source-one[0]",
            "source-one",
        ),
    ],
)
def test_provenance_cannot_attach_fields_to_the_wrong_owner(
    binding: str, fields: list[str], path: str, source_id: str | None
) -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)
    envelope = copy.deepcopy(cases["base_envelope"])
    if binding == "profile_source_fields":
        envelope["adapter_context"][binding] = fields
    else:
        envelope["adapter_context"][binding]["source-one"] = fields

    with pytest.raises(TranslationFailure) as captured:
        _translate_test_only(envelope, contract)

    assert captured.value.record() == {
        "category": "ownership_conflict",
        "path": path,
        "source_id": source_id,
    }


def test_invalid_profile_origin_key_is_sanitized_without_echo() -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)
    envelope = copy.deepcopy(cases["base_envelope"])
    envelope["adapter_context"]["profile_field_origins"][" bad"] = "explicit-profile"

    with pytest.raises(TranslationFailure) as captured:
        _translate_test_only(envelope, contract)

    assert captured.value.record() == {
        "category": "invalid_record",
        "path": "$.adapter_context.profile_field_origins",
        "source_id": None,
    }


def test_invalid_global_provenance_field_is_sanitized_without_echo() -> None:
    contract = _load_json(CONTRACT_PATH)
    cases = _load_json(CASES_PATH)
    envelope = copy.deepcopy(cases["base_envelope"])
    envelope["adapter_context"]["profile_source_fields"] = [" bad\x00field"]

    with pytest.raises(TranslationFailure) as captured:
        _translate_test_only(envelope, contract)

    assert captured.value.record() == {
        "category": "invalid_record",
        "path": "$.adapter_context.profile_source_fields[0]",
        "source_id": None,
    }

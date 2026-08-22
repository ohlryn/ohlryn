"""Shared backtest/live authoring and release target contracts."""

import copy
import hashlib
import json
import math
import re
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, ValidationError
from referencing import Registry
from referencing.jsonschema import DRAFT202012

from ohlryn.config import parse_jsonc

SHARED_SCHEMA_NAMES = (
    "shared-contracts.schema.json",
    "shared-strategy-config.schema.json",
    "live-account-profile.schema.json",
    "parameter-schedule.schema.json",
    "release-lock.schema.json",
    "deployment-target.schema.json",
    "deployment-plan.schema.json",
    "deployment-receipt.schema.json",
)
BACKTEST_SCHEMA_NAMES = (
    "common.schema.json",
    "complete-config.schema.json",
    "profile.schema.json",
    "strategy-config.schema.json",
)
SCHEMA_BASE_URI = "https://ohlryn.github.io/ohlryn/schemas/shared/v1/"
FIXTURE_ROOT = Path(__file__).parent / "fixtures" / "shared_config"
SURFACE_SCHEMAS = {
    "shared_strategy": "shared-strategy-config.schema.json",
    "live_account": "live-account-profile.schema.json",
    "parameter_schedule": "parameter-schedule.schema.json",
    "release_lock": "release-lock.schema.json",
}
SEMANTIC_COMPONENTS = (
    "strategy_source",
    "strategy_config",
    "parameter_schedule",
    "data",
    "execution",
)
COMPONENT_FINGERPRINT_FIELDS = {
    "strategy_source": "strategy_source_fingerprint",
    "strategy_config": "strategy_config_fingerprint",
    "parameter_schedule": "parameter_schedule_fingerprint",
    "data": "data_fingerprint",
    "execution": "execution_fingerprint",
}
UTC_INSTANT_PATTERN = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:Z|\+00:00)$"
)


def _load_schema(name: str) -> dict[str, object]:
    root = files("ohlryn").joinpath("schemas", "shared", "v1")
    value = json.loads(root.joinpath(name).read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def _registry() -> Registry:
    return Registry().with_resources(
        (
            _load_schema(name)["$id"],
            DRAFT202012.create_resource(_load_schema(name)),
        )
        for name in SHARED_SCHEMA_NAMES
    )


def _load_backtest_schema(name: str) -> dict[str, object]:
    root = files("ohlryn").joinpath("schemas", "backtest", "v1")
    value = json.loads(root.joinpath(name).read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def _backtest_registry() -> Registry:
    return Registry().with_resources(
        (
            _load_backtest_schema(name)["$id"],
            DRAFT202012.create_resource(_load_backtest_schema(name)),
        )
        for name in BACKTEST_SCHEMA_NAMES
    )


def _walk_refs(value: object):
    if isinstance(value, dict):
        if "$ref" in value:
            yield value["$ref"]
        for item in value.values():
            yield from _walk_refs(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_refs(item)


def _load_fixture(name: str) -> dict[str, object]:
    value = json.loads((FIXTURE_ROOT / name).read_text(encoding="utf-8"))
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

    return json.loads(
        text,
        object_pairs_hook=unique_object,
        parse_constant=reject_constant,
        parse_float=finite_float,
    )


def _parse_release_lock_test_only(text: str) -> dict[str, object]:
    payload = _strict_load_json(text)
    if not isinstance(payload, dict):
        raise ValueError("release lock must be an object")
    Draft202012Validator(_load_schema("release-lock.schema.json"), registry=_registry()).validate(
        payload
    )
    _validate_shared_surface_semantic_preflight(payload)
    return payload


def _validate_shared_surface_semantic_preflight(payload: dict[str, object]) -> None:
    if type(payload.get("schema_version")) is not int or payload["schema_version"] != 1:
        raise ValueError("schema_version must be exact integer 1")


def _fingerprint(value: object) -> str:
    encoded = json.dumps(
        _canonicalize_json_numbers(value),
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def _canonicalize_json_numbers(value: object) -> object:
    if isinstance(value, dict):
        return {key: _canonicalize_json_numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_canonicalize_json_numbers(item) for item in value]
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("fingerprint input must contain finite JSON numbers")
        if value.is_integer():
            return int(value)
    return value


def _resolved_component_fingerprints(
    resolved: dict[str, object],
) -> dict[str, str | None]:
    fingerprints: dict[str, str | None] = {}
    for component in SEMANTIC_COMPONENTS:
        field = COMPONENT_FINGERPRINT_FIELDS[component]
        if component == "parameter_schedule" and component not in resolved:
            fingerprints[field] = None
        else:
            fingerprints[field] = _fingerprint(_resolved_component_content(resolved, component))
    return fingerprints


def _resolved_component_content(resolved: dict[str, object], component: str) -> object:
    if component == "strategy_source":
        source = resolved[component]
        return {
            "language": source["language"],
            "content": source["content"],
            "parameter_contracts": source["parameter_contracts"],
        }
    if component == "parameter_schedule":
        return resolved[component]["content"]
    return resolved[component]


def _semantic_fingerprint(resolved: dict[str, object]) -> str:
    return _fingerprint(
        {
            "schema_version": 1,
            **_resolved_component_fingerprints(resolved),
        }
    )


def _run_fingerprint(config: dict[str, object], resolved: dict[str, object], mode: str) -> str:
    reference_field = "profile" if mode == "backtest" else "account_profile"
    profile_component = "backtest_profile" if mode == "backtest" else "live_account_profile"
    unresolved_references = {reference_field}
    if mode == "live":
        unresolved_references.add("deployment_target")
    mode_input = {
        field: value for field, value in config[mode].items() if field not in unresolved_references
    }
    return _fingerprint(
        {
            "mode": mode,
            "semantic_fingerprint": _semantic_fingerprint(resolved),
            "mode_input": mode_input,
            "resolved_profile_fingerprint": _fingerprint(resolved[profile_component]["content"]),
        }
    )


def _validate_release_lock_projection_preflight(
    release_lock: dict[str, object],
    config: dict[str, object],
    resolved: dict[str, object],
    verified_mode: str,
    projection_inputs: dict[str, object],
) -> None:
    _validate_resolved_bundle_preflight(config, resolved)
    _validate_schema_target(release_lock, "release-lock.schema.json", "release lock")

    if set(projection_inputs) != {
        "verified_run_artifact",
        "engine_build",
        "verification_receipt",
    }:
        raise ValueError("release projection inputs must be complete and closed")
    artifact = projection_inputs["verified_run_artifact"]
    engine = projection_inputs["engine_build"]
    receipt = projection_inputs["verification_receipt"]
    if not isinstance(artifact, dict) or set(artifact) != {
        "run_id",
        "manifest_fingerprint",
        "verified_run_fingerprint",
        "semantic_fingerprint",
        "engine",
        "component_fingerprints",
    }:
        raise ValueError("verified RunArtifact input must be complete and closed")
    if not isinstance(engine, dict) or set(engine) != {
        "package_version",
        "build_version",
        "build_fingerprint",
    }:
        raise ValueError("engine build input must be complete and closed")
    artifact_engine = artifact["engine"]
    if not isinstance(artifact_engine, dict) or set(artifact_engine) != {
        "package_version",
        "build_version",
        "build_fingerprint",
    }:
        raise ValueError("verified RunArtifact engine identity must be complete and closed")
    if engine != artifact_engine:
        raise ValueError("engine build must match originating RunArtifact engine identity")
    if not isinstance(receipt, dict) or set(receipt) != {
        "subject",
        "artifact_fingerprint",
        "verdict",
    }:
        raise ValueError("verification receipt input must be complete and closed")
    receipt_subject = receipt["subject"]
    expected_receipt_subject = {
        "run_id": artifact["run_id"],
        "manifest_fingerprint": artifact["manifest_fingerprint"],
        "verified_run_fingerprint": artifact["verified_run_fingerprint"],
    }
    if receipt_subject != expected_receipt_subject:
        raise ValueError("verification receipt subject must match originating RunArtifact")
    component_fingerprints = artifact["component_fingerprints"]
    if not isinstance(component_fingerprints, dict) or set(component_fingerprints) != set(
        COMPONENT_FINGERPRINT_FIELDS.values()
    ):
        raise ValueError("verified RunArtifact component fingerprints must be complete")

    derived_components = _resolved_component_fingerprints(resolved)
    derived_semantic = _semantic_fingerprint(resolved)
    derived_run = _run_fingerprint(config, resolved, verified_mode)
    for field, value in derived_components.items():
        if component_fingerprints[field] != value:
            raise ValueError(f"verified RunArtifact {field} does not match resolved input")
    if artifact["semantic_fingerprint"] != derived_semantic:
        raise ValueError("verified RunArtifact semantic_fingerprint does not match resolved input")
    if artifact["verified_run_fingerprint"] != derived_run:
        raise ValueError(
            "verified RunArtifact verified_run_fingerprint does not match resolved input"
        )

    expected: dict[str, object] = {
        "schema_version": 1,
        **component_fingerprints,
        "semantic_fingerprint": artifact["semantic_fingerprint"],
        "verified_run_fingerprint": artifact["verified_run_fingerprint"],
        "engine": engine,
        "generated_from": {
            "run_id": artifact["run_id"],
            "manifest_fingerprint": artifact["manifest_fingerprint"],
        },
        "verification": {
            "artifact_fingerprint": receipt["artifact_fingerprint"],
            "verdict": receipt["verdict"],
        },
    }
    if release_lock != expected:
        raise ValueError("release lock must exactly project verified artifact, build, and receipt")


def _validate_verified_release_bound_live_preflight(
    live_config: dict[str, object],
    live_resolved: dict[str, object],
    release_lock: dict[str, object],
    verified_config: dict[str, object],
    verified_resolved: dict[str, object],
    verified_mode: str,
    projection_inputs: dict[str, object],
) -> None:
    if "live" not in live_config:
        raise ValueError("verified release-bound production input must include live mode")
    _validate_resolved_bundle_preflight(live_config, live_resolved)
    _validate_release_lock_projection_preflight(
        release_lock,
        verified_config,
        verified_resolved,
        verified_mode,
        projection_inputs,
    )

    live_components = _resolved_component_fingerprints(live_resolved)
    for field, fingerprint in live_components.items():
        if release_lock[field] != fingerprint:
            raise ValueError(f"live input must match verified release {field}")
    if release_lock["semantic_fingerprint"] != _semantic_fingerprint(live_resolved):
        raise ValueError("live input must match verified release semantic_fingerprint")


def _parse_utc_instant(value: object) -> datetime:
    if not isinstance(value, str) or UTC_INSTANT_PATTERN.fullmatch(value) is None:
        raise ValueError("schedule boundary must be an RFC 3339 UTC string")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("schedule boundary must be an RFC 3339 UTC string") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != UTC.utcoffset(None):
        raise ValueError("schedule boundary must be UTC")
    return parsed


def _schedule_parameter_kind(value: object) -> str | None:
    if type(value) is bool:
        return "boolean"
    if type(value) in (int, float):
        return "number"
    return None


def _validate_parameter_contracts_target(parameter_contracts: object) -> None:
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$ref": f"{SCHEMA_BASE_URI}shared-contracts.schema.json#/$defs/parameterContracts",
    }
    try:
        Draft202012Validator(schema, registry=_registry()).validate(parameter_contracts)
    except ValidationError:
        raise ValueError(
            "strategy parameter contracts must satisfy their complete public schema"
        ) from None


def _validate_parameter_contract_semantics(
    parameter_contracts: dict[str, object], base_parameters: dict[str, object]
) -> None:
    for parameter, contract in parameter_contracts.items():
        if parameter not in base_parameters:
            raise ValueError(
                f"strategy parameter contract contains unknown base strategy parameter: {parameter}"
            )
        base_kind = _schedule_parameter_kind(base_parameters[parameter])
        if base_kind is None or contract["kind"] != base_kind:
            raise ValueError(
                f"strategy parameter contract kind must match base strategy parameter: {parameter}"
            )


def _validate_schedule_semantics(
    schedule: dict[str, object],
    base_parameters: dict[str, object],
    parameter_contracts: dict[str, object],
) -> None:
    previous_end: datetime | None = None
    for index, entry in enumerate(schedule["entries"]):
        start = _parse_utc_instant(entry["start"])
        end = _parse_utc_instant(entry["end"])
        if start >= end:
            raise ValueError(f"schedule entry {index} must have start before end")
        if previous_end is not None and start < previous_end:
            raise ValueError(f"schedule entry {index} overlaps or is out of order")
        if set(entry["parameters"]) != set(entry["effects"]):
            raise ValueError(f"schedule entry {index} effect keys must match parameter keys")
        for parameter, scheduled_value in entry["parameters"].items():
            if parameter not in base_parameters:
                raise ValueError(
                    f"schedule entry {index} contains unknown strategy parameter: {parameter}"
                )
            contract = parameter_contracts.get(parameter)
            if contract is None:
                raise ValueError(
                    f"schedule entry {index} is missing strategy parameter contract: {parameter}"
                )
            if not contract["schedulable"]:
                raise ValueError(
                    f"schedule entry {index} strategy parameter is not schedulable: {parameter}"
                )
            base_kind = _schedule_parameter_kind(base_parameters[parameter])
            scheduled_kind = _schedule_parameter_kind(scheduled_value)
            if base_kind is None:
                raise ValueError(
                    f"schedule entry {index} base strategy parameter must be numeric or boolean: "
                    f"{parameter}"
                )
            if scheduled_kind != base_kind:
                raise ValueError(
                    f"schedule entry {index} value type must match base strategy parameter: "
                    f"{parameter}"
                )
            if contract["kind"] != scheduled_kind:
                raise ValueError(
                    f"schedule entry {index} value type must match strategy parameter contract: "
                    f"{parameter}"
                )
            if entry["effects"][parameter] not in {
                "runtime-only",
                "recompute-indicators",
            }:
                raise ValueError(
                    f"schedule entry {index} effect must declare runtime-only or "
                    f"recompute-indicators: {parameter}"
                )
            if entry["effects"][parameter] != contract["effect"]:
                raise ValueError(
                    f"schedule entry {index} effect must match strategy parameter contract: "
                    f"{parameter}"
                )
        previous_end = end


def _validate_shared_profile_agreement(
    config: dict[str, object], profile: dict[str, object]
) -> None:
    backtest = config.get("backtest")
    if backtest is not None and backtest["initial_capital"] != profile["account"]["initial_cash"]:
        raise ValueError("backtest initial_capital must equal profile account.initial_cash")
    margin = config["margin"]
    profile_margin = profile["account"]["margin"]
    if (margin["mode"], margin["leverage"]) != (
        profile_margin["policy"],
        profile_margin["max_leverage"],
    ):
        raise ValueError("shared margin requirement must match the explicit profile")
    if config["execution"] != profile["execution_policy"]:
        raise ValueError("shared execution requirement must match the explicit profile")
    registry = {instrument["id"] for instrument in profile["instruments"]}
    if not set(config["instrument_ids"]) <= registry:
        raise ValueError("shared instrument requirements must resolve in the explicit profile")


def _validate_schema_target(
    payload: dict[str, object], schema_name: str, label: str, *, backtest: bool = False
) -> None:
    schema = _load_backtest_schema(schema_name) if backtest else _load_schema(schema_name)
    registry = _backtest_registry() if backtest else _registry()
    try:
        Draft202012Validator(schema, registry=registry).validate(payload)
    except ValidationError:
        raise ValueError(f"{label} must satisfy its complete public schema") from None
    _validate_shared_surface_semantic_preflight(payload)


def _validate_resolved_bundle_preflight(
    config: dict[str, object], resolved: dict[str, object]
) -> None:
    _validate_schema_target(config, "shared-strategy-config.schema.json", "shared strategy")
    expected_components = {
        "strategy_source",
        "strategy_config",
        "data",
        "execution",
    }
    if "parameter_schedule" in config:
        expected_components.add("parameter_schedule")
    if "backtest" in config:
        expected_components.add("backtest_profile")
    if "live" in config:
        expected_components.add("live_account_profile")
    if set(resolved) != expected_components:
        if ("parameter_schedule" in config) != ("parameter_schedule" in resolved):
            raise ValueError("schedule reference presence must match resolved schedule presence")
        raise ValueError("resolved bundle components must exactly match selected authoring modes")

    source = resolved["strategy_source"]
    if set(source) != {"reference", "language", "content", "parameter_contracts"}:
        raise ValueError("strategy source must be a complete selected source")
    if source["reference"] != config["strategy"]["loader"]:
        raise ValueError("strategy loader reference must bind selected source")
    if source["language"] != "python" or not isinstance(source["content"], str):
        raise ValueError("strategy source content must be selected Python content")
    parameter_contracts = source["parameter_contracts"]
    _validate_parameter_contracts_target(parameter_contracts)
    _validate_parameter_contract_semantics(parameter_contracts, config["strategy"]["params"])

    expected_strategy_config = {
        "schema_version": config["schema_version"],
        "strategy_id": config["strategy_id"],
        "params": config["strategy"]["params"],
        "instrument_ids": config["instrument_ids"],
        "margin": config["margin"],
    }
    if resolved["strategy_config"] != expected_strategy_config:
        raise ValueError("resolved strategy config must bind common authoring meaning")

    if "parameter_schedule" in config:
        schedule = resolved["parameter_schedule"]
        if set(schedule) != {"reference", "content"}:
            raise ValueError("parameter schedule must bind reference and typed content")
        if schedule["reference"] != config["parameter_schedule"]["source"]:
            raise ValueError("parameter schedule reference must bind selected content")
        schedule_content = schedule["content"]
        _validate_schema_target(
            schedule_content,
            "parameter-schedule.schema.json",
            "parameter schedule",
        )
        if schedule_content["strategy_id"] != config["strategy_id"]:
            raise ValueError("parameter schedule strategy_id must bind shared strategy")
        _validate_schedule_semantics(
            schedule_content,
            config["strategy"]["params"],
            parameter_contracts,
        )

    data = resolved["data"]
    if set(data) != {"requirements", "resolved_series"}:
        raise ValueError("resolved data must contain requirements and resolved series")
    if data["requirements"] != config["data_requirements"]:
        raise ValueError("resolved data requirements must bind shared strategy requirements")
    timeframes = [
        config["data_requirements"]["primary_timeframe"],
        *config["data_requirements"]["informative_timeframes"],
    ]
    expected_series = {
        f"{instrument_id}@{timeframe}"
        for instrument_id in config["instrument_ids"]
        for timeframe in timeframes
    }
    series = data["resolved_series"]
    if not isinstance(series, dict) or expected_series != set(series):
        raise ValueError("resolved data series must cover primary and informative requirements")
    if any(not re.fullmatch(r"[0-9a-f]{64}", value) for value in series.values()):
        raise ValueError("resolved data series fingerprints must be lowercase SHA-256")

    execution = resolved["execution"]
    if set(execution) != {
        "event_order",
        "cost_model_fingerprint",
        "calendar_fingerprint",
    }:
        raise ValueError("resolved execution must be complete and closed")
    if execution.get("event_order") != config["execution"]["event_order"]:
        raise ValueError("resolved execution must bind shared execution requirement")
    if any(
        not isinstance(execution[field], str)
        or re.fullmatch(r"[0-9a-f]{64}", execution[field]) is None
        for field in ("cost_model_fingerprint", "calendar_fingerprint")
    ):
        raise ValueError("resolved execution fingerprints must be lowercase SHA-256")

    if "backtest" in config:
        profile = resolved["backtest_profile"]
        if set(profile) != {"reference", "content"}:
            raise ValueError("backtest Profile must bind reference and complete content")
        if profile["reference"] != config["backtest"]["profile"]:
            raise ValueError("backtest Profile reference must bind selected content")
        _validate_schema_target(
            profile["content"], "profile.schema.json", "backtest Profile", backtest=True
        )
        _validate_shared_profile_agreement(config, profile["content"])
        if execution["cost_model_fingerprint"] != _fingerprint(profile["content"]["cost_model"]):
            raise ValueError("resolved cost model fingerprint must bind Profile content")
        if execution["calendar_fingerprint"] != _fingerprint(profile["content"]["calendar"]):
            raise ValueError("resolved calendar fingerprint must bind Profile content")

    if "live" in config:
        account = resolved["live_account_profile"]
        if set(account) != {"reference", "content"}:
            raise ValueError("live account must bind reference and complete content")
        if account["reference"] != config["live"]["account_profile"]:
            raise ValueError("live account reference must bind selected content")
        _validate_schema_target(
            account["content"], "live-account-profile.schema.json", "live account"
        )
        if account["content"]["account_id"] != account["reference"]:
            raise ValueError("live account reference must equal resolved account_id")


def _validate_shared_config_collection(
    configs: list[dict[str, object]],
    resolved_bundles: list[dict[str, object]],
    *,
    selected_mode: str,
) -> None:
    if not configs or len(configs) != len(resolved_bundles):
        raise ValueError("shared config collection must pair every config with one resolved bundle")
    if selected_mode not in {"backtest", "live"}:
        raise ValueError("shared config collection selected_mode must be backtest or live")

    global_assumption_fingerprints: set[str] = set()
    strategy_ids: set[str] = set()
    for config, resolved in zip(configs, resolved_bundles, strict=True):
        _validate_resolved_bundle_preflight(config, resolved)
        strategy_id = config["strategy_id"]
        if strategy_id in strategy_ids:
            raise ValueError(f"duplicate strategy_id in shared config collection: {strategy_id}")
        strategy_ids.add(strategy_id)
        if selected_mode not in config:
            raise ValueError(
                f"shared config collection requires {selected_mode} mode on every strategy"
            )
        global_assumptions: dict[str, object] = {
            "margin": config["margin"],
            "execution_requirement": config["execution"],
            "resolved_execution": resolved["execution"],
        }
        if selected_mode == "backtest":
            global_assumptions["backtest_profile"] = resolved["backtest_profile"]
        else:
            global_assumptions["live_account_profile"] = resolved["live_account_profile"]
        global_assumption_fingerprints.add(_fingerprint(global_assumptions))

    if len(global_assumption_fingerprints) != 1:
        raise ValueError(
            "all profile-owned global assumptions must agree; input order has no owner"
        )


def test_shared_contract_schemas_are_packaged_public_resources() -> None:
    schema_root = files("ohlryn").joinpath("schemas", "shared", "v1")

    assert all(schema_root.joinpath(name).is_file() for name in SHARED_SCHEMA_NAMES)


def test_shared_contract_schemas_are_closed_offline_draft_2020_12_resources() -> None:
    registry = _registry()
    for name in SHARED_SCHEMA_NAMES:
        schema = _load_schema(name)
        assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
        assert schema["$id"] == f"{SCHEMA_BASE_URI}{name}"
        Draft202012Validator.check_schema(schema)
        assert registry.contents(schema["$id"]) == schema

    for name in SURFACE_SCHEMAS.values():
        schema = _load_schema(name)
        assert schema["additionalProperties"] is False
        assert all("://" not in ref for ref in _walk_refs(schema))


def test_strategy_parameter_contracts_are_closed_packaged_target_metadata() -> None:
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$ref": f"{SCHEMA_BASE_URI}shared-contracts.schema.json#/$defs/parameterContracts",
    }
    validator = Draft202012Validator(schema, registry=_registry())
    contracts = _load_fixture("valid-resolved_fingerprint_inputs.json")["strategy_source"][
        "parameter_contracts"
    ]
    unknown_field = copy.deepcopy(contracts)
    unknown_field["lookback"]["producer"] = "schedule"
    invalid_kind = copy.deepcopy(contracts)
    invalid_kind["lookback"]["kind"] = "integer"
    invalid_effect = copy.deepcopy(contracts)
    invalid_effect["lookback"]["effect"] = "selective-recompute"
    user_authored_config = _load_fixture("valid-shared_strategy.json")
    user_authored_config["strategy"]["parameter_contracts"] = contracts
    user_config_validator = Draft202012Validator(
        _load_schema("shared-strategy-config.schema.json"), registry=_registry()
    )

    assert validator.is_valid(contracts)
    assert not validator.is_valid(unknown_field)
    assert not validator.is_valid(invalid_kind)
    assert not validator.is_valid(invalid_effect)
    assert not user_config_validator.is_valid(user_authored_config)


def test_valid_shared_contract_fixtures_match_each_public_surface() -> None:
    registry = _registry()
    for surface, schema_name in SURFACE_SCHEMAS.items():
        payload = _load_fixture(f"valid-{surface}.json")
        Draft202012Validator(_load_schema(schema_name), registry=registry).validate(payload)


@pytest.mark.parametrize(
    ("surface", "authoring_format"),
    [
        ("shared_strategy", "jsonc"),
        ("live_account", "jsonc"),
        ("parameter_schedule", "jsonc"),
        ("release_lock", "strict-json"),
    ],
)
def test_shared_surface_semantic_preflight_requires_exact_integer_schema_version(
    surface: str, authoring_format: str
) -> None:
    fixture_text = (FIXTURE_ROOT / f"valid-{surface}.json").read_text(encoding="utf-8")
    float_version_text = fixture_text.replace('"schema_version": 1', '"schema_version": 1.0', 1)
    parse = parse_jsonc if authoring_format == "jsonc" else _strict_load_json
    valid = parse(fixture_text)
    float_version = parse(float_version_text)
    validator = Draft202012Validator(_load_schema(SURFACE_SCHEMAS[surface]), registry=_registry())

    assert validator.is_valid(float_version)
    _validate_shared_surface_semantic_preflight(valid)
    with pytest.raises(ValueError, match="exact integer 1"):
        _validate_shared_surface_semantic_preflight(float_version)


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_release_lock_strict_json_rejects_nonfinite_before_contract_checks(
    constant: str,
) -> None:
    text = '{"schema_version": 1, "probe": ' + constant + "}"

    with pytest.raises(ValueError, match="non-finite"):
        _parse_release_lock_test_only(text)


def test_release_lock_strict_json_rejects_duplicate_keys_before_contract_checks() -> None:
    text = '{"schema_version": 1, "schema_version": 1.0}'

    with pytest.raises(ValueError, match="duplicate JSON key: schema_version"):
        _parse_release_lock_test_only(text)


def test_shared_strategy_modes_cannot_override_common_semantics() -> None:
    payload = _load_fixture("valid-shared_strategy.json")
    payload["live"]["risk_percent"] = 0.02
    validator = Draft202012Validator(
        _load_schema("shared-strategy-config.schema.json"), registry=_registry()
    )

    assert not validator.is_valid(payload)


def test_live_account_profile_accepts_env_names_and_rejects_secret_values() -> None:
    payload = _load_fixture("valid-live_account.json")
    validator = Draft202012Validator(
        _load_schema("live-account-profile.schema.json"), registry=_registry()
    )
    literal_secret = copy.deepcopy(payload)
    literal_secret["credentials"]["api_key"] = "literal-secret"
    invalid_env_name = copy.deepcopy(payload)
    invalid_env_name["credentials"]["api_key_env"] = "not-an-env-name"

    assert validator.is_valid(payload)
    assert not validator.is_valid(literal_secret)
    assert not validator.is_valid(invalid_env_name)


def test_parameter_schedule_values_are_numeric_or_boolean_and_effects_are_explicit() -> None:
    payload = _load_fixture("valid-parameter_schedule.json")
    validator = Draft202012Validator(
        _load_schema("parameter-schedule.schema.json"), registry=_registry()
    )
    string_parameter = copy.deepcopy(payload)
    string_parameter["entries"][0]["parameters"]["lookback"] = "20"
    missing_effects = copy.deepcopy(payload)
    del missing_effects["entries"][0]["effects"]
    invalid_effect = copy.deepcopy(payload)
    invalid_effect["entries"][0]["effects"]["lookback"] = "implicit-recompute"
    non_utc_boundary = copy.deepcopy(payload)
    non_utc_boundary["entries"][0]["start"] = "2026-01-01T09:00:00+09:00"

    assert validator.is_valid(payload)
    assert not validator.is_valid(string_parameter)
    assert not validator.is_valid(missing_effects)
    assert not validator.is_valid(invalid_effect)
    assert not validator.is_valid(non_utc_boundary)


def test_parameter_schedule_semantics_are_ordered_non_overlapping_half_open_intervals() -> None:
    payload = _load_fixture("valid-parameter_schedule.json")
    base_parameters = {"lookback": 20, "risk_enabled": True}
    parameter_contracts = {
        "lookback": {
            "kind": "number",
            "schedulable": True,
            "effect": "recompute-indicators",
        },
        "risk_enabled": {
            "kind": "boolean",
            "schedulable": True,
            "effect": "runtime-only",
        },
    }
    _validate_schedule_semantics(payload, base_parameters, parameter_contracts)

    invalid_end = copy.deepcopy(payload)
    invalid_end["entries"][0]["end"] = invalid_end["entries"][0]["start"]
    with pytest.raises(ValueError, match="start before end"):
        _validate_schedule_semantics(invalid_end, base_parameters, parameter_contracts)

    overlap = copy.deepcopy(payload)
    overlap["entries"].append(
        {
            "start": "2026-01-15T00:00:00Z",
            "end": "2026-03-01T00:00:00Z",
            "parameters": {"lookback": 30},
            "effects": {"lookback": "recompute-indicators"},
        }
    )
    with pytest.raises(ValueError, match="overlaps or is out of order"):
        _validate_schedule_semantics(overlap, base_parameters, parameter_contracts)

    mismatched_effects = copy.deepcopy(payload)
    mismatched_effects["entries"][0]["effects"].pop("risk_enabled")
    with pytest.raises(ValueError, match="effect keys must match"):
        _validate_schedule_semantics(mismatched_effects, base_parameters, parameter_contracts)

    non_utc = copy.deepcopy(payload)
    non_utc["entries"][0]["start"] = "2026-01-01T00:00:00+09:00"
    with pytest.raises(ValueError, match="RFC 3339 UTC"):
        _validate_schedule_semantics(non_utc, base_parameters, parameter_contracts)


def test_parameter_schedule_keys_and_types_bind_base_strategy_parameters() -> None:
    config = _load_fixture("valid-shared_strategy.json")
    resolved = _load_fixture("valid-resolved_fingerprint_inputs.json")

    unknown = copy.deepcopy(resolved)
    unknown_entry = unknown["parameter_schedule"]["content"]["entries"][0]
    unknown_entry["parameters"] = {"unknown_parameter": 7}
    unknown_entry["effects"] = {"unknown_parameter": "runtime-only"}
    with pytest.raises(ValueError, match="unknown strategy parameter"):
        _validate_resolved_bundle_preflight(config, unknown)

    bool_for_number = copy.deepcopy(resolved)
    bool_entry = bool_for_number["parameter_schedule"]["content"]["entries"][0]
    bool_entry["parameters"] = {"lookback": True}
    bool_entry["effects"] = {"lookback": "recompute-indicators"}
    with pytest.raises(ValueError, match="type must match base strategy parameter"):
        _validate_resolved_bundle_preflight(config, bool_for_number)

    number_for_bool_config = copy.deepcopy(config)
    number_for_bool_resolved = copy.deepcopy(resolved)
    number_for_bool_config["strategy"]["params"]["risk_enabled"] = True
    number_for_bool_resolved["strategy_config"]["params"]["risk_enabled"] = True
    number_for_bool_resolved["strategy_source"]["parameter_contracts"]["risk_enabled"] = {
        "kind": "boolean",
        "schedulable": True,
        "effect": "runtime-only",
    }
    number_for_bool_entry = number_for_bool_resolved["parameter_schedule"]["content"]["entries"][0]
    number_for_bool_entry["parameters"] = {"risk_enabled": 1}
    number_for_bool_entry["effects"] = {"risk_enabled": "runtime-only"}
    with pytest.raises(ValueError, match="type must match base strategy parameter"):
        _validate_resolved_bundle_preflight(number_for_bool_config, number_for_bool_resolved)

    int_for_float = copy.deepcopy(resolved)
    int_entry = int_for_float["parameter_schedule"]["content"]["entries"][0]
    int_entry["parameters"] = {"risk_percent": 1}
    int_entry["effects"] = {"risk_percent": "runtime-only"}
    _validate_resolved_bundle_preflight(config, int_for_float)

    float_for_int = copy.deepcopy(resolved)
    float_entry = float_for_int["parameter_schedule"]["content"]["entries"][0]
    float_entry["parameters"] = {"lookback": 20.0}
    float_entry["effects"] = {"lookback": "recompute-indicators"}
    _validate_resolved_bundle_preflight(config, float_for_int)


def test_strategy_parameter_contracts_are_schedule_effect_authority() -> None:
    config = _load_fixture("valid-shared_strategy.json")
    resolved = _load_fixture("valid-resolved_fingerprint_inputs.json")

    _validate_resolved_bundle_preflight(config, resolved)

    lookback_runtime_only = copy.deepcopy(resolved)
    lookback_runtime_only["parameter_schedule"]["content"]["entries"][0]["effects"]["lookback"] = (
        "runtime-only"
    )
    with pytest.raises(ValueError, match="effect must match strategy parameter contract"):
        _validate_resolved_bundle_preflight(config, lookback_runtime_only)

    risk_recompute = copy.deepcopy(resolved)
    risk_recompute["parameter_schedule"]["content"]["entries"][0]["effects"]["risk_percent"] = (
        "recompute-indicators"
    )
    with pytest.raises(ValueError, match="effect must match strategy parameter contract"):
        _validate_resolved_bundle_preflight(config, risk_recompute)

    missing_contract = copy.deepcopy(resolved)
    del missing_contract["strategy_source"]["parameter_contracts"]["lookback"]
    with pytest.raises(ValueError, match="missing strategy parameter contract"):
        _validate_resolved_bundle_preflight(config, missing_contract)

    not_schedulable = copy.deepcopy(resolved)
    not_schedulable["strategy_source"]["parameter_contracts"]["lookback"]["schedulable"] = False
    with pytest.raises(ValueError, match="not schedulable"):
        _validate_resolved_bundle_preflight(config, not_schedulable)


def test_strategy_parameter_contracts_bind_existing_base_parameter_kinds() -> None:
    config = _load_fixture("valid-shared_strategy.json")
    resolved = _load_fixture("valid-resolved_fingerprint_inputs.json")

    kind_drift = copy.deepcopy(resolved)
    kind_drift["strategy_source"]["parameter_contracts"]["lookback"]["kind"] = "boolean"
    with pytest.raises(ValueError, match="kind must match base strategy parameter"):
        _validate_resolved_bundle_preflight(config, kind_drift)

    unknown_contract = copy.deepcopy(resolved)
    unknown_contract["strategy_source"]["parameter_contracts"]["unknown"] = {
        "kind": "number",
        "schedulable": False,
        "effect": "runtime-only",
    }
    with pytest.raises(ValueError, match="unknown base strategy parameter"):
        _validate_resolved_bundle_preflight(config, unknown_contract)

    subset_config = copy.deepcopy(config)
    subset_resolved = copy.deepcopy(resolved)
    del subset_resolved["strategy_source"]["parameter_contracts"]["risk_percent"]
    schedule_entry = subset_resolved["parameter_schedule"]["content"]["entries"][0]
    del schedule_entry["parameters"]["risk_percent"]
    del schedule_entry["effects"]["risk_percent"]
    _validate_resolved_bundle_preflight(subset_config, subset_resolved)


def test_shared_strategy_requirements_assert_but_do_not_override_explicit_profile() -> None:
    config = _load_fixture("valid-shared_strategy.json")
    profile = json.loads(
        (
            Path(__file__).parent / "fixtures" / "backtest_schema" / "valid" / "profile.json"
        ).read_text(encoding="utf-8")
    )
    _validate_shared_profile_agreement(config, profile)

    mismatch = copy.deepcopy(config)
    mismatch["backtest"]["initial_capital"] = 20000
    with pytest.raises(ValueError, match="must equal profile account.initial_cash"):
        _validate_shared_profile_agreement(mismatch, profile)


def test_resolved_bundle_preflight_binds_complete_authoring_dependencies() -> None:
    config = _load_fixture("valid-shared_strategy.json")
    resolved = _load_fixture("valid-resolved_fingerprint_inputs.json")

    _validate_resolved_bundle_preflight(config, resolved)

    mutations: list[tuple[str, object]] = []

    loader_mismatch = copy.deepcopy(resolved)
    loader_mismatch["strategy_source"]["reference"] = "other.module:Strategy"
    mutations.append(("strategy loader reference", loader_mismatch))

    missing_schedule = copy.deepcopy(resolved)
    del missing_schedule["parameter_schedule"]
    mutations.append(("schedule reference presence", missing_schedule))

    orphan_schedule_config = copy.deepcopy(config)
    del orphan_schedule_config["parameter_schedule"]
    mutations.append(("schedule reference presence", (orphan_schedule_config, resolved)))

    incomplete_schedule = copy.deepcopy(resolved)
    del incomplete_schedule["parameter_schedule"]["content"]["provenance"]
    mutations.append(("parameter schedule", incomplete_schedule))

    overlapping_schedule = copy.deepcopy(resolved)
    overlapping_schedule["parameter_schedule"]["content"]["entries"].append(
        {
            "start": "2026-01-15T00:00:00Z",
            "end": "2026-03-01T00:00:00Z",
            "parameters": {"lookback": 30},
            "effects": {"lookback": "recompute-indicators"},
        }
    )
    mutations.append(("overlaps or is out of order", overlapping_schedule))

    missing_informative_series = copy.deepcopy(resolved)
    del missing_informative_series["data"]["resolved_series"]["BTC-USDT@4h"]
    mutations.append(("resolved data series", missing_informative_series))

    incomplete_profile = copy.deepcopy(resolved)
    del incomplete_profile["backtest_profile"]["content"]["cost_model"]
    mutations.append(("backtest Profile", incomplete_profile))

    cost_content_drift = copy.deepcopy(resolved)
    cost_content_drift["backtest_profile"]["content"]["cost_model"]["funding"]["enabled"] = False
    mutations.append(("cost model fingerprint", cost_content_drift))

    calendar_content_drift = copy.deepcopy(resolved)
    calendar_content_drift["backtest_profile"]["content"]["calendar"] = "us_rth"
    mutations.append(("calendar fingerprint", calendar_content_drift))

    account_reference_mismatch = copy.deepcopy(resolved)
    account_reference_mismatch["live_account_profile"]["content"]["account_id"] = "other"
    mutations.append(("live account reference", account_reference_mismatch))

    for expected, mutation in mutations:
        mutation_config, mutation_resolved = (
            mutation if isinstance(mutation, tuple) else (config, mutation)
        )
        with pytest.raises(ValueError, match=expected):
            _validate_resolved_bundle_preflight(mutation_config, mutation_resolved)


def test_fingerprints_canonicalize_equal_json_numeric_meanings() -> None:
    config = _load_fixture("valid-shared_strategy.json")
    resolved = _load_fixture("valid-resolved_fingerprint_inputs.json")
    integral_float_config = copy.deepcopy(config)
    integral_float_resolved = copy.deepcopy(resolved)

    integral_float_config["strategy"]["params"]["lookback"] = 20.0
    integral_float_config["data_requirements"]["required_history_bars"] = 500.0
    integral_float_config["margin"]["leverage"] = 3.0
    integral_float_config["backtest"]["initial_capital"] = 10000.0
    integral_float_config["live"]["capital_allocation"] = 10000.0
    integral_float_config["live"]["safety_limits"]["max_notional"] = 30000.0
    integral_float_config["live"]["safety_limits"]["max_open_positions"] = 4.0
    integral_float_resolved["strategy_config"]["params"]["lookback"] = 20.0
    integral_float_resolved["strategy_config"]["margin"]["leverage"] = 3.0
    integral_float_resolved["parameter_schedule"]["content"]["entries"][0]["parameters"][
        "lookback"
    ] = 20.0
    integral_float_resolved["data"]["requirements"]["required_history_bars"] = 500.0
    integral_float_resolved["backtest_profile"]["content"]["account"]["initial_cash"] = 10000.0
    integral_float_resolved["backtest_profile"]["content"]["account"]["margin"]["max_leverage"] = (
        3.0
    )

    _validate_resolved_bundle_preflight(config, resolved)
    _validate_resolved_bundle_preflight(integral_float_config, integral_float_resolved)
    assert _resolved_component_fingerprints(integral_float_resolved) == (
        _resolved_component_fingerprints(resolved)
    )
    assert _semantic_fingerprint(integral_float_resolved) == _semantic_fingerprint(resolved)
    for mode in ("backtest", "live"):
        assert _run_fingerprint(integral_float_config, integral_float_resolved, mode) == (
            _run_fingerprint(config, resolved, mode)
        )

    nonintegral_config = copy.deepcopy(config)
    nonintegral_resolved = copy.deepcopy(resolved)
    nonintegral_config["strategy"]["params"]["risk_percent"] = 0.0125
    nonintegral_resolved["strategy_config"]["params"]["risk_percent"] = 0.0125
    _validate_resolved_bundle_preflight(nonintegral_config, nonintegral_resolved)
    assert _semantic_fingerprint(nonintegral_resolved) != _semantic_fingerprint(resolved)


def _two_strategy_collection_inputs() -> tuple[
    dict[str, object], dict[str, object], dict[str, object], dict[str, object]
]:
    first_config = _load_fixture("valid-shared_strategy.json")
    first_resolved = _load_fixture("valid-resolved_fingerprint_inputs.json")
    second_config = copy.deepcopy(first_config)
    second_resolved = copy.deepcopy(first_resolved)

    eth_instrument = copy.deepcopy(first_resolved["backtest_profile"]["content"]["instruments"][0])
    eth_instrument["id"] = "ETH-USDT"
    eth_instrument["currency"] = "ETH"
    for resolved in (first_resolved, second_resolved):
        resolved["backtest_profile"]["content"]["instruments"].append(copy.deepcopy(eth_instrument))

    second_config["strategy_id"] = "momentum-eth"
    second_config["strategy"]["loader"] = "my_strategies.eth:MomentumStrategy"
    second_config["strategy"]["params"]["lookback"] = 30
    second_config["instrument_ids"] = ["ETH-USDT"]
    second_config["data_requirements"] = {
        "primary_timeframe": "1h",
        "informative_timeframes": ["4h"],
        "required_history_bars": 700,
        "event_timing": "closed-candle-only",
    }
    second_config["parameter_schedule"]["source"] = "momentum-eth.schedule.jsonc"

    second_resolved["strategy_source"] = {
        "reference": second_config["strategy"]["loader"],
        "language": "python",
        "content": "class EthMomentumStrategy:\n    pass\n",
        "parameter_contracts": copy.deepcopy(
            first_resolved["strategy_source"]["parameter_contracts"]
        ),
    }
    second_resolved["strategy_config"] = {
        "schema_version": 1,
        "strategy_id": second_config["strategy_id"],
        "params": second_config["strategy"]["params"],
        "instrument_ids": second_config["instrument_ids"],
        "margin": second_config["margin"],
    }
    second_resolved["parameter_schedule"]["reference"] = second_config["parameter_schedule"][
        "source"
    ]
    second_resolved["parameter_schedule"]["content"]["schedule_id"] = "momentum-eth-wfa"
    second_resolved["parameter_schedule"]["content"]["strategy_id"] = second_config["strategy_id"]
    second_resolved["parameter_schedule"]["content"]["entries"][0]["parameters"]["lookback"] = 30
    second_resolved["data"] = {
        "requirements": second_config["data_requirements"],
        "resolved_series": {
            "ETH-USDT@1h": "2" * 64,
            "ETH-USDT@4h": "3" * 64,
        },
    }
    return first_config, first_resolved, second_config, second_resolved


def test_multi_config_composition_has_no_first_file_global_owner() -> None:
    first_config, first_resolved, second_config, second_resolved = _two_strategy_collection_inputs()
    _validate_resolved_bundle_preflight(first_config, first_resolved)
    _validate_resolved_bundle_preflight(second_config, second_resolved)
    _validate_shared_config_collection(
        [first_config, second_config],
        [first_resolved, second_resolved],
        selected_mode="backtest",
    )
    _validate_shared_config_collection(
        [second_config, first_config],
        [second_resolved, first_resolved],
        selected_mode="backtest",
    )

    conflicts: list[tuple[str, dict[str, object], dict[str, object]]] = []

    profile_reference_config = copy.deepcopy(second_config)
    profile_reference_resolved = copy.deepcopy(second_resolved)
    profile_reference_config["backtest"]["profile"] = "profiles/other.jsonc"
    profile_reference_resolved["backtest_profile"]["reference"] = "profiles/other.jsonc"
    conflicts.append(("backtest", profile_reference_config, profile_reference_resolved))

    capital_config = copy.deepcopy(second_config)
    capital_resolved = copy.deepcopy(second_resolved)
    capital_config["backtest"]["initial_capital"] = 20000
    capital_resolved["backtest_profile"]["content"]["account"]["initial_cash"] = 20000
    conflicts.append(("backtest", capital_config, capital_resolved))

    margin_config = copy.deepcopy(second_config)
    margin_resolved = copy.deepcopy(second_resolved)
    margin_config["margin"]["leverage"] = 2
    margin_resolved["strategy_config"]["margin"]["leverage"] = 2
    margin_resolved["backtest_profile"]["content"]["account"]["margin"]["max_leverage"] = 2
    conflicts.append(("backtest", margin_config, margin_resolved))
    conflicts.append(("live", margin_config, margin_resolved))

    execution_resolved = copy.deepcopy(second_resolved)
    execution_resolved["backtest_profile"]["content"]["cost_model"]["funding"]["enabled"] = False
    execution_resolved["execution"]["cost_model_fingerprint"] = _fingerprint(
        execution_resolved["backtest_profile"]["content"]["cost_model"]
    )
    conflicts.append(("backtest", copy.deepcopy(second_config), execution_resolved))
    conflicts.append(("live", copy.deepcopy(second_config), execution_resolved))

    registry_resolved = copy.deepcopy(second_resolved)
    extra_instrument = copy.deepcopy(
        registry_resolved["backtest_profile"]["content"]["instruments"][0]
    )
    extra_instrument["id"] = "SOL-USDT"
    extra_instrument["currency"] = "SOL"
    registry_resolved["backtest_profile"]["content"]["instruments"].append(extra_instrument)
    conflicts.append(("backtest", copy.deepcopy(second_config), registry_resolved))

    data_owner_resolved = copy.deepcopy(second_resolved)
    data_owner_resolved["backtest_profile"]["content"]["data"]["source"] = "other-store"
    conflicts.append(("backtest", copy.deepcopy(second_config), data_owner_resolved))

    account_config = copy.deepcopy(second_config)
    account_resolved = copy.deepcopy(second_resolved)
    account_config["live"]["account_profile"] = "binance-other"
    account_resolved["live_account_profile"]["reference"] = "binance-other"
    account_resolved["live_account_profile"]["content"]["account_id"] = "binance-other"
    conflicts.append(("live", account_config, account_resolved))

    for selected_mode, conflicting_config, conflicting_resolved in conflicts:
        _validate_resolved_bundle_preflight(conflicting_config, conflicting_resolved)
        with pytest.raises(ValueError, match="global assumptions"):
            _validate_shared_config_collection(
                [first_config, conflicting_config],
                [first_resolved, conflicting_resolved],
                selected_mode=selected_mode,
            )
        with pytest.raises(ValueError, match="global assumptions"):
            _validate_shared_config_collection(
                [conflicting_config, first_config],
                [conflicting_resolved, first_resolved],
                selected_mode=selected_mode,
            )


def test_multi_config_composition_compares_only_selected_mode_globals() -> None:
    first_config, first_resolved, second_config, second_resolved = _two_strategy_collection_inputs()

    different_live_config = copy.deepcopy(second_config)
    different_live_resolved = copy.deepcopy(second_resolved)
    different_live_config["live"]["account_profile"] = "binance-other"
    different_live_config["live"]["capital_allocation"] = 5000
    different_live_resolved["live_account_profile"]["reference"] = "binance-other"
    different_live_resolved["live_account_profile"]["content"]["account_id"] = "binance-other"
    for configs, bundles in (
        (
            [first_config, different_live_config],
            [first_resolved, different_live_resolved],
        ),
        (
            [different_live_config, first_config],
            [different_live_resolved, first_resolved],
        ),
    ):
        _validate_shared_config_collection(configs, bundles, selected_mode="backtest")

    backtest_only_config = copy.deepcopy(second_config)
    backtest_only_resolved = copy.deepcopy(second_resolved)
    del backtest_only_config["live"]
    del backtest_only_resolved["live_account_profile"]
    _validate_shared_config_collection(
        [first_config, backtest_only_config],
        [first_resolved, backtest_only_resolved],
        selected_mode="backtest",
    )

    different_backtest_config = copy.deepcopy(second_config)
    different_backtest_resolved = copy.deepcopy(second_resolved)
    different_backtest_config["backtest"]["profile"] = "profiles/other.jsonc"
    different_backtest_resolved["backtest_profile"]["reference"] = "profiles/other.jsonc"
    for configs, bundles in (
        (
            [first_config, different_backtest_config],
            [first_resolved, different_backtest_resolved],
        ),
        (
            [different_backtest_config, first_config],
            [different_backtest_resolved, first_resolved],
        ),
    ):
        _validate_shared_config_collection(configs, bundles, selected_mode="live")

    live_only_config = copy.deepcopy(second_config)
    live_only_resolved = copy.deepcopy(second_resolved)
    del live_only_config["backtest"]
    del live_only_resolved["backtest_profile"]
    _validate_shared_config_collection(
        [live_only_config, first_config],
        [live_only_resolved, first_resolved],
        selected_mode="live",
    )


def test_multi_config_composition_rejects_duplicate_strategy_ids_in_both_orders() -> None:
    first_config, first_resolved, second_config, second_resolved = _two_strategy_collection_inputs()
    second_config["strategy_id"] = first_config["strategy_id"]
    second_resolved["strategy_config"]["strategy_id"] = first_config["strategy_id"]
    second_resolved["parameter_schedule"]["content"]["strategy_id"] = first_config["strategy_id"]

    for configs, bundles in (
        ([first_config, second_config], [first_resolved, second_resolved]),
        ([second_config, first_config], [second_resolved, first_resolved]),
    ):
        with pytest.raises(ValueError, match="duplicate strategy_id"):
            _validate_shared_config_collection(configs, bundles, selected_mode="backtest")


def test_release_lock_is_a_closed_verified_artifact_projection() -> None:
    payload = _parse_release_lock_test_only(
        (FIXTURE_ROOT / "valid-release_lock.json").read_text(encoding="utf-8")
    )
    config = _load_fixture("valid-shared_strategy.json")
    resolved = _load_fixture("valid-resolved_fingerprint_inputs.json")
    projection_inputs = _load_fixture("valid-release-projection-inputs.json")
    validator = Draft202012Validator(_load_schema("release-lock.schema.json"), registry=_registry())
    user_override = copy.deepcopy(payload)
    user_override["strategy"] = {"params": {"lookback": 99}}
    unverified = copy.deepcopy(payload)
    unverified["verification"]["verdict"] = "pending"

    assert validator.is_valid(payload)
    assert not validator.is_valid(user_override)
    assert not validator.is_valid(unverified)
    component_fingerprints = _resolved_component_fingerprints(resolved)
    assert {
        field: payload[field]
        for field in (
            "strategy_source_fingerprint",
            "strategy_config_fingerprint",
            "parameter_schedule_fingerprint",
            "data_fingerprint",
            "execution_fingerprint",
        )
    } == component_fingerprints
    assert payload["semantic_fingerprint"] == _semantic_fingerprint(resolved)
    assert payload["verified_run_fingerprint"] == _run_fingerprint(config, resolved, "backtest")
    _validate_release_lock_projection_preflight(
        payload, config, resolved, "backtest", projection_inputs
    )

    leaf_mutations = (
        (("schema_version",), 1.0),
        (("strategy_source_fingerprint",), "0" * 64),
        (("strategy_config_fingerprint",), "0" * 64),
        (("parameter_schedule_fingerprint",), "0" * 64),
        (("data_fingerprint",), "0" * 64),
        (("execution_fingerprint",), "0" * 64),
        (("semantic_fingerprint",), "0" * 64),
        (("verified_run_fingerprint",), "0" * 64),
        (("engine", "package_version"), "0.0.1a1"),
        (("engine", "build_version"), "build-other"),
        (("engine", "build_fingerprint"), "0" * 64),
        (("generated_from", "run_id"), "run-other"),
        (("generated_from", "manifest_fingerprint"), "0" * 64),
        (("verification", "artifact_fingerprint"), "0" * 64),
        (("verification", "verdict"), "pending"),
    )
    for path, replacement in leaf_mutations:
        drifted_lock = copy.deepcopy(payload)
        owner = drifted_lock
        for part in path[:-1]:
            owner = owner[part]
        owner[path[-1]] = replacement
        with pytest.raises(ValueError):
            _validate_release_lock_projection_preflight(
                drifted_lock, config, resolved, "backtest", projection_inputs
            )

    artifact_mismatches = (
        ("verified_run_fingerprint", "0" * 64),
        ("semantic_fingerprint", "0" * 64),
    )
    for field, replacement in artifact_mismatches:
        drifted_inputs = copy.deepcopy(projection_inputs)
        drifted_inputs["verified_run_artifact"][field] = replacement
        if field == "verified_run_fingerprint":
            drifted_inputs["verification_receipt"]["subject"][field] = replacement
        with pytest.raises(ValueError, match=field):
            _validate_release_lock_projection_preflight(
                payload, config, resolved, "backtest", drifted_inputs
            )

    for field in COMPONENT_FINGERPRINT_FIELDS.values():
        drifted_inputs = copy.deepcopy(projection_inputs)
        drifted_inputs["verified_run_artifact"]["component_fingerprints"][field] = "0" * 64
        with pytest.raises(ValueError, match=field):
            _validate_release_lock_projection_preflight(
                payload, config, resolved, "backtest", drifted_inputs
            )


def test_release_projection_rejects_co_mutated_unrelated_provenance() -> None:
    release_lock = _load_fixture("valid-release_lock.json")
    config = _load_fixture("valid-shared_strategy.json")
    resolved = _load_fixture("valid-resolved_fingerprint_inputs.json")
    projection_inputs = _load_fixture("valid-release-projection-inputs.json")

    unrelated_engine_inputs = copy.deepcopy(projection_inputs)
    unrelated_engine_lock = copy.deepcopy(release_lock)
    unrelated_engine = {
        "package_version": "9.9.9",
        "build_version": "unrelated-build",
        "build_fingerprint": "0" * 64,
    }
    unrelated_engine_inputs["engine_build"] = unrelated_engine
    unrelated_engine_lock["engine"] = unrelated_engine
    with pytest.raises(ValueError, match="originating RunArtifact engine"):
        _validate_release_lock_projection_preflight(
            unrelated_engine_lock,
            config,
            resolved,
            "backtest",
            unrelated_engine_inputs,
        )

    unrelated_receipt_inputs = copy.deepcopy(projection_inputs)
    unrelated_receipt_lock = copy.deepcopy(release_lock)
    unrelated_receipt_inputs["verification_receipt"]["subject"]["run_id"] = "run-other"
    unrelated_receipt_inputs["verification_receipt"]["artifact_fingerprint"] = "0" * 64
    unrelated_receipt_lock["verification"]["artifact_fingerprint"] = "0" * 64
    with pytest.raises(ValueError, match="verification receipt subject"):
        _validate_release_lock_projection_preflight(
            unrelated_receipt_lock,
            config,
            resolved,
            "backtest",
            unrelated_receipt_inputs,
        )


def test_production_combined_and_live_only_bundles_bind_verified_release_meaning() -> None:
    verified_config = _load_fixture("valid-shared_strategy.json")
    verified_resolved = _load_fixture("valid-resolved_fingerprint_inputs.json")
    release_lock = _load_fixture("valid-release_lock.json")
    projection_inputs = _load_fixture("valid-release-projection-inputs.json")

    _validate_verified_release_bound_live_preflight(
        verified_config,
        verified_resolved,
        release_lock,
        verified_config,
        verified_resolved,
        "backtest",
        projection_inputs,
    )

    combined_with_unrelated_backtest = copy.deepcopy(verified_config)
    combined_with_unrelated_backtest_resolved = copy.deepcopy(verified_resolved)
    combined_with_unrelated_backtest["backtest"]["profile"] = "profiles/other.jsonc"
    combined_with_unrelated_backtest_resolved["backtest_profile"]["reference"] = (
        "profiles/other.jsonc"
    )
    combined_with_unrelated_backtest_resolved["backtest_profile"]["content"]["workspace"] = {
        "label": "unrelated-backtest"
    }
    _validate_verified_release_bound_live_preflight(
        combined_with_unrelated_backtest,
        combined_with_unrelated_backtest_resolved,
        release_lock,
        verified_config,
        verified_resolved,
        "backtest",
        projection_inputs,
    )

    live_config = copy.deepcopy(verified_config)
    live_resolved = copy.deepcopy(verified_resolved)
    del live_config["backtest"]
    del live_resolved["backtest_profile"]

    _validate_verified_release_bound_live_preflight(
        live_config,
        live_resolved,
        release_lock,
        verified_config,
        verified_resolved,
        "backtest",
        projection_inputs,
    )

    fabricated = copy.deepcopy(live_resolved)
    fabricated["execution"]["cost_model_fingerprint"] = "0" * 64
    fabricated["execution"]["calendar_fingerprint"] = "1" * 64
    _validate_resolved_bundle_preflight(live_config, fabricated)
    with pytest.raises(ValueError, match="verified release execution_fingerprint"):
        _validate_verified_release_bound_live_preflight(
            live_config,
            fabricated,
            release_lock,
            verified_config,
            verified_resolved,
            "backtest",
            projection_inputs,
        )


def test_semantic_and_mode_specific_run_fingerprints_have_distinct_ownership() -> None:
    config = _load_fixture("valid-shared_strategy.json")
    resolved = _load_fixture("valid-resolved_fingerprint_inputs.json")
    semantic = _semantic_fingerprint(resolved)

    for component in SEMANTIC_COMPONENTS:
        drift = copy.deepcopy(resolved)
        if component == "strategy_source":
            drift[component]["content"] += "# drift\n"
        elif component == "strategy_config":
            drift[component]["params"]["lookback"] = 21
        elif component == "parameter_schedule":
            drift[component]["content"]["entries"][0]["parameters"]["lookback"] = 21
        elif component == "data":
            drift[component]["resolved_series"]["BTC-USDT@15m"] = "0" * 64
        else:
            drift[component]["cost_model_fingerprint"] = "0" * 64
        assert _semantic_fingerprint(drift) != semantic, component
        assert _run_fingerprint(config, drift, "backtest") != _run_fingerprint(
            config, resolved, "backtest"
        )
        assert _run_fingerprint(config, drift, "live") != _run_fingerprint(config, resolved, "live")

    renamed_references = copy.deepcopy(config)
    renamed_references["strategy"]["loader"] = "renamed.module:MomentumStrategy"
    renamed_references["parameter_schedule"]["source"] = "renamed.schedule.jsonc"
    renamed_references["backtest"]["profile"] = "profiles/renamed.jsonc"
    renamed_references["live"]["account_profile"] = "renamed-account-id"
    renamed_resolved_reference = copy.deepcopy(resolved)
    renamed_resolved_reference["strategy_source"]["reference"] = "renamed.module:MomentumStrategy"
    assert _resolved_component_fingerprints(renamed_resolved_reference) == (
        _resolved_component_fingerprints(resolved)
    )
    assert _semantic_fingerprint(resolved) == semantic
    assert _run_fingerprint(renamed_references, resolved, "backtest") == _run_fingerprint(
        config, resolved, "backtest"
    )
    assert _run_fingerprint(renamed_references, resolved, "live") == _run_fingerprint(
        config, resolved, "live"
    )

    for profile_component, mode in (
        ("backtest_profile", "backtest"),
        ("live_account_profile", "live"),
    ):
        drift = copy.deepcopy(resolved)
        if mode == "backtest":
            drift[profile_component]["content"]["workspace"]["label"] = "changed"
        else:
            drift[profile_component]["content"]["position_mode"] = "one-way"
        assert _semantic_fingerprint(drift) == semantic
        assert _run_fingerprint(config, drift, mode) != _run_fingerprint(config, resolved, mode)
        unaffected_mode = "live" if mode == "backtest" else "backtest"
        assert _run_fingerprint(config, drift, unaffected_mode) == _run_fingerprint(
            config, resolved, unaffected_mode
        )


def test_parameter_contract_metadata_drift_requires_new_verification_artifact() -> None:
    config = _load_fixture("valid-shared_strategy.json")
    resolved = _load_fixture("valid-resolved_fingerprint_inputs.json")
    baseline = copy.deepcopy(resolved)
    baseline_entry = baseline["parameter_schedule"]["content"]["entries"][0]
    del baseline_entry["parameters"]["risk_percent"]
    del baseline_entry["effects"]["risk_percent"]
    drift = copy.deepcopy(baseline)
    drift["strategy_source"]["parameter_contracts"]["risk_percent"]["schedulable"] = False

    baseline_components = _resolved_component_fingerprints(baseline)
    drift_components = _resolved_component_fingerprints(drift)
    assert (
        baseline_components["strategy_source_fingerprint"]
        != drift_components["strategy_source_fingerprint"]
    )
    for field in set(COMPONENT_FINGERPRINT_FIELDS.values()) - {"strategy_source_fingerprint"}:
        assert baseline_components[field] == drift_components[field]
    assert _semantic_fingerprint(baseline) != _semantic_fingerprint(drift)

    release_lock = _load_fixture("valid-release_lock.json")
    projection_inputs = _load_fixture("valid-release-projection-inputs.json")
    semantic = _semantic_fingerprint(baseline)
    verified_run = _run_fingerprint(config, baseline, "backtest")
    release_lock.update(baseline_components)
    release_lock["semantic_fingerprint"] = semantic
    release_lock["verified_run_fingerprint"] = verified_run
    artifact = projection_inputs["verified_run_artifact"]
    artifact["component_fingerprints"] = baseline_components
    artifact["semantic_fingerprint"] = semantic
    artifact["verified_run_fingerprint"] = verified_run
    projection_inputs["verification_receipt"]["subject"]["verified_run_fingerprint"] = verified_run
    _validate_release_lock_projection_preflight(
        release_lock, config, baseline, "backtest", projection_inputs
    )

    with pytest.raises(ValueError, match="strategy_source_fingerprint"):
        _validate_release_lock_projection_preflight(
            release_lock, config, drift, "backtest", projection_inputs
        )

    live_config = copy.deepcopy(config)
    live_resolved = copy.deepcopy(drift)
    del live_config["backtest"]
    del live_resolved["backtest_profile"]
    with pytest.raises(ValueError, match="verified release strategy_source_fingerprint"):
        _validate_verified_release_bound_live_preflight(
            live_config,
            live_resolved,
            release_lock,
            config,
            baseline,
            "backtest",
            projection_inputs,
        )


def test_resolved_fingerprint_inputs_preserve_optional_schedule_as_null() -> None:
    config = _load_fixture("valid-shared_strategy.json")
    resolved = _load_fixture("valid-resolved_fingerprint_inputs.json")
    del config["parameter_schedule"]
    del resolved["parameter_schedule"]

    components = _resolved_component_fingerprints(resolved)

    assert components["parameter_schedule_fingerprint"] is None
    assert len(_semantic_fingerprint(resolved)) == 64
    assert len(_run_fingerprint(config, resolved, "backtest")) == 64


def test_shared_contract_document_closes_ownership_and_non_executable_boundaries() -> None:
    repository = Path(__file__).parents[1]
    document_path = repository / "spec" / "shared-backtest-live-config.md"
    documentation = document_path.read_text(encoding="utf-8")
    target_index = (repository / "spec" / "README.md").read_text(encoding="utf-8")
    normalized = " ".join(documentation.split())

    assert "shared-backtest-live-config.md" in target_index
    for statement in (
        "StrategyDataRequirements",
        "ParameterScheduleSpec",
        "LiveAccountProfile",
        "release.lock",
        "environment-variable names",
        "first-file winner",
        "selected execution mode",
        "duplicate strategy IDs",
        "Profile-owned global requirement",
        "strategy-local and may differ",
        "semantic_fingerprint",
        "run_fingerprint",
        "resolved component",
        "same-reference content drift",
        "exact-integer rule",
        "start-inclusive and end-exclusive",
        "strict JSON projection",
        "rejects duplicate keys and non-finite numbers",
        "numerically equal JSON meanings",
        "release-bound production live",
        "originating RunArtifact engine identity",
        "verification receipt subject",
        "strategy implementation is the canonical authority",
        "parameter_contracts",
        "metadata may be a subset",
        "whole selected strategy indicator state",
        "next evaluation",
        "dependency graph",
        "audit/replay",
        "unsupported",
    ):
        assert statement in normalized


def test_shared_target_contracts_remain_outside_the_supported_backtest_slice() -> None:
    from ohlryn.strategy.capabilities import CapabilityState, load_capability_manifest

    manifest = load_capability_manifest()
    # Each pair is a scope marker and the neighbouring surface that scope does
    # not reach. A supported state here must never be read as covering the
    # second term.
    supported_scope_terms = {
        "config.backtest_spec": ("backtest", "deployment"),
        "account.instrument": ("backtest", "live"),
        "data.candle_frame": ("backtest", "reaggregat"),
        "report.run_artifact": ("run", "release"),
    }
    for capability_id, terms in supported_scope_terms.items():
        capability = manifest.capabilities[capability_id]
        assert capability.state is CapabilityState.SUPPORTED
        assert all(term in capability.notes.lower() for term in terms)

    # Producing a schedule is supported; deciding what a parameter means is
    # still not, and the note has to keep saying so.
    orchestration = manifest.capabilities["wfa.orchestration"]
    assert orchestration.state is CapabilityState.SUPPORTED
    for term in ("ParameterScheduleSpec", "schedule", "not authority"):
        assert term in orchestration.notes

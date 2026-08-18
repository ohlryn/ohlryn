"""Deployment target, immutable plan, and lifecycle target contracts."""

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

DEPLOYMENT_SCHEMA_NAMES = (
    "deployment-target.schema.json",
    "deployment-plan.schema.json",
    "deployment-receipt.schema.json",
)
REGISTRY_SCHEMA_NAMES = (
    "shared-contracts.schema.json",
    "shared-strategy-config.schema.json",
    "live-account-profile.schema.json",
    "parameter-schedule.schema.json",
    "release-lock.schema.json",
    *DEPLOYMENT_SCHEMA_NAMES,
)
BACKTEST_SCHEMA_NAMES = (
    "common.schema.json",
    "complete-config.schema.json",
    "profile.schema.json",
    "strategy-config.schema.json",
)
SCHEMA_BASE_URI = "https://ohlryn.github.io/ohlryn/schemas/shared/v1/"
UTC_INSTANT_PATTERN = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:Z|\+00:00)$"
)
FIXTURE_ROOT = Path(__file__).parent / "fixtures" / "shared_config"


def _load_schema(name: str) -> dict[str, object]:
    root = files("ohlryn").joinpath("schemas", "shared", "v1")
    value = json.loads(root.joinpath(name).read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def _load_fixture(name: str) -> dict[str, object]:
    value = json.loads((FIXTURE_ROOT / name).read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def _load_backtest_schema(name: str) -> dict[str, object]:
    root = files("ohlryn").joinpath("schemas", "backtest", "v1")
    value = json.loads(root.joinpath(name).read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def _registry() -> Registry:
    return Registry().with_resources(
        (
            _load_schema(name)["$id"],
            DRAFT202012.create_resource(_load_schema(name)),
        )
        for name in REGISTRY_SCHEMA_NAMES
    )


def _backtest_registry() -> Registry:
    return Registry().with_resources(
        (
            _load_backtest_schema(name)["$id"],
            DRAFT202012.create_resource(_load_backtest_schema(name)),
        )
        for name in BACKTEST_SCHEMA_NAMES
    )


def _require_exact_root_schema_version(payload: dict[str, object]) -> None:
    if type(payload.get("schema_version")) is not int or payload["schema_version"] != 1:
        raise ValueError("schema_version must be exact integer 1")


def _validate(payload: dict[str, object], schema_name: str) -> None:
    try:
        Draft202012Validator(_load_schema(schema_name), registry=_registry()).validate(payload)
    except ValidationError as exc:
        raise ValueError(f"{schema_name} validation failed: {exc.message}") from None
    _require_exact_root_schema_version(payload)


def _strict_load_json(text: str) -> dict[str, object]:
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

    payload = json.loads(
        text,
        object_pairs_hook=unique_object,
        parse_constant=reject_constant,
        parse_float=finite_float,
    )
    if not isinstance(payload, dict):
        raise ValueError("generated deployment artifact must be an object")
    return payload


def _canonicalize_numbers(value: object) -> object:
    if isinstance(value, dict):
        return {key: _canonicalize_numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_canonicalize_numbers(item) for item in value]
    if type(value) is float and value.is_integer():
        return int(value)
    return value


def _fingerprint(value: object) -> str:
    encoded = json.dumps(
        _canonicalize_numbers(value),
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def _component_fingerprints(resolved: dict[str, object]) -> dict[str, str | None]:
    source = resolved["strategy_source"]
    values = {
        "strategy_source_fingerprint": {
            "language": source["language"],
            "content": source["content"],
            "parameter_contracts": source["parameter_contracts"],
        },
        "strategy_config_fingerprint": resolved["strategy_config"],
        "parameter_schedule_fingerprint": resolved["parameter_schedule"]["content"]
        if "parameter_schedule" in resolved
        else None,
        "data_fingerprint": resolved["data"],
        "execution_fingerprint": resolved["execution"],
    }
    return {
        field: None if value is None else _fingerprint(value) for field, value in values.items()
    }


def _semantic_fingerprint(resolved: dict[str, object]) -> str:
    return _fingerprint({"schema_version": 1, **_component_fingerprints(resolved)})


def _selected_live_run_fingerprint(config: dict[str, object], resolved: dict[str, object]) -> str:
    mode_input = {
        field: value
        for field, value in config["live"].items()
        if field not in {"account_profile", "deployment_target"}
    }
    return _fingerprint(
        {
            "mode": "live",
            "semantic_fingerprint": _semantic_fingerprint(resolved),
            "mode_input": mode_input,
            "resolved_profile_fingerprint": _fingerprint(
                resolved["live_account_profile"]["content"]
            ),
        }
    )


def _selected_backtest_run_fingerprint(
    config: dict[str, object], resolved: dict[str, object]
) -> str:
    mode_input = {field: value for field, value in config["backtest"].items() if field != "profile"}
    return _fingerprint(
        {
            "mode": "backtest",
            "semantic_fingerprint": _semantic_fingerprint(resolved),
            "mode_input": mode_input,
            "resolved_profile_fingerprint": _fingerprint(resolved["backtest_profile"]["content"]),
        }
    )


def _validate_schema_target(
    payload: dict[str, object], schema_name: str, label: str, *, backtest: bool = False
) -> None:
    schema = _load_backtest_schema(schema_name) if backtest else _load_schema(schema_name)
    registry = _backtest_registry() if backtest else _registry()
    try:
        Draft202012Validator(schema, registry=registry).validate(payload)
    except ValidationError:
        raise ValueError(f"{label} must satisfy its complete public schema") from None
    _require_exact_root_schema_version(payload)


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
            if base_kind is None or scheduled_kind != base_kind:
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


def _validate_resolved_bundle_preflight(
    config: dict[str, object], resolved: dict[str, object]
) -> None:
    _validate_schema_target(config, "shared-strategy-config.schema.json", "shared strategy")
    expected_components = {"strategy_source", "strategy_config", "data", "execution"}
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
    if any(
        not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
        for value in series.values()
    ):
        raise ValueError("resolved data series fingerprints must be lowercase SHA-256")

    execution = resolved["execution"]
    if set(execution) != {
        "event_order",
        "cost_model_fingerprint",
        "calendar_fingerprint",
    }:
        raise ValueError("resolved execution must be complete and closed")
    if execution["event_order"] != config["execution"]["event_order"]:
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


def _validate_verified_release_chain(
    release_lock: dict[str, object],
    verified_config: dict[str, object],
    verified_resolved: dict[str, object],
    verified_mode: str,
    projection_inputs: dict[str, object],
) -> None:
    if verified_mode not in {"backtest", "live"}:
        raise ValueError("verified mode must be backtest or live")
    _validate_resolved_bundle_preflight(verified_config, verified_resolved)
    if set(projection_inputs) != {
        "verified_run_artifact",
        "engine_build",
        "verification_receipt",
    }:
        raise ValueError("verified chain inputs must be complete and closed")
    artifact = projection_inputs["verified_run_artifact"]
    engine = projection_inputs["engine_build"]
    receipt = projection_inputs["verification_receipt"]
    if set(artifact) != {
        "run_id",
        "manifest_fingerprint",
        "verified_run_fingerprint",
        "semantic_fingerprint",
        "engine",
        "component_fingerprints",
    }:
        raise ValueError("verified RunArtifact must be complete and closed")
    if set(engine) != {"package_version", "build_version", "build_fingerprint"}:
        raise ValueError("engine build receipt must be complete and closed")
    if set(artifact["engine"]) != set(engine):
        raise ValueError("verified RunArtifact engine must be complete and closed")
    if set(receipt) != {"subject", "artifact_fingerprint", "verdict"}:
        raise ValueError("verification receipt must be complete and closed")
    if set(receipt["subject"]) != {
        "run_id",
        "manifest_fingerprint",
        "verified_run_fingerprint",
    }:
        raise ValueError("verification receipt subject must be complete and closed")
    components = _component_fingerprints(verified_resolved)
    semantic = _semantic_fingerprint(verified_resolved)
    verified_run = (
        _selected_backtest_run_fingerprint(verified_config, verified_resolved)
        if verified_mode == "backtest"
        else _selected_live_run_fingerprint(verified_config, verified_resolved)
    )
    if artifact["component_fingerprints"] != components:
        raise ValueError("verified RunArtifact components must match deployment bundle")
    if artifact["semantic_fingerprint"] != semantic:
        raise ValueError("verified RunArtifact semantic meaning must match deployment bundle")
    if artifact["verified_run_fingerprint"] != verified_run:
        raise ValueError("verified RunArtifact run fingerprint must match originating run")
    if artifact["engine"] != engine:
        raise ValueError("verified RunArtifact engine must match build receipt")
    expected_subject = {
        "run_id": artifact["run_id"],
        "manifest_fingerprint": artifact["manifest_fingerprint"],
        "verified_run_fingerprint": artifact["verified_run_fingerprint"],
    }
    if receipt["subject"] != expected_subject:
        raise ValueError("verification receipt must bind originating RunArtifact")
    expected_lock = {
        "schema_version": 1,
        **components,
        "semantic_fingerprint": semantic,
        "verified_run_fingerprint": verified_run,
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
    if release_lock != expected_lock:
        raise ValueError("release.lock must exactly project verified RunArtifact chain")


def _project_plan(
    config: dict[str, object],
    resolved: dict[str, object],
    resolved_target: dict[str, object],
    release_lock: dict[str, object] | None,
    engine: dict[str, object],
    projection_inputs: dict[str, object] | None = None,
    verified_config: dict[str, object] | None = None,
    verified_resolved: dict[str, object] | None = None,
    verified_mode: str = "backtest",
) -> dict[str, object]:
    _validate_resolved_bundle_preflight(config, resolved)
    target = resolved_target["content"]
    _validate(target, "deployment-target.schema.json")
    if set(resolved_target) != {"reference", "content"}:
        raise ValueError("resolved deployment target must contain reference and content")
    if resolved_target["reference"] != config["live"]["deployment_target"]:
        raise ValueError("deployment target reference must bind resolved content")
    expected_strategy_config = {
        "schema_version": config["schema_version"],
        "strategy_id": config["strategy_id"],
        "params": config["strategy"]["params"],
        "instrument_ids": config["instrument_ids"],
        "margin": config["margin"],
    }
    if resolved["strategy_config"] != expected_strategy_config:
        raise ValueError("deployment bundle must bind immutable strategy config")
    account_wrapper = resolved["live_account_profile"]
    account = account_wrapper["content"]
    if (
        account_wrapper["reference"] != config["live"]["account_profile"]
        or account["account_id"] != account_wrapper["reference"]
    ):
        raise ValueError("deployment bundle must bind selected account profile")
    requires_verified = (
        target["environment"] == "production" or target["release_policy"] == "verified-only"
    )
    if requires_verified and release_lock is None:
        raise ValueError("verified-only deployment requires release.lock")
    if release_lock is not None:
        _validate(release_lock, "release-lock.schema.json")
        if projection_inputs is None or verified_config is None or verified_resolved is None:
            raise ValueError("verified deployment requires RunArtifact chain inputs")
        _validate_verified_release_chain(
            release_lock,
            verified_config,
            verified_resolved,
            verified_mode,
            projection_inputs,
        )
        current_components = _component_fingerprints(resolved)
        for field, value in current_components.items():
            if release_lock[field] != value:
                raise ValueError(f"deployment bundle must match verified release {field}")
        if release_lock["semantic_fingerprint"] != _semantic_fingerprint(resolved):
            raise ValueError("release.lock semantic meaning must match immutable bundle")
        if release_lock["engine"] != engine:
            raise ValueError("deployment engine must match verified release engine")
        release_projection = {
            "lock_fingerprint": _fingerprint(release_lock),
            "semantic_fingerprint": release_lock["semantic_fingerprint"],
            "verified_run_fingerprint": release_lock["verified_run_fingerprint"],
            "verification_artifact_fingerprint": release_lock["verification"][
                "artifact_fingerprint"
            ],
            "verdict": release_lock["verification"]["verdict"],
        }
    else:
        release_projection = None
    if target["release_policy"] == "allow-unverified" and release_lock is not None:
        raise ValueError("allow-unverified paper plan must remain visibly unverified")
    components = _component_fingerprints(resolved)
    bundle_content = {
        "strategy_id": config["strategy_id"],
        "strategy_config_fingerprint": components["strategy_config_fingerprint"],
        "semantic_fingerprint": _semantic_fingerprint(resolved),
        "selected_live_run_fingerprint": _selected_live_run_fingerprint(config, resolved),
        "account_id": account["account_id"],
        "account_profile_fingerprint": _fingerprint(account),
        "release_lock": release_projection,
        "engine": engine,
    }
    bundle = {"bundle_fingerprint": _fingerprint(bundle_content), **bundle_content}
    trust = {
        "verification_state": "verified" if release_projection else "unverified",
        "production_eligible": bool(release_projection and target["environment"] == "production"),
    }
    deployment_fingerprint = _fingerprint({"target": target, "bundle": bundle})
    plan = {
        "schema_version": 1,
        "plan_id": f"deployment-{target['target_id']}",
        "deployment_fingerprint": deployment_fingerprint,
        "target": target,
        "trust": trust,
        "bundle": bundle,
    }
    _validate(plan, "deployment-plan.schema.json")
    if target["environment"] == "production" and trust != {
        "verification_state": "verified",
        "production_eligible": True,
    }:
        raise ValueError("production deployment must remain verified-only")
    if target["environment"] == "paper" and target["release_policy"] == "allow-unverified":
        if trust != {"verification_state": "unverified", "production_eligible": False}:
            raise ValueError("unverified paper deployment cannot be promoted as production")
    return plan


def _validate_plan_integrity(plan: dict[str, object]) -> None:
    _validate(plan, "deployment-plan.schema.json")
    target = plan["target"]
    bundle = plan["bundle"]
    release = bundle["release_lock"]
    _require_exact_root_schema_version(target)

    if target["environment"] == "production":
        if release is None:
            raise ValueError("production plan requires verified release")
        expected_trust = {
            "verification_state": "verified",
            "production_eligible": True,
        }
    elif target["release_policy"] == "verified-only":
        if release is None:
            raise ValueError("verified-only paper plan requires verified release")
        expected_trust = {
            "verification_state": "verified",
            "production_eligible": False,
        }
    else:
        if release is not None:
            raise ValueError("allow-unverified paper plan cannot carry release")
        expected_trust = {
            "verification_state": "unverified",
            "production_eligible": False,
        }
    if plan["trust"] != expected_trust:
        raise ValueError("plan trust must derive from target and release")

    if release is not None and release["semantic_fingerprint"] != bundle["semantic_fingerprint"]:
        raise ValueError("release semantic fingerprint must match bundle")
    bundle_content = {
        field: value for field, value in bundle.items() if field != "bundle_fingerprint"
    }
    if bundle["bundle_fingerprint"] != _fingerprint(bundle_content):
        raise ValueError("bundle_fingerprint must match complete bundle")
    if plan["deployment_fingerprint"] != _fingerprint({"target": target, "bundle": bundle}):
        raise ValueError("deployment_fingerprint must match target and bundle")
    if plan["plan_id"] != f"deployment-{target['target_id']}":
        raise ValueError("plan_id must derive from target_id")


def _validate_plan_projection(
    plan: dict[str, object],
    config: dict[str, object],
    resolved: dict[str, object],
    resolved_target: dict[str, object],
    release_lock: dict[str, object] | None,
    engine: dict[str, object],
    projection_inputs: dict[str, object] | None = None,
    verified_config: dict[str, object] | None = None,
    verified_resolved: dict[str, object] | None = None,
    verified_mode: str = "backtest",
) -> None:
    _validate_plan_integrity(plan)
    expected = _project_plan(
        config,
        resolved,
        resolved_target,
        release_lock,
        engine,
        projection_inputs,
        verified_config,
        verified_resolved,
        verified_mode,
    )
    if plan != expected:
        raise ValueError("deployment plan must be an exact immutable projection")


def _step(status: str, error_code: str | None = None) -> dict[str, object]:
    return {"status": status, "error_code": error_code}


def _validate_receipt(receipt: dict[str, object], plan: dict[str, object]) -> None:
    _validate_plan_integrity(plan)
    _validate(receipt, "deployment-receipt.schema.json")
    bundle = plan["bundle"]
    planned_release = bundle["release_lock"]
    planned_release_fingerprint = (
        None if planned_release is None else planned_release["lock_fingerprint"]
    )
    if receipt["deployment_fingerprint"] != plan["deployment_fingerprint"]:
        raise ValueError("receipt must bind deployment fingerprint")
    if receipt["bundle_fingerprint"] != bundle["bundle_fingerprint"]:
        raise ValueError("receipt must bind immutable bundle")
    if receipt["planned_release_lock_fingerprint"] != planned_release_fingerprint:
        raise ValueError("receipt must bind planned release")
    steps = receipt["steps"]
    early_failure = steps["preflight"]["status"] == "failed" or steps["stage"]["status"] == "failed"
    late_failure = (
        steps["activate"]["status"] == "failed" or steps["health_check"]["status"] == "failed"
    )
    if steps["preflight"]["status"] != "succeeded":
        if any(
            steps[name]["status"] != "not-run" for name in ("stage", "activate", "health_check")
        ):
            raise ValueError("lifecycle steps must remain ordered after preflight")
    elif steps["stage"]["status"] != "succeeded":
        if any(steps[name]["status"] != "not-run" for name in ("activate", "health_check")):
            raise ValueError("lifecycle steps must remain ordered after stage")
    elif (
        steps["activate"]["status"] != "succeeded" and steps["health_check"]["status"] != "not-run"
    ):
        raise ValueError("health-check cannot run after activation failure")
    previous_bundle = receipt["previous_active_bundle_fingerprint"]
    previous_release = receipt["previous_verified_release_fingerprint"]
    if previous_bundle is None and previous_release is not None:
        raise ValueError("previous release requires a previous active bundle")
    if (
        plan["target"]["environment"] == "production"
        and previous_bundle is not None
        and previous_release is None
    ):
        raise ValueError("production recovery requires verified previous release")
    if (
        plan["target"]["release_policy"] == "verified-only"
        and previous_bundle is not None
        and previous_release is None
    ):
        raise ValueError("verified-only recovery requires verified previous release")
    outcome = receipt["outcome"]
    if outcome == "active":
        if [
            steps[name]["status"] for name in ("preflight", "stage", "activate", "health_check")
        ] != ["succeeded"] * 4 or steps["rollback"]["status"] != "not-run":
            raise ValueError("active outcome requires four successful forward steps")
        if receipt["active_bundle_fingerprint"] != bundle["bundle_fingerprint"]:
            raise ValueError("active outcome must select planned immutable bundle")
        if receipt["active_release_lock_fingerprint"] != planned_release_fingerprint:
            raise ValueError("active outcome must select planned release")
    elif outcome == "rolled-back":
        if not late_failure or steps["rollback"]["status"] != "succeeded":
            raise ValueError("rolled-back outcome requires failure and successful rollback")
        if previous_bundle is None or receipt["active_bundle_fingerprint"] != previous_bundle:
            raise ValueError("rolled-back outcome must restore previous active bundle")
        if receipt["active_release_lock_fingerprint"] != previous_release:
            raise ValueError("rollback must retain previous release state")
    elif outcome == "previous-active":
        if not early_failure or steps["rollback"]["status"] != "not-run":
            raise ValueError("previous-active requires early failure without rollback")
        if previous_bundle is None or receipt["active_bundle_fingerprint"] != previous_bundle:
            raise ValueError("previous-active must retain previous active bundle")
        if receipt["active_release_lock_fingerprint"] != previous_release:
            raise ValueError("previous-active must retain previous release state")
    elif outcome == "stopped":
        if previous_bundle is not None or previous_release is not None:
            raise ValueError("stopped outcome requires no previous active bundle")
        if (
            receipt["active_bundle_fingerprint"] is not None
            or receipt["active_release_lock_fingerprint"] is not None
        ):
            raise ValueError("stopped outcome cannot report active deployment")
        if early_failure:
            if steps["rollback"]["status"] != "not-run":
                raise ValueError("early stopped outcome cannot claim rollback")
        elif late_failure:
            if steps["rollback"]["status"] != "succeeded":
                raise ValueError(
                    "late stopped outcome requires successful rollback or deactivation"
                )
        else:
            raise ValueError("stopped outcome requires a visible forward failure")
    else:
        if not late_failure or steps["rollback"]["status"] != "failed":
            raise ValueError("rollback-failed outcome must expose rollback failure")
        if (
            receipt["active_bundle_fingerprint"] is not None
            or receipt["active_release_lock_fingerprint"] is not None
        ):
            raise ValueError("rollback-failed outcome cannot report success")


def test_deployment_contract_schemas_are_packaged_public_resources() -> None:
    schema_root = files("ohlryn").joinpath("schemas", "shared", "v1")

    assert all(schema_root.joinpath(name).is_file() for name in DEPLOYMENT_SCHEMA_NAMES)


def test_four_environment_location_targets_are_valid_and_orthogonal() -> None:
    names = (
        "valid-deployment_target.json",
        "valid-deployment_target-local-production.json",
        "valid-deployment_target-server-paper.json",
        "valid-deployment_target-server-production.json",
    )
    for name in names:
        _validate(_load_fixture(name), "deployment-target.schema.json")

    local = _load_fixture("valid-deployment_target.json")
    local["location"] = "server"
    with pytest.raises(ValueError):
        _validate(local, "deployment-target.schema.json")
    production = _load_fixture("valid-deployment_target-local-production.json")
    production["release_policy"] = "allow-unverified"
    with pytest.raises(ValueError):
        _validate(production, "deployment-target.schema.json")

    shared_config = _load_fixture("valid-shared_strategy.json")
    _validate(shared_config, "shared-strategy-config.schema.json")
    del shared_config["live"]["deployment_target"]
    with pytest.raises(ValueError):
        _validate(shared_config, "shared-strategy-config.schema.json")


@pytest.mark.parametrize(
    "field",
    ("password", "private_key", "token", "api_key", "secret", "command", "inline_unit"),
)
def test_target_adapters_reject_credentials_commands_and_inline_units(field: str) -> None:
    target = _load_fixture("valid-deployment_target-server-production.json")
    target["adapter"][field] = "forbidden"

    with pytest.raises(ValueError):
        _validate(target, "deployment-target.schema.json")


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("ssh_config_host_alias", "-F"),
        ("systemd_unit", "--no-block.service"),
        ("runtime_root", "relative/path"),
        ("release_root", "/srv/../etc"),
    ),
)
def test_server_adapter_rejects_option_like_and_noncanonical_placement(
    field: str, value: str
) -> None:
    target = _load_fixture("valid-deployment_target-server-production.json")
    target["adapter"][field] = value

    with pytest.raises(ValueError):
        _validate(target, "deployment-target.schema.json")


@pytest.mark.parametrize("field", ("strategy", "account", "release", "engine", "build"))
def test_target_content_cannot_override_bundle_meaning(field: str) -> None:
    target = _load_fixture("valid-deployment_target-local-production.json")
    target[field] = {"override": True}

    with pytest.raises(ValueError):
        _validate(target, "deployment-target.schema.json")


def test_deployment_plan_is_exact_projection_with_separate_fingerprint_ownership() -> None:
    config = _load_fixture("valid-shared_strategy.json")
    resolved = _load_fixture("valid-resolved_fingerprint_inputs.json")
    release_lock = _load_fixture("valid-release_lock.json")
    chain = _load_fixture("valid-release-projection-inputs.json")
    engine = release_lock["engine"]
    target = _load_fixture("valid-deployment_target-local-production.json")
    resolved_target = {"reference": config["live"]["deployment_target"], "content": target}
    plan = _project_plan(
        config, resolved, resolved_target, release_lock, engine, chain, config, resolved
    )
    _validate_plan_projection(
        plan,
        config,
        resolved,
        resolved_target,
        release_lock,
        engine,
        chain,
        config,
        resolved,
    )

    semantic = _semantic_fingerprint(resolved)
    live_run = _selected_live_run_fingerprint(config, resolved)
    target_drift = copy.deepcopy(resolved_target)
    target_drift["content"]["adapter"]["process_name"] = "ohlryn-production-v2"
    drift_plan = _project_plan(
        config, resolved, target_drift, release_lock, engine, chain, config, resolved
    )
    assert drift_plan["deployment_fingerprint"] != plan["deployment_fingerprint"]
    assert _semantic_fingerprint(resolved) == semantic
    assert _selected_live_run_fingerprint(config, resolved) == live_run

    renamed_config = copy.deepcopy(config)
    renamed_config["live"]["deployment_target"] = "renamed-target.jsonc"
    renamed_target = copy.deepcopy(resolved_target)
    renamed_target["reference"] = "renamed-target.jsonc"
    renamed_plan = _project_plan(
        renamed_config,
        resolved,
        renamed_target,
        release_lock,
        engine,
        chain,
        config,
        resolved,
    )
    assert renamed_plan == plan

    bundle_drift = copy.deepcopy(resolved)
    bundle_drift["live_account_profile"]["content"]["position_mode"] = "one-way"
    assert (
        _project_plan(
            config,
            bundle_drift,
            resolved_target,
            release_lock,
            engine,
            chain,
            config,
            resolved,
        )["deployment_fingerprint"]
        != plan["deployment_fingerprint"]
    )

    release_drift = copy.deepcopy(release_lock)
    release_drift["verification"]["artifact_fingerprint"] = "2" * 64
    release_chain_drift = copy.deepcopy(chain)
    release_chain_drift["verification_receipt"]["artifact_fingerprint"] = "2" * 64
    assert (
        _project_plan(
            config,
            resolved,
            resolved_target,
            release_drift,
            engine,
            release_chain_drift,
            config,
            resolved,
        )["deployment_fingerprint"]
        != plan["deployment_fingerprint"]
    )

    override = copy.deepcopy(plan)
    override["bundle"]["engine"]["build_version"] = "target-override"
    with pytest.raises(ValueError, match="bundle_fingerprint must match complete bundle"):
        _validate_plan_projection(
            override,
            config,
            resolved,
            resolved_target,
            release_lock,
            engine,
            chain,
            config,
            resolved,
        )


def test_plan_projection_rejects_incomplete_current_and_verified_provenance() -> None:
    config = _load_fixture("valid-shared_strategy.json")
    resolved = _load_fixture("valid-resolved_fingerprint_inputs.json")
    lock = _load_fixture("valid-release_lock.json")
    chain = _load_fixture("valid-release-projection-inputs.json")
    target = {
        "reference": config["live"]["deployment_target"],
        "content": _load_fixture("valid-deployment_target-local-production.json"),
    }

    loader_drift = copy.deepcopy(resolved)
    loader_drift["strategy_source"]["reference"] = "forged.module:Strategy"
    with pytest.raises(ValueError, match="strategy loader reference"):
        _project_plan(config, loader_drift, target, lock, lock["engine"], chain, config, resolved)

    schedule_drift = copy.deepcopy(resolved)
    schedule_drift["parameter_schedule"]["reference"] = "forged.schedule.jsonc"
    with pytest.raises(ValueError, match="parameter schedule reference"):
        _project_plan(config, schedule_drift, target, lock, lock["engine"], chain, config, resolved)

    requirements_drift = copy.deepcopy(resolved)
    requirements_drift["data"]["requirements"]["required_history_bars"] = 501
    with pytest.raises(ValueError, match="resolved data requirements"):
        _project_plan(
            config,
            requirements_drift,
            target,
            lock,
            lock["engine"],
            chain,
            config,
            resolved,
        )

    verified_params_drift = copy.deepcopy(config)
    verified_params_drift["strategy"]["params"]["lookback"] = 99
    with pytest.raises(ValueError, match="resolved strategy config"):
        _project_plan(
            config,
            resolved,
            target,
            lock,
            lock["engine"],
            chain,
            verified_params_drift,
            resolved,
        )


def test_plan_preflight_does_not_reserve_schema_version_in_opaque_user_data() -> None:
    config = _load_fixture("valid-shared_strategy.json")
    resolved = _load_fixture("valid-resolved_fingerprint_inputs.json")
    lock = _load_fixture("valid-release_lock.json")
    config["strategy"]["params"]["schema_version"] = 2
    resolved["strategy_config"]["params"]["schema_version"] = 2
    resolved["strategy_source"]["parameter_contracts"]["schema_version"] = {
        "kind": "number",
        "schedulable": False,
        "effect": "runtime-only",
    }
    resolved["backtest_profile"]["content"]["workspace"]["schema_version"] = 2
    target = {
        "reference": config["live"]["deployment_target"],
        "content": _load_fixture("valid-deployment_target-server-paper.json"),
    }

    plan = _project_plan(config, resolved, target, None, lock["engine"])

    assert plan["trust"] == {
        "verification_state": "unverified",
        "production_eligible": False,
    }


def test_supplied_plan_projection_enforces_nested_versions_and_exact_booleans() -> None:
    config = _load_fixture("valid-shared_strategy.json")
    resolved = _load_fixture("valid-resolved_fingerprint_inputs.json")
    lock = _load_fixture("valid-release_lock.json")
    chain = _load_fixture("valid-release-projection-inputs.json")
    target = {
        "reference": config["live"]["deployment_target"],
        "content": _load_fixture("valid-deployment_target-local-production.json"),
    }
    plan = _project_plan(config, resolved, target, lock, lock["engine"], chain, config, resolved)

    float_target_version = copy.deepcopy(plan)
    float_target_version["target"]["schema_version"] = 1.0
    with pytest.raises(ValueError, match="schema_version must be exact integer 1"):
        _validate_plan_projection(
            float_target_version,
            config,
            resolved,
            target,
            lock,
            lock["engine"],
            chain,
            config,
            resolved,
        )

    integer_for_boolean = copy.deepcopy(plan)
    integer_for_boolean["trust"]["production_eligible"] = 1
    with pytest.raises(ValueError, match="deployment-plan.schema.json validation failed"):
        _validate_plan_projection(
            integer_for_boolean,
            config,
            resolved,
            target,
            lock,
            lock["engine"],
            chain,
            config,
            resolved,
        )


def test_verified_production_and_visibly_unverified_paper_are_disjoint() -> None:
    config = _load_fixture("valid-shared_strategy.json")
    resolved = _load_fixture("valid-resolved_fingerprint_inputs.json")
    lock = _load_fixture("valid-release_lock.json")
    chain = _load_fixture("valid-release-projection-inputs.json")
    production = {
        "reference": config["live"]["deployment_target"],
        "content": _load_fixture("valid-deployment_target-server-production.json"),
    }
    with pytest.raises(ValueError, match="requires release.lock"):
        _project_plan(config, resolved, production, None, lock["engine"])
    pending = copy.deepcopy(lock)
    pending["verification"]["verdict"] = "pending"
    with pytest.raises(ValueError):
        _project_plan(
            config, resolved, production, pending, lock["engine"], chain, config, resolved
        )
    production_plan = _project_plan(
        config, resolved, production, lock, lock["engine"], chain, config, resolved
    )
    assert production_plan["trust"]["production_eligible"] is True

    live_config = copy.deepcopy(config)
    live_resolved = copy.deepcopy(resolved)
    del live_config["backtest"]
    del live_resolved["backtest_profile"]
    _project_plan(
        live_config,
        live_resolved,
        production,
        lock,
        lock["engine"],
        chain,
        config,
        resolved,
    )

    forged_lock = copy.deepcopy(lock)
    forged_chain = copy.deepcopy(chain)
    forged_lock["verified_run_fingerprint"] = "0" * 64
    forged_chain["verified_run_artifact"]["verified_run_fingerprint"] = "0" * 64
    forged_chain["verification_receipt"]["subject"]["verified_run_fingerprint"] = "0" * 64
    with pytest.raises(ValueError, match="originating run"):
        _project_plan(
            config,
            resolved,
            production,
            forged_lock,
            lock["engine"],
            forged_chain,
            config,
            resolved,
        )

    extra_chain_field = copy.deepcopy(chain)
    extra_chain_field["verified_run_artifact"]["deployment_hint"] = "forbidden"
    with pytest.raises(ValueError, match="complete and closed"):
        _project_plan(
            config,
            resolved,
            production,
            lock,
            lock["engine"],
            extra_chain_field,
            config,
            resolved,
        )

    paper = {
        "reference": config["live"]["deployment_target"],
        "content": _load_fixture("valid-deployment_target-server-paper.json"),
    }
    plan = _project_plan(config, resolved, paper, None, lock["engine"])
    assert plan["trust"] == {
        "verification_state": "unverified",
        "production_eligible": False,
    }
    assert plan["bundle"]["release_lock"] is None
    with pytest.raises(ValueError, match="visibly unverified"):
        _project_plan(config, resolved, paper, lock, lock["engine"], chain, config, resolved)

    verified_paper = copy.deepcopy(paper)
    verified_paper["content"]["release_policy"] = "verified-only"
    verified_plan = _project_plan(
        config,
        resolved,
        verified_paper,
        lock,
        lock["engine"],
        chain,
        config,
        resolved,
    )
    assert verified_plan["trust"] == {
        "verification_state": "verified",
        "production_eligible": False,
    }


def _active_receipt(plan: dict[str, object]) -> dict[str, object]:
    release = plan["bundle"]["release_lock"]
    release_fingerprint = None if release is None else release["lock_fingerprint"]
    return {
        "schema_version": 1,
        "attempt_id": "attempt-1",
        "deployment_fingerprint": plan["deployment_fingerprint"],
        "bundle_fingerprint": plan["bundle"]["bundle_fingerprint"],
        "planned_release_lock_fingerprint": release_fingerprint,
        "previous_active_bundle_fingerprint": "3" * 64,
        "previous_verified_release_fingerprint": "1" * 64,
        "outcome": "active",
        "active_bundle_fingerprint": plan["bundle"]["bundle_fingerprint"],
        "active_release_lock_fingerprint": release_fingerprint,
        "steps": {
            "preflight": _step("succeeded"),
            "stage": _step("succeeded"),
            "activate": _step("succeeded"),
            "health_check": _step("succeeded"),
            "rollback": _step("not-run"),
        },
    }


def test_lifecycle_success_retry_rollback_stopped_and_rollback_failure_are_closed() -> None:
    config = _load_fixture("valid-shared_strategy.json")
    resolved = _load_fixture("valid-resolved_fingerprint_inputs.json")
    lock = _load_fixture("valid-release_lock.json")
    chain = _load_fixture("valid-release-projection-inputs.json")
    target = {
        "reference": config["live"]["deployment_target"],
        "content": _load_fixture("valid-deployment_target-local-production.json"),
    }
    plan = _project_plan(config, resolved, target, lock, lock["engine"], chain, config, resolved)
    active = _active_receipt(plan)
    _validate_receipt(active, plan)
    retry = copy.deepcopy(active)
    retry["attempt_id"] = "attempt-2"
    _validate_receipt(retry, plan)
    assert retry["deployment_fingerprint"] == active["deployment_fingerprint"]
    assert (
        _project_plan(config, resolved, target, lock, lock["engine"], chain, config, resolved)[
            "deployment_fingerprint"
        ]
        == plan["deployment_fingerprint"]
    )

    rolled_back = copy.deepcopy(active)
    rolled_back["outcome"] = "rolled-back"
    rolled_back["steps"]["health_check"] = _step("failed", "health-check-failed")
    rolled_back["steps"]["rollback"] = _step("succeeded")
    rolled_back["active_bundle_fingerprint"] = rolled_back["previous_active_bundle_fingerprint"]
    rolled_back["active_release_lock_fingerprint"] = rolled_back[
        "previous_verified_release_fingerprint"
    ]
    _validate_receipt(rolled_back, plan)

    activation_failed = copy.deepcopy(rolled_back)
    activation_failed["steps"]["activate"] = _step("failed", "activation-failed")
    activation_failed["steps"]["health_check"] = _step("not-run")
    _validate_receipt(activation_failed, plan)

    stopped = copy.deepcopy(rolled_back)
    stopped["outcome"] = "stopped"
    stopped["previous_active_bundle_fingerprint"] = None
    stopped["previous_verified_release_fingerprint"] = None
    stopped["active_bundle_fingerprint"] = None
    stopped["active_release_lock_fingerprint"] = None
    _validate_receipt(stopped, plan)

    rollback_failed = copy.deepcopy(rolled_back)
    rollback_failed["outcome"] = "rollback-failed"
    rollback_failed["steps"]["rollback"] = _step("failed", "rollback-failed")
    rollback_failed["active_bundle_fingerprint"] = None
    rollback_failed["active_release_lock_fingerprint"] = None
    _validate_receipt(rollback_failed, plan)

    preflight_failed = copy.deepcopy(active)
    preflight_failed["outcome"] = "previous-active"
    preflight_failed["steps"] = {
        "preflight": _step("failed", "preflight-failed"),
        "stage": _step("not-run"),
        "activate": _step("not-run"),
        "health_check": _step("not-run"),
        "rollback": _step("not-run"),
    }
    preflight_failed["active_bundle_fingerprint"] = preflight_failed[
        "previous_active_bundle_fingerprint"
    ]
    preflight_failed["active_release_lock_fingerprint"] = preflight_failed[
        "previous_verified_release_fingerprint"
    ]
    _validate_receipt(preflight_failed, plan)

    stage_failed = copy.deepcopy(preflight_failed)
    stage_failed["steps"]["preflight"] = _step("succeeded")
    stage_failed["steps"]["stage"] = _step("failed", "stage-failed")
    _validate_receipt(stage_failed, plan)

    explicitly_stopped = copy.deepcopy(preflight_failed)
    explicitly_stopped["outcome"] = "stopped"
    explicitly_stopped["previous_active_bundle_fingerprint"] = None
    explicitly_stopped["previous_verified_release_fingerprint"] = None
    explicitly_stopped["active_bundle_fingerprint"] = None
    explicitly_stopped["active_release_lock_fingerprint"] = None
    _validate_receipt(explicitly_stopped, plan)

    for false_success in (
        rolled_back,
        stopped,
        rollback_failed,
        preflight_failed,
        stage_failed,
        explicitly_stopped,
    ):
        false_success = copy.deepcopy(false_success)
        false_success["outcome"] = "active"
        with pytest.raises(ValueError):
            _validate_receipt(false_success, plan)


def test_receipt_error_codes_are_closed_step_specific_and_non_secret() -> None:
    config = _load_fixture("valid-shared_strategy.json")
    resolved = _load_fixture("valid-resolved_fingerprint_inputs.json")
    lock = _load_fixture("valid-release_lock.json")
    chain = _load_fixture("valid-release-projection-inputs.json")
    target = {
        "reference": config["live"]["deployment_target"],
        "content": _load_fixture("valid-deployment_target-local-production.json"),
    }
    plan = _project_plan(config, resolved, target, lock, lock["engine"], chain, config, resolved)
    receipt = _active_receipt(plan)
    receipt["outcome"] = "stopped"
    receipt["previous_active_bundle_fingerprint"] = None
    receipt["previous_verified_release_fingerprint"] = None
    receipt["active_bundle_fingerprint"] = None
    receipt["active_release_lock_fingerprint"] = None
    receipt["steps"] = {
        "preflight": _step("failed", "preflight-failed"),
        "stage": _step("not-run"),
        "activate": _step("not-run"),
        "health_check": _step("not-run"),
        "rollback": _step("not-run"),
    }
    _validate_receipt(receipt, plan)

    legacy_free_form = copy.deepcopy(receipt)
    del legacy_free_form["steps"]["preflight"]["error_code"]
    legacy_free_form["steps"]["preflight"]["error"] = "api_key=LIVE_SECRET_VALUE"
    with pytest.raises(ValueError, match="deployment-receipt.schema.json validation failed"):
        _validate_receipt(legacy_free_form, plan)

    secret = copy.deepcopy(receipt)
    secret["steps"]["preflight"]["error_code"] = "api_key=LIVE_SECRET_VALUE"
    with pytest.raises(ValueError, match="deployment-receipt.schema.json validation failed"):
        _validate_receipt(secret, plan)

    wrong_step = copy.deepcopy(receipt)
    wrong_step["steps"]["preflight"]["error_code"] = "stage-failed"
    with pytest.raises(ValueError, match="deployment-receipt.schema.json validation failed"):
        _validate_receipt(wrong_step, plan)


def test_stopped_requires_no_previous_and_a_safe_terminal_transition() -> None:
    config = _load_fixture("valid-shared_strategy.json")
    resolved = _load_fixture("valid-resolved_fingerprint_inputs.json")
    lock = _load_fixture("valid-release_lock.json")
    chain = _load_fixture("valid-release-projection-inputs.json")
    target = {
        "reference": config["live"]["deployment_target"],
        "content": _load_fixture("valid-deployment_target-local-production.json"),
    }
    plan = _project_plan(config, resolved, target, lock, lock["engine"], chain, config, resolved)
    receipt = _active_receipt(plan)
    receipt["outcome"] = "stopped"
    receipt["previous_active_bundle_fingerprint"] = None
    receipt["previous_verified_release_fingerprint"] = None
    receipt["active_bundle_fingerprint"] = None
    receipt["active_release_lock_fingerprint"] = None
    receipt["steps"]["health_check"] = _step("failed", "health-check-failed")
    receipt["steps"]["rollback"] = _step("not-run")
    with pytest.raises(ValueError, match="successful rollback or deactivation"):
        _validate_receipt(receipt, plan)

    receipt["steps"]["rollback"] = _step("succeeded")
    _validate_receipt(receipt, plan)

    early = copy.deepcopy(receipt)
    early["steps"] = {
        "preflight": _step("failed", "preflight-failed"),
        "stage": _step("not-run"),
        "activate": _step("not-run"),
        "health_check": _step("not-run"),
        "rollback": _step("not-run"),
    }
    _validate_receipt(early, plan)

    early["previous_active_bundle_fingerprint"] = "3" * 64
    early["previous_verified_release_fingerprint"] = "1" * 64
    with pytest.raises(ValueError, match="requires no previous active bundle"):
        _validate_receipt(early, plan)


def test_paper_recovery_may_restore_unverified_previous_bundle() -> None:
    config = _load_fixture("valid-shared_strategy.json")
    resolved = _load_fixture("valid-resolved_fingerprint_inputs.json")
    lock = _load_fixture("valid-release_lock.json")
    paper_target = {
        "reference": config["live"]["deployment_target"],
        "content": _load_fixture("valid-deployment_target-server-paper.json"),
    }
    paper_plan = _project_plan(config, resolved, paper_target, None, lock["engine"])
    previous_active = _active_receipt(paper_plan)
    previous_active["outcome"] = "previous-active"
    previous_active["previous_verified_release_fingerprint"] = None
    previous_active["active_bundle_fingerprint"] = previous_active[
        "previous_active_bundle_fingerprint"
    ]
    previous_active["active_release_lock_fingerprint"] = None
    previous_active["steps"] = {
        "preflight": _step("failed", "preflight-failed"),
        "stage": _step("not-run"),
        "activate": _step("not-run"),
        "health_check": _step("not-run"),
        "rollback": _step("not-run"),
    }
    _validate_receipt(previous_active, paper_plan)

    rolled_back = copy.deepcopy(previous_active)
    rolled_back["outcome"] = "rolled-back"
    rolled_back["steps"] = {
        "preflight": _step("succeeded"),
        "stage": _step("succeeded"),
        "activate": _step("succeeded"),
        "health_check": _step("failed", "health-check-failed"),
        "rollback": _step("succeeded"),
    }
    _validate_receipt(rolled_back, paper_plan)

    production_target = {
        "reference": config["live"]["deployment_target"],
        "content": _load_fixture("valid-deployment_target-local-production.json"),
    }
    chain = _load_fixture("valid-release-projection-inputs.json")
    production_plan = _project_plan(
        config,
        resolved,
        production_target,
        lock,
        lock["engine"],
        chain,
        config,
        resolved,
    )
    production_previous = _active_receipt(production_plan)
    production_previous["outcome"] = "previous-active"
    production_previous["previous_verified_release_fingerprint"] = None
    production_previous["active_bundle_fingerprint"] = production_previous[
        "previous_active_bundle_fingerprint"
    ]
    production_previous["active_release_lock_fingerprint"] = None
    production_previous["steps"] = copy.deepcopy(previous_active["steps"])
    with pytest.raises(ValueError, match="production recovery requires verified previous release"):
        _validate_receipt(production_previous, production_plan)


def test_receipt_revalidates_supplied_plan_before_interpreting_it() -> None:
    config = _load_fixture("valid-shared_strategy.json")
    resolved = _load_fixture("valid-resolved_fingerprint_inputs.json")
    lock = _load_fixture("valid-release_lock.json")
    chain = _load_fixture("valid-release-projection-inputs.json")
    target = {
        "reference": config["live"]["deployment_target"],
        "content": _load_fixture("valid-deployment_target-local-production.json"),
    }
    plan = _project_plan(config, resolved, target, lock, lock["engine"], chain, config, resolved)
    receipt = _active_receipt(plan)

    integer_for_boolean = copy.deepcopy(plan)
    integer_for_boolean["trust"]["production_eligible"] = 1
    with pytest.raises(ValueError, match="deployment-plan.schema.json validation failed"):
        _validate_receipt(receipt, integer_for_boolean)

    float_target_version = copy.deepcopy(plan)
    float_target_version["target"]["schema_version"] = 1.0
    with pytest.raises(ValueError, match="schema_version must be exact integer 1"):
        _validate_receipt(receipt, float_target_version)


def test_receipt_rejects_supplied_plan_with_broken_internal_integrity() -> None:
    config = _load_fixture("valid-shared_strategy.json")
    resolved = _load_fixture("valid-resolved_fingerprint_inputs.json")
    lock = _load_fixture("valid-release_lock.json")
    chain = _load_fixture("valid-release-projection-inputs.json")
    target = {
        "reference": config["live"]["deployment_target"],
        "content": _load_fixture("valid-deployment_target-local-production.json"),
    }
    plan = _project_plan(config, resolved, target, lock, lock["engine"], chain, config, resolved)
    receipt = _active_receipt(plan)

    trust_downgrade = copy.deepcopy(plan)
    trust_downgrade["trust"] = {
        "verification_state": "unverified",
        "production_eligible": False,
    }
    with pytest.raises(ValueError, match="plan trust must derive from target and release"):
        _validate_receipt(receipt, trust_downgrade)

    release_removed = copy.deepcopy(plan)
    release_removed["bundle"]["release_lock"] = None
    release_removed["trust"] = {
        "verification_state": "unverified",
        "production_eligible": False,
    }
    matching_receipt = copy.deepcopy(receipt)
    matching_receipt["planned_release_lock_fingerprint"] = None
    matching_receipt["active_release_lock_fingerprint"] = None
    with pytest.raises(ValueError, match="production plan requires verified release"):
        _validate_receipt(matching_receipt, release_removed)

    release_semantic_drift = copy.deepcopy(plan)
    release_semantic_drift["bundle"]["release_lock"]["semantic_fingerprint"] = "8" * 64
    with pytest.raises(ValueError, match="release semantic fingerprint must match bundle"):
        _validate_receipt(receipt, release_semantic_drift)

    bundle_drift = copy.deepcopy(plan)
    bundle_drift["bundle"]["account_id"] = "forged-account"
    with pytest.raises(ValueError, match="bundle_fingerprint must match complete bundle"):
        _validate_receipt(receipt, bundle_drift)

    target_drift = copy.deepcopy(plan)
    target_drift["target"]["adapter"]["process_name"] = "forged-process"
    with pytest.raises(ValueError, match="deployment_fingerprint must match target and bundle"):
        _validate_receipt(receipt, target_drift)

    plan_id_drift = copy.deepcopy(plan)
    plan_id_drift["plan_id"] = "forged-plan"
    with pytest.raises(ValueError, match="plan_id must derive from target_id"):
        _validate_receipt(receipt, plan_id_drift)


def test_receipt_rejects_supplied_plan_that_breaks_paper_release_policy() -> None:
    config = _load_fixture("valid-shared_strategy.json")
    resolved = _load_fixture("valid-resolved_fingerprint_inputs.json")
    lock = _load_fixture("valid-release_lock.json")
    chain = _load_fixture("valid-release-projection-inputs.json")
    production_target = {
        "reference": config["live"]["deployment_target"],
        "content": _load_fixture("valid-deployment_target-local-production.json"),
    }
    verified_release = _project_plan(
        config,
        resolved,
        production_target,
        lock,
        lock["engine"],
        chain,
        config,
        resolved,
    )["bundle"]["release_lock"]
    paper_target = {
        "reference": config["live"]["deployment_target"],
        "content": _load_fixture("valid-deployment_target-server-paper.json"),
    }
    paper_plan = _project_plan(config, resolved, paper_target, None, lock["engine"])
    paper_receipt = _active_receipt(paper_plan)
    paper_plan["bundle"]["release_lock"] = verified_release
    paper_plan["trust"] = {
        "verification_state": "verified",
        "production_eligible": False,
    }
    paper_receipt["planned_release_lock_fingerprint"] = verified_release["lock_fingerprint"]
    paper_receipt["active_release_lock_fingerprint"] = verified_release["lock_fingerprint"]
    with pytest.raises(ValueError, match="allow-unverified paper plan cannot carry release"):
        _validate_receipt(paper_receipt, paper_plan)

    verified_paper_target = copy.deepcopy(paper_target)
    verified_paper_target["content"]["release_policy"] = "verified-only"
    verified_paper_plan = _project_plan(
        config,
        resolved,
        verified_paper_target,
        lock,
        lock["engine"],
        chain,
        config,
        resolved,
    )
    verified_paper_receipt = _active_receipt(verified_paper_plan)
    verified_paper_plan["bundle"]["release_lock"] = None
    verified_paper_plan["trust"] = {
        "verification_state": "unverified",
        "production_eligible": False,
    }
    verified_paper_receipt["planned_release_lock_fingerprint"] = None
    verified_paper_receipt["active_release_lock_fingerprint"] = None
    with pytest.raises(ValueError, match="verified-only paper plan requires verified release"):
        _validate_receipt(verified_paper_receipt, verified_paper_plan)


def test_generated_deployment_artifacts_use_strict_json_and_exact_versions() -> None:
    config = _load_fixture("valid-shared_strategy.json")
    resolved = _load_fixture("valid-resolved_fingerprint_inputs.json")
    lock = _load_fixture("valid-release_lock.json")
    chain = _load_fixture("valid-release-projection-inputs.json")
    resolved_target = {
        "reference": config["live"]["deployment_target"],
        "content": _load_fixture("valid-deployment_target-local-production.json"),
    }
    plan = _project_plan(
        config, resolved, resolved_target, lock, lock["engine"], chain, config, resolved
    )
    artifacts = (
        ("deployment-target.schema.json", resolved_target["content"]),
        ("deployment-plan.schema.json", plan),
        ("deployment-receipt.schema.json", _active_receipt(plan)),
    )
    for schema_name, payload in artifacts:
        float_version = copy.deepcopy(payload)
        float_version["schema_version"] = 1.0
        with pytest.raises(ValueError, match="exact integer"):
            _validate(float_version, schema_name)

    with pytest.raises(ValueError, match="duplicate JSON key"):
        _strict_load_json('{"schema_version": 1, "schema_version": 1}')
    for constant in ("NaN", "Infinity", "-Infinity"):
        with pytest.raises(ValueError, match="non-finite"):
            _strict_load_json('{"schema_version": 1, "probe": ' + constant + "}")


def test_deployment_contract_document_and_capabilities_remain_target_only() -> None:
    repository = Path(__file__).parents[1]
    documentation = " ".join(
        (repository / "spec" / "deployment-target-contract.md").read_text(encoding="utf-8").split()
    )
    target_index = (repository / "spec" / "README.md").read_text(encoding="utf-8")
    for statement in (
        "trust and location are orthogonal",
        "live.deployment_target",
        "local-process",
        "ssh-systemd",
        "verified-only",
        "visibly `unverified`",
        "deployment_fingerprint",
        "preflight → stage immutable bundle → activate → health-check → rollback",
        "same plan retry is idempotent",
        "rollback-failed",
        "target-only",
        "detached immutable `parameter_contracts` snapshot",
        "opaque, user-owned strategy params",
        "receipt carries no authoring config or resolved-bundle inputs",
        "Full config provenance remains the plan projection preflight responsibility",
    ):
        assert statement in documentation
    assert "deployment-target-contract.md" in target_index

    from ohlryn.strategy.capabilities import CapabilityState, load_capability_manifest

    manifest = load_capability_manifest()
    for capability_id in ("config.backtest_spec", "report.run_artifact"):
        capability = manifest.capabilities[capability_id]
        assert capability.state is CapabilityState.SUPPORTED
        notes = capability.notes.lower()
        assert "remains unsupported" in notes or "remain later work" in notes
        assert "deployment" in notes or "release" in notes

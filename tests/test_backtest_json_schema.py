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

from ohlryn.config import SpecValidationError, load_backtest_spec

SCHEMA_BASE_URI = "https://ohlryn.github.io/ohlryn/schemas/backtest/v1/"
SCHEMA_FILENAMES = (
    "common.schema.json",
    "complete-config.schema.json",
)
FIXTURE_ROOT = Path(__file__).parent / "fixtures" / "backtest_schema"
SURFACE_SCHEMAS = {"complete": "complete-config.schema.json"}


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
    if surface != "complete":
        raise AssertionError(f"unknown fixture surface: {surface}")
    try:
        load_backtest_spec(json.dumps(payload))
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


def test_schedule_schema_accepts_windows_and_file_reference_but_closes_reference_shape() -> None:
    payload = json.loads((FIXTURE_ROOT / "valid" / "complete.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator(
        _load_schema("complete-config.schema.json"), registry=_offline_registry()
    )
    strategy = payload["strategies"][0]
    strategy["parameter_schedule"] = [
        {
            "start": "2026-01-01T00:00:00Z",
            "end": "2026-02-01T00:00:00Z",
            "params": {"fast": 5},
            "source": "wfa",
        }
    ]
    assert validator.is_valid(payload)
    strategy["parameter_schedule"] = {"file": "source.schedule.json"}
    assert validator.is_valid(payload)
    strategy["parameter_schedule"] = {"path": "source.schedule.json"}
    assert not validator.is_valid(payload)


def test_strategy_data_override_schema_accepts_only_a_named_exchange() -> None:
    payload = json.loads((FIXTURE_ROOT / "valid" / "complete.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator(
        _load_schema("complete-config.schema.json"), registry=_offline_registry()
    )
    strategy = payload["strategies"][0]
    strategy["data"] = {"exchange": "us"}
    assert validator.is_valid(payload)
    strategy["data"] = {"exchange": "us", "market_type": "stock"}
    assert not validator.is_valid(payload)
    strategy["data"] = {"exchange": " "}
    assert not validator.is_valid(payload)


def test_fixed_fx_rate_schema_does_not_accept_a_series_in_place_of_a_rate() -> None:
    payload = json.loads((FIXTURE_ROOT / "valid" / "complete.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator(
        _load_schema("complete-config.schema.json"), registry=_offline_registry()
    )
    payload["account"]["fx_conversion"] = {
        "model": "fixed_rate",
        "rates": [{"from_currency": "USD", "to_currency": "USDT", "rate": 1.0}],
    }
    assert validator.is_valid(payload)
    payload["account"]["fx_conversion"]["rates"][0] = {
        "from_currency": "USD",
        "to_currency": "USDT",
        "series": "fx/usd-usdt",
    }
    assert not validator.is_valid(payload)


def test_the_schema_root_matches_the_one_config_authoring_surface() -> None:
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
    # ``schema_version`` is described but not required: earlier documents
    # carried 1, readers ignore it, and new documents omit it.
    assert set(profile_fields["required"]) == profile_names - {
        "schema_version",
        "data",
        "workspace",
        "execution_policy",
    }

    complete = _load_schema("complete-config.schema.json")
    assert complete["unevaluatedProperties"] is False
    assert complete["allOf"][1]["required"] == ["strategies"]
    assert set(complete["allOf"][1]["properties"]) == {"strategies", "instruments"}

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
    assert set(instrument["properties"]) == set(instrument["required"]) | {
        "multiplier",
        "quantity_step",
        "min_quantity",
        "min_notional",
        "rule_history",
    }
    assert common["$defs"]["calendar"] == {
        "enum": ["always_open", "us_rth", "nyse_rth", "cme_globex", "off_us_rth"]
    }

    margin = common["$defs"]["margin"]
    assert margin["required"] == ["policy"]
    assert set(margin["properties"]) == {"policy", "max_leverage", "short_enabled"}


def test_instrument_id_pattern_accepts_a_non_ascii_exchange_ticker() -> None:
    """A real exchange lists tickers outside A-Z0-9; only QUOTE is a currency code.

    Binance's CJK-named perpetuals (e.g. 币安人生/USDT:USDT) are traded, real
    instruments -- the published pattern has to admit them rather than only the
    uppercase-alphanumeric shape most tickers happen to have.
    """
    schema = _load_schema("common.schema.json")["$defs"]["instrumentId"]
    validator = Draft202012Validator(schema)

    assert validator.is_valid("币安人生/USDT:USDT")
    assert validator.is_valid("BTC/USDT:USDT")
    assert not validator.is_valid("BTC/usdt:USDT")
    assert not validator.is_valid("/USDT")
    assert not validator.is_valid("BTC USDT/USDT")


@pytest.mark.parametrize("version", [None, 1, 2, 1.0])
def test_schema_and_runtime_ignore_the_old_version_field(version: object) -> None:
    """Earlier documents carried ``schema_version: 1``; both surfaces ignore it."""

    payload = json.loads((FIXTURE_ROOT / "valid" / "complete.json").read_text(encoding="utf-8"))
    payload.pop("schema_version", None)
    if version is not None:
        payload["schema_version"] = version
    validator = Draft202012Validator(
        _load_schema("complete-config.schema.json"), registry=_offline_registry()
    )

    assert validator.is_valid(payload)
    assert _runtime_accepts("complete", payload)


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


def test_schema_and_runtime_accept_explicit_null_fx_conversion() -> None:
    surface, fixture = "complete", "complete.json"
    payload = json.loads((FIXTURE_ROOT / "valid" / fixture).read_text(encoding="utf-8"))
    payload["account"]["fx_conversion"] = None
    validator = Draft202012Validator(
        _load_schema(SURFACE_SCHEMAS[surface]), registry=_offline_registry()
    )
    assert validator.is_valid(payload)
    assert _runtime_accepts(surface, payload)


def test_schema_documentation_names_the_surface_and_runtime_only_checks() -> None:
    documentation = (Path(__file__).parents[1] / "docs" / "backtest-config-schema.md").read_text(
        encoding="utf-8"
    )
    normalized = " ".join(documentation.split())
    for fact in (
        "complete-config.schema.json",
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
    # 두 번째 authoring 표면(profile + 전략 문서들)은 제거됐다. 문서가 그것이
    # 있었다는 것과 없앤 이유를 적되, 쓰라고 제시하지는 않는다.
    assert "was removed" in documentation
    assert "a strategy that can differ from the one the run was verified" in documentation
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


def test_the_three_time_in_force_vocabularies_do_not_drift() -> None:
    """어휘가 세 곳에 손으로 복제돼 있다. 하나만 고치면 조용히 갈린다.

    `TimeInForce` enum, `spec.py` 의 검증 집합, JSON 스키마의 enum 이다. 셋을
    한 곳에서 유도할 수 없다 — `ohlryn.live.models` 를 import 하면
    `ohlryn/live/__init__.py` 가 커넥터 전부를 끌어와 `live` extra 없이는
    backtest 가 import 되지 않는다. 그래서 유도 대신 여기서 대조한다.

    수신 전용 GTE_GTC 는 주문 정책 어휘에서 제외한다. 나머지는 enum 에만
    더하면 백테스트 config 가 거절하고, 스키마에만 더하면 `spec.py` 가 거절한다.
    """

    import json
    from pathlib import Path

    from ohlryn.live.models import TimeInForce

    members = {member.value for member in TimeInForce} - {TimeInForce.GTE_GTC.value}

    schema = json.loads(
        (
            Path(__file__).resolve().parents[1] / "ohlryn/schemas/backtest/v1/common.schema.json"
        ).read_text(encoding="utf-8")
    )
    schema_values = set(schema["$defs"]["orderPolicy"]["properties"]["time_in_force"]["enum"])

    source = (Path(__file__).resolve().parents[1] / "ohlryn/backtest/spec.py").read_text(
        encoding="utf-8"
    )
    block = source.split('if orders.get("time_in_force") not in {', 1)[1].split("}:", 1)[0]
    spec_values = {line.strip().strip(",").strip('"') for line in block.splitlines() if '"' in line}

    assert schema_values == members, "JSON 스키마와 TimeInForce 가 갈렸다"
    assert spec_values == members, "spec.py 검증 집합과 TimeInForce 가 갈렸다"

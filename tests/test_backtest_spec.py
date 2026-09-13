"""Backtest run-spec authoring contract."""

import json
from types import MappingProxyType

import pytest


def _required_profile_payload():
    disabled = {"enabled": False, "model": "none", "rate": 0}
    return {
        "account": {
            "settlement_currency": "USDT",
            "initial_cash": 10_000,
            "margin": {
                "policy": "cash",
                "max_leverage": 1,
                "short_enabled": False,
            },
        },
        "instruments": [
            {
                "id": "BTC-USDT",
                "currency": "BTC",
                "settlement_currency": "USDT",
                "type": "perpetual",
                "multiplier": 1,
            }
        ],
        "cost_model": {
            "commission": disabled,
            "slippage": disabled,
            "funding": {"enabled": False},
        },
        "execution_policy": {"event_order": "candle_event_order_v1"},
        "mark_policy": {"policy": "position_worst"},
        "liquidation_policy": {"maintenance_margin_rate": 0},
    }


def _profile_without_instruments():
    """The required profile fields for a JSONC document, which owns no
    top-level ``instruments`` -- each strategy declares its own instead."""

    profile = _required_profile_payload()
    del profile["instruments"]
    return profile


def _nested_lists(container_count):
    value = "leaf"
    for _ in range(container_count):
        value = [value]
    return value


def test_jsonc_parser_accepts_comments_trailing_commas_and_preserves_strings():
    from ohlryn.config import parse_jsonc

    parsed = parse_jsonc(
        r"""
        {
          // line comment
          "schema_version": 1,
          "url": "https://example.test/a//b",
          "pattern": "not a /* comment */",
          "items": [
            "x",
            "y", // trailing comma follows
          ],
          /* block comment */
        }
        """
    )

    assert parsed == {
        "schema_version": 1,
        "url": "https://example.test/a//b",
        "pattern": "not a /* comment */",
        "items": ["x", "y"],
    }


@pytest.mark.parametrize(
    "payload",
    [
        '{"x": tr/*split*/ue}',
        '{"x": 1/*split*/2}',
        '{"x": nu/*split*/ll}',
    ],
)
def test_jsonc_block_comments_do_not_join_split_tokens(payload):
    from ohlryn.config import SpecValidationError, parse_jsonc

    with pytest.raises(SpecValidationError):
        parse_jsonc(payload)


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_jsonc_rejects_non_standard_non_finite_numbers(constant):
    from ohlryn.config import SpecValidationError, parse_jsonc

    with pytest.raises(SpecValidationError, match="finite|JSONC"):
        parse_jsonc(f'{{"value": {constant}}}')


def test_jsonc_rejects_finite_syntax_that_overflows_runtime_float():
    from ohlryn.config import SpecValidationError, parse_jsonc

    with pytest.raises(SpecValidationError, match="finite"):
        parse_jsonc('{"value": 1e9999}')


@pytest.mark.parametrize(
    ("payload", "duplicate"),
    [
        ('{"schema_version": 1, "schema_version": 1}', "schema_version"),
        (
            '{"account": {"settlement_currency": "USD", "settlement_currency": "USDT"}}',
            "settlement_currency",
        ),
        ('{"cost_model": {"commission": {"rate": 0, "rate": 1}}}', "rate"),
        ('{"strategies": [{"id": "a", "id": "b"}]}', "id"),
    ],
)
def test_jsonc_rejects_duplicate_object_keys_at_every_nesting_level(payload, duplicate):
    from ohlryn.config import SpecValidationError, parse_jsonc

    with pytest.raises(SpecValidationError, match=f"duplicate.*{duplicate}"):
        parse_jsonc(payload)


def test_jsonc_container_nesting_accepts_exact_limit_and_rejects_next_level():
    from ohlryn.config import MAX_NESTING_DEPTH, SpecValidationError, parse_jsonc

    assert MAX_NESTING_DEPTH == 64
    assert parse_jsonc(json.dumps(_nested_lists(64))) == _nested_lists(64)
    with pytest.raises(SpecValidationError, match="nesting.*64|64.*nesting"):
        parse_jsonc(json.dumps(_nested_lists(65)))


def test_complete_config_and_composed_profile_resolve_to_equal_specs():
    from ohlryn.config import compose_backtest_spec, load_backtest_spec

    profile = {
        "schema_version": 1,
        **_profile_without_instruments(),
        "data": {"instrument_ids": ["BTC-USDT"], "timeframe": "1h"},
    }
    strategies = [
        {
            "id": "breakout",
            "instruments": ["BTC/USDT:USDT"],
            "source": {"module": "strategies.breakout", "class": "Breakout"},
        },
        {
            "id": "mean",
            "instruments": ["BTC/USDT:USDT"],
            "source": {"module": "strategies.mean", "class": "redacted_5f7bfad4f8f43baf"},
        },
    ]
    complete = load_backtest_spec(json.dumps({**profile, "strategies": strategies}))
    composed = compose_backtest_spec(
        json.dumps(profile),
        [json.dumps({"schema_version": 1, "strategy": strategy}) for strategy in strategies],
    )

    assert composed == complete
    assert composed.fingerprint() == complete.fingerprint()


@pytest.mark.parametrize(
    "payload",
    [
        '{"account": {}, "strategies": []}',
        '{"schema_version": 2, "account": {}, "strategies": []}',
        '{"schema_version": true, "account": {}, "strategies": []}',
        '{"schema_version": 1.0, "account": {}, "strategies": []}',
    ],
)
def test_schema_version_is_required_integer_one(payload):
    from ohlryn.config import SpecValidationError, load_backtest_spec

    with pytest.raises(SpecValidationError):
        load_backtest_spec(payload)


def test_unknown_fields_are_rejected_in_profile_and_strategy_configs():
    from ohlryn.config import SpecValidationError, compose_backtest_spec

    with pytest.raises(SpecValidationError, match="unknown top-level field"):
        compose_backtest_spec('{"schema_version": 1, "surprise": {}}', [])

    with pytest.raises(SpecValidationError, match="unknown top-level field"):
        compose_backtest_spec(
            '{"schema_version": 1, "account": {}}',
            ['{"schema_version": 1, "strategy": {"id": "a"}, "surprise": {}}'],
        )


def test_strategy_configs_cannot_override_profile_scope_and_preserve_order():
    from ohlryn.config import SpecValidationError, compose_backtest_spec

    with pytest.raises(SpecValidationError, match="unknown top-level field"):
        compose_backtest_spec(
            '{"schema_version": 1, "account": {"currency": "USDT"}}',
            ['{"schema_version": 1, "account": {"currency": "BTC"}, "strategy": {"id": "a"}}'],
        )

    spec = compose_backtest_spec(
        json.dumps({"schema_version": 1, **_profile_without_instruments()}),
        [
            '{"schema_version": 1, "strategy": {"id": "first", "instruments": ["BTC/USDT:USDT"]}}',
            '{"schema_version": 1, "strategy": {"id": "second", "instruments": ["BTC/USDT:USDT"]}}',
        ],
    )

    assert [strategy.payload["id"] for strategy in spec.strategies] == ["first", "second"]


@pytest.mark.parametrize("surface", ["complete", "composed", "direct"])
def test_resolved_spec_rejects_duplicate_strategy_ids_before_references(surface):
    from ohlryn.config import (
        BacktestSpec,
        SpecValidationError,
        compose_backtest_spec,
        load_backtest_spec,
    )

    jsonc_strategies = [
        {"id": "duplicate", "instruments": ["BTC/USDT:USDT"]},
        {"id": "duplicate", "instruments": ["ETH/USDT:USDT"]},
    ]
    direct_strategies = [
        {"id": "duplicate", "instrument_ids": ["BTC-USDT"]},
        {"id": "duplicate", "instrument_ids": ["UNKNOWN"]},
    ]

    with pytest.raises(SpecValidationError) as error:
        if surface == "complete":
            profile = _profile_without_instruments()
            load_backtest_spec(
                json.dumps({"schema_version": 1, **profile, "strategies": jsonc_strategies})
            )
        elif surface == "composed":
            profile = _profile_without_instruments()
            compose_backtest_spec(
                json.dumps({"schema_version": 1, **profile}),
                [
                    json.dumps({"schema_version": 1, "strategy": strategy})
                    for strategy in jsonc_strategies
                ],
            )
        else:
            profile = _required_profile_payload()
            BacktestSpec(schema_version=1, strategies=tuple(direct_strategies), **profile)

    assert str(error.value) == "duplicate strategy id: duplicate"


def test_compose_rejects_bare_strategy_document_string():
    from ohlryn.config import SpecValidationError, compose_backtest_spec

    with pytest.raises(SpecValidationError, match="strategy_texts|strategy documents"):
        compose_backtest_spec(
            '{"schema_version": 1}',
            '{"schema_version": 1, "strategy": {"id": "a"}}',
        )


def test_backtest_spec_constructor_coerces_and_freezes_raw_strategy_mappings():
    from ohlryn.config import BacktestSpec, SpecValidationError, StrategyConfig

    payload = {"id": "a", "params": {"window": 10}}

    spec = BacktestSpec(
        schema_version=1,
        strategies=(payload,),
        **_required_profile_payload(),
    )
    payload["id"] = "mutated"
    payload["params"]["window"] = 20

    assert isinstance(spec.strategies[0], StrategyConfig)
    assert spec.strategies[0].payload["id"] == "a"
    assert spec.strategies[0].payload["params"]["window"] == 10

    with pytest.raises(SpecValidationError, match="strategies item"):
        BacktestSpec(
            schema_version=1,
            strategies=("not a mapping",),
            **_required_profile_payload(),
        )


def test_backtest_spec_freezes_nested_mappings_inside_strategy_tuples():
    from ohlryn.config import BacktestSpec

    nested = {"thresholds": [1, 2]}
    payload = {"id": "a", "params": (nested,)}

    spec = BacktestSpec(
        schema_version=1,
        strategies=(payload,),
        **_required_profile_payload(),
    )
    nested["thresholds"].append(3)
    nested["extra"] = "mutated"

    assert spec.strategies[0].payload["params"][0]["thresholds"] == (1, 2)
    assert "extra" not in spec.strategies[0].payload["params"][0]


def test_fingerprint_is_stable_under_key_ordering_differences():
    from ohlryn.config import load_backtest_spec

    profile = _required_profile_payload()
    instrument = profile["instruments"][0]
    profile = _profile_without_instruments()
    left = load_backtest_spec(
        json.dumps(
            {
                "schema_version": 1,
                **profile,
                "strategies": [
                    {
                        "id": "a",
                        "instruments": [instrument],
                        "source": {"module": "x", "class": "Y"},
                    }
                ],
            }
        )
    )
    right = load_backtest_spec(
        json.dumps(
            {
                "strategies": [
                    {
                        "source": {"class": "Y", "module": "x"},
                        "id": "a",
                        "instruments": [dict(reversed(list(instrument.items())))],
                    }
                ],
                "cost_model": dict(reversed(list(profile["cost_model"].items()))),
                "execution_policy": dict(reversed(list(profile["execution_policy"].items()))),
                "mark_policy": dict(reversed(list(profile["mark_policy"].items()))),
                "liquidation_policy": dict(reversed(list(profile["liquidation_policy"].items()))),
                "account": dict(reversed(list(profile["account"].items()))),
                "schema_version": 1,
            }
        )
    )

    assert left.fingerprint() == right.fingerprint()


def test_fingerprint_canonicalizes_equal_int_and_float_values_recursively():
    from ohlryn.config import load_backtest_spec

    left_instrument = {**_required_profile_payload()["instruments"][0], "multiplier": 1}
    left = _profile_without_instruments()
    left["account"]["initial_cash"] = 10_000
    left["data"] = {"nested": {"limit": 5, "zero": 0}}
    left["strategies"] = [
        {"id": "a", "instruments": [left_instrument], "params": {"window": 10, "threshold": 1}}
    ]

    right_instrument = {**_required_profile_payload()["instruments"][0], "multiplier": 1.0}
    right = _profile_without_instruments()
    right["account"]["initial_cash"] = 10_000.0
    right["data"] = {"nested": {"limit": 5.0, "zero": -0.0}}
    right["strategies"] = [
        {"id": "a", "instruments": [right_instrument], "params": {"window": 10.0, "threshold": 1.0}}
    ]

    left_spec = load_backtest_spec(json.dumps({"schema_version": 1, **left}))
    right_spec = load_backtest_spec(json.dumps({"schema_version": 1, **right}))

    assert left_spec == right_spec
    assert left_spec.fingerprint() == right_spec.fingerprint()


def test_backtest_spec_equality_distinguishes_json_bool_from_numeric_values():
    from ohlryn.config import BacktestSpec, load_backtest_spec

    boolean_profile = _profile_without_instruments()
    boolean_profile["strategies"] = [
        {"id": "a", "instruments": ["BTC/USDT:USDT"], "params": {"flag": True}}
    ]
    numeric_profile = _profile_without_instruments()
    numeric_profile["strategies"] = [
        {"id": "a", "instruments": ["BTC/USDT:USDT"], "params": {"flag": 1}}
    ]

    boolean_spec = load_backtest_spec(json.dumps({"schema_version": 1, **boolean_profile}))
    numeric_spec = load_backtest_spec(json.dumps({"schema_version": 1, **numeric_profile}))

    assert boolean_spec != numeric_spec
    assert boolean_spec.fingerprint() != numeric_spec.fingerprint()
    assert boolean_spec.__eq__(object()) is NotImplemented
    assert boolean_spec != object()
    with pytest.raises(TypeError):
        hash(boolean_spec)
    assert isinstance(boolean_spec, BacktestSpec)


def test_direct_constructor_rejects_non_finite_strategy_and_opaque_values():
    from ohlryn.config import BacktestSpec, SpecValidationError

    with pytest.raises(SpecValidationError, match="finite"):
        BacktestSpec(
            schema_version=1,
            strategies=({"id": "a", "params": {"threshold": float("nan")}},),
            **_required_profile_payload(),
        )

    with pytest.raises(SpecValidationError, match="finite"):
        BacktestSpec(
            schema_version=1,
            strategies=({"id": "a"},),
            data={"limit": float("inf")},
            **_required_profile_payload(),
        )


@pytest.mark.parametrize(
    "invalid_value",
    [
        {"not", "json"},
        b"not-json",
        object(),
    ],
)
def test_direct_constructor_rejects_non_json_strategy_values(invalid_value):
    from ohlryn.config import BacktestSpec, SpecValidationError

    with pytest.raises(SpecValidationError, match="JSON-compatible"):
        BacktestSpec(
            schema_version=1,
            strategies=({"id": "a", "params": {"invalid": invalid_value}},),
            **_required_profile_payload(),
        )


def test_direct_constructor_rejects_non_string_mapping_keys_without_collision():
    from ohlryn.config import BacktestSpec, SpecValidationError

    with pytest.raises(SpecValidationError, match="keys must be strings"):
        BacktestSpec(
            schema_version=1,
            strategies=({"id": "a"},),
            data={1: "integer key", "1": "string key"},
            **_required_profile_payload(),
        )

    profile = _required_profile_payload()
    profile["account"] = {**profile["account"], 1: "integer key", "extra": "string key"}
    with pytest.raises(SpecValidationError, match="keys must be strings"):
        BacktestSpec(
            schema_version=1,
            strategies=({"id": "a"},),
            **profile,
        )


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"data": {"label": "bad\ud800"}}, "resolved spec string must be UTF-8 encodable"),
        (
            {"strategies": ({"id": "a", "label": "bad\ud800"},)},
            "resolved spec string must be UTF-8 encodable",
        ),
        ({"data": {"bad\ud800": "value"}}, "resolved spec object key must be UTF-8 encodable"),
    ],
)
def test_direct_constructor_eagerly_rejects_non_utf8_canonical_strings(overrides, message):
    from ohlryn.config import BacktestSpec, SpecValidationError

    arguments = {
        "schema_version": 1,
        "strategies": ({"id": "a"},),
        **_required_profile_payload(),
        **overrides,
    }
    with pytest.raises(SpecValidationError) as error:
        BacktestSpec(**arguments)

    assert str(error.value) == message


def test_parser_and_direct_specs_reject_integers_over_public_resource_bound():
    from ohlryn.config import (
        MAX_INTEGER_DIGITS,
        BacktestSpec,
        SpecValidationError,
        StrategyConfig,
        parse_jsonc,
    )

    assert MAX_INTEGER_DIGITS == 512
    at_limit_text = "9" * MAX_INTEGER_DIGITS
    at_limit_int = parse_jsonc(f'{{"value": {at_limit_text}}}')["value"]
    at_limit_spec = BacktestSpec(
        schema_version=1,
        strategies=({"id": "a", "value": at_limit_int},),
        **_required_profile_payload(),
    )
    assert len(at_limit_spec.fingerprint()) == 64

    over_limit_text = "1" * (MAX_INTEGER_DIGITS + 1)
    with pytest.raises(SpecValidationError, match="512"):
        parse_jsonc(f'{{"value": {over_limit_text}}}')

    over_limit_int = 10**MAX_INTEGER_DIGITS
    with pytest.raises(SpecValidationError, match="512"):
        StrategyConfig({"value": over_limit_int})


def test_fingerprint_defensively_rejects_over_limit_integer_state():
    from ohlryn.config import MAX_INTEGER_DIGITS, SpecValidationError, load_backtest_spec

    spec = load_backtest_spec(
        json.dumps(
            {
                "schema_version": 1,
                **_profile_without_instruments(),
                "strategies": [{"id": "a", "instruments": ["BTC/USDT:USDT"]}],
            }
        )
    )
    object.__setattr__(spec.account, "initial_cash", 10**MAX_INTEGER_DIGITS)

    with pytest.raises(SpecValidationError, match="512"):
        spec.fingerprint()


def test_fingerprint_defensively_rejects_non_utf8_state_after_hostile_mutation():
    from ohlryn.config import SpecValidationError, load_backtest_spec

    spec = load_backtest_spec(
        json.dumps(
            {
                "schema_version": 1,
                **_profile_without_instruments(),
                "strategies": [{"id": "a", "instruments": ["BTC/USDT:USDT"]}],
            }
        )
    )
    object.__setattr__(spec, "data", MappingProxyType({"label": "bad\ud800"}))

    with pytest.raises(SpecValidationError) as error:
        spec.fingerprint()

    assert str(error.value) == "resolved spec string must be UTF-8 encodable"


@pytest.mark.parametrize("payload", [None, [], "not-an-object"])
def test_strategy_config_constructor_normalizes_non_mapping_errors(payload):
    from ohlryn.config import SpecValidationError, StrategyConfig

    with pytest.raises(SpecValidationError, match="payload.*object"):
        StrategyConfig(payload)


def test_backtest_spec_constructor_normalizes_non_sequence_strategies_error():
    from ohlryn.config import BacktestSpec, SpecValidationError

    with pytest.raises(SpecValidationError, match="strategies.*array"):
        BacktestSpec(
            schema_version=1,
            strategies=None,
            **_required_profile_payload(),
        )


def test_fingerprint_translates_unexpected_json_serialization_errors():
    from ohlryn.config import SpecValidationError, load_backtest_spec

    spec = load_backtest_spec(
        json.dumps(
            {
                "schema_version": 1,
                **_profile_without_instruments(),
                "strategies": [{"id": "a", "instruments": ["BTC/USDT:USDT"]}],
            }
        )
    )
    object.__setattr__(spec, "data", MappingProxyType({"corrupt": object()}))

    with pytest.raises(SpecValidationError, match="fingerprint.*serial"):
        spec.fingerprint()


def test_recursive_freeze_rejects_cycles_but_allows_shared_acyclic_values():
    from ohlryn.config import BacktestSpec, SpecValidationError, StrategyConfig

    cyclic_mapping = {}
    cyclic_mapping["self"] = cyclic_mapping
    with pytest.raises(SpecValidationError, match="cyclic"):
        StrategyConfig({"params": cyclic_mapping})

    cyclic_list = []
    cyclic_list.append(cyclic_list)
    with pytest.raises(SpecValidationError, match="cyclic"):
        BacktestSpec(
            schema_version=1,
            strategies=({"id": "a"},),
            data={"cycle": cyclic_list},
            **_required_profile_payload(),
        )

    shared = [{"value": 1}]
    config = StrategyConfig({"left": shared, "right": shared})
    assert config.payload["left"] == config.payload["right"]


@pytest.mark.parametrize("operation", ["fingerprint", "snapshot", "copy"])
def test_canonical_spec_operations_translate_hostile_cycle_recursion(operation):
    from ohlryn.config import SpecValidationError, load_backtest_spec

    spec = load_backtest_spec(
        json.dumps(
            {
                "schema_version": 1,
                **_profile_without_instruments(),
                "strategies": [{"id": "a", "instruments": ["BTC/USDT:USDT"]}],
            }
        )
    )
    corrupt_cycle = []
    corrupt_cycle.append(corrupt_cycle)
    object.__setattr__(spec, "data", MappingProxyType({"cycle": corrupt_cycle}))

    with pytest.raises(SpecValidationError) as error:
        getattr(spec, operation)()

    assert str(error.value) == "resolved spec nesting exceeds maximum depth 64"


def test_direct_and_backtest_nesting_share_exact_container_depth_limit():
    from ohlryn.config import BacktestSpec, SpecValidationError, StrategyConfig

    strategy_at_limit = StrategyConfig({"nested": _nested_lists(63)})
    assert strategy_at_limit.payload["nested"]
    with pytest.raises(SpecValidationError, match="nesting.*64|64.*nesting"):
        StrategyConfig({"nested": _nested_lists(64)})

    spec_at_limit = BacktestSpec(
        schema_version=1,
        strategies=({"id": "a"},),
        data={"nested": _nested_lists(62)},
        **_required_profile_payload(),
    )
    assert spec_at_limit == spec_at_limit
    assert len(spec_at_limit.fingerprint()) == 64
    with pytest.raises(SpecValidationError, match="nesting.*64|64.*nesting"):
        BacktestSpec(
            schema_version=1,
            strategies=({"id": "a"},),
            data={"nested": _nested_lists(63)},
            **_required_profile_payload(),
        )


def test_very_deep_acyclic_inputs_never_leak_recursion_error():
    from ohlryn.config import SpecValidationError, StrategyConfig, parse_jsonc

    very_deep = _nested_lists(2_000)
    with pytest.raises(SpecValidationError, match="nesting|depth"):
        StrategyConfig({"nested": very_deep})

    deep_json = "[" * 2_000 + "null" + "]" * 2_000
    with pytest.raises(SpecValidationError, match="nesting|depth"):
        parse_jsonc(deep_json)


@pytest.mark.parametrize("data", [None, [], "not-an-object"])
def test_backtest_spec_normalizes_non_mapping_opaque_field_errors(data):
    from ohlryn.config import BacktestSpec, SpecValidationError

    with pytest.raises(SpecValidationError, match="data.*object"):
        BacktestSpec(
            schema_version=1,
            strategies=({"id": "a"},),
            data=data,
            **_required_profile_payload(),
        )


@pytest.mark.parametrize("text", [None, b"{}", 123])
def test_parse_and_load_normalize_non_string_text_errors(text):
    from ohlryn.config import SpecValidationError, load_backtest_spec, parse_jsonc

    with pytest.raises(SpecValidationError, match="text.*string"):
        parse_jsonc(text)
    with pytest.raises(SpecValidationError, match="text.*string"):
        load_backtest_spec(text)


@pytest.mark.parametrize("strategy_texts", [None, {"not-a-sequence"}])
def test_compose_normalizes_non_sequence_strategy_documents(strategy_texts):
    from ohlryn.config import SpecValidationError, compose_backtest_spec

    profile = json.dumps({"schema_version": 1, **_required_profile_payload()})
    with pytest.raises(SpecValidationError, match="strategy_texts.*array"):
        compose_backtest_spec(profile, strategy_texts)


@pytest.mark.parametrize("strategy_text", [None, 123, b"{}"])
def test_compose_normalizes_non_string_strategy_document_items(strategy_text):
    from ohlryn.config import SpecValidationError, compose_backtest_spec

    profile = json.dumps({"schema_version": 1, **_profile_without_instruments()})
    with pytest.raises(SpecValidationError, match="strategy config 0 text.*string"):
        compose_backtest_spec(profile, [strategy_text])

import json

import pytest


class _RaisingHash:
    def __hash__(self) -> int:
        raise RuntimeError("broken hash")


class _RaisingEquality:
    __hash__ = None

    def __eq__(self, other: object) -> bool:
        raise RuntimeError("broken equality")


class _RaisingBaseExceptionHash:
    def __hash__(self) -> int:
        raise KeyboardInterrupt


def _complete_payload() -> dict[str, object]:
    disabled = {"enabled": False, "model": "none", "rate": 0}
    return {
        "schema_version": 1,
        "account": {
            "settlement_currency": "USDT",
            "initial_cash": 10_000,
            "margin": {
                "policy": "cash",
                "leverage": 1,
                "borrow_enabled": False,
                "naked_short_enabled": False,
            },
        },
        "instruments": [
            {
                "id": "BTC-USDT",
                "currency": "BTC",
                "settlement_currency": "USDT",
                "type": "perpetual",
                "multiplier": 1,
                "tick_size": 0.1,
                "quantity_step": 0.001,
            }
        ],
        "cost_model": {
            "commission": disabled,
            "slippage": disabled,
            "funding": disabled,
        },
        "calendar": {
            "id": "crypto-24x7",
            "kind": "always_open",
            "version": "1",
            "timezone": "UTC",
        },
        "execution_policy": {"event_order": "candle_event_order_v1"},
        "mark_policy": {"policy": "position_worst"},
        "liquidation_policy": {"maintenance_margin_rate": 0},
        "strategies": [{"id": "demo", "instrument_ids": ["BTC-USDT"]}],
    }


def test_execution_policy_has_one_exact_public_vocabulary() -> None:
    from ohlryn.backtest import EventOrderPolicy, ExecutionPolicySpec

    policy = ExecutionPolicySpec(event_order="candle_event_order_v1")

    assert {item.value for item in EventOrderPolicy} == {"candle_event_order_v1"}
    assert policy.event_order is EventOrderPolicy.CANDLE_EVENT_ORDER_V1


@pytest.mark.parametrize(
    "event_order",
    [None, "", "ohlc_priority_v1", "ohlc_priority_v2", "candle_event_order_v2"],
)
def test_execution_policy_rejects_unknown_direct_values(event_order: object) -> None:
    from ohlryn.backtest import ExecutionPolicySpec, SpecValidationError

    with pytest.raises(SpecValidationError, match="candle_event_order_v1"):
        ExecutionPolicySpec(event_order=event_order)


@pytest.mark.parametrize("event_order", [_RaisingHash(), _RaisingEquality()])
def test_execution_policy_normalizes_adversarial_enum_coercion(
    event_order: object,
) -> None:
    from ohlryn.backtest import ExecutionPolicySpec, SpecValidationError

    with pytest.raises(SpecValidationError, match="candle_event_order_v1"):
        ExecutionPolicySpec(event_order=event_order)


def test_execution_policy_does_not_swallow_base_exceptions() -> None:
    from ohlryn.backtest import ExecutionPolicySpec

    with pytest.raises(KeyboardInterrupt):
        ExecutionPolicySpec(event_order=_RaisingBaseExceptionHash())


def test_config_resolves_required_typed_execution_policy() -> None:
    from ohlryn.backtest import EventOrderPolicy, ExecutionPolicySpec
    from ohlryn.config import load_backtest_spec

    resolved = load_backtest_spec(json.dumps(_complete_payload()))

    assert isinstance(resolved.execution_policy, ExecutionPolicySpec)
    assert resolved.execution_policy.event_order is EventOrderPolicy.CANDLE_EVENT_ORDER_V1


def test_execution_policy_public_reexports_preserve_identity() -> None:
    from ohlryn import backtest, config
    from ohlryn.backtest import spec

    assert config.EventOrderPolicy is spec.EventOrderPolicy
    assert config.ExecutionPolicySpec is spec.ExecutionPolicySpec
    assert backtest.EventOrderPolicy is spec.EventOrderPolicy
    assert backtest.ExecutionPolicySpec is spec.ExecutionPolicySpec


def test_complete_and_composed_configs_require_execution_policy() -> None:
    from ohlryn.config import SpecValidationError, compose_backtest_spec, load_backtest_spec

    payload = _complete_payload()
    del payload["execution_policy"]
    strategies = payload.pop("strategies")

    with pytest.raises(SpecValidationError, match="execution_policy"):
        load_backtest_spec(json.dumps({**payload, "strategies": strategies}))
    with pytest.raises(SpecValidationError, match="execution_policy"):
        compose_backtest_spec(
            json.dumps(payload),
            [json.dumps({"schema_version": 1, "strategy": strategies[0]})],
        )


@pytest.mark.parametrize(
    "execution_policy",
    [
        None,
        [],
        "candle_event_order_v1",
        {},
        {"event_order": "ohlc_priority_v1"},
        {"event_order": "ohlc_priority_v2"},
        {"event_order": "candle_event_order_v1", "intrabar_path": "open-high-low-close"},
    ],
)
def test_config_rejects_malformed_or_extended_execution_policy(
    execution_policy: object,
) -> None:
    from ohlryn.config import SpecValidationError, load_backtest_spec

    payload = _complete_payload()
    payload["execution_policy"] = execution_policy

    with pytest.raises(SpecValidationError, match="execution_policy|event_order"):
        load_backtest_spec(json.dumps(payload))


def test_candle_event_order_v1_exposes_the_full_risk_first_stage_order() -> None:
    from ohlryn.backtest import (
        CANDLE_EVENT_ORDER_V1_STAGE_ORDER,
        ExecutionPolicySpec,
        ExecutionStage,
        resolve_execution_stage_order,
    )

    expected = (
        "funding",
        "liquidation",
        "stop_loss",
        "entry",
        "position_adjustment",
        "exit",
        "grid",
        "ranking_entry",
        "take_profit",
    )
    policy = ExecutionPolicySpec(event_order="candle_event_order_v1")

    assert tuple(stage.value for stage in CANDLE_EVENT_ORDER_V1_STAGE_ORDER) == expected
    assert resolve_execution_stage_order(list(reversed(expected)), policy) == tuple(
        ExecutionStage(stage) for stage in expected
    )


@pytest.mark.parametrize(
    ("stages", "expected"),
    [
        (["take_profit", "liquidation"], ("liquidation", "take_profit")),
        (["take_profit", "stop_loss"], ("stop_loss", "take_profit")),
        (["stop_loss", "entry"], ("stop_loss", "entry")),
        (["stop_loss", "position_adjustment"], ("stop_loss", "position_adjustment")),
        (["grid", "exit"], ("exit", "grid")),
        (["liquidation", "funding"], ("funding", "liquidation")),
    ],
)
def test_candle_event_order_v1_golden_collision_precedence(
    stages: list[str], expected: tuple[str, ...]
) -> None:
    from ohlryn.backtest import ExecutionPolicySpec, resolve_execution_stage_order

    resolved = resolve_execution_stage_order(
        stages,
        ExecutionPolicySpec(event_order="candle_event_order_v1"),
    )

    assert tuple(stage.value for stage in resolved) == expected


def test_stage_resolver_preserves_duplicate_stages() -> None:
    from ohlryn.backtest import ExecutionPolicySpec, resolve_execution_stage_order

    resolved = resolve_execution_stage_order(
        ["exit", "stop_loss", "exit", "entry", "stop_loss"],
        ExecutionPolicySpec(event_order="candle_event_order_v1"),
    )

    assert tuple(stage.value for stage in resolved) == (
        "stop_loss",
        "stop_loss",
        "entry",
        "exit",
        "exit",
    )


@pytest.mark.parametrize("stages", [None, "entry", {"entry"}, {"stage": "entry"}])
def test_stage_resolver_rejects_non_array_inputs(stages: object) -> None:
    from ohlryn.backtest import (
        ExecutionPolicySpec,
        SpecValidationError,
        resolve_execution_stage_order,
    )

    with pytest.raises(SpecValidationError, match="stages.*array"):
        resolve_execution_stage_order(
            stages,
            ExecutionPolicySpec(event_order="candle_event_order_v1"),
        )


def test_stage_resolver_rejects_unknown_stages_and_untyped_policies() -> None:
    from ohlryn.backtest import (
        ExecutionPolicySpec,
        SpecValidationError,
        resolve_execution_stage_order,
    )

    with pytest.raises(SpecValidationError, match="unknown execution stage"):
        resolve_execution_stage_order(
            ["entry", "rebalance"],
            ExecutionPolicySpec(event_order="candle_event_order_v1"),
        )
    with pytest.raises(SpecValidationError, match="ExecutionPolicySpec"):
        resolve_execution_stage_order(["entry"], {"event_order": "candle_event_order_v1"})

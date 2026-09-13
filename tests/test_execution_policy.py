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
                "max_leverage": 1,
                "short_enabled": False,
            },
        },
        "cost_model": {
            "commission": disabled,
            "slippage": disabled,
            "funding": {"enabled": False},
        },
        "execution_policy": {"event_order": "candle_event_order_v1"},
        "mark_policy": {"policy": "position_worst"},
        "liquidation_policy": {"maintenance_margin_rate": 0},
        "strategies": [
            {
                "id": "demo",
                "instruments": [
                    {
                        "id": "BTC-USDT",
                        "currency": "BTC",
                        "settlement_currency": "USDT",
                        "type": "perpetual",
                        "multiplier": 1,
                    }
                ],
                "calendar": "always_open",
            }
        ],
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


def test_backtest_identity_preserves_the_live_limit_policy_it_does_not_execute() -> None:
    from ohlryn.config import load_backtest_spec

    payload = _complete_payload()
    payload["execution_policy"] = {
        "event_order": "candle_event_order_v1",
        "orders": {
            "order_type": "LIMIT",
            "time_in_force": "GTC",
            "timeout_seconds": 60,
        },
    }

    resolved = load_backtest_spec(json.dumps(payload))

    assert dict(resolved.execution_policy.orders or {}) == {
        "order_type": "LIMIT",
        "time_in_force": "GTC",
        "timeout_seconds": 60,
    }
    assert resolved.snapshot()["execution_policy"]["orders"]["time_in_force"] == "GTC"


def test_backtest_identity_preserves_each_strategy_order_override() -> None:
    from ohlryn.config import load_backtest_spec

    payload = _complete_payload()
    payload["execution_policy"] = {
        "event_order": "candle_event_order_v1",
        "orders": {"order_type": "MARKET", "timeout_seconds": 60},
    }
    payload["strategies"][0]["execution_policy"] = {
        "orders": {
            "order_type": "LIMIT",
            "time_in_force": "GTC",
            "timeout_seconds": 60,
        }
    }

    resolved = load_backtest_spec(json.dumps(payload))

    assert resolved.snapshot()["strategies"][0]["execution_policy"]["orders"] == {
        "order_type": "LIMIT",
        "time_in_force": "GTC",
        "timeout_seconds": 60,
    }


def test_execution_policy_public_reexports_preserve_identity() -> None:
    from ohlryn import backtest, config
    from ohlryn.backtest import spec

    assert config.EventOrderPolicy is spec.EventOrderPolicy
    assert config.ExecutionPolicySpec is spec.ExecutionPolicySpec
    assert backtest.EventOrderPolicy is spec.EventOrderPolicy
    assert backtest.ExecutionPolicySpec is spec.ExecutionPolicySpec


def test_an_unstated_execution_policy_resolves_to_the_only_order_there_is() -> None:
    """합법값이 하나뿐인 필드를 적게 만들지 않는다.

    적지 않아도 resolved spec에는 그 값이 남으므로, manifest를 읽는 사람은
    어느 쪽이든 런이 쓴 순서를 본다.
    """

    from ohlryn.backtest import EventOrderPolicy
    from ohlryn.config import compose_backtest_spec, load_backtest_spec

    payload = _complete_payload()
    del payload["execution_policy"]
    strategies = payload.pop("strategies")

    direct = load_backtest_spec(json.dumps({**payload, "strategies": strategies}))
    composed = compose_backtest_spec(
        json.dumps(payload),
        [json.dumps({"schema_version": 1, "strategy": strategies[0]})],
    )

    for spec in (direct, composed):
        assert spec.execution_policy.event_order is EventOrderPolicy.CANDLE_EVENT_ORDER_V1


@pytest.mark.parametrize(
    "execution_policy",
    [
        None,
        [],
        "candle_event_order_v1",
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


class TestStopLossFillPrice:
    """Long stop-loss trigger/gap semantics ported from the historical simulator."""

    def _resolve(self, *, stop=95.0, open_=100.0, low=90.0, high=101.0):
        from ohlryn.backtest import resolve_stop_loss_fill_price
        from ohlryn.models.trade import PositionSide

        return resolve_stop_loss_fill_price(
            side=PositionSide.LONG,
            trigger_price=stop,
            open_price=open_,
            low_price=low,
            high_price=high,
        )

    def test_no_trigger_when_low_stays_above_stop(self) -> None:
        assert self._resolve(stop=95.0, low=96.0) is None

    def test_intrabar_breach_fills_at_the_stop_price(self) -> None:
        assert self._resolve(stop=95.0, open_=100.0, low=94.0) == 95.0

    def test_gap_below_stop_fills_at_the_open(self) -> None:
        assert self._resolve(stop=95.0, open_=93.0, low=92.0) == 93.0

    def test_touch_exactly_at_stop_triggers(self) -> None:
        assert self._resolve(stop=95.0, open_=100.0, low=95.0) == 95.0

    def test_profit_stop_above_open_fills_at_the_open(self) -> None:
        # Trailing/profit stop above the candle open closes at the open.
        assert self._resolve(stop=101.0, open_=100.0, low=99.0) == 100.0


class TestTakeProfitFillPrice:
    """Long take-profit trigger/gap semantics ported from the historical simulator."""

    def _resolve(self, *, take=110.0, open_=100.0, low=99.0, high=111.0):
        from ohlryn.backtest import resolve_take_profit_fill_price
        from ohlryn.models.trade import PositionSide

        return resolve_take_profit_fill_price(
            side=PositionSide.LONG,
            trigger_price=take,
            open_price=open_,
            low_price=low,
            high_price=high,
        )

    def test_no_trigger_when_high_stays_below_target(self) -> None:
        assert self._resolve(take=110.0, high=109.0) is None

    def test_intrabar_reach_fills_at_the_target_price(self) -> None:
        assert self._resolve(take=110.0, open_=100.0, high=112.0) == 110.0

    def test_gap_above_target_fills_at_the_open(self) -> None:
        assert self._resolve(take=110.0, open_=115.0, high=116.0) == 115.0

    def test_touch_exactly_at_target_triggers(self) -> None:
        assert self._resolve(take=110.0, open_=100.0, high=110.0) == 110.0


class TestGridEntryFillPrice:
    @staticmethod
    def _resolve(level, open_, low, high):
        from ohlryn.backtest import resolve_grid_entry_fill_price
        from ohlryn.models.trade import PositionSide

        return resolve_grid_entry_fill_price(
            side=PositionSide.LONG,
            level_price=level,
            open_price=open_,
            low_price=low,
            high_price=high,
        )

    def test_no_fill_when_low_stays_above_the_level(self) -> None:
        assert self._resolve(9.9, 10.2, 10.0, 10.4) is None

    def test_traded_through_level_fills_at_the_level_price(self) -> None:
        assert self._resolve(9.9, 10.2, 9.85, 10.4) == 9.9

    def test_gap_below_level_fills_at_the_open(self) -> None:
        # A resting buy limit crosses a gap-down open at the better price.
        assert self._resolve(9.9, 8.5, 8.3, 8.7) == 8.5

    def test_touch_exactly_at_the_level_fills_there(self) -> None:
        assert self._resolve(9.9, 10.0, 9.9, 10.2) == 9.9


class TestLongEntryTargetFillPrice:
    @staticmethod
    def _resolve(trigger, open_, low, high):
        from ohlryn.backtest import resolve_long_entry_target_fill_price

        return resolve_long_entry_target_fill_price(
            trigger_price=trigger,
            open_price=open_,
            low_price=low,
            high_price=high,
        )

    def test_unreached_trigger_does_not_fill(self) -> None:
        assert self._resolve(110.0, 100.0, 99.0, 109.0) is None

    def test_intrabar_trigger_fills_at_the_trigger_price(self) -> None:
        assert self._resolve(110.0, 100.0, 99.0, 112.0) == 110.0

    def test_touching_the_trigger_exactly_fills(self) -> None:
        assert self._resolve(110.0, 100.0, 99.0, 110.0) == 110.0

    def test_gap_above_trigger_fills_at_the_open(self) -> None:
        assert self._resolve(110.0, 115.0, 114.0, 116.0) == 115.0


class TestShortEntryTargetFillPrice:
    @staticmethod
    def _resolve(trigger, open_, low, high):
        from ohlryn.backtest import resolve_short_entry_target_fill_price

        return resolve_short_entry_target_fill_price(
            trigger_price=trigger,
            open_price=open_,
            low_price=low,
            high_price=high,
        )

    def test_unreached_trigger_does_not_fill(self) -> None:
        assert self._resolve(90.0, 100.0, 91.0, 101.0) is None

    def test_intrabar_trigger_fills_at_the_trigger_price(self) -> None:
        assert self._resolve(90.0, 100.0, 88.0, 101.0) == 90.0

    def test_gap_below_trigger_fills_at_the_open(self) -> None:
        assert self._resolve(90.0, 85.0, 84.0, 86.0) == 85.0


class TestShortRiskFillPrices:
    @staticmethod
    def _sl(stop, open_, low, high):
        from ohlryn.backtest import resolve_stop_loss_fill_price
        from ohlryn.models.trade import PositionSide

        return resolve_stop_loss_fill_price(
            side=PositionSide.SHORT,
            trigger_price=stop,
            open_price=open_,
            low_price=low,
            high_price=high,
        )

    @staticmethod
    def _tp(tp, open_, low, high):
        from ohlryn.backtest import resolve_take_profit_fill_price
        from ohlryn.models.trade import PositionSide

        return resolve_take_profit_fill_price(
            side=PositionSide.SHORT,
            trigger_price=tp,
            open_price=open_,
            low_price=low,
            high_price=high,
        )

    @staticmethod
    def _grid(level, open_, low, high):
        from ohlryn.backtest import resolve_grid_entry_fill_price
        from ohlryn.models.trade import PositionSide

        return resolve_grid_entry_fill_price(
            side=PositionSide.SHORT,
            level_price=level,
            open_price=open_,
            low_price=low,
            high_price=high,
        )

    def test_short_stop_triggers_when_high_reaches_it(self) -> None:
        assert self._sl(11, 10.5, 10.2, 11.2) == 11
        assert self._sl(11, 10.5, 10.2, 10.9) is None

    def test_short_stop_gap_above_fills_at_the_open(self) -> None:
        assert self._sl(11, 11.5, 11.2, 11.8) == 11.5

    def test_short_target_triggers_when_low_reaches_it(self) -> None:
        assert self._tp(9, 9.5, 8.8, 9.8) == 9
        assert self._tp(9, 9.5, 9.2, 9.8) is None

    def test_short_target_gap_below_fills_at_the_open(self) -> None:
        assert self._tp(9, 8.5, 8.2, 8.8) == 8.5

    def test_short_grid_level_fills_when_high_reaches_it(self) -> None:
        assert self._grid(11, 10.5, 10.2, 11.2) == 11
        assert self._grid(11, 10.5, 10.2, 10.9) is None

    def test_short_grid_gap_above_fills_at_the_improved_open(self) -> None:
        # A resting sell limit crosses a gap-up open at the better price.
        assert self._grid(11, 11.5, 11.2, 11.8) == 11.5

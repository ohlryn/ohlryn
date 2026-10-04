"""Public mark and liquidation policy contracts, and the isolated liquidation price."""

import json

import pytest


class _RaisingEquality:
    __hash__ = None

    def __eq__(self, other: object) -> bool:
        raise RuntimeError("broken equality")


class _RaisingBaseExceptionEquality:
    __hash__ = None

    def __eq__(self, other: object) -> bool:
        raise KeyboardInterrupt


def _complete_payload(
    *,
    margin_policy: str = "cash",
    account_leverage: int | float = 1,
    mark_policy: str = "position_worst",
    maintenance_margin_rate: int | float = 0,
) -> dict[str, object]:
    disabled = {"enabled": False, "model": "none", "rate": 0}
    return {
        "schema_version": 1,
        "account": {
            "settlement_currency": "USDT",
            "initial_cash": 10_000,
            "margin": {
                "policy": margin_policy,
                "max_leverage": account_leverage,
                "short_enabled": margin_policy != "cash",
            },
        },
        "cost_model": {
            "commission": disabled,
            "slippage": disabled,
            "funding": {"enabled": False},
        },
        "execution_policy": {"event_order": "candle_event_order_v1"},
        "mark_policy": {"policy": mark_policy},
        "liquidation_policy": {"maintenance_margin_rate": maintenance_margin_rate},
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


def test_mark_and_liquidation_specs_have_exact_public_vocabulary_and_identity() -> None:
    from ohlryn import backtest, config
    from ohlryn.backtest import spec
    from ohlryn.config import LiquidationPolicySpec, MarkPolicy, MarkPolicySpec

    mark = MarkPolicySpec(policy="position_worst")
    liquidation = LiquidationPolicySpec(maintenance_margin_rate=0.01)

    assert {policy.value for policy in MarkPolicy} == {
        "position_worst",
        "underlying_netting",
    }
    assert mark.policy is MarkPolicy.POSITION_WORST
    assert liquidation.maintenance_margin_rate == 0.01
    assert config.MarkPolicy is spec.MarkPolicy is backtest.MarkPolicy
    assert config.MarkPolicySpec is spec.MarkPolicySpec is backtest.MarkPolicySpec
    assert (
        config.LiquidationPolicySpec is spec.LiquidationPolicySpec is backtest.LiquidationPolicySpec
    )
    assert {policy.value for policy in config.MarginPolicy} == {"cash", "cross", "isolated"}


@pytest.mark.parametrize(
    ("margin_policy", "leverage", "mark_policy", "rate"),
    [
        ("cash", 1, "position_worst", 0),
        ("cross", 5, "position_worst", 0.01),
        ("cross", 5, "underlying_netting", 0.01),
        ("isolated", 5, "position_worst", 0.01),
    ],
)
def test_config_accepts_compatible_required_risk_policies(
    margin_policy: str,
    leverage: int | float,
    mark_policy: str,
    rate: int | float,
) -> None:
    from ohlryn.config import LiquidationPolicySpec, MarkPolicySpec, load_backtest_spec

    resolved = load_backtest_spec(
        json.dumps(
            _complete_payload(
                margin_policy=margin_policy,
                account_leverage=leverage,
                mark_policy=mark_policy,
                maintenance_margin_rate=rate,
            )
        )
    )

    assert isinstance(resolved.mark_policy, MarkPolicySpec)
    assert isinstance(resolved.liquidation_policy, LiquidationPolicySpec)
    assert resolved.mark_policy.policy.value == mark_policy
    assert resolved.liquidation_policy.maintenance_margin_rate == rate


@pytest.mark.parametrize(
    ("margin_policy", "leverage", "mark_policy", "rate", "message"),
    [
        ("cash", 1, "underlying_netting", 0, "cash.*position_worst"),
        ("cash", 1, "position_worst", 0.01, "cash.*zero"),
        ("cross", 5, "position_worst", 0, "cross.*greater than zero"),
        ("cross", 5, "position_worst", 1, "less than one"),
        ("isolated", 5, "underlying_netting", 0.01, "isolated.*position_worst"),
        ("isolated", 5, "position_worst", 0, "isolated.*greater than zero"),
    ],
)
def test_config_rejects_margin_incompatible_risk_policies(
    margin_policy: str,
    leverage: int | float,
    mark_policy: str,
    rate: int | float,
    message: str,
) -> None:
    from ohlryn.config import SpecValidationError, load_backtest_spec

    with pytest.raises(SpecValidationError, match=message):
        load_backtest_spec(
            json.dumps(
                _complete_payload(
                    margin_policy=margin_policy,
                    account_leverage=leverage,
                    mark_policy=mark_policy,
                    maintenance_margin_rate=rate,
                )
            )
        )


def test_risk_policies_are_required_and_part_of_the_fingerprint() -> None:
    from ohlryn.config import SpecValidationError, load_backtest_spec

    payload = _complete_payload()
    for required in ("mark_policy", "liquidation_policy"):
        missing = dict(payload)
        del missing[required]
        with pytest.raises(SpecValidationError, match=required):
            load_backtest_spec(json.dumps(missing))

    cross_worst = load_backtest_spec(
        json.dumps(
            _complete_payload(
                margin_policy="cross",
                account_leverage=5,
                mark_policy="position_worst",
                maintenance_margin_rate=0.01,
            )
        )
    )
    cross_netted = load_backtest_spec(
        json.dumps(
            _complete_payload(
                margin_policy="cross",
                account_leverage=5,
                mark_policy="underlying_netting",
                maintenance_margin_rate=0.01,
            )
        )
    )
    cross_higher_rate = load_backtest_spec(
        json.dumps(
            _complete_payload(
                margin_policy="cross",
                account_leverage=5,
                mark_policy="position_worst",
                maintenance_margin_rate=0.02,
            )
        )
    )
    assert cross_worst.fingerprint() != cross_netted.fingerprint()
    assert cross_worst.fingerprint() != cross_higher_rate.fingerprint()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("mark_policy", None),
        ("mark_policy", {}),
        ("mark_policy", {"policy": "simple"}),
        ("mark_policy", {"policy": "position_worst", "version": 1}),
        ("liquidation_policy", None),
        ("liquidation_policy", {}),
        ("liquidation_policy", {"maintenance_margin_rate": True}),
        ("liquidation_policy", {"maintenance_margin_rate": 0, "model": "simple"}),
    ],
)
def test_config_rejects_malformed_or_extended_risk_policy_objects(
    field: str,
    value: object,
) -> None:
    from ohlryn.config import SpecValidationError, load_backtest_spec

    payload = _complete_payload()
    payload[field] = value

    with pytest.raises(SpecValidationError, match=field):
        load_backtest_spec(json.dumps(payload))


@pytest.mark.parametrize("rate", [True, -0.01, 1, float("inf"), "0.01"])
def test_liquidation_policy_requires_finite_fraction_range(rate: object) -> None:
    from ohlryn.backtest import LiquidationPolicySpec, SpecValidationError

    with pytest.raises(SpecValidationError, match="maintenance_margin_rate"):
        LiquidationPolicySpec(rate)


def test_mark_policy_normalizes_adversarial_values_without_swallowing_base_exception() -> None:
    from ohlryn.backtest import MarkPolicySpec, SpecValidationError

    with pytest.raises(SpecValidationError, match="mark_policy"):
        MarkPolicySpec(_RaisingEquality())
    with pytest.raises(KeyboardInterrupt):
        MarkPolicySpec(_RaisingBaseExceptionEquality())


class TestIsolatedLiquidationPriceApi:
    def test_long_and_short_formulas(self) -> None:
        from ohlryn.backtest import resolve_isolated_liquidation_price
        from ohlryn.models.trade import PositionSide

        long_price = resolve_isolated_liquidation_price(
            side=PositionSide.LONG, entry_price=100, leverage=4, maintenance_margin_rate=0.005
        )
        short_price = resolve_isolated_liquidation_price(
            side=PositionSide.SHORT, entry_price=100, leverage=4, maintenance_margin_rate=0.005
        )
        assert long_price == pytest.approx(100 * (1 - 0.25 + 0.005))
        assert short_price == pytest.approx(100 * (1 + 0.25 - 0.005))

    def test_invalid_inputs_fail_fast(self) -> None:
        from ohlryn.backtest import resolve_isolated_liquidation_price
        from ohlryn.backtest.spec import SpecValidationError
        from ohlryn.models.trade import PositionSide

        with pytest.raises(SpecValidationError, match="entry_price"):
            resolve_isolated_liquidation_price(
                side=PositionSide.LONG, entry_price=0, leverage=2, maintenance_margin_rate=0
            )
        with pytest.raises(SpecValidationError, match="leverage"):
            resolve_isolated_liquidation_price(
                side=PositionSide.LONG, entry_price=10, leverage=0.5, maintenance_margin_rate=0
            )

    def test_an_overflowing_price_is_refused_rather_than_returned(self) -> None:
        from ohlryn.backtest import resolve_isolated_liquidation_price
        from ohlryn.backtest.spec import SpecValidationError
        from ohlryn.models.trade import PositionSide

        with pytest.raises(SpecValidationError, match="isolated liquidation price.*finite"):
            resolve_isolated_liquidation_price(
                side=PositionSide.LONG,
                entry_price=10**511,
                leverage=2,
                maintenance_margin_rate=0.01,
            )

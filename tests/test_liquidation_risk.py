"""Public mark and liquidation risk contracts."""

import json
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime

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
                "leverage": account_leverage,
                "borrow_enabled": margin_policy != "cash",
                "naked_short_enabled": margin_policy != "cash",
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
        "mark_policy": {"policy": mark_policy},
        "liquidation_policy": {"maintenance_margin_rate": maintenance_margin_rate},
        "strategies": [{"id": "demo", "instrument_ids": ["BTC-USDT"]}],
    }


def _account(policy: str, *, leverage: int | float = 10):
    from ohlryn.backtest import AccountSpec, MarginSpec

    return AccountSpec(
        settlement_currency="USDT",
        initial_cash=1_000,
        margin=MarginSpec(
            policy=policy,
            leverage=1 if policy == "cash" else leverage,
            borrow_enabled=policy != "cash",
            naked_short_enabled=policy != "cash",
        ),
    )


def _instrument(
    instrument_id: str,
    *,
    currency: str = "BTC",
    settlement_currency: str = "USDT",
    multiplier: int | float = 1,
):
    from ohlryn.backtest import InstrumentSpec

    return InstrumentSpec(
        id=instrument_id,
        currency=currency,
        settlement_currency=settlement_currency,
        instrument_type="perpetual",
        multiplier=multiplier,
        tick_size=0.1,
        quantity_step=0.001,
    )


def _candle(
    *,
    low: int | float,
    high: int | float,
    close: int | float,
    open_time: datetime = datetime(2026, 1, 1, tzinfo=UTC),
):
    from ohlryn.backtest import Candle

    return Candle(
        open_time=open_time,
        open=close,
        high=high,
        low=low,
        close=close,
        volume=1,
    )


def _position(
    position_id: str,
    instrument_id: str,
    side: str,
    *,
    entry_price: int | float = 100,
    quantity: int | float = 1,
    leverage: int | float = 5,
):
    from ohlryn.backtest import RiskPosition
    from ohlryn.models.trade import PositionSide

    return RiskPosition(
        position_id=position_id,
        instrument_id=instrument_id,
        side=PositionSide[side.upper()],
        quantity=quantity,
        leverage=leverage,
        entry_price=entry_price,
    )


def _instrument_candle(
    instrument_id: str,
    *,
    low: int | float,
    high: int | float,
    close: int | float,
    open_time: datetime = datetime(2026, 1, 1, tzinfo=UTC),
):
    from ohlryn.backtest import InstrumentCandle

    return InstrumentCandle(
        instrument_id=instrument_id,
        candle=_candle(low=low, high=high, close=close, open_time=open_time),
    )


def _liquidation_event(
    position_id: str = "position",
    *,
    instrument_id: str = "BTC",
    timestamp: datetime = datetime(2026, 1, 1, tzinfo=UTC),
    mark_price: int | float = 80,
    liquidation_price: int | float = 80,
    maintenance_margin: int | float = 0.8,
    margin_policy: str = "cross",
):
    from ohlryn.backtest import LiquidationEvent, MarginPolicy
    from ohlryn.models.trade import PositionSide

    return LiquidationEvent(
        timestamp=timestamp,
        position_id=position_id,
        instrument_id=instrument_id,
        side=PositionSide.LONG,
        margin_policy=MarginPolicy(margin_policy),
        mark_price=mark_price,
        liquidation_price=liquidation_price,
        quantity=1,
        multiplier=1,
        unrealized_pnl=-20,
        maintenance_margin=maintenance_margin,
    )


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


def test_cash_resolves_position_worst_marks_without_liquidation() -> None:
    from ohlryn.backtest import (
        LiquidationPolicySpec,
        MarkPolicySpec,
        evaluate_liquidation,
    )

    decision = evaluate_liquidation(
        account=_account("cash"),
        instruments=(_instrument("BTC"), _instrument("ETH", currency="ETH")),
        positions=(
            _position("long", "BTC", "long", leverage=1),
            _position("short", "ETH", "short", leverage=1),
        ),
        candles=(
            _instrument_candle("BTC", low=80, high=120, close=100),
            _instrument_candle("ETH", low=70, high=130, close=100),
        ),
        mark_policy=MarkPolicySpec("position_worst"),
        liquidation_policy=LiquidationPolicySpec(0),
        current_cash=1_000,
    )

    assert {mark.position_id: mark.price for mark in decision.marks} == {
        "long": 80,
        "short": 130,
    }
    assert decision.events == ()
    assert decision.liquidated_position_ids == ()
    assert decision.remaining_position_ids == ("long", "short")
    assert decision.cross_equity is None
    assert decision.cross_maintenance_margin is None
    assert decision.cross_equity_override is None
    assert decision.run_stopped is False


def test_cross_shared_profit_offsets_another_position_loss_without_breach() -> None:
    from ohlryn.backtest import (
        LiquidationPolicySpec,
        MarkPolicySpec,
        evaluate_liquidation,
    )

    decision = evaluate_liquidation(
        account=_account("cross"),
        instruments=(_instrument("LOSER"), _instrument("WINNER", currency="ETH")),
        positions=(
            _position("loser", "LOSER", "long", entry_price=100),
            _position("winner", "WINNER", "long", entry_price=100),
        ),
        candles=(
            _instrument_candle("LOSER", low=50, high=60, close=55),
            _instrument_candle("WINNER", low=170, high=180, close=175),
        ),
        mark_policy=MarkPolicySpec("position_worst"),
        liquidation_policy=LiquidationPolicySpec(0.01),
        current_cash=0,
    )

    assert decision.cross_equity == 20
    assert decision.cross_maintenance_margin == pytest.approx(2.2)
    assert decision.liquidated_position_ids == ()
    assert decision.remaining_position_ids == ("loser", "winner")
    assert decision.cross_equity_override is None
    assert decision.run_stopped is False


def test_cross_breach_closes_all_at_worst_marks_and_stops_with_zero_override() -> None:
    from ohlryn.backtest import (
        LiquidationPolicySpec,
        MarkPolicySpec,
        evaluate_liquidation,
    )

    decision = evaluate_liquidation(
        account=_account("cross"),
        instruments=(_instrument("BTC"), _instrument("ETH", currency="ETH")),
        positions=(
            _position("a-long", "BTC", "long", entry_price=100),
            _position("b-short", "ETH", "short", entry_price=100),
        ),
        candles=(
            _instrument_candle("BTC", low=50, high=60, close=55),
            _instrument_candle("ETH", low=90, high=120, close=100),
        ),
        mark_policy=MarkPolicySpec("position_worst"),
        liquidation_policy=LiquidationPolicySpec(0.01),
        current_cash=10,
    )

    assert decision.cross_equity == -60
    assert decision.cross_maintenance_margin == pytest.approx(1.7)
    assert decision.liquidated_position_ids == ("a-long", "b-short")
    assert decision.remaining_position_ids == ()
    assert decision.cross_equity_override == 0
    assert decision.run_stopped is True
    assert [(event.position_id, event.liquidation_price) for event in decision.events] == [
        ("a-long", 50),
        ("b-short", 120),
    ]
    assert all(event.margin_policy.value == "cross" for event in decision.events)
    first_event = decision.events[0]
    assert first_event.timestamp == datetime(2026, 1, 1, tzinfo=UTC)
    assert first_event.instrument_id == "BTC"
    assert first_event.side.name == "LONG"
    assert first_event.mark_price == first_event.liquidation_price == 50
    assert first_event.quantity == first_event.multiplier == 1
    assert first_event.unrealized_pnl == -50
    assert first_event.maintenance_margin == pytest.approx(0.5)
    with pytest.raises(FrozenInstanceError):
        first_event.liquidation_price = 51  # type: ignore[misc]


@pytest.mark.parametrize(
    ("liquidated_side", "long_low", "short_high", "expected_id", "expected_price"),
    [
        ("long", 90, 229, "long", 90),
        ("short", 91, 240, "short", 240),
    ],
)
def test_isolated_equality_breach_closes_only_one_position_at_calculated_price(
    liquidated_side: str,
    long_low: int,
    short_high: int,
    expected_id: str,
    expected_price: int,
) -> None:
    from ohlryn.backtest import (
        LiquidationPolicySpec,
        MarkPolicySpec,
        evaluate_liquidation,
    )

    decision = evaluate_liquidation(
        account=_account("isolated", leverage=5),
        instruments=(_instrument("LONG"), _instrument("SHORT", currency="ETH")),
        positions=(
            _position("long", "LONG", "long", entry_price=100, leverage=5),
            _position("short", "SHORT", "short", entry_price=200, leverage=4),
        ),
        candles=(
            _instrument_candle("LONG", low=long_low, high=110, close=100),
            _instrument_candle("SHORT", low=190, high=short_high, close=200),
        ),
        mark_policy=MarkPolicySpec("position_worst"),
        liquidation_policy=LiquidationPolicySpec(0.1 if liquidated_side == "long" else 0.05),
        current_cash=1_000,
    )

    assert decision.liquidated_position_ids == (expected_id,)
    assert decision.remaining_position_ids == (("short",) if expected_id == "long" else ("long",))
    assert decision.events[0].liquidation_price == expected_price
    assert decision.events[0].margin_policy.value == "isolated"
    assert decision.cross_equity_override is None
    assert decision.run_stopped is False


def test_underlying_netting_resolves_flat_long_short_and_isolated_currency_groups() -> None:
    from ohlryn.backtest import (
        LiquidationPolicySpec,
        MarkPolicySpec,
        evaluate_liquidation,
    )

    instruments = (
        _instrument("BTC-A", currency="BTC"),
        _instrument("BTC-B", currency="BTC"),
        _instrument("ETH-A", currency="ETH"),
        _instrument("ETH-B", currency="ETH"),
    )
    candles = (
        _instrument_candle("BTC-A", low=80, high=120, close=100),
        _instrument_candle("BTC-B", low=70, high=130, close=100),
        _instrument_candle("ETH-A", low=180, high=220, close=200),
        _instrument_candle("ETH-B", low=170, high=230, close=200),
    )

    def resolved_marks(btc_long_quantity: int, eth_short_quantity: int) -> dict[str, int]:
        decision = evaluate_liquidation(
            account=_account("cross"),
            instruments=instruments,
            positions=(
                _position("btc-long", "BTC-A", "long", quantity=btc_long_quantity),
                _position("btc-short", "BTC-B", "short", quantity=1),
                _position("eth-long", "ETH-A", "long", quantity=1),
                _position("eth-short", "ETH-B", "short", quantity=eth_short_quantity),
            ),
            candles=candles,
            mark_policy=MarkPolicySpec("underlying_netting"),
            liquidation_policy=LiquidationPolicySpec(0.01),
            current_cash=100_000,
        )
        return {mark.position_id: mark.price for mark in decision.marks}

    assert resolved_marks(1, 1) == {
        "btc-long": 100,
        "btc-short": 100,
        "eth-long": 200,
        "eth-short": 200,
    }
    assert resolved_marks(2, 2) == {
        "btc-long": 80,
        "btc-short": 70,
        "eth-long": 220,
        "eth-short": 230,
    }
    assert resolved_marks(1, 2) == {
        "btc-long": 100,
        "btc-short": 100,
        "eth-long": 220,
        "eth-short": 230,
    }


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


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("position_id", ""),
        ("instrument_id", ""),
        ("side", "long"),
        ("side", 1),
        ("quantity", True),
        ("quantity", 0),
        ("leverage", -1),
        ("entry_price", float("nan")),
    ],
)
def test_risk_position_validates_canonical_identity_side_and_numbers(
    field: str,
    value: object,
) -> None:
    from ohlryn.backtest import RiskPosition, SpecValidationError
    from ohlryn.models.trade import PositionSide

    arguments: dict[str, object] = {
        "position_id": "position",
        "instrument_id": "BTC",
        "side": PositionSide.LONG,
        "quantity": 1,
        "leverage": 2,
        "entry_price": 100,
    }
    arguments[field] = value

    with pytest.raises(SpecValidationError, match=field.replace("side", "side")):
        RiskPosition(**arguments)  # type: ignore[arg-type]


def test_risk_kernel_rejects_duplicate_missing_and_excess_registry_inputs() -> None:
    from ohlryn.backtest import (
        InstrumentCandle,
        LiquidationPolicySpec,
        MarkPolicySpec,
        SpecValidationError,
        evaluate_liquidation,
    )

    base = {
        "account": _account("cross"),
        "instruments": (_instrument("BTC"),),
        "positions": (_position("position", "BTC", "long"),),
        "candles": (_instrument_candle("BTC", low=90, high=110, close=100),),
        "mark_policy": MarkPolicySpec("position_worst"),
        "liquidation_policy": LiquidationPolicySpec(0.01),
        "current_cash": 1_000,
    }

    duplicate_position = dict(base)
    duplicate_position["positions"] = (base["positions"][0], base["positions"][0])
    with pytest.raises(SpecValidationError, match="duplicate.*position_id"):
        evaluate_liquidation(**duplicate_position)  # type: ignore[arg-type]

    duplicate_instrument = dict(base)
    duplicate_instrument["instruments"] = (
        base["instruments"][0],
        _instrument("BTC", currency="OTHER"),
    )
    with pytest.raises(SpecValidationError, match="duplicate.*instrument"):
        evaluate_liquidation(**duplicate_instrument)  # type: ignore[arg-type]

    missing_instrument = dict(base)
    missing_instrument["instruments"] = ()
    with pytest.raises(SpecValidationError, match="missing instrument"):
        evaluate_liquidation(**missing_instrument)  # type: ignore[arg-type]

    missing_candle = dict(base)
    missing_candle["candles"] = ()
    with pytest.raises(SpecValidationError, match="missing active instrument"):
        evaluate_liquidation(**missing_candle)  # type: ignore[arg-type]

    duplicate_candle = dict(base)
    duplicate_candle["candles"] = (base["candles"][0], base["candles"][0])
    with pytest.raises(SpecValidationError, match="duplicate.*candle"):
        evaluate_liquidation(**duplicate_candle)  # type: ignore[arg-type]

    extra_candle = dict(base)
    extra_candle["candles"] = (
        base["candles"][0],
        InstrumentCandle("ETH", _candle(low=90, high=110, close=100)),
    )
    with pytest.raises(SpecValidationError, match="inactive instrument"):
        evaluate_liquidation(**extra_candle)  # type: ignore[arg-type]


def test_risk_kernel_rejects_position_leverage_above_account_limit() -> None:
    from ohlryn.backtest import (
        LiquidationPolicySpec,
        MarkPolicySpec,
        SpecValidationError,
        evaluate_liquidation,
    )

    with pytest.raises(SpecValidationError, match="leverage.*account limit"):
        evaluate_liquidation(
            account=_account("cross", leverage=3),
            instruments=(_instrument("BTC"),),
            positions=(_position("position", "BTC", "long", leverage=4),),
            candles=(_instrument_candle("BTC", low=90, high=110, close=100),),
            mark_policy=MarkPolicySpec("position_worst"),
            liquidation_policy=LiquidationPolicySpec(0.01),
            current_cash=1_000,
        )


@pytest.mark.parametrize("entry_price", [0, -100])
def test_isolated_rejects_nonpositive_entry_price(entry_price: int) -> None:
    from ohlryn.backtest import (
        LiquidationPolicySpec,
        MarkPolicySpec,
        SpecValidationError,
        evaluate_liquidation,
    )

    with pytest.raises(SpecValidationError, match="isolated.*positive.*entry_price"):
        evaluate_liquidation(
            account=_account("isolated"),
            instruments=(_instrument("BTC"),),
            positions=(_position("position", "BTC", "long", entry_price=entry_price),),
            candles=(_instrument_candle("BTC", low=-200, high=110, close=100),),
            mark_policy=MarkPolicySpec("position_worst"),
            liquidation_policy=LiquidationPolicySpec(0.01),
            current_cash=1_000,
        )


def test_cross_breaches_at_exact_equity_maintenance_boundary() -> None:
    from ohlryn.backtest import (
        LiquidationPolicySpec,
        MarkPolicySpec,
        evaluate_liquidation,
    )

    decision = evaluate_liquidation(
        account=_account("cross"),
        instruments=(_instrument("BTC"),),
        positions=(_position("position", "BTC", "long", entry_price=100),),
        candles=(_instrument_candle("BTC", low=90, high=100, close=95),),
        mark_policy=MarkPolicySpec("position_worst"),
        liquidation_policy=LiquidationPolicySpec(0.1),
        current_cash=19,
    )

    assert decision.cross_equity == decision.cross_maintenance_margin == 9
    assert decision.liquidated_position_ids == ("position",)
    assert decision.run_stopped is True


def test_empty_cross_with_zero_cash_continues_the_run() -> None:
    from ohlryn.backtest import (
        LiquidationPolicySpec,
        MarkPolicySpec,
        evaluate_liquidation,
    )

    decision = evaluate_liquidation(
        account=_account("cross"),
        instruments=(),
        positions=(),
        candles=(),
        mark_policy=MarkPolicySpec("position_worst"),
        liquidation_policy=LiquidationPolicySpec(0.01),
        current_cash=0,
    )

    assert decision.events == ()
    assert decision.run_stopped is False
    assert decision.cross_equity == 0
    assert decision.cross_maintenance_margin == 0


def test_public_risk_arithmetic_overflow_is_normalized() -> None:
    from ohlryn.backtest import (
        InstrumentCandle,
        LiquidationPolicySpec,
        MarkPolicySpec,
        SpecValidationError,
        evaluate_liquidation,
    )

    huge = 10**511
    with pytest.raises(SpecValidationError, match="unrealized PnL.*finite"):
        evaluate_liquidation(
            account=_account("cross"),
            instruments=(_instrument("BTC", multiplier=0.5),),
            positions=(_position("position", "BTC", "long", quantity=huge, leverage=1),),
            candles=(
                InstrumentCandle(
                    "BTC",
                    _candle(low=1, high=2, close=1.5),
                ),
            ),
            mark_policy=MarkPolicySpec("underlying_netting"),
            liquidation_policy=LiquidationPolicySpec(0.01),
            current_cash=0,
        )

    with pytest.raises(SpecValidationError, match="isolated liquidation price.*finite"):
        evaluate_liquidation(
            account=_account("isolated"),
            instruments=(_instrument("BTC"),),
            positions=(_position("position", "BTC", "long", entry_price=huge, leverage=2),),
            candles=(_instrument_candle("BTC", low=1, high=2, close=1),),
            mark_policy=MarkPolicySpec("position_worst"),
            liquidation_policy=LiquidationPolicySpec(0.01),
            current_cash=0,
        )


@pytest.mark.parametrize("field", ["instruments", "positions", "candles"])
def test_risk_kernel_rejects_non_array_containers(field: str) -> None:
    from ohlryn.backtest import (
        LiquidationPolicySpec,
        MarkPolicySpec,
        SpecValidationError,
        evaluate_liquidation,
    )

    arguments: dict[str, object] = {
        "account": _account("cross"),
        "instruments": (_instrument("BTC"),),
        "positions": (_position("position", "BTC", "long"),),
        "candles": (_instrument_candle("BTC", low=90, high=110, close=100),),
        "mark_policy": MarkPolicySpec("position_worst"),
        "liquidation_policy": LiquidationPolicySpec(0.01),
        "current_cash": 1_000,
    }
    arguments[field] = "not-an-array"

    with pytest.raises(SpecValidationError, match=f"{field}.*array"):
        evaluate_liquidation(**arguments)  # type: ignore[arg-type]


def test_risk_kernel_requires_exact_utc_candles_and_immutable_results() -> None:
    from ohlryn.backtest import (
        Candle,
        InstrumentCandle,
        LiquidationPolicySpec,
        MarkPolicySpec,
        SpecValidationError,
        evaluate_liquidation,
    )

    class CandleAlias(Candle):
        pass

    alias = CandleAlias(
        open_time=datetime(2026, 1, 1, tzinfo=UTC),
        open=100,
        high=110,
        low=90,
        close=100,
        volume=1,
    )
    with pytest.raises(SpecValidationError, match="exact Candle"):
        InstrumentCandle("BTC", alias)
    with pytest.raises(SpecValidationError, match="UTC"):
        Candle(
            open_time=datetime(2026, 1, 1),
            open=100,
            high=110,
            low=90,
            close=100,
            volume=1,
        )

    decision = evaluate_liquidation(
        account=_account("cash"),
        instruments=(_instrument("BTC"),),
        positions=(_position("position", "BTC", "long", leverage=1),),
        candles=(_instrument_candle("BTC", low=90, high=110, close=100),),
        mark_policy=MarkPolicySpec("position_worst"),
        liquidation_policy=LiquidationPolicySpec(0),
        current_cash=1_000,
    )
    with pytest.raises(FrozenInstanceError):
        decision.run_stopped = True  # type: ignore[misc]


def test_liquidation_decision_detaches_public_sequences() -> None:
    from ohlryn.backtest import LiquidationDecision, PositionMark

    marks = [PositionMark("position", "BTC", 80)]
    events = [_liquidation_event()]
    liquidated_ids = ["position"]
    remaining_ids: list[str] = []

    decision = LiquidationDecision(
        marks=marks,  # type: ignore[arg-type]
        events=events,  # type: ignore[arg-type]
        liquidated_position_ids=liquidated_ids,  # type: ignore[arg-type]
        remaining_position_ids=remaining_ids,  # type: ignore[arg-type]
        cross_equity=-20,
        cross_maintenance_margin=0.8,
        cross_equity_override=0,
        run_stopped=True,
    )
    marks.clear()
    events.clear()
    liquidated_ids.clear()
    remaining_ids.append("later")

    assert tuple(mark.position_id for mark in decision.marks) == ("position",)
    assert tuple(event.position_id for event in decision.events) == ("position",)
    assert decision.liquidated_position_ids == ("position",)
    assert decision.remaining_position_ids == ()


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"marks": (object(),)}, "marks.*exact PositionMark"),
        ({"events": (object(),)}, "events.*exact LiquidationEvent"),
        ({"liquidated_position_ids": ("position", "position")}, "duplicate"),
        ({"remaining_position_ids": ("position",)}, "disjoint"),
        ({"marks": "two_marks"}, "cover"),
        ({"events": ()}, "events.*liquidated"),
        ({"run_stopped": 1}, "run_stopped.*boolean"),
        ({"cross_equity": float("nan")}, "cross_equity.*finite"),
        ({"cross_maintenance_margin": None}, "summary.*together"),
        ({"cross_equity_override": 1}, "override.*zero"),
        ({"cross_equity_override": None}, "stopped.*override"),
        (
            {"marks": "two_marks", "remaining_position_ids": ("other",)},
            "stopped.*remaining",
        ),
    ],
)
def test_liquidation_decision_rejects_incoherent_public_construction(
    changes: dict[str, object], message: str
) -> None:
    from ohlryn.backtest import LiquidationDecision, PositionMark, SpecValidationError

    arguments: dict[str, object] = {
        "marks": (PositionMark("position", "BTC", 80),),
        "events": (_liquidation_event(),),
        "liquidated_position_ids": ("position",),
        "remaining_position_ids": (),
        "cross_equity": -20,
        "cross_maintenance_margin": 0.8,
        "cross_equity_override": 0,
        "run_stopped": True,
    }
    changes = dict(changes)
    if changes.get("marks") == "two_marks":
        changes["marks"] = (
            PositionMark("position", "BTC", 80),
            PositionMark("other", "ETH", 70),
        )
    arguments.update(changes)

    with pytest.raises(SpecValidationError, match=message):
        LiquidationDecision(**arguments)  # type: ignore[arg-type]


@pytest.mark.parametrize("side", [1, True])
def test_liquidation_event_requires_exact_position_side(side: object) -> None:
    from dataclasses import replace

    from ohlryn.backtest import SpecValidationError

    with pytest.raises(SpecValidationError, match="side.*PositionSide"):
        replace(_liquidation_event(), side=side)


def test_risk_kernel_requires_one_common_active_candle_timestamp() -> None:
    from ohlryn.backtest import (
        LiquidationPolicySpec,
        MarkPolicySpec,
        SpecValidationError,
        evaluate_liquidation,
    )

    with pytest.raises(SpecValidationError, match="open_time.*same"):
        evaluate_liquidation(
            account=_account("cross"),
            instruments=(_instrument("BTC"), _instrument("ETH", currency="ETH")),
            positions=(
                _position("btc", "BTC", "long"),
                _position("eth", "ETH", "long"),
            ),
            candles=(
                _instrument_candle("BTC", low=80, high=100, close=90),
                _instrument_candle(
                    "ETH",
                    low=80,
                    high=100,
                    close=90,
                    open_time=datetime(2026, 1, 2, tzinfo=UTC),
                ),
            ),
            mark_policy=MarkPolicySpec("position_worst"),
            liquidation_policy=LiquidationPolicySpec(0.01),
            current_cash=1_000,
        )


def test_risk_kernel_rejects_only_active_unconverted_settlement_currency() -> None:
    from ohlryn.backtest import (
        LiquidationPolicySpec,
        MarkPolicySpec,
        SpecValidationError,
        evaluate_liquidation,
    )

    arguments = {
        "account": _account("cash"),
        "instruments": (
            _instrument("BTC"),
            _instrument("UNUSED", settlement_currency="JPY"),
        ),
        "positions": (_position("position", "BTC", "long", leverage=1),),
        "candles": (_instrument_candle("BTC", low=90, high=110, close=100),),
        "mark_policy": MarkPolicySpec("position_worst"),
        "liquidation_policy": LiquidationPolicySpec(0),
        "current_cash": 1_000,
    }
    decision = evaluate_liquidation(**arguments)
    assert decision.remaining_position_ids == ("position",)

    arguments["positions"] = (_position("position", "UNUSED", "long", leverage=1),)
    arguments["candles"] = (_instrument_candle("UNUSED", low=90, high=110, close=100),)
    with pytest.raises(SpecValidationError, match="settlement_currency.*account"):
        evaluate_liquidation(**arguments)


@pytest.mark.parametrize(
    ("current_cash", "stopped", "override"),
    [(-1, True, 0), (0, False, None), (1, False, None)],
)
def test_empty_cross_stops_only_when_cash_is_negative(
    current_cash: int, stopped: bool, override: int | None
) -> None:
    from ohlryn.backtest import LiquidationPolicySpec, MarkPolicySpec, evaluate_liquidation

    decision = evaluate_liquidation(
        account=_account("cross"),
        instruments=(),
        positions=(),
        candles=(),
        mark_policy=MarkPolicySpec("position_worst"),
        liquidation_policy=LiquidationPolicySpec(0.01),
        current_cash=current_cash,
    )

    assert decision.events == ()
    assert decision.run_stopped is stopped
    assert decision.cross_equity_override == override


def test_isolated_maintenance_uses_entry_notional_while_cross_uses_mark_notional() -> None:
    from ohlryn.backtest import LiquidationPolicySpec, MarkPolicySpec, evaluate_liquidation

    isolated = evaluate_liquidation(
        account=_account("isolated", leverage=5),
        instruments=(_instrument("BTC", multiplier=3),),
        positions=(
            _position(
                "position",
                "BTC",
                "long",
                entry_price=100,
                quantity=2,
                leverage=5,
            ),
        ),
        candles=(_instrument_candle("BTC", low=90, high=100, close=95),),
        mark_policy=MarkPolicySpec("position_worst"),
        liquidation_policy=LiquidationPolicySpec(0.1),
        current_cash=1_000,
    )
    assert isolated.events[0].liquidation_price == 90
    assert isolated.events[0].maintenance_margin == 60

    cross = evaluate_liquidation(
        account=_account("cross"),
        instruments=(_instrument("BTC", multiplier=3),),
        positions=(
            _position(
                "position",
                "BTC",
                "long",
                entry_price=100,
                quantity=2,
                leverage=5,
            ),
        ),
        candles=(_instrument_candle("BTC", low=90, high=100, close=95),),
        mark_policy=MarkPolicySpec("position_worst"),
        liquidation_policy=LiquidationPolicySpec(0.1),
        current_cash=0,
    )
    assert cross.events[0].maintenance_margin == 54


def test_underlying_netting_uses_exact_sign_and_base_exposure_fallback() -> None:
    from ohlryn.backtest import LiquidationPolicySpec, MarkPolicySpec, evaluate_liquidation

    single_zero = evaluate_liquidation(
        account=_account("cross"),
        instruments=(_instrument("ZERO"),),
        positions=(_position("long", "ZERO", "long"),),
        candles=(_instrument_candle("ZERO", low=-1, high=1, close=0),),
        mark_policy=MarkPolicySpec("underlying_netting"),
        liquidation_policy=LiquidationPolicySpec(0.01),
        current_cash=1_000,
    )
    assert single_zero.marks[0].price == -1

    decimal_flat = evaluate_liquidation(
        account=_account("cross"),
        instruments=(
            _instrument("A"),
            _instrument("B"),
            _instrument("C"),
        ),
        positions=(
            _position("a", "A", "long", quantity=0.1),
            _position("b", "B", "long", quantity=0.2),
            _position("c", "C", "short", quantity=0.3),
        ),
        candles=(
            _instrument_candle("A", low=0, high=2, close=1),
            _instrument_candle("B", low=0, high=2, close=1),
            _instrument_candle("C", low=0, high=2, close=1),
        ),
        mark_policy=MarkPolicySpec("underlying_netting"),
        liquidation_policy=LiquidationPolicySpec(0.01),
        current_cash=1_000,
    )
    assert tuple(mark.price for mark in decimal_flat.marks) == (1, 1, 1)


@pytest.mark.parametrize("close", [7, 0])
def test_underlying_netting_normalizes_raw_quantity_and_multiplier_operands(
    close: int,
) -> None:
    from ohlryn.backtest import LiquidationPolicySpec, MarkPolicySpec, evaluate_liquidation

    decision = evaluate_liquidation(
        account=_account("cross"),
        instruments=(
            _instrument("LONG", multiplier=3),
            _instrument("SHORT", multiplier=1),
        ),
        positions=(
            _position("long", "LONG", "long", quantity=0.1),
            _position("short", "SHORT", "short", quantity=0.3),
        ),
        candles=(
            _instrument_candle("LONG", low=close - 1, high=close + 1, close=close),
            _instrument_candle("SHORT", low=close - 2, high=close + 2, close=close),
        ),
        mark_policy=MarkPolicySpec("underlying_netting"),
        liquidation_policy=LiquidationPolicySpec(0.01),
        current_cash=1_000,
    )

    assert tuple(mark.price for mark in decision.marks) == (close, close)


def test_underlying_netting_exactly_aggregates_multiple_fractional_products() -> None:
    from ohlryn.backtest import LiquidationPolicySpec, MarkPolicySpec, evaluate_liquidation

    decision = evaluate_liquidation(
        account=_account("cross"),
        instruments=(
            _instrument("A", multiplier=0.2),
            _instrument("B", multiplier=0.2),
            _instrument("C", multiplier=0.2),
        ),
        positions=(
            _position("a", "A", "long", quantity=0.1),
            _position("b", "B", "long", quantity=0.2),
            _position("c", "C", "short", quantity=0.3),
        ),
        candles=(
            _instrument_candle("A", low=4, high=6, close=5),
            _instrument_candle("B", low=3, high=7, close=5),
            _instrument_candle("C", low=2, high=8, close=5),
        ),
        mark_policy=MarkPolicySpec("underlying_netting"),
        liquidation_policy=LiquidationPolicySpec(0.01),
        current_cash=1_000,
    )

    assert tuple(mark.price for mark in decision.marks) == (5, 5, 5)


def test_underlying_netting_does_not_underflow_tiny_base_exposure_to_flat() -> None:
    from ohlryn.backtest import LiquidationPolicySpec, MarkPolicySpec, evaluate_liquidation

    decision = evaluate_liquidation(
        account=_account("cross"),
        instruments=(_instrument("TINY", multiplier=1e-300),),
        positions=(_position("tiny", "TINY", "long", quantity=1e-300),),
        candles=(_instrument_candle("TINY", low=4, high=6, close=5),),
        mark_policy=MarkPolicySpec("underlying_netting"),
        liquidation_policy=LiquidationPolicySpec(0.01),
        current_cash=1_000,
    )

    assert decision.marks[0].price == 4


def test_underlying_netting_zero_close_fallback_is_adverse_for_both_sides() -> None:
    from ohlryn.backtest import LiquidationPolicySpec, MarkPolicySpec, evaluate_liquidation

    decision = evaluate_liquidation(
        account=_account("cross"),
        instruments=(
            _instrument("LONG", currency="BTC"),
            _instrument("SHORT", currency="ETH"),
        ),
        positions=(
            _position("long", "LONG", "long"),
            _position("short", "SHORT", "short"),
        ),
        candles=(
            _instrument_candle("LONG", low=-1, high=1, close=0),
            _instrument_candle("SHORT", low=-2, high=2, close=0),
        ),
        mark_policy=MarkPolicySpec("underlying_netting"),
        liquidation_policy=LiquidationPolicySpec(0.01),
        current_cash=1_000,
    )

    assert {mark.position_id: mark.price for mark in decision.marks} == {
        "long": -1,
        "short": 2,
    }


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("negative_maintenance", "maintenance_margin.*non-negative"),
        ("isolated_event_in_cross", "cross.*event.*CROSS"),
        ("cross_event_without_summary", "without cross summary.*ISOLATED"),
        ("instrument_mismatch", "instrument_id.*mark"),
        ("mark_price_mismatch", "mark_price.*mark price"),
        ("stopped_healthy_cross", "stopped cross.*equity.*maintenance"),
        ("continuing_breached_cross", "continuing cross.*equity.*maintenance"),
        ("continuing_cross_liquidation", "continuing cross.*liquidation"),
        ("empty_cross_maintenance", "empty cross.*maintenance.*zero"),
        ("cross_liquidation_price", "cross.*liquidation_price.*mark_price"),
        ("cross_maintenance_sum", "cross_maintenance_margin.*event maintenance"),
    ],
)
def test_liquidation_decision_rejects_relational_and_economic_contradictions(
    case: str, message: str
) -> None:
    from ohlryn.backtest import LiquidationDecision, PositionMark, SpecValidationError

    arguments: dict[str, object] = {
        "marks": (PositionMark("position", "BTC", 80),),
        "events": (_liquidation_event(),),
        "liquidated_position_ids": ("position",),
        "remaining_position_ids": (),
        "cross_equity": -20,
        "cross_maintenance_margin": 0.8,
        "cross_equity_override": 0,
        "run_stopped": True,
    }
    if case == "negative_maintenance":
        arguments["cross_maintenance_margin"] = -0.1
    elif case == "isolated_event_in_cross":
        arguments["events"] = (_liquidation_event(margin_policy="isolated"),)
    elif case == "cross_event_without_summary":
        arguments.update(
            cross_equity=None,
            cross_maintenance_margin=None,
            cross_equity_override=None,
            run_stopped=False,
        )
    elif case == "instrument_mismatch":
        arguments["events"] = (_liquidation_event(instrument_id="ETH"),)
    elif case == "mark_price_mismatch":
        arguments["events"] = (_liquidation_event(mark_price=81),)
    elif case == "stopped_healthy_cross":
        arguments["cross_equity"] = 100
    elif case == "continuing_breached_cross":
        arguments.update(
            events=(),
            liquidated_position_ids=(),
            remaining_position_ids=("position",),
            cross_equity=0.8,
            cross_equity_override=None,
            run_stopped=False,
        )
    elif case == "continuing_cross_liquidation":
        arguments.update(
            cross_equity=100,
            cross_equity_override=None,
            run_stopped=False,
        )
    elif case == "empty_cross_maintenance":
        arguments.update(
            marks=(),
            events=(),
            liquidated_position_ids=(),
            remaining_position_ids=(),
            cross_equity=-1,
            cross_maintenance_margin=1,
        )
    elif case == "cross_liquidation_price":
        arguments["events"] = (_liquidation_event(liquidation_price=79),)
    elif case == "cross_maintenance_sum":
        arguments["cross_maintenance_margin"] = 0.9
    else:  # pragma: no cover - parametrization is closed above
        raise AssertionError(case)

    with pytest.raises(SpecValidationError, match=message):
        LiquidationDecision(**arguments)  # type: ignore[arg-type]


def test_liquidation_decision_requires_one_event_timestamp() -> None:
    from ohlryn.backtest import LiquidationDecision, PositionMark, SpecValidationError

    with pytest.raises(SpecValidationError, match="timestamps.*same"):
        LiquidationDecision(
            marks=(
                PositionMark("a", "A", 80),
                PositionMark("b", "B", 70),
            ),
            events=(
                _liquidation_event("a", instrument_id="A", mark_price=80),
                _liquidation_event(
                    "b",
                    instrument_id="B",
                    mark_price=70,
                    timestamp=datetime(2026, 1, 2, tzinfo=UTC),
                ),
            ),
            liquidated_position_ids=("a", "b"),
            remaining_position_ids=(),
            cross_equity=-20,
            cross_maintenance_margin=1,
            cross_equity_override=0,
            run_stopped=True,
        )


def test_liquidation_decision_accepts_valid_cash_isolated_and_empty_cross_states() -> None:
    from ohlryn.backtest import LiquidationDecision, PositionMark

    cash = LiquidationDecision(
        marks=(PositionMark("cash", "BTC", 80),),
        events=(),
        liquidated_position_ids=(),
        remaining_position_ids=("cash",),
        cross_equity=None,
        cross_maintenance_margin=None,
        cross_equity_override=None,
        run_stopped=False,
    )
    isolated = LiquidationDecision(
        marks=(PositionMark("isolated", "BTC", 80),),
        events=(
            _liquidation_event(
                "isolated",
                mark_price=80,
                liquidation_price=90,
                margin_policy="isolated",
            ),
        ),
        liquidated_position_ids=("isolated",),
        remaining_position_ids=(),
        cross_equity=None,
        cross_maintenance_margin=None,
        cross_equity_override=None,
        run_stopped=False,
    )
    continuing_empty_cross = LiquidationDecision(
        marks=(),
        events=(),
        liquidated_position_ids=(),
        remaining_position_ids=(),
        cross_equity=0,
        cross_maintenance_margin=0,
        cross_equity_override=None,
        run_stopped=False,
    )
    stopped_empty_cross = LiquidationDecision(
        marks=(),
        events=(),
        liquidated_position_ids=(),
        remaining_position_ids=(),
        cross_equity=-1,
        cross_maintenance_margin=0,
        cross_equity_override=0,
        run_stopped=True,
    )

    assert cash.remaining_position_ids == ("cash",)
    assert isolated.liquidated_position_ids == ("isolated",)
    assert isolated.events[0].liquidation_price == 90
    assert continuing_empty_cross.run_stopped is False
    assert stopped_empty_cross.run_stopped is True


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

    def test_kernel_and_public_api_agree(self) -> None:
        from ohlryn.backtest import resolve_isolated_liquidation_price
        from ohlryn.backtest.risk import RiskPosition, _isolated_liquidation_price
        from ohlryn.models.trade import PositionSide

        position = RiskPosition("p", "TOY-USDT", PositionSide.LONG, 3, 5, 87.5)
        assert _isolated_liquidation_price(position, 0.004) == resolve_isolated_liquidation_price(
            side=PositionSide.LONG, entry_price=87.5, leverage=5, maintenance_margin_rate=0.004
        )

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


def test_maintenance_margin_is_public_and_owned_by_the_risk_module() -> None:
    """유지증거금 산식의 canonical owner가 risk 모듈이고 공개 표면으로 노출된다."""

    from ohlryn import backtest
    from ohlryn.backtest import risk

    assert backtest.calculate_maintenance_margin is risk.calculate_maintenance_margin
    assert "calculate_maintenance_margin" in backtest.__all__


def test_maintenance_margin_is_absolute_marked_notional_times_rate() -> None:
    """유지증거금 = abs(mark * quantity * multiplier) * rate."""

    from ohlryn.backtest import calculate_maintenance_margin

    assert calculate_maintenance_margin(
        mark_price=100, quantity=2, multiplier=3, rate=0.01
    ) == pytest.approx(6)
    assert calculate_maintenance_margin(mark_price=100, quantity=2, multiplier=1, rate=0) == 0


def test_maintenance_margin_uses_absolute_notional_for_a_negative_mark() -> None:
    """음수 mark(스프레드 등)에서도 노셔널은 절댓값이라 증거금이 음수가 되지 않는다."""

    from ohlryn.backtest import calculate_maintenance_margin

    assert calculate_maintenance_margin(
        mark_price=-100, quantity=2, multiplier=1, rate=0.01
    ) == pytest.approx(2)


def test_cross_decision_maintenance_equals_the_public_primitive_summed() -> None:
    """cross 결정의 유지증거금이 공개 primitive의 합과 정확히 같다.

    산식이 두 벌 존재하지 않음을 고정한다 — 커널 내부가 primitive를 쓴다.
    """

    from ohlryn.backtest import (
        LiquidationPolicySpec,
        MarkPolicySpec,
        calculate_maintenance_margin,
        evaluate_liquidation,
    )

    rate = 0.01
    decision = evaluate_liquidation(
        account=_account("cross"),
        instruments=(_instrument("LOSER"), _instrument("WINNER", currency="ETH", multiplier=2)),
        positions=(
            _position("loser", "LOSER", "long", entry_price=100),
            _position("winner", "WINNER", "long", entry_price=100, quantity=3),
        ),
        candles=(
            _instrument_candle("LOSER", low=50, high=60, close=55),
            _instrument_candle("WINNER", low=170, high=180, close=175),
        ),
        mark_policy=MarkPolicySpec("position_worst"),
        liquidation_policy=LiquidationPolicySpec(rate),
        current_cash=0,
    )

    marks = {mark.position_id: mark.price for mark in decision.marks}
    expected = calculate_maintenance_margin(
        mark_price=marks["loser"], quantity=1, multiplier=1, rate=rate
    ) + calculate_maintenance_margin(
        mark_price=marks["winner"], quantity=3, multiplier=2, rate=rate
    )
    assert decision.cross_maintenance_margin == pytest.approx(expected)


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"mark_price": float("nan")}, "mark_price"),
        ({"mark_price": float("inf")}, "mark_price"),
        ({"quantity": 0}, "quantity"),
        ({"quantity": -1}, "quantity"),
        ({"multiplier": 0}, "multiplier"),
        ({"rate": -0.01}, "rate"),
        ({"rate": 1}, "rate"),
    ],
)
def test_maintenance_margin_rejects_invalid_inputs(arguments: dict, message: str) -> None:
    """정책이 보장하는 입력 범위를 primitive도 스스로 fail-closed로 검사한다."""

    from ohlryn.backtest import SpecValidationError, calculate_maintenance_margin

    call = {"mark_price": 100, "quantity": 1, "multiplier": 1, "rate": 0.01} | arguments
    with pytest.raises(SpecValidationError, match=message):
        calculate_maintenance_margin(**call)

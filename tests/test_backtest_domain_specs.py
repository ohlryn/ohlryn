"""Typed account, instrument, cost, and calendar run-spec contracts."""

import json
from pathlib import Path

import pytest


def _complete_config(
    *,
    instrument_settlement: str = "USDT",
    fx_conversion: dict | None = None,
) -> str:
    account = {
        "settlement_currency": "USDT",
        "initial_cash": 10_000,
        "margin": {
            "policy": "cash",
            "max_leverage": 1,
            "short_enabled": False,
        },
    }
    if fx_conversion is not None:
        account["fx_conversion"] = fx_conversion
    return json.dumps(
        {
            "schema_version": 1,
            "account": account,
            "cost_model": {
                "commission": {"enabled": False, "model": "none", "rate": 0},
                "slippage": {"enabled": False, "model": "none", "rate": 0},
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
                            "settlement_currency": instrument_settlement,
                            "type": "perpetual",
                            "multiplier": 1,
                        }
                    ],
                    "calendar": "always_open",
                }
            ],
        }
    )


def test_account_requires_explicit_cash_currency_and_margin_policy():
    from ohlryn.config import AccountSpec, MarginPolicy, MarginSpec, SpecValidationError

    account = AccountSpec(
        settlement_currency="USDT",
        initial_cash=10_000,
        margin=MarginSpec(
            policy=MarginPolicy.CASH,
            max_leverage=1,
            short_enabled=False,
        ),
    )

    assert account.settlement_currency == "USDT"
    assert account.initial_cash == 10_000
    assert account.margin.policy is MarginPolicy.CASH

    with pytest.raises(SpecValidationError, match="settlement_currency"):
        AccountSpec(
            settlement_currency="",
            initial_cash=10_000,
            margin=account.margin,
        )


@pytest.mark.parametrize("policy", ["cross", "isolated"])
def test_margin_accounts_default_to_open_permissions(policy):
    from ohlryn.config import MarginSpec

    margin = MarginSpec(policy=policy)

    assert margin.max_leverage is None
    assert margin.short_enabled is True


def test_cash_policy_supplies_its_inherent_permissions():
    from ohlryn.config import MarginSpec

    margin = MarginSpec(policy="cash")

    assert margin.max_leverage == 1
    assert margin.short_enabled is False


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"max_leverage": 2}, "max_leverage"),
        ({"short_enabled": True}, "short_enabled"),
    ],
)
def test_cash_margin_rejects_leverage_and_naked_short(override, message):
    from ohlryn.config import MarginPolicy, MarginSpec, SpecValidationError

    values = {
        "policy": MarginPolicy.CASH,
        **override,
    }

    with pytest.raises(SpecValidationError, match=message):
        MarginSpec(**values)


def test_margin_policy_vocabulary_is_exact():
    from ohlryn.config import MarginPolicy

    assert {policy.value for policy in MarginPolicy} == {"cash", "cross", "isolated"}


def test_instrument_requires_explicit_identity_currency_and_multiplier():
    from ohlryn.config import InstrumentSpec, SpecValidationError

    instrument = InstrumentSpec(
        id="BTC-USDT",
        currency="BTC",
        settlement_currency="USDT",
        instrument_type="perpetual",
        multiplier=1,
    )

    assert instrument.id == "BTC-USDT"
    assert instrument.settlement_currency == "USDT"

    with pytest.raises(SpecValidationError, match="multiplier"):
        InstrumentSpec(
            id="BTC-USDT",
            currency="BTC",
            settlement_currency="USDT",
            instrument_type="perpetual",
            multiplier=0,
        )


def test_instrument_type_is_a_closed_recorded_vocabulary():
    """The type is recorded, never executed on, so it has to stay comparable.

    Nothing branches on this value -- funding follows the settlement suffix in
    the id and candle routing follows the run's `market_type` -- which is
    exactly why an open string is worse here than elsewhere: two documents
    could describe the same instrument as `perpetual` and `perp` and nothing
    in a run would ever disagree with either.
    """

    from ohlryn.config import InstrumentSpec, SpecValidationError

    instrument = InstrumentSpec(
        id="BTC-USDT",
        currency="BTC",
        settlement_currency="USDT",
        instrument_type="perpetual",
        multiplier=1,
    )
    assert instrument.instrument_type == "perpetual"

    with pytest.raises(SpecValidationError, match="instrument type"):
        InstrumentSpec(
            id="BTC-USDT",
            currency="BTC",
            settlement_currency="USDT",
            instrument_type="perp",
            multiplier=1,
        )


def test_cost_model_requires_explicit_components_and_decimal_fraction_rates():
    from ohlryn.config import CostComponentSpec, CostModelSpec, FundingCostSpec

    model = CostModelSpec(
        commission=CostComponentSpec(enabled=True, model="proportional", rate=-0.0001),
        slippage=CostComponentSpec(enabled=True, model="proportional", rate=0.0002),
        funding=FundingCostSpec(enabled=True),
    )

    assert model.commission.rate == -0.0001  # negative commission is a rebate
    assert model.funding.enabled is True


def test_funding_declaration_has_only_enabled_state():
    from ohlryn.config import CostComponentSpec, CostModelSpec, FundingCostSpec

    funding = FundingCostSpec(enabled=True)
    model = CostModelSpec(
        commission=CostComponentSpec(enabled=False, model="none", rate=0),
        slippage=CostComponentSpec(enabled=False, model="none", rate=0),
        funding=funding,
    )

    assert model.funding.enabled is True
    assert vars(model.funding) == {"enabled": True}


def test_json_funding_declaration_rejects_policy_fields():
    from ohlryn.config import SpecValidationError, load_backtest_spec, parse_jsonc

    payload = parse_jsonc(_complete_config())
    payload["cost_model"]["funding"] = {"enabled": True}

    assert load_backtest_spec(json.dumps(payload)).cost_model.funding.enabled is True

    for field, value in (("model", "fixed_rate"), ("rate", 0.001)):
        payload["cost_model"]["funding"][field] = value
        with pytest.raises(SpecValidationError, match=field):
            load_backtest_spec(json.dumps(payload))
        del payload["cost_model"]["funding"][field]


def test_explicit_zero_cost_uses_disabled_none_components():
    from ohlryn.config import CostComponentSpec, CostModelSpec, FundingCostSpec

    disabled = CostComponentSpec(enabled=False, model="none", rate=0)

    assert (
        CostModelSpec(
            commission=disabled,
            slippage=disabled,
            funding=FundingCostSpec(enabled=False),
        ).slippage.rate
        == 0
    )


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"enabled": False, "model": "none", "rate": 0.001}, "disabled"),
        ({"enabled": True, "model": "none", "rate": 0}, "enabled"),
        ({"enabled": True, "model": "proportional", "rate": True}, "finite"),
    ],
)
def test_cost_component_enabled_model_and_rate_are_consistent(kwargs, message):
    from ohlryn.config import CostComponentSpec, SpecValidationError

    with pytest.raises(SpecValidationError, match=message):
        CostComponentSpec(**kwargs)


def test_slippage_rate_cannot_be_negative():
    from ohlryn.config import (
        CostComponentSpec,
        CostModelSpec,
        FundingCostSpec,
        SpecValidationError,
    )

    negative = CostComponentSpec(enabled=True, model="proportional", rate=-0.0001)
    funding = FundingCostSpec(enabled=True)

    with pytest.raises(SpecValidationError, match="slippage"):
        CostModelSpec(commission=negative, slippage=negative, funding=funding)


def test_trading_calendar_is_an_explicit_order_eligibility_contract():
    from ohlryn.config import CalendarKind, TradingCalendarSpec

    calendar = TradingCalendarSpec(
        id="crypto-24x7",
        kind=CalendarKind.ALWAYS_OPEN,
        version="1",
        timezone="UTC",
    )

    assert calendar.kind is CalendarKind.ALWAYS_OPEN
    assert {kind.value for kind in CalendarKind} == {
        "always_open",
        "exchange",
        "custom_weekly",
    }


def test_trading_calendar_rejects_unknown_timezone():
    from ohlryn.config import CalendarKind, SpecValidationError, TradingCalendarSpec

    with pytest.raises(SpecValidationError, match="timezone"):
        TradingCalendarSpec(
            id="bad-zone",
            kind=CalendarKind.EXCHANGE,
            version="1",
            timezone="Mars/Olympus",
        )


@pytest.mark.parametrize("timezone", [Path("UTC"), "/usr/share/zoneinfo/UTC", "../UTC"])
def test_trading_calendar_normalizes_invalid_path_like_timezone_errors(timezone):
    from ohlryn.config import SpecValidationError, TradingCalendarSpec

    with pytest.raises(SpecValidationError, match="timezone"):
        TradingCalendarSpec(
            id="invalid-zone-path",
            kind="exchange",
            version="1",
            timezone=timezone,
        )


def test_complete_config_resolves_typed_domain_specs():
    from ohlryn.config import (
        AccountSpec,
        CostModelSpec,
        InstrumentSpec,
        TradingCalendarSpec,
        load_backtest_spec,
    )

    spec = load_backtest_spec(_complete_config())

    assert isinstance(spec.account, AccountSpec)
    assert isinstance(spec.instruments[0], InstrumentSpec)
    assert isinstance(spec.cost_model, CostModelSpec)
    assert isinstance(spec.calendar, TradingCalendarSpec)
    assert spec.strategies[0].payload["instrument_ids"] == ("BTC-USDT",)


def test_complete_config_accepts_only_consumed_instrument_fields_and_calendar_id():
    from ohlryn.config import load_backtest_spec, parse_jsonc

    payload = parse_jsonc(_complete_config())

    spec = load_backtest_spec(json.dumps(payload))

    assert vars(spec.instruments[0]) == {
        "id": "BTC-USDT",
        "currency": "BTC",
        "settlement_currency": "USDT",
        "instrument_type": "perpetual",
        "multiplier": 1,
        "quantity_step": None,
        "min_quantity": None,
        "min_notional": None,
        "rule_history": (),
    }


@pytest.mark.parametrize(
    ("calendar_id", "kind", "timezone"),
    [
        ("always_open", "always_open", "UTC"),
        ("us_rth", "exchange", "America/New_York"),
        ("nyse_rth", "exchange", "America/New_York"),
        ("cme_globex", "exchange", "America/New_York"),
        ("off_us_rth", "custom_weekly", "America/New_York"),
    ],
)
def test_complete_config_resolves_calendar_id_to_manifest_metadata(calendar_id, kind, timezone):
    from ohlryn.config import load_backtest_spec, parse_jsonc

    payload = parse_jsonc(_complete_config())
    payload["strategies"][0]["calendar"] = calendar_id

    calendar = load_backtest_spec(json.dumps(payload)).calendar

    assert calendar.id == calendar_id
    assert calendar.kind.value == kind
    assert calendar.version == "1"
    assert calendar.timezone == timezone


def test_complete_config_rejects_calendar_object_with_id_string_guidance():
    from ohlryn.config import SpecValidationError, load_backtest_spec, parse_jsonc

    payload = parse_jsonc(_complete_config())
    payload["strategies"][0]["calendar"] = {
        "id": "always_open",
        "kind": "always_open",
        "version": "1",
        "timezone": "UTC",
    }

    with pytest.raises(SpecValidationError, match="calendar must be a non-empty string"):
        load_backtest_spec(json.dumps(payload))


@pytest.mark.parametrize(("field", "value"), [("tick_size", 0.1)])
def test_complete_config_rejects_removed_instrument_precision_fields(field, value):
    from ohlryn.config import SpecValidationError, load_backtest_spec, parse_jsonc

    payload = parse_jsonc(_complete_config())
    payload["strategies"][0]["instruments"][0][field] = value

    with pytest.raises(SpecValidationError, match=f"instruments item.*{field}"):
        load_backtest_spec(json.dumps(payload))


@pytest.mark.parametrize(
    "missing",
    [
        "account",
        "cost_model",
        "mark_policy",
        "liquidation_policy",
    ],
)
def test_domain_profile_fields_are_required(missing):
    from ohlryn.config import SpecValidationError, load_backtest_spec, parse_jsonc

    payload = parse_jsonc(_complete_config())
    del payload[missing]

    with pytest.raises(SpecValidationError, match=missing):
        load_backtest_spec(json.dumps(payload))


def test_executable_backtest_spec_rejects_empty_strategies():
    from ohlryn.config import SpecValidationError, load_backtest_spec, parse_jsonc

    payload = parse_jsonc(_complete_config())
    payload["strategies"] = []

    with pytest.raises(SpecValidationError, match="strategies.*at least one"):
        load_backtest_spec(json.dumps(payload))


def test_executable_backtest_spec_rejects_a_strategy_with_no_instruments():
    from ohlryn.config import SpecValidationError, load_backtest_spec, parse_jsonc

    payload = parse_jsonc(_complete_config())
    payload["strategies"][0]["instruments"] = []

    with pytest.raises(SpecValidationError, match="instruments.*at least one"):
        load_backtest_spec(json.dumps(payload))


def test_cost_model_requires_all_three_explicit_components():
    from ohlryn.config import SpecValidationError, load_backtest_spec, parse_jsonc

    payload = parse_jsonc(_complete_config())
    del payload["cost_model"]["funding"]

    with pytest.raises(SpecValidationError, match="funding"):
        load_backtest_spec(json.dumps(payload))


def test_mixed_settlement_currency_requires_an_exact_explicit_fx_route():
    from ohlryn.config import SpecValidationError, load_backtest_spec

    with pytest.raises(SpecValidationError, match="FX|fx"):
        load_backtest_spec(_complete_config(instrument_settlement="USD"))

    wrong_route = {
        "model": "external_series",
        "rates": [
            {
                "from_currency": "USDT",
                "to_currency": "USD",
                "series": "fx/usdt-usd",
            }
        ],
    }
    with pytest.raises(SpecValidationError, match="USD.*USDT"):
        load_backtest_spec(_complete_config(instrument_settlement="USD", fx_conversion=wrong_route))

    exact_route = {
        "model": "external_series",
        "rates": [
            {
                "from_currency": "USD",
                "to_currency": "USDT",
                "series": "fx/usd-usdt",
            }
        ],
    }
    spec = load_backtest_spec(
        _complete_config(instrument_settlement="USD", fx_conversion=exact_route)
    )

    assert spec.account.fx_conversion.rates[0].series == "fx/usd-usdt"


def test_fixed_fx_rate_is_explicit_and_changes_spec_identity():
    from ohlryn.config import load_backtest_spec

    fixed = {
        "model": "fixed_rate",
        "rates": [{"from_currency": "USD", "to_currency": "USDT", "rate": 1.0}],
    }
    one_to_one = load_backtest_spec(
        _complete_config(instrument_settlement="USD", fx_conversion=fixed)
    )
    fixed["rates"][0]["rate"] = 1.2
    changed = load_backtest_spec(_complete_config(instrument_settlement="USD", fx_conversion=fixed))

    assert one_to_one.account.fx_conversion.rates[0].rate == 1.0
    snapshot = one_to_one.snapshot()["account"]["fx_conversion"]
    assert snapshot["model"] == "fixed_rate"
    assert dict(snapshot["rates"][0]) == {
        "from_currency": "USD",
        "to_currency": "USDT",
        "rate": 1.0,
    }
    assert one_to_one.fingerprint() != changed.fingerprint()


@pytest.mark.parametrize("rate", [0, -1, "1", None])
def test_fixed_fx_rate_requires_a_positive_number(rate):
    from ohlryn.config import SpecValidationError, load_backtest_spec

    fixed = {
        "model": "fixed_rate",
        "rates": [{"from_currency": "USD", "to_currency": "USDT", "rate": rate}],
    }
    with pytest.raises(SpecValidationError, match="rate"):
        load_backtest_spec(_complete_config(instrument_settlement="USD", fx_conversion=fixed))


@pytest.mark.parametrize("model", ["none", "custom"])
def test_fx_conversion_only_supports_declared_models(model):
    from ohlryn.config import SpecValidationError, load_backtest_spec

    conversion = {
        "model": model,
        "rates": [
            {
                "from_currency": "USD",
                "to_currency": "USDT",
                "series": "fx/usd-usdt",
            }
        ],
    }

    with pytest.raises(SpecValidationError, match="external_series.*fixed_rate"):
        load_backtest_spec(_complete_config(instrument_settlement="USD", fx_conversion=conversion))


@pytest.mark.parametrize("rates", [None, "not-an-array", {"not", "an", "array"}])
def test_fx_conversion_constructor_normalizes_non_sequence_rates_errors(rates):
    from ohlryn.config import FxConversionSpec, SpecValidationError

    with pytest.raises(SpecValidationError, match="rates.*array"):
        FxConversionSpec(model="external_series", rates=rates)


@pytest.mark.parametrize(
    ("component", "model"),
    [
        ("commission", "fixed_rate"),
        ("slippage", "fixed_rate"),
    ],
)
def test_enabled_cost_components_use_component_specific_models(component, model):
    from ohlryn.config import (
        CostComponentSpec,
        CostModelSpec,
        FundingCostSpec,
        SpecValidationError,
    )

    components = {
        "commission": CostComponentSpec(enabled=True, model="proportional", rate=0.0001),
        "slippage": CostComponentSpec(enabled=True, model="proportional", rate=0.0001),
        "funding": FundingCostSpec(enabled=True),
    }
    components[component] = CostComponentSpec(enabled=True, model=model, rate=0.0001)

    with pytest.raises(SpecValidationError, match=component):
        CostModelSpec(**components)


def test_instrument_registry_rejects_duplicate_ids():
    from ohlryn.config import SpecValidationError, load_backtest_spec, parse_jsonc

    payload = parse_jsonc(_complete_config())
    instruments = payload["strategies"][0]["instruments"]
    instruments.append(instruments[0])

    with pytest.raises(SpecValidationError, match="duplicate instrument id"):
        load_backtest_spec(json.dumps(payload))


@pytest.mark.parametrize(
    ("instruments", "message"),
    [
        ("BTC/USDT:USDT", "array"),
        ([""], "canonical"),
        (["BTC/USDT:USDT", "BTC/USDT:USDT"], "duplicate"),
    ],
)
def test_strategy_instruments_fail_fast_against_new_schema(instruments, message):
    from ohlryn.config import SpecValidationError, load_backtest_spec, parse_jsonc

    payload = parse_jsonc(_complete_config())
    payload["strategies"][0]["instruments"] = instruments

    with pytest.raises(SpecValidationError, match=message):
        load_backtest_spec(json.dumps(payload))


def test_a_bare_instrument_id_outside_ascii_alphanumeric_is_still_canonical():
    """A real exchange ticker is not always uppercase A-Z0-9.

    Binance lists CJK-named perpetuals (e.g. 币安人生/USDT:USDT) alongside its
    ordinary ones. Only QUOTE is a currency code and stays constrained; BASE is
    whatever the exchange calls the instrument.
    """
    from ohlryn.config import load_backtest_spec, parse_jsonc

    payload = parse_jsonc(_complete_config())
    payload["strategies"][0]["instruments"] = ["币安人生/USDT:USDT"]

    spec = load_backtest_spec(json.dumps(payload))

    (instrument,) = spec.instruments
    assert instrument.id == "币安人生/USDT:USDT"
    assert instrument.currency == "币安人生"
    assert instrument.settlement_currency == "USDT"


def test_strategy_instrument_ids_key_is_refused_with_migration_guidance():
    from ohlryn.config import SpecValidationError, load_backtest_spec, parse_jsonc

    payload = parse_jsonc(_complete_config())
    payload["strategies"][0]["instrument_ids"] = ["BTC-USDT"]

    with pytest.raises(SpecValidationError, match="instrument_ids is no longer supported"):
        load_backtest_spec(json.dumps(payload))


def test_live_universe_does_not_replace_the_historical_instrument_snapshot():
    from ohlryn.config import load_backtest_spec, parse_jsonc

    payload = parse_jsonc(_complete_config())
    universe_strategy = dict(payload["strategies"][0])
    universe_strategy["id"] = "universe-demo"
    universe_strategy["live"] = {
        "instrument_universe": {
            "source": "exchange",
            "quote": "USDT",
            "contract": "perpetual",
            "status": "trading",
            "refresh_interval_seconds": 300,
        }
    }
    payload["strategies"].append(universe_strategy)

    spec = load_backtest_spec(json.dumps(payload))

    assert spec.strategies[1].payload["id"] == "universe-demo"
    assert spec.strategies[1].payload["instrument_ids"] == ("BTC-USDT",)
    assert "live" not in spec.strategies[1].payload


def test_backtest_spec_constructor_detaches_typed_inputs_from_mutable_mappings():
    # ``BacktestSpec`` itself is unchanged by the config-shorthand rework: its
    # constructor still takes a top-level ``instruments`` registry plus each
    # strategy's own ``instrument_ids`` -- only the JSONC document surface
    # moved instrument declaration into the strategy that trades it.
    from ohlryn.config import BacktestSpec

    payload = json.loads(_complete_config())
    strategy = payload["strategies"][0]
    instruments = strategy.pop("instruments")
    strategy["instrument_ids"] = [instruments[0]["id"]]
    account = payload["account"]
    cost_model = payload["cost_model"]
    calendar = strategy["calendar"]
    execution_policy = payload["execution_policy"]
    mark_policy = payload["mark_policy"]
    liquidation_policy = payload["liquidation_policy"]

    spec = BacktestSpec(
        strategies=(strategy,),
        account=account,
        instruments=instruments,
        cost_model=cost_model,
        calendar=calendar,
        execution_policy=execution_policy,
        mark_policy=mark_policy,
        liquidation_policy=liquidation_policy,
    )
    fingerprint = spec.fingerprint()

    account["margin"]["policy"] = "cross"
    instruments[0]["multiplier"] = 999
    cost_model["commission"]["rate"] = 0.5
    strategy["instrument_ids"].append("MUTATED")

    assert spec.account.margin.policy.value == "cash"
    assert spec.instruments[0].multiplier == 1
    assert spec.cost_model.commission.rate == 0
    assert spec.calendar.timezone == "UTC"
    assert spec.strategies[0].payload["instrument_ids"] == ("BTC-USDT",)
    assert spec.fingerprint() == fingerprint


@pytest.mark.parametrize("policy", ["cross", "isolated"])
def test_margin_accounts_can_explicitly_enable_leverage(policy):
    from ohlryn.config import MarginSpec

    margin = MarginSpec(
        policy=policy,
        max_leverage=3,
        short_enabled=True,
    )

    assert margin.policy.value == policy


def test_domain_numeric_validation_accepts_large_integers_within_resource_bound():
    from ohlryn.config import AccountSpec, InstrumentSpec, MarginSpec

    huge = 10**499  # 500 decimal digits, below the public 512-digit bound
    margin = MarginSpec(
        policy="cross",
        max_leverage=huge,
        short_enabled=True,
    )
    account = AccountSpec(
        settlement_currency="USDT",
        initial_cash=huge,
        margin=margin,
    )
    instrument = InstrumentSpec(
        id="HUGE-USDT",
        currency="HUGE",
        settlement_currency="USDT",
        instrument_type="spot",
        multiplier=huge,
    )

    assert account.initial_cash == huge
    assert instrument.multiplier == huge


def test_complete_config_accepts_portfolio_lot_constraints():
    from ohlryn.config import load_backtest_spec, parse_jsonc

    payload = parse_jsonc(_complete_config())
    payload["strategies"][0]["instruments"][0].update(
        quantity_step=0.001, min_quantity=0.002, min_notional=5
    )
    spec = load_backtest_spec(json.dumps(payload))
    assert spec.instruments[0].quantity_step == 0.001
    assert spec.instruments[0].min_quantity == 0.002
    assert spec.instruments[0].min_notional == 5

"""How configured parameters reach a strategy, and in what types."""

from __future__ import annotations

from _engine_backtest import (
    _PAIR,
    _TIMEFRAME,
    StrategyRun,
    _build,
    _ScheduledStrategy,
    _WeightedStrategy,
)


def test_a_scheduled_parameter_reaches_the_strategy_while_its_interval_owns_the_clock():
    engine = _build(_ScheduledStrategy, [100.0] * 6)
    strategy = engine.strategy_map[(_PAIR, "toy")]

    engine.run()

    # The interval covers 02:00-04:00, so the scheduled value has to have been
    # in effect during it and the declared value outside it. Recording on every
    # call makes an unfired schedule visible as a single-valued history.
    assert strategy.seen == {1, 2}, strategy.seen


def test_a_mapping_the_strategy_keys_by_integer_survives_a_text_keyed_document():
    # A configuration document can only spell keys as text. Assigning them as
    # they arrive leaves every lookup missing its own weights, which changes
    # position sizes with nothing raised and nothing logged.
    engine = _build(
        _WeightedStrategy,
        [100.0] * 4,
        strategy_runs=[
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=[_PAIR],
                strategy_cls=_WeightedStrategy,
                strategy_id="toy",
                strategy_params={"hour_weights": {"9": 0.5, "14": 1.5}},
            )
        ],
    )

    strategy = engine.strategy_map[(_PAIR, "toy")]

    assert strategy.hour_weights == {9: 0.5, 14: 1.5}
    assert strategy.hour_weights.get(9) == 0.5


def test_an_instrument_with_its_own_overrides_gets_its_own_strategy_instance():
    # Overrides layer onto the run's parameters rather than replacing them, and
    # the instruments without overrides keep sharing one instance.
    engine = _build(
        _WeightedStrategy,
        [100.0] * 4,
        strategy_runs=[
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=["AAA/USDT", "BBB/USDT"],
                strategy_cls=_WeightedStrategy,
                strategy_id="toy",
                strategy_params={"custom_risk": {"AAA/USDT": 0.01}, "hour_weights": {"9": 0.5}},
                pair_params={"AAA/USDT": {"custom_risk": {"AAA/USDT": 0.05}}},
            )
        ],
    )

    overridden = engine.strategy_map[("AAA/USDT", "toy")]
    plain = engine.strategy_map[("BBB/USDT", "toy")]

    assert overridden is not plain
    assert overridden.custom_risk == {"AAA/USDT": 0.05}
    assert plain.custom_risk == {"AAA/USDT": 0.01}
    # The override carries the run's other parameters, narrowed the same way.
    assert overridden.hour_weights == {9: 0.5}


def test_an_instrument_keyed_mapping_keeps_its_own_keys():
    # The narrowing follows the declared default, so a mapping keyed by
    # instrument id is left exactly as configured.
    engine = _build(
        _WeightedStrategy,
        [100.0] * 4,
        strategy_runs=[
            StrategyRun(
                timeframe=_TIMEFRAME,
                pairs=[_PAIR],
                strategy_cls=_WeightedStrategy,
                strategy_id="toy",
                strategy_params={"custom_risk": {_PAIR: 0.02}},
            )
        ],
    )

    assert engine.strategy_map[(_PAIR, "toy")].custom_risk == {_PAIR: 0.02}


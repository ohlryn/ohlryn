"""The risk service an engine may be handed, and the contract it must meet."""

from __future__ import annotations

from datetime import timedelta

import pytest
from _engine_backtest import (
    _EPOCH,
    _AdjustingStrategy,
    _build,
    _CappedStrategy,
    _EnterThenExitStrategy,
    _redacted_22519de132dfa21e,
    _ShortStrategy,
    _StubRiskService,
)


def test_the_entry_scale_does_not_reach_an_addition_to_an_open_position():
    # Only the opening stake is scaled. Halving the entry and then adding the
    # full requested amount is a different total from halving both, so this
    # tells the two apart rather than asserting the scale merely applied.
    unscaled, _ = _build(_AdjustingStrategy, [100.0] * 5).run()
    scaled, _ = _build(
        _AdjustingStrategy, [100.0] * 5, risk_manager=_StubRiskService(entry_scale=0.5)
    ).run()

    opening = unscaled[0].stake_amount
    addition = unscaled[0].max_stake_amount - opening

    assert scaled[0].stake_amount == pytest.approx(opening / 2)
    # Had the scale reached the addition too, the peak would be half of both.
    assert scaled[0].max_stake_amount == pytest.approx(opening / 2 + addition)


def test_a_short_entry_is_scaled_by_the_same_service_as_a_long_one():
    # Selling and buying reach the entry through separate branches, so a scale
    # honoured on one says nothing about the other.
    closes = [100.0, 100.0, 90.0, 80.0, 80.0]
    from ohlryn.models.trade import PositionSide

    unscaled, _ = _build(_ShortStrategy, closes).run()
    halved, _ = _build(_ShortStrategy, closes, risk_manager=_StubRiskService(entry_scale=0.5)).run()

    assert unscaled[0].side is PositionSide.SHORT
    assert halved[0].stake_amount == pytest.approx(unscaled[0].stake_amount / 2)


def test_a_ranked_entry_is_scaled_by_the_service_too():
    # The ranked branch sizes its entries separately from the signalled one.
    closes = [100.0, 100.0, 110.0, 120.0]
    unscaled, _ = _build(_CappedStrategy, closes, pairs=["AAA/USDT", "BBB/USDT"]).run()
    halved, _ = _build(
        _CappedStrategy,
        closes,
        pairs=["AAA/USDT", "BBB/USDT"],
        risk_manager=_StubRiskService(entry_scale=0.5),
    ).run()

    assert halved[0].stake_amount == pytest.approx(unscaled[0].stake_amount / 2)


def test_a_ranked_run_refusing_every_entry_stays_flat():
    trades, _ = _build(
        _CappedStrategy,
        [100.0, 100.0, 110.0, 120.0],
        pairs=["AAA/USDT", "BBB/USDT"],
        risk_manager=_StubRiskService(entry_scale=0.0),
    ).run()

    assert trades == []


def test_an_injected_risk_service_can_flatten_a_position_mid_run():
    engine = _build(
        _EnterThenExitStrategy,
        [100.0, 100.0, 100.0, 100.0, 100.0],
        risk_manager=_StubRiskService(close_from=_EPOCH + timedelta(hours=3)),
    )

    trades, _ = engine.run()

    assert len(trades) == 1
    assert not trades[0].is_open
    assert trades[0].exit_date == _EPOCH + timedelta(hours=3)


def test_an_injected_risk_service_scales_the_stake_it_lets_through():
    unscaled, _ = _build(_EnterThenExitStrategy, [100.0, 100.0, 110.0, 120.0, 120.0]).run()
    halved, _ = _build(
        _EnterThenExitStrategy,
        [100.0, 100.0, 110.0, 120.0, 120.0],
        risk_manager=_StubRiskService(entry_scale=0.5),
    ).run()

    assert halved[0].stake_amount == pytest.approx(unscaled[0].stake_amount / 2)


def test_a_risk_service_that_refuses_every_signalled_entry_leaves_the_account_flat():
    trades, _ = _build(
        _EnterThenExitStrategy,
        [100.0, 100.0, 110.0, 120.0, 120.0],
        risk_manager=_StubRiskService(entry_scale=0.0),
    ).run()

    assert trades == []


def test_a_refusing_risk_service_does_not_hold_back_a_resting_ladder():
    # A level filling against the market is not a decision the run takes on the
    # candle, so the entry scale is not consulted there. Anyone reading the
    # refusal above as account-wide would size an unscaled ladder.
    trades, _ = _build(
        _redacted_22519de132dfa21e,
        [100.0, 100.0, 94.0, 94.0],
        opens=[100.0, 100.0, 92.0, 94.0],
        risk_manager=_StubRiskService(entry_scale=0.0),
    ).run()

    assert len(trades) == 1


def _loop_syntax_tree():
    import ast
    import inspect

    from ohlryn.backtest.engine import loop as loop_module

    return ast.parse(inspect.getsource(loop_module))


def _callbacks_the_loop_consults() -> set[str]:
    """Names read directly off the risk service the loop was handed.

    Only direct reads are visible here, which is why the companion test below
    refuses to let the service be bound to a plain name in the first place.
    """
    import ast

    return {
        node.attr
        for node in ast.walk(_loop_syntax_tree())
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "risk_manager"
    }


def test_the_published_risk_contract_names_every_callback_the_loop_consults():
    # Derived from the loop rather than restated, so a callback added there
    # without being published fails here instead of in a consumer's run.
    from ohlryn.strategy.services import RiskManager

    consulted = _callbacks_the_loop_consults()

    assert consulted, "found no risk callbacks to check"
    assert consulted <= set(vars(RiskManager))


def test_the_loop_reaches_the_risk_service_only_by_naming_it_each_time():
    # The check above can only see reads spelled against the service itself.
    # Letting the loop park it under another name would hide a callback from
    # that check without hiding it from a consumer, so forbid the aliasing.
    import ast

    aliased = [
        target.id
        for node in ast.walk(_loop_syntax_tree())
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "risk_manager"
        for target in node.targets
        if isinstance(target, ast.Name)
    ]

    assert aliased == [], aliased


def test_the_defensive_state_question_stays_published():
    # It is the one callback with no caller in this package, so nothing else
    # here would notice it being dropped -- only strategy source would.
    from ohlryn.strategy.services import RiskManager

    assert "is_defensive" in vars(RiskManager)


def _risk_service_without(omitted: str):
    """A service answering every published callback except the named one."""
    answers = {
        "is_defensive": lambda self, strategy_id, current_time: False,
        "should_close_positions": lambda self, strategy_id, current_time: True,
        "get_entry_scale": lambda self, strategy_id, current_time: 1.0,
    }
    return type("PartialRiskService", (), {k: v for k, v in answers.items() if k != omitted})()


@pytest.mark.parametrize("omitted", sorted(_callbacks_the_loop_consults()))


def test_a_service_missing_a_published_callback_fails_on_the_candle_that_needs_it(omitted):
    # The contract is load-bearing, not advisory: a service that skips one of
    # its callbacks does not degrade quietly, it stops the run.
    with pytest.raises(AttributeError, match=omitted):
        _build(
            _EnterThenExitStrategy,
            [100.0, 100.0, 110.0, 120.0, 120.0],
            risk_manager=_risk_service_without(omitted),
        ).run()


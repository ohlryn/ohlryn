"""Shared target step cases.

``crates/ohlryn-engine/tests/portfolio_target_stages.rs`` runs the same file.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ohlryn.models.trade import PositionSide
from ohlryn.strategy.portfolio import PortfolioTargetError
from ohlryn.strategy.quantity import PortfolioQuantityRule
from ohlryn.strategy.rebalance import TargetSlot, size_target
from ohlryn.strategy.target_stages import (
    equal_weights,
    inverse_volatility_weights,
    rank,
    staged_target,
    volatility_scale,
)

FIXTURE = json.loads((Path(__file__).parent / "fixtures/portfolio-target-stages.json").read_text())
STAGES = ("ranking", "allocation", "risk_scale")
RULE = PortfolioQuantityRule(0.001, 0.001, 5.0)


@pytest.mark.parametrize("case", FIXTURE["rank"], ids=lambda case: case["name"])
def test_rank(case):
    scores = [tuple(score) for score in case["scores"]]
    counts = {"long_count": case["long_count"], "short_count": case["short_count"]}
    if case["expected"] is None:
        with pytest.raises(PortfolioTargetError):
            rank(scores, **counts)
        return
    assert [[pair, side.name.lower()] for pair, side in rank(scores, **counts)] == case["expected"]


def decide(example):
    selection = rank(
        [tuple(score) for score in example["scores"]],
        long_count=example["long_count"],
        short_count=example["short_count"],
    )
    allocation = example["allocation"]
    weights = (
        equal_weights(selection)
        if allocation["method"] == "equal"
        else inverse_volatility_weights(selection, allocation["volatility"])
    )
    risk = example["risk"]
    scale = 1.0 if risk is None else volatility_scale(risk["realized"], risk["target"])
    return staged_target(selection, weights, scale)


def observed(decision, example):
    sized = size_target(
        example["budget"],
        [
            TargetSlot(
                w.instrument_id, w.side, w.weight, 1, example["price"], example["price"], RULE
            )
            for w in decision.weights
        ],
        [],
        None,
    )
    return {
        "target": [[w.instrument_id, w.side.name.lower(), w.weight] for w in decision.weights],
        "cash_weight": decision.cash_weight,
        "amounts": [list(item) for item in sized.amounts.items()],
    }


def signed(target):
    sign = {"long": 1, "short": -1}
    return {
        pair: sign[side] * amount
        for (pair, side, _), (_, amount) in zip(target["target"], target["amounts"], strict=True)
    }


@pytest.mark.parametrize("example", FIXTURE["examples"], ids=lambda example: example["name"])
def test_one_replaced_step_explains_the_difference(example):
    base = decide(example)
    assert observed(base, example) == example["expected"]

    for swap in example["swaps"]:
        replaced = {**example, **{k: v for k, v in swap.items() if k != "expected"}}
        decision = decide(replaced)
        result = observed(decision, replaced)
        assert result == {k: v for k, v in swap["expected"].items() if k != "orders"}

        # The steps before the replaced one agree, so the difference starts there.
        before, after = base.diagnostics["stages"], decision.diagnostics["stages"]
        first = next(stage for stage in STAGES if before[stage] != after[stage])
        assert first == swap["stage"]

        held, wanted = signed(example["expected"]), signed(result)
        orders = []
        for pair in dict.fromkeys([*wanted, *held]):
            delta = wanted.get(pair, 0.0) - held.get(pair, 0.0)
            if delta:
                orders.append([pair, "buy" if delta > 0 else "sell", abs(delta)])
        assert orders == [
            [pair, side, pytest.approx(amount, abs=1e-9)]
            for pair, side, amount in swap["expected"]["orders"]
        ]


def test_steps_reject_what_they_cannot_place():
    selection = (("AAA", PositionSide.LONG), ("BBB", PositionSide.SHORT))
    with pytest.raises(PortfolioTargetError):
        inverse_volatility_weights(selection, {"AAA": 0.2, "BBB": 0.0})
    with pytest.raises(PortfolioTargetError):
        staged_target(selection, (0.5, 0.4))
    with pytest.raises(PortfolioTargetError):
        staged_target(selection, (0.5, 0.5), scale=0.0)
    assert volatility_scale(0.1, 0.2) == 1.0

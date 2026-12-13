"""Shared sizing cases: ``crates/ohlryn-engine/tests/portfolio_sizing.rs`` runs the same file."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ohlryn.models.trade import PositionSide
from ohlryn.strategy.quantity import PortfolioQuantityRule
from ohlryn.strategy.rebalance import (
    Funding,
    Holding,
    TargetSlot,
    headroom_quantity,
    size_target,
)

FIXTURE = json.loads((Path(__file__).parent / "fixtures/portfolio-sizing.json").read_text())
SIDES = {"long": PositionSide.LONG, "short": PositionSide.SHORT}
NAMES = {1: "long", -1: "short", None: None}


def rule(r):
    return PortfolioQuantityRule(r.get("step"), r.get("min_quantity"), r.get("min_notional"))


@pytest.mark.parametrize("case", FIXTURE["sizing"], ids=lambda case: case["name"])
def test_sizing_case(case):
    funding = case["funding"]
    sized = size_target(
        case["budget"],
        [
            TargetSlot(
                s["instrument"],
                SIDES[s["side"]],
                s["weight"],
                s["leverage"],
                s["sizing_price"],
                s["notional_price"],
                rule(s["rule"]),
            )
            for s in case["slots"]
        ],
        [
            Holding(
                h["instrument"],
                SIDES[h["side"]],
                h["amount"],
                h["price"],
                h["multiplier"],
                h["leverage"],
                h["release"],
                h["profit"],
                rule(h["rule"]),
            )
            for h in case["holdings"]
        ],
        None if funding is None else Funding(**funding),
    )
    observed = (
        None
        if sized is None
        else {
            "spendable": sized.spendable,
            "amounts": [[pair, amount] for pair, amount in sized.amounts.items()],
            "skipped": [[pair, NAMES[side]] for pair, side in sized.skipped.items()],
        }
    )
    assert observed == case["expected"]


@pytest.mark.parametrize("case", FIXTURE["headroom"], ids=lambda case: case["name"])
def test_headroom_case(case):
    assert (
        headroom_quantity(
            case["wanted"],
            case["headroom"],
            case["leverage"],
            case["sizing_price"],
            case["notional_price"],
            rule(case["rule"]),
        )
        == case["expected"]
    )

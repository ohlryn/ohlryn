"""The Rust parity fixture still says what the Python engine does.

``crates/ohlryn-engine`` proves it reproduces the Python candle loop by replaying
``python_parity.json`` under ``cargo test``. That proof is only worth something
while the file describes the current Python engine: a change to the loop that
moves a result must fail here, before the stale file lets the Rust side keep
passing against behaviour the Python engine no longer has.
"""

from __future__ import annotations

import json

import pytest
from _rust_engine_parity import (
    FIXTURE_PATH,
    FIXTURE_VERSION,
    HISTORY_CASES,
    SCENARIOS,
    run_history_case,
    run_scenario,
)

_REWRITE = "rewrite it with `uv run python -m tests._rust_engine_parity` and run `cargo test`"


def _fixture() -> dict:
    return json.loads(FIXTURE_PATH.read_text())


def _first_difference(expected: list[dict], actual: list[dict]) -> str | None:
    if len(expected) != len(actual):
        return f"{len(expected)} records in the fixture, {len(actual)} from the engine"
    for index, (want, got) in enumerate(zip(expected, actual, strict=True)):
        if want != pytest.approx(got, rel=1e-9, abs=1e-9):
            fields = {
                key: (want.get(key), got.get(key))
                for key in want.keys() | got.keys()
                if want.get(key) != pytest.approx(got.get(key), rel=1e-9, abs=1e-9)
            }
            return f"[{index}] {fields}"
    return None


def test_fixture_lists_every_scenario_in_order():
    fixture = _fixture()
    assert fixture["version"] == FIXTURE_VERSION
    assert [scenario["name"] for scenario in fixture["scenarios"]] == [
        scenario.name for scenario in SCENARIOS
    ], f"the scenario list changed; {_REWRITE}"


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda scenario: scenario.name)
def test_python_engine_still_produces_the_fixture(scenario):
    recorded = {entry["name"]: entry for entry in _fixture()["scenarios"]}[scenario.name]
    current = run_scenario(scenario)

    # Inputs first: a changed generator would otherwise surface as a result
    # difference and send the reader looking at the loop.
    for part in ("config", "candles", "signals", "funding"):
        assert current[part] == recorded[part], f"{scenario.name} {part} changed; {_REWRITE}"
    assert recorded["expected"]["trades"], "a scenario without trades guards nothing"
    for part in ("trades", "orders", "funding", "equity"):
        difference = _first_difference(recorded["expected"][part], current["expected"][part])
        assert difference is None, (
            f"the Python engine no longer produces the recorded {scenario.name} {part}: "
            f"{difference}. If the change is intended, {_REWRITE}."
        )


def test_the_recorded_warm_up_budgets_are_the_python_engines():
    recorded = _fixture()["history_cases"]

    assert recorded == [run_history_case(case) for case in HISTORY_CASES], (
        f"the Python engine's warm-up budget changed; {_REWRITE}"
    )
    # The cases exist to pin the setting, so at least one has to reach past
    # the floor that every run requests anyway.
    assert any(bars > 1000 for case in recorded for _timeframe, bars in case["expected"]["budget"])


def test_liquidation_scenario_resolves_liquidation_before_the_stop():
    # The scenario exists to pin one ordering: under isolated margin a move
    # through both the liquidation price and a wider stop closes at the
    # liquidation price, for a long and for a short. Without trades that show
    # it, the scenario would pass while guarding nothing.
    recorded = {entry["name"]: entry for entry in _fixture()["scenarios"]}
    scenario = recorded["isolated_liquidation_before_stop"]
    config = scenario["config"]
    rules = config["strategies"][0]["rules"]
    liquidated = [
        trade for trade in scenario["expected"]["trades"] if trade["exit_tag"] == "liquidation"
    ]
    assert sorted(trade["side"] for trade in liquidated) == ["long", "long", "short"]
    for trade in liquidated:
        sign = 1 if trade["side"] == "long" else -1
        price = trade["entry_price"] * (
            1 - sign / rules["leverage"] + sign * config["maintenance_margin_rate"]
        )
        assert trade["exit_price"] == pytest.approx(price)
        # The stop sits beyond the liquidation price, so reaching it first
        # would have filled worse.
        assert sign * (trade["exit_price"] - trade["initial_stop_loss"]) > 0

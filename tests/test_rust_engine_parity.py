"""The Rust parity fixture still says what the Python engine does.

``crates/ohlryn-engine`` proves it reproduces the Python candle loop by replaying
``python_parity.json`` under ``cargo test``. That proof is only worth something
while the file describes the current Python engine: a change to the loop that
moves a result must fail here, before the stale file lets the Rust side keep
passing against behaviour the Python engine no longer has.
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from _rust_engine_parity import (
    _EPOCH,
    FIXTURE_PATH,
    FIXTURE_VERSION,
    HISTORY_CASES,
    SCENARIOS,
    run_history_case,
    run_scenario,
    simulate,
)

from ohlryn.backtest.engine import portfolio
from ohlryn.strategy import rebalance as sizing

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


def _scenario(name):
    return next(scenario for scenario in SCENARIOS if scenario.name == name)


def _hours(moment):
    return None if moment is None else (moment - _EPOCH) // timedelta(hours=1)


def test_portfolio_scenarios_reach_the_paths_they_are_named_for(monkeypatch):
    # The fixture guards the Rust portfolio stage only where these scenarios
    # actually go. A generator change that stops reaching a path fails here
    # instead of leaving it unguarded.
    spends = []
    original = sizing.affordable_spend

    def recorded(budget, *args):
        spend = original(budget, *args)
        spends.append(spend < budget)
        return spend

    monkeypatch.setattr(sizing, "affordable_spend", recorded)
    states = []
    rebalance = portfolio.rebalance_portfolios

    async def observed(engine, now, *args):
        state = await engine.repository.get_kv("portfolio.backtest.v1:portfolio")
        if state is not None:
            states.append((state["status"], bool(state.get("halted"))))
        return await rebalance(engine, now, *args)

    monkeypatch.setattr(portfolio, "rebalance_portfolios", observed)

    scenario = _scenario("portfolio_rebalance_long_short")
    engine, trades, _ = simulate(scenario)
    rules = scenario.runs[0].portfolio
    asked = engine.strategy_map[(scenario.pairs[0], "portfolio")].decisions
    assert asked[0] > 0, "the first cycles are skipped for too little history"
    assert {*rules.unavailable_cycles, *rules.keep_cycles, *rules.cash_cycles} <= set(asked)
    assert any(spends), "no transaction was held to what the account could fund"
    assert {"OPEN", "ADD", "REDUCE", "CLOSE"} <= {
        order.position_effect.name for trade in trades for order in trade.orders
    }
    exits = {trade.custom_data.get("exit_tag") for trade in trades}
    assert {"portfolio_rebalance", "stop_loss"} <= exits
    assert ("INCOMPLETE", True) in states, "no stop halted a transaction"

    # At hour 13 the cash account cannot afford D's minimum. A still opens.
    _, trades, _ = simulate(_scenario("cash_portfolio_retries_under_its_own_costs"))
    assert [t.pair for t in trades if _hours(t.entry_date) == 13] == ["AAA/USDT:USDT"]

    states.clear()
    simulate(_scenario("portfolio_retries_under_its_own_costs"))
    assert states.count(("INCOMPLETE", False)) > 10, "transactions were not retried"

    _, trades, _ = simulate(_scenario("portfolio_cycle_lost_to_a_liquidation"))
    liquidated = [trade for trade in trades if trade.custom_data.get("exit_tag") == "liquidation"]
    assert [_hours(trade.exit_date) for trade in liquidated] == [139]
    # The liquidated cycle (from hour 139) and the kept one after it trade nothing.
    assert not [
        order for trade in trades for order in trade.orders if 139 < _hours(order.timestamp) < 151
    ]

    _, trades, _ = simulate(_scenario("portfolio_beside_a_signal_strategy"))
    assert {trade.strategy_id for trade in trades} == {"portfolio", "signals"}


@pytest.mark.parametrize("side", ["long", "short"])
@pytest.mark.parametrize(
    "path", ["entry_hit", "later_hit", "not_hit", "gap_stop", "full_tp", "full_tp_gap"]
)
def test_stop_scenarios_reach_their_execution_policy(side, path):
    current = run_scenario(_scenario(f"partial_stop_{side}_{path}"))
    trade = current["expected"]["trades"][0]
    orders = current["expected"]["orders"]
    sign = 1 if side == "long" else -1
    if path in ("entry_hit", "later_hit"):
        assert [order["effect"] for order in orders] == ["open", "reduce", "close"]
        assert orders[-1]["timestamp"] == orders[-2]["timestamp"]
        assert orders[-1]["requested_price"] == pytest.approx(
            trade["entry_price"] * (1 + sign * 0.05)
        )
        assert trade["exit_tag"] == "stop_loss"
        assert sign * (orders[-1]["requested_price"] - orders[0]["requested_price"]) > 0
    elif path == "not_hit":
        assert [order["effect"] for order in orders] == ["open", "reduce", "close"]
        assert orders[-1]["timestamp"] > orders[-2]["timestamp"]
        assert trade["exit_tag"] == "end_of_data"
    else:
        assert [order["effect"] for order in orders] == ["open", "close"]
        if path == "gap_stop":
            assert orders[-1]["requested_price"] == 100 - sign * 10
            assert trade["exit_tag"] == "stop_loss"
        elif path == "full_tp_gap":
            assert orders[-1]["requested_price"] == 100 + sign * 15
            assert trade["exit_tag"] == "take_profit"
        else:
            assert orders[-1]["requested_price"] == pytest.approx(
                trade["entry_price"] * (1 + sign * 0.1)
            )
            assert trade["exit_tag"] == "take_profit"


def test_daily_take_profit_fixtures_execute_only_at_the_next_open():
    recorded = {entry["name"]: entry for entry in _fixture()["scenarios"]}
    for partial in (False, True):
        name = "stock_daily_partial_take_profit" if partial else "stock_daily_take_profit"
        result = recorded[name]["expected"]
        opened, exited = result["orders"]
        assert exited["effect"] == ("reduce" if partial else "close")
        assert exited["timestamp"] == opened["timestamp"] + 86_400_000
        assert exited["requested_price"] == 107.0
        assert exited["amount"] == pytest.approx(opened["amount"] * (0.5 if partial else 1))
        assert result["trades"][0]["is_open"] is partial
        if not partial:
            assert result["trades"][0]["exit_tag"] == "take_profit"

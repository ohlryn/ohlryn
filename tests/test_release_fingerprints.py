"""What a release fingerprint is a function of, and what it is deliberately not.

These digests become a contract the moment a lock carries one: a rule changed
later invalidates every lock ever generated. So each rule the spec states is
pinned here rather than left to the code that happens to implement it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from _bot_configs import with_strategy, write_bot

from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.fingerprints import resolve_fingerprints

_SOURCE = """
from ohlryn.strategy import IStrategy


class Pinned(IStrategy):
    {extra}

    async def calculate_indicators(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_entry_trend(self, pair, dataframe):
        return dataframe.copy()

    async def calculate_exit_trend(self, pair, dataframe):
        return dataframe.copy()
"""


def _resolve(
    tmp_path: Path,
    *,
    extra: str = "",
    execution_orders: dict[str, Any] | None = None,
    strategy_execution_orders: dict[str, Any] | None = None,
    **changes: Any,
):
    """Resolve one bot document's only strategy, from its own workspace."""

    workspace = tmp_path / f"ws{abs(hash((extra, json.dumps(changes, sort_keys=True))))}"
    (workspace / "strategies").mkdir(parents=True, exist_ok=True)
    (workspace / "strategies" / "pinned.py").write_text(
        _SOURCE.format(extra=extra), encoding="utf-8"
    )
    stated: dict[str, Any] = {
        "class_name": "Pinned",
        "instruments": ["BTC/USDT:USDT"],
        "strategy_params": {"lookback": 20},
    }
    stated.update(changes)
    if strategy_execution_orders is not None:
        stated["execution_policy"] = {"orders": strategy_execution_orders}
    document = with_strategy(**stated)
    if execution_orders is not None:
        document["execution_policy"] = {
            "event_order": "candle_event_order_v1",
            "orders": execution_orders,
        }
    document["workspace"] = {"source": "external", "path": str(workspace)}
    config = write_bot(workspace, document)
    resolved = load_live_run_config(config)
    return resolve_fingerprints(resolved.strategies[0], resolved.workspace)


def test_the_same_release_resolves_to_the_same_numbers(tmp_path: Path) -> None:
    assert _resolve(tmp_path).semantic == _resolve(tmp_path).semantic


def test_historical_source_metadata_preserves_live_release_identity(tmp_path: Path) -> None:
    baseline = _resolve(tmp_path)
    override = _resolve(tmp_path, data={"exchange": "bybit"})

    assert baseline == override


def test_an_integral_parameter_hashes_the_same_however_it_was_written(
    tmp_path: Path,
) -> None:
    """``20.0`` is ``20``, and a tool that reformats a config is not a new release.

    A config written back by something that emits every number as a float would
    otherwise resolve to a different release than the one that was verified,
    and the lock would be refused for a change nobody made.
    """

    integer = _resolve(tmp_path, strategy_params={"lookback": 20})
    same = _resolve(tmp_path, strategy_params={"lookback": 20.0})

    assert integer.strategy_config == same.strategy_config
    assert integer.semantic == same.semantic


def test_a_parameter_that_is_not_a_whole_number_stays_its_own_value(
    tmp_path: Path,
) -> None:
    # The other half of the rule: canonicalizing must not collapse values that
    # genuinely differ.
    twenty = _resolve(tmp_path, strategy_params={"lookback": 20})
    half = _resolve(tmp_path, strategy_params={"lookback": 20.5})

    assert twenty.strategy_config != half.strategy_config


def test_parameter_contracts_are_part_of_what_the_source_attests(tmp_path: Path) -> None:
    """A contract change is a behaviour change with no line of logic touched.

    What a scheduled parameter *does* -- whether moving it rebuilds indicator
    state or only changes a runtime read -- is declared, not written. Leaving it
    out of the source component would let that declaration move under a lock
    that still matched.
    """

    plain = _resolve(tmp_path)
    declared = _resolve(
        tmp_path,
        extra='parameter_contracts = {"lookback": {"kind": "number", '
        '"schedulable": True, "effect": "recompute-indicators"}}',
    )

    assert plain.strategy_source != declared.strategy_source
    assert plain.semantic != declared.semantic


@pytest.mark.parametrize(
    "overrides, component",
    [
        pytest.param({"instruments": ["ETH/USDT:USDT"]}, "strategy_config", id="instruments"),
        pytest.param(
            {"pair_params": {"BTC/USDT:USDT": {"lookback": 30}}},
            "strategy_config",
            id="instrument-parameters",
        ),
        pytest.param(
            {"strategy_params": {"lookback": 20, "stake_amount": 100.0, "custom_leverage": 5}},
            "strategy_config",
            id="leverage",
        ),
        pytest.param(
            {
                "data_requirements": {
                    "primary_timeframe": "4h",
                    "informative_timeframes": [],
                    "required_history_bars": 64,
                    "event_timing": "closed-candle-only",
                }
            },
            "data",
            id="timeframe",
        ),
        pytest.param({"calendar": "cme_globex"}, "execution", id="calendar"),
    ],
)
def test_every_resolved_component_moves_the_aggregate(
    tmp_path: Path, overrides: dict, component: str
) -> None:
    """Comparing only the aggregate is enough because everything reaches it.

    Each of these is a change a reader might think is "just config". None of
    them is: they all change what the strategy does, so they all have to make
    the lock stop matching.
    """

    base = _resolve(tmp_path)
    moved = _resolve(tmp_path, **overrides)

    assert getattr(base, component) != getattr(moved, component)
    assert base.semantic != moved.semantic


def test_each_timeframe_history_budget_participates_in_data_identity(tmp_path: Path) -> None:
    first = _resolve(
        tmp_path,
        data_requirements={
            "primary_timeframe": "1h",
            "informative_timeframes": ["4h"],
            "required_history_bars": {"1h": 200, "4h": 100},
            "event_timing": "closed-candle-only",
        },
    )
    moved = _resolve(
        tmp_path,
        data_requirements={
            "primary_timeframe": "1h",
            "informative_timeframes": ["4h"],
            "required_history_bars": {"1h": 200, "4h": 80},
            "event_timing": "closed-candle-only",
        },
    )

    assert first.data != moved.data
    assert first.semantic != moved.semantic


def test_signal_inputs_participate_in_data_identity(tmp_path: Path) -> None:
    def declared(**changes: Any) -> dict[str, Any]:
        return {
            "kind": "candles",
            "exchange": "us",
            "source": "eodhd",
            "delivery": "closed",
            "timeframe": "1d",
            "calendar": "nyse_rth",
            "symbols": ["SPY"],
            **changes,
        }

    baseline = _resolve(tmp_path)
    reading = _resolve(tmp_path, signal_inputs=[declared()])
    elsewhere = _resolve(tmp_path, signal_inputs=[declared(source="kis")])
    more = _resolve(tmp_path, signal_inputs=[declared(symbols=["SPY", "TLT"])])

    assert len({baseline.data, reading.data, elsewhere.data, more.data}) == 4
    assert reading.semantic != baseline.semantic
    # Declaring none is the release it always was.
    assert _resolve(tmp_path, signal_inputs=[]) == baseline


def test_scalar_and_equal_timeframe_map_have_the_same_release_identity(tmp_path: Path) -> None:
    requirements = {
        "primary_timeframe": "1h",
        "informative_timeframes": ["4h"],
        "event_timing": "closed-candle-only",
    }
    scalar = _resolve(tmp_path, data_requirements={**requirements, "required_history_bars": 64})
    mapped = _resolve(
        tmp_path,
        data_requirements={
            **requirements,
            "required_history_bars": {"1h": 64, "4h": 64},
        },
    )

    assert scalar.data == mapped.data
    assert scalar.semantic == mapped.semantic


def test_a_strategy_with_no_schedule_stores_null_rather_than_a_placeholder(
    tmp_path: Path,
) -> None:
    # The spec is explicit: absent means JSON null, and no path-derived
    # placeholder is invented for it.
    assert _resolve(tmp_path).parameter_schedule is None


def test_the_declarative_order_policy_is_part_of_execution_identity(tmp_path: Path) -> None:
    limit = _resolve(
        tmp_path,
        execution_orders={
            "order_type": "LIMIT",
            "time_in_force": "GTC",
            "timeout_seconds": 60,
        },
    )

    assert limit.execution != _resolve(tmp_path).execution
    assert limit.semantic != _resolve(tmp_path).semantic


def test_a_strategy_order_override_is_part_of_its_own_execution_identity(tmp_path: Path) -> None:
    limit = _resolve(
        tmp_path,
        strategy_execution_orders={
            "order_type": "LIMIT",
            "time_in_force": "GTC",
            "timeout_seconds": 60,
        },
    )

    assert limit.execution != _resolve(tmp_path).execution
    assert limit.semantic != _resolve(tmp_path).semantic


def test_the_documents_schedule_is_attested_instead_of_a_class_default(tmp_path: Path) -> None:
    scheduled = _resolve(
        tmp_path,
        parameter_schedule=[
            {
                "start": "2026-09-01T00:00:00Z",
                "end": "2026-09-02T00:00:00Z",
                "params": {"lookback": 30},
            }
        ],
    )

    assert scheduled.parameter_schedule is not None
    assert scheduled.semantic != _resolve(tmp_path).semantic


#: What the strategy and config above resolve to, written down. Not a summary
#: of the implementation: a change to any hashing rule -- the domain string, a
#: key name, what a component covers, the serialization -- changes these, and
#: every lock ever generated stops matching the release it was generated for.
#: So this is the test that says such a change is a breaking one.
#: 2026-09-22: refresh after b9a47bd changed the attested IStrategy source.
#: The parent source reproduces the old values; hashing rules, config, schedule,
#: data and execution fingerprints are unchanged.
#: Q15 portfolio callbacks change inherited source/semantic identity only.
#: Q15 cycle admission callback: source/semantic change; all other fields match 1994f684.
#: ScheduleEffect is part of IStrategy's attested source. The new Annotated
#: resolver changes the strategy contract, so source/semantic digests change;
#: config, schedule, data, and execution components remain the same.
#: warmup_bars retired from IStrategy (and from the pinned strategy above): the
#: attested source changes, so source/semantic digests change; the rest match.
#: Checkpoint hooks retired from IStrategy: source/semantic change; the rest match.
#: 2026-10-16: get_capital contract source changes source/semantic identity only;
#: base ac1f89c2 probe confirms config/schedule/data/execution components unchanged.
_GOLDEN = {
    "semantic_fingerprint": "e1050e04221a9238641832bd0515c4e09adff29f1f45ac0540eb01f5a5791903",
    "strategy_source_fingerprint": (
        "33d8338536bdcaac1f16e57347e990e9ff2f4b3ad6bde5ae8f6e77a3fa83206d"
    ),
    "strategy_config_fingerprint": (
        "f9ada28c9792822c0d2066338deff0f4dfa8ec7f5d9e107e5a6242a2e6eed5ff"
    ),
    "parameter_schedule_fingerprint": None,
    "data_fingerprint": "9fee6d7381695b60cdf08e504a9c274e60fc70253e9365d21d0f5638c5725b85",
    "execution_fingerprint": "a99764dc7b8710acf0de7a4cd2688effdce69c9bff2ea0279775bbc64a72ed54",
}


def test_the_hashing_rules_are_pinned_rather_than_merely_implemented(
    tmp_path: Path,
) -> None:
    """A release fingerprint is a contract, and this is where it is kept.

    Every check above is a comparison between two runs of the same code, which
    holds just as well if the rule underneath both of them changed. This one
    does not: it says what the rule *is*. Updating these numbers is announcing
    that every lock in existence has to be regenerated.
    """

    assert _resolve(tmp_path).as_lock_fields() == _GOLDEN

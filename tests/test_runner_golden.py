"""Byte-level golden for the single-instrument, single-strategy runner path.

Generalizing the runner (multiple instruments, multiple strategies, injected
strategy parameters, portfolio margin) touches the same loop the existing narrow
path runs through, and every one of those axes can change results. This module
pins the exact published artifact bytes of representative narrow runs so a
regression in the pre-existing path fails here rather than in whichever
behavioral test happens to overlap it.

The digest covers every serialized artifact file, so a change in the manifest,
the trade stream, or the equity stream all land on the same assertion. Update an
expected digest only together with an explicit, reviewed divergence.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from _toy_backtest import build_inputs, entry_and_exit_strategy


def _short_entry_and_exit_strategy(exit_on_prefix_length: int) -> str:
    """Mirror the long toy strategy on the short signal columns."""

    return (
        entry_and_exit_strategy(exit_on_prefix_length)
        .replace("enter_long", "enter_short")
        .replace("exit_long", "exit_short")
    )


_SIGNAL_CANDLE = {"open": 10, "high": 12, "low": 9, "close": 11}
_ENTRY_CANDLE = {"open": 11, "high": 13, "low": 10.5, "close": 12}
_EXIT_CANDLE = {"open": 12, "high": 13, "low": 11.5, "close": 12.5}
_FLAT_CANDLE = {"open": 10.2, "high": 10.4, "low": 10.1, "close": 10.3}

# Each case is a complete narrow run: one instrument, one strategy, no injected
# parameters. Together they cover the plain signal cycle plus the declarative
# execution features whose fills the generalized loop must keep identical.
_CASES: dict[str, dict[str, object]] = {
    "signal_entry_and_exit": {
        "candles": [_SIGNAL_CANDLE, _ENTRY_CANDLE, _EXIT_CANDLE, _FLAT_CANDLE],
        "exit_on_prefix_length": 2,
        "strategy_extra": {},
        "kwargs": {},
    },
    "stop_loss_and_take_profit": {
        "candles": [_SIGNAL_CANDLE, _ENTRY_CANDLE, _EXIT_CANDLE, _FLAT_CANDLE],
        "exit_on_prefix_length": 3,
        "strategy_extra": {"stop_loss_rate": 0.2, "take_profit_rate": 0.15},
        "kwargs": {},
    },
    "grid_ladder": {
        "candles": [
            _SIGNAL_CANDLE,
            _ENTRY_CANDLE,
            {"open": 10.2, "high": 10.4, "low": 9.85, "close": 10},
            _FLAT_CANDLE,
        ],
        "exit_on_prefix_length": 3,
        "strategy_extra": {"grid_step_rate": 0.1, "grid_levels": 2, "grid_stake_amount": 99},
        "kwargs": {},
    },
    "short_on_isolated_margin": {
        "candles": [_SIGNAL_CANDLE, _ENTRY_CANDLE, _EXIT_CANDLE, _FLAT_CANDLE],
        "exit_on_prefix_length": 3,
        "strategy_extra": {},
        "source_builder": _short_entry_and_exit_strategy,
        "kwargs": {
            "direction": "short_only",
            "margin_policy": "isolated",
            "leverage": 2,
            "naked_short": True,
            "maintenance_margin_rate": 0.01,
        },
    },
    "position_adjustment": {
        "candles": [
            _SIGNAL_CANDLE,
            _ENTRY_CANDLE,
            {"open": 9.5, "high": 10, "low": 9.2, "close": 9.6},
            _FLAT_CANDLE,
        ],
        "exit_on_prefix_length": 3,
        "strategy_extra": {
            "adjustment_trigger_rate": 0.1,
            # 95 at the 9.5 add reference is a whole number of quantity steps;
            # an add fill is not quantized the way a grid fill is.
            "adjustment_stake_amount": 95,
            "max_position_adjustments": 1,
        },
        "kwargs": {},
    },
}

# Generated from the pre-generalization runner; see the module docstring before
# changing any value here.
_EXPECTED_DIGESTS = {
    "signal_entry_and_exit": "e503c4240122f6d7359ddc7d1bb5ace43876d55e17e2af1e8e21c7bdca2384ee",
    "stop_loss_and_take_profit": "dedf1a668ddb6983230aba30bedab9ac35bfefbcaa1047cb8b82bceef532d42b",
    "grid_ladder": "7ba3204eff11d29477abb085a87b8f8cc6dbf323b95310cd92fe6aac8ab8c42c",
    "short_on_isolated_margin": "8adfce2e9d218f945a12386c337b7f0822e8e6d29c4305197912528e5d3759cf",
    "position_adjustment": "a9320c6ac5b672dd0b3e6ce78d900d1fc2afc38d4981acbc608ebb5327ba20ce",
}


def _run_case(tmp_path: Path, case: dict[str, object]):
    from ohlryn.backtest import run_backtest

    build_source = case.get("source_builder", entry_and_exit_strategy)
    return run_backtest(
        build_inputs(
            tmp_path,
            candles=case["candles"],
            strategy_source=build_source(case["exit_on_prefix_length"]),
            strategy_extra=case["strategy_extra"],
            **case["kwargs"],
        )
    )


def artifact_digest(artifact) -> str:
    """Hash every serialized artifact file, name and payload alike."""

    digest = hashlib.sha256()
    for name, payload in artifact.serialized_files().items():
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(payload)
        digest.update(b"\0")
    return digest.hexdigest()


@pytest.mark.parametrize("case_name", sorted(_CASES))
def test_narrow_runner_artifact_bytes_stay_golden(case_name: str, tmp_path: Path) -> None:
    result = _run_case(tmp_path, _CASES[case_name])

    assert artifact_digest(result.artifact) == _EXPECTED_DIGESTS[case_name]


def test_the_published_files_match_the_in_memory_artifact(tmp_path: Path) -> None:
    """The golden covers what actually lands on disk, not just the in-memory value."""

    result = _run_case(tmp_path, _CASES["signal_entry_and_exit"])

    published = {
        "manifest.json": (result.artifact_path / "manifest.json").read_bytes(),
        "data/trades.jsonl": (result.artifact_path / "data" / "trades.jsonl").read_bytes(),
        "data/equity.jsonl": (result.artifact_path / "data" / "equity.jsonl").read_bytes(),
    }

    assert published == dict(result.artifact.serialized_files())

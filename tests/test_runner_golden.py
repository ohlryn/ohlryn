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

# Re-baselined for reviewed changes, in each case only after verifying that no
# run behaved differently:
#
#   * the frame-wide indicator pass, which made the toy signals a function of row
#     position rather than of the received frame's length. That rewrote the
#     fixture's source text, and the manifest records a strategy fingerprint over
#     exactly that text, so the digest moves without any run behaving
#     differently. Nothing else in the manifest moved.
#   * a manifest that digests the parameter schedule a run read, which adds
#     one always-present field to every manifest.
#   * the cost and liquidation producers, which publish two datasets the run had
#     been reporting as unavailable. That changes the manifest descriptors and
#     the published file set by design.
#   * the risk observations below, which add keys to the trade and equity
#     records. `test_the_risk_observations_only_add_to_the_artifact` verifies
#     that claim rather than leaving it to a one-time manual check.
#
# See the module docstring before changing any value here.
_EXPECTED_DIGESTS = {
    "signal_entry_and_exit": "64a2e9436ce4373fc1bf635fd98fb29f2627b6a95d761b3ec035e55fe5edd788",
    "stop_loss_and_take_profit": "9e6d371aff93200daa8cdded0037dec3315a81b3c2f8caa75cd57c796f7b1cb9",
    "grid_ladder": "633eede80ebfdb0fb4cdf395b565441891bcdf5aad3a160d32299bda8fa8d920",
    "short_on_isolated_margin": "d479c31163bd82ecac40bde4af6f9a8f9ca1536d2a9fa9e3734d974e18f5d1f3",
    "position_adjustment": "0a3d70480abf37769aebfefd777fc86d9c39281b54f9ea4e7706fb22464a0299",
}

# The observations the runner started writing so that a report can measure
# intrabar and realized decline and risk per trade.
_RISK_OBSERVATIONS = frozenset(
    {
        "min_equity",
        "realized_equity",
        "initial_quantity",
        "initial_entry_price",
        "initial_stop_loss",
    }
)

# The same runs from before those observations existed. Deleting the new keys
# from a run must land back on exactly these bytes: that is what makes adding
# them an extension of the artifact rather than a change to the run it
# describes. Without this the digests above could absorb an unrelated
# behavioral drift, and the only evidence that they did not would be a
# one-time manual check.
_DIGESTS_WITHOUT_RISK_OBSERVATIONS = {
    "signal_entry_and_exit": "4ed48b62a87e909b48fd2259ebe3f2b1cf26fce06ea97ab9e57c14ea1d3b1cf6",
    "stop_loss_and_take_profit": "c963010aa34f5d0c2fa5c466212d80df542953c59ec05a8725e29cbe38efec39",
    "grid_ladder": "ed5b218ceafb24d7a9ed1d1958573b04a84ed4a153758a9378d9cfe37ea19ee1",
    "short_on_isolated_margin": "40922da03ffdb6df4fba5411555c1d33ef14b8567c0a58291a0f31840ae4a0b2",
    "position_adjustment": "a82415bfde023473f0ac61de046fee46d6b514f5a167096ff379f9aaf3d5fc70",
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


@pytest.mark.parametrize("case_name", sorted(_CASES))
def test_the_risk_observations_only_add_to_the_artifact(case_name: str, tmp_path: Path) -> None:
    """Removing the new observations reproduces the pre-existing bytes exactly."""

    from collections.abc import Mapping, Sequence
    from typing import Any

    from ohlryn.backtest import ArtifactDataset, RunArtifact

    def without_new_keys(
        records: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        return [
            {key: value for key, value in record.items() if key not in _RISK_OBSERVATIONS}
            for record in records
        ]

    artifact = _run_case(tmp_path, _CASES[case_name]).artifact
    # Republished from the stripped records so that the manifest's dataset
    # hashes and content fingerprint are recomputed rather than reused.
    stripped = RunArtifact(
        artifact.manifest,
        ArtifactDataset.present(without_new_keys(artifact.trades.records)),
        ArtifactDataset.present(without_new_keys(artifact.equity.records)),
        artifact.costs,
        artifact.liquidations,
    )

    assert artifact_digest(stripped) == _DIGESTS_WITHOUT_RISK_OBSERVATIONS[case_name]


def test_the_published_files_match_the_in_memory_artifact(tmp_path: Path) -> None:
    """The golden covers what actually lands on disk, not just the in-memory value."""

    result = _run_case(tmp_path, _CASES["signal_entry_and_exit"])

    published = {
        "manifest.json": (result.artifact_path / "manifest.json").read_bytes(),
        **{
            f"data/{name}.jsonl": (result.artifact_path / "data" / f"{name}.jsonl").read_bytes()
            for name in ("trades", "equity", "costs", "liquidations")
        },
    }

    assert published == dict(result.artifact.serialized_files())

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
    "signal_entry_and_exit": "152e06b480159c48c95d81ec1473865b2ac82b6335f967cc0a02facad443ade5",
    "stop_loss_and_take_profit": "94b8889708e18fdc4abb6e6377c2abe9480b63e66ae21112c48da3bb1c5e1124",
    "grid_ladder": "c99f1d5492b6716e9edbecd25f3a8159df9275705e7a1fed3b409252c45e574e",
    "short_on_isolated_margin": "f3f62608b77c2b88e785ba16d2464c471b90a6a2e04d81237006dc9573031ad0",
    "position_adjustment": "32f64c9fea57c9aa193f511e3327a458a1d8a6f698b801eddbbea195cc407b73",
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
    "signal_entry_and_exit": "284ae90c0466318382e5d4325d20cb7fde18a872ad14ff11cee50225f3c37898",
    "stop_loss_and_take_profit": "d53ea47c369901f21486e3048543dc98973e469da3ea821efa7a9cbb83d676d2",
    "grid_ladder": "bb818e88aa8461a45ac34c4ceef9cba1497f07af8fd57937733c014e24ff907d",
    "short_on_isolated_margin": "b302df1f834605101cdb063ec8f7f399a31dba990fdffc404a133d6b0a0c53ae",
    "position_adjustment": "d115991576b880c652d21d632968305bc5eb78d715e391124142ae1f33b4ea18",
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

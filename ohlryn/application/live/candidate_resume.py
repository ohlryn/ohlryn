"""Check that each strategy's resume ends as its full run.

A reference refresh resumes from the previous one's checkpoint and publishes
what it ran, with nothing rerun to check it. The checkpoint pins the inputs,
not what the strategies computed from them: an indicator that remembers more
than the strategy's declared history reaches a different value when resumed,
and its trades can follow. This is where that is caught: each strategy runs
full on the given data, also checkpointing a day before the end, and a resume
from there must reproduce the full run exactly. ``build-candidate`` does not
run it; a strategy project's tests do, on fixed data, when its code changes.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

#: How far before the end the full run also checkpoints. A day holds every
#: strategy's hourly or finer bars, and a daily strategy's last one.
RESUME_CHECK_LEAD = timedelta(days=1)


def check_candidate_resume(config: Path, *, data_dir: Path) -> list[dict]:
    """Each strategy's outcome; raises ``ValueError`` naming one that differs.

    A strategy that makes no checkpoint (its own state moves while running) is
    reported as ``skipped`` with the reason: a refresh does not resume it from
    one either. One that checkpoints its end but not a day before it fails.
    Each strategy runs on its own, as its reference refreshes.
    """

    from ohlryn.backtest.allocation.run import is_allocation_document
    from ohlryn.config import parse_jsonc

    document = parse_jsonc(config.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError(f"{config} is not a bot document")
    if is_allocation_document(document):
        # The allocation engine makes no checkpoint to resume from.
        return []
    outcomes = []
    for strategy_id in [entry["id"] for entry in document["strategies"]]:
        full = _run(config, data_dir, strategy_id, intermediate_checkpoint_lead=RESUME_CHECK_LEAD)
        if full.checkpoint is None:
            outcomes.append(
                {"strategy_id": strategy_id, "status": "skipped", "reason": full.reason}
            )
            continue
        if full.intermediate_checkpoint is None:
            # Its references resume from the end checkpoint, so it cannot pass
            # unchecked. The engine logs why the earlier one was not made.
            raise ValueError(
                f"{strategy_id}: checkpointed its end but not a day before it, "
                "so its resume cannot be checked"
            )
        resumed = _run(
            config,
            data_dir,
            strategy_id,
            checkpoint=full.intermediate_checkpoint,
            expected_generation_id="candidate",
        )
        if resumed.mode != "resume":
            raise ValueError(f"{strategy_id}: resume did not restore: {resumed.reason}")
        differs = _difference(full, resumed)
        if differs:
            raise ValueError(
                f"{strategy_id}: a resume a day before the end does not reproduce the full run "
                f"({differs}): an indicator reads more history than its required_history_bars, "
                "or a rounding that depends on where it started reaches its trades"
            )
        outcomes.append(
            {
                "strategy_id": strategy_id,
                "status": "matched",
                "resume_active_events": resumed.active_events,
            }
        )
    return outcomes


def _run(config: Path, data_dir: Path, strategy_id: str, **kwargs):
    from ohlryn.backtest.engine.assembly import build_engine
    from ohlryn.config import load_backtest_spec_files

    spec = load_backtest_spec_files([config], strategy_ids=[strategy_id], data_dir=data_dir)
    engine = build_engine(spec, config_root=config.parent.resolve(), data_dir=data_dir)
    return engine.run_checkpointed(
        producer_fingerprint="candidate", generation_id="candidate", **kwargs
    )


def _difference(full, resumed) -> str | None:
    if [t.to_dict() for t in full.trades] != [t.to_dict() for t in resumed.trades]:
        return "trades differ"
    if not full.equity.equals(resumed.equity):
        return "equity differs"
    if (full.checkpoint is None) != (resumed.checkpoint is None) or (
        full.checkpoint is not None and full.checkpoint.to_dict() != resumed.checkpoint.to_dict()
    ):
        return "continuation state differs"
    return None


__all__ = ["RESUME_CHECK_LEAD", "check_candidate_resume"]

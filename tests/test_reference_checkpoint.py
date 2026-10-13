"""Checkpoint publication, the resume-disable safety latch, and the weekly
full-vs-resume parity audit.

The real engine call (``run_checkpointed`` -> ``build_engine(...).
run_checkpointed(...)``) is monkeypatched at the module level -- these tests
are about the branching around that call (does a policy latch actually
disable resume, does an audit mismatch actually persist the latch before
publishing, does generation retention actually keep only the last two), not
about the engine itself, which is not Q4's own code. This mirrors Vector's
own ``tests/scripts/test_reference_resume.py`` scenarios; the engine there
was real because their test also had a full tiny strategy/candle fixture
already lying around for other tests. That fixture does not exist yet here,
so the collaborator is faked at exactly the boundary this module owns.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

import ohlryn.application.reference.checkpoint as checkpoint_module
from ohlryn.application.reference.checkpoint import (
    ReferenceExecution,
    checkpoint_path,
    execute_reference,
    publish_generation,
)

NOW = datetime(2026, 9, 21, 12, 0, tzinfo=UTC)
_PREV_GENERATION = "0" * 32


def _atomic_write(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, default=str))


def _write_previous_checkpoint(reference_path: Path, *, audit_due: bool = False) -> dict:
    """A ``current`` artifact whose named checkpoint generation actually exists
    on disk -- ``execute_reference`` reads that file for real, so a test that
    wants it to see a real, available checkpoint has to put one there.

    ``audit_due=False`` (the default) keeps ``last_full_audit_at`` recent, so
    a resumed result is returned as-is -- tests about the resume-disable
    latch itself want that, not a second audit rebuild layered on top.
    """

    path = checkpoint_path(reference_path, _PREV_GENERATION)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"generation_id": _PREV_GENERATION}))
    return {
        "refresh": {
            "generation_id": _PREV_GENERATION,
            "checkpoint_available": True,
            "last_full_audit_at": ("2000-01-01T00:00:00+00:00" if audit_due else NOW.isoformat()),
        }
    }


def _producer(fingerprint: str = "p" * 64) -> dict:
    return {"fingerprint": fingerprint}


def _fake_run_checkpointed(execution: ReferenceExecution):
    def _run(
        spec,
        *,
        config_root,
        data_dir,
        producer,
        generation,
        checkpoint=None,
        expected_generation=None,
        source_gaps=None,
    ):
        return ReferenceExecution(
            trades=execution.trades,
            equity=execution.equity,
            mdd=execution.mdd,
            checkpoint=execution.checkpoint,
            generation=generation,
            state=execution.state,
            reason=execution.reason,
        )

    return _run


def test_execute_reference_resumes_when_no_policy_latch_is_present(tmp_path, monkeypatch) -> None:
    reference_path = tmp_path / "flat.ref.json"
    monkeypatch.setattr(
        checkpoint_module,
        "run_checkpointed",
        _fake_run_checkpointed(
            ReferenceExecution(
                trades=[],
                equity=[],
                mdd=0.0,
                checkpoint={"generation_id": "g"},
                state="RESUME_SUCCESS",
            )
        ),
    )

    result = execute_reference(
        spec=object(),
        config_root=tmp_path,
        data_dir=tmp_path,
        producer=_producer(),
        current=_write_previous_checkpoint(reference_path),
        reference_path=reference_path,
        reason="RESUME_DUE",
        moment=NOW,
        write=_atomic_write,
    )

    assert result.state == "RESUME_SUCCESS"
    # Only a FULL_SUCCESS gets the plan's own reason stamped on; a resumed
    # result keeps whatever reason the underlying engine result reported.
    assert result.reason == "fresh"


def test_previous_checkpoint_decoded_history_is_released_before_execution(tmp_path, monkeypatch):
    import gc
    import weakref

    reference_path = tmp_path / "flat.ref.json"
    current = _write_previous_checkpoint(reference_path)
    decoded = []
    original_loads = json.loads

    class ObservedCheckpoint(dict):
        pass

    def loads(value, *args, **kwargs):
        document = original_loads(value, *args, **kwargs)
        if isinstance(document, dict) and document.get("generation_id") == _PREV_GENERATION:
            document = ObservedCheckpoint(document)
            decoded.append(weakref.ref(document))
        return document

    def run(spec, **kwargs):
        gc.collect()
        assert decoded and all(ref() is None for ref in decoded)
        checkpoint = kwargs["checkpoint"]
        saved = checkpoint.to_dict() if hasattr(checkpoint, "to_dict") else checkpoint
        assert saved == {"generation_id": _PREV_GENERATION}
        return ReferenceExecution(
            [], [], 0.0, generation=kwargs["generation"], state="RESUME_SUCCESS"
        )

    monkeypatch.setattr(json, "loads", loads)
    monkeypatch.setattr(checkpoint_module, "run_checkpointed", run)
    result = execute_reference(
        object(),
        config_root=tmp_path,
        data_dir=tmp_path,
        producer=_producer(),
        current=current,
        reference_path=reference_path,
        reason="RESUME_DUE",
        moment=NOW,
        write=_atomic_write,
    )
    assert result.state == "RESUME_SUCCESS"


@pytest.mark.parametrize("contents, error", [("[1, 2]", "ValueError"), ("{bad", "JSONDecodeError")])
def test_invalid_checkpoint_file_keeps_its_unavailable_reason(
    tmp_path, monkeypatch, contents, error
):
    reference_path = tmp_path / "flat.ref.json"
    current = _write_previous_checkpoint(reference_path)
    checkpoint_path(reference_path, _PREV_GENERATION).write_text(contents)

    def run(spec, **kwargs):
        assert kwargs["checkpoint"] is None
        return ReferenceExecution([], [], 0.0, generation=kwargs["generation"])

    monkeypatch.setattr(checkpoint_module, "run_checkpointed", run)
    result = execute_reference(
        object(),
        config_root=tmp_path,
        data_dir=tmp_path,
        producer=_producer(),
        current=current,
        reference_path=reference_path,
        reason="RESUME_DUE",
        moment=NOW,
        write=_atomic_write,
    )
    assert result.state == "FALLBACK_FULL_SUCCESS"
    assert result.reason == f"checkpoint_unavailable:{error}"


def test_a_saved_resume_disable_policy_forces_the_disabled_reason(tmp_path, monkeypatch) -> None:
    reference_path = tmp_path / "flat.ref.json"
    policy_path = tmp_path / "flat.resume-policy.json"
    producer = _producer("p" * 64)
    policy_path.write_text(
        json.dumps({"producer_fingerprint": producer["fingerprint"], "reason": "parity_mismatch"})
    )
    monkeypatch.setattr(
        checkpoint_module,
        "run_checkpointed",
        _fake_run_checkpointed(
            ReferenceExecution(trades=[], equity=[], mdd=0.0, state="RESUME_SUCCESS")
        ),
    )

    result = execute_reference(
        spec=object(),
        config_root=tmp_path,
        data_dir=tmp_path,
        producer=producer,
        current=_write_previous_checkpoint(reference_path),
        reference_path=reference_path,
        reason="RESUME_DUE",
        moment=NOW,
        write=_atomic_write,
    )

    assert result.reason == "resume_disabled:parity_mismatch"


def test_an_unreadable_policy_file_disables_resume_rather_than_silently_allowing_it(
    tmp_path, monkeypatch
) -> None:
    reference_path = tmp_path / "flat.ref.json"
    policy_path = tmp_path / "flat.resume-policy.json"
    policy_path.write_text("not json")
    monkeypatch.setattr(
        checkpoint_module,
        "run_checkpointed",
        _fake_run_checkpointed(
            ReferenceExecution(trades=[], equity=[], mdd=0.0, state="RESUME_SUCCESS")
        ),
    )

    result = execute_reference(
        spec=object(),
        config_root=tmp_path,
        data_dir=tmp_path,
        producer=_producer(),
        current=_write_previous_checkpoint(reference_path),
        reference_path=reference_path,
        reason="RESUME_DUE",
        moment=NOW,
        write=_atomic_write,
    )

    assert result.reason == "resume_disabled:policy_invalid"


def test_weekly_audit_mismatch_persists_the_latch_before_publishing(tmp_path, monkeypatch) -> None:
    """The safety-critical ordering: if the audit's full rebuild disagrees with
    the resumed result, the resume-disable policy must be written -- and must
    be written before ``execute_reference`` returns -- so a crash right after
    still leaves future runs disabled rather than silently trusting resume."""

    reference_path = tmp_path / "flat.ref.json"
    producer = _producer()
    calls = iter(
        [
            ReferenceExecution(trades=[{"id": 1}], equity=[], mdd=1.0, state="RESUME_SUCCESS"),
            ReferenceExecution(trades=[{"id": 2}], equity=[], mdd=2.0, state="FULL_SUCCESS"),
        ]
    )

    def fake_run(
        spec,
        *,
        config_root,
        data_dir,
        producer,
        generation,
        checkpoint=None,
        expected_generation=None,
        source_gaps=None,
    ):
        execution = next(calls)
        execution.generation = generation
        return execution

    monkeypatch.setattr(checkpoint_module, "run_checkpointed", fake_run)
    written: dict[Path, dict] = {}

    def write(path: Path, document: dict) -> None:
        written[path] = document
        _atomic_write(path, document)

    result = execute_reference(
        spec=object(),
        config_root=tmp_path,
        data_dir=tmp_path,
        producer=producer,
        current=_write_previous_checkpoint(reference_path, audit_due=True),
        reference_path=reference_path,
        reason="AUDIT_DUE",
        moment=NOW,
        write=write,
    )

    assert result.state == "AUDIT_MISMATCH_FULL"
    assert result.audit["matched"] is False
    policy_path = tmp_path / "flat.resume-policy.json"
    assert policy_path in written
    assert written[policy_path]["producer_fingerprint"] == producer["fingerprint"]


def test_weekly_audit_match_does_not_touch_the_policy_file(tmp_path, monkeypatch) -> None:
    reference_path = tmp_path / "flat.ref.json"
    producer = _producer()
    gaps = {("BNX/USDT:USDT", "1d"): ((NOW, NOW),)}
    asked = []

    def fake_run(
        spec,
        *,
        config_root,
        data_dir,
        producer,
        generation,
        checkpoint=None,
        expected_generation=None,
        source_gaps=None,
    ):
        asked.append(source_gaps)
        execution = ReferenceExecution(
            trades=[{"id": 1}], equity=[], mdd=1.0, state="RESUME_SUCCESS"
        )
        execution.generation = generation
        return execution

    monkeypatch.setattr(checkpoint_module, "run_checkpointed", fake_run)

    result = execute_reference(
        spec=object(),
        config_root=tmp_path,
        data_dir=tmp_path,
        producer=producer,
        current=_write_previous_checkpoint(reference_path, audit_due=True),
        reference_path=reference_path,
        reason="AUDIT_DUE",
        moment=NOW,
        write=_atomic_write,
        source_gaps=gaps,
    )

    assert result.state == "AUDIT_SUCCESS"
    assert result.audit["matched"] is True
    assert not (tmp_path / "flat.resume-policy.json").exists()
    # The full run it is compared with steps over the venue's holes as well,
    # or it would leave no continuation to compare.
    assert asked == [gaps, gaps]


def test_publish_generation_retains_only_the_last_two_checkpoints(tmp_path) -> None:
    reference_path = tmp_path / "flat.ref.json"
    written: dict[Path, dict] = {}

    def write(path: Path, document: dict) -> None:
        written[path] = document
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(document, default=str))

    current = None
    generations = []
    for index in range(3):
        generation = f"{index:032x}"
        result = ReferenceExecution(
            trades=[],
            equity=[],
            mdd=0.0,
            checkpoint={"generation_id": generation},
            generation=generation,
        )
        artifact = {"refresh": {}}
        publish_generation(reference_path, artifact, result, current, write=write)
        current = artifact
        generations.append(generation)

    retained = current["refresh"]["checkpoint_generations"]
    assert retained == [generations[2], generations[1]]
    checkpoints_dir = reference_path.with_name("flat.checkpoints")
    remaining = {path.stem for path in checkpoints_dir.glob("*.json")}
    assert remaining == set(retained)


def test_publish_generation_refuses_a_checkpoint_for_the_wrong_generation(tmp_path) -> None:
    reference_path = tmp_path / "flat.ref.json"
    result = ReferenceExecution(
        trades=[], equity=[], mdd=0.0, checkpoint={"generation_id": "a" * 32}, generation="b" * 32
    )

    with pytest.raises(ValueError, match="publication_generation_mismatch"):
        publish_generation(reference_path, {"refresh": {}}, result, None, write=_atomic_write)

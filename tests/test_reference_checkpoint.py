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
        capture_checkpoint=True,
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
        capture_checkpoint=True,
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
        capture_checkpoint=True,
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


def test_weekly_audit_releases_resumed_histories_before_full(tmp_path, monkeypatch):
    import gc
    import weakref

    class History(list):
        pass

    previous = []
    calls = 0

    def run(spec, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            gc.collect()
            assert all(ref() is None for ref in previous)
        result = ReferenceExecution(
            History([{"cost": 1.0}]),
            History([{"equity": 123.0}]),
            0.5,
            checkpoint={"generation_id": kwargs["generation"], "state": {"costs": [1.0]}},
            generation=kwargs["generation"],
            state="RESUME_SUCCESS" if calls == 1 else "FULL_SUCCESS",
        )
        if calls == 1:
            previous.extend(
                [weakref.ref(result), weakref.ref(result.trades), weakref.ref(result.equity)]
            )
        return result

    monkeypatch.setattr(checkpoint_module, "run_checkpointed", run)
    reference = tmp_path / "audit.ref.json"
    result = execute_reference(
        object(),
        config_root=tmp_path,
        data_dir=tmp_path,
        producer=_producer(),
        current=_write_previous_checkpoint(reference, audit_due=True),
        reference_path=reference,
        reason="AUDIT_DUE",
        moment=NOW,
        write=_atomic_write,
    )
    assert calls == 2
    assert result.state == "AUDIT_SUCCESS"
    assert result.audit["matched"] is True


@pytest.mark.parametrize("invalidation", ["producer", "cohort", "disabled", "unsupported", "flat"])
def test_refresh_does_not_read_an_inapplicable_checkpoint(tmp_path, monkeypatch, invalidation):
    reference = tmp_path / "unused.ref.json"
    current = _write_previous_checkpoint(reference)
    reason = {"producer": "FULL_PRODUCER_MISMATCH", "cohort": "FALLBACK_COHORT_REVISION"}.get(
        invalidation, "RESUME_DUE"
    )
    if invalidation == "disabled":
        _atomic_write(
            reference.with_name("unused.resume-policy.json"),
            {"producer_fingerprint": _producer()["fingerprint"]},
        )
    if invalidation == "unsupported":
        current["refresh"]["checkpoint_available"] = False

    def read(path, checkpoint_format=None):
        pytest.fail("inapplicable checkpoint was read")

    def run(spec, **kwargs):
        return ReferenceExecution([], [], 0.0, generation=kwargs["generation"])

    monkeypatch.setattr(checkpoint_module, "_read_checkpoint", read)
    monkeypatch.setattr(checkpoint_module, "run_checkpointed", run)
    monkeypatch.setattr(checkpoint_module, "run_flat_restart", run)
    result = execute_reference(
        object(),
        config_root=tmp_path,
        data_dir=tmp_path,
        producer=_producer(),
        current=current,
        reference_path=reference,
        reason=reason,
        moment=NOW,
        write=_atomic_write,
        flat_restart=object() if invalidation == "flat" else None,
    )
    assert result.checkpoint is None


@pytest.mark.parametrize("field", ["trades", "equity", "mdd", "checkpoint"])
def test_weekly_audit_detects_each_performance_and_continuation_difference(
    tmp_path, monkeypatch, field
):
    calls = 0

    def run(spec, **kwargs):
        nonlocal calls
        calls += 1
        result = ReferenceExecution(
            [{"cost": 1.0, "label": "한글"}],
            [{"equity": 100.0}],
            1.0,
            checkpoint={"state": {"costs": [1.0]}, "generation_id": kwargs["generation"]},
            generation=kwargs["generation"],
            state="RESUME_SUCCESS" if calls == 1 else "FULL_SUCCESS",
        )
        if calls == 2:
            if field == "mdd":
                result.mdd = 2.0
            else:
                getattr(result, field).clear()
        return result

    monkeypatch.setattr(checkpoint_module, "run_checkpointed", run)
    reference = tmp_path / "mismatch.ref.json"
    result = execute_reference(
        object(),
        config_root=tmp_path,
        data_dir=tmp_path,
        producer=_producer(),
        current=_write_previous_checkpoint(reference, audit_due=True),
        reference_path=reference,
        reason="AUDIT_DUE",
        moment=NOW,
        write=_atomic_write,
    )
    assert result.state == "AUDIT_MISMATCH_FULL"
    assert result.audit["matched"] is False
    assert reference.with_name("mismatch.resume-policy.json").is_file()
    assert result.checkpoint is None


@pytest.mark.parametrize("reason", ["RESUME_DUE", "FALLBACK_COHORT_REVISION"])
def test_resume_disabled_refresh_does_not_publish_an_unused_checkpoint(
    tmp_path, monkeypatch, reason
):
    reference = tmp_path / "disabled.ref.json"
    current = _write_previous_checkpoint(reference)
    _atomic_write(
        reference.with_name("disabled.resume-policy.json"),
        {"producer_fingerprint": _producer()["fingerprint"]},
    )

    def run(spec, **kwargs):
        return ReferenceExecution(
            [],
            [],
            0.0,
            generation=kwargs["generation"],
            checkpoint={"generation_id": kwargs["generation"]},
        )

    monkeypatch.setattr(checkpoint_module, "run_checkpointed", run)
    result = execute_reference(
        object(),
        config_root=tmp_path,
        data_dir=tmp_path,
        producer=_producer(),
        current=current,
        reference_path=reference,
        reason=reason,
        moment=NOW,
        write=_atomic_write,
    )
    artifact = {"refresh": {"generation_id": result.generation}}
    publish_generation(reference, artifact, result, current, write=_atomic_write)
    assert reference.is_file()
    assert not checkpoint_path(reference, result.generation).exists()


@pytest.mark.parametrize("interrupted", ["checkpoint", "reference"])
def test_publication_interruption_preserves_previous_success(tmp_path, interrupted):
    reference = tmp_path / "atomic.ref.json"
    current = _write_previous_checkpoint(reference)
    current["refresh"]["checkpoint_generations"] = [_PREV_GENERATION]
    _atomic_write(reference, current)
    generation = "1" * 32
    result = ReferenceExecution(
        [], [], 0.0, generation=generation, checkpoint={"generation_id": generation}
    )
    artifact = {"refresh": {"generation_id": generation}}

    def write(path, document):
        if path == (
            reference if interrupted == "reference" else checkpoint_path(reference, generation)
        ):
            raise OSError("interrupted publication")
        _atomic_write(path, document)

    with pytest.raises(OSError, match="interrupted publication"):
        publish_generation(reference, artifact, result, current, write=write)
    assert json.loads(reference.read_text()) == current
    assert checkpoint_path(reference, _PREV_GENERATION).exists()


def test_binary_generation_publishes_without_a_checkpoint_dict_projection(tmp_path, monkeypatch):
    from _engine_backtest import _build
    from test_backtest_checkpoint import ResumableBuyer

    from ohlryn.application.reference.producer import _atomic_checkpoint, atomic_json
    from ohlryn.backtest.engine import assembly
    from ohlryn.backtest.engine.checkpoint import _PackedBacktestCheckpoint

    monkeypatch.setattr(
        assembly,
        "build_engine",
        lambda *a, **k: _build(ResumableBuyer, [100.0, 101.0, 102.0, 103.0]),
    )
    original_projection = _PackedBacktestCheckpoint.to_dict

    def project(checkpoint):
        pytest.fail("publication decoded the checkpoint into a dict")

    monkeypatch.setattr(_PackedBacktestCheckpoint, "to_dict", project)
    result = checkpoint_module.run_checkpointed(
        object(), config_root=tmp_path, data_dir=tmp_path, producer="p", generation="a" * 32
    )
    reference = tmp_path / "packed.ref.json"
    artifact = {"refresh": {"generation_id": result.generation}}
    publish_generation(
        reference, artifact, result, None, write=atomic_json, write_checkpoint=_atomic_checkpoint
    )
    binary = checkpoint_path(reference, result.generation).with_suffix(".bin")
    assert binary.exists()
    assert not checkpoint_path(reference, result.generation).exists()
    assert json.loads(reference.read_text())["refresh"]["generation_id"] == result.generation
    monkeypatch.setattr(_PackedBacktestCheckpoint, "to_dict", original_projection)
    saved = _PackedBacktestCheckpoint._from_bytes(binary.read_bytes()).to_dict()
    assert result.checkpoint == saved  # Existing public dict projection is still supported.
    result.checkpoint["state"].clear()
    assert result.checkpoint["state"] == {}  # And retains its mutable dict semantics.


@pytest.mark.parametrize("interrupted", ["checkpoint", "reference"])
def test_streamed_publication_interruption_preserves_previous_success(
    tmp_path, monkeypatch, interrupted
):
    from _engine_backtest import _build
    from test_backtest_checkpoint import ResumableBuyer

    from ohlryn.application.reference.producer import _atomic_checkpoint, atomic_json
    from ohlryn.backtest.engine import assembly
    from ohlryn.backtest.engine.checkpoint import _PackedBacktestCheckpoint

    monkeypatch.setattr(
        assembly,
        "build_engine",
        lambda *a, **k: _build(ResumableBuyer, [100.0, 101.0, 102.0, 103.0]),
    )
    reference = tmp_path / "atomic.ref.json"

    def run(generation):
        return checkpoint_module.run_checkpointed(
            object(),
            config_root=tmp_path,
            data_dir=tmp_path,
            producer="p",
            generation=generation,
        )

    previous = run("a" * 32)
    current = {"refresh": {"generation_id": previous.generation}}
    publish_generation(
        reference, current, previous, None, write=atomic_json, write_checkpoint=_atomic_checkpoint
    )
    new = run("b" * 32)

    def partial(checkpoint, stream):
        stream.write(b"partial checkpoint")
        raise OSError("interrupted checkpoint")

    if interrupted == "checkpoint":
        monkeypatch.setattr(_PackedBacktestCheckpoint, "_write", partial)

    def write(path, document):
        if path == reference:
            raise OSError("interrupted reference")
        atomic_json(path, document)

    with pytest.raises(OSError, match="interrupted"):
        publish_generation(
            reference,
            {"refresh": {"generation_id": new.generation}},
            new,
            current,
            write=write if interrupted == "reference" else atomic_json,
            write_checkpoint=_atomic_checkpoint,
        )
    assert json.loads(reference.read_text()) == current
    restored = checkpoint_module._read_checkpoint(
        checkpoint_path(reference, previous.generation), "msgpack_v2"
    )
    assert restored.to_dict() == previous.checkpoint
    if interrupted == "checkpoint":
        assert not checkpoint_path(reference, new.generation).with_suffix(".bin").exists()


@pytest.mark.parametrize("corruption", [None, "truncated", "payload", "header"])
@pytest.mark.parametrize("version", [1, 2])
def test_binary_generation_resumes_or_safely_falls_back(tmp_path, monkeypatch, corruption, version):
    from _engine_backtest import _build
    from test_backtest_checkpoint import ResumableBuyer

    from ohlryn.application.reference.producer import _atomic_checkpoint, atomic_json
    from ohlryn.backtest.engine import assembly

    monkeypatch.setattr(
        assembly,
        "build_engine",
        lambda *a, **k: _build(ResumableBuyer, [100.0, 101.0, 102.0, 103.0]),
    )
    prefix = checkpoint_module.run_checkpointed(
        object(), config_root=tmp_path, data_dir=tmp_path, producer="p", generation="a" * 32
    )
    reference = tmp_path / "continuation.ref.json"
    artifact = {
        "refresh": {
            "generation_id": prefix.generation,
            "checkpoint_available": True,
            "last_full_audit_at": NOW.isoformat(),
        }
    }
    publish_generation(
        reference, artifact, prefix, None, write=atomic_json, write_checkpoint=_atomic_checkpoint
    )
    binary = checkpoint_path(reference, prefix.generation).with_suffix(".bin")
    if version == 1:
        from ohlryn.backtest.engine.checkpoint_storage import pack_document, write_document

        with binary.open("wb") as stream:
            write_document(stream, pack_document(prefix.checkpoint), prefix.generation)
        artifact["refresh"]["checkpoint_format"] = "msgpack_v1"
        atomic_json(reference, artifact)
    else:
        assert artifact["refresh"]["checkpoint_format"] == "msgpack_v2"
    if corruption:
        contents = binary.read_bytes()
        if corruption == "truncated":
            contents = contents[:20]
        elif corruption == "payload":
            contents = contents[:-1] + bytes([contents[-1] ^ 1])
        else:
            contents = b"X" + contents[1:]
        binary.write_bytes(contents)
    monkeypatch.setattr(
        assembly,
        "build_engine",
        lambda *a, **k: _build(ResumableBuyer, [100.0, 101.0, 102.0, 103.0, 104.0, 105.0]),
    )
    result = execute_reference(
        object(),
        config_root=tmp_path,
        data_dir=tmp_path,
        producer={"fingerprint": "p"},
        current=artifact,
        reference_path=reference,
        reason="RESUME_DUE",
        moment=NOW,
        write=atomic_json,
    )
    assert result.state == ("FALLBACK_FULL_SUCCESS" if corruption else "RESUME_SUCCESS")
    if corruption:
        assert result.reason == "checkpoint_unavailable:ValueError"
    assert json.loads(reference.read_text()) == artifact


def test_flat_audit_keeps_a_supported_full_checkpoint_for_the_next_refresh(tmp_path, monkeypatch):
    def flat(restart, **kwargs):
        return ReferenceExecution(
            [],
            [],
            0.0,
            state="FLAT_RESUME_SUCCESS",
            generation=kwargs["generation"],
            flat_point={"at": 1},
        )

    def full(spec, *, capture_checkpoint=True, **kwargs):
        return ReferenceExecution(
            [],
            [],
            0.0,
            generation=kwargs["generation"],
            flat_point={"at": 1},
            checkpoint={"generation_id": kwargs["generation"]} if capture_checkpoint else None,
        )

    monkeypatch.setattr(checkpoint_module, "run_flat_restart", flat)
    monkeypatch.setattr(checkpoint_module, "run_checkpointed", full)
    result = execute_reference(
        object(),
        config_root=tmp_path,
        data_dir=tmp_path,
        producer=_producer(),
        current={"refresh": {"checkpoint_available": False, "last_full_audit_at": NOW.isoformat()}},
        reference_path=tmp_path / "flat.ref.json",
        reason="FULL_DUE",
        moment=NOW,
        write=_atomic_write,
        flat_restart=object(),
    )
    assert result.state == "AUDIT_SUCCESS"
    assert result.checkpoint is not None


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_generation_format_switch_reads_the_new_public_checkpoint(
    tmp_path, monkeypatch, cleanup_fails
):
    from _engine_backtest import _build
    from test_backtest_checkpoint import ResumableBuyer

    from ohlryn.application.reference.producer import _atomic_checkpoint, atomic_json
    from ohlryn.backtest.engine import assembly

    monkeypatch.setattr(
        assembly,
        "build_engine",
        lambda *a, **k: _build(ResumableBuyer, [100.0, 101.0, 102.0, 103.0]),
    )
    result = checkpoint_module.run_checkpointed(
        object(), config_root=tmp_path, data_dir=tmp_path, producer="p", generation="a" * 32
    )
    reference = tmp_path / "switch.ref.json"
    first = {"refresh": {"generation_id": result.generation}}
    publish_generation(
        reference, first, result, None, write=atomic_json, write_checkpoint=_atomic_checkpoint
    )
    binary = checkpoint_path(reference, result.generation).with_suffix(".bin")
    result.checkpoint["state"] = {"updated": True}
    if cleanup_fails:
        unlink = Path.unlink

        def fail(path, *args, **kwargs):
            if path == binary:
                raise OSError("retention deferred")
            return unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", fail)
    second = {"refresh": {"generation_id": result.generation}}
    publish_generation(reference, second, result, first, write=atomic_json)
    marker = json.loads(reference.read_text())
    assert marker["refresh"]["checkpoint_format"] == "json_v1"
    restored = checkpoint_module._read_checkpoint(
        checkpoint_path(reference, result.generation), marker["refresh"]["checkpoint_format"]
    )
    assert restored.to_dict()["state"] == {"updated": True}
    if not cleanup_fails:
        assert not binary.exists()

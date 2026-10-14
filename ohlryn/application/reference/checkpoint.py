"""Generation publication and weekly audits over Ohlryn's own checkpoint contract.

Ported from Vector's ``scripts/reference_checkpoint.py``. The only change from
that source is where the trade-MDD/equity-curve projection comes from: Vector
imported it from ``vector_backtester.simulator``; here it comes from
``ohlryn.application.reference.report_projection``, a thin projection over
Ohlryn's own canonical report machinery with nothing Vector-specific in it.
Every other rule -- the resume-disable latch, the weekly full-vs-resume parity
audit, generation retention -- is unchanged.

A strategy without its own checkpoint can still skip most of the replay: a
refresh restarts from the flat point the previous one recorded and keeps what
it published before it (``FlatRestart``). The same latch and weekly audit
govern it, and its first use is audited too.
"""

from __future__ import annotations

import copy
import gc
import json
import tempfile
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

__all__ = [
    "FlatRestart",
    "ReferenceExecution",
    "audit_due",
    "checkpoint_path",
    "execute_reference",
    "publish_generation",
    "refresh_metadata",
    "run_checkpointed",
    "run_flat_restart",
]


@dataclass
class ReferenceExecution:
    trades: list
    equity: list
    mdd: float | None
    checkpoint: dict | None = None
    generation: str = field(default_factory=lambda: uuid4().hex)
    state: str = "FULL_SUCCESS"
    reason: str = "fresh"
    active_events: int = 0
    warmup_events: int = 0
    warmup: tuple = ()
    engine_seconds: float = 0.0
    last_audit_at: str | None = None
    audit: dict | None = None
    flat_point: dict | None = None
    # The producer whose flat-point restarts have matched a full run once.
    flat_verified: str | None = None


class _PackedReferenceExecution(ReferenceExecution):
    """Preserve the dict checkpoint API as an on-demand mutable projection."""

    def __eq__(self, other):
        if type(other) not in {ReferenceExecution, _PackedReferenceExecution}:
            return NotImplemented
        return tuple(getattr(self, f.name) for f in fields(ReferenceExecution)) == tuple(
            getattr(other, f.name) for f in fields(ReferenceExecution)
        )

    def __copy__(self):
        return ReferenceExecution(
            **{f.name: getattr(self, f.name) for f in fields(ReferenceExecution)}
        )

    def __deepcopy__(self, memo):
        result = self.__copy__()
        memo[id(self)] = result
        for f in fields(ReferenceExecution):
            setattr(result, f.name, copy.deepcopy(getattr(result, f.name), memo))
        return result

    @property
    def checkpoint(self):
        if self._packed_checkpoint is not None:
            self._checkpoint_document = self._packed_checkpoint.to_dict()
            self._packed_checkpoint = None
        return self._checkpoint_document

    @checkpoint.setter
    def checkpoint(self, document):
        self._checkpoint_document = document
        self._packed_checkpoint = None


def _checkpoint_payload(result):
    packed = getattr(result, "_packed_checkpoint", None)
    return packed if packed is not None else result.checkpoint


def checkpoint_available(result):
    return _checkpoint_payload(result) is not None


@dataclass(frozen=True)
class FlatRestart:
    """A refresh replayed from a recorded flat point rather than from the start.

    ``spec`` starts at the flat point with the equity there as its cash. What
    was published up to the flat point is kept as it is: ``trades`` and
    ``equity`` are exactly that prefix, and ``order_offset`` the last order
    number in it, which the restarted run's own numbering continues from.
    """

    spec: Any
    at: datetime
    point: dict
    trades: list
    equity: list
    order_offset: int


def checkpoint_path(reference_path: Path, generation: str) -> Path:
    if type(generation) is not str or UUID(generation).hex != generation:
        raise ValueError("invalid_generation")
    return (
        reference_path.with_name(reference_path.name.removesuffix(".ref.json") + ".checkpoints")
        / f"{generation}.json"
    )


def refresh_metadata(artifact: dict | None) -> dict:
    value = (artifact or {}).get("refresh")
    return value if isinstance(value, dict) else {}


def audit_due(artifact: dict | None, moment: datetime) -> bool:
    if artifact is None:
        return False
    value = refresh_metadata(artifact).get("last_full_audit_at")
    if value is None:
        return True
    try:
        previous = datetime.fromisoformat(value)
        return previous > moment or moment - previous >= timedelta(days=7)
    except (ValueError, TypeError):
        return True


def _read_checkpoint(path: Path, checkpoint_format=None):
    from ohlryn.backtest.engine import BacktestCheckpoint
    from ohlryn.backtest.engine.checkpoint import _PackedBacktestCheckpoint

    if checkpoint_format not in {None, "json_v1", "msgpack_v1", "msgpack_v2"}:
        raise ValueError("checkpoint_format")
    binary = path.with_suffix(".bin")
    if checkpoint_format in {"msgpack_v1", "msgpack_v2"} or (
        checkpoint_format is None and binary.exists()
    ):
        with binary.open("rb") as stream:
            checkpoint = _PackedBacktestCheckpoint._from_stream(stream)
        if checkpoint._generation != path.stem:
            raise ValueError("checkpoint_binary_generation")
        return checkpoint
    contents = path.read_text()
    if not isinstance(json.loads(contents), dict):
        raise ValueError("checkpoint_not_object")
    # The engine decodes the continuation when it needs it. Keeping a second
    # decoded trade/equity history here would retain it throughout a fallback.
    return BacktestCheckpoint(contents)


def run_checkpointed(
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
    from ohlryn.application.reference.report_projection import (
        calculate_trade_mdd,
        equity_curve_points,
    )
    from ohlryn.backtest.engine.assembly import build_engine

    result = build_engine(spec, config_root=config_root, data_dir=data_dir).run_checkpointed(
        producer_fingerprint=producer,
        generation_id=generation,
        checkpoint=checkpoint,
        expected_generation_id=expected_generation,
        source_gaps=source_gaps,
        capture_checkpoint=capture_checkpoint,
    )
    execution = _PackedReferenceExecution(
        trades=[trade.to_dict() for trade in result.trades],
        equity=equity_curve_points(result.equity),
        mdd=calculate_trade_mdd(result.equity)
        if result.equity is not None and len(result.equity)
        else None,
        checkpoint=None,
        generation=generation,
        state={
            "full": "FULL_SUCCESS",
            "resume": "RESUME_SUCCESS",
            "fallback_full": "FALLBACK_FULL_SUCCESS",
        }[result.mode],
        reason=result.reason,
        active_events=result.active_events,
        warmup_events=result.warmup_events,
        warmup=result.warmup,
        engine_seconds=result.elapsed_seconds,
        flat_point=result.flat_point,
    )
    execution._packed_checkpoint = result.checkpoint
    result = None
    gc.collect()
    return execution


def _renumbered(trade: dict, offset: int) -> dict:
    orders = [
        {
            **order,
            "order_id": str(int(order["order_id"]) + offset),
            "client_order_id": str(int(order["client_order_id"]) + offset),
        }
        for order in trade["orders"]
    ]
    return {**trade, "orders": orders}


def _instant(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC)


def run_flat_restart(
    restart: FlatRestart, *, config_root, data_dir, producer, generation, source_gaps=None
):
    """Replay from the flat point and append it to what was published before.

    The run loads its warmup before the flat point as any late-starting run
    does; whether that reaches what the indicators read is what the audit
    checks. The engine's own continuation is not kept -- it describes a run
    that began at the flat point, not the published one.
    """
    import pandas as pd

    from ohlryn.application.reference.report_projection import calculate_trade_mdd

    result = run_checkpointed(
        restart.spec,
        config_root=config_root,
        data_dir=data_dir,
        producer=producer,
        generation=generation,
        source_gaps=source_gaps,
        capture_checkpoint=False,
    )
    result.trades = [
        *restart.trades,
        *(_renumbered(trade, restart.order_offset) for trade in result.trades),
    ]
    result.equity = [
        *restart.equity,
        *(point for point in result.equity if _instant(point["timestamp"]) > restart.at),
    ]
    frame = pd.DataFrame(result.equity)
    result.mdd = calculate_trade_mdd(
        frame.set_index(pd.to_datetime(frame.pop("timestamp"), utc=True))
    )
    result.checkpoint = None
    result.flat_point = result.flat_point or restart.point
    result.state = "FLAT_RESUME_SUCCESS"
    result.reason = f"flat_point:{restart.point['timestamp']}"
    return result


def execute_reference(
    spec,
    *,
    config_root,
    data_dir,
    producer,
    current,
    reference_path,
    reason,
    moment,
    write,
    flat_restart=None,
    flat_fallback=None,
    source_gaps=None,
):
    generation = uuid4().hex
    checkpoint = None
    expected = None
    fallback = None
    policy_path = reference_path.with_name(
        reference_path.name.removesuffix(".ref.json") + ".resume-policy.json"
    )
    disabled = False
    disabled_reason = "resume_disabled:parity_mismatch"
    if policy_path.exists():
        try:
            policy = json.loads(policy_path.read_text())
            saved_producer = policy["producer_fingerprint"]
            if type(saved_producer) is not str or len(saved_producer) != 64:
                raise ValueError("invalid_policy_producer")
            disabled = saved_producer == producer["fingerprint"]
        except (OSError, ValueError, KeyError, TypeError):
            # An unreadable safety latch must not silently enable resume.
            disabled = True
            disabled_reason = "resume_disabled:policy_invalid"
    compatible = current is not None and reason in {
        "FULL_DUE",
        "FULL_INPUT_CHANGED",
        "RESUME_DUE",
        "RESUME_INPUT_CHANGED",
        "AUDIT_DUE",
    }
    if compatible and not disabled and flat_restart is None:
        expected = refresh_metadata(current).get("generation_id")
        if refresh_metadata(current).get("checkpoint_available") is not False:
            try:
                checkpoint = _read_checkpoint(
                    checkpoint_path(reference_path, expected),
                    refresh_metadata(current).get("checkpoint_format"),
                )
            except (OSError, ValueError, TypeError, AttributeError) as error:
                fallback = f"checkpoint_unavailable:{type(error).__name__}"
    # Every run below gets the venue's holes: the weekly audit compares the
    # resumed continuation with the full run's, which must be allowed one too.
    kwargs = {
        "config_root": config_root,
        "data_dir": data_dir,
        "producer": producer["fingerprint"],
        "generation": generation,
        "source_gaps": source_gaps,
    }
    if disabled:
        kwargs["capture_checkpoint"] = False
    if flat_restart is not None and not disabled:
        result = run_flat_restart(flat_restart, **kwargs)
    else:
        result = run_checkpointed(
            spec, **kwargs, checkpoint=checkpoint, expected_generation=expected
        )
    checkpoint = None
    if reason == "FALLBACK_COHORT_REVISION":
        fallback = "cohort_revision"
    if fallback:
        result.state, result.reason = "FALLBACK_FULL_SUCCESS", fallback
    elif disabled:
        result.reason = disabled_reason
    elif result.state == "FULL_SUCCESS" and flat_fallback:
        result.reason = flat_fallback
    elif result.state == "FULL_SUCCESS" and result.reason == "fresh":
        result.reason = reason
    if disabled:
        # Reason/state precedence is independent of whether this producer may
        # consume a continuation, including a cohort revision under its latch.
        result.checkpoint = None
    verified = refresh_metadata(current).get("flat_restart_verified") == producer["fingerprint"]
    result.flat_verified = producer["fingerprint"] if verified else None
    flat = result.state == "FLAT_RESUME_SUCCESS"
    result.last_audit_at = refresh_metadata(current).get("last_full_audit_at")
    if result.state not in {"RESUME_SUCCESS", "FLAT_RESUME_SUCCESS"}:
        result.last_audit_at = moment.isoformat()
    elif audit_due(current, moment) or (flat and not verified):
        # Preserve the exact canonical JSON on disk before allocating the full
        # run. Only small audit metrics survive from the resumed result.
        metrics = {
            "resume_active_events": result.active_events,
            "resume_warmup_events": result.warmup_events,
            "resume_seconds": result.engine_seconds,
        }
        flat_verified = result.flat_verified
        with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as parity_file:
            for chunk in _parity_chunks(result, flat):
                parity_file.write(chunk)
            result = None
            flat_restart = None
            gc.collect()
            full = run_checkpointed(spec, **kwargs)
            parity_file.seek(0)
            matched = _matches_parity(parity_file, full, flat)
        full.audit = {
            "matched": matched,
            **metrics,
            "full_active_events": full.active_events,
            "full_warmup_events": full.warmup_events,
            "full_seconds": full.engine_seconds,
        }
        full.engine_seconds += metrics["resume_seconds"]
        full.last_audit_at = moment.isoformat()
        full.state = "AUDIT_SUCCESS" if matched else "AUDIT_MISMATCH_FULL"
        full.reason = "weekly_parity_match" if matched else "weekly_parity_mismatch"
        full.flat_verified = flat_verified
        if flat:
            full.flat_verified = producer["fingerprint"] if matched else None
            if not verified:
                full.reason = (
                    "flat_point_first_parity_match"
                    if matched
                    else "flat_point_first_parity_mismatch"
                )
        if not matched:
            # Persist before publishing: a failed/crashed publish must not lose the latch.
            write(
                policy_path,
                {
                    "producer_fingerprint": producer["fingerprint"],
                    "disabled_at": moment.isoformat(),
                    "reason": "parity_mismatch",
                },
            )
            full.checkpoint = None
        result = full
    return result


def publish_generation(reference_path, artifact, result, current, *, write, write_checkpoint=None):
    """Checkpoint first; the reference is the sole successful-generation marker."""
    previous = refresh_metadata(current).get("checkpoint_generations", [])
    if not isinstance(previous, list):
        previous = []
    retained = []
    for generation in previous:
        try:
            checkpoint_path(reference_path, generation)
        except (ValueError, TypeError, AttributeError):
            continue
        retained.append(generation)
    payload = _checkpoint_payload(result)
    published_suffix = None
    if payload is not None:
        from ohlryn.backtest.engine.checkpoint import _PackedBacktestCheckpoint

        if isinstance(payload, _PackedBacktestCheckpoint) and write_checkpoint is not None:
            if payload._generation != result.generation:
                raise ValueError("publication_generation_mismatch")
            write_checkpoint(
                checkpoint_path(reference_path, result.generation).with_suffix(".bin"), payload
            )
            artifact["refresh"]["checkpoint_format"] = (
                "msgpack_v2" if payload._snapshot is not None else "msgpack_v1"
            )
            published_suffix = ".bin"
        else:
            document = result.checkpoint
            if document.get("generation_id") != result.generation:
                raise ValueError("publication_generation_mismatch")
            write(checkpoint_path(reference_path, result.generation), document)
            artifact["refresh"]["checkpoint_format"] = "json_v1"
            published_suffix = ".json"
        retained = [result.generation, *retained][:2]
    artifact["refresh"]["checkpoint_generations"] = retained
    write(reference_path, artifact)
    directory = checkpoint_path(reference_path, result.generation).parent
    for path in (*directory.glob("*.json"), *directory.glob("*.bin")):
        try:
            checkpoint_path(reference_path, path.stem)
        except (ValueError, TypeError, AttributeError):
            continue
        if path.stem not in retained or (
            path.stem == result.generation
            and published_suffix is not None
            and path.suffix != published_suffix
        ):
            try:
                path.unlink(missing_ok=True)
            except OSError as error:
                # The reference already committed; retention can be retried next success.
                print(f"checkpoint retention deferred: {path.name}: {error}", flush=True)


def _parity_document(value, flat):
    from ohlryn.backtest.engine import BacktestCheckpoint
    from ohlryn.backtest.engine.checkpoint import _PackedBacktestCheckpoint

    checkpoint = _checkpoint_payload(value) if not flat else None
    if isinstance(checkpoint, _PackedBacktestCheckpoint):
        checkpoint = checkpoint._document()
        # Derived integrity bytes are validated when read. The audit compares
        # all source values exactly, without rebuilding a legacy JSON checksum.
        checkpoint.pop("checksum", None)
    elif isinstance(checkpoint, BacktestCheckpoint):
        checkpoint = checkpoint.to_dict()
        checkpoint.pop("checksum", None)
    return [value.trades, value.equity, value.mdd, value.flat_point if flat else checkpoint]


def _matches_parity(stream, value, flat) -> bool:
    # Compare all characters, including continuation state, without hashes or
    # tolerances. Reading each encoded chunk also handles chunk boundaries.
    for chunk in _parity_chunks(value, flat):
        if stream.read(len(chunk)) != chunk:
            return False
    return stream.read(1) == ""


def _parity_chunks(value, flat):
    # json.dumps uses the C encoder. Python token generation makes large
    # audits slower; only the file writes/reads need bounded chunks here.
    contents = json.dumps(
        _parity_document(value, flat), sort_keys=True, default=str, allow_nan=False
    )
    for offset in range(0, len(contents), 65536):
        yield contents[offset : offset + 65536]

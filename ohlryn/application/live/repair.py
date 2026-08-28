"""Explicit, evidence-preserving repairs for known live checkpoint defects.

This is deliberately not a migration framework.  It recognizes one captured
legacy record and one definitive venue answer; every other shape is refused so
an operator must inspect new evidence instead of letting a broad rewrite guess.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from ohlryn.application.live.persistence import CHECKPOINT_FILE, RuntimeDirectory

KNOWN_BINANCE_SIGNATURE_REJECTION_CLIENT_ID = (
    "binance-doge-plumbing-canary:DOGE_USDT_USDT:el:1787868480"
)


@dataclass(frozen=True, slots=True)
class LegacyRepairReceipt:
    """Hashes and identity needed to verify one completed offline repair."""

    client_order_id: str
    before_sha256: str
    after_sha256: str
    backup_path: Path
    audit_path: Path


def repair_known_binance_signature_rejection(
    runtime_directory: Path,
    *,
    backup_path: Path,
    audit_path: Path,
    expected_checkpoint_sha256: str,
    reason: str,
) -> LegacyRepairReceipt:
    """Mark the single captured ``-1022`` legacy attempt as rejected.

    The runtime must be offline. The original bytes are copied to a new backup,
    and an audit document containing the definitive Binance evidence and both
    hashes is created before the checkpoint is atomically replaced. Existing
    backup or audit paths are never overwritten.
    """

    runtime = Path(runtime_directory)
    checkpoint_path = runtime / CHECKPOINT_FILE
    backup = Path(backup_path)
    audit = Path(audit_path)
    explanation = reason.strip()
    if not explanation:
        raise ValueError("legacy repair requires a non-empty audit reason")
    expected_hash = expected_checkpoint_sha256.strip().lower()
    if len(expected_hash) != 64 or any(
        character not in "0123456789abcdef" for character in expected_hash
    ):
        raise ValueError("legacy repair requires a lowercase SHA-256 checkpoint fingerprint")
    if not runtime.is_dir():
        raise ValueError(f"legacy repair runtime directory does not exist: {runtime}")
    _require_distinct_paths(checkpoint_path, backup, audit)
    if backup.exists():
        raise FileExistsError(f"legacy repair backup already exists: {backup}")
    if audit.exists():
        raise FileExistsError(f"legacy repair audit already exists: {audit}")

    with RuntimeDirectory(runtime).acquired():
        original = checkpoint_path.read_bytes()
        before_sha256 = hashlib.sha256(original).hexdigest()
        if before_sha256 != expected_hash:
            raise ValueError("legacy repair checkpoint hash does not match reviewed evidence")
        document = _decode_checkpoint(original)
        target = _known_rejected_attempt(document)
        repaired_at = datetime.now(UTC).isoformat()
        target["status"] = "rejected"
        target["updated_at"] = repaired_at
        document["revision"] += 1
        document["saved_at"] = repaired_at
        repaired = (json.dumps(document, indent=2, sort_keys=True) + "\n").encode()
        after_sha256 = hashlib.sha256(repaired).hexdigest()
        evidence: dict[str, Any] = {
            "schema_version": 1,
            "action": "repair_known_binance_signature_rejection",
            "status": "prepared",
            "client_order_id": KNOWN_BINANCE_SIGNATURE_REJECTION_CLIENT_ID,
            "evidence": {"venue": "binance", "code": -1022},
            "reason": explanation,
            "repaired_at": repaired_at,
            "checkpoint_path": str(checkpoint_path),
            "backup_path": str(backup),
            "before_sha256": before_sha256,
            "expected_before_sha256": expected_hash,
            "after_sha256": after_sha256,
        }

        _write_exclusive(backup, original)
        _write_exclusive(audit, _json_bytes(evidence))
        _atomic_replace(checkpoint_path, repaired)
        evidence["status"] = "completed"
        _atomic_replace(audit, _json_bytes(evidence))

    return LegacyRepairReceipt(
        client_order_id=KNOWN_BINANCE_SIGNATURE_REJECTION_CLIENT_ID,
        before_sha256=before_sha256,
        after_sha256=after_sha256,
        backup_path=backup,
        audit_path=audit,
    )


def _decode_checkpoint(payload: bytes) -> dict[str, Any]:
    try:
        document = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("legacy repair checkpoint is not valid UTF-8 JSON") from exc
    if not isinstance(document, dict) or document.get("version") != 1:
        raise ValueError("legacy repair requires a version 1 checkpoint")
    if type(document.get("revision")) is not int:
        raise ValueError("legacy repair checkpoint has no integer revision")
    if not isinstance(document.get("orders"), list):
        raise ValueError("legacy repair checkpoint has no orders list")
    return document


def _known_rejected_attempt(document: dict[str, Any]) -> dict[str, Any]:
    matches = [
        order
        for order in document["orders"]
        if isinstance(order, dict)
        and order.get("client_order_id") == KNOWN_BINANCE_SIGNATURE_REJECTION_CLIENT_ID
    ]
    if len(matches) != 1:
        raise ValueError("legacy repair requires exactly one known client order id")
    target = matches[0]
    if target.get("order_id") is not None:
        raise ValueError("legacy repair refuses an attempt with a venue order id")
    if target.get("status") != "cancel_pending":
        raise ValueError("legacy repair requires the captured cancel_pending status")
    fill_fields = (
        "cumulative_filled_quantity",
        "cumulative_filled_quote",
        "average_fill_price",
    )
    if any(
        isinstance(target.get(field), bool)
        or not isinstance(target.get(field), (int, float))
        or target[field] != 0
        for field in fill_fields
    ):
        raise ValueError("legacy repair requires zero fill evidence")
    return target


def _require_distinct_paths(checkpoint: Path, backup: Path, audit: Path) -> None:
    resolved = {path.resolve(strict=False) for path in (checkpoint, backup, audit)}
    if len(resolved) != 3:
        raise ValueError("checkpoint, backup, and audit paths must be distinct")


def _json_bytes(document: dict[str, Any]) -> bytes:
    return (json.dumps(document, indent=2, sort_keys=True) + "\n").encode()


def _write_exclusive(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "xb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    _sync_directory(path.parent)


def _atomic_replace(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
    try:
        with open(temporary, "xb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    _sync_directory(path.parent)


def _sync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    except OSError:  # pragma: no cover - not every filesystem supports it
        pass
    finally:
        os.close(descriptor)


__all__ = [
    "KNOWN_BINANCE_SIGNATURE_REJECTION_CLIENT_ID",
    "LegacyRepairReceipt",
    "repair_known_binance_signature_rejection",
]

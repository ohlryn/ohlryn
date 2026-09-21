"""Durable local record of what one deploy planned and actually ran."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from ohlryn.application.live.deploy import DeployManifest
from ohlryn.application.live.rollout import DeployPlan
from ohlryn.config import parse_jsonc


def _verified_runs(manifest: DeployManifest, name: str) -> dict[str, str]:
    bot = manifest.bot(name)
    runs: dict[str, str] = {}
    for source in (bot.config, bot.live):
        if source is None:
            continue
        document = parse_jsonc(source.read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            continue
        strategies = document.get("strategies")
        if not isinstance(strategies, list):
            continue
        for entry in strategies:
            if isinstance(entry, dict) and isinstance(entry.get("id"), str):
                run = entry.get("verified_run")
                if isinstance(run, str):
                    runs[entry["id"]] = run
    return runs


def create_deploy_receipt(
    directory: Path, manifest: DeployManifest, plan: DeployPlan
) -> tuple[Path, dict[str, Any]]:
    """Record a preview before any remote command can be executed."""

    identity = {
        "bot": plan.bot,
        "server": plan.server,
        "manifest": str(manifest.path.resolve()),
        "release": str(plan.release),
        "unit": plan.unit_name,
        "bundle_digest": plan.bundle.digest,
        "server_executable": manifest.servers[plan.server].executable,
        "unit_sha256": hashlib.sha256(plan.unit_text.encode()).hexdigest(),
        "environment_files": {
            entry.target.as_posix(): entry.sha256 for entry in plan.environment_files
        },
        "commands": [list(step.argv) for step in plan.steps],
    }
    plan_id = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    receipt = {
        "schema_version": 1,
        "plan_id": plan_id,
        "bot": plan.bot,
        "server": plan.server,
        "manifest": str(manifest.path.resolve()),
        "release": str(plan.release),
        "unit": plan.unit_name,
        "bundle_digest": plan.bundle.digest,
        "server_executable": manifest.servers[plan.server].executable,
        "bundle_files": {entry.relative.as_posix(): entry.sha256 for entry in plan.bundle.files},
        "environment_files": {
            entry.target.as_posix(): entry.sha256 for entry in plan.environment_files
        },
        "verified_runs": _verified_runs(manifest, plan.bot),
        "rollback_unit": f"/etc/systemd/system/{plan.unit_name}.before-{plan.bundle.digest}",
        "planned_steps": [step.label for step in plan.steps],
        "status": "planned",
        "created_at": datetime.now(UTC).isoformat(),
        "completed_steps": [],
    }
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    path = directory / f"{stamp}-{plan.bot}-{plan_id[:12]}-{uuid4().hex[:8]}.json"
    save_deploy_receipt(path, receipt)
    return path, receipt


def save_deploy_receipt(path: Path, receipt: dict[str, Any]) -> None:
    receipt["updated_at"] = datetime.now(UTC).isoformat()
    with tempfile.NamedTemporaryFile(
        mode="w", dir=path.parent, delete=False, encoding="utf-8"
    ) as stream:
        json.dump(receipt, stream, indent=2, sort_keys=True)
        stream.write("\n")
        temporary = Path(stream.name)
    try:
        os.chmod(temporary, 0o600)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)

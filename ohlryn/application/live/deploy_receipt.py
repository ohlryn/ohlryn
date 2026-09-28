"""Durable local record of what one deploy planned and actually ran."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

from ohlryn.application.live.deploy import DeployManifest, ServerSettings
from ohlryn.application.live.rollout import DeployPlan
from ohlryn.config import parse_jsonc
from ohlryn.deployment import local_store


def _verified_runs(
    manifest: DeployManifest, name: str, candidate_digest: str | None
) -> dict[str, str]:
    """Read verification pointers from the exact document being deployed."""

    bot = manifest.bot(name)
    if candidate_digest is not None:
        if bot.candidate_root is None:
            return {}
        try:
            candidate = local_store.read_candidate(bot.candidate_root, candidate_digest)
        except (OSError, UnicodeError, ValueError):
            # A rollback is intentionally driven by the remote registry and may
            # name a retained candidate no longer present on this workstation.
            return {}
        capsule_digest = candidate["capsule"]["digest"]
        source = (
            local_store.capsule_directory(bot.candidate_root, capsule_digest)
            / "payload"
            / bot.config.name
        )
    else:
        source = bot.config
    document = parse_jsonc(source.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        return {}
    strategies = document.get("strategies")
    if not isinstance(strategies, list):
        return {}
    runs: dict[str, str] = {}
    for entry in strategies:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            continue
        live = entry.get("live")
        run = live.get("verified_run") if isinstance(live, dict) else entry.get("verified_run")
        if isinstance(run, str):
            runs[entry["id"]] = run
        elif candidate_digest is not None and bot.server is not None:
            # A deployed unit names its candidate's own run through the
            # environment; record where that points on the host.
            from ohlryn.application.live.remote_materialize import verified_run_directory

            managed_root = manifest.server(bot.server).managed_root
            runs[entry["id"]] = verified_run_directory(managed_root, candidate_digest).as_posix()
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
        "candidate_digest": plan.candidate_digest,
        "server_executable": manifest.servers[plan.server].executable,
        "unit_sha256": hashlib.sha256(plan.unit_text.encode()).hexdigest(),
        "environment_files": {
            entry.target.as_posix(): entry.sha256 for entry in plan.environment_files
        },
        "commands": [list(step.argv) for step in plan.steps],
    }
    plan_id = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    receipt_id = uuid4().hex
    receipt = {
        "receipt_id": receipt_id,
        "plan_id": plan_id,
        "bot": plan.bot,
        "server": plan.server,
        "manifest": str(manifest.path.resolve()),
        "release": str(plan.release),
        "unit": plan.unit_name,
        "bundle_digest": plan.bundle.digest,
        "candidate_digest": plan.candidate_digest,
        "server_executable": manifest.servers[plan.server].executable,
        "bundle_files": {entry.relative.as_posix(): entry.sha256 for entry in plan.bundle.files},
        "environment_files": {
            entry.target.as_posix(): entry.sha256 for entry in plan.environment_files
        },
        "verified_runs": _verified_runs(manifest, plan.bot, plan.candidate_digest),
        "rollback_unit": f"/etc/systemd/system/{plan.unit_name}.before",
        "planned_steps": [step.label for step in plan.steps],
        "status": "planned",
        "created_at": datetime.now(UTC).isoformat(),
        "completed_steps": [],
    }
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    path = directory / f"{stamp}-{plan.bot}-{plan_id[:12]}-{receipt_id[:8]}.json"
    save_deploy_receipt(path, receipt)
    return path, receipt


def upload_deploy_receipt(server: ServerSettings, receipt: dict[str, Any]) -> PurePosixPath:
    """Atomically publish a terminal receipt on the server that owns the registry."""

    receipt_id = receipt.get("receipt_id")
    if not isinstance(receipt_id, str) or re.fullmatch(r"[0-9a-f]{32}", receipt_id) is None:
        raise ValueError("deploy receipt has an invalid receipt_id")
    directory = server.managed_root / "receipts"
    target = directory / f"{receipt_id}.json"
    temporary = directory / f".{receipt_id}.{uuid4().hex}.tmp"
    quoted_directory = shlex.quote(directory.as_posix())
    quoted_target = shlex.quote(target.as_posix())
    quoted_temporary = shlex.quote(temporary.as_posix())
    script = (
        f"umask 077; mkdir -p -- {quoted_directory}; "
        f"trap 'rm -f -- {quoted_temporary}' EXIT; "
        f"cat > {quoted_temporary}; mv -f -- {quoted_temporary} {quoted_target}; trap - EXIT"
    )
    payload = json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n"
    subprocess.run(
        ("ssh", server.host, script),
        input=payload,
        text=True,
        check=True,
        capture_output=True,
    )
    return target


def candidate_comparison(manifest: DeployManifest, plan: DeployPlan) -> list[str]:
    """Lines comparing this plan's candidate against the bot's last deployed one.

    "Last deployed" is read live from the target's own release registry (its
    ``active`` pointer), not a local receipt -- a receipt lives on whichever
    machine ran ``ohlryn deploy``, and a second operator (or the same one, on
    a different machine) deploying the same bot next would otherwise see no
    history at all and be told this is a first deploy when it is not. The
    registry is the one place "what is actually active on this bot" can never
    disagree with reality, since it is what activation itself just wrote.
    Called before this plan's own steps run, so the registry still reflects
    the PREVIOUS candidate -- the one this comparison is against.

    Silent (an empty list) whenever there is genuinely nothing to compare: a
    bundle deploy (no candidate at all), a first deploy (registry has no
    active entry yet), or a redeploy of the same candidate.

    A registry that cannot be read over ssh, or a previous digest that IS on
    record but can no longer be read from the local store (pruned, or
    ``candidate_root`` changed), is reported as an explicit "cannot compare"
    line rather than silence -- both are a real discontinuity in what can be
    shown, not "nothing changed".
    """

    if plan.candidate_digest is None:
        return []
    bot = manifest.bot(plan.bot)
    if bot.candidate_root is None:
        return []
    server = manifest.servers[bot.server or ""]

    from ohlryn.application.live.remote_materialize import read_remote_registry_entry

    try:
        entry = read_remote_registry_entry(server, server.managed_root, bot.name)
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        return [
            f"cannot compare: bots.{bot.name}'s remote registry could not be read over ssh: {exc}"
        ]
    if entry is None:
        return []
    active = entry.get("active")
    if active is None:
        return []
    previous_digest = active.get("candidate_digest")
    if previous_digest is None or previous_digest == plan.candidate_digest:
        return []

    from ohlryn.deployment import local_store

    try:
        previous = local_store.read_candidate(bot.candidate_root, previous_digest)
        current = local_store.read_candidate(bot.candidate_root, plan.candidate_digest)
    except ValueError:
        return [
            f"cannot compare: previous candidate {previous_digest[:12]} is not "
            f"readable under {bot.candidate_root}"
        ]

    # A deploy must never fail because this cosmetic comparison could not be
    # rendered -- a corrupt summary.json or an unexpected report shape
    # degrades to one line instead of aborting the whole command, and
    # aborting here would do it before the receipt is even written.
    try:
        return _render_comparison(bot.candidate_root, previous_digest, previous, current, plan)
    except (ValueError, KeyError, TypeError) as exc:
        return [f"comparison unavailable: {exc}"]


def _render_comparison(
    candidate_root: Path,
    previous_digest: str,
    previous: dict[str, Any],
    current: dict[str, Any],
    plan: DeployPlan,
) -> list[str]:
    from ohlryn.deployment import local_store

    lines = [f"comparing against previous candidate {previous_digest[:12]}"]
    previous_documents = previous["capsule"].get("documents", {})
    current_documents = current["capsule"].get("documents", {})
    for name in sorted({*previous_documents, *current_documents}):
        if name not in previous_documents:
            status = "added"
        elif name not in current_documents:
            status = "removed"
        elif previous_documents[name] == current_documents[name]:
            status = "unchanged"
        else:
            status = "changed"
        lines.append(f"document {name}: {status}")

    assert plan.candidate_digest is not None  # noqa: S101 - checked by the caller
    for label, digest in (("previous", previous_digest), ("new", plan.candidate_digest)):
        summary = local_store.read_run_summary(candidate_root, digest)
        lines.append(f"{label} candidate {digest[:12]} performance:")
        if summary is None:
            lines.append("  (no run summary published)")
            continue
        for report in summary.get("reports", []):
            for name, metric in sorted(report.get("metrics", {}).items()):
                if metric.get("state") == "present":
                    unit = f" {metric['unit']}" if metric.get("unit") else ""
                    lines.append(f"  {report['definition_id']}.{name}: {metric['value']}{unit}")
    return lines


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

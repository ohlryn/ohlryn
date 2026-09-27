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
    # For a candidate deploy, this still reads the manifest's local bot.config/
    # bot.live rather than the capsule's embedded documents -- a known gap: it
    # assumes the operator's local copies are byte-identical to what the
    # capsule embeds, which nothing here enforces.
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
        "candidate_digest": plan.candidate_digest,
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
        "candidate_digest": plan.candidate_digest,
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


def latest_receipt_for_bot(
    directory: Path, bot: str, *, status: str | None = None
) -> dict[str, Any] | None:
    """The most recently created receipt naming this bot, or ``None``.

    Read by ``created_at`` rather than by filename order alone -- the
    filename's leading timestamp already sorts this way, but the field is
    the actual fact and the filename is only where it happens to also live.
    Call this before writing today's receipt: a directory listing taken
    after would include the one just written.

    ``status``, when given, restricts the search to receipts that reached
    exactly that status -- e.g. ``"deployed"``, so a preview or a failed run
    (both of which also write a receipt) is skipped in favor of the actual
    most recent completed deploy, rather than this simply returning ``None``
    whenever the single latest receipt happens to be one of those.
    """

    if not directory.is_dir():
        return None
    receipts = []
    for path in directory.glob("*.json"):
        try:
            receipt = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            continue
        if not isinstance(receipt, dict) or receipt.get("bot") != bot:
            continue
        if status is not None and receipt.get("status") != status:
            continue
        receipts.append(receipt)
    if not receipts:
        return None
    return max(receipts, key=lambda receipt: receipt.get("created_at", ""))


def candidate_comparison(
    receipt_directory: Path, manifest: DeployManifest, plan: DeployPlan
) -> list[str]:
    """Lines comparing this plan's candidate against the bot's last deployed one.

    Silent (an empty list) whenever there is genuinely nothing to compare: a
    bundle deploy (no candidate at all), a first deploy (no prior receipt),
    or a redeploy of the same candidate. "Last deployed" means a receipt
    whose ``status`` actually reached ``"deployed"`` -- a preview (``status:
    "planned"``, written on every run including one without ``--yes``) or a
    failed run must never count as "previously deployed", or previewing
    candidate B then actually deploying C would compare C against its own
    still-``"planned"`` preview and print nothing.

    A previous digest that IS on record as deployed but can no longer be
    read from the store (pruned, or ``candidate_root`` changed) is reported
    as an explicit "cannot compare" line rather than silence -- that case is
    a real discontinuity in what can be shown, not "nothing changed".
    """

    if plan.candidate_digest is None:
        return []
    bot = manifest.bot(plan.bot)
    if bot.candidate_root is None:
        return []
    previous_receipt = latest_receipt_for_bot(receipt_directory, plan.bot, status="deployed")
    if previous_receipt is None:
        return []
    previous_digest = previous_receipt.get("candidate_digest")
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

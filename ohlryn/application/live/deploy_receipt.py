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
        "reapply": plan.reapply,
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


def candidate_comparison(
    manifest: DeployManifest, plan: DeployPlan, *, compact: bool = False
) -> list[str]:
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
        return _render_comparison(
            bot.candidate_root,
            bot.config.name,
            previous_digest,
            previous,
            current,
            plan,
            compact=compact,
        )
    except (OSError, UnicodeError, ValueError, KeyError, TypeError) as exc:
        return [f"comparison unavailable: {exc}"]


def candidate_review_lines(
    manifest: DeployManifest, plan: DeployPlan, *, verbose: bool = False
) -> list[str]:
    """Show the same candidate review in read-only plan and pre-apply preview."""
    lines = candidate_comparison(manifest, plan, compact=not verbose)
    if any(line.lower().startswith("new candidate ") for line in lines):
        return lines
    bot = manifest.bot(plan.bot)
    if bot.candidate_root is None or plan.candidate_digest is None:
        return lines
    lines.extend(
        candidate_performance_lines(
            bot.candidate_root,
            plan.candidate_digest,
            label="new" if verbose else "New",
            compact=not verbose,
        )
    )
    return lines


def _render_comparison(
    candidate_root: Path,
    config_document: str,
    previous_digest: str,
    previous: dict[str, Any],
    current: dict[str, Any],
    plan: DeployPlan,
    *,
    compact: bool = False,
) -> list[str]:
    from ohlryn.deployment import local_store

    assert plan.candidate_digest is not None  # noqa: S101 - caller checked it
    if compact:
        old_capsule, new_capsule = previous["capsule"], current["capsule"]
        old_engine = old_capsule["engine"]["git_ref"]
        new_engine = new_capsule["engine"]["git_ref"]
        lines = [f"Changes from active candidate {previous_digest[:12]}:"]
        lines.append(f"  Engine: {old_engine[:12]} -> {new_engine[:12]}")
        for label, title in (("source", "Strategy source"), ("dependencies", "Dependencies")):
            lines.append(f"  {title}: {_change(label, old_capsule, new_capsule)}")
        old_documents = old_capsule.get("documents", {})
        new_documents = new_capsule.get("documents", {})
        changed_documents = [
            name
            for name in sorted({*old_documents, *new_documents})
            if old_documents.get(name) != new_documents.get(name)
        ]
        lines.append(
            f"  Documents: {len(changed_documents)} changed"
            + (f" ({', '.join(changed_documents[:3])})" if changed_documents else "")
            + (f" and {len(changed_documents) - 3} more" if len(changed_documents) > 3 else "")
        )
        previous_summary = local_store.read_run_summary(candidate_root, previous_digest)
        current_summary = local_store.read_run_summary(candidate_root, plan.candidate_digest)
        old_period = previous_summary.get("period") if previous_summary else None
        new_period = current_summary.get("period") if current_summary else None
        if old_period is not None and new_period is not None and old_period != new_period:
            lines.append("Backtest periods differ; performance is not a like-for-like comparison.")
        for label, digest in (("Previous", previous_digest), ("New", plan.candidate_digest)):
            lines.extend(
                candidate_performance_lines(candidate_root, digest, label=label, compact=True)
            )
        return lines
    lines = [f"comparing against previous candidate {previous_digest[:12]}"]
    old_capsule, new_capsule = previous["capsule"], current["capsule"]
    old_engine, new_engine = old_capsule["engine"]["git_ref"], new_capsule["engine"]["git_ref"]
    lines.append(f"engine revision: {old_engine[:12]} -> {new_engine[:12]}")
    for label in ("source", "dependencies"):
        lines.append(f"{label}: {_change(label, old_capsule, new_capsule)}")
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
        if name == config_document and status == "changed":
            old_path = local_store.capsule_directory(candidate_root, old_capsule["digest"])
            new_path = local_store.capsule_directory(candidate_root, new_capsule["digest"])
            old_doc = parse_jsonc((old_path / "payload" / name).read_text(encoding="utf-8"))
            new_doc = parse_jsonc((new_path / "payload" / name).read_text(encoding="utf-8"))
            changed = _changed_fields(old_doc, new_doc)
            for field in changed[:40]:
                lines.append(f"  changed field: {field}")
            if len(changed) > 40:
                lines.append(f"  ({len(changed) - 40} more changed fields)")

    previous_summary = local_store.read_run_summary(candidate_root, previous_digest)
    current_summary = local_store.read_run_summary(candidate_root, plan.candidate_digest)
    previous_period = previous_summary.get("period") if previous_summary else None
    current_period = current_summary.get("period") if current_summary else None
    if (
        previous_period is not None
        and current_period is not None
        and previous_period != current_period
    ):
        lines.append(
            "backtest periods differ; performance is not a like-for-like strategy comparison"
        )

    for label, digest in (("previous", previous_digest), ("new", plan.candidate_digest)):
        lines.extend(candidate_performance_lines(candidate_root, digest, label=label))
    return lines


def _change(label: str, old_capsule: dict[str, Any], new_capsule: dict[str, Any]) -> str:
    """Whether one part of the capsule changed, in the words a reviewer needs.

    A capsule that only gained the bytecode marker locks the same packages; what
    changes is that the host installs its environment once more, compiled.
    """

    old, new = old_capsule.get(label), new_capsule.get(label)
    if old == new:
        return "unchanged"
    if label == "dependencies" and isinstance(old, dict) and isinstance(new, dict):
        if {k: v for k, v in old.items() if k != "bytecode"} == {
            k: v for k, v in new.items() if k != "bytecode"
        }:
            return "unchanged packages; environment installed once more with bytecode"
    return "changed"


def _changed_fields(previous: object, current: object, prefix: str = "") -> list[str]:
    """Name changed document fields without printing parameter or secret values."""

    if prefix.endswith("strategies") and isinstance(previous, list) and isinstance(current, list):
        if all(
            isinstance(item, dict) and isinstance(item.get("id"), str)
            for item in previous + current
        ):
            previous = {item["id"]: item for item in previous}
            current = {item["id"]: item for item in current}
    if isinstance(previous, dict) and isinstance(current, dict):
        changed: list[str] = []
        for name in sorted(previous.keys() | current.keys()):
            path = f"{prefix}.{name}" if prefix else name
            if name not in previous or name not in current:
                changed.append(path)
            else:
                changed.extend(_changed_fields(previous[name], current[name], path))
        return changed
    return [prefix] if previous != current else []


def candidate_performance_lines(
    root: Path, digest: str, *, label: str = "new", compact: bool = False
) -> list[str]:
    """The saved run's metrics and market-data identity for pre-apply review."""

    from ohlryn.deployment import local_store

    lines = [f"{label} candidate {digest[:12]}" + (":" if compact else " performance:")]
    try:
        candidate = local_store.read_candidate(root, digest)
    except (OSError, UnicodeError, ValueError):
        candidate = {}
    evidence = candidate.get("verification")
    if evidence is not None:
        execution = evidence["execution_capsule"]
        target = candidate["capsule"]
        check = evidence["target_check"]
        if compact:
            lines.append("  Verification: local backtest; server install and imports checked")
            lines.append("  Server full backtest: not performed; data and results may differ")
            for place, prepared in (
                ("Local", evidence["local_inputs"]),
                ("Server", check["inputs"]),
            ):
                lines.append(
                    f"  {place} data: {prepared['data_digest'][:12]} (prepared {prepared['as_of']})"
                )
            from ohlryn.application.live.operator_summary import data_relation_line

            lines.append(data_relation_line(evidence["local_inputs"], check["inputs"], indent="  "))
        else:
            lines.extend(
                [
                    f"  verification: {evidence['mode']}",
                    "  performance execution: local "
                    f"{execution['dependencies']['target']['sys_platform']} "
                    f"capsule {execution['digest'][:12]}",
                    f"  target capsule: {target['digest'][:12]}; "
                    f"{check['check']} checked {check['checked_at']}",
                    f"  common engine wheel: {target['engine']['wheel']['sha256'][:12]}; "
                    f"strategy source: {candidate['attestation']['source_fingerprint'][:12]}",
                    "  target full backtest: not performed; "
                    "local/server data and results may differ",
                ]
            )
            for place, prepared in (
                ("local", evidence["local_inputs"]),
                ("server", check["inputs"]),
            ):
                lines.append(
                    f"  {place} market data: {prepared['data_digest'][:12]} "
                    f"(prepared {prepared['as_of']})"
                )
    try:
        summary = local_store.read_run_summary(root, digest)
    except (OSError, UnicodeError, ValueError, TypeError):
        summary = None
    inputs = local_store.read_run_inputs(root, digest)
    if evidence is None and inputs is not None and isinstance(inputs.get("data_digest"), str):
        lines.append(
            f"  market data: {inputs['data_digest'][:12]} (run prepared {inputs.get('as_of', '?')})"
        )
    if not isinstance(summary, dict) or not isinstance(summary.get("reports"), list):
        lines.append("  (no run summary published)")
        return lines
    if compact:
        from ohlryn.application.live.operator_summary import compact_performance_lines

        lines.extend(compact_performance_lines(summary, indent="  "))
        return lines
    period = summary.get("period")
    if (
        isinstance(period, dict)
        and isinstance(period.get("start"), str)
        and isinstance(period.get("end"), str)
    ):
        lines.append(f"  period: {period['start']} .. {period['end']}")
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

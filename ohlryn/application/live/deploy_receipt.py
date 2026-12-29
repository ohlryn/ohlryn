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
from ohlryn.application.live.operator_summary import (
    NO_BACKTEST_CELL,
    NO_BACKTEST_LINE,
    count,
    data_needs_a_look,
    data_relation_line,
    full_performance_lines,
    moment,
    performance_table,
    period_bounds,
    server_data_sentence,
)
from ohlryn.application.live.rollout import DeployPlan
from ohlryn.config import parse_jsonc
from ohlryn.deployment import digest as source_digest
from ohlryn.deployment import is_capsule_only, local_store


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
        if is_capsule_only(candidate):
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


_BACKTEST_RECORD = {True: "ran", False: "none; sealed without a backtest", None: None}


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
        "verification_backtest": _BACKTEST_RECORD[plan.backtested],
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
    """Atomically publish a terminal receipt on the server that owns the registry.

    A runtime root no release was installed into stays empty: a receipt there would make
    the next first deploy refuse the root as unmanaged. The local receipt is kept.
    """

    receipt_id = receipt.get("receipt_id")
    if not isinstance(receipt_id, str) or re.fullmatch(r"[0-9a-f]{32}", receipt_id) is None:
        raise ValueError("deploy receipt has an invalid receipt_id")
    directory = server.managed_root / "receipts"
    target = directory / f"{receipt_id}.json"
    temporary = directory / f".{receipt_id}.{uuid4().hex}.tmp"
    quoted_directory = shlex.quote(directory.as_posix())
    quoted_target = shlex.quote(target.as_posix())
    quoted_temporary = shlex.quote(temporary.as_posix())
    adopted = shlex.quote((server.managed_root / ".owner.json").as_posix())
    script = (
        f"test -e {adopted} || exit 0; umask 077; mkdir -p -- {quoted_directory}; "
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


#: What rendering a review may raise from a stored record of an unexpected
#: shape; any of them degrades the review by one step instead of the deploy.
_RENDER_ERRORS = (OSError, UnicodeError, ValueError, KeyError, TypeError, AttributeError)


def candidate_review_lines(
    manifest: DeployManifest, plan: DeployPlan, *, verbose: bool = False
) -> list[str]:
    """The candidate review read-only plan and the pre-apply preview both show.

    The new candidate's verification backtest sits beside the active one's in
    one table, followed by why they differ and one note on what was verified.
    "Active" is read live from the target's own release registry (its
    ``active`` pointer), not a local receipt -- a receipt lives on whichever
    machine ran ``ohlryn deploy``, and a second operator (or the same one, on
    a different machine) deploying the same bot next would otherwise be told
    this is a first deploy when it is not. Called before this plan's own steps
    run, so the registry still names the PREVIOUS candidate.

    A first deploy, a bundle deploy and a redeploy of the active candidate
    have nothing to compare and show the new candidate alone. A registry that
    cannot be read, or an active candidate this store no longer holds, says
    "cannot compare" and then shows the new candidate alone -- a real
    discontinuity, not "nothing changed".

    A deploy must never fail because this review could not be rendered: a
    corrupt summary.json or an unexpected record shape drops one step -- the
    comparison to the new candidate alone, then to one line -- instead of
    aborting the command before its receipt is even written.
    """

    if plan.candidate_digest is None:
        return []
    bot = manifest.bot(plan.bot)
    if bot.candidate_root is None:
        return []
    root, document = bot.candidate_root, bot.config.name
    lines: list[str] = []
    previous = _active_candidate(manifest, plan)
    if isinstance(previous, str):
        lines.append(previous)
        previous = None
    try:
        current = local_store.read_candidate(root, plan.candidate_digest)
    except (OSError, UnicodeError, ValueError) as exc:
        return [*lines, f"review unavailable: {exc}"]
    if previous is not None:
        try:
            return lines + _render_review(
                root, document, plan.candidate_digest, current, previous, verbose=verbose
            )
        except _RENDER_ERRORS as exc:
            lines.append(f"comparison unavailable: {exc}")
    try:
        return lines + _render_review(
            root, document, plan.candidate_digest, current, None, verbose=verbose
        )
    except _RENDER_ERRORS as exc:
        return [*lines, f"review unavailable: {exc}"]


def _active_candidate(
    manifest: DeployManifest, plan: DeployPlan
) -> tuple[str, dict[str, Any]] | str | None:
    """The bot's active candidate to compare against, or why there is none to read.

    ``None`` when there is genuinely nothing to compare; a line saying why
    not when there is something, but it cannot be read.
    """

    bot = manifest.bot(plan.bot)
    assert bot.candidate_root is not None  # noqa: S101 - checked by the caller
    if bot.server is None:
        return None
    server = manifest.servers[bot.server]

    from ohlryn.application.live.remote_materialize import read_remote_registry_entry

    try:
        entry = read_remote_registry_entry(server, server.managed_root, bot.name)
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        return (
            f"cannot compare: bots.{bot.name}'s remote registry could not be read over ssh: {exc}"
        )
    active = entry.get("active") if entry is not None else None
    digest = active.get("candidate_digest") if active is not None else None
    if digest is None or digest == plan.candidate_digest:
        return None
    try:
        return digest, local_store.read_candidate(bot.candidate_root, digest)
    except (OSError, UnicodeError, ValueError):
        return (
            f"cannot compare: active candidate {digest[:12]} is not readable "
            f"under {bot.candidate_root}"
        )


def _render_review(
    root: Path,
    config_document: str,
    digest: str,
    current: dict[str, Any],
    previous: tuple[str, dict[str, Any]] | None,
    *,
    verbose: bool,
) -> list[str]:
    summary = local_store.read_run_summary(root, digest)
    if previous is None:
        if is_capsule_only(current):
            lines = [NO_BACKTEST_LINE]
        else:
            lines = ["Verification backtest (a check of this candidate, not a forecast):"]
            lines.extend(performance_table([(None, summary)]))
        lines.extend(_verification_lines(current))
        if verbose:
            lines.append("Details:")
            lines.extend(_candidate_details(root, digest, current, "New", summary))
        return lines

    previous_digest, previous_candidate = previous
    previous_summary = local_store.read_run_summary(root, previous_digest)
    old_period, new_period = period_bounds(previous_summary), period_bounds(summary)
    if is_capsule_only(current) and is_capsule_only(previous_candidate):
        title = "Verification backtests: none; both candidates were sealed without one"
    elif is_capsule_only(current) or is_capsule_only(previous_candidate):
        title = "Verification backtests -- only one candidate ran one, nothing to compare:"
    elif old_period is not None and new_period is not None and old_period != new_period:
        title = (
            "Verification backtests -- periods differ, NOT like-for-like (a check, not a forecast):"
        )
    else:
        title = "Verification backtests over the same period (a check, not a forecast):"
    lines = [title]
    if not (is_capsule_only(current) and is_capsule_only(previous_candidate)):
        lines.extend(
            performance_table(
                [
                    ("Active", _shown_summary(previous_candidate, previous_summary)),
                    ("New", _shown_summary(current, summary)),
                ]
            )
        )
    lines.append(f"Changes from active {previous_digest[:12]} to new {digest[:12]}:")
    old, new = previous_candidate["capsule"], current["capsule"]
    lines.extend(_engine_change(old["engine"]["git_ref"], new["engine"]["git_ref"], verbose))
    lines.extend(_source_change(old["source"], new["source"], verbose))
    lines.extend(_package_change(old["dependencies"], new["dependencies"], verbose))
    lines.extend(_document_changes(root, config_document, old, new, verbose))
    if old_period is not None and new_period is not None and old_period != new_period:
        lines.extend(_period_change(old_period, new_period))
    lines.extend(_verification_lines(current))
    if verbose:
        lines.append("Details:")
        lines.extend(
            _candidate_details(
                root, previous_digest, previous_candidate, "Active", previous_summary
            )
        )
        lines.extend(_candidate_details(root, digest, current, "New", summary))
    return lines


def _shown_summary(
    candidate: dict[str, Any], summary: dict[str, Any] | None
) -> dict[str, Any] | str | None:
    return NO_BACKTEST_CELL if is_capsule_only(candidate) else summary


#: How many of a change's items the default view names before "and N more".
_SHOWN = 3
_SHOWN_VERBOSE = 40


def _more(items: list[str], verbose: bool, indent: str = "    ") -> list[str]:
    shown = _SHOWN_VERBOSE if verbose else _SHOWN
    lines = [indent + item for item in items[:shown]]
    if len(items) > shown:
        hint = "" if verbose else " (--verbose lists more)"
        lines.append(f"{indent}and {count(len(items) - shown)} more{hint}")
    return lines


def engine_history(old: str, new: str) -> tuple[list[str], list[str]] | None:
    """Commit titles from ``old`` to ``new``, and back, in this CLI's own checkout.

    Read only from an editable install's Git checkout, never fetched: a
    checkout that does not hold both commits, or no checkout at all, is
    ``None`` and the review shows the two revisions alone.
    """

    from ohlryn.project_init import installed_editable_checkout

    checkout = installed_editable_checkout()
    if checkout is None:
        return None

    def titles(revisions: str) -> list[str] | None:
        try:
            completed = subprocess.run(
                ("git", "-C", str(checkout), "log", "--format=%s", revisions, "--"),
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return completed.stdout.splitlines() if completed.returncode == 0 else None

    forward = titles(f"{old}..{new}")
    backward = titles(f"{new}..{old}")
    return None if forward is None or backward is None else (forward, backward)


def _engine_change(old: str, new: str, verbose: bool) -> list[str]:
    if old == new:
        return [f"  Engine: unchanged ({old[:12]})"]
    head = f"  Engine: {old[:12]} -> {new[:12]}"
    history = engine_history(old, new)
    if history is None:
        return [head]
    forward, backward = history
    if forward:
        noun = "commit" if len(forward) == 1 else "commits"
        return [f"{head}, {count(len(forward))} {noun}, newest first:", *_more(forward, verbose)]
    if backward:
        return [f"{head}, an older engine ({count(len(backward))} commits back)"]
    return [head]


def _source_change(old: dict[str, Any], new: dict[str, Any], verbose: bool) -> list[str]:
    if old == new:
        return ["  Strategy source: unchanged"]
    refs = ""
    if old.get("kind") == new.get("kind") == "git" and old.get("git_ref") != new.get("git_ref"):
        refs = f" ({str(old.get('git_ref'))[:12]} -> {str(new.get('git_ref'))[:12]})"
    old_files, new_files = old.get("files"), new.get("files")
    if not isinstance(old_files, dict) or not isinstance(new_files, dict):
        return [f"  Strategy source: changed{refs}"]
    changed = []
    for name in sorted(old_files.keys() | new_files.keys()):
        if name not in old_files:
            changed.append(f"{name} (added)")
        elif name not in new_files:
            changed.append(f"{name} (removed)")
        elif old_files[name] != new_files[name]:
            changed.append(name)
    if not changed:
        return [f"  Strategy source: same files{refs}"]
    noun = "file" if len(changed) == 1 else "files"
    return [
        f"  Strategy source: {count(len(changed))} {noun} changed{refs}",
        *_more(changed, verbose),
    ]


def _package_change(old: dict[str, Any], new: dict[str, Any], verbose: bool) -> list[str]:
    def versions(dependencies: dict[str, Any]) -> dict[str, str]:
        packages = dependencies.get("packages")
        if not isinstance(packages, list):
            return {}
        return {
            str(package["name"]): str(package.get("version", "")).removeprefix("==")
            for package in packages
            if isinstance(package, dict) and "name" in package
        }

    if old == new:
        return ["  Packages: unchanged"]
    if {k: v for k, v in old.items() if k != "bytecode"} == {
        k: v for k, v in new.items() if k != "bytecode"
    }:
        # Only the bytecode marker differs: the same packages, run from the
        # other of the two environments one closure can have on a host.
        if new.get("bytecode"):
            return ["  Packages: unchanged; environment installed once more with bytecode"]
        return ["  Packages: unchanged; runs from the environment without bytecode"]
    before, after = versions(old), versions(new)
    changes = []
    for name in sorted(before.keys() | after.keys()):
        if name not in before:
            changes.append(f"{name} {after[name]} (added)")
        elif name not in after:
            changes.append(f"{name} (removed)")
        elif before[name] != after[name]:
            changes.append(f"{name} {before[name]} -> {after[name]}")
    if not changes:
        return ["  Packages: same versions (the dependency lock changed)"]
    noun = "package" if len(changes) == 1 else "packages"
    return [f"  Packages: {count(len(changes))} {noun} changed", *_more(changes, verbose)]


def _document_changes(
    root: Path, config_document: str, old: dict[str, Any], new: dict[str, Any], verbose: bool
) -> list[str]:
    old_documents, new_documents = old.get("documents", {}), new.get("documents", {})
    if config_document not in old_documents or config_document not in new_documents:
        state = "added" if config_document in new_documents else "removed"
        lines = [f"  Settings ({config_document}): {state}"]
    elif old_documents[config_document] == new_documents[config_document]:
        lines = [f"  Settings ({config_document}): unchanged"]
    else:
        before, after = (
            parse_jsonc(
                (
                    local_store.capsule_directory(root, capsule["digest"])
                    / "payload"
                    / config_document
                ).read_text(encoding="utf-8")
            )
            for capsule in (old, new)
        )
        fields = _changed_fields(before, after)
        noun = "field" if len(fields) == 1 else "fields"
        lines = [
            f"  Settings ({config_document}): {count(len(fields))} {noun} changed",
            *_more(fields, verbose),
        ]
    others = [
        name
        for name in sorted(old_documents.keys() | new_documents.keys())
        if name != config_document and old_documents.get(name) != new_documents.get(name)
    ]
    if others:
        lines.append(f"  Other documents changed: {', '.join(others)}")
    return lines


def _period_change(old: tuple[datetime, datetime], new: tuple[datetime, datetime]) -> list[str]:
    lines = ["  Backtest period changed:"]
    for name, before, after in (("start", old[0], new[0]), ("end", old[1], new[1])):
        if before == after:
            continue
        days = round(abs((after - before).total_seconds()) / 86400)
        direction = "earlier" if after < before else "later"
        amount = f"{count(days)} day{'' if days == 1 else 's'} {direction}" if days else direction
        lines.append(f"    {name:<5} {before:%Y-%m-%d} -> {after:%Y-%m-%d} ({amount})")
    return lines


def _verification_lines(candidate: dict[str, Any]) -> list[str]:
    """What the new candidate's evidence verified, said once."""

    evidence = candidate.get("verification")
    if evidence is None:
        return ["Verification: local backtest of this capsule; no server check recorded"]
    if is_capsule_only(candidate):
        return _capsule_only_lines(evidence)
    if "server_data" in evidence:
        return [
            "Verification: local backtest; no server backtest",
            f"  When built, {server_data_sentence(evidence['server_data'])}",
            "  apply installs and assembles this release on the server before the old bot stops",
        ]
    local, server = evidence["local_inputs"], evidence["target_check"]["inputs"]
    lines = [
        "Verification: local backtest; server install and imports checked; no server backtest",
        "  Server data is refreshed on its own, so it normally differs from the local data",
    ]
    if data_needs_a_look(local, server):
        lines.append(data_relation_line(local, server, indent="  "))
    return lines


def _capsule_only_lines(evidence: dict[str, Any]) -> list[str]:
    lines = ["Verification: no backtest; strategies assembled on local data when built"]
    if "server_data" in evidence:
        lines.append(f"  When built, {server_data_sentence(evidence['server_data'])}")
    return [
        *lines,
        "  Orders open only while the installed release matches this sealed candidate",
        "  apply installs and assembles this release on the server before the old bot stops",
    ]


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


def _candidate_details(
    root: Path,
    digest: str,
    candidate: dict[str, Any],
    label: str,
    summary: dict[str, Any] | None,
) -> list[str]:
    """One candidate's full digests, evidence, data fingerprints and every metric."""

    lines = [f"  {label} candidate {digest}"]
    evidence = candidate.get("verification")
    if evidence is not None:
        execution = evidence["execution_capsule"]
        target = candidate["capsule"]
        server_data = evidence.get("server_data")
        check = evidence.get("target_check")
        if check is not None:
            checked = f"{check['check']} checked {moment(check['checked_at'])}"
        elif server_data is not None:
            checked = f"server market data checked {moment(server_data['checked_at'])}"
        else:
            checked = "no server data"
        ran = "strategy assembly" if is_capsule_only(candidate) else "performance execution"
        lines.extend(
            [
                f"    verification: {evidence['mode']}",
                f"    {ran}: local "
                f"{execution['dependencies']['target']['sys_platform']} "
                f"capsule {execution['digest'][:12]}",
                f"    target capsule: {target['digest'][:12]}; {checked}",
                f"    common engine wheel: {target['engine']['wheel']['sha256'][:12]}; "
                f"strategy source: {source_digest(target['source'])[:12]}",
            ]
        )
        prepared_inputs = [("local", evidence["local_inputs"])]
        if check is not None:
            prepared_inputs.append(("server", check["inputs"]))
        for place, prepared in prepared_inputs:
            lines.append(
                f"    {place} market data: {prepared['data_digest'][:12]} "
                f"(prepared {moment(prepared['as_of'])})"
            )
        if server_data is not None:
            lines.append(f"    {server_data_sentence(server_data)}")
        elif check is not None:
            lines.append(
                data_relation_line(evidence["local_inputs"], check["inputs"], indent="    ")
            )
    else:
        inputs = local_store.read_run_inputs(root, digest)
        if inputs is not None and isinstance(inputs.get("data_digest"), str):
            prepared = moment(str(inputs.get("as_of", "?")))
            lines.append(f"    market data: {inputs['data_digest'][:12]} (prepared {prepared})")
    if is_capsule_only(candidate):
        lines.append("    no backtest ran; no performance figures")
    elif summary is None:
        lines.append("    (no run summary published)")
    else:
        lines.extend(full_performance_lines(summary, indent="    "))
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

"""Compare a candidate with what the deployed bot runs, and say when apply must refuse."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ohlryn.application.live.deploy import BotDeployment, ServerSettings
from ohlryn.application.live.rollout import UNIT_DIRECTORY, DeployPlan
from ohlryn.deployment import local_store, running, verify

_STARTED_STATES = frozenset({"active", "activating", "reloading"})
_DEPENDENCY_DECLARATION = "pyproject.toml"


@dataclass(frozen=True, slots=True)
class Change:
    part: str
    detail: str


def bot_now_line(running: bool | None) -> str:
    state = {True: "running", False: "not running", None: "unknown"}[running]
    return f"Bot now: {state}"


@dataclass(frozen=True, slots=True)
class BotComparison:
    running: bool | None
    changes: tuple[Change, ...]
    refusals: tuple[str, ...]

    def lines(self) -> list[str]:
        changes = [f"  {change.part}: {change.detail}" for change in self.changes]
        return [
            bot_now_line(self.running),
            "Changes from what it runs:" if changes else "Changes from what it runs: none",
            *changes,
            *(f"Apply will refuse: {reason}" for reason in self.refusals),
        ]


def read_running_bot(server: ServerSettings, unit_name: str) -> dict[str, Any]:
    return _read_on_server(server, unit_name)


def read_bot_health(
    server: ServerSettings, unit_name: str, since: datetime | None
) -> dict[str, Any]:
    window = () if since is None else (str(since.timestamp()),)
    return _read_on_server(server, unit_name, "health", *window)


def _read_on_server(server: ServerSettings, unit_name: str, *options: str) -> dict[str, Any]:
    source = Path(running.__file__).read_text(encoding="utf-8")
    argv = ("python3", "-I", "-c", source, (UNIT_DIRECTORY / unit_name).as_posix(), *options)
    completed = subprocess.run(
        ("ssh", server.host, shlex.join(argv)), check=False, capture_output=True, text=True
    )
    if completed.returncode != 0:
        said = (completed.stderr or "").strip().splitlines()
        raise ValueError(said[-1] if said else f"exit {completed.returncode}")
    report = json.loads(completed.stdout)
    if not isinstance(report, dict) or not {"state", "unit"} <= report.keys():
        raise ValueError("the server did not report the bot's state")
    return report


def unknown_bot(reason: str) -> BotComparison:
    return BotComparison(None, (Change("unknown", reason),), (reason,))


def compare_with_running(
    bot: BotDeployment,
    server: ServerSettings,
    plan: DeployPlan,
    *,
    active_candidate: str | None,
    start: bool,
    remove_strategies: bool,
) -> BotComparison:
    try:
        report = read_running_bot(server, plan.unit_name)
    except (OSError, ValueError) as exc:
        return unknown_bot(f"cannot read whether the bot runs: {exc}")
    state, unit = report["state"], report["unit"]
    is_running = state == "active"
    if unit is None and active_candidate is None and state not in _STARTED_STATES:
        return BotComparison(is_running, (Change("bot", "first deployment"),), ())
    refusals: list[str] = []
    blocked: str | None
    if state not in _STARTED_STATES and not start:
        refusals.append(f"the bot is stopped ({state}); pass --start to deploy and start it")
    changes = [] if is_running else [Change("service", f"the bot is {state}")]
    if unit is None:
        changes.append(Change("service", "its unit is not installed"))
        return BotComparison(is_running, tuple(changes), tuple(refusals))
    changes.extend(_service_changes(report, active_candidate))
    changes.extend(_setting_changes(bot, plan, report))
    try:
        release_changes, removed = _release_changes(bot, plan, report)
    except ValueError as exc:
        changes.append(Change("unknown", str(exc)))
        blocked = f"{exc}, so a removed strategy would go unnoticed"
    else:
        changes.extend(release_changes)
        blocked = f"the new settings drop {', '.join(removed)}" if removed else None
    if blocked is not None and not remove_strategies:
        refusals.append(f"{blocked}; pass --remove-strategies to deploy anyway")
    return BotComparison(is_running, tuple(changes), tuple(refusals))


def compare_installed_content(
    bot: BotDeployment, server: ServerSettings, plan: DeployPlan
) -> tuple[tuple[Change, ...], str | None]:
    """The known differences in content, and why the rest could not be compared."""

    report = read_running_bot(server, plan.unit_name)
    if report["unit"] is None:
        raise ValueError("the bot's service is no longer installed")
    changes = _setting_changes(bot, plan, report)
    try:
        release_changes, _removed = _release_changes(bot, plan, report)
    except ValueError as exc:
        return tuple(changes), str(exc)
    return (*changes, *release_changes), None


def _service_changes(report: dict[str, Any], active_candidate: str | None) -> list[Change]:
    changes = []
    if not report.get("process_runs_unit"):
        changes.append(Change("service", "the process has not run the installed unit"))
    if active_candidate is None or f"/verified/{active_candidate}" not in report["unit"]:
        changes.append(Change("service", "the installed unit is not the registered candidate's"))
    return changes


def _setting_changes(bot: BotDeployment, plan: DeployPlan, report: dict[str, Any]) -> list[Change]:
    changes = []
    if _without_release(report["unit"]) != _without_release(plan.unit_text):
        changes.append(Change("settings", "environment file or service options changed"))
    if (report.get("boot") == "enabled") != bot.enabled:
        changes.append(Change("settings", "start at boot changed"))
    return changes


def _without_release(unit_text: str) -> str:
    return re.sub(r"/(releases|verified)/[0-9a-f]{64}", r"/\1/", unit_text)


def _release_changes(
    bot: BotDeployment, plan: DeployPlan, report: dict[str, Any]
) -> tuple[list[Change], list[str]]:
    try:
        return _compare_releases(bot, plan, report)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        reason = report.get("unreadable") or exc
        raise ValueError(f"cannot read what the bot runs: {reason}") from exc


def _compare_releases(
    bot: BotDeployment, plan: DeployPlan, report: dict[str, Any]
) -> tuple[list[Change], list[str]]:
    assert bot.candidate_root is not None  # noqa: S101 - candidate plans have a store
    assert plan.candidate_digest is not None  # noqa: S101 - callers plan a candidate
    release = report["release"]
    old = verify(release["capsule"])
    new = local_store.read_candidate(bot.candidate_root, plan.candidate_digest)["capsule"]
    payload = local_store.capsule_directory(bot.candidate_root, new["digest"]) / "payload"
    document = json.loads((payload / bot.config.name).read_bytes())
    parts = (
        (
            "engine",
            release["engine_files"],
            running.engine_files(payload / new["engine"]["wheel"]["path"]),
        ),
        ("strategies", _strategy_content(old), _strategy_content(new)),
        ("packages", _package_content(old), _package_content(new)),
        ("settings", _settings_content(old), _settings_content(new)),
    )
    changes = [
        Change(part, _changed_names(before, after))
        for part, before, after in parts
        if before != after
    ]
    return changes, sorted(_strategy_ids(release["document"]) - _strategy_ids(document))


def _strategy_content(capsule: dict[str, Any]) -> dict[str, str]:
    source = capsule["source"]
    return source["files"] if source["kind"] == "git" else {"wheel": source["wheel"]["sha256"]}


def _package_content(capsule: dict[str, Any]) -> dict[str, str]:
    dependencies = capsule["dependencies"]
    return {
        "versions": dependencies["dependency_digest"],
        "locked files": dependencies["export"]["sha256"],
    }


def _settings_content(capsule: dict[str, Any]) -> dict[str, str]:
    documents = capsule["documents"].items()
    return {name: sha for name, sha in documents if name != _DEPENDENCY_DECLARATION}


def _changed_names(before: dict[str, str], after: dict[str, str]) -> str:
    names = sorted(
        name for name in before.keys() | after.keys() if before.get(name) != after.get(name)
    )
    more = f" and {len(names) - 3} more" if len(names) > 3 else ""
    return ", ".join(names[:3]) + more


def _strategy_ids(document: dict[str, Any]) -> set[str]:
    return {strategy["id"] for strategy in document["strategies"]}

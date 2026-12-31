"""Answer whether a deployed bot is still up, on its candidate, undisturbed and without errors."""

from __future__ import annotations

import dataclasses
import re
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ohlryn.application.live.deploy import BotDeployment, DeployManifest, ServerSettings
from ohlryn.application.live.errors import LiveApplicationError
from ohlryn.application.live.operator_summary import count, short_digest
from ohlryn.application.live.remote_materialize import (
    active_remote_candidate,
    read_remote_registry_entry,
)
from ohlryn.application.live.rollout import build_deploy_plan
from ohlryn.application.live.running_bot import (
    Change,
    bot_now_line,
    compare_installed_content,
    read_bot_health,
)
from ohlryn.backtest._validation import SpecValidationError

_INSTALLED_CANDIDATE = re.compile(r"/verified/([0-9a-f]{64})")


@dataclass(frozen=True, slots=True)
class BotStatus:
    bot: str
    server: str
    candidate: str | None
    active_candidate: str | None = None
    running: bool | None = None
    changed: bool | None = None
    changes: tuple[Change, ...] = ()
    since: str | None = None
    automatic_restarts: int | None = None
    errors: int | None = None
    problems: tuple[str, ...] = ()
    unverified: tuple[str, ...] = ()

    @property
    def exit_code(self) -> int:
        if self.problems:
            return 1
        return 2 if self.unverified else 0

    def report(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    def lines(self, *, since_given: bool, verbose: bool = False) -> list[str]:
        candidate = short_digest(self.candidate, verbose=verbose) or "unknown"
        match = {
            True: "differs from the installed one",
            False: "matches the installed one",
            None: "not verified",
        }[self.changed]
        window = f"since {self.since}" if self.since else "in an unknown period"
        restart_window = window if since_given else "since it was last started on purpose"
        return [
            f"Bot status: {self.bot} on {self.server}",
            bot_now_line(self.running),
            f"Candidate: {candidate} ({match})",
            *(f"  {change.part}: {change.detail}" for change in self.changes),
            f"Automatic restarts {restart_window}: {_known(self.automatic_restarts)}",
            f"Error lines {window}: {_known(self.errors)}",
            *(f"Problem: {problem}" for problem in self.problems),
            *(f"Not verified: {reason}" for reason in self.unverified),
            *(["No problem found"] if self.exit_code == 0 else []),
        ]


def read_bot_status(
    manifest: DeployManifest, bot_name: str, *, candidate: str | None, since: datetime | None
) -> BotStatus:
    bot = manifest.bot(bot_name)
    if bot.server is None or bot.is_local:
        raise ValueError(f"bots.{bot.name} is local and has no server to read")
    server = manifest.server(bot.server)
    unread = BotStatus(bot.name, server.name, candidate)
    try:
        health = read_bot_health(server, bot.unit_name, since)
    except (OSError, ValueError) as exc:
        return dataclasses.replace(unread, unverified=(f"cannot read the bot's state: {exc}",))
    unverified: list[str] = []
    active = None
    try:
        entry = read_remote_registry_entry(server, server.managed_root, bot.name)
        active = active_remote_candidate(entry)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        unverified.append(f"remote registry read failed: {exc}")
    expected = candidate or active
    running = health["state"] == "active"
    problems = [] if running else [f"the bot is not running ({health['state']})"]
    status = dataclasses.replace(
        unread, candidate=expected, active_candidate=active, running=running
    )
    if health["unit"] is None:
        problems.append("the bot's service is not installed")
        return dataclasses.replace(status, problems=tuple(problems), unverified=tuple(unverified))

    changed: bool | None = None
    changes: tuple[Change, ...] = ()
    if expected is None:
        unverified.append("no registered candidate to check the bot against")
    elif running and not health["process_runs_unit"]:
        unverified.append("the process has not run the installed unit, so its candidate is unknown")
    elif _INSTALLED_CANDIDATE.findall(health["unit"])[:1] == [expected]:
        changed = False
    else:
        changes, unread_content = _content_changes(manifest, bot, server, expected)
        if unread_content is not None:
            unverified.append(
                f"another candidate is installed and its content was not compared: {unread_content}"
            )
        changed = True if changes else None if unread_content else False
    if changed:
        problems.append("the bot does not run the candidate")

    restarts, errors = health["automatic_restarts"], health["errors"]
    if restarts:
        problems.append(f"the bot restarted by itself {count(restarts)} time(s)")
    if errors:
        problems.append(
            f"the bot logged {count(errors)} error line(s); read them on {server.name} with: "
            f"sudo journalctl -u {bot.unit_name}"
        )
    if "unreadable" in health:
        unverified.append(health["unreadable"])
    begins = datetime.fromtimestamp(health["since"], UTC).isoformat(timespec="seconds")
    return dataclasses.replace(
        status,
        changed=changed,
        changes=changes,
        since=begins.replace("+00:00", "Z"),
        automatic_restarts=restarts,
        errors=errors,
        problems=tuple(problems),
        unverified=tuple(unverified),
    )


def _content_changes(
    manifest: DeployManifest, bot: BotDeployment, server: ServerSettings, candidate: str
) -> tuple[tuple[Change, ...], str | None]:
    try:
        plan = build_deploy_plan(
            manifest,
            bot.name,
            environment_files=() if bot.environment_file is None else (bot.environment_file,),
            candidate_digest=candidate,
        )
        return compare_installed_content(bot, server, plan)
    except (OSError, ValueError, LiveApplicationError, SpecValidationError) as exc:
        return (), str(exc)


def _known(value: int | None) -> str:
    return "unknown" if value is None else count(value)

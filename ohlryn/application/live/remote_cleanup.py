"""Remove from a server the runtimes no bot uses, or show what would go."""

from __future__ import annotations

import base64
import json
import shlex
import subprocess
from pathlib import Path
from typing import Any

from ohlryn.application.live.deploy import ServerSettings
from ohlryn.application.live.rollout import DeployPlan
from ohlryn.deployment import check_runtime
from ohlryn.deployment.bootstrap import cleanup_archive_bytes

CLEANUP_TIMEOUT_SECONDS = 600

_RUN_ARCHIVE_FROM_STDIN = (
    "import base64,runpy,sys,tempfile\n"
    "with tempfile.NamedTemporaryFile(suffix='.pyz') as archive:\n"
    "    archive.write(base64.b64decode(sys.stdin.read()))\n"
    "    archive.flush()\n"
    "    sys.argv=[archive.name,*sys.argv[1:]]\n"
    "    runpy.run_path(archive.name,run_name='__main__')\n"
)


def clean_after_deploy(server: ServerSettings, bot: str, *, keep: int) -> dict[str, Any]:
    return _run_on_server(server, "clean", bot, keep)


def preview_next_cleanup(server: ServerSettings, bot: str, *, keep: int) -> dict[str, Any]:
    return _run_on_server(server, "preview", bot, keep)


def _run_on_server(server: ServerSettings, action: str, bot: str, keep: int) -> dict[str, Any]:
    command = shlex.join(
        (
            "python3",
            "-I",
            "-S",
            "-B",
            "-c",
            _RUN_ARCHIVE_FROM_STDIN,
            action,
            "--root",
            server.managed_root.as_posix(),
            "--bot",
            bot,
            "--keep",
            str(keep),
        )
    )
    return _answer(server, command, base64.b64encode(cleanup_archive_bytes()).decode("ascii"))


def clean_check_runtime(server: ServerSettings, *, remove: bool) -> dict[str, Any]:
    source = Path(check_runtime.__file__).read_text(encoding="utf-8")
    action = "remove" if remove else "report"
    argv = ("python3", "-I", "-c", source, action, "--root", server.root.as_posix())
    return _answer(server, shlex.join(argv))


def check_runtime_lines(report: dict[str, Any]) -> list[str]:
    if not report["paths"]:
        return ["No check runtime is left on this server."]
    paths = [f"  {path}" for path in report["paths"]]
    if report["removed"]:
        return [f"Removed, freed {_size(report['bytes'])}:", *paths]
    return [
        f"Would remove {_size(report['bytes'])} that builds no longer use:",
        *paths,
        "Nothing was changed; add --yes to remove. Deployed runtimes are not touched.",
    ]


def _answer(server: ServerSettings, command: str, stdin: str = "") -> dict[str, Any]:
    completed = subprocess.run(
        ("ssh", server.host, command),
        input=stdin,
        text=True,
        capture_output=True,
        check=False,
        timeout=CLEANUP_TIMEOUT_SECONDS,
    )
    if completed.returncode != 0:
        said = (completed.stderr or completed.stdout or "").strip().splitlines()
        raise ValueError(said[-1] if said else f"exit {completed.returncode}")
    return json.loads(completed.stdout)


def cleanup_plan_line(server: ServerSettings, plan: DeployPlan) -> str | None:
    if server.keep_rollbacks is None or plan.reapply:
        return None
    return (
        f"After the bot has started: keep its {_versions(server.keep_rollbacks)} and "
        f"remove runtimes no bot on {server.name} uses"
    )


def cleanup_result_lines(server: ServerSettings, bot: str) -> list[str]:
    assert server.keep_rollbacks is not None  # noqa: S101 - callers check the setting
    try:
        report = clean_after_deploy(server, bot, keep=server.keep_rollbacks)
        return [
            f"Cleanup: removed {_removed(report)}, freed {_size(report['bytes'])}",
            *_rollback_lines(report),
        ]
    except subprocess.TimeoutExpired:
        reason = f"no answer within {CLEANUP_TIMEOUT_SECONDS}s; it may still finish"
    except (OSError, ValueError, KeyError, TypeError) as exc:
        reason = str(exc)
    return [
        f"Cleanup warning: old runtimes were not fully removed: {reason}",
        "  The deployment succeeded; the next deploy cleans up again.",
    ]


def cleanup_preview_lines(report: dict[str, Any], *, keep: int) -> list[str]:
    return [
        f"The next new version deployed to {report['bot']} keeps its {_versions(keep)}, "
        "counting the one running now.",
        f"Would remove: {_removed(report)}, {_size(report['bytes'])}",
        *_rollback_lines(report),
        "Nothing was changed.",
    ]


def _rollback_lines(report: dict[str, Any]) -> list[str]:
    lines = [f"  Kept for rollback: {_short(report['kept'])}"]
    if report["retired"]:
        lines.append(f"  No longer available for rollback: {_short(report['retired'])}")
    if report["deferred_releases"]:
        lines.append(
            f"  Left in place: {report['deferred_releases']} unused release(s) installed within "
            "the last hour, or incomplete"
        )
    return lines


def _short(digests: list[str]) -> str:
    return ", ".join(digest[:12] for digest in digests) or "none"


def _versions(number: int) -> str:
    return f"{number} most recent rollback version{'' if number == 1 else 's'}"


def _removed(report: dict[str, Any]) -> str:
    removed = report["removed"]
    return (
        f"{removed['releases']} release(s), {removed['dependencies']} dependency environment(s) "
        f"and {removed['wheels']} wheel(s)"
    )


def _size(number: int) -> str:
    size = float(number)
    for unit in ("B", "KiB", "MiB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GiB"

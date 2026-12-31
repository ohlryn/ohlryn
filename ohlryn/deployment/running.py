"""Report what one deployed bot runs. Its source is sent over ssh, so it imports only stdlib."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Any

_PROPERTIES = "ActiveState,UnitFileState,NeedDaemonReload,ExecMainStartTimestampMonotonic,NRestarts"
_RESTART_SCHEDULED = "MESSAGE_ID=5eb03494b6584870a536b337290809b3"
_ENTRY = re.compile(r"(\d+\.\d+) ")
_ERROR_ENTRY = re.compile(r"(\d+\.\d+) [^:]*: \[[^]]*\] \[(?:ERROR|CRITICAL)\] .")


def engine_files(wheel: Path) -> dict[str, str]:
    with zipfile.ZipFile(wheel) as archive:
        return {
            name: hashlib.sha256(archive.read(name)).hexdigest()
            for name in archive.namelist()
            if ".dist-info/" not in name
        }


def service_state(unit_name: str) -> dict[str, str]:
    shown = subprocess.run(
        ("systemctl", "show", unit_name, "-p", _PROPERTIES),
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return dict(line.split("=", 1) for line in shown.splitlines() if "=" in line)


def booted_at() -> float:
    return time.time() - time.clock_gettime(time.CLOCK_MONOTONIC)


def process_started_at(service: dict[str, str]) -> float:
    return booted_at() + int(service["ExecMainStartTimestampMonotonic"]) / 1_000_000


def process_runs_unit(service: dict[str, str], unit: Path) -> bool:
    started_at = process_started_at(service)
    return service["NeedDaemonReload"] == "no" and started_at >= unit.stat().st_mtime


def installed_release(unit_text: str) -> dict[str, Any]:
    directory = re.search(r"^WorkingDirectory=(.+)$", unit_text, re.MULTILINE)
    config = re.search(r" --config (\S+)", unit_text)
    if directory is None or config is None:
        raise ValueError("the installed unit does not run a candidate release")
    release = Path(directory[1])
    capsule = json.loads((release / "capsule.json").read_bytes())
    return {
        "capsule": capsule,
        "engine_files": engine_files(release / "payload" / capsule["engine"]["wheel"]["path"]),
        "document": json.loads(Path(config[1]).read_bytes()),
    }


def report(unit: Path) -> dict[str, Any]:
    service = service_state(unit.name)
    result: dict[str, Any] = {
        "state": service["ActiveState"],
        "boot": service["UnitFileState"],
        "unit": None,
    }
    if not unit.exists():
        return result
    unit_text = unit.read_text(encoding="utf-8")
    result["unit"] = unit_text
    try:
        result["process_runs_unit"] = process_runs_unit(service, unit)
        result["release"] = installed_release(unit_text)
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as exc:
        result["unreadable"] = f"{type(exc).__name__}: {exc}"
    return result


def count_journal(entry: re.Pattern[str], since: float, *query: str) -> int:
    argv = ("sudo", "-n", "journalctl", "--quiet", "--no-pager", "--output=short-unix", *query)
    with subprocess.Popen(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
    ) as reader:
        assert reader.stdout is not None and reader.stderr is not None  # noqa: S101 - both piped
        matches = (entry.match(line) for line in reader.stdout)
        found = sum(1 for match in matches if match and float(match[1]) >= since)
        said = reader.stderr.read().strip().splitlines()
    if reader.returncode != 0:
        raise OSError(said[-1] if said else f"journalctl exit {reader.returncode}")
    return found


def journal_reaches(since: float) -> bool:
    return count_journal(_ENTRY, 0, f"--until=@{int(since)}", "--lines=1") > 0


def certain_restarts(service: dict[str, str], since: float | None) -> int:
    restarts = int(service["NRestarts"])
    if since is None:
        return restarts
    if service["ActiveState"] == "active" and since < booted_at():
        return 1
    return min(restarts, 1) if process_started_at(service) >= since else 0


def health(unit: Path, since: float | None) -> dict[str, Any]:
    service = service_state(unit.name)
    result: dict[str, Any] = {"state": service["ActiveState"], "unit": None}
    if not unit.exists():
        return result
    begins = process_started_at(service) if since is None else since
    restarts = certain_restarts(service, since)
    errors = 0
    complete = False
    try:
        window = f"--since=@{int(begins)}"
        errors = count_journal(_ERROR_ENTRY, begins, window, f"_SYSTEMD_UNIT={unit.name}")
        if since is not None:
            scheduled = count_journal(
                _ENTRY, begins, window, _RESTART_SCHEDULED, f"UNIT={unit.name}"
            )
            restarts = max(restarts, scheduled)
        complete = journal_reaches(begins)
        if not complete:
            result["unreadable"] = "the server's journal does not reach back that far"
    except OSError as exc:
        result["unreadable"] = f"cannot read the server's journal: {exc}"
    return {
        **result,
        "unit": unit.read_text(encoding="utf-8"),
        "process_runs_unit": process_runs_unit(service, unit),
        "since": begins,
        "automatic_restarts": restarts if restarts or complete or since is None else None,
        "errors": errors if errors or complete else None,
    }


if __name__ == "__main__":
    installed_unit = Path(sys.argv[1])
    if sys.argv[2:3] == ["health"]:
        answer = health(installed_unit, float(sys.argv[3]) if sys.argv[3:] else None)
    else:
        answer = report(installed_unit)
    print(json.dumps(answer))

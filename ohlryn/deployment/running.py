"""Report what one deployed bot runs. Its source is sent over ssh, so it imports only stdlib."""

import hashlib
import json
import re
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Any

_PROPERTIES = "ActiveState,UnitFileState,NeedDaemonReload,ExecMainStartTimestampMonotonic"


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


def process_runs_unit(service: dict[str, str], unit: Path) -> bool:
    started = int(service["ExecMainStartTimestampMonotonic"]) / 1_000_000
    started_at = time.time() - time.clock_gettime(time.CLOCK_MONOTONIC) + started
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


if __name__ == "__main__":
    print(json.dumps(report(Path(sys.argv[1]))))

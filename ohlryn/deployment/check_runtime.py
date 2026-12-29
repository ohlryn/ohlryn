"""Measure or remove the runtimes earlier builds installed on a server only to check them.

The server's own python3 runs this file's source, so it imports only the standard library.
"""

import argparse
import fcntl
import json
import os
import re
import shutil
import stat
import time
from contextlib import contextmanager
from pathlib import Path

RUNTIME = "verify-runtime"
INCOMING = "verify-incoming"
_BUILD_LIFETIME_SECONDS = 86400
_RUNTIME_ENTRIES = {".owner.json", ".lock", "dependencies", "wheels", "releases", "leases"}
_STAGED_CAPSULE = re.compile(r"[0-9a-f]{64}-[0-9a-f]{32}")


def report(root: Path) -> dict:
    found = _recognized(root)
    return {"removed": False, "bytes": sum(map(_size, found)), "paths": _names(found)}


def remove(root: Path) -> dict:
    found = _recognized(root)
    with _unused(root):
        size = sum(map(_size, found))
        for path in found:
            _delete(path)
    return {"removed": True, "bytes": size, "paths": _names(found)}


def _names(paths: list[Path]) -> list[str]:
    return [path.as_posix() for path in paths]


def _recognized(root: Path) -> list[Path]:
    found = [path for path in (root / RUNTIME, root / INCOMING) if os.path.lexists(path)]
    for path in found:
        if path.is_symlink() or not path.is_dir():
            raise ValueError(f"{path} is not a directory a build made")
        names = {entry.name for entry in path.iterdir()}
        if path.name == RUNTIME:
            _require_owned(path)
            unknown = names - _RUNTIME_ENTRIES
        else:
            unknown = {name for name in names if not _STAGED_CAPSULE.fullmatch(name)}
        if unknown:
            raise ValueError(f"{path} holds entries no build made: {', '.join(sorted(unknown))}")
    return found


def _require_owned(runtime: Path) -> None:
    try:
        owner = json.loads((runtime / ".owner.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"{runtime} has no readable owner marker") from exc
    if not isinstance(owner, dict) or owner.get("kind") != "ohlryn-runtime-root":
        raise ValueError(f"{runtime} is not a managed runtime")


@contextmanager
def _unused(root: Path):
    runtime = root / RUNTIME
    if not runtime.is_dir():
        _refuse_recent_builds(root)
        yield
        return
    with (runtime / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("a build is installing into the check runtime; try again") from exc
        _refuse_recent_builds(root)
        yield


def _refuse_recent_builds(root: Path) -> None:
    oldest_live = time.time() - _BUILD_LIFETIME_SECONDS
    for directory in (root / RUNTIME / "leases", root / INCOMING):
        if directory.is_dir() and any(
            entry.stat().st_mtime > oldest_live for entry in directory.iterdir()
        ):
            raise ValueError(
                "a build used the check runtime within the last day and may still be running; "
                "try again a day after it"
            )


def _size(path: Path) -> int:
    return sum(
        entry.lstat().st_size
        for entry in path.rglob("*")
        if entry.is_file() and not entry.is_symlink()
    )


def _delete(path: Path) -> None:
    for directory, _, _ in os.walk(path):
        current = Path(directory)
        current.chmod(stat.S_IMODE(current.stat().st_mode) | stat.S_IRWXU)
    shutil.rmtree(path)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("report", "remove"))
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = {"report": report, "remove": remove}[args.action](args.root)
    except (OSError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    print(json.dumps(result))


if __name__ == "__main__":
    main()

"""Removing the runtimes earlier builds left on a server only to check them."""

from __future__ import annotations

import fcntl
import os
import time
from pathlib import Path

import pytest

from ohlryn.deployment import check_runtime


def _left_behind(root: Path) -> Path:
    runtime = root / "verify-runtime"
    layer = runtime / "dependencies" / "one"
    layer.mkdir(parents=True)
    (layer / "module.py").write_text("x = 1\n")
    layer.chmod(0o555)
    (runtime / ".owner.json").write_text('{"kind": "ohlryn-runtime-root"}')
    (runtime / ".lock").touch()
    (root / "runtime" / "releases").mkdir(parents=True)
    return runtime


def test_a_preview_changes_nothing_and_removal_leaves_the_deployed_runtime(tmp_path: Path) -> None:
    runtime = _left_behind(tmp_path)

    preview = check_runtime.report(tmp_path)
    assert preview["paths"] == [runtime.as_posix()] and preview["bytes"] > 0
    assert runtime.is_dir()

    assert check_runtime.remove(tmp_path)["removed"] is True
    assert [path.name for path in tmp_path.iterdir()] == ["runtime"]
    assert check_runtime.remove(tmp_path)["paths"] == []


def test_a_runtime_a_build_may_be_using_is_kept(tmp_path: Path) -> None:
    runtime = _left_behind(tmp_path)
    lease = runtime / "leases" / "one.json"
    lease.parent.mkdir()
    lease.touch()
    with pytest.raises(ValueError, match="within the last day"):
        check_runtime.remove(tmp_path)

    os.utime(lease, (time.time() - 90000,) * 2)
    with (runtime / ".lock").open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(ValueError, match="is installing"):
            check_runtime.remove(tmp_path)
    assert runtime.is_dir()


@pytest.mark.parametrize("damage", ["owner", "stranger", "symlink"])
def test_a_directory_no_build_made_is_refused(tmp_path: Path, damage: str) -> None:
    runtime = _left_behind(tmp_path)
    if damage == "owner":
        (runtime / ".owner.json").unlink()
    elif damage == "stranger":
        (runtime / "notes.txt").touch()
    else:
        runtime.rename(tmp_path / "elsewhere")
        runtime.symlink_to(tmp_path / "elsewhere")

    with pytest.raises(ValueError):
        check_runtime.remove(tmp_path)
    assert runtime.exists()

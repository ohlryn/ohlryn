"""The Q0 experiment must snapshot declared, clean tracked source only."""

import importlib.util
import subprocess
from pathlib import Path

import pytest

PROTOTYPE = Path(__file__).parents[1] / "examples/standalone-deploy/prototype.py"


def prototype():
    spec = importlib.util.spec_from_file_location("deployment_prototype", PROTOTYPE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    git(root, "init", "-q")
    (root / "strategy").mkdir()
    (root / "strategy/example.py").write_text("# tracked\n")
    (root / ".gitignore").write_text("*.ignored\n")
    git(root, "add", ".")
    git(
        root,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.test",
        "-c",
        "core.hooksPath=/dev/null",
        "commit",
        "-qm",
        "fixture",
    )
    return root


def test_clean_snapshot_is_exact_and_does_not_copy_undeclared_files(project, tmp_path):
    result = prototype().snapshot(project, ["strategy"], tmp_path / "payload")
    assert result["git_ref"] == git(project, "rev-parse", "HEAD")
    assert list(result["files"]) == ["strategy/example.py"]
    assert (tmp_path / "payload/strategy/example.py").read_text() == "# tracked\n"
    assert not (tmp_path / "payload/.gitignore").exists()


@pytest.mark.parametrize("mode", ["dirty", "staged", "untracked", "ignored"])
def test_source_snapshot_refuses_unrecorded_source(project, tmp_path, mode):
    name = (
        "example.py"
        if mode in {"dirty", "staged"}
        else "extra." + ("ignored" if mode == "ignored" else "py")
    )
    (project / "strategy" / name).write_text("# changed\n")
    if mode == "staged":
        git(project, "add", ".")
    with pytest.raises(ValueError, match="clean|untracked"):
        prototype().snapshot(project, ["strategy"], tmp_path / "payload")


def test_bootstrap_bytes_are_checked_before_execution(tmp_path):
    import hashlib
    import json
    import sys

    root = tmp_path / "input"
    script = root / "payload/bootstrap/bootstrap.py"
    script.parent.mkdir(parents=True)
    script.write_text("raise AssertionError('must never execute')")
    expected = {"payload/bootstrap/bootstrap.py": hashlib.sha256(b"original").hexdigest()}
    result = subprocess.run(
        [sys.executable, "-I", "-c", prototype().BOOTSTRAP_GUARD, str(root), json.dumps(expected)],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "bytes changed before execution" in result.stderr
    assert "AssertionError" not in result.stderr

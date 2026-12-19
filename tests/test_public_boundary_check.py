"""The push hook and artifact command block private material without printing it."""

import hashlib
import hmac
import json
import os
import subprocess
import sys
from pathlib import Path
from shutil import copyfile
from zipfile import ZipFile

import pytest

ROOT = Path(__file__).resolve().parents[1]
CANARY = "private-demo_743"
KEY = b"Z" * 32


def git(repo, *args, env=None):
    return subprocess.run(
        ["git", "-C", str(repo), *args], env=env, capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def boundary(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "core.hooksPath", ".githooks")
    (repo / ".githooks").mkdir()
    hook = repo / ".githooks/pre-push"
    copyfile(ROOT / ".githooks/pre-push", hook)
    hook.chmod(0o755)
    (repo / "scripts").mkdir()
    copyfile(ROOT / "scripts/check_public_boundary.py", repo / "scripts/check_public_boundary.py")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.com")
    copyfile(ROOT / ".gitleaks.toml", repo / ".gitleaks.toml")
    key = tmp_path / "key"
    key.write_text(KEY.hex() + "\n")
    key.chmod(0o600)
    digest = hmac.new(KEY, b"name\0" + CANARY.encode(), hashlib.sha256).hexdigest()
    params = hmac.new(KEY, b'params\0{"alpha":1,"beta":2}', hashlib.sha256).hexdigest()
    inventory = tmp_path / "inventory.txt"
    compact = CANARY.replace("_", "").replace("-", "")
    folded = hmac.digest(KEY, b"name-folded\0" + compact.encode(), "sha256").hex()
    inventory.write_text("\n".join(sorted([digest, params, f"name-folded {folded}"])) + "\n")
    exceptions = tmp_path / "exceptions.json"
    exceptions.write_text("[]")
    for private in (inventory, exceptions):
        private.chmod(0o600)
    git(repo, "add", ".")
    git(repo, "commit", "-m", "base")
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "OHLRYN_PRIVATE_NAME_KEY_FILE": str(key),
        "OHLRYN_PRIVATE_NAME_INVENTORY_FILE": str(inventory),
        "OHLRYN_PRIVATE_NAME_EXCEPTIONS_FILE": str(exceptions),
    }
    env.pop("OHLRYN_PRIVATE_NAME_HMAC_KEY", None)
    env.pop("OHLRYN_PR_BODY_FILE", None)
    return repo, env, digest


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (f"# prefix_{CANARY.upper()}-suffix.toml\n", "private-name"),
        ("from vector import engine\n", "private import"),
        ("from vector_backtester.engine import Runner\n", "private import"),
        ('api_key = "' + "AKIA" + '7O6M4V2S9F3Q8K1T"\n', "gitleaks findings"),
    ],
)
def test_pre_push_blocks_proposed_commit(boundary, content, reason):
    repo, env, _ = boundary
    (repo / "fixture.py").write_text(content)
    git(repo, "add", ".")
    git(repo, "commit", "-m", "candidate")
    remote = repo.parent / "remote.git"
    git(repo, "init", "--bare", str(remote))
    # Leave the working copy clean of the finding. Git sends the committed tree.
    (repo / "fixture.py").write_text("vector = [1, 2]\n")
    result = subprocess.run(
        ["git", "push", str(remote), "main"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1, result.stderr
    assert reason in result.stderr
    assert CANARY not in result.stderr.casefold()


def test_artifact_checks_paths_configs_and_content_exceptions(boundary):
    repo, env, digest = boundary
    wheel = repo / "sample.whl"
    exceptions = Path(env["OHLRYN_PRIVATE_NAME_EXCEPTIONS_FILE"])
    compact = CANARY.replace("_", "").replace("-", "")
    folded = hmac.digest(KEY, b"name-folded\0" + compact.encode(), "sha256").hex()
    exceptions.write_text(
        json.dumps(
            [
                {
                    "scope": "wheel",
                    "path": "allowed.txt",
                    "hmac": match,
                    "reason": "synthetic fixture",
                }
                for match in (digest, folded)
            ]
        )
    )

    def check():
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts/check_public_boundary.py"), "--artifact", wheel],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
        )

    with ZipFile(wheel, "w") as archive:
        archive.writestr("allowed.txt", CANARY)
        archive.writestr("math.py", "vector = [1, 2]\n")
    assert check().returncode == 0

    with ZipFile(wheel, "a") as archive:
        archive.writestr(f"prefix-{CANARY}.txt", "fixture")
        archive.writestr("strategy.jsonc", '{ "beta": 2, // comment\n "alpha": 1, }')
    result = check()
    assert result.returncode == 1
    assert "path" in result.stderr
    assert "parameter" in result.stderr
    assert CANARY not in result.stderr.casefold()


def test_outgoing_messages_and_pr_body_are_checked(boundary):
    repo, env, _ = boundary
    base = git(repo, "rev-parse", "HEAD")
    previous_version = repo / "transient.txt"
    previous_version.write_text(CANARY)
    git(repo, "add", ".")
    git(repo, "commit", "-m", "candidate", "-m", f"uses {CANARY.upper()}")
    git(repo, "rm", "transient.txt")
    git(repo, "commit", "--allow-empty", "-m", "cleanup")
    body = repo / "pr.md"
    body.write_text(f"Proposal mentioning prefix_{CANARY}-suffix")
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/check_public_boundary.py"),
            "--commit-range",
            f"{base}..HEAD",
            "--pr-body-file",
            body,
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert result.stderr.count("private-name") == 3
    assert "PR body" in result.stderr and "commit " in result.stderr
    assert CANARY not in result.stderr.casefold()


def test_plain_inventory_cannot_disable_folded_name_checks(boundary):
    repo, env, _ = boundary
    inventory = Path(env["OHLRYN_PRIVATE_NAME_INVENTORY_FILE"])
    lines = [line for line in inventory.read_text().splitlines() if " " not in line]
    inventory.write_text("\n".join(lines) + "\n")
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/check_public_boundary.py"), "--tree", "HEAD"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "requires sorted exact and folded digests" in result.stderr


def test_history_overlap_is_limited_to_the_reviewed_path_blob_and_domain(boundary):
    repo, env, _ = boundary
    base = git(repo, "rev-parse", "HEAD")
    path = repo / "old-example.txt"
    compact = CANARY.replace("_", "").replace("-", "")
    path.write_text(compact)
    git(repo, "add", ".")
    git(repo, "commit", "-m", "Add example")
    reviewed = git(repo, "rev-parse", "HEAD")
    digest = hmac.digest(KEY, b"name-folded\0" + compact.encode(), "sha256").hex()
    blob = git(repo, "rev-parse", "HEAD:old-example.txt")
    blob_hmac = hmac.digest(KEY, b"history-blob\0" + blob.encode(), "sha256").hex()
    Path(env["OHLRYN_PRIVATE_NAME_EXCEPTIONS_FILE"]).write_text(
        json.dumps(
            [
                {
                    "scope": "history",
                    "path": path.name,
                    "blob_hmac": blob_hmac,
                    "hmac": digest,
                    "reason": "Reviewed synthetic overlap",
                }
            ]
        )
    )
    git(repo, "rm", path.name)
    git(repo, "commit", "-m", "Clean up example")

    def check(tree):
        return subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts/check_public_boundary.py"),
                "--tree",
                tree,
                "--commit-range",
                f"{base}..HEAD",
            ],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
        )

    assert check("HEAD").returncode == 0
    assert check(reviewed).returncode == 1

    (repo / "different.txt").write_text(compact)
    git(repo, "add", "different.txt")
    git(repo, "commit", "-m", "Add another example")
    git(repo, "rm", "different.txt")
    git(repo, "commit", "-m", "Clean up second example")
    result = check("HEAD")
    assert result.returncode == 1
    assert "history 'different.txt': private-name" in result.stderr


def check_tree(repo, env):
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts/check_public_boundary.py"), "--tree", "HEAD"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )


def test_default_key_uses_the_same_private_file_rules(boundary):
    repo, env, _ = boundary
    explicit_key = Path(env["OHLRYN_PRIVATE_NAME_KEY_FILE"])
    env = {name: value for name, value in env.items() if name != "OHLRYN_PRIVATE_NAME_KEY_FILE"}
    key = Path(env["HOME"]) / ".config/ohlryn/private-name-hmac-v1.key"
    key.parent.mkdir(parents=True)

    copyfile(explicit_key, key)
    key.chmod(0o600)
    result = check_tree(repo, env)
    assert result.returncode == 0, result.stderr

    key.unlink()
    result = check_tree(repo, env)
    assert result.returncode == 1
    assert "Default HMAC key file ~/.config/ohlryn/private-name-hmac-v1.key is missing" in (
        result.stderr
    )

    copyfile(explicit_key, key)
    key.chmod(0o644)
    result = check_tree(repo, env)
    assert result.returncode == 1
    assert "permissions at most 0600" in result.stderr

    tracked = repo / "key"
    copyfile(explicit_key, tracked)
    tracked.chmod(0o600)
    key.unlink()
    key.symlink_to(tracked)
    result = check_tree(repo, env)
    assert result.returncode == 1
    assert "outside Git repositories" in result.stderr


def test_explicit_key_sources_take_precedence(boundary):
    repo, env, _ = boundary
    key = Path(env["HOME"]) / ".config/ohlryn/private-name-hmac-v1.key"
    key.parent.mkdir(parents=True)
    key.mkdir()
    assert check_tree(repo, env).returncode == 0

    secret_env = {**env, "OHLRYN_PRIVATE_NAME_HMAC_KEY": KEY.hex()}
    result = check_tree(repo, secret_env)
    assert result.returncode == 1
    assert "Configure one HMAC key source." in result.stderr
    del secret_env["OHLRYN_PRIVATE_NAME_KEY_FILE"]
    assert check_tree(repo, secret_env).returncode == 0


def test_private_lists_come_from_files_outside_git(boundary):
    repo, env, _ = boundary
    assert check_tree(repo, env).returncode == 0

    for variable in (
        "OHLRYN_PRIVATE_NAME_INVENTORY_FILE",
        "OHLRYN_PRIVATE_NAME_EXCEPTIONS_FILE",
    ):
        missing = {name: value for name, value in env.items() if name != variable}
        result = check_tree(repo, missing)
        assert result.returncode == 1
        assert variable in result.stderr

    for variable in ("OHLRYN_PRIVATE_NAME_INVENTORY_FILE", "OHLRYN_PRIVATE_NAME_EXCEPTIONS_FILE"):
        tracked = repo / Path(env[variable]).name
        copyfile(env[variable], tracked)
        tracked.chmod(0o600)
        result = check_tree(repo, {**env, variable: str(tracked)})
        assert result.returncode == 1
        assert f"Keep {variable} outside Git repositories." in result.stderr

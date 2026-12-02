"""The push hook and artifact command block private material without printing it."""

import hashlib
import hmac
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
    inventory = repo / "private-name-hmac-sha256-v1.txt"
    inventory.write_text("\n".join(sorted([digest, params])) + "\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "base")
    env = {**os.environ, "OHLRYN_PRIVATE_NAME_KEY_FILE": str(key)}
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
    exceptions = repo / "private-name-hmac-exceptions-v1.json"
    exceptions.write_text(
        '[{"scope":"wheel","path":"allowed.txt","hmac":"'
        + digest
        + '","reason":"synthetic fixture"}]'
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

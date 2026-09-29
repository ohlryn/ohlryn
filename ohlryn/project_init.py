"""Create a small, reproducible strategy project from the installed CLI."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from importlib import metadata, resources
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname


def installed_engine() -> str | None:
    """Return the exact Git source recorded by a VCS installation, if any."""
    try:
        direct_url = metadata.distribution("ohlryn").read_text("direct_url.json")
    except metadata.PackageNotFoundError:
        return None
    if direct_url is None:
        return None
    try:
        source = json.loads(direct_url)
        vcs = source["vcs_info"]
        if vcs["vcs"] != "git":
            return None
        return f"git+{source['url']}@{vcs['commit_id']}"
    except (KeyError, TypeError, ValueError):
        return None


def installed_editable_checkout() -> Path | None:
    """Return the checkout supplying this module in an editable installation."""
    try:
        direct_url = metadata.distribution("ohlryn").read_text("direct_url.json")
    except metadata.PackageNotFoundError:
        return None
    if direct_url is None:
        return None
    try:
        source = json.loads(direct_url)
        if source["dir_info"]["editable"] is not True:
            return None
        location = urlsplit(source["url"])
        if location.scheme != "file" or location.netloc not in {"", "localhost"}:
            return None
        checkout = Path(url2pathname(location.path)).resolve()
        if (checkout / "ohlryn" / "project_init.py").resolve() != Path(__file__).resolve():
            return None
        return checkout
    except (KeyError, TypeError, ValueError, OSError):
        return None


def _valid_engine(engine: str) -> bool:
    if not engine.startswith("git+") or "@" not in engine:
        return False
    url, revision = engine[4:].rsplit("@", 1)
    parsed = urlsplit(url)
    return (
        parsed.scheme in {"https", "ssh", "file"}
        and (parsed.username is None or (parsed.scheme == "ssh" and parsed.username == "git"))
        and parsed.password is None
        and bool(parsed.netloc or parsed.scheme == "file")
        and bool(parsed.path)
        and re.fullmatch(r"[0-9a-f]{40}", revision) is not None
    )


def _run(*command: str) -> None:
    subprocess.run(command, check=True)


def init_project(destination: Path) -> int:
    """Create and commit the bundled demo; refuse to touch an existing path."""
    if destination.exists() or destination.is_symlink():
        print(f"init: {destination} already exists", file=sys.stderr)
        return 1
    if shutil.which("git") is None:
        print("init: git must be installed", file=sys.stderr)
        return 1

    destination.mkdir(parents=True)
    template = resources.files("ohlryn").joinpath("templates/deploy_starter")
    settings = template.joinpath("ohlryn.toml").read_text(encoding="utf-8")
    storage_root = destination.resolve()
    settings = settings.replace(
        "[paths]\n", f"[paths]\nroot = {json.dumps(str(storage_root))}\n", 1
    )
    (destination / "ohlryn.toml").write_text(settings, encoding="utf-8")
    (destination / "deploy.toml").write_bytes(template.joinpath("deploy.toml").read_bytes())
    (destination / ".gitignore").write_bytes(template.joinpath("gitignore.txt").read_bytes())
    for name in ("strategies", "configs"):
        shutil.copytree(str(template.joinpath(name)), destination / name)
    env = destination / "env"
    env.mkdir()
    env_example = template.joinpath("demo.env.example").read_bytes()
    (env / "demo.env.example").write_bytes(env_example)
    env_file = env / "demo.env"
    env_file.write_bytes(env_example)
    env_file.chmod(0o600)
    shutil.copytree(str(template.joinpath("data")), destination / "data")

    try:
        _run("git", "-C", str(destination), "init", "-q")
        _run(
            "git",
            "-C",
            str(destination),
            "add",
            ".gitignore",
            "ohlryn.toml",
            "deploy.toml",
            "strategies",
            "configs",
            "env/demo.env.example",
        )
        for item in sorted((destination / "data").rglob("*.feather")):
            _run("git", "-C", str(destination), "add", "-f", str(item.relative_to(destination)))
        _run("git", "-C", str(destination), "commit", "-qm", "Initialize Ohlryn project")
    except subprocess.CalledProcessError as exc:
        print(f"init: {exc.cmd[0]} failed; inspect {destination} before retrying", file=sys.stderr)
        return 1

    print(f"Created Ohlryn demo project at {destination.resolve()}")
    print("The synthetic credentials and market data are for local verification only.")
    return 0

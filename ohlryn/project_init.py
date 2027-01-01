"""Create a small, reproducible strategy project from the installed CLI."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from importlib import metadata, resources
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

from packaging.version import Version

from ohlryn import __version__
from ohlryn.project import DEFAULT_RUST_CRATE, ProjectSettingsError, find_project

SOURCE_COMMIT_FILE = "_source_commit.txt"


def packaged_source_commit() -> str | None:
    try:
        commit = Path(__file__).with_name(SOURCE_COMMIT_FILE).read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return None
    return commit if re.fullmatch(r"[0-9a-f]{40}", commit) else None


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


def installed_wheel_commit() -> str | None:
    if installed_engine() is None and installed_editable_checkout() is None:
        return packaged_source_commit()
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


def _toml_string(value: str) -> str:
    return json.dumps(value)


GENERATED_HEADER = "# Written by Ohlryn"


def provider_crate_pyproject(
    project: str,
    provider: str,
    *,
    root: str = "../..",
    crates: str = "crates",
    wheel_version: str | None = None,
) -> str:
    """The provider package a strategy crate folder holds, written once by Ohlryn.

    ``project`` is the provider's package name and ``provider`` its name
    (`<provider>.rust`); ``root`` is the repository root relative to the crate
    folder and ``crates`` the folder holding the workspace's crates, relative
    to the root. The file is generated configuration, not something a strategy
    author edits; the Rust strategies beside it are.
    """

    keys = [
        "pyproject.toml",
        f"{root}/Cargo.toml",
        f"{root}/Cargo.lock",
        f"{root}/uv.lock",
        f"{root}/.cargo/config.toml",
        f"{root}/{crates}/**/Cargo.toml",
        f"{root}/{crates}/**/build.rs",
        f"{root}/{crates}/**/src/**",
    ]
    cache_keys = "\n".join(f"  {{ file = {_toml_string(key)} }}," for key in keys)
    provider_requirement = (
        "ohlryn[provider]" if wheel_version is None else (f"ohlryn[provider]=={wheel_version}")
    )
    return f"""{GENERATED_HEADER} (`ohlryn init` or `ohlryn provider init`): this folder's Rust
# strategies, built into the `rust` backtest provider. Write strategies in src/;
# leave this file as is.
[project]
name = {_toml_string(project)}
version = "0.1.0"
requires-python = {_toml_string(metadata.metadata("ohlryn")["Requires-Python"])}
dependencies = ["ohlryn"]

# Without a Rust toolchain the package installs a provider that only says what
# is missing.
[build-system]
requires = [{_toml_string(provider_requirement)}]
build-backend = "ohlryn.provider_backend"

[tool.ohlryn.provider]
name = {_toml_string(provider)}

[tool.uv]
# Rebuild the provider when anything Cargo compiles it from changes -- the
# workspace's crates, its Cargo settings and lock -- or the project's lock,
# which moves with its Ohlryn pin.
cache-keys = [
{cache_keys}
]
"""


def _python_project(destination: Path, *dependencies: str) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", destination.name).strip("-._") or "strategies"
    return f"""[project]
name = {_toml_string(name)}
version = "0.1.0"
requires-python = {_toml_string(metadata.metadata("ohlryn")["Requires-Python"])}
dependencies = {json.dumps(dependencies)}

[tool.uv]
package = false
"""


def _rust_provider_files(destination: Path) -> dict[str, str] | None:
    """The project's pyproject.toml, its Cargo workspace and the provider crate's package.

    The project installs the provider crate as a uv workspace member, so the
    project's one Ohlryn pin -- its Git commit, or the editable checkout this
    CLI runs from -- applies to the provider's build too. Neither is known for
    any other installation, and then no pin is invented.
    """

    engine = installed_engine()
    checkout = installed_editable_checkout()
    if engine is not None and _valid_engine(engine):
        url, revision = engine[len("git+") :].rsplit("@", 1)
        source = f"{{ git = {_toml_string(url)}, rev = {_toml_string(revision)} }}"
        provider = f"{{ git = {_toml_string(url)}, rev = {_toml_string(revision)} }}"
    elif checkout is not None:
        source = f"{{ path = {_toml_string(str(checkout))}, editable = true }}"
        crate = checkout / "crates" / "ohlryn-provider"
        provider = f"{{ path = {_toml_string(str(crate))} }}"
    else:
        return None
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", destination.resolve().name).strip("-._") or "strategies"
    package = f"{name}-strategies"
    pyproject = _python_project(destination.resolve(), "ohlryn[deploy]", package)
    pyproject += f"""
[tool.uv.workspace]
members = ["crates/strategies"]

# The one Ohlryn pin, for the project and for the provider's build alike (uv
# applies a workspace's sources to its members' build requirements).
# crates/strategies/Cargo.toml pins ohlryn-provider to the same revision;
# `ohlryn doctor` says if the two part.
[tool.uv.sources]
ohlryn = {source}
{_toml_string(package)} = {{ workspace = true }}
"""
    workspace = """[workspace]
members = ["crates/strategies"]
resolver = "3"
"""
    strategies = f"""[package]
name = "strategies"
version = "0.1.0"
edition = "2024"
publish = false

[dependencies]
# The same Ohlryn as pyproject.toml: the provider runs only beside the Ohlryn it compiled.
ohlryn-provider = {provider}
serde_json = "1"
"""
    return {
        "pyproject.toml": pyproject,
        "Cargo.toml": workspace,
        "crates/strategies/Cargo.toml": strategies,
        "crates/strategies/pyproject.toml": provider_crate_pyproject(package, name),
    }


def _lock_crates(destination: Path) -> None:
    """Commit the Rust lock with the project when Cargo can write it now.

    ``uv`` rebuilds the provider when ``Cargo.lock`` changes, so a lock first
    written by the first build would cost a second one; and an unlocked
    workspace resolves differently on every machine.
    """

    cargo = shutil.which("cargo")
    if cargo is None:
        return
    result = subprocess.run(
        [cargo, "generate-lockfile", "--quiet"], cwd=destination, capture_output=True, text=True
    )
    if result.returncode != 0:
        print(f"init: could not write Cargo.lock yet: {result.stderr.strip()}", file=sys.stderr)


def _provider_dependency(root: Path, document: dict, crate_dir: Path) -> str | None:
    """The `ohlryn-provider` dependency matching the project's Ohlryn pin, as TOML.

    A path pin stays relative -- to the crate folder, as Cargo reads it -- so
    the committed manifest names no one's home directory.
    """

    source = document.get("tool", {}).get("uv", {}).get("sources", {}).get("ohlryn")
    if isinstance(source, dict) and "git" in source:
        keys = [key for key in ("rev", "tag", "branch") if key in source]
        fields = [f"git = {_toml_string(source['git'])}"]
        fields += [f"{key} = {_toml_string(source[key])}" for key in keys]
        return "{ " + ", ".join(fields) + " }"
    if isinstance(source, dict) and "path" in source:
        provider = (root / source["path"]).resolve() / "crates" / "ohlryn-provider"
        if Path(source["path"]).is_absolute():
            return f"{{ path = {_toml_string(str(provider))} }}"
        relative = Path(os.path.relpath(provider, crate_dir)).as_posix()
        return f"{{ path = {_toml_string(relative)} }}"
    engine = installed_engine()
    if engine is not None and _valid_engine(engine):
        url, revision = engine[len("git+") :].rsplit("@", 1)
        return f"{{ git = {_toml_string(url)}, rev = {_toml_string(revision)} }}"
    checkout = installed_editable_checkout()
    if checkout is not None:
        return f"{{ path = {_toml_string(str(checkout / 'crates' / 'ohlryn-provider'))} }}"
    commit = packaged_source_commit()
    if commit is not None:
        return f'{{ git = "https://github.com/ohlryn/ohlryn.git", rev = "{commit}" }}'
    return None


def init_provider(project: Path, crate: str | None = None, name: str | None = None) -> int:
    """Set up a provider crate folder in an existing repository.

    Writes the crate's generated ``pyproject.toml`` -- and, for a folder with
    no crate yet, a ``Cargo.toml`` and the starter strategies -- and says what
    the repository's own ``pyproject.toml`` and Cargo workspace still need. It
    never edits a file the repository owns.
    """

    import tomllib

    root = project.resolve()
    try:
        settings_project = find_project(root)
    except ProjectSettingsError as exc:
        print(f"provider init: {exc}", file=sys.stderr)
        return 1
    if settings_project is not None and settings_project.root != root:
        settings_project = None
    if crate is None:
        declared = settings_project.rust if settings_project is not None else None
        crate = declared.relative_to(root).as_posix() if declared else DEFAULT_RUST_CRATE
    try:
        document = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    except FileNotFoundError:
        document = {}
    except tomllib.TOMLDecodeError as exc:
        print(f"provider init: {root / 'pyproject.toml'} is not valid TOML: {exc}", file=sys.stderr)
        return 1
    project_name = document.get("project", {}).get("name") or root.name
    name = name or re.sub(r"[^A-Za-z0-9._-]+", "-", project_name).strip("-._") or "strategies"
    package = f"{name}-strategies"
    crate_dir = (root / crate).resolve()
    if not crate_dir.is_relative_to(root):
        print(f"provider init: {crate_dir} is outside {root}", file=sys.stderr)
        return 1
    settings = crate_dir / "pyproject.toml"
    if settings.exists() and not settings.read_text(encoding="utf-8").startswith(GENERATED_HEADER):
        print(
            f"provider init: {settings} is not one Ohlryn wrote; move it aside first",
            file=sys.stderr,
        )
        return 1
    written: list[Path] = []
    if not (crate_dir / "Cargo.toml").exists():
        dependency = _provider_dependency(root, document, crate_dir)
        if dependency is None:
            print(
                "provider init: no Ohlryn pin to give ohlryn-provider; use a wheel with "
                "a source commit or add [tool.uv.sources] ohlryn to pyproject.toml",
                file=sys.stderr,
            )
            return 1
        (crate_dir / "src").mkdir(parents=True, exist_ok=True)
        (crate_dir / "Cargo.toml").write_text(
            '[package]\nname = "strategies"\nversion = "0.1.0"\nedition = "2024"\n'
            "publish = false\n\n[dependencies]\n"
            "# The same Ohlryn as pyproject.toml: the provider runs only beside the Ohlryn it "
            f'compiled.\nohlryn-provider = {dependency}\nserde_json = "1"\n',
            encoding="utf-8",
        )
        written.append(crate_dir / "Cargo.toml")
        if not (crate_dir / "src" / "lib.rs").exists():
            template = resources.files("ohlryn").joinpath(
                "templates/deploy_starter/crates/strategies/src/lib.rs"
            )
            (crate_dir / "src" / "lib.rs").write_bytes(template.read_bytes())
            written.append(crate_dir / "src" / "lib.rs")
    relative_root = Path(os.path.relpath(root, crate_dir)).as_posix()
    crates = Path(os.path.relpath(crate_dir.parent, root)).as_posix()
    uv = document.get("tool", {}).get("uv", {})
    wheel_version = (
        __version__ if "ohlryn" not in uv.get("sources", {}) and installed_wheel_commit() else None
    )
    settings.write_text(
        provider_crate_pyproject(
            package, name, root=relative_root, crates=crates, wheel_version=wheel_version
        ),
        encoding="utf-8",
    )
    written.append(settings)
    for path in written:
        print(f"wrote {path.relative_to(root)}")

    member = crate_dir.relative_to(root).as_posix()
    if settings_project is not None and settings_project.rust != crate_dir:
        print(f'ohlryn.toml [paths] still needs rust = "{member}"')
    needed = []
    if member not in uv.get("workspace", {}).get("members", ()):
        needed.append(f'[tool.uv.workspace]\nmembers = ["{member}"]')
    if package not in document.get("project", {}).get("dependencies", ()):
        needed.append(f'[project] dependencies: add "{package}"')
    if package not in uv.get("sources", {}):
        needed.append(f"[tool.uv.sources]\n{package} = {{ workspace = true }}")
    if "ohlryn" not in uv.get("sources", {}) and wheel_version is None:
        needed.append(
            '[tool.uv.sources]\nohlryn = { git = "<Ohlryn repository>", rev = "<commit>" }'
        )
    if needed:
        print("pyproject.toml still needs, to install the provider with uv:")
        for item in needed:
            print("  " + item.replace("\n", "\n  "))
    cargo = root / "Cargo.toml"
    if crate_dir != root and cargo.is_file():
        workspace = tomllib.loads(cargo.read_text(encoding="utf-8")).get("workspace", {})
        if member not in workspace.get("members", ()):
            print(f'Cargo.toml [workspace] members still needs "{member}"')
    return 0


def init_project(destination: Path) -> int:
    """Create and commit the starter project; refuse to touch an existing path."""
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
    (destination / "deploy.toml").write_bytes(template.joinpath("deploy.toml").read_bytes())
    (destination / ".gitignore").write_bytes(template.joinpath("gitignore.txt").read_bytes())
    (destination / "README.md").write_bytes(template.joinpath("README.md").read_bytes())
    for name in ("strategies", "configs"):
        shutil.copytree(str(template.joinpath(name)), destination / name)
    provider = _rust_provider_files(destination)
    pyproject = destination / "pyproject.toml"
    if provider is not None:
        settings = settings.replace(
            'strategies = "strategies"\n',
            'strategies = "strategies"\n'
            "# The Rust strategy crate, which is also the `rust` provider's package.\n"
            f"rust = {_toml_string(DEFAULT_RUST_CRATE)}\n",
            1,
        )
    (destination / "ohlryn.toml").write_text(settings, encoding="utf-8")
    if provider is not None:
        shutil.copytree(str(template.joinpath("crates")), destination / "crates")
        for relative, text in provider.items():
            (destination / relative).write_text(text, encoding="utf-8")
        _lock_crates(destination)
    else:
        version = Version(__version__)
        if not version.is_devrelease and version.local is None:
            pyproject.write_text(
                _python_project(destination.resolve(), f"ohlryn[deploy]=={version}"),
                encoding="utf-8",
            )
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
            "README.md",
            "ohlryn.toml",
            "deploy.toml",
            "strategies",
            "configs",
            "env/demo.env.example",
            *(["pyproject.toml"] if pyproject.is_file() else []),
            *(["Cargo.toml", "crates"] if provider is not None else []),
            *(["Cargo.lock"] if (destination / "Cargo.lock").is_file() else []),
        )
        for item in sorted((destination / "data").rglob("*.feather")):
            _run("git", "-C", str(destination), "add", "-f", str(item.relative_to(destination)))
        git = ("git", "-C", str(destination))
        identity: list[str] = []
        for key, default in (("user.name", "Ohlryn"), ("user.email", "ohlryn@example.invalid")):
            configured = subprocess.run(
                [*git, "config", "--get", key], capture_output=True, text=True, check=False
            )
            if not configured.stdout.strip():
                identity.extend(("-c", f"{key}={default}"))
        _run(*git, *identity, "commit", "-qm", "Initialize Ohlryn project")
    except subprocess.CalledProcessError as exc:
        print(f"init: {exc.cmd[0]} failed; inspect {destination} before retrying", file=sys.stderr)
        return 1

    directory = str(destination)
    if directory.startswith("-"):
        directory = f"./{directory}"
    print(
        f"Created {destination}\n\n"
        "Next:\n"
        f"  cd {shlex.quote(directory)}\n"
        "  ohlryn download --config configs/my-strategy.jsonc --start 2024-01-01 --end 2024-04-01\n"
        "  ohlryn backtest --config configs/my-strategy.jsonc --report\n"
        "Then edit strategies/my_strategy.py"
    )
    if provider is None:
        print(
            "No Rust provider setup: this Ohlryn was not installed from Git or an editable "
            "checkout, so there is no commit to pin it to."
        )
    if not pyproject.is_file():
        print(
            f"No pyproject.toml: Ohlryn {__version__} is a development or local build. "
            "Run the demo with this Ohlryn environment, or install a published release "
            "and run ohlryn init in a new directory."
        )
    return 0

"""Small real wheels and Git projects; no trading account or remote host."""

import atexit
import base64
import csv
import hashlib
import io
import shutil
import subprocess
import tempfile
import zipfile
from collections.abc import Callable, Hashable
from pathlib import Path


def run(*args):
    return subprocess.check_output([str(arg) for arg in args], text=True).strip()


def commit(root):
    run("git", "-C", root, "add", ".")
    run(
        "git",
        "-C",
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
    return run("git", "-C", root, "rev-parse", "HEAD")


def verification_run(directory):
    """A run directory holding only the manifest the order gate reads, and its
    ``run_files`` as a sealed candidate attests them."""

    directory.mkdir(parents=True)
    (directory / "manifest.json").write_text('{"run": "fixture"}\n', encoding="utf-8")
    digest = hashlib.sha256((directory / "manifest.json").read_bytes()).hexdigest()
    return directory, {"manifest.json": digest}


#: A real third-party dependency, for the tests that are about installing one.
#: Locking it needs the public index, so a test that passes it is `network`.
INDEX_DEPENDENCY = "packaging==26.0"


def wheel(
    root: Path,
    label="first",
    *,
    name="ohlryn",
    version="0.0.1a0",
    requires_python=">=3.12",
    dependencies: tuple[str, ...] = (),
) -> Path:
    """A minimal wheel built in-process.

    No dependencies unless asked for: the deployment contract takes binary
    dependencies only from the public index, so one dependency makes every
    capsule built from this wheel need the network to lock.
    """

    root.mkdir(parents=True, exist_ok=True)
    info = f"{name}-{version}.dist-info"
    contents = {
        f"{name}/__init__.py": f"LABEL = {label!r}\n".encode(),
        f"{name}/cli.py": f"def main():\n    print({label!r})\n".encode(),
        f"{info}/METADATA": (
            f"Metadata-Version: 2.3\nName: {name}\nVersion: {version}\n"
            f"Requires-Python: {requires_python}\n"
            + "".join(f"Requires-Dist: {dependency}\n" for dependency in dependencies)
        ).encode(),
        f"{info}/WHEEL": b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    record = io.StringIO()
    writer = csv.writer(record, lineterminator="\n")
    for path, data in contents.items():
        sha = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        writer.writerow([path, "sha256=" + sha, len(data)])
    writer.writerow([f"{info}/RECORD", "", ""])
    contents[f"{info}/RECORD"] = record.getvalue().encode()
    output = root / f"{name}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(output, "w") as archive:
        for path, data in sorted(contents.items()):
            archive.writestr(path, data)
    return output


def project(root, engine_wheel):
    root.mkdir()
    run("git", "init", "-q", root)
    (root / "workspace/strategies").mkdir(parents=True)
    (root / "workspace/strategies/sample.py").write_text("import ohlryn\nLABEL = ohlryn.LABEL\n")
    (root / "strategy.json").write_text('{"fixture":true}\n')
    (root / "pyproject.toml").write_text(
        '[project]\nname="external-sample"\nversion="0.1.0"\nrequires-python=">=3.12,<3.13"\n'
        'dependencies=["ohlryn"]\n[tool.uv.sources]\n'
        f'ohlryn={{path="{engine_wheel}"}}\n'
    )
    run("uv", "lock", "--directory", root)
    commit(root)
    return root


_BUILT_CAPSULES: dict[Hashable, Path] = {}


def reused_capsule(output: Path, key: Hashable, build: Callable[[Path], Path]) -> Path:
    """Copy to ``output`` the capsule ``build`` makes for ``key``, building it once.

    A capsule is a pure function of its inputs, and building one -- a Git
    project, a `uv lock`, two `uv export` runs -- is most of what a deployment
    test used to spend. Tests that only need *a* capsule to plan, register or
    roll back share one build per distinct input set; each still gets its own
    copy to read or tamper with. ``build(root)`` builds under the empty
    directory ``root`` and returns the capsule directory it made.

    Two calls with one key get byte-identical capsules. A test that needs two
    different capsules has to say how they differ, in the key and in what
    ``build`` writes -- not rely on the build directory leaking into the lock.
    """

    built = _BUILT_CAPSULES.get(key)
    if built is None:
        root = Path(tempfile.mkdtemp(prefix="ohlryn-test-capsule-"))
        atexit.register(shutil.rmtree, root, True)
        built = _BUILT_CAPSULES[key] = build(root)
    shutil.copytree(built, output)
    return output

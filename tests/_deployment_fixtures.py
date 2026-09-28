"""Small real wheels and Git projects; no trading account or remote host."""

import base64
import csv
import hashlib
import io
import subprocess
import zipfile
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


def wheel(
    root: Path, label="first", *, name="ohlryn", version="0.0.1a0", requires_python=">=3.12"
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    info = f"{name}-{version}.dist-info"
    contents = {
        f"{name}/__init__.py": f"LABEL = {label!r}\n".encode(),
        f"{name}/cli.py": f"def main():\n    print({label!r})\n".encode(),
        f"{info}/METADATA": (
            f"Metadata-Version: 2.3\nName: {name}\nVersion: {version}\n"
            f"Requires-Python: {requires_python}\nRequires-Dist: packaging==26.0\n"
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

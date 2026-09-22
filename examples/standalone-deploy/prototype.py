"""Q0 experiment, deliberately outside the supported deploy CLI."""

import hashlib
import io
import subprocess
import tarfile
from pathlib import Path, PurePosixPath


def run(*args, **kwargs):
    return subprocess.check_output([str(arg) for arg in args], text=True, **kwargs).strip()


def snapshot(project: Path, roots: list[str], destination: Path) -> dict:
    """Copy a clean exact Git revision's declared regular files via git archive."""
    project = project.resolve()
    if run("git", "-C", project, "rev-parse", "--show-toplevel") != str(project):
        raise ValueError("source must be a Git project root")
    if run("git", "-C", project, "status", "--porcelain", "--untracked-files=all"):
        raise ValueError("source project must be clean, with no untracked files")
    roots = sorted(set(roots))
    if not roots:
        raise ValueError("declared source roots required")
    for root in roots:
        path = PurePosixPath(root)
        if (
            path.is_absolute()
            or path.as_posix() != root
            or ".." in path.parts
            or root == "."
            or root.startswith(":")
            or "\\" in root
        ):
            raise ValueError("literal relative source roots required")
        # Ignored files under a source root are not allowed to become invisible imports.
        if run("git", "-C", project, "--literal-pathspecs", "ls-files", "--others", "--", root):
            raise ValueError("untracked or ignored files inside declared source roots")
    revision = run("git", "-C", project, "rev-parse", "HEAD")
    staged = run("git", "-C", project, "--literal-pathspecs", "ls-files", "--stage", "--", *roots)
    if any(line.startswith("160000 ") for line in staged.splitlines()):
        raise ValueError("submodules must be packaged or declared as a separate project")
    files = archive_files(project, revision, roots, destination)
    if not files:
        raise ValueError("source roots must contain tracked files")
    return {"kind": "git", "git_ref": revision, "roots": roots, "files": files}


def archive_files(project, revision, roots, destination):
    archive = subprocess.check_output(
        ["git", "-C", str(project), "--literal-pathspecs", "archive", revision, "--", *roots]
    )
    files = {}
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for member in tar:
            if member.isdir():
                continue
            if not member.isfile():
                raise ValueError("source closure accepts only regular files")
            data = tar.extractfile(member).read()
            path = destination / member.name
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as output:
                output.write(data)
            files[member.name] = hashlib.sha256(data).hexdigest()
    return files


def experiment(output: Path, *, image: str = "python:3.12-slim") -> dict:
    """Probe Linux, build on the operator, then materialize only on Linux."""
    import json
    import shutil

    from ohlryn.deployment import canonical_bytes, dependency_identity, seal, verify_payload

    repository = Path(__file__).resolve().parents[2]
    example = Path(__file__).resolve().parent
    if run("git", "-C", repository, "status", "--porcelain", "--untracked-files=all"):
        raise ValueError("commit the Q0 implementation before building an exact engine wheel")
    if run("uv", "--version").split()[1] != "0.10.3":
        raise ValueError("Q0 requires operator uv 0.10.3")
    output.mkdir(parents=True, exist_ok=False)
    # Resolve the local image tag once. Probe and install use the identical image ID.
    image_id = run("docker", "image", "inspect", image, "--format", "{{.Id}}")
    target_script = repository / "ohlryn/deployment/target.py"
    target = json.loads(
        run(
            "docker",
            "run",
            "--rm",
            "-i",
            image_id,
            "python",
            "-I",
            "-",
            input=target_script.read_text(),
        )
    )
    engine_ref = run("git", "-C", repository, "rev-parse", "HEAD")
    engine_source = output / "engine-source"
    # Build from archived tracked bytes, so ignored files cannot enter the wheel.
    archive_files(repository, engine_ref, ["ohlryn", "pyproject.toml", "README.md"], engine_source)
    wheel_dir = output / "built-wheels"
    wheel_dir.mkdir(parents=True)
    run("uv", "build", "--wheel", "--out-dir", wheel_dir, engine_source)
    built_wheel = next(wheel_dir.glob("ohlryn-*.whl"))
    wheel = output / "input/payload/engine" / built_wheel.name
    wheel.parent.mkdir(parents=True)
    shutil.copyfile(built_wheel, wheel)
    project = output / "external-project"
    shutil.copytree(example / "sample", project)
    # Universal lock is generated on the operator; markers are evaluated for Linux.
    (project / "pyproject.toml").write_text(
        '[project]\nname="standalone-sample"\nversion="0.0.0"\nrequires-python=">=3.12,<3.13"\n'
        'dependencies=["ohlryn", "colorama==0.4.6; sys_platform == \'win32\'"]\n'
        '[project.optional-dependencies]\ndemo=["six==1.17.0"]\n'
        '[tool.uv]\nrequired-version="==0.10.3"\n'
        "[tool.uv.sources]\n" + f"ohlryn={{path={json.dumps(str(wheel))}}}\n"
    )
    run("uv", "lock", "--directory", project)
    export_args = (
        "uv",
        "export",
        "--directory",
        project,
        "--locked",
        "--no-dev",
        "--extra",
        "demo",
        "--no-emit-project",
        "--no-emit-package",
        "ohlryn",
        "--no-header",
        "--no-annotate",
    )
    hashed_export = run(*export_args) + "\n"
    identity = dependency_identity(run(*export_args, "--no-hashes"), target=target, extras=["demo"])
    run("git", "init", "-q", project)
    run("git", "-C", project, "add", ".")
    run(
        "git",
        "-C",
        project,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.test",
        "-c",
        "core.hooksPath=/dev/null",
        "commit",
        "-qm",
        "external strategy fixture",
    )
    payload = output / "input/payload"
    source = snapshot(project, ["workspace"], payload)

    def copy_file(src, name):
        path = payload / name
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, path)
        return hashlib.sha256(path.read_bytes()).hexdigest()

    lock_hash = copy_file(project / "uv.lock", "uv.lock")
    (payload / "requirements.txt").write_text(hashed_export)
    docs = {
        name: copy_file(project / name, name)
        for name in ("pyproject.toml", "strategy.json", "live.json")
    }
    bootstrap = {
        "bootstrap/" + name: copy_file(example / name, "bootstrap/" + name)
        for name in ("bootstrap.py", "verify_install.py")
    }
    bootstrap["bootstrap/target.py"] = copy_file(target_script, "bootstrap/target.py")
    capsule = seal(
        {
            "kind": "runtime-capsule",
            "schema_version": 1,
            "engine": {
                "git_ref": engine_ref,
                "wheel": {
                    "path": "engine/" + wheel.name,
                    "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                },
            },
            "dependencies": {
                **identity,
                "uv_version": "0.10.3",
                "lock": {"path": "uv.lock", "sha256": lock_hash},
                "export": {
                    "path": "requirements.txt",
                    "sha256": hashlib.sha256(hashed_export.encode()).hexdigest(),
                },
            },
            "source": source,
            "documents": docs,
            "bootstrap": bootstrap,
        }
    )
    verify_payload(capsule, payload)
    (output / "input/capsule.json").write_bytes(canonical_bytes(capsule))
    host_output = output / "host-output"
    host_output.mkdir()
    # Trusted operator code passed directly to Python, not loaded from payload.
    # Bootstrap cannot validate itself safely after already starting execution.
    trusted_files = {
        path.relative_to(output / "input").as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in (output / "input").rglob("*")
        if path.is_file()
    }
    result = run(
        "docker",
        "run",
        "--rm",
        "--mount",
        f"type=bind,src={output / 'input'},dst=/input,readonly",
        "--mount",
        f"type=bind,src={host_output},dst=/output",
        image_id,
        "python",
        "-I",
        "-c",
        BOOTSTRAP_GUARD,
        "/input",
        json.dumps(trusted_files),
    )
    evidence = json.loads(result.splitlines()[-1])
    evidence["image_id"] = image_id
    (output / "evidence.json").write_text(json.dumps(evidence, indent=2) + "\n")
    return evidence


BOOTSTRAP_GUARD = """import hashlib,json,subprocess,sys
from pathlib import Path
root=Path(sys.argv[1])
expected=json.loads(sys.argv[2])
actual={}
for path in root.rglob('*'):
    if path.is_symlink():
        raise ValueError('payload symlink')
    if not path.is_dir():
        actual[path.relative_to(root).as_posix()]=hashlib.sha256(path.read_bytes()).hexdigest()
if actual!=expected:
    raise ValueError('capsule or bootstrap bytes changed before execution')
subprocess.run([sys.executable,'-I',str(root/'payload/bootstrap/bootstrap.py'),str(root/'payload'),str(root/'capsule.json'),'/output'],check=True)
"""


if __name__ == "__main__":
    import argparse
    import json

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="new disposable directory (must not exist)")
    parser.add_argument("--image", default="python:3.12-slim", help="locally available Linux image")
    args = parser.parse_args()
    print(json.dumps(experiment(args.output.resolve(), image=args.image), indent=2))

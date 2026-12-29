"""Operator wrappers for the same standalone bootstrap used on a clean host."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

from .bootstrap import uv_environment
from .contract import read_artifact, verify, verify_payload
from .integrity import BOOTSTRAP_GUARD


def bootstrap_command(
    directory: Path, *, expected_digest: str, python: str, arguments: list[str]
) -> list[str]:
    """Return an argv after schema/payload validation; transports may map paths explicitly."""
    capsule = read_artifact(directory / "capsule.json")
    if capsule["kind"] != "runtime-capsule" or capsule["digest"] != expected_digest:
        raise ValueError("capsule differs from reviewed identity")
    verify_payload(capsule, directory / "payload")
    name = "bootstrap/host.pyz"
    if name not in capsule["bootstrap"]:
        raise ValueError("capsule has no supported standalone bootstrap")
    return [
        python,
        "-I",
        "-S",
        "-B",
        "-c",
        BOOTSTRAP_GUARD,
        str(directory / "payload" / name),
        capsule["bootstrap"][name],
        *arguments,
    ]


def materialize_capsule(
    directory: Path,
    root: Path,
    *,
    expected_digest: str,
    python: str = sys.executable,
    uv: str = "uv",
    show_install_details: bool = True,
) -> dict:
    """Materialize locally; a remote host uses the identical shipped bootstrap."""
    executable = shutil.which(uv)
    if executable is None:
        raise ValueError("pinned uv must be provisioned on the host")
    command = bootstrap_command(
        directory,
        expected_digest=expected_digest,
        python=python,
        arguments=[
            "materialize",
            "--capsule",
            str(directory),
            "--root",
            str(root),
            "--digest",
            expected_digest,
            "--uv",
            executable,
        ],
    )
    result = json.loads(
        subprocess.check_output(
            command,
            text=True,
            env=uv_environment(),
            stderr=None if show_install_details else subprocess.PIPE,
        )
    )
    verify(result["receipt"])
    return result


def inspect_materialization(release: str | Path, *, python: str = sys.executable) -> dict:
    """Read-only local inspection, including immutable layer and payload bytes."""
    release = Path(release)
    capsule = read_artifact(release / "capsule.json")
    command = bootstrap_command(
        release,
        expected_digest=capsule["digest"],
        python=python,
        arguments=["inspect", "--release", str(release), "--digest", capsule["digest"]],
    )
    inspected = subprocess.run(
        command, check=True, capture_output=True, text=True, env=uv_environment()
    )
    result = json.loads(inspected.stdout)
    verify(result["receipt"])
    return result

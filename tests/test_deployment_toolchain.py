"""The uv the test group pins is the uv a deploy pins."""

from __future__ import annotations

import re
import subprocess
import tomllib
from pathlib import Path


def test_the_test_group_pins_the_uv_release_capsules_are_built_and_materialized_with() -> None:
    from ohlryn.deployment._host import UV_VERSION

    pyproject = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    pins = [
        match.group(1)
        for requirement in pyproject["dependency-groups"]["test"]
        if (match := re.fullmatch(r"uv==(\S+)", requirement))
    ]

    assert pins == [UV_VERSION]


def test_deploy_extra_installs_runtime_without_developer_tools() -> None:
    repository = Path(__file__).parents[1]
    exported = subprocess.run(
        [
            "uv",
            "export",
            "--locked",
            "--no-dev",
            "--extra",
            "deploy",
            "--no-hashes",
            "--no-emit-package",
            "ohlryn",
            "--no-header",
            "--no-annotate",
        ],
        cwd=repository,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    packages = {line.split("==", 1)[0] for line in exported.splitlines() if "==" in line}

    assert {"httpx", "aiohttp", "websockets", "fastapi", "uvicorn"} <= packages
    assert not {"pytest", "mypy", "mkdocs"} & packages


def test_the_builder_defaults_to_the_release_the_host_accepts() -> None:
    import inspect

    from ohlryn.deployment._host import UV_VERSION
    from ohlryn.deployment.builder import build_capsule

    assert inspect.signature(build_capsule).parameters["uv_version"].default == UV_VERSION

"""The uv the test extra pins is the uv a deploy pins."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path


def test_the_test_extra_pins_the_uv_release_capsules_are_built_and_materialized_with() -> None:
    from ohlryn.deployment._host import UV_VERSION

    pyproject = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    pins = [
        match.group(1)
        for requirement in pyproject["project"]["optional-dependencies"]["test"]
        if (match := re.fullmatch(r"uv==(\S+)", requirement))
    ]

    assert pins == [UV_VERSION]


def test_the_builder_defaults_to_the_release_the_host_accepts() -> None:
    import inspect

    from ohlryn.deployment._host import UV_VERSION
    from ohlryn.deployment.builder import build_capsule

    assert inspect.signature(build_capsule).parameters["uv_version"].default == UV_VERSION

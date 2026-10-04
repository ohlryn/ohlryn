"""The ``ohlryn`` version is declared twice and must say one thing."""

import tomllib
from pathlib import Path

from ohlryn import __version__


def test_package_metadata_and_module_declare_the_same_version():
    pyproject = Path(__file__).parents[1] / "pyproject.toml"
    assert tomllib.loads(pyproject.read_text())["project"]["version"] == __version__

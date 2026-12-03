"""The installed distribution and runtime manifest use the same version."""

from importlib.metadata import version

import pytest

from ohlryn import __version__
from ohlryn.cli import main


def test_package_metadata_and_runtime_use_the_same_version(capsys):
    installed_version = version("ohlryn")
    assert __version__ == installed_version

    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])

    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == f"ohlryn {installed_version}"

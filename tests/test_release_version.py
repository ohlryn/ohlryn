"""The installed distribution and runtime manifest use the same version."""

from importlib.metadata import version

from ohlryn import __version__


def test_package_metadata_and_runtime_use_the_same_version():
    assert version("ohlryn") == __version__

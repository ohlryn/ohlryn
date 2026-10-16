"""A candidate check's runtime root: leased while a build uses it, swept after.

Fabricates layers the way ``test_deployment_gc.py`` does; a real ``uv``-backed
materialization is ``test_host_materializer.py``'s concern.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from test_deployment_gc import _fake_layer, _fake_layers_for
from test_deployment_registry import _fake_release, _variant_capsule

from ohlryn.deployment._host import (
    VERIFY_KEEP_SECONDS,
    _dependency_key,
    _seal,
    _take_lease,
    release_lease,
)

_LEASE = "a" * 32
_OTHER = "b" * 32
_UNUSED = VERIFY_KEEP_SECONDS + 3600


def _released(root: Path, capsule: dict, *, idle: float | None) -> Path:
    """A complete release and its layers, last used ``idle`` seconds ago."""

    release = _fake_release(root, capsule)
    (release / ".complete.json").write_bytes(b"{}")
    _fake_layers_for(root, capsule, age_seconds=idle)
    if idle is not None:
        stamp = time.time() - idle
        os.utime(release / ".complete.json", (stamp, stamp))
    for name in ("dependencies", "wheels", "releases"):
        (root / name).mkdir(exist_ok=True)
    return release


def _layers(root: Path, capsule: dict) -> tuple[Path, Path]:
    return (
        root / "wheels" / capsule["engine"]["wheel"]["sha256"],
        root / "dependencies" / _dependency_key(capsule),
    )


def test_what_nobody_used_for_the_keep_period_goes_with_its_layers(tmp_path: Path) -> None:
    capsule = _variant_capsule()
    release = _released(tmp_path, capsule, idle=_UNUSED)
    _seal(release)

    result = release_lease(tmp_path, _LEASE)

    assert result["removed"] == {"releases": 1, "wheels": 1, "dependencies": 1}
    assert not release.exists()
    assert not any(path.exists() for path in _layers(tmp_path, capsule))
    assert sorted(path.name for path in (tmp_path / "releases").iterdir()) == []


def test_a_recently_used_environment_is_kept_for_the_next_build(tmp_path: Path) -> None:
    capsule = _variant_capsule()
    release = _released(tmp_path, capsule, idle=60)

    assert release_lease(tmp_path, _LEASE)["removed"] == {
        "releases": 0,
        "wheels": 0,
        "dependencies": 0,
    }
    assert release.exists()
    assert all(path.exists() for path in _layers(tmp_path, capsule))


def test_another_builds_lease_keeps_its_release_however_old(tmp_path: Path) -> None:
    capsule = _variant_capsule()
    release = _released(tmp_path, capsule, idle=_UNUSED)
    _take_lease(tmp_path, _OTHER, capsule)
    # Taking a lease marks the layers used; age them again to prove the lease
    # alone is what keeps them.
    for path in (release, *_layers(tmp_path, capsule)):
        os.utime(path / ".complete.json", (0, 0))

    release_lease(tmp_path, _LEASE)

    assert release.exists()
    assert all(path.exists() for path in _layers(tmp_path, capsule))
    assert (tmp_path / "leases" / f"{_OTHER}.json").exists()


def test_releasing_a_lease_lets_the_next_sweep_take_what_it_held(tmp_path: Path) -> None:
    capsule = _variant_capsule()
    release = _released(tmp_path, capsule, idle=_UNUSED)
    _take_lease(tmp_path, _LEASE, capsule)
    for path in (release, *_layers(tmp_path, capsule)):
        os.utime(path / ".complete.json", (0, 0))

    release_lease(tmp_path, _LEASE)

    assert not (tmp_path / "leases" / f"{_LEASE}.json").exists()
    assert not release.exists()


def test_a_lease_a_dead_build_left_expires(tmp_path: Path) -> None:
    capsule = _variant_capsule()
    release = _released(tmp_path, capsule, idle=_UNUSED)
    _take_lease(tmp_path, _OTHER, capsule)
    for path in (release, *_layers(tmp_path, capsule)):
        os.utime(path / ".complete.json", (0, 0))
    os.utime(tmp_path / "leases" / f"{_OTHER}.json", (0, 0))

    release_lease(tmp_path, _LEASE)

    assert not (tmp_path / "leases" / f"{_OTHER}.json").exists()
    assert not release.exists()


def test_taking_a_lease_marks_the_release_and_its_layers_used(tmp_path: Path) -> None:
    capsule = _variant_capsule()
    release = _released(tmp_path, capsule, idle=_UNUSED)

    _take_lease(tmp_path, _LEASE, capsule)

    for path in (release, *_layers(tmp_path, capsule)):
        assert time.time() - (path / ".complete.json").stat().st_mtime < 60


def test_a_layer_a_kept_release_needs_stays_however_old(tmp_path: Path) -> None:
    capsule = _variant_capsule()
    _released(tmp_path, capsule, idle=60)
    for path in _layers(tmp_path, capsule):
        os.utime(path / ".complete.json", (0, 0))
    stray = _fake_layer(tmp_path, "wheels", "f" * 64, age_seconds=_UNUSED)

    release_lease(tmp_path, _LEASE)

    assert all(path.exists() for path in _layers(tmp_path, capsule))
    assert not stray.exists()


def test_a_release_it_cannot_classify_stops_the_layer_sweep(tmp_path: Path) -> None:
    capsule = _variant_capsule()
    _released(tmp_path, capsule, idle=_UNUSED)
    (tmp_path / "releases" / ("c" * 64)).mkdir()  # no completion marker
    stray = _fake_layer(tmp_path, "wheels", "f" * 64, age_seconds=_UNUSED)

    result = release_lease(tmp_path, _LEASE)

    assert result["removed"]["releases"] == 1
    assert stray.exists()
    assert (tmp_path / "releases" / ("c" * 64)).exists()


def test_an_interrupted_install_is_left_for_the_next_one_to_recover(tmp_path: Path) -> None:
    capsule = _variant_capsule()
    _released(tmp_path, capsule, idle=_UNUSED)
    unfinished = tmp_path / "dependencies" / ("d" * 64)
    unfinished.mkdir()
    debris = tmp_path / "wheels" / ".pending-xyz"
    debris.mkdir()

    release_lease(tmp_path, _LEASE)

    assert unfinished.exists()
    assert not debris.exists()


def test_a_root_never_created_is_left_alone(tmp_path: Path) -> None:
    assert release_lease(tmp_path / "absent", _LEASE) == {"removed": {}}
    assert not (tmp_path / "absent").exists()


def test_a_malformed_lease_is_refused(tmp_path: Path) -> None:
    _released(tmp_path, _variant_capsule(), idle=60)

    with pytest.raises(ValueError, match="lease"):
        release_lease(tmp_path, "../registry/bot")


def test_a_capsule_built_before_bytecode_keeps_the_key_it_always_had() -> None:
    from test_deployment_contract import capsule_fixture

    from ohlryn.deployment import digest, seal

    old = capsule_fixture()
    deps = old["dependencies"]
    assert "bytecode" not in deps
    # The formula every release materialized so far was named by.
    assert _dependency_key(old) == digest(
        {
            "graph": deps["dependency_digest"],
            "uv": deps["uv_version"],
            "export": deps["export"]["sha256"],
        }
    )

    unsigned = {key: value for key, value in old.items() if key != "digest"}
    marked = seal({**unsigned, "dependencies": {**deps, "bytecode": "compiled"}})
    assert _dependency_key(marked) != _dependency_key(old)
    # The marker is outside what the dependency digest and a receipt cover.
    assert marked["dependencies"]["dependency_digest"] == deps["dependency_digest"]


def test_only_the_compiled_bytecode_layout_is_accepted() -> None:
    from test_deployment_contract import capsule_fixture

    from ohlryn.deployment import seal

    old = capsule_fixture()
    unsigned = {key: value for key, value in old.items() if key != "digest"}
    with pytest.raises(ValueError, match="invalid deployment artifact"):
        seal({**unsigned, "dependencies": {**old["dependencies"], "bytecode": "lazy"}})

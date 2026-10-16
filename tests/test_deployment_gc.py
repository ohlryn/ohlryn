"""Reclaim releases, wheels and dependency layers nothing still needs.

Fabricates the on-disk layers the same way ``test_deployment_registry.py``
fabricates a release: a real ``uv``-backed materialization is a different
subsystem's concern (``test_host_materializer.py``).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from test_deployment_contract import capsule_fixture
from test_deployment_registry import _candidate, _fake_release, _variant_capsule

from ohlryn.deployment import activate, collect, collect_garbage, prepare
from ohlryn.deployment._host import _dependency_key


def _fake_layer(root: Path, subdirectory: str, name: str, *, age_seconds: float | None) -> Path:
    """A completed layer directory, its marker backdated if an age is given."""

    layer = root / subdirectory / name
    layer.mkdir(parents=True, exist_ok=True)
    marker = layer / ".complete.json"
    marker.write_bytes(b"{}")
    if age_seconds is not None:
        stamp = marker.stat().st_mtime - age_seconds
        os.utime(marker, (stamp, stamp))
    return layer


def _fake_layers_for(root: Path, capsule: dict, *, age_seconds: float | None) -> None:
    """The wheel and dependency layers a release's own capsule would need."""

    _fake_layer(root, "wheels", capsule["engine"]["wheel"]["sha256"], age_seconds=age_seconds)
    _fake_layer(root, "dependencies", _dependency_key(capsule), age_seconds=age_seconds)


_OLD = 7200.0  # well past the default one-hour grace period
_FRESH = 60.0  # well inside it


def test_collect_defers_everything_within_the_grace_period(tmp_path: Path) -> None:
    capsule = _variant_capsule()
    release = _fake_release(tmp_path, capsule)
    (release / ".complete.json").write_bytes(b"{}")
    _fake_layers_for(tmp_path, capsule, age_seconds=_FRESH)

    plan = collect(tmp_path, min_age_seconds=3600)

    assert plan["releases"]["removable"] == []
    assert capsule["digest"] in plan["releases"]["deferred"]
    assert plan["wheels"]["removable"] == []
    assert plan["dependencies"]["removable"] == []


def test_collect_garbage_removes_an_old_unprotected_release_and_its_layers(
    tmp_path: Path,
) -> None:
    capsule = _variant_capsule()
    release = _fake_release(tmp_path, capsule)
    (release / ".complete.json").write_bytes(b"{}")
    os.utime(release / ".complete.json", (0, 0))  # ancient
    _fake_layers_for(tmp_path, capsule, age_seconds=_OLD)

    removed = collect_garbage(tmp_path, min_age_seconds=3600)

    assert removed["releases"]["removable"] == [capsule["digest"]]
    assert not release.exists()
    assert not (tmp_path / "wheels" / capsule["engine"]["wheel"]["sha256"]).exists()
    assert not (tmp_path / "dependencies" / _dependency_key(capsule)).exists()


def test_collect_garbage_keeps_a_protected_release_and_its_layers_even_if_old(
    tmp_path: Path,
) -> None:
    capsule = _variant_capsule()
    candidate = _candidate(capsule)
    release = _fake_release(tmp_path, capsule)
    (release / ".complete.json").write_bytes(b"{}")
    os.utime(release / ".complete.json", (0, 0))
    _fake_layers_for(tmp_path, capsule, age_seconds=_OLD)

    prepare(tmp_path, "bot-a", candidate)
    activate(tmp_path, "bot-a", candidate["digest"])

    removed = collect_garbage(tmp_path, min_age_seconds=3600)

    assert removed["releases"]["removable"] == []
    assert release.exists()
    assert (tmp_path / "wheels" / capsule["engine"]["wheel"]["sha256"]).exists()
    assert (tmp_path / "dependencies" / _dependency_key(capsule)).exists()


def test_collect_defers_an_incomplete_release_regardless_of_age(tmp_path: Path) -> None:
    capsule = _variant_capsule()
    release = _fake_release(tmp_path, capsule)  # no .complete.json at all

    plan = collect(tmp_path, min_age_seconds=0)

    assert plan["releases"]["removable"] == []
    assert capsule["digest"] in plan["releases"]["deferred"]
    assert release.exists()


def test_collect_defers_a_symlinked_release_regardless_of_age(tmp_path: Path) -> None:
    capsule = _variant_capsule()
    real = _fake_release(tmp_path, capsule)
    (real / ".complete.json").write_bytes(b"{}")
    os.utime(real / ".complete.json", (0, 0))
    real.rename(tmp_path / "elsewhere")
    (tmp_path / "releases" / capsule["digest"]).symlink_to(tmp_path / "elsewhere")

    plan = collect(tmp_path, min_age_seconds=0)

    assert plan["releases"]["removable"] == []
    assert capsule["digest"] in plan["releases"]["deferred"]


def test_collect_defers_a_release_whose_name_disagrees_with_its_own_digest(
    tmp_path: Path,
) -> None:
    capsule = _variant_capsule()
    _fake_release(tmp_path, capsule)  # establishes ownership and a correctly-named release
    mismatched = tmp_path / "releases" / ("0" * 64)
    mismatched.mkdir(parents=True)
    (mismatched / "capsule.json").write_bytes(json.dumps(capsule).encode())
    (mismatched / ".complete.json").write_bytes(b"{}")
    os.utime(mismatched / ".complete.json", (0, 0))

    plan = collect(tmp_path, min_age_seconds=0)

    assert "0" * 64 not in plan["releases"]["removable"]
    assert "0" * 64 in plan["releases"]["deferred"]
    assert plan["wheels"]["removable"] == []
    assert plan["dependencies"]["removable"] == []


def test_a_leftover_pending_staging_directory_never_blocks_layer_collection(
    tmp_path: Path,
) -> None:
    """A killed materialize() can leave a `.pending-*` staging dir behind; it
    never published anything a release or registry entry could name, so it
    must not be mistaken for an unresolvable release that halts all layer GC."""

    capsule = _variant_capsule()
    release = _fake_release(tmp_path, capsule)
    (release / ".complete.json").write_bytes(b"{}")
    os.utime(release / ".complete.json", (0, 0))
    _fake_layers_for(tmp_path, capsule, age_seconds=_OLD)  # old, unprotected: should be collected
    stale_pending = tmp_path / "releases" / ".pending-abc123"
    (stale_pending / "release").mkdir(parents=True)
    (stale_pending / "release" / ".complete.json").write_bytes(b"{}")

    removed = collect_garbage(tmp_path, min_age_seconds=3600)

    assert removed["releases"]["removable"] == [capsule["digest"]]
    assert not (tmp_path / "wheels" / capsule["engine"]["wheel"]["sha256"]).exists()
    assert not (tmp_path / "dependencies" / _dependency_key(capsule)).exists()
    assert stale_pending.exists()  # left alone -- not this module's mess to clean


def test_a_release_only_deferred_by_the_grace_period_still_protects_its_layers(
    tmp_path: Path,
) -> None:
    """The exact gap an independent review reproduced: a release too young to
    remove kept its own directory, but its wheel and dependency layers -- old
    cache hits from an earlier build -- were swept out from under it."""

    capsule = _variant_capsule()
    release = _fake_release(tmp_path, capsule)
    (release / ".complete.json").write_bytes(b"{}")  # fresh: within the grace period
    _fake_layers_for(tmp_path, capsule, age_seconds=_OLD)  # but its layers are old cache hits

    removed = collect_garbage(tmp_path, min_age_seconds=3600)

    assert removed["releases"]["removable"] == []
    assert removed["wheels"]["removable"] == []
    assert removed["dependencies"]["removable"] == []
    assert (tmp_path / "wheels" / capsule["engine"]["wheel"]["sha256"]).exists()
    assert (tmp_path / "dependencies" / _dependency_key(capsule)).exists()


def test_an_unresolvable_release_defers_the_entire_layer_sweep(tmp_path: Path) -> None:
    """A release GC cannot classify might need any wheel or dependency on this
    root; nothing is guessed at while it remains unresolved."""

    capsule = _variant_capsule()
    release = _fake_release(tmp_path, capsule)  # incomplete: no .complete.json
    _fake_layers_for(tmp_path, capsule, age_seconds=_OLD)  # old, unprotected, otherwise removable

    plan = collect(tmp_path, min_age_seconds=0)

    assert release.exists()
    assert plan["wheels"]["removable"] == []
    assert capsule["engine"]["wheel"]["sha256"] in plan["wheels"]["deferred"]
    assert plan["dependencies"]["removable"] == []
    assert _dependency_key(capsule) in plan["dependencies"]["deferred"]


def test_a_wheel_source_capsules_strategy_wheel_is_protected_too(tmp_path: Path) -> None:
    capsule = _variant_capsule()
    capsule = {
        **{key: value for key, value in capsule.items() if key != "digest"},
        "source": {"kind": "wheel", "wheel": {"path": "strategy/x.whl", "sha256": "7" * 64}},
    }
    from ohlryn.deployment import seal

    capsule = seal(capsule)
    candidate = _candidate(capsule)
    release = _fake_release(tmp_path, capsule)
    (release / ".complete.json").write_bytes(b"{}")
    os.utime(release / ".complete.json", (0, 0))
    _fake_layers_for(tmp_path, capsule, age_seconds=_OLD)
    _fake_layer(tmp_path, "wheels", "7" * 64, age_seconds=_OLD)  # the strategy wheel

    prepare(tmp_path, "bot-a", candidate)
    activate(tmp_path, "bot-a", candidate["digest"])
    removed = collect_garbage(tmp_path, min_age_seconds=3600)

    assert removed["wheels"]["removable"] == []
    assert (tmp_path / "wheels" / ("7" * 64)).exists()


def test_collect_garbage_cleans_an_orphaned_trash_entry_from_an_interrupted_run(
    tmp_path: Path,
) -> None:
    """A crash between rename-to-trash and rmtree must not leave the orphan
    forever, or silently block classification of anything sharing its parent
    directory."""

    from ohlryn.deployment._host import OWNER
    from ohlryn.deployment.integrity import canonical_bytes

    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / ".owner.json").write_bytes(canonical_bytes(OWNER))
    stray = tmp_path / "releases" / f".trash-{'a' * 32}"
    stray.mkdir(parents=True)
    (stray / "leftover").write_bytes(b"x")

    plan = collect_garbage(tmp_path, min_age_seconds=0)

    assert not stray.exists()
    assert plan["releases"]["removable"] == []
    assert plan["releases"]["deferred"] == []


def test_collect_garbage_is_computed_and_acted_on_under_one_lock(tmp_path: Path) -> None:
    """Two calls in a row must each see a consistent, current reference set."""

    capsule = _variant_capsule()
    release = _fake_release(tmp_path, capsule)
    (release / ".complete.json").write_bytes(b"{}")
    os.utime(release / ".complete.json", (0, 0))
    _fake_layers_for(tmp_path, capsule, age_seconds=_OLD)

    first = collect_garbage(tmp_path, min_age_seconds=3600)
    second = collect_garbage(tmp_path, min_age_seconds=3600)

    assert first["releases"]["removable"] == [capsule["digest"]]
    assert second["releases"]["removable"] == []  # already gone, nothing left to remove


def test_collect_garbage_keeps_a_release_its_caller_protects_without_a_registry(
    tmp_path: Path,
) -> None:
    kept, dropped = _variant_capsule(), capsule_fixture()
    for capsule in (kept, dropped):
        release = _fake_release(tmp_path, capsule)
        (release / ".complete.json").write_bytes(b"{}")
        os.utime(release / ".complete.json", (0, 0))
        _fake_layers_for(tmp_path, capsule, age_seconds=_OLD)

    removed = collect_garbage(
        tmp_path, min_age_seconds=3600, protected_capsules=frozenset({kept["digest"]})
    )

    assert removed["releases"]["removable"] == [dropped["digest"]]
    assert (tmp_path / "releases" / kept["digest"]).exists()
    assert (tmp_path / "wheels" / kept["engine"]["wheel"]["sha256"]).exists()
    assert not (tmp_path / "wheels" / dropped["engine"]["wheel"]["sha256"]).exists()
    # The two share one dependency closure, which the kept release still needs.
    assert (tmp_path / "dependencies" / _dependency_key(kept)).exists()

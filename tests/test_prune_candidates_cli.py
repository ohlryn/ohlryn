"""``ohlryn prune-candidates``: explicit, never automatic, removal of run
artifacts for candidates no bot in the manifest currently deploys."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from test_candidate_comparison import _candidate_into, _manifest

from ohlryn.application.root import resolve_ohlryn_root
from ohlryn.cli import main
from ohlryn.deployment import local_store

_REAL_RUN = subprocess.run


def _stub_remote_registry(monkeypatch: pytest.MonkeyPatch, entries: dict[str, dict] | None = None):
    """Fake every ``ssh ... cat .../registry/<bot>.json`` this command makes,
    so no test here reaches a network. ``entries`` maps bot name to the
    registry entry dict that bot's host should answer with; a bot not in
    ``entries`` gets ``null`` (no registry entry yet), matching a fresh host.
    """

    entries = entries or {}

    def fake_run(argv: tuple[str, ...], **kwargs: object) -> subprocess.CompletedProcess:
        if tuple(argv[:2]) == ("ssh", "-G"):
            return _REAL_RUN(argv, **kwargs)  # local config lookup, never a connection
        assert argv[0] == "ssh"
        script = argv[2]
        bot = next((name for name in entries if f"/{name}.json" in script), None)
        stdout = json.dumps(entries[bot]) if bot is not None else "null"
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    monkeypatch.setattr("ohlryn.application.live.remote_materialize.subprocess.run", fake_run)


def test_prune_candidates_removes_artifacts_no_bot_currently_deploys(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = resolve_ohlryn_root("local").candidates
    old = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    active = _candidate_into(store, tmp_path / "build-2", stake_amount=200.0)
    for candidate in (old, active):
        local_store.publish_run_artifact(
            store, candidate["digest"], _run_directory_fixture(tmp_path, candidate["digest"])
        )
    manifest_path = _manifest(tmp_path, store, active)
    # A real ``--yes`` deploy would have written this ref; pruning protects
    # by the store's own refs now, not by this manifest's candidate_digest.
    local_store.write_deploy_ref(store, "bot-a", active["digest"])

    _stub_remote_registry(monkeypatch)
    assert main(["prune-candidates", "--deploy", str(manifest_path)]) == 0

    out = capsys.readouterr().out
    assert old["digest"] in out
    assert active["digest"] not in out
    assert not local_store.run_artifact_directory(store, old["digest"]).exists()
    assert local_store.run_artifact_directory(store, active["digest"]).is_dir()


def test_prune_candidates_protects_a_candidate_deployed_by_a_different_manifest(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two manifests (paper vs live, say) can name the same candidate_root
    for different bots. Pruning with only one must not delete what the
    other's real deploy still points at -- the store's own refs are what
    decide this, not whichever single manifest happens to be on hand."""

    from _bot_configs import write_manifest, write_split_bot

    store = tmp_path / "store"
    protected = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    local_store.publish_run_artifact(
        store, protected["digest"], _run_directory_fixture(tmp_path, protected["digest"])
    )
    # Manifest B (not passed to this prune invocation) deployed "protected"
    # for its own bot -- recorded in the store, not in manifest A below.
    local_store.write_deploy_ref(store, "bot-b", protected["digest"])

    write_split_bot(tmp_path / "docs-a")
    manifest_a = write_manifest(
        tmp_path,
        name="manifest-a.jsonc",
        bots={
            "bot-a": {
                "config": "docs-a/strategy.jsonc",
                "live": "docs-a/live.jsonc",
                "server": "server1",
                "candidate_root": str(store),
            }
        },
        servers={
            "server1": {
                "host": "ohlryn@10.0.1.20",
                "root": "/srv/ohlryn",
            }
        },
    )

    _stub_remote_registry(monkeypatch)
    assert main(["prune-candidates", "--deploy", str(manifest_a)]) == 0

    out = capsys.readouterr().out
    assert "nothing to prune" in out
    assert local_store.run_artifact_directory(store, protected["digest"]).is_dir()


def test_prune_candidates_protects_a_remote_retained_rollback_candidate(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exact gap this Work Brief's Q6 rehearsal found for real: a
    candidate that became ``retained`` (a valid rollback target) on the
    ACTUAL target host, but was never the local ``refs/`` marker's digest
    (that only ever names the latest activated one) -- had its run artifact
    deleted by the very next prune. The keep-set must include everything the
    bot's real remote registry entry still names, not just its local ref."""

    store = tmp_path / "store"
    active = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    retained = _candidate_into(store, tmp_path / "build-2", stake_amount=200.0)
    for candidate in (active, retained):
        local_store.publish_run_artifact(
            store, candidate["digest"], _run_directory_fixture(tmp_path, candidate["digest"])
        )
    local_store.write_deploy_ref(store, "bot-a", active["digest"])
    manifest_path = _manifest(tmp_path, store, active)

    _stub_remote_registry(
        monkeypatch,
        {
            "bot-a": {
                "kind": "installed-release-registry-entry",
                "bot": "bot-a",
                "pending": None,
                "active": {
                    "candidate_digest": active["digest"],
                    "activated_at": "2026-01-01T00:00:00Z",
                },
                "retained": [
                    {
                        "candidate_digest": retained["digest"],
                        "retained_at": "2026-01-01T00:00:00Z",
                    }
                ],
                "retired": [],
            }
        },
    )
    assert main(["prune-candidates", "--deploy", str(manifest_path)]) == 0

    out = capsys.readouterr().out
    assert "nothing to prune" in out
    assert local_store.run_artifact_directory(store, retained["digest"]).is_dir()
    assert local_store.run_artifact_directory(store, active["digest"]).is_dir()


def test_prune_candidates_refuses_to_prune_when_the_remote_registry_is_unreadable(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ssh failure must not be silently treated as "nothing else to
    protect" -- that is exactly how a retained candidate's run artifact
    would get pruned by mistake. Refuse this store's prune outright."""

    store = tmp_path / "store"
    active = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    local_store.publish_run_artifact(
        store, active["digest"], _run_directory_fixture(tmp_path, active["digest"])
    )
    local_store.write_deploy_ref(store, "bot-a", active["digest"])

    def fake_run(argv, **kwargs):
        if tuple(argv[:2]) == ("ssh", "-G"):
            return _REAL_RUN(argv, **kwargs)  # local config lookup, never a connection
        raise subprocess.CalledProcessError(255, argv, stderr="ssh: connection refused")

    monkeypatch.setattr("ohlryn.application.live.remote_materialize.subprocess.run", fake_run)
    manifest_path = _manifest(tmp_path, store, active)

    assert main(["prune-candidates", "--deploy", str(manifest_path)]) == 1

    err = capsys.readouterr().err
    assert "refusing to prune" in err
    assert local_store.run_artifact_directory(store, active["digest"]).is_dir()


def test_prune_candidates_reports_nothing_to_prune(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    active = _candidate_into(store, tmp_path / "build-1", stake_amount=100.0)
    manifest_path = _manifest(tmp_path, store, active)

    _stub_remote_registry(monkeypatch)
    assert main(["prune-candidates", "--deploy", str(manifest_path)]) == 0

    assert "nothing to prune" in capsys.readouterr().out


def test_prune_candidates_with_no_candidate_bots_is_a_no_op(tmp_path: Path, capsys) -> None:
    from _bot_configs import write_manifest, write_split_bot

    write_split_bot(tmp_path / "docs")
    manifest_path = write_manifest(
        tmp_path, bots={"bot-a": {"config": "docs/strategy.jsonc", "live": "docs/live.jsonc"}}
    )

    assert main(["prune-candidates", "--deploy", str(manifest_path)]) == 0

    assert "nothing to prune" in capsys.readouterr().out


def _run_directory_fixture(tmp_path: Path, digest: str) -> Path:
    directory = tmp_path / f"run-{digest[:12]}"
    directory.mkdir()
    (directory / "trades.jsonl").write_text("{}\n")
    return directory

"""What each ``build-candidate`` stage says it reused or did afresh.

The stage sequence runs for real; every collaborator that would build,
install, ssh or backtest is replaced by a stand-in that reports what a first
build -- nothing kept yet -- and a second one -- everything kept -- would.
The real paths are covered where each collaborator is tested.
"""

from __future__ import annotations

import io
import json
import re
import subprocess
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

import ohlryn.application.live.build_candidate as build_candidate
from ohlryn.application.live.candidate_progress import CandidateProgress
from ohlryn.deployment import EngineWheel

_INPUTS = {"data_digest": "d" * 64, "as_of": "2026-10-16T21:32:47Z", "files": {"a": "1", "b": "2"}}


def _stand_ins(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, kept: bool) -> None:
    capsules = iter(({"digest": "c" * 64}, {"digest": "e" * 64}))
    engine = EngineWheel(path=tmp_path / "ohlryn.whl", sha256="0" * 64, git_ref="f" * 40)

    @contextmanager
    def runtime(_root):
        yield tmp_path / "verify-runtime"

    def verify(_server, _capsule, *, progress, outcome, **_kwargs):
        outcome["environment"] = "reused" if kept else "installed"
        outcome["seeded"] = 0 if kept else 2
        for index, status in enumerate(("unchanged", "updated"), start=1):
            progress.event({"activity": "series", "status": status, "current": index, "total": 2})
        return {"inputs": _INPUTS}

    store = SimpleNamespace(
        using_verify_runtime=runtime,
        publish_capsule=lambda _root, directory: directory,
        find_local_performance_run=lambda *_args: (
            {"digest": "9" * 64, "verification": {"local_inputs": _INPUTS}} if kept else None
        ),
        run_artifact_directory=lambda _root, _digest: tmp_path / "run",
        publish_run_summary=lambda *_args: None,
        publish_run_artifact=lambda *_args: None,
        publish_run_inputs=lambda *_args: None,
        publish_candidate=lambda *_args: None,
    )
    for name, value in {
        "local_store": store,
        "probe_target_over_ssh": lambda _host, **_kwargs: {"sys_platform": "linux"},
        "assemble_bot_document": lambda _bot, **_kwargs: {"workspace": {"path": "ws"}},
        "bot_document_bytes": lambda _document: b"{}",
        "resolve_ohlryn_root": lambda *_args, **_kwargs: SimpleNamespace(data=tmp_path),
        "universe_membership": lambda *_args, **_kwargs: {},
        "find_project": lambda _root: SimpleNamespace(
            root=tmp_path, dependencies=(), manifest=tmp_path / "ohlryn.toml"
        ),
        "_resolve_installed_engine": lambda *_args: (
            engine,
            "git+https://example.invalid/ohlryn@" + "f" * 40,
            "reused" if kept else "built",
        ),
        "lock_candidate_runtime": lambda directory, *_args, **_kwargs: directory,
        "build_capsule": lambda *_args, **_kwargs: None,
        "read_artifact": lambda _path: next(capsules),
        "require_same_code": lambda *_args: None,
        "runtime_target": lambda: {"sys_platform": "darwin"},
        "materialize_capsule": lambda *_args, **_kwargs: {"dependency_cache_hit": kept},
        "run_streamed": lambda *_args, **_kwargs: subprocess.CompletedProcess(
            (), 0, json.dumps(_INPUTS), ""
        ),
        "verify_market_inputs": lambda _inputs: None,
        "read_seedable": lambda _directory: (),
        "_only_run_directory": lambda _output: tmp_path / "run",
        "_require_backend": lambda *_args: None,
        "verify_capsule_over_ssh": verify,
        "seal_candidate": lambda *_args, **_kwargs: {"digest": "8" * 64},
        "summarize_run": lambda _directory: {"reports": []},
    }.items():
        monkeypatch.setattr(build_candidate, name, value)
    (tmp_path / "ohlryn.toml").write_text("")


def _stages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, kept: bool):
    _stand_ins(monkeypatch, tmp_path, kept=kept)
    output = io.StringIO()
    progress = CandidateProgress("demo", stream=output, tty=False)
    bot = SimpleNamespace(
        name="demo", candidate_root=tmp_path, repository=tmp_path, config=tmp_path / "bot.json"
    )
    server = SimpleNamespace(host="ops@example")
    build_candidate._build_candidate_for_bot(bot, server, None, None, progress)
    done = [
        re.sub(r"Done in \d+s", "Done in Ns", line)
        for line in output.getvalue().splitlines()
        if " Done in " in line
    ]
    return done, progress.record("8" * 64)


def test_a_first_build_says_what_it_built_and_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    done, record = _stages(tmp_path, monkeypatch, kept=False)

    assert done == [
        "[1/5] Prepare capsules      Done in Ns · engine ffffffffffff wheel built (a commit "
        "new to the store); package versions newly chosen (project has no uv.lock); "
        "local check environment installed",
        "[2/5] Check local inputs    Done in Ns · 2 local files checked; nothing downloaded",
        "[3/5] Run local backtest    Done in Ns · local backtest ran (no earlier run of this "
        "capsule on this data)",
        "[4/5] Verify target         Done in Ns · server check environment installed; imports "
        "checked; server files: 1 unchanged, 1 updated; 2 seeded from local",
        "[5/5] Seal candidate        Done in Ns · Candidate sealed locally",
    ]
    assert [stage["outcome"] for stage in record["stages"]] == [
        {"engine_wheel": "built", "packages": "resolved", "local_environment": "installed"},
        {"files": 2, "downloaded": 0},
        {"local_run": "ran"},
        {
            "server_environment": "installed",
            "server_files": {"unchanged": 1, "updated": 1},
            "seeded": 2,
        },
        {"sealed": True},
    ]
    assert all(isinstance(stage["seconds"], float) for stage in record["stages"])


def test_a_second_build_says_what_it_reused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    done, record = _stages(tmp_path, monkeypatch, kept=True)

    assert done[0].endswith(
        "engine ffffffffffff wheel reused from the store; package versions newly chosen "
        "(project has no uv.lock); local check environment reused"
    )
    assert done[2].endswith("reused the verified local run (same capsule and data)")
    assert "server check environment reused; imports checked" in done[3]
    assert "seeded" not in done[3]
    assert record["stages"][2]["outcome"] == {"local_run": "reused"}

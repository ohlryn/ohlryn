"""The host reference loop: reading due bots from the real registry (never
``/proc``), one lock per host, and a report for every failure and every skip.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import pytest
from test_deployment_contract import attestation_fixture, capsule_fixture

import ohlryn.application.reference.host_service as host_service
from ohlryn.acquisition import resolve_candle_destination
from ohlryn.acquisition.coverage import ensure_candle_coverage
from ohlryn.acquisition.result import CandleAcquisitionResult
from ohlryn.acquisition.store import write_candles
from ohlryn.application.reference.host_service import (
    due_bots,
    host_lock,
    run_host_reference_refresh,
)
from ohlryn.deployment.registry import activate, prepare


def _seal_candidate(*, documents: dict[str, str] | None = None) -> dict:
    from ohlryn.deployment import seal

    capsule = capsule_fixture()
    if documents is not None:
        # capsule_fixture() already seals with its own digest; re-derive a
        # fresh one after changing its documents, the same way build_capsule
        # itself would for a capsule that actually declared these documents.
        unsigned = {key: value for key, value in capsule.items() if key != "digest"}
        capsule = seal({**unsigned, "documents": documents})
    return seal(
        {
            "kind": "deployment-candidate",
            "schema_version": 1,
            "capsule": capsule,
            "attestation": attestation_fixture(capsule),
        }
    )


def _fake_release(root: Path, capsule: dict) -> None:
    """A release directory real enough for the registry's own presence check.

    Mirrors ``tests/test_deployment_registry.py``'s own fixture -- registry
    ``prepare`` refuses a candidate whose capsule has no materialized release
    on this root at all, the same guard a real deploy relies on.
    """

    from ohlryn.deployment._host import OWNER
    from ohlryn.deployment.integrity import canonical_bytes

    root.mkdir(parents=True, exist_ok=True)
    owner = root / ".owner.json"
    if not owner.exists():
        owner.write_bytes(canonical_bytes(OWNER))
    release = root / "releases" / capsule["digest"]
    release.mkdir(parents=True, exist_ok=True)
    (release / "capsule.json").write_bytes(json.dumps(capsule).encode())


def _activate(root: Path, bot: str, *, documents: dict[str, str] | None = None) -> tuple[str, str]:
    """Prepare and activate a candidate; returns (candidate_digest, capsule_digest)."""

    candidate = _seal_candidate(documents=documents)
    _fake_release(root, candidate["capsule"])
    prepare(root, bot, candidate)
    activate(root, bot, candidate["digest"])
    return candidate["digest"], candidate["capsule"]["digest"]


def test_due_bots_reads_the_registrys_active_pointer_not_proc(tmp_path: Path) -> None:
    candidate_digest, capsule_digest = _activate(tmp_path, "bot-a")

    bots, errors = due_bots(tmp_path)

    assert errors == ()
    assert len(bots) == 1
    assert bots[0].bot == "bot-a"
    assert bots[0].candidate_digest == candidate_digest
    assert bots[0].capsule_digest == capsule_digest
    assert bots[0].release_python == tmp_path / "releases" / capsule_digest / "bin" / "python"


def test_due_bots_resolves_a_single_merged_document(tmp_path: Path) -> None:
    _activate(tmp_path, "bot-a", documents={"strategy-run.jsonc": "a" * 64})

    bots, errors = due_bots(tmp_path)

    assert errors == ()
    assert bots[0].document_names == ("strategy-run.jsonc",)


def test_due_bots_accepts_a_config_live_split_pair(tmp_path: Path) -> None:
    _activate(
        tmp_path, "bot-a", documents={"strategy-run.jsonc": "a" * 64, "live-a.jsonc": "b" * 64}
    )

    bots, errors = due_bots(tmp_path)

    assert errors == ()
    assert set(bots[0].document_names) == {"strategy-run.jsonc", "live-a.jsonc"}


def test_a_capsule_with_more_than_two_documents_is_an_error_not_a_guess(tmp_path: Path) -> None:
    """Reference refresh needs a single document or a config/live pair; with
    no deploy manifest reachable here to say which embedded name means what,
    anything wider is ambiguous -- exactly the kind of silent wrong-file risk
    this session's other review rounds have already fixed elsewhere."""

    _activate(
        tmp_path,
        "bot-a",
        documents={"a.jsonc": "a" * 64, "b.jsonc": "b" * 64, "c.jsonc": "c" * 64},
    )

    bots, errors = due_bots(tmp_path)

    assert bots == ()
    assert len(errors) == 1
    assert errors[0][0] == "bot-a"
    assert "documents" in errors[0][1]


def test_a_real_two_document_capsule_is_due_despite_the_embedded_pyproject_toml(
    tmp_path: Path,
) -> None:
    """``build_capsule`` always embeds ``pyproject.toml`` alongside whatever
    bot document(s) it was given (``ohlryn/deployment/builder.py``) -- a
    structural file, not a bot document, and not valid JSON to parse as one.
    Found rehearsing this against a real capsule built the normal way: every
    one of them has this extra entry, so the un-fixed count check refused
    every real deploy, not just a genuinely ambiguous one."""

    _activate(
        tmp_path,
        "bot-a",
        documents={
            "strategy-run.jsonc": "a" * 64,
            "live-a.jsonc": "b" * 64,
            "pyproject.toml": "c" * 64,
        },
    )

    bots, errors = due_bots(tmp_path)

    assert errors == ()
    assert len(bots) == 1
    assert bots[0].bot == "bot-a"
    assert set(bots[0].document_names) == {"strategy-run.jsonc", "live-a.jsonc"}


def test_a_bot_with_no_active_candidate_is_not_due(tmp_path: Path) -> None:
    candidate = _seal_candidate()
    _fake_release(tmp_path, candidate["capsule"])
    prepare(tmp_path, "bot-b", candidate)  # pending only, never activated

    assert due_bots(tmp_path) == ((), ())


def test_an_absent_registry_directory_is_not_an_error(tmp_path: Path) -> None:
    assert due_bots(tmp_path / "never-prepared") == ((), ())


def test_one_malformed_bot_does_not_stop_the_others(tmp_path: Path) -> None:
    _activate(tmp_path, "bot-good")
    _activate(
        tmp_path,
        "bot-bad",
        documents={"a.jsonc": "a" * 64, "b.jsonc": "b" * 64, "c.jsonc": "c" * 64},
    )

    bots, errors = due_bots(tmp_path)

    assert {bot.bot for bot in bots} == {"bot-good"}
    assert {name for name, _ in errors} == {"bot-bad"}


def test_host_lock_refuses_a_concurrent_holder(tmp_path: Path) -> None:
    lock_path = tmp_path / "reference.lock"
    with host_lock(lock_path):
        with pytest.raises(TimeoutError):
            with host_lock(lock_path):
                pass  # pragma: no cover - must never be entered


def test_host_lock_releases_so_a_later_run_can_acquire_it(tmp_path: Path) -> None:
    lock_path = tmp_path / "reference.lock"
    with host_lock(lock_path):
        pass
    with host_lock(lock_path):
        pass  # must not raise: the first lock already released


def _outcome(success: bool, state: str = "ok") -> dict[str, object]:
    return {"success": success, "state": state, "reason": state}


def test_two_bots_share_one_host_candle_download_and_keep_references_separate(
    tmp_path: Path,
) -> None:
    managed_root = tmp_path / "runtime"
    reference_root = tmp_path / "reference"
    data_root = tmp_path / "data"
    _activate(managed_root, "bot-a")
    _activate(managed_root, "bot-b")
    downloads: list[tuple[datetime, datetime]] = []
    pair = "BTC/USDT:USDT"
    as_of = datetime(2026, 9, 21, 3, 15, tzinfo=UTC)

    def download(*args, **kwargs):
        downloads.append((kwargs["start"], kwargs["end"]))
        path = resolve_candle_destination(pair, "1h", data_dir=data_root, venue="bybit")
        dates = pd.date_range(kwargs["start"], kwargs["end"], freq="h")
        frame = pd.DataFrame(
            {
                "date": dates,
                "open": 1.0,
                "high": 2.0,
                "low": 0.5,
                "close": 1.0,
                "volume": 1.0,
            }
        )
        write_candles(frame, path)
        return CandleAcquisitionResult(path, frame, True)

    def refresh(bot, references: Path, shared_data: Path):
        assert shared_data == data_root
        result = ensure_candle_coverage(
            pair,
            "1h",
            data_dir=shared_data,
            venue="bybit",
            start=datetime(2026, 9, 21, 0, tzinfo=UTC),
            as_of=as_of,
            download=download,
        )
        bot_reference = references / bot.bot
        bot_reference.mkdir(parents=True, exist_ok=True)
        (bot_reference / "strategy.ref.json").write_text("{}", encoding="utf-8")
        return {"strategy": _outcome(result.complete)}

    outcomes = run_host_reference_refresh(
        managed_root,
        reference_root,
        data_root,
        lock_path=managed_root / "reference.lock",
        refresh=refresh,
    )

    assert set(outcomes) == {"bot-a", "bot-b"}
    assert downloads == [
        (datetime(2026, 9, 21, 0, tzinfo=UTC), datetime(2026, 9, 21, 2, tzinfo=UTC))
    ]
    assert resolve_candle_destination(pair, "1h", data_dir=data_root, venue="bybit").is_file()
    assert (reference_root / "bot-a" / "strategy.ref.json").is_file()
    assert (reference_root / "bot-b" / "strategy.ref.json").is_file()
    assert not list(reference_root.rglob("*.feather"))


def test_release_refresh_receives_shared_data_separately_from_reference_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot = host_service.DueBot(
        bot="bot-a",
        candidate_digest="a" * 64,
        capsule_digest="b" * 64,
        document_names=("bot.jsonc",),
        release_python=tmp_path / "runtime" / "releases" / ("b" * 64) / "bin" / "python",
    )
    reference_root = tmp_path / "reference"
    data_root = tmp_path / "data"
    captured: list[str] = []

    def run(argv, **kwargs):
        captured.extend(argv)
        Path(argv[-1]).write_text("{}", encoding="utf-8")

    monkeypatch.setattr(host_service.subprocess, "run", run)

    assert host_service._refresh_via_release(bot, reference_root, data_root) == {}
    assert captured[-2] == str(data_root.resolve())
    assert "data_directory=Path(sys.argv[5])" in captured[2]
    assert (reference_root / "bot-a").is_dir()
    assert not (reference_root / "bot-a" / "data").exists()


def test_run_host_reference_refresh_reports_every_failure_and_every_skip(
    tmp_path: Path, monkeypatch
) -> None:
    """One bot fails, one bot has nothing to do (empty result), one bot's
    strategies all skipped -- all three must be reported. Silence on a skip
    is indistinguishable from the loop never having run at all, which is
    exactly the gap this session's own operating convention for unattended
    jobs exists to close."""

    _activate(tmp_path, "bot-fails")
    _activate(tmp_path, "bot-quiet")
    _activate(tmp_path, "bot-skipped")
    notifications: list[tuple[str, str]] = []
    monkeypatch.setattr(
        host_service,
        "notify",
        lambda level, message, **kwargs: notifications.append((level, message)),
    )

    def fake_refresh(bot, reference_root, data_root):
        if bot.bot == "bot-fails":
            raise ValueError("candle acquisition incomplete")
        if bot.bot == "bot-quiet":
            return {}
        return {"strategy-1": _outcome(True, "SKIP_NOT_DUE")}

    outcomes = run_host_reference_refresh(
        tmp_path,
        tmp_path / "refs",
        tmp_path / "data",
        lock_path=tmp_path / "host.lock",
        refresh=fake_refresh,
    )

    assert outcomes["bot-fails"] == {}
    assert outcomes["bot-quiet"] == {}
    assert outcomes["bot-skipped"] == {"strategy-1": _outcome(True, "SKIP_NOT_DUE")}
    assert any("bot-fails" in message and level == "error" for level, message in notifications)
    assert any("bot-quiet" in message for _level, message in notifications)
    assert any(
        "bot-skipped" in message and "SKIP_NOT_DUE" in message for _level, message in notifications
    )


def test_a_partially_failed_bot_is_reported_but_does_not_stop_the_others(
    tmp_path: Path, monkeypatch
) -> None:
    _activate(tmp_path, "bot-a")
    notifications: list[tuple[str, str]] = []
    monkeypatch.setattr(
        host_service,
        "notify",
        lambda level, message, **kwargs: notifications.append((level, message)),
    )

    def fake_refresh(bot, reference_root, data_root):
        return {"strategy-1": _outcome(True), "strategy-2": _outcome(False)}

    outcomes = run_host_reference_refresh(
        tmp_path,
        tmp_path / "refs",
        tmp_path / "data",
        lock_path=tmp_path / "host.lock",
        refresh=fake_refresh,
    )

    assert outcomes["bot-a"] == {"strategy-1": _outcome(True), "strategy-2": _outcome(False)}
    assert any("strategy-2" in message for _, message in notifications)


def test_no_due_bots_still_notifies_so_silence_never_means_it_never_ran(
    tmp_path: Path, monkeypatch
) -> None:
    notifications: list[tuple[str, str]] = []
    monkeypatch.setattr(
        host_service,
        "notify",
        lambda level, message, **kwargs: notifications.append((level, message)),
    )

    outcomes = run_host_reference_refresh(
        tmp_path, tmp_path / "refs", tmp_path / "data", lock_path=tmp_path / "host.lock"
    )

    assert outcomes == {}
    assert notifications


def test_lock_contention_notifies_and_returns_cleanly_instead_of_raising(
    tmp_path: Path, monkeypatch
) -> None:
    notifications: list[tuple[str, str]] = []
    monkeypatch.setattr(
        host_service,
        "notify",
        lambda level, message, **kwargs: notifications.append((level, message)),
    )
    lock_path = tmp_path / "host.lock"

    with host_lock(lock_path):
        outcomes = run_host_reference_refresh(
            tmp_path, tmp_path / "refs", tmp_path / "data", lock_path=lock_path
        )

    assert outcomes == {}
    assert any(level == "warn" for level, _message in notifications)


def test_a_malformed_registry_entry_is_reported_and_the_rest_still_run(
    tmp_path: Path, monkeypatch
) -> None:
    _activate(tmp_path, "bot-good")
    _activate(
        tmp_path,
        "bot-bad",
        documents={"a.jsonc": "a" * 64, "b.jsonc": "b" * 64, "c.jsonc": "c" * 64},
    )
    notifications: list[tuple[str, str]] = []
    monkeypatch.setattr(
        host_service,
        "notify",
        lambda level, message, **kwargs: notifications.append((level, message)),
    )

    def fake_refresh(bot, reference_root, data_root):
        return {"strategy-1": _outcome(True)}

    outcomes = run_host_reference_refresh(
        tmp_path,
        tmp_path / "refs",
        tmp_path / "data",
        lock_path=tmp_path / "host.lock",
        refresh=fake_refresh,
    )

    assert outcomes == {"bot-good": {"strategy-1": _outcome(True)}}
    assert any("bot-bad" in message and level == "error" for level, message in notifications)

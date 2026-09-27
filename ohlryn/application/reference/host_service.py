"""One host's reference refresh loop: due bots, one at a time, from the registry.

Vector's ``scripts/refresh_bot_references.py`` found "the release actually
running" by reading a systemd unit's PID/cmdline/cwd through ``/proc`` --
a workaround for not having a reliable installed-release registry. Ohlryn's
registry (``ohlryn.deployment.registry``, Q3) already records exactly that
as each bot's ``active`` candidate pointer, written atomically under a root
lock; reading it is both simpler and more honest than re-deriving the same
fact by inspecting a running process. This module reads that pointer
directly and runs the refresh through the release it names, never `/proc`.

Concurrency and failure reporting mirror what Vector's host loop did:
one lock per host (a bare ``flock``, not the registry's own root lock -- this
is a *scheduling* concern, not a registry state transition), and a call to
the shared ``notify`` CLI on every failure *and* every skip. Silence on a
skip is indistinguishable from "the scheduler never ran" -- this session's
own operating convention for unattended jobs is that a skip is reported too.
"""

from __future__ import annotations

import fcntl
import json
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ohlryn.deployment.registry import read_entry

__all__ = [
    "DueBot",
    "due_bots",
    "host_lock",
    "notify",
    "run_host_reference_refresh",
]


@dataclass(frozen=True, slots=True)
class DueBot:
    """One bot this host's registry names an active candidate for.

    ``document_names`` is one name for a single merged bot document, or two
    for a config/live split -- the same two shapes ``ohlryn deploy`` already
    accepts. Anything else is ambiguous: with no deploy manifest in reach
    here to say which embedded name means what, more than two documents (or
    two documents that don't resolve to one config and one live half) is
    refused rather than guessed at.
    """

    bot: str
    candidate_digest: str
    capsule_digest: str
    document_names: tuple[str, ...]
    release_python: Path


def _read_candidate(root: Path, candidate_digest: str) -> dict[str, Any]:
    path = root / "candidates" / f"{candidate_digest}.json"
    if path.is_symlink():
        raise ValueError(f"candidate document cannot be a symlink: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _resolve_due_bot(managed_root: Path, bot: str) -> DueBot | None:
    entry = read_entry(managed_root, bot)
    active = entry.get("active")
    if active is None:
        return None
    candidate_digest = active["candidate_digest"]
    candidate = _read_candidate(managed_root, candidate_digest)
    capsule_digest = candidate["capsule"]["digest"]
    # Every capsule build_capsule() produces embeds pyproject.toml alongside
    # whatever bot document(s) it names (ohlryn/deployment/builder.py always
    # adds it) -- a structural file, never a bot document, and not valid
    # JSON to parse as one. Found rehearsing this against a real, normally
    # built capsule: every one of them has this extra entry, so this check
    # refused every real deploy rather than only a genuinely malformed one.
    documents = {
        name: value
        for name, value in candidate["capsule"].get("documents", {}).items()
        if name != "pyproject.toml"
    }
    if len(documents) not in (1, 2):
        raise ValueError(
            f"active capsule embeds {len(documents)} bot documents (excluding "
            "pyproject.toml); reference refresh needs one merged bot document "
            "or a config/live pair, not more"
        )
    release_python = managed_root / "releases" / capsule_digest / "bin" / "python"
    return DueBot(bot, candidate_digest, capsule_digest, tuple(documents), release_python)


def due_bots(managed_root: Path) -> tuple[tuple[DueBot, ...], tuple[tuple[str, str], ...]]:
    """Every bot this managed root's registry currently has an active release for.

    A bot with no active candidate (never deployed, or currently only
    pending) is not due -- there is nothing running to refresh a reference
    against. Absent ``registry/`` is not an error, the same fail-open reading
    ``protected_candidate_digests`` gives an empty root: nothing has ever
    prepared a candidate here.

    One bot's malformed registry entry or candidate document (bad JSON, an
    ``active`` pointer missing its digest, a candidate with no capsule
    digest, an ambiguous document set) must not stop every other bot on this
    host from being read -- it is returned as an error alongside that bot's
    name instead of raised, so the caller can report it and keep going.
    """

    registry_dir = managed_root / "registry"
    if registry_dir.is_symlink():
        raise ValueError(f"registry directory cannot be a symlink: {registry_dir}")
    if not registry_dir.exists():
        return (), ()
    bots: list[DueBot] = []
    errors: list[tuple[str, str]] = []
    for path in sorted(registry_dir.glob("*.json")):
        bot = path.stem
        try:
            due = _resolve_due_bot(managed_root, bot)
        except Exception as error:
            errors.append((bot, str(error)))
            continue
        if due is not None:
            bots.append(due)
    return tuple(bots), tuple(errors)


@contextmanager
def host_lock(lock_path: Path) -> Iterator[None]:
    """Refuse a concurrent refresh loop on this host, non-blocking.

    A scheduling lock, not the registry's own root lock: two refresh loops
    racing on the same host is a scheduling mistake (an overrunning previous
    invocation, a duplicate timer), not a registry state transition, so it is
    scoped and named separately from ``ohlryn.deployment.registry``'s.
    """

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise TimeoutError(f"another reference refresh already holds {lock_path}") from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def notify(level: str, message: str, *, command: tuple[str, ...] = ("notify",)) -> None:
    """Tell a person, via the shared ``notify`` CLI -- never raise on its own failure.

    A notification transport going down must not also take down the loop
    reporting through it; the same reasoning
    ``ohlryn.application.live.notify.announce`` already applies to its own
    (unrelated, in-process) notifier protocol.
    """

    try:
        subprocess.run(
            [*command, "--level", level, message], check=True, capture_output=True, text=True
        )
    except (OSError, subprocess.CalledProcessError):
        pass


def _summarize(bot: str, result: dict[str, dict[str, Any]]) -> None:
    """One notify per bot, always -- success, skip and failure all say something.

    A run where every strategy skipped and a run that never happened both
    look like "no error" from the outside; only a message that fires either
    way tells them apart.
    """

    failed = [sid for sid, info in result.items() if not info.get("success", False)]
    if failed:
        notify("error", f"reference refresh failed for {bot}: {', '.join(failed)}")
        return
    if not result:
        notify("info", f"reference refresh for {bot}: nothing to refresh")
        return
    summary = ", ".join(f"{sid}={info.get('state', 'ok')}" for sid, info in sorted(result.items()))
    notify("info", f"reference refresh completed for {bot}: {summary}")


def run_host_reference_refresh(
    managed_root: Path,
    reference_root: Path,
    data_root: Path,
    *,
    lock_path: Path,
    refresh=None,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Refresh every due bot's references once, under this host's lock.

    ``refresh`` is injected for tests (it would otherwise re-exec each bot's
    own release python and run ``ohlryn.application.reference.producer.
    refresh_bot`` inside it); real callers leave it unset. Every bot writes
    raw candles and funding into the same ``data_root`` while keeping its
    generated reference artifacts under its own ``reference_root`` child.
    Either way it
    returns one entry per strategy: ``{"success": bool, "state": str,
    "reason": str}`` -- enough detail to tell a skip from a success from a
    failure in the notify it feeds.
    """

    outcomes: dict[str, dict[str, dict[str, Any]]] = {}
    try:
        with host_lock(lock_path):
            try:
                bots, registry_errors = due_bots(managed_root)
            except Exception as error:
                notify("error", f"reference refresh registry unreadable: {error}")
                return outcomes
            for bot_name, message in registry_errors:
                notify("error", f"reference refresh registry error for {bot_name}: {message}")
            if not bots and not registry_errors:
                notify("info", "reference refresh: no active bot on this host")
                return outcomes
            for bot in bots:
                try:
                    result = (
                        refresh(bot, reference_root, data_root)
                        if refresh is not None
                        else _refresh_via_release(bot, reference_root, data_root)
                    )
                except Exception as error:  # one bot's failure must not stop the rest
                    notify("error", f"reference refresh failed for {bot.bot}: {error}")
                    outcomes[bot.bot] = {}
                    continue
                outcomes[bot.bot] = result
                _summarize(bot.bot, result)
    except TimeoutError as error:
        notify("warn", f"reference refresh skipped: {error}")
        return outcomes
    return outcomes


def _refresh_via_release(
    bot: DueBot, reference_root: Path, data_root: Path
) -> dict[str, dict[str, Any]]:
    """Re-execute the refresh inside the bot's own materialized release.

    Not this process's own interpreter: the release's isolated python is the
    one whose installed engine and dependency graph the active candidate
    actually attests, which is the whole point of reading the registry
    instead of guessing from ``/proc``.

    The child writes its JSON result to a file, never to stdout -- stdout
    also carries ``refresh_bot``'s own per-strategy progress line, and a
    result parsed from a stream that also holds print output is a result
    parsed from garbage the moment there is more than one strategy.

    Candle and funding acquisition is always rewritten to the host's shared
    ``data_root``. Reference artifacts alone live below ``reference_root``.
    A release is immutable and content-verified at materialize time; both
    stores need to survive the release being replaced, but candle history is
    shared across bots while reference artifacts remain bot-scoped.
    ``workspace`` (the strategy source path) is left alone -- for a
    source-roots capsule that source genuinely lives inside this release's
    payload, and resolving it anywhere else would read the wrong strategy.
    """

    reference_dir = reference_root / bot.bot
    reference_dir.mkdir(parents=True, exist_ok=True)
    release = bot.release_python.parent.parent
    document_paths = [str(release / "payload" / name) for name in bot.document_names]
    #: Merge a config/live pair by content, not by name -- there is no
    #: deploy manifest reachable here to say which embedded name means
    #: "config" and which means "live". The live half is whichever document
    #: declares ``venue`` (Ohlryn's own split convention,
    #: ``LIVE_BLOCKS = ("venue", "runtime")``); its blocks are merged over
    #: the other. Two documents that don't split this way -- neither or both
    #: naming ``venue`` -- are refused rather than merged arbitrarily.
    script = (
        "import json,sys\n"
        "from pathlib import Path\n"
        "from ohlryn.application.reference.producer import refresh_bot\n"
        "from ohlryn.config import parse_jsonc\n"
        "paths = json.loads(sys.argv[1])\n"
        "documents = [parse_jsonc(Path(p).read_text(encoding='utf-8')) for p in paths]\n"
        "if len(documents) == 1:\n"
        "    document = documents[0]\n"
        "else:\n"
        "    live = [d for d in documents if 'venue' in d]\n"
        "    if len(live) != 1:\n"
        "        raise ValueError(\n"
        "            f'{len(paths)} documents but not exactly one names venue; '\n"
        "            'cannot tell config from live'\n"
        "        )\n"
        "    live_doc = live[0]\n"
        "    config_doc = documents[0] if documents[1] is live_doc else documents[1]\n"
        "    document = {**config_doc, 'venue': live_doc['venue']}\n"
        "    if 'runtime' in live_doc:\n"
        "        document['runtime'] = live_doc['runtime']\n"
        "results = {}\n"
        "def _sink(result):\n"
        "    results[result.strategy_id] = {\n"
        "        'success': result.success, 'state': result.state, 'reason': result.reason,\n"
        "    }\n"
        "refresh_bot(\n"
        "    document, sys.argv[2], Path(sys.argv[3]), config_root=Path(sys.argv[4]),\n"
        "    data_directory=Path(sys.argv[5]),\n"
        "    result_sink=_sink,\n"
        ")\n"
        "Path(sys.argv[6]).write_text(json.dumps(results))\n"
    )
    with tempfile.TemporaryDirectory(prefix="ohlryn-reference-refresh-") as scratch_name:
        output_path = Path(scratch_name) / "result.json"
        subprocess.run(
            [
                str(bot.release_python),
                "-c",
                script,
                json.dumps(document_paths),
                bot.bot,
                str(reference_dir),
                str(release / "payload"),
                str(data_root.resolve()),
                str(output_path),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        return json.loads(output_path.read_text(encoding="utf-8"))

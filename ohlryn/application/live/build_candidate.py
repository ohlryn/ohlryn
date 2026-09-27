"""Build a capsule, verify it with a real backtest, and seal a candidate --
all from what a deploy manifest's bot already declares (its ``config``/
``live`` document names, and its ``capsule_build``/``candidate_root``).

Building is a separate, earlier concern from deploying (the same distinction
``remote_materialize.py``'s own docstring draws for shipping): this module
never activates anything and never sets ``bots.<name>.candidate_digest`` --
that stays a manual edit to the deploy manifest, the explicit "which
candidate to run" decision a person makes only after reading the backtest
summary this returns. Automating it away would remove the one review point
nothing here can perform for them (see ``ohlryn.application.live.verified``'s
own ``DEFERRED_CHECKS``: a fingerprint match is not an investment approval).
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ohlryn.application.live.deploy import (
    BotDeployment,
    CapsuleBuildSettings,
    EngineBuildSettings,
    ServerSettings,
)
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.application.live.remote_materialize import (
    probe_target_over_ssh,
    verify_capsule_over_ssh,
)
from ohlryn.backtest.report_summary import summarize_run
from ohlryn.deployment import (
    EngineWheel,
    build_capsule,
    build_engine_wheel,
    local_store,
    materialize_capsule,
    read_artifact,
    seal_candidate,
)
from ohlryn.deployment.target import runtime_target

__all__ = ["BuiltCandidate", "build_candidate_for_bot"]


@dataclass(frozen=True, slots=True)
class BuiltCandidate:
    """What ``ohlryn build-candidate`` produced, for the CLI to print."""

    capsule_digest: str
    candidate_digest: str
    summary: dict[str, Any]


def build_candidate_for_bot(bot: BotDeployment, *, server: ServerSettings | None) -> BuiltCandidate:
    """Build, verify and seal one candidate for this bot's own declarations.

    ``server`` is the bot's actual deploy target (``None`` for a local bot,
    which probes and verifies on this machine instead) -- the caller resolves
    it from the bot's ``server`` field, since verifying a remote-target
    capsule has to ship and materialize on that same host (see
    ``remote_materialize.verify_capsule_over_ssh``): the local standalone
    bootstrap refuses to materialize a capsule built for a different target.

    Every ``ValueError``/subprocess/parsing failure from the steps below is
    reported as a ``LiveConfigError`` naming this bot, rather than a raw
    traceback -- this is an operator-facing command, not library code its
    caller is expected to catch specifically.
    """

    build = bot.capsule_build
    if build is None:
        raise LiveConfigError(f"bots.{bot.name} names no capsule_build; nothing to build")
    if bot.candidate_root is None:
        raise LiveConfigError(f"bots.{bot.name} names no candidate_root to publish into")

    try:
        return _build_candidate_for_bot(bot, build, server)
    except (ValueError, subprocess.CalledProcessError, json.JSONDecodeError, StopIteration) as exc:
        raise LiveConfigError(f"bots.{bot.name}'s candidate build failed: {exc}") from exc


def _build_candidate_for_bot(
    bot: BotDeployment, build: CapsuleBuildSettings, server: ServerSettings | None
) -> BuiltCandidate:
    assert bot.candidate_root is not None  # noqa: S101 - checked by the caller

    target = runtime_target() if server is None else probe_target_over_ssh(server.host)
    documents = [name for name in (bot.config.name, bot.live.name if bot.live else None) if name]

    with tempfile.TemporaryDirectory(prefix="ohlryn-build-candidate-") as scratch_name:
        scratch = Path(scratch_name)
        # Built inside the same scratch directory as everything else this
        # function stages, so a fresh engine wheel's bytes are still on disk
        # when build_capsule reads them below -- a temporary directory scoped
        # to a helper of its own would be deleted before that read happens.
        engine = _resolve_engine(build.engine, scratch / "engine")
        staged_capsule = scratch / "capsule"
        build_capsule(
            build.project,
            staged_capsule,
            engine=engine,
            target=target,
            source_roots=list(build.source_roots),
            documents=documents,
            strategy_wheel=build.strategy_wheel,
        )
        _refuse_document_mismatch(bot, staged_capsule)
        capsule = read_artifact(staged_capsule / "capsule.json")
        capsule_directory = local_store.publish_capsule(bot.candidate_root, staged_capsule)

        if server is None:
            verify_root = scratch / "verify"
            materialize_capsule(capsule_directory, verify_root, expected_digest=capsule["digest"])
            release = verify_root / "releases" / capsule["digest"]
            run_output = scratch / "runs"
            try:
                subprocess.run(
                    [
                        str(release / "bin" / "ohlryn"),
                        "backtest",
                        "--config",
                        str(release / "payload" / bot.config.name),
                        "--output",
                        str(run_output),
                        "--no-report",
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                )
            except subprocess.CalledProcessError as exc:
                raise LiveConfigError(
                    f"bots.{bot.name}'s verification backtest failed: {exc.stderr or exc.stdout}"
                ) from exc
            run_directory = _only_run_directory(run_output)
        else:
            run_directory = verify_capsule_over_ssh(
                server,
                capsule_directory,
                capsule_digest=capsule["digest"],
                config_document=bot.config.name,
                local_output=scratch / "runs",
            )

        candidate = seal_candidate(capsule, run_directory)
        local_store.publish_candidate(bot.candidate_root, candidate)
        summary = summarize_run(run_directory)
        local_store.publish_run_summary(bot.candidate_root, candidate["digest"], summary)
        local_store.publish_run_artifact(bot.candidate_root, candidate["digest"], run_directory)

    return BuiltCandidate(
        capsule_digest=capsule["digest"], candidate_digest=candidate["digest"], summary=summary
    )


def _refuse_document_mismatch(bot: BotDeployment, staged_capsule: Path) -> None:
    """Refuse a capsule that embedded different bytes than the manifest's own copy.

    ``build_capsule`` reads documents by bare file name off ``build.project``
    -- not from ``bot.config``/``bot.live`` themselves, which may live
    elsewhere (``CapsuleBuildSettings``'s own docstring says so). If the two
    ever disagree, this capsule would embed a document nobody reviewed under
    that name, and the deploy-side guard checks only the name, not the
    bytes -- silently running whatever ``build.project`` happened to hold,
    which is exactly the wrong-account risk an earlier review already found
    and fixed once for the deploy side alone.
    """

    for document in (bot.config, bot.live):
        if document is None:
            continue
        embedded = staged_capsule / "payload" / document.name
        if embedded.read_bytes() != document.read_bytes():
            raise LiveConfigError(
                f"bots.{bot.name}'s capsule_build.project holds a different "
                f"{document.name!r} than {document}; a build cannot embed a "
                "document nobody pointed the manifest at"
            )


def _only_run_directory(run_output: Path) -> Path:
    """The one run this backtest just published, never a lock file beside it.

    ``ohlryn backtest --output`` writes into a shared root guarded by its own
    ``.ohlryn-run-artifacts.lock`` (see ``ohlryn.backtest.artifacts``) --
    a plain file next to the run directory, not inside it. Picking the first
    ``iterdir()`` entry picked that lock file whenever it happened to sort
    first, which is filesystem-order-dependent and not something to rely on.
    """

    directories = [entry for entry in run_output.iterdir() if entry.is_dir()]
    if len(directories) != 1:
        raise LiveConfigError(
            f"expected exactly one run directory under {run_output}, found {len(directories)}"
        )
    return directories[0]


def _resolve_engine(engine: EngineBuildSettings, output: Path) -> EngineWheel:
    if engine.repository is not None:
        return build_engine_wheel(engine.repository, engine.git_ref, output)
    assert engine.wheel is not None  # noqa: S101 - schema pairs repository/wheel XOR
    return EngineWheel.from_path(engine.wheel, git_ref=engine.git_ref)

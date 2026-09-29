"""Build, verify and seal the candidate described by current project inputs.

The deploy manifest owns placement only. Strategy documents are assembled into
one generated bot document. A project may use its existing lock or seal the
installed engine and a freshly resolved dependency closure into the candidate. A
matching published capsule reuses its already verified candidate; otherwise the
new capsule is verified before a candidate is sealed. Nothing here activates a
candidate; ``deploy apply`` selects a verified digest explicitly.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ohlryn.application.live.bot_document import assemble_bot_document, bot_document_bytes
from ohlryn.application.live.deploy import BotDeployment, ServerSettings
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.application.live.remote_materialize import (
    probe_target_over_ssh,
    verify_capsule_over_ssh,
)
from ohlryn.application.root import resolve_ohlryn_root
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
from ohlryn.project import find_project

__all__ = ["BuiltCandidate", "build_candidate_for_bot"]


@dataclass(frozen=True, slots=True)
class BuiltCandidate:
    """What ``ohlryn build-candidate`` produced, for the CLI to print."""

    capsule_digest: str
    candidate_digest: str
    summary: dict[str, Any]


def build_candidate_for_bot(
    bot: BotDeployment, *, server: ServerSettings | None, engine_source: str | None = None
) -> BuiltCandidate:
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

    if bot.candidate_root is None:
        raise LiveConfigError(f"bots.{bot.name} names no candidate_root to publish into")
    if bot.repository is None:
        raise LiveConfigError(f"bots.{bot.name} names no repository to build")

    try:
        return _build_candidate_for_bot(bot, server, engine_source)
    except (ValueError, subprocess.CalledProcessError, json.JSONDecodeError, StopIteration) as exc:
        raise LiveConfigError(f"bots.{bot.name}'s candidate build failed: {exc}") from exc


def _build_candidate_for_bot(
    bot: BotDeployment, server: ServerSettings | None, engine_source: str | None
) -> BuiltCandidate:
    assert bot.candidate_root is not None  # noqa: S101 - checked by the caller
    candidate_root = bot.candidate_root

    print(f"candidate: probing target for {bot.name}", file=sys.stderr, flush=True)
    target = runtime_target() if server is None else probe_target_over_ssh(server.host)
    assert bot.repository is not None  # noqa: S101 - checked by the caller
    document_name = bot.config.name
    document = assemble_bot_document(bot, server=server)
    workspace = document["workspace"]["path"]
    if not isinstance(workspace, str):
        raise LiveConfigError(f"bots.{bot.name}'s assembled workspace path is invalid")

    # The host materializer requires a canonical managed root. On macOS,
    # tempfile may otherwise return /tmp even though it resolves to /private/tmp.
    with tempfile.TemporaryDirectory(
        prefix="ohlryn-build-candidate-", dir=Path(tempfile.gettempdir()).resolve()
    ) as scratch_name:
        scratch = Path(scratch_name)
        # Built inside the same scratch directory as everything else this
        # function stages, so a fresh engine wheel's bytes are still on disk
        # when build_capsule reads them below -- a temporary directory scoped
        # to a helper of its own would be deleted before that read happens.
        project = find_project(bot.repository)
        if project is None:
            if engine_source is not None:
                raise LiveConfigError("--engine is only valid for an ohlryn.toml project")
            engine = _resolve_project_engine(bot.repository, scratch / "engine")
            dependency_project = bot.repository
            extra_documents: dict[str, bytes] = {}
        else:
            print("candidate: resolving the installed engine", file=sys.stderr, flush=True)
            if engine_source is None:
                engine, source = _resolve_installed_engine(scratch / "engine")
            else:
                from ohlryn.project_init import _valid_engine

                if not _valid_engine(engine_source):
                    raise LiveConfigError("--engine requires git+URL@FULL_40_CHARACTER_COMMIT")
                engine = _resolve_source_engine(engine_source, scratch / "engine")
                source = engine_source
            dependency_project = _lock_candidate_runtime(
                scratch / "dependencies", source, project.dependencies
            )
            # Keep the project declaration as evidence without making a release
            # look like a local project when its runtime resolves data paths.
            extra_documents = {"project/ohlryn.toml": project.manifest.read_bytes()}
        print(f"candidate: building capsule for {bot.name}", file=sys.stderr, flush=True)
        staged_capsule = scratch / "capsule"
        build_capsule(
            bot.repository,
            staged_capsule,
            engine=engine,
            target=target,
            source_roots=[workspace],
            documents=[],
            document_bytes={document_name: bot_document_bytes(document), **extra_documents},
            dependency_project=dependency_project,
        )
        capsule = read_artifact(staged_capsule / "capsule.json")
        capsule_directory = local_store.publish_capsule(bot.candidate_root, staged_capsule)
        existing = None
        inputs: dict[str, Any]

        def reusable(data_digest: str) -> bool:
            nonlocal existing
            existing = local_store.find_candidate_for_capsule(
                candidate_root, capsule["digest"], data_digest=data_digest
            )
            return existing is not None

        if server is None:
            verify_root = scratch / "verify"
            materialize_capsule(capsule_directory, verify_root, expected_digest=capsule["digest"])
            release = verify_root / "releases" / capsule["digest"]
            run_output = scratch / "runs"
            data_dir = resolve_ohlryn_root("local", anchor=bot.repository).data
            frozen_data = scratch / "data"
            prepared = subprocess.run(
                [
                    str(release / "bin" / "ohlryn"),
                    "candidate-data",
                    "--config",
                    str(release / "payload" / document_name),
                    "--data",
                    str(data_dir),
                    "--snapshot",
                    str(frozen_data),
                    "--no-download",
                ],
                check=True,
                stdout=subprocess.PIPE,
                text=True,
            )
            inputs = json.loads(prepared.stdout)
            if reusable(inputs["data_digest"]):
                print(
                    "candidate: identical capsule and market data; reusing verified run",
                    file=sys.stderr,
                )
                assert existing is not None  # noqa: S101 - reusable set it
                summary = local_store.read_run_summary(bot.candidate_root, existing["digest"])
                assert summary is not None  # noqa: S101 - reusable checked it
                return BuiltCandidate(capsule["digest"], existing["digest"], summary)
            try:
                print("candidate: running the local backtest", file=sys.stderr, flush=True)
                subprocess.run(
                    [
                        "env",
                        "OHLRYN_PROGRESS=plain",
                        str(release / "bin" / "ohlryn"),
                        "backtest",
                        "--config",
                        str(release / "payload" / document_name),
                        "--data",
                        str(frozen_data),
                        "--output",
                        str(run_output),
                        "--no-report",
                    ],
                    check=True,
                )
            except subprocess.CalledProcessError as exc:
                raise LiveConfigError(
                    f"bots.{bot.name}'s verification backtest failed (exit {exc.returncode})"
                ) from exc
            run_directory = _only_run_directory(run_output)
        else:
            verified = verify_capsule_over_ssh(
                server,
                capsule_directory,
                capsule_digest=capsule["digest"],
                config_document=document_name,
                local_output=scratch / "runs",
                reusable=reusable,
            )
            inputs = verified.inputs
            if verified.reused:
                assert existing is not None  # noqa: S101 - reusable set it
                summary = local_store.read_run_summary(bot.candidate_root, existing["digest"])
                assert summary is not None  # noqa: S101 - reusable checked it
                return BuiltCandidate(capsule["digest"], existing["digest"], summary)
            assert verified.run_directory is not None  # noqa: S101 - non-reused run
            run_directory = verified.run_directory

        candidate = seal_candidate(capsule, run_directory)
        local_store.publish_candidate(bot.candidate_root, candidate)
        summary = summarize_run(run_directory)
        local_store.publish_run_summary(bot.candidate_root, candidate["digest"], summary)
        local_store.publish_run_artifact(bot.candidate_root, candidate["digest"], run_directory)
        local_store.publish_run_inputs(bot.candidate_root, candidate["digest"], inputs)

    return BuiltCandidate(
        capsule_digest=capsule["digest"], candidate_digest=candidate["digest"], summary=summary
    )


def _resolve_installed_engine(output: Path) -> tuple[EngineWheel, str]:
    """Freeze the installed engine, including a clean editable checkout."""
    from ohlryn.project_init import _valid_engine, installed_editable_checkout, installed_engine

    source = installed_engine()
    if source is not None:
        if not _valid_engine(source):
            raise LiveConfigError("installed engine requires git+URL@FULL_40_CHARACTER_COMMIT")
        return _resolve_source_engine(source, output), source

    checkout = installed_editable_checkout()
    if checkout is None:
        raise LiveConfigError(
            "candidate build needs a Git-installed or editable Ohlryn CLI, "
            "or --engine git+URL@FULL_40_CHARACTER_COMMIT"
        )
    top = subprocess.check_output(
        ["git", "-C", str(checkout), "rev-parse", "--show-toplevel"], text=True
    ).strip()
    if Path(top).resolve() != checkout:
        raise LiveConfigError("editable Ohlryn source must be the Git checkout root")
    status = subprocess.check_output(
        [
            "git",
            "-C",
            str(checkout),
            "status",
            "--porcelain",
            "--untracked-files=all",
        ],
        text=True,
    ).strip()
    if status:
        raise LiveConfigError("editable Ohlryn checkout has uncommitted changes")
    revision = subprocess.check_output(
        ["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True
    ).strip()
    engine = build_engine_wheel(checkout, revision, output)
    return engine, engine.path.as_uri()


def _resolve_project_engine(project: Path, output: Path) -> EngineWheel:
    """Build the exact Ohlryn revision the strategy project's lock pins."""

    try:
        lock = tomllib.loads((project / "uv.lock").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise LiveConfigError(f"cannot read project uv.lock: {exc}") from exc
    packages = [item for item in lock.get("package", []) if item.get("name") == "ohlryn"]
    if len(packages) != 1:
        raise LiveConfigError("project uv.lock must pin exactly one ohlryn package")
    source = packages[0].get("source", {})
    git = source.get("git") if isinstance(source, dict) else None
    if not isinstance(git, str) or "#" not in git:
        raise LiveConfigError("project uv.lock must pin ohlryn to an exact Git revision")
    repository_url, revision = git.rsplit("#", 1)
    repository_url = repository_url.split("?", 1)[0]
    if re.fullmatch(r"[0-9a-f]{40}", revision) is None:
        raise LiveConfigError("project uv.lock ohlryn revision must be a full Git commit")
    return _build_engine_from_git(repository_url, revision, output)


def _resolve_source_engine(source: str, output: Path) -> EngineWheel:
    repository_url, revision = source[4:].rsplit("@", 1)
    return _build_engine_from_git(repository_url, revision, output)


def _build_engine_from_git(repository_url: str, revision: str, output: Path) -> EngineWheel:
    checkout = output.parent / "ohlryn-source"
    subprocess.run(
        ["git", "clone", "--filter=blob:none", "--no-checkout", repository_url, str(checkout)],
        check=True,
        capture_output=True,
        text=True,
    )
    return build_engine_wheel(checkout, revision, output)


def _lock_candidate_runtime(directory: Path, source: str, dependencies: tuple[str, ...]) -> Path:
    """Resolve an immutable dependency closure without changing the strategy project."""

    print("candidate: locking target dependencies", file=sys.stderr, flush=True)
    if shutil.which("uv") is None:
        raise LiveConfigError("candidate build needs uv to lock runtime dependencies")
    directory.mkdir()
    # The candidate release itself prepares public candles before verification
    # and its reference timer refreshes them later. Both need the same optional
    # HTTP transport sealed into the target dependency closure.
    requirements = [f"ohlryn[download] @ {source}", *dependencies]
    entries = ",\n".join(f"  {json.dumps(item, ensure_ascii=False)}" for item in requirements)
    (directory / "pyproject.toml").write_text(
        '[project]\nname = "ohlryn-candidate-runtime"\nversion = "0.0.0"\n'
        'requires-python = ">=3.12"\n'
        f"dependencies = [\n{entries}\n]\n",
        encoding="utf-8",
    )
    subprocess.run(
        ["uv", "--no-config", "lock", "--directory", str(directory)],
        check=True,
        capture_output=True,
        text=True,
    )
    return directory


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

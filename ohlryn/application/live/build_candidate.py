"""Build, verify and seal the candidate described by current project inputs.

The deploy manifest owns placement only. Strategy documents are assembled into
one generated bot document. A project may use its existing lock or seal the
installed engine and a freshly resolved dependency closure into the candidate. A
matching local capsule and data reuse their verified performance run; remote
evidence is refreshed separately before a candidate is sealed. Nothing here activates a
candidate; ``deploy apply`` selects a verified digest explicitly.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ohlryn.application.live.bot_document import assemble_bot_document, bot_document_bytes
from ohlryn.application.live.candidate_progress import CandidateProgress, run_streamed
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
from ohlryn.deployment.contract import require_same_code, verify_market_inputs
from ohlryn.deployment.target import runtime_target
from ohlryn.project import find_project

__all__ = ["BuiltCandidate", "build_candidate_for_bot"]


@dataclass(frozen=True, slots=True)
class BuiltCandidate:
    """What ``ohlryn build-candidate`` produced, for the CLI to print."""

    capsule_digest: str
    candidate_digest: str
    summary: dict[str, Any]
    local_inputs: dict[str, Any] | None = None
    server_inputs: dict[str, Any] | None = None


def build_candidate_for_bot(
    bot: BotDeployment,
    *,
    server: ServerSettings | None,
    engine_source: str | None = None,
    progress: CandidateProgress | None = None,
) -> BuiltCandidate:
    """Build, verify and seal one candidate for this bot's own declarations.

    ``server`` selects the deployment target only. Performance always runs in
    a local capsule on a local data snapshot. Remote candidates also carry a
    fresh installation/import check and a separate server data fingerprint.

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
        with progress.watch() if progress else nullcontext():
            return _build_candidate_for_bot(bot, server, engine_source, progress)
    except (OSError, ValueError, subprocess.SubprocessError, StopIteration) as exc:
        reason = (
            exc.stderr
            if isinstance(exc, subprocess.CalledProcessError) and exc.stderr
            else str(exc)
        )
        raise LiveConfigError(f"bots.{bot.name}'s candidate build failed: {reason}") from exc


def _build_candidate_for_bot(
    bot: BotDeployment,
    server: ServerSettings | None,
    engine_source: str | None,
    progress: CandidateProgress | None,
) -> BuiltCandidate:
    assert bot.candidate_root is not None  # noqa: S101 - checked by the caller
    candidate_root = bot.candidate_root

    if progress:
        progress.start(1, "Checking target environment")
    else:
        print(f"candidate: probing target for {bot.name}", file=sys.stderr, flush=True)
    if server is None:
        target = runtime_target()
    elif progress:
        target = probe_target_over_ssh(server.host, progress=progress)
    else:
        target = probe_target_over_ssh(server.host)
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
            if progress:
                progress.event({"activity": "Resolving installed engine", "status": "step"})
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
            if source.startswith("file:"):
                source = local_store.publish_engine_wheel(candidate_root, engine).as_uri()
            dependency_project = _lock_candidate_runtime(
                scratch / "dependencies",
                source,
                project.dependencies,
                progress=progress,
            )
            # Keep the project declaration as evidence without making a release
            # look like a local project when its runtime resolves data paths.
            extra_documents = {"project/ohlryn.toml": project.manifest.read_bytes()}
        if progress:
            progress.event({"activity": "Building capsules", "status": "step"})
        else:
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
        execution = capsule
        execution_directory = capsule_directory
        if server is not None:
            staged_local = scratch / "local-capsule"
            build_capsule(
                bot.repository,
                staged_local,
                engine=engine,
                target=runtime_target(),
                source_roots=[workspace],
                documents=[],
                document_bytes={document_name: bot_document_bytes(document), **extra_documents},
                dependency_project=dependency_project,
            )
            execution = read_artifact(staged_local / "capsule.json")
            require_same_code(capsule, execution)
            execution_directory = local_store.publish_capsule(candidate_root, staged_local)

        verify_root = scratch / "verify"
        materialize_capsule(
            execution_directory,
            verify_root,
            expected_digest=execution["digest"],
            show_install_details=progress is None or progress.verbose,
        )
        release = verify_root / "releases" / execution["digest"]
        frozen_data = scratch / "data"
        if progress:
            progress.done(1, "Target environment checked; capsules prepared")
            progress.start(2, "Checking existing local inputs (no download)")
        data_command = [
            str(release / "bin" / "ohlryn"),
            "candidate-data",
            "--config",
            str(release / "payload" / document_name),
            "--data",
            str(resolve_ohlryn_root("local", anchor=bot.repository).data),
            "--snapshot",
            str(frozen_data),
            "--no-download",
        ]
        if progress:
            prepared = run_streamed(
                data_command,
                progress.event,
                heartbeat=progress.tick,
                log=progress.log,
                env={**os.environ, "OHLRYN_PROGRESS": "jsonl", "OHLRYN_PROGRESS_LOCATION": "local"},
                verbose=progress.verbose,
            )
        else:
            prepared = subprocess.run(data_command, check=True, stdout=subprocess.PIPE, text=True)
        inputs = json.loads(prepared.stdout)
        verify_market_inputs(inputs)
        if progress:
            progress.done(2, f"{len(inputs['files'])} existing, no download")
            progress.start(3, "Checking local performance run")
        if server is None:
            existing = local_store.find_candidate_for_capsule(
                candidate_root, capsule["digest"], data_digest=inputs["data_digest"]
            )
            if existing is not None:
                summary = local_store.read_run_summary(candidate_root, existing["digest"])
                assert summary is not None
                if progress:
                    progress.done(3, "Reused verified local run")
                    progress.start(4, "Local target")
                    progress.done(4, "Local target; no server verification")
                    progress.start(5, "Using sealed candidate")
                    progress.done(5, "Existing candidate verified")
                return BuiltCandidate(capsule["digest"], existing["digest"], summary, inputs)
        else:
            existing = local_store.find_local_performance_run(
                candidate_root, execution["digest"], inputs["data_digest"]
            )
        if existing is None:
            run_output = scratch / "runs"
            if progress:
                progress.event({"activity": "Running local backtest", "status": "step"})
            else:
                print("candidate: running the local backtest", file=sys.stderr, flush=True)
            backtest_command = [
                "env",
                "OHLRYN_PROGRESS=jsonl" if progress else "OHLRYN_PROGRESS=plain",
                str(release / "bin" / "ohlryn"),
                "backtest",
                "--config",
                str(release / "payload" / document_name),
                "--data",
                str(frozen_data),
                "--output",
                str(run_output),
                "--no-report",
            ]
            if progress:
                run_streamed(
                    backtest_command,
                    progress.event,
                    heartbeat=progress.tick,
                    log=progress.log,
                    verbose=progress.verbose,
                )
            else:
                subprocess.run(backtest_command, check=True)
            run_directory = _only_run_directory(run_output)
        else:
            if not progress:
                print(
                    "candidate: identical local capsule and data; reusing local run",
                    file=sys.stderr,
                )
            run_directory = local_store.run_artifact_directory(candidate_root, existing["digest"])
            inputs = existing["verification"]["local_inputs"]

        if progress:
            progress.done(
                3,
                "Reused verified local run" if existing is not None else "Local backtest verified",
            )
            progress.start(4, "Verify target (no live change)" if server else "Local target")

        verification = None
        if server is not None:
            verify_kwargs = {"capsule_digest": capsule["digest"], "config_document": document_name}
            if progress:
                verify_kwargs["progress"] = progress
            check = verify_capsule_over_ssh(server, capsule_directory, **verify_kwargs)
            verification = {
                "mode": "local-performance-target-smoke",
                "execution_capsule": execution,
                "local_inputs": inputs,
                "target_check": check,
            }
        if progress:
            detail = (
                "Server data and strategy imports verified"
                if server
                else "Local target; no server verification"
            )
            if server and progress.counts:
                counts = ", ".join(f"{count} {name}" for name, count in progress.counts.items())
                detail = f"{detail}; {counts} files"
            progress.done(4, detail)
            progress.start(5, "Sealing local candidate")
        candidate = seal_candidate(capsule, run_directory, verification=verification)
        summary = summarize_run(run_directory)
        local_store.publish_run_summary(bot.candidate_root, candidate["digest"], summary)
        local_store.publish_run_artifact(bot.candidate_root, candidate["digest"], run_directory)
        local_store.publish_run_inputs(bot.candidate_root, candidate["digest"], inputs)
        local_store.publish_candidate(bot.candidate_root, candidate)
        if progress:
            progress.done(5, "Candidate sealed locally")

    return BuiltCandidate(
        capsule_digest=capsule["digest"],
        candidate_digest=candidate["digest"],
        summary=summary,
        local_inputs=inputs,
        server_inputs=check["inputs"] if server is not None else None,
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


def _lock_candidate_runtime(
    directory: Path,
    source: str,
    dependencies: tuple[str, ...],
    *,
    progress: CandidateProgress | None = None,
) -> Path:
    """Resolve an immutable dependency closure without changing the strategy project."""

    if progress:
        progress.event({"activity": "Locking target dependencies", "status": "step"})
    else:
        print("candidate: locking target dependencies", file=sys.stderr, flush=True)
    if shutil.which("uv") is None:
        raise LiveConfigError("candidate build needs uv to lock runtime dependencies")
    directory.mkdir()
    # The package owns the complete deployment dependency contract. A new
    # required runtime capability must be added there, not remembered here.
    requirements = [f"ohlryn[deploy] @ {source}", *dependencies]
    entries = ",\n".join(f"  {json.dumps(item, ensure_ascii=False)}" for item in requirements)
    (directory / "pyproject.toml").write_text(
        '[project]\nname = "ohlryn-candidate-runtime"\nversion = "0.0.0"\n'
        'requires-python = ">=3.12"\n'
        f"dependencies = [\n{entries}\n]\n",
        encoding="utf-8",
    )
    command = ["uv", "--no-config", "lock", "--directory", str(directory)]
    if progress:
        run_streamed(
            command,
            progress.event,
            heartbeat=progress.tick,
            log=progress.log,
            verbose=progress.verbose,
        )
    else:
        subprocess.run(command, check=True, capture_output=True, text=True)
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

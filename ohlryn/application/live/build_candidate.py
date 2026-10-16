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
from importlib import metadata
from pathlib import Path
from typing import Any

from ohlryn.application.live.bot_document import assemble_bot_document, bot_document_bytes
from ohlryn.application.live.candidate_data import (
    UNIVERSE_MEMBERSHIP_DOCUMENT,
    read_seedable,
    universe_membership,
)
from ohlryn.application.live.candidate_progress import CandidateProgress, run_streamed
from ohlryn.application.live.deploy import BotDeployment, ServerSettings
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.application.live.operator_summary import count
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
    backend: str = "python",
    engine_source: str | None = None,
    progress: CandidateProgress | None = None,
) -> BuiltCandidate:
    """Build, verify and seal one candidate for this bot's own declarations.

    ``server`` selects the deployment target only. Performance always runs in
    a local capsule on a local data snapshot. Remote candidates also carry a
    fresh installation/import check and a separate server data fingerprint.

    ``backend`` names the backtest backend that verifies performance, as
    ``ohlryn backtest --engine`` does. ``rust`` uses the provider installed
    beside this CLI: the capsule's dependency closure admits only exact index
    or Git pins, so a locally built native provider cannot ride in it. Its
    distribution is copied next to the capsule runtime for this one run, and
    the run manifest records the provider's identity. An unavailable provider
    is refused before anything is built, never replaced by Python, and a run
    by one backend is never reused for another. A candidate verified by an
    external backend deploys like any other; the live order gate accepts such
    a run only with the sealed candidate evidence beside it.
    ``engine_source`` pins the engine the capsule carries; it is unrelated.

    Every ``ValueError``/subprocess/parsing failure from the steps below is
    reported as a ``LiveConfigError`` naming this bot, rather than a raw
    traceback -- this is an operator-facing command, not library code its
    caller is expected to catch specifically.
    """

    if bot.candidate_root is None:
        raise LiveConfigError(f"bots.{bot.name} names no candidate_root to publish into")
    if bot.repository is None:
        raise LiveConfigError(f"bots.{bot.name} names no repository to build")
    if backend not in {"python", "rust"}:
        raise LiveConfigError(f"build-candidate --engine must be python or rust, not {backend!r}")
    provider = None if backend == "python" else _installed_provider(backend)
    if engine_source is not None:
        from ohlryn.project_init import _valid_engine

        if find_project(bot.repository) is None:
            raise LiveConfigError("--engine-source is only valid for an ohlryn.toml project")
        if not _valid_engine(engine_source):
            raise LiveConfigError("--engine-source requires git+URL@FULL_40_CHARACTER_COMMIT")

    try:
        with progress.watch() if progress else nullcontext():
            return _build_candidate_for_bot(bot, server, provider, engine_source, progress)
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
    provider: _Provider | None,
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
    local_data = resolve_ohlryn_root("local", anchor=bot.repository).data
    # A selector-only strategy's members are resolved here, from this machine's
    # history, and travel in the capsule: the server prepares the same members
    # without the evidence they were resolved from.
    membership = universe_membership(document, data_dir=local_data)
    membership_documents = (
        {
            UNIVERSE_MEMBERSHIP_DOCUMENT: (
                json.dumps(membership, indent=2, sort_keys=True) + "\n"
            ).encode("utf-8")
        }
        if membership
        else {}
    )

    # The local run executes in the store's own runtime root, so a build whose
    # dependencies and engine an earlier one already installed starts from that
    # environment; everything else this stages is scratch. On macOS, tempfile
    # may return /tmp even though it resolves to /private/tmp.
    with (
        local_store.using_verify_runtime(candidate_root) as verify_root,
        tempfile.TemporaryDirectory(
            prefix="ohlryn-build-candidate-", dir=Path(tempfile.gettempdir()).resolve()
        ) as scratch_name,
    ):
        scratch = Path(scratch_name)
        # Built inside the same scratch directory as everything else this
        # function stages, so a fresh engine wheel's bytes are still on disk
        # when build_capsule reads them below -- a temporary directory scoped
        # to a helper of its own would be deleted before that read happens.
        project = find_project(bot.repository)
        if project is None:
            engine, engine_wheel = _resolve_project_engine(
                bot.repository, scratch / "engine", candidate_root
            )
            dependency_project = bot.repository
            extra_documents: dict[str, bytes] = {}
        else:
            if progress:
                progress.event({"activity": "Resolving installed engine", "status": "step"})
            else:
                print("candidate: resolving the installed engine", file=sys.stderr, flush=True)
            if engine_source is None:
                engine, source, engine_wheel = _resolve_installed_engine(
                    scratch / "engine", candidate_root
                )
            else:
                engine, engine_wheel = _resolve_source_engine(
                    engine_source, scratch / "engine", candidate_root
                )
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
            document_bytes={
                document_name: bot_document_bytes(document),
                **membership_documents,
                **extra_documents,
            },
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
                document_bytes={
                    document_name: bot_document_bytes(document),
                    **membership_documents,
                    **extra_documents,
                },
                dependency_project=dependency_project,
            )
            execution = read_artifact(staged_local / "capsule.json")
            require_same_code(capsule, execution)
            execution_directory = local_store.publish_capsule(candidate_root, staged_local)

        materialized = materialize_capsule(
            execution_directory,
            verify_root,
            expected_digest=execution["digest"],
            show_install_details=progress is None or progress.verbose,
        )
        local_environment = "reused" if materialized.get("dependency_cache_hit") else "installed"
        release = verify_root / "releases" / execution["digest"]
        frozen_data = scratch / "data"
        if progress:
            progress.done(
                1,
                f"engine {engine.git_ref[:12]} {_ENGINE_WHEEL[engine_wheel]}; "
                f"local check environment {local_environment}",
                engine_wheel=engine_wheel,
                local_environment=local_environment,
            )
            progress.start(2, "Checking existing local inputs (no download)")
        data_command = [
            str(release / "bin" / "ohlryn"),
            "candidate-data",
            "--config",
            str(release / "payload" / document_name),
            "--data",
            str(local_data),
            "--snapshot",
            str(frozen_data),
            "--no-download",
            *(
                ("--universe-membership", str(release / "payload" / UNIVERSE_MEMBERSHIP_DOCUMENT))
                if membership
                else ()
            ),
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
        seedable = read_seedable(frozen_data)
        if progress:
            files = len(inputs["files"])
            progress.done(
                2,
                f"{count(files)} local {'file' if files == 1 else 'files'} checked; "
                "nothing downloaded",
                files=files,
                downloaded=0,
            )
            progress.start(3, "Checking local performance run")
        if provider is not None:
            # A native build is not part of the capsule identity, so an earlier
            # run cannot stand for this provider's; it is seconds to repeat.
            existing = None
        elif server is None:
            existing = local_store.find_candidate_for_capsule(
                candidate_root, capsule["digest"], data_digest=inputs["data_digest"]
            )
            if existing is not None:
                summary = local_store.read_run_summary(candidate_root, existing["digest"])
                assert summary is not None
                if progress:
                    progress.done(3, _LOCAL_RUN["reused"], local_run="reused")
                    progress.start(4, "Local target")
                    progress.done(4, "Local target; no server verification")
                    progress.start(5, "Using sealed candidate")
                    progress.done(5, "Existing candidate reused; nothing new sealed", sealed=False)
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
            if provider is None:
                launcher = [str(release / "bin" / "ohlryn")]
            else:
                paths = os.pathsep.join(str(path) for path in provider.stage(scratch / "backend"))
                launcher = [str(release / "bin" / "python"), "-c", _WITH_PROVIDER, paths]
            backtest_command = [
                "env",
                "OHLRYN_PROGRESS=jsonl" if progress else "OHLRYN_PROGRESS=plain",
                *launcher,
                "backtest",
                "--config",
                str(release / "payload" / document_name),
                "--data",
                str(frozen_data),
                "--output",
                str(run_output),
                "--no-report",
                *([] if provider is None else ["--engine", provider.name]),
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
            _require_backend(run_directory, provider)
        else:
            if not progress:
                print(
                    "candidate: identical local capsule and data; reusing local run",
                    file=sys.stderr,
                )
            run_directory = local_store.run_artifact_directory(candidate_root, existing["digest"])
            inputs = existing["verification"]["local_inputs"]

        if progress:
            if existing is not None:
                local_run = "reused"
            elif provider is not None:
                local_run = "ran-native"
            else:
                local_run = "ran"
            progress.done(3, _LOCAL_RUN[local_run], local_run=local_run)
            progress.start(4, "Verify target (no live change)" if server else "Local target")

        verification = None
        if server is not None:
            verify_kwargs = {
                "capsule_digest": capsule["digest"],
                "config_document": document_name,
                # What the server does not acquire, from the frozen files the
                # local backtest read: a host that holds none yet is seeded.
                "seeds": {name: (frozen_data / name, inputs["files"][name]) for name in seedable},
            }
            if membership:
                verify_kwargs["universe_membership"] = UNIVERSE_MEMBERSHIP_DOCUMENT
            if progress:
                verify_kwargs["progress"] = progress
            server_outcome: dict[str, Any] = {}
            check = verify_capsule_over_ssh(
                server, capsule_directory, outcome=server_outcome, **verify_kwargs
            )
            verification = {
                "mode": "local-performance-target-smoke",
                "execution_capsule": execution,
                "local_inputs": inputs,
                "target_check": check,
            }
        if progress:
            if server is None:
                progress.done(4, "Local target; no server verification")
            else:
                environment = server_outcome.get("environment", "checked")
                server_files = ", ".join(
                    f"{count(number)} {name}" for name, number in progress.counts.items()
                )
                seeded = server_outcome.get("seeded", 0)
                progress.done(
                    4,
                    f"server check environment {environment}; imports checked"
                    + (f"; server files: {server_files}" if server_files else "")
                    + (f"; {count(seeded)} seeded from local" if seeded else ""),
                    server_environment=environment,
                    server_files=dict(progress.counts),
                    seeded=seeded,
                )
            progress.start(5, "Sealing local candidate")
        candidate = seal_candidate(capsule, run_directory, verification=verification)
        summary = summarize_run(run_directory)
        if provider is not None:
            summary = {**summary, "backend": provider.identity}
        local_store.publish_run_summary(bot.candidate_root, candidate["digest"], summary)
        local_store.publish_run_artifact(bot.candidate_root, candidate["digest"], run_directory)
        local_store.publish_run_inputs(bot.candidate_root, candidate["digest"], inputs)
        local_store.publish_candidate(bot.candidate_root, candidate)
        if progress:
            progress.done(5, "Candidate sealed locally", sealed=True)

    return BuiltCandidate(
        capsule_digest=capsule["digest"],
        candidate_digest=candidate["digest"],
        summary=summary,
        local_inputs=inputs,
        server_inputs=check["inputs"] if server is not None else None,
    )


#: How stage 1 says the engine wheel was had.
_ENGINE_WHEEL = {
    "reused": "wheel reused from the store",
    "built": "wheel built (a commit new to the store)",
    "built-editable": "wheel built from the editable checkout (rebuilt every build)",
}

#: How stage 3 says the local verification run was had.
_LOCAL_RUN = {
    "reused": "reused the verified local run (same capsule and data)",
    "ran": "local backtest ran (no earlier run of this capsule on this data)",
    "ran-native": "local backtest ran (a native provider's run is never reused)",
}


# The release launcher starts isolated (-I -S) and drops PYTHON* variables, so
# the provider's copied distribution is put on sys.path by the runtime's own
# Python entry point; importlib.metadata then discovers its entry point there.
_WITH_PROVIDER = (
    "import os, sys; sys.path[:0] = sys.argv.pop(1).split(os.pathsep); "
    "from ohlryn.cli import main; sys.argv[0] = 'ohlryn'; raise SystemExit(main())"
)


@dataclass(frozen=True, slots=True)
class _Provider:
    """An installed backtest provider, and the distribution that registers it."""

    name: str
    identity: dict[str, str]
    distribution: metadata.Distribution
    # Directories an editable install's .pth names. The runtime skips site
    # processing (-S), so they are put on sys.path beside the copied files.
    source_paths: tuple[Path, ...] = ()

    def stage(self, output: Path) -> tuple[Path, ...]:
        """Copy the provider's own installed files -- nothing it depends on."""

        for file in self.distribution.files or ():
            if ".." in file.parts or "__pycache__" in file.parts:
                continue
            destination = output / file
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(Path(str(self.distribution.locate_file(file))), destination)
        return (output, *self.source_paths)


def _installed_provider(name: str) -> _Provider:
    """Load the provider ``ohlryn backtest --engine NAME`` would, before any build."""

    from ohlryn.backtest.backends import ENTRY_POINT_GROUP, BackendError, load_backend

    try:
        identity = load_backend(name).identity
    except BackendError as exc:
        raise LiveConfigError(
            f"build-candidate --engine {name}: {exc}; this build does not fall back to python"
        ) from exc
    (entry,) = metadata.entry_points(group=ENTRY_POINT_GROUP, name=name)
    distribution = entry.dist
    if distribution is None or not distribution.files:
        raise LiveConfigError(
            f"build-candidate --engine {name}: the provider's installed files cannot be listed"
        )
    identity_record = {"name": identity.name, "version": identity.version}
    return _Provider(name, identity_record, distribution, _pth_paths(name, distribution))


def _pth_paths(name: str, distribution: metadata.Distribution) -> tuple[Path, ...]:
    """The directories this distribution's .pth files add, as ``site`` reads them.

    An editable install (``maturin develop``, or uv/pip ``-e`` with maturin)
    leaves its package in the source tree and names that tree in a .pth. A .pth
    ``import`` line runs an import hook instead (setuptools editable); it has no
    path to carry, so it is refused rather than left to fail inside the run.
    """

    paths: list[Path] = []
    for file in distribution.files or ():
        if file.suffix != ".pth" or len(file.parts) != 1:
            continue
        pth = Path(str(distribution.locate_file(file)))
        for line in pth.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith(("import ", "import\t")):
                raise LiveConfigError(
                    f"build-candidate --engine {name}: the provider's editable install "
                    f"uses an import hook ({file}); install it non-editable or with maturin"
                )
            directory = (pth.parent / line).resolve()
            if directory.is_dir():
                paths.append(directory)
    return tuple(paths)


def _require_backend(run_directory: Path, provider: _Provider | None) -> None:
    """The run was made by the backend asked for -- never a silent substitute."""

    ran = json.loads((run_directory / "manifest.json").read_bytes()).get("backend")
    expected = None if provider is None else provider.identity
    if ran != expected:
        raise LiveConfigError(
            f"local backtest ran on backend {ran or 'python'}, not {expected or 'python'}"
        )


def _resolve_installed_engine(output: Path, cache: Path) -> tuple[EngineWheel, str, str]:
    """Freeze the installed engine, including a clean editable checkout.

    Also says how its wheel was had: ``reused`` from the store, ``built``
    for a commit the store has not built, or ``built-editable``, since an
    editable checkout is built every time.
    """
    from ohlryn.project_init import _valid_engine, installed_editable_checkout, installed_engine

    source = installed_engine()
    if source is not None:
        if not _valid_engine(source):
            raise LiveConfigError("installed engine requires git+URL@FULL_40_CHARACTER_COMMIT")
        engine, how = _resolve_source_engine(source, output, cache)
        return engine, source, how

    checkout = installed_editable_checkout()
    if checkout is None:
        raise LiveConfigError(
            "candidate build needs a Git-installed or editable Ohlryn CLI, "
            "or --engine-source git+URL@FULL_40_CHARACTER_COMMIT"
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
    return engine, engine.path.as_uri(), "built-editable"


def _resolve_project_engine(project: Path, output: Path, cache: Path) -> tuple[EngineWheel, str]:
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
    return _build_engine_from_git(repository_url, revision, output, cache)


def _resolve_source_engine(source: str, output: Path, cache: Path) -> tuple[EngineWheel, str]:
    repository_url, revision = source[4:].rsplit("@", 1)
    return _build_engine_from_git(repository_url, revision, output, cache)


def _build_engine_from_git(
    repository_url: str, revision: str, output: Path, cache: Path
) -> tuple[EngineWheel, str]:
    """The wheel of one engine commit, built once per candidate store.

    A commit's wheel is built from its tracked bytes alone, so a later build
    of the same commit reuses the kept wheel instead of cloning and building
    again; one the store cannot vouch for is rebuilt. Also says which
    happened: ``reused`` or ``built``.
    """

    source = f"git+{repository_url}@{revision}"
    kept = local_store.read_engine_build(cache, source)
    if kept is not None:
        return kept, "reused"
    checkout = output.parent / "ohlryn-source"
    subprocess.run(
        ["git", "clone", "--filter=blob:none", "--no-checkout", repository_url, str(checkout)],
        check=True,
        capture_output=True,
        text=True,
    )
    engine = build_engine_wheel(checkout, revision, output)
    return local_store.publish_engine_build(cache, source, engine), "built"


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

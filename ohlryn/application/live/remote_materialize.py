"""Ship a capsule to its target host, then materialize it there over SSH.

Q1's ``materialize_capsule`` runs the standalone bootstrap as a local
subprocess, reading a capsule directory on the same filesystem it runs on. A
production target is a different filesystem: the capsule has to arrive over
the network before the bootstrap can read it, and the bootstrap itself then
has to run *there*, not here. This module is the seam between the two -- it
ships bytes the same way ``rollout.py``'s bundle shipping already does, then
runs the exact same bootstrap invocation over ``ssh`` instead of locally.

Verifying an already-built capsule (backtesting it to produce an attestation)
is a separate, earlier concern most of this module has nothing to do with: it
can already be done with Q1's local ``materialize_capsule`` on any machine
matching the capsule's target profile. Most of what lands here is later and
narrower -- putting an already-verified capsule's exact bytes on the one host
that will actually run it.

The one exception is ``verify_capsule_over_ssh``: a capsule built for a
remote target's profile cannot be verified with the local ``materialize_capsule``
at all, because the standalone bootstrap refuses to materialize a capsule
whose target differs from the machine running it -- and a remote target's
profile essentially never matches the operator's own. Verifying it has to
happen on the same host deploying it will, which means it needs exactly the
shipping and materializing mechanics this module already owns; duplicating
them in a build-candidate module elsewhere would be the same code twice.

Most of the steps this module returns are meant to join a deploy plan's own
steps (``ohlryn deploy`` builds one list, prints it, and runs it only when
asked); nothing here executes anything on its own -- except
``verify_capsule_over_ssh``, which is not part of any deploy plan and has no
"plan is the product" gate: it is a throwaway rehearsal a build tool runs
immediately, against a scratch root nothing else ever reads, not a change to
anything the deploy plan's own printed-before-running discipline protects.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import subprocess
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ohlryn.application.live.deploy import ServerSettings
from ohlryn.application.live.rollout import Step
from ohlryn.application.root import OHLRYN_ROOT_ENV
from ohlryn.deployment import read_artifact, verify, verify_payload
from ohlryn.deployment.integrity import BOOTSTRAP_GUARD, payload_files

#: The step whose stdout is a JSON receipt to capture and verify, not just an
#: exit code to check -- an executor distinguishes it by this exact label,
#: the same way ``rollout.py``'s own loop already distinguishes "stage the
#: unit" to know which step reads from stdin.
MATERIALIZE_STEP_LABEL = "materialize the capsule"


@dataclass(frozen=True, slots=True)
class VerificationResult:
    run_directory: Path | None
    inputs: dict
    reused: bool


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _remote(server: ServerSettings, *argv: str) -> tuple[str, ...]:
    return ("ssh", server.host, shlex.join(argv))


def probe_target_over_ssh(host: str) -> dict[str, str]:
    """Probe a target host's Python ABI/platform before a capsule is built for it.

    Ships nothing new: ``ohlryn.deployment.target`` is stdlib-only by design
    (the same reason the standalone bootstrap needs no Ohlryn install to run
    there), so its own source can execute over ssh with the host's system
    python3 before anything Ohlryn-specific exists on it.
    """
    import subprocess

    from ohlryn.deployment import target as target_module

    script = Path(target_module.__file__).read_text(encoding="utf-8")
    output = subprocess.check_output(
        ("ssh", host, shlex.join(("python3", "-c", script))), text=True
    )
    return json.loads(output)


def read_remote_registry_entry(
    server: ServerSettings, managed_root: PurePosixPath, bot: str
) -> dict | None:
    """Read a bot's release-registry entry from its actual deploy target.

    Plain ``cat`` plus ``json.loads`` -- ``registry.py``'s entries are compact
    JSON files (``canonical_bytes``), so reading one needs no remote Python
    and no materialized release, unlike ``prepare``/``activate``. ``None``
    means the file does not exist yet -- a bot this host has never prepared a
    candidate for -- the same fail-open answer ``registry._read_entry`` gives
    an absent file locally.

    Checks existence with ``test -e`` before reading, rather than folding
    "absent" and "present but unreadable" (permission denied, an I/O error, a
    ``root`` pointing at the wrong tree after a migration) into the same
    ``null`` -- a caller like ``candidate_comparison`` that means to tell
    "nothing deployed yet" apart from "could not find out" needs the read
    itself to fail in the second case, not silently agree with the first.
    """

    path = (managed_root / "registry" / f"{bot}.json").as_posix()
    quoted = shlex.quote(path)
    script = f"test -e {quoted} || {{ printf null; exit 0; }}; cat {quoted}"
    result = subprocess.run(
        ("ssh", server.host, script), check=True, capture_output=True, text=True
    )
    return json.loads(result.stdout)


def read_remote_registry_events(
    server: ServerSettings, managed_root: PurePosixPath, bot: str
) -> list[dict]:
    """Read one bot's append-only registry history without a remote Ohlryn import."""

    path = (managed_root / "registry" / f"{bot}.events.jsonl").as_posix()
    quoted = shlex.quote(path)
    script = f"test -e {quoted} || exit 0; cat {quoted}"
    result = subprocess.run(
        ("ssh", server.host, script), check=True, capture_output=True, text=True
    )
    events: list[dict] = []
    for line_number, line in enumerate(result.stdout.splitlines(), start=1):
        try:
            event = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"remote registry event {path}:{line_number} is invalid JSON") from exc
        if (
            not isinstance(event, dict)
            or event.get("kind") != "installed-release-registry-event"
            or event.get("bot") != bot
        ):
            raise ValueError(f"remote registry event {path}:{line_number} is not recognized")
        events.append(event)
    return events


def registry_candidate_digests(entry: dict) -> frozenset[str]:
    """Every candidate digest one registry entry still names: pending, active
    and every retained rollback target -- mirrors ``registry.py``'s own
    ``protected_candidate_digests``, one entry at a time, for a caller (like
    ``prune-candidates``) that reads entries over ssh rather than off the
    local filesystem ``registry.py`` itself assumes.
    """

    digests: set[str] = set()
    if entry.get("pending"):
        digests.add(entry["pending"]["candidate_digest"])
    if entry.get("active"):
        digests.add(entry["active"]["candidate_digest"])
    for item in entry.get("retained", ()):
        digests.add(item["candidate_digest"])
    return frozenset(digests)


def verify_capsule_over_ssh(
    server: ServerSettings,
    capsule_directory: Path,
    *,
    capsule_digest: str,
    config_document: str,
    local_output: Path,
    reusable: Callable[[str], bool] | None = None,
) -> VerificationResult:
    """Run a capsule's verification backtest on its actual target host.

    Ships the capsule (reusing ``build_shipment_steps``), materializes it
    into a scratch root -- ``/tmp/.ohlryn-verify-<digest>``, never the bot's
    real ``managed_root``: this is a rehearsal, not a deploy, and leaves
    nothing for GC or the registry to ever see -- runs the backtest through
    that release's own isolated launcher, and pulls the resulting run
    artifact back to ``local_output`` so ``seal_candidate`` can read it
    exactly like a local run. Executes every step immediately; there is no
    printed plan or ``--yes`` gate here (see module docstring).
    """

    scratch_root = PurePosixPath("/tmp") / f".ohlryn-verify-{capsule_digest}"
    remote_directory = capsule_staging_directory(capsule_digest)
    try:
        return _verify_capsule_over_ssh(
            server,
            capsule_directory,
            capsule_digest=capsule_digest,
            config_document=config_document,
            local_output=local_output,
            reusable=reusable,
            scratch_root=scratch_root,
            remote_directory=remote_directory,
        )
    finally:
        # Candidate verification is a rehearsal. A deploy preview may invoke
        # it, so deterministic /tmp trees must not become durable server state.
        subprocess.run(
            _remote(
                server,
                "rm",
                "-rf",
                "--",
                scratch_root.as_posix(),
                remote_directory.as_posix(),
            ),
            check=False,
            capture_output=True,
            text=True,
        )


def _verify_capsule_over_ssh(
    server: ServerSettings,
    capsule_directory: Path,
    *,
    capsule_digest: str,
    config_document: str,
    local_output: Path,
    scratch_root: PurePosixPath,
    remote_directory: PurePosixPath,
    reusable: Callable[[str], bool] | None,
) -> VerificationResult:
    print("candidate: shipping and materializing the target release", file=sys.stderr, flush=True)
    for step in build_shipment_steps(server, capsule_directory, remote_directory):
        print(f"candidate: {step.label}", file=sys.stderr, flush=True)
        subprocess.run(step.argv, check=True, capture_output=True, text=True)
    materialize_step = build_materialize_step(
        server,
        capsule_directory,
        remote_directory,
        expected_digest=capsule_digest,
        managed_root=scratch_root,
    )
    print(f"candidate: {materialize_step.label}", file=sys.stderr, flush=True)
    result = subprocess.run(materialize_step.argv, check=True, capture_output=True, text=True)
    parse_materialize_result(result.stdout)

    release = scratch_root / "releases" / capsule_digest
    remote_output = scratch_root / "runs"
    frozen_data = scratch_root / "data"
    executable = (release / "bin" / "ohlryn").as_posix()
    config = (release / "payload" / config_document).as_posix()
    print("candidate: preparing server market data", file=sys.stderr, flush=True)
    prepared = subprocess.run(
        _remote(
            server,
            "env",
            f"{OHLRYN_ROOT_ENV}={server.root.as_posix()}",
            executable,
            "candidate-data",
            "--config",
            config,
            "--data",
            (server.root / "data").as_posix(),
            "--snapshot",
            frozen_data.as_posix(),
        ),
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    )
    inputs = json.loads(prepared.stdout)
    if (
        not isinstance(inputs, dict)
        or not isinstance(inputs.get("data_digest"), str)
        or re.fullmatch(r"[0-9a-f]{64}", inputs["data_digest"]) is None
    ):
        raise ValueError("candidate-data returned an invalid data digest")
    if reusable is not None and reusable(inputs["data_digest"]):
        print("candidate: identical capsule and market data; reusing verified run", file=sys.stderr)
        return VerificationResult(None, inputs, True)
    # scratch_root is keyed by capsule digest, not by invocation -- verifying
    # the same capsule twice (found rehearsing this for real) reuses it, and
    # a stale run from a previous verification left `remote_output` holding
    # more than one run directory, which `_only_run_directory` then refuses.
    subprocess.run(
        _remote(server, "rm", "-rf", remote_output.as_posix()), check=True, capture_output=True
    )
    # The bot's unit runs with OHLRYN_ROOT=<server root>, so verification must
    # read candles from that same <root>/data, not the ssh user's default root.
    backtest_argv = (
        "env",
        f"{OHLRYN_ROOT_ENV}={server.root.as_posix()}",
        "OHLRYN_PROGRESS=plain",
        executable,
        "backtest",
        "--config",
        config,
        "--data",
        frozen_data.as_posix(),
        "--output",
        remote_output.as_posix(),
        "--no-report",
    )
    print("candidate: running the target backtest", file=sys.stderr, flush=True)
    # Stream the remote command's own progress and error; captured stderr used
    # to hide the reason a verification failed for minutes before returning.
    subprocess.run(_remote(server, *backtest_argv), check=True)

    local_output.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ("scp", "-q", "-r", f"{server.host}:{remote_output.as_posix()}/.", str(local_output)),
        check=True,
        capture_output=True,
        text=True,
    )
    # The pulled-back tree also holds `ohlryn backtest`'s own
    # `.ohlryn-run-artifacts.lock` (a plain file beside the run directory, not
    # inside it) -- picking the first `iterdir()` entry is filesystem-order
    # dependent and can return that lock file instead of the actual run.
    directories = [entry for entry in local_output.iterdir() if entry.is_dir()]
    if len(directories) != 1:
        raise ValueError(
            f"expected exactly one run directory under {local_output}, found {len(directories)}"
        )
    return VerificationResult(directories[0], inputs, False)


def capsule_staging_directory(expected_digest: str) -> PurePosixPath:
    """Where a capsule lands on its target before materializing.

    Fixed, not configurable: this is pure transport, not a durable artifact.
    Nothing on the host ever names it once the materialize step below has
    run -- the managed root's own content-addressed layout (Q1) is what
    persists.
    """

    return PurePosixPath("/tmp") / f".ohlryn-capsule-{expected_digest}"


def _expected_files(capsule_directory: Path, capsule: dict) -> dict[str, str]:
    expected = {"capsule.json": _sha256((capsule_directory / "capsule.json").read_bytes())}
    for relative, digest in payload_files(capsule).items():
        expected["payload/" + relative] = digest
    return expected


def build_shipment_steps(
    server: ServerSettings, capsule_directory: Path, remote_directory: PurePosixPath
) -> Iterator[Step]:
    """Stage capsule.json and its payload on the target, verified by bytes.

    The remote bootstrap re-verifies every declared file's digest against
    capsule.json before it trusts any of it (its own ``_load_capsule``), so
    this ships into a plain staging directory rather than the
    stage-then-atomic-rename dance a release needs: nothing here is ever read
    except by that strict, self-verifying step, which refuses cleanly rather
    than materializing a capsule whose bytes do not match its own manifest.
    A byte-verification step still runs first regardless, so a transport
    corruption is caught here with a clear message instead of surfacing as an
    opaque bootstrap failure after the round trip.
    """

    capsule = read_artifact(capsule_directory / "capsule.json")
    expected = _expected_files(capsule_directory, capsule)

    yield Step(
        "make room for the capsule",
        _remote(server, "rm", "-rf", "--", remote_directory.as_posix()),
    )
    directories = sorted(
        {(remote_directory / name).parent.as_posix() for name in expected}
        | {remote_directory.as_posix()}
    )
    yield Step(
        "create the capsule directories",
        _remote(server, "install", "-d", "-m", "0755", "--", *directories),
    )
    for name in sorted(expected):
        source = capsule_directory / name
        yield Step(
            f"copy {name}",
            (
                "scp",
                "-q",
                "--",
                str(source),
                f"{server.host}:{(remote_directory / name).as_posix()}",
            ),
        )
    yield _verify_shipment(server, remote_directory, expected)


def _verify_shipment(
    server: ServerSettings, remote_directory: PurePosixPath, expected: dict[str, str]
) -> Step:
    payload = json.dumps(list(expected.items()), separators=(",", ":"))
    script = (
        "import hashlib,json,pathlib,sys;"
        "root=pathlib.Path(sys.argv[1]);expected=json.loads(sys.argv[2]);"
        "bad=[name for name,digest in expected "
        "if (root/name).is_symlink() or not (root/name).is_file() "
        "or hashlib.sha256((root/name).read_bytes()).hexdigest()!=digest];"
        "sys.exit('capsule bytes differ: '+', '.join(bad)) if bad else None"
    )
    return Step(
        "verify shipped capsule bytes",
        _remote(server, "python3", "-c", script, remote_directory.as_posix(), payload),
    )


def build_materialize_step(
    server: ServerSettings,
    capsule_directory: Path,
    remote_directory: PurePosixPath,
    *,
    expected_digest: str,
    managed_root: PurePosixPath,
    python: str = "python3",
    uv: str = "uv",
) -> Step:
    """Run the standalone bootstrap on the target, pointed at the shipped capsule.

    Validates the local capsule directory first -- the same checks Q1's own
    ``bootstrap_command`` makes -- so a malformed or mismatched capsule is
    refused before anything is shipped, not after a round trip. The argv
    shape mirrors ``bootstrap_command`` exactly; the only difference is that
    every path inside it names where the capsule landed on the target, not
    where it started here.
    """

    capsule = read_artifact(capsule_directory / "capsule.json")
    if capsule["kind"] != "runtime-capsule" or capsule["digest"] != expected_digest:
        raise ValueError("capsule differs from reviewed identity")
    verify_payload(capsule, capsule_directory / "payload")
    name = "bootstrap/host.pyz"
    if name not in capsule["bootstrap"]:
        raise ValueError("capsule has no supported standalone bootstrap")
    remote_bootstrap = (remote_directory / "payload" / name).as_posix()
    argv = (
        python,
        "-I",
        "-S",
        "-B",
        "-c",
        BOOTSTRAP_GUARD,
        remote_bootstrap,
        capsule["bootstrap"][name],
        "materialize",
        "--capsule",
        remote_directory.as_posix(),
        "--root",
        managed_root.as_posix(),
        "--digest",
        expected_digest,
        "--uv",
        uv,
    )
    return Step(MATERIALIZE_STEP_LABEL, _remote(server, *argv))


def build_materialize_plan(
    server: ServerSettings,
    capsule_directory: Path,
    *,
    expected_digest: str,
    managed_root: PurePosixPath,
    python: str = "python3",
    uv: str = "uv",
) -> tuple[Step, ...]:
    """Every step that ships one capsule to its target and materializes it there.

    The last step is labeled ``MATERIALIZE_STEP_LABEL``; a caller executing
    this plan must capture and ``parse_materialize_result`` its stdout rather
    than only checking its exit code.
    """

    remote_directory = capsule_staging_directory(expected_digest)
    steps = list(build_shipment_steps(server, capsule_directory, remote_directory))
    steps.append(
        build_materialize_step(
            server,
            capsule_directory,
            remote_directory,
            expected_digest=expected_digest,
            managed_root=managed_root,
            python=python,
            uv=uv,
        )
    )
    return tuple(steps)


def parse_materialize_result(stdout: str) -> dict:
    """Parse and verify the bootstrap's JSON result, the same check
    ``ohlryn.deployment.materialize_capsule`` makes for a local run."""

    result = json.loads(stdout)
    verify(result["receipt"])
    return result


def verified_run_directory(managed_root: PurePosixPath, candidate_digest: str) -> PurePosixPath:
    """Where a deployed candidate's verification run manifest lives on its host.

    Named by candidate digest, like ``candidates/``: the run belongs to the
    candidate that sealed it, and a unit rolled back to a retained candidate
    points at that candidate's own run.
    """

    return managed_root / "verified" / candidate_digest


def release_python(managed_root: PurePosixPath, capsule_digest: str) -> PurePosixPath:
    """Where a materialized release's own isolated interpreter will live.

    Computable before materializing ever runs -- ``_paths`` in ``_host.py``
    names a release by its capsule digest alone -- so a plan can name this
    step's argv up front rather than waiting on the materialize step's own
    output, keeping "the plan is the product" true for the whole sequence.
    """

    return managed_root / "releases" / capsule_digest / "bin" / "python"


#: Registry writes (``prepare``/``activate``) need a filesystem the managed
#: root actually lives on, the same reason materializing does -- so they run
#: on the target too, using the release that just proved it can import
#: ``ohlryn`` at all rather than requiring any separate environment there.
_PREPARE_SCRIPT = (
    "import json,sys\n"
    "from pathlib import Path\n"
    "from ohlryn.deployment import prepare\n"
    "candidate = json.load(open(sys.argv[2]))\n"
    "prepare(Path(sys.argv[1]), sys.argv[3], candidate)\n"
)
_ACTIVATE_SCRIPT = (
    "import sys\n"
    "from pathlib import Path\n"
    "from ohlryn.deployment import activate\n"
    "activate(Path(sys.argv[1]), sys.argv[2], sys.argv[3])\n"
)
_ROLLBACK_SCRIPT = (
    "import sys\n"
    "from pathlib import Path\n"
    "from ohlryn.deployment import rollback\n"
    "rollback(Path(sys.argv[1]), sys.argv[2], sys.argv[3])\n"
)


def build_candidate_shipment_step(
    server: ServerSettings, candidate_path: Path, remote_directory: PurePosixPath
) -> Step:
    """Ship the sealed candidate JSON alongside the capsule; small, no payload.

    Not separately byte-verified the way the capsule is: ``prepare`` below
    calls ``verify`` on it again before trusting anything, so a transport
    corruption is refused there, cleanly, rather than silently registered.
    """

    return Step(
        "copy candidate.json",
        (
            "scp",
            "-q",
            "--",
            str(candidate_path),
            f"{server.host}:{(remote_directory / 'candidate.json').as_posix()}",
        ),
    )


def build_prepare_step(
    server: ServerSettings,
    python: PurePosixPath,
    *,
    managed_root: PurePosixPath,
    bot: str,
    remote_candidate_path: PurePosixPath,
) -> Step:
    argv = (
        str(python),
        "-c",
        _PREPARE_SCRIPT,
        managed_root.as_posix(),
        remote_candidate_path.as_posix(),
        bot,
    )
    return Step(f"register the candidate for {bot}", _remote(server, *argv))


def build_activate_step(
    server: ServerSettings,
    python: PurePosixPath,
    *,
    managed_root: PurePosixPath,
    bot: str,
    candidate_digest: str,
) -> Step:
    argv = (str(python), "-c", _ACTIVATE_SCRIPT, managed_root.as_posix(), bot, candidate_digest)
    return Step(f"activate the candidate for {bot}", _remote(server, *argv))


def build_rollback_step(
    server: ServerSettings,
    python: PurePosixPath,
    *,
    managed_root: PurePosixPath,
    bot: str,
    candidate_digest: str,
) -> Step:
    """Swap a bot's active candidate for one it still holds retained --
    ``registry.rollback``, run through the CURRENT active candidate's release
    python. The retained target may predate the event-log contract, while the
    active control plane is the version performing this transition. The target
    release is checked separately before this step changes the pointer."""

    argv = (str(python), "-c", _ROLLBACK_SCRIPT, managed_root.as_posix(), bot, candidate_digest)
    return Step(f"roll {bot} back to {candidate_digest[:12]}", _remote(server, *argv))


def read_remote_candidate(
    server: ServerSettings, managed_root: PurePosixPath, candidate_digest: str
) -> dict:
    """Read and verify a sealed candidate already published on a target's
    managed root -- plain ``cat`` plus ``verify``, the same reasoning
    ``read_remote_registry_entry`` gives for needing no remote Python or
    materialized release just to read a file that is already there."""

    path = (managed_root / "candidates" / f"{candidate_digest}.json").as_posix()
    result = subprocess.run(
        ("ssh", server.host, f"cat {shlex.quote(path)}"),
        check=True,
        capture_output=True,
        text=True,
    )
    return verify(json.loads(result.stdout))


def build_candidate_deploy_plan(
    server: ServerSettings,
    bot: str,
    capsule_directory: Path,
    candidate_path: Path,
    *,
    managed_root: PurePosixPath,
    python: str = "python3",
    uv: str = "uv",
) -> tuple[Step, ...]:
    """Ship, materialize and register one candidate for one bot.

    Deliberately stops at ``prepare`` -- one bot's *pending* release -- and
    does not activate it. Activating flips this bot's registry pointer to the
    new release, which is a promise the release actually runs; a caller
    activates only after its own check (``live doctor`` against this same
    release) has passed, the same "ship, check, then restart" order the
    bundle deploy holds to. See ``build_activate_step``.

    Every step's argv is fixed before any of them run: the release path a
    materialize will produce is computed from the capsule digest alone, so
    the whole sequence -- transport, materialize, registry write -- is one
    plan an operator reads in full before anything executes.
    """

    capsule = read_artifact(capsule_directory / "capsule.json")
    digest = capsule["digest"]
    candidate = read_artifact(candidate_path)
    if candidate["kind"] != "deployment-candidate":
        raise ValueError("candidate_path does not name a deployment-candidate")
    if candidate["capsule"]["digest"] != digest:
        raise ValueError("candidate does not describe this capsule")

    remote_directory = capsule_staging_directory(digest)
    python_on_release = release_python(managed_root, digest)
    steps = list(build_shipment_steps(server, capsule_directory, remote_directory))
    steps.append(build_candidate_shipment_step(server, candidate_path, remote_directory))
    steps.append(
        build_materialize_step(
            server,
            capsule_directory,
            remote_directory,
            expected_digest=digest,
            managed_root=managed_root,
            python=python,
            uv=uv,
        )
    )
    steps.append(
        build_prepare_step(
            server,
            python_on_release,
            managed_root=managed_root,
            bot=bot,
            remote_candidate_path=remote_directory / "candidate.json",
        )
    )
    return tuple(steps)


__all__ = [
    "MATERIALIZE_STEP_LABEL",
    "build_activate_step",
    "build_candidate_deploy_plan",
    "build_candidate_shipment_step",
    "build_materialize_plan",
    "build_materialize_step",
    "build_prepare_step",
    "build_rollback_step",
    "build_shipment_steps",
    "capsule_staging_directory",
    "parse_materialize_result",
    "probe_target_over_ssh",
    "read_remote_candidate",
    "read_remote_registry_entry",
    "read_remote_registry_events",
    "registry_candidate_digests",
    "release_python",
    "verify_capsule_over_ssh",
]

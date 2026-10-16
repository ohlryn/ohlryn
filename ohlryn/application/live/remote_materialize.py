"""Ship and materialize target capsules; candidate checks never run a backtest.

Performance verification runs on the operator's machine. The target prepares
its own market data and checks strategy imports in an isolated scratch release.
Only small JSON evidence returns over SSH; market data stays on its host.
"""

from __future__ import annotations

import hashlib
import json
import shlex
import subprocess
import sys
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from uuid import uuid4

from ohlryn.application.live.candidate_progress import CandidateProgress, run_streamed
from ohlryn.application.live.deploy import ServerSettings
from ohlryn.application.live.rollout import Step
from ohlryn.application.root import OHLRYN_ROOT_ENV
from ohlryn.deployment import read_artifact, verify, verify_payload
from ohlryn.deployment.contract import (
    TARGET_IMPORT_CHECK,
    relative_path,
    require_target_receipt,
    verify_market_inputs,
)
from ohlryn.deployment.integrity import BOOTSTRAP_GUARD, payload_files

#: The step whose stdout is a JSON receipt to capture and verify, not just an
#: exit code to check -- an executor distinguishes it by this exact label,
#: the same way ``rollout.py``'s own loop already distinguishes "stage the
#: unit" to know which step reads from stdin.
MATERIALIZE_STEP_LABEL = "materialize the capsule"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _remote(server: ServerSettings, *argv: str) -> tuple[str, ...]:
    return ("ssh", server.host, shlex.join(argv))


def _removal(*paths: str) -> tuple[str, ...]:
    """Delete trees that may hold materialized layers.

    A materialized layer's directories are read-only (``_seal`` in the host
    bootstrap), and ``rm -rf`` alone cannot empty them; owner write goes back
    first.
    """
    return (
        "sh",
        "-c",
        'chmod -R u+w -- "$@" 2>/dev/null; rm -rf -- "$@"',
        "sh",
        *paths,
    )


def probe_target_over_ssh(
    host: str, *, progress: CandidateProgress | None = None
) -> dict[str, str]:
    """Probe a target host's Python ABI/platform before a capsule is built for it.

    Ships nothing new: ``ohlryn.deployment.target`` is stdlib-only by design
    (the same reason the standalone bootstrap needs no Ohlryn install to run
    there), so its own source can execute over ssh with the host's system
    python3 before anything Ohlryn-specific exists on it.
    """
    import subprocess

    from ohlryn.deployment import target as target_module

    script = Path(target_module.__file__).read_text(encoding="utf-8")
    command = ("ssh", host, shlex.join(("python3", "-c", script)))
    if progress:
        output = run_streamed(
            command,
            progress.event,
            heartbeat=progress.tick,
            log=progress.log,
            verbose=progress.verbose,
        ).stdout
    else:
        output = subprocess.check_output(command, text=True)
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
    universe_membership: str | None = None,
    seeds: Mapping[str, tuple[Path, str]] | None = None,
    progress: CandidateProgress | None = None,
) -> dict:
    """Prepare server data and attest installation/imports, never performance.

    ``universe_membership`` names the capsule document holding the members the
    candidate's selector-only strategies resolved to locally. The server
    prepares exactly those, with no history of its own to resolve them from.

    ``seeds`` are the inputs the server does not acquire itself -- a vendor's
    bars, macro series, dividend ledgers, signal inputs -- by data-root path,
    with the frozen local file the local backtest read and its digest. One the
    server lacks is copied from that file before its data is checked; one it
    holds is left as it is, since the bot's own keyed refresh keeps it from
    then on. A host the bot has never run on holds none, and the server step
    has no vendor key to fetch them with.
    """
    capsule = read_artifact(capsule_directory / "capsule.json")
    if capsule["digest"] != capsule_digest:
        raise ValueError("capsule differs from reviewed identity")
    # Concurrent candidate invocations must not delete one another's scratch data.
    token = uuid4().hex
    scratch_root = PurePosixPath("/tmp") / f".ohlryn-verify-{capsule_digest}-{token}"
    remote_directory = PurePosixPath("/tmp") / f".ohlryn-capsule-{capsule_digest}-{token}"
    try:
        if progress:
            progress.event({"activity": "Shipping capsule to server", "status": "step"})
        else:
            print(
                "candidate: shipping and materializing the target release",
                file=sys.stderr,
                flush=True,
            )
        for step in build_shipment_steps(server, capsule_directory, remote_directory):
            if progress:
                run_streamed(
                    step.argv,
                    progress.event,
                    heartbeat=progress.tick,
                    log=progress.log,
                    verbose=progress.verbose,
                )
            else:
                subprocess.run(step.argv, check=True, capture_output=True, text=True)
        step = build_materialize_step(
            server,
            capsule_directory,
            remote_directory,
            expected_digest=capsule_digest,
            managed_root=scratch_root,
        )
        if progress:
            progress.event({"activity": "Installing temporary server capsule", "status": "step"})
            result = run_streamed(
                step.argv,
                progress.event,
                heartbeat=progress.tick,
                log=progress.log,
                verbose=progress.verbose,
            )
        else:
            result = subprocess.run(step.argv, check=True, capture_output=True, text=True)
        receipt = parse_materialize_result(result.stdout)["receipt"]
        require_target_receipt(capsule, receipt)
        release = scratch_root / "releases" / capsule_digest
        config = (release / "payload" / config_document).as_posix()
        if seeds:
            seeded = seed_server_data(server, seeds, token=token)
            if seeded:
                message = f"candidate: seeded {len(seeded)} absent server input files from local"
                if progress:
                    progress.event({"activity": message, "status": "step"})
                else:
                    print(message, file=sys.stderr, flush=True)
        if progress:
            progress.event(
                {"activity": "Checking server market data (no backtest)", "status": "step"}
            )
        else:
            print(
                "candidate: preparing server market data (no backtest)", file=sys.stderr, flush=True
            )
        data_command = _remote(
            server,
            "env",
            f"{OHLRYN_ROOT_ENV}={server.root.as_posix()}",
            *(("OHLRYN_PROGRESS=jsonl", "OHLRYN_PROGRESS_LOCATION=server") if progress else ()),
            (release / "bin" / "ohlryn").as_posix(),
            "candidate-data",
            "--config",
            config,
            "--data",
            (server.root / "data").as_posix(),
            *(
                ()
                if universe_membership is None
                else (
                    "--universe-membership",
                    (release / "payload" / universe_membership).as_posix(),
                )
            ),
        )
        if progress:
            prepared = run_streamed(
                data_command,
                progress.event,
                heartbeat=progress.tick,
                log=progress.log,
                verbose=progress.verbose,
            )
        else:
            prepared = subprocess.run(data_command, check=True, stdout=subprocess.PIPE, text=True)
        inputs = json.loads(prepared.stdout)
        verify_market_inputs(inputs)
        if progress:
            progress.event({"activity": "Checking server strategy imports", "status": "step"})
        else:
            print("candidate: checking target strategy imports", file=sys.stderr, flush=True)
        import_command = _remote(
            server,
            "env",
            f"{OHLRYN_ROOT_ENV}={server.root.as_posix()}",
            (release / "bin" / "python").as_posix(),
            "-c",
            TARGET_IMPORT_CHECK,
            config,
        )
        if progress:
            run_streamed(
                import_command,
                progress.event,
                heartbeat=progress.tick,
                log=progress.log,
                verbose=progress.verbose,
                timeout=60,
            )
        else:
            subprocess.run(import_command, check=True, capture_output=True, text=True, timeout=60)
        return {
            "check": "strategy-imports",
            "receipt": receipt,
            "inputs": inputs,
            "checked_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
    finally:
        subprocess.run(
            _remote(server, *_removal(scratch_root.as_posix(), remote_directory.as_posix())),
            check=False,
            capture_output=True,
            text=True,
        )


#: Run on the server per seed: refuse a copy whose bytes are not the local
#: file's, and place it only where nothing is yet -- a hard link fails where
#: a file exists, so a seed never replaces what the server's own refresh
#: wrote meanwhile, however close the two come.
_PLACE_SEED = (
    "import hashlib,os,pathlib,sys;"
    "staged,target,digest=pathlib.Path(sys.argv[1]),pathlib.Path(sys.argv[2]),sys.argv[3];"
    "ok=hashlib.sha256(staged.read_bytes()).hexdigest()==digest\n"
    "try:\n"
    " ok and os.link(staged,target) is None and print('placed')\n"
    "except FileExistsError:\n"
    " pass\n"
    "finally:\n"
    " staged.unlink()\n"
    "sys.exit(None if ok else 'seeded bytes differ from the local file: '+str(target))"
)
#: Which of the names on stdin the data root lacks. On stdin rather than as
#: an argument, which a large universe's names would overflow.
_ABSENT = (
    "import json,pathlib,sys;root=pathlib.Path(sys.argv[1]);"
    "print(json.dumps([n for n in json.load(sys.stdin) if not (root/n).exists()]))"
)


def seed_server_data(
    server: ServerSettings, seeds: Mapping[str, tuple[Path, str]], *, token: str
) -> list[str]:
    """Copy each seed the server's data root lacks; return the ones copied."""

    data_root = server.root / "data"
    names = sorted(seeds)
    for name in names:
        relative_path(name)
    probe = _seeding_step(
        _remote(server, "python3", "-c", _ABSENT, data_root.as_posix()), stdin=json.dumps(names)
    )
    absent = json.loads(probe.stdout)
    placed: list[str] = []
    for name in absent:
        source, expected = seeds[name]
        target = data_root / name
        staged = target.with_name(f".{target.name}.seeding-{token}")
        _seeding_step(
            _remote(server, "install", "-d", "-m", "0755", "--", target.parent.as_posix())
        )
        _seeding_step(("scp", "-q", "--", str(source), f"{server.host}:{staged.as_posix()}"))
        placement = _seeding_step(
            _remote(
                server, "python3", "-c", _PLACE_SEED, staged.as_posix(), target.as_posix(), expected
            )
        )
        # Not placed when the server's own refresh wrote it first.
        if placement.stdout.strip() == "placed":
            placed.append(name)
    return placed


def _seeding_step(argv: tuple[str, ...], *, stdin: str | None = None):
    """Run one seeding command; a refusal says what the server said."""

    result = subprocess.run(argv, input=stdin, capture_output=True, text=True)
    if result.returncode != 0:
        raise ValueError(
            f"seeding server data failed: {result.stderr.strip() or result.stdout.strip()}"
        )
    return result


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
#: Read-only and stdlib-only: a reapply's candidate is the release already
#: running, built by whatever engine was current then, so this cannot rely on
#: a registry function that release may not have.
_CONFIRM_ACTIVE_SCRIPT = (
    "import json,sys\n"
    "from pathlib import Path\n"
    "root, bot, digest = Path(sys.argv[1]), sys.argv[2], sys.argv[3]\n"
    "entry = json.loads((root / 'registry' / (bot + '.json')).read_text())\n"
    "active = entry.get('active') or {}\n"
    "if active.get('candidate_digest') != digest:\n"
    "    sys.exit(f'candidate {digest} is no longer active for {bot!r}; '\n"
    "             'another deploy ran first')\n"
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


def build_confirm_active_step(
    server: ServerSettings,
    *,
    managed_root: PurePosixPath,
    bot: str,
    candidate_digest: str,
) -> Step:
    """Refuse to go on unless ``candidate_digest`` is still this bot's active one.

    A reapply's stand-in for ``build_activate_step``, at the same place in the
    plan: activating refuses a candidate another deploy replaced in the
    meantime, and a reapply, which writes nothing to the registry, refuses the
    same race here rather than reinstalling a unit for a release that is no
    longer the active one.
    """

    argv = (
        "python3",
        "-I",
        "-c",
        _CONFIRM_ACTIVE_SCRIPT,
        managed_root.as_posix(),
        bot,
        candidate_digest,
    )
    return Step(f"confirm the candidate is still active for {bot}", _remote(server, *argv))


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
    "build_confirm_active_step",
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

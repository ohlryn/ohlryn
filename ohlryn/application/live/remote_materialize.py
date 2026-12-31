"""Ship and materialize target capsules, and read a target's release registry over ssh."""

from __future__ import annotations

import hashlib
import json
import shlex
import subprocess
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path, PurePosixPath

from ohlryn.application.live.candidate_progress import CandidateProgress, run_streamed
from ohlryn.application.live.deploy import ServerSettings
from ohlryn.application.live.rollout import ACTIVATE_LABEL, CONFIRM_ACTIVE_LABEL, Step
from ohlryn.deployment import read_artifact, verify, verify_payload
from ohlryn.deployment.contract import relative_path
from ohlryn.deployment.integrity import BOOTSTRAP_GUARD, payload_files

#: The step whose stdout is a JSON receipt to capture and verify, not just an
#: exit code to check -- an executor distinguishes it by this exact label,
#: the same way ``rollout.py``'s own loop already distinguishes "stage the
#: unit" to know which step reads from stdin.
MATERIALIZE_STEP_LABEL = "materialize the capsule"
_CANDIDATE_FILE = "candidate.json"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _remote(server: ServerSettings, *argv: str) -> tuple[str, ...]:
    return ("ssh", server.host, shlex.join(argv))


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
    and no materialized release, unlike registering a candidate. ``None``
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


def active_remote_candidate(entry: object) -> str | None:
    """Validate enough registry shape to distinguish absent from unknown state."""

    if entry is None:
        return None
    if not isinstance(entry, dict):
        raise ValueError("remote registry is not an object")
    active = entry.get("active")
    if active is None:
        return None
    if not isinstance(active, dict) or not isinstance(active.get("candidate_digest"), str):
        raise ValueError("remote registry active candidate is invalid")
    return active["candidate_digest"]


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


def capsule_staging_directory(expected_digest: str) -> PurePosixPath:
    """Where a capsule lands on its target before materializing.

    Fixed, not configurable: this is pure transport, not a durable artifact.
    Nothing on the host ever names it once the materialize step below has
    run -- the managed root's own content-addressed layout (Q1) is what
    persists.
    """

    return PurePosixPath("/tmp") / f".ohlryn-capsule-{expected_digest}"


def _staged_candidate(capsule_digest: str) -> PurePosixPath:
    return capsule_staging_directory(capsule_digest) / _CANDIDATE_FILE


def _expected_files(capsule_directory: Path, capsule: dict) -> dict[str, str]:
    expected = {"capsule.json": _sha256((capsule_directory / "capsule.json").read_bytes())}
    for relative, digest in payload_files(capsule).items():
        expected["payload/" + relative] = digest
    return expected


#: Run here, by this CLI's own interpreter: archive exactly the named files
#: and pipe the archive into the command after them, which is the target's
#: receiver over ssh. Its exit status is the receiver's, so the receiver's
#: refusal is what a caller sees. Entries carry no owner, time or extended
#: attributes -- only a name, a size and the bytes.
_SEND_FILES = (
    "import json,subprocess,sys,tarfile\n"
    "files=json.loads(sys.argv[1])\n"
    "process=subprocess.Popen(sys.argv[2:],stdin=subprocess.PIPE)\n"
    "broken=False\n"
    "try:\n"
    " with tarfile.open(fileobj=process.stdin,mode='w|',format=tarfile.PAX_FORMAT) as archive:\n"
    "  for name,source in files:\n"
    "   with open(source,'rb') as stream:\n"
    "    entry=tarfile.TarInfo(name);entry.size=stream.seek(0,2);stream.seek(0)\n"
    "    entry.mode=0o644;archive.addfile(entry,stream)\n"
    " process.stdin.close()\n"
    "except BrokenPipeError:\n"
    " broken=True\n"
    " try:\n"
    "  process.stdin.close()\n"
    " except OSError:\n"
    "  pass\n"
    "code=process.wait()\n"
    "sys.exit(code if code or not broken else 'the target stopped reading the shipment')\n"
)
#: Run on the target by its system python3, with the archive on stdin. Only
#: the declared names are accepted, each is written beside its final name and
#: read back from disk against its digest, and only when every one matches do
#: they all take their final names. ``replace`` empties the directory first:
#: a staging directory must hold exactly what was shipped, nothing earlier.
_RECEIVE_FILES = (
    "import hashlib,json,os,pathlib,shutil,sys,tarfile\n"
    "root,mode,what=pathlib.Path(sys.argv[1]),sys.argv[2],sys.argv[3]\n"
    "expected=dict(json.loads(sys.argv[4]))\n"
    "if root.is_symlink():\n"
    " sys.exit(f'refuse a symlinked {what} directory: {root}')\n"
    "if mode=='replace' and root.exists():\n"
    " shutil.rmtree(root)\n"
    "root.mkdir(parents=True,exist_ok=True)\n"
    "suffix=f'.incoming-{os.getpid()}'\n"
    "staged={}\n"
    "def fail(message):\n"
    " for path in staged.values():\n"
    "  path.unlink(missing_ok=True)\n"
    " sys.exit(message)\n"
    "try:\n"
    " with tarfile.open(fileobj=sys.stdin.buffer,mode='r|') as archive:\n"
    "  for member in archive:\n"
    "   if member.name not in expected or member.name in staged or not member.isfile():\n"
    "    fail(f'{what} shipment holds an unexpected entry: {member.name}')\n"
    "   path=root/member.name\n"
    "   path=path.with_name(path.name+suffix)\n"
    "   path.parent.mkdir(parents=True,exist_ok=True)\n"
    "   staged[member.name]=path\n"
    "   with archive.extractfile(member) as source,open(path,'wb') as sink:\n"
    "    shutil.copyfileobj(source,sink)\n"
    "except (tarfile.TarError,OSError) as exc:\n"
    " fail(f'{what} shipment is incomplete or damaged: {exc}')\n"
    "bad=[name for name,digest in sorted(expected.items()) if name not in staged\n"
    " or staged[name].is_symlink() or not staged[name].is_file()\n"
    " or hashlib.sha256(staged[name].read_bytes()).hexdigest()!=digest]\n"
    "if bad:\n"
    " fail(f'{what} bytes differ: '+', '.join(bad))\n"
    "for name,path in staged.items():\n"
    " os.replace(path,root/name)\n"
)


def ship_files_step(
    label: str,
    server: ServerSettings,
    files: Mapping[str, tuple[Path, str]],
    remote_directory: PurePosixPath,
    *,
    what: str,
    replace: bool,
) -> Step:
    """One command that ships named files to the target and verifies their bytes.

    ``files`` maps each name under ``remote_directory`` to its local source
    and the digest the target must read back. One archive over one ssh
    session, where a copy per file was a connection per file: shipping a
    capsule went from dozens of round trips to one, with the same check --
    every declared file, read back from the target's disk, against its
    digest -- and nothing takes its final name until all of them pass.
    """

    for name in files:
        relative_path(name)
    sources = json.dumps(
        [[name, str(source)] for name, (source, _) in sorted(files.items())],
        separators=(",", ":"),
    )
    expected = json.dumps(
        [[name, digest] for name, (_, digest) in sorted(files.items())], separators=(",", ":")
    )
    receive = _remote(
        server,
        "python3",
        "-c",
        _RECEIVE_FILES,
        remote_directory.as_posix(),
        "replace" if replace else "place",
        what,
        expected,
    )
    return Step(label, (sys.executable, "-I", "-c", _SEND_FILES, sources, *receive))


def build_shipment_steps(
    server: ServerSettings,
    capsule_directory: Path,
    remote_directory: PurePosixPath,
    *,
    alongside: Mapping[str, Path] | None = None,
) -> Iterator[Step]:
    """Stage capsule.json and its payload on the target, verified by bytes.

    The remote bootstrap re-verifies every declared file's digest against
    capsule.json before it trusts any of it (its own ``_load_capsule``), so
    the staging directory needs no atomic publish of its own: nothing here is
    ever read except by that strict, self-verifying step, which refuses
    cleanly rather than materializing a capsule whose bytes do not match its
    own manifest. The shipment's own byte check (``ship_files_step``) still
    runs first regardless, so a transport corruption is caught here with a
    clear message instead of surfacing as an opaque bootstrap failure after
    the round trip.

    ``alongside`` names further files to stage beside the capsule in the same
    shipment, checked against the bytes they hold now.
    """

    capsule = read_artifact(capsule_directory / "capsule.json")
    files = {
        name: (capsule_directory / name, digest)
        for name, digest in _expected_files(capsule_directory, capsule).items()
    }
    for name, source in (alongside or {}).items():
        if name in files:
            raise ValueError(f"{name} would replace a capsule file")
        files[name] = (source, _sha256(source.read_bytes()))
    label = "ship the capsule" + (" and " + ", ".join(sorted(alongside)) if alongside else "")
    yield ship_files_step(
        f"{label} (verified by bytes)",
        server,
        files,
        remote_directory,
        what="capsule",
        replace=True,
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
    argv = _bootstrap_argv(
        capsule,
        remote_directory,
        "materialize",
        "--capsule",
        remote_directory.as_posix(),
        "--root",
        managed_root.as_posix(),
        "--digest",
        expected_digest,
        "--uv",
        uv,
        python=python,
    )
    return Step(MATERIALIZE_STEP_LABEL, _remote(server, *argv))


def _bootstrap_argv(
    capsule: dict, remote_directory: PurePosixPath, *command: str, python: str = "python3"
) -> tuple[str, ...]:
    """The shipped capsule's own bootstrap, run on the target once its guard checks its bytes."""

    name = "bootstrap/host.pyz"
    if name not in capsule["bootstrap"]:
        raise ValueError("capsule has no supported standalone bootstrap")
    return (
        python,
        "-I",
        "-S",
        "-B",
        "-c",
        BOOTSTRAP_GUARD,
        (remote_directory / "payload" / name).as_posix(),
        capsule["bootstrap"][name],
        *command,
    )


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
    """Where what the order gate holds a deployed candidate to lives on its host.

    The verification run's manifest, or the sealed candidate alone when no backtest
    ran. Named by candidate digest, like ``candidates/``, so a unit rolled back to a
    retained candidate points at that candidate's own evidence.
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


_ACTIVATE_SCRIPT = (
    "import json,sys\n"
    "from pathlib import Path\n"
    "from ohlryn.deployment import activate,prepare\n"
    "root,bot,digest=Path(sys.argv[1]),sys.argv[2],sys.argv[4]\n"
    "candidate=json.loads(Path(sys.argv[3]).read_bytes())\n"
    "if candidate.get('digest')!=digest:\n"
    "    sys.exit(f'the staged candidate is not {digest}; another deploy replaced it')\n"
    "prepare(root,bot,candidate)\n"
    "activate(root,bot,digest)\n"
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


def build_activate_step(
    server: ServerSettings,
    *,
    managed_root: PurePosixPath,
    bot: str,
    capsule_digest: str,
    candidate_digest: str,
) -> Step:
    argv = (
        release_python(managed_root, capsule_digest).as_posix(),
        "-c",
        _ACTIVATE_SCRIPT,
        managed_root.as_posix(),
        bot,
        _staged_candidate(capsule_digest).as_posix(),
        candidate_digest,
    )
    return Step(f"{ACTIVATE_LABEL} for {bot}", _remote(server, *argv))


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
    return Step(f"{CONFIRM_ACTIVE_LABEL} for {bot}", _remote(server, *argv))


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


def build_candidate_shipment_plan(
    server: ServerSettings,
    capsule_directory: Path,
    candidate_path: Path,
    *,
    managed_root: PurePosixPath,
    python: str = "python3",
    uv: str = "uv",
) -> tuple[Step, ...]:
    """Ship and materialize one candidate, leaving the bot's registry untouched.

    ``build_activate_step`` registers it once ``live doctor`` has passed.
    """

    capsule = read_artifact(capsule_directory / "capsule.json")
    digest = capsule["digest"]
    candidate = read_artifact(candidate_path)
    if candidate["kind"] != "deployment-candidate":
        raise ValueError("candidate_path does not name a deployment-candidate")
    if candidate["capsule"]["digest"] != digest:
        raise ValueError("candidate does not describe this capsule")
    remote_directory = capsule_staging_directory(digest)
    return (
        *build_shipment_steps(
            server,
            capsule_directory,
            remote_directory,
            alongside={_CANDIDATE_FILE: candidate_path},
        ),
        build_materialize_step(
            server,
            capsule_directory,
            remote_directory,
            expected_digest=digest,
            managed_root=managed_root,
            python=python,
            uv=uv,
        ),
    )


__all__ = [
    "MATERIALIZE_STEP_LABEL",
    "build_activate_step",
    "build_candidate_shipment_plan",
    "build_confirm_active_step",
    "build_materialize_plan",
    "build_materialize_step",
    "build_rollback_step",
    "build_shipment_steps",
    "ship_files_step",
    "capsule_staging_directory",
    "parse_materialize_result",
    "probe_target_over_ssh",
    "read_remote_candidate",
    "read_remote_registry_entry",
    "read_remote_registry_events",
    "registry_candidate_digests",
    "release_python",
]

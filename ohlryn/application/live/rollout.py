"""Putting one bot on one machine, as a plan a person can read before it runs.

The unit of a deployment is a **bundle**: the manifest, the documents it names
for one bot, and that bot's workspace, shipped together into a directory named
after their combined digest. Content-addressed for two reasons. A restart cannot
pick up a file somebody edited in place, because editing it changes where it
lives. And rolling back is pointing the unit at a digest that is still there,
rather than rebuilding something and hoping it comes out the same.

**The plan is the product.** Every step is a command with a label, printed before
anything runs and executed only when asked. A deployment that only had the doing
and not the saying is one nobody can review, and these commands stop a process
that is holding a live account.

**Order matters, and the order is: ship, check, then restart.** `live doctor`
runs against the new bundle while the old process is still up -- it does not
acquire the runtime directory, so it can -- which means a bundle that does not
assemble is found before anything is stopped.

**What this is not.** It does not migrate a bot from another writer, attest
ownership, or verify a database was quiesced. That is a one-time cutover with its
own evidence, it belongs to the deployment that is being moved away from, and
mixing it in here would put a procedure nobody needs any more in the path of
every ordinary release.
"""

from __future__ import annotations

import hashlib
import json
import shlex
import stat
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ohlryn.application.live.deploy import BotDeployment, DeployManifest, ServerSettings
from ohlryn.application.live.errors import LiveConfigError

#: Where a rendered unit is installed. Fixed rather than configurable: a unit
#: somewhere else is a unit the service manager does not read, and the one
#: deployment that needed a different path would be better served by a symlink
#: than by every reader of this having to find out where units went.
UNIT_DIRECTORY = PurePosixPath("/etc/systemd/system")

_UNIT_TEMPLATE = """\
[Unit]
Description=Ohlryn trading bot {bot}
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=600
StartLimitBurst=5

[Service]
# One process: it trades and it serves its own screen. Every setting it reads is
# in the documents this release holds, so the command line names the release and
# nothing else.
Type=simple
{user}WorkingDirectory={release}
{environment}ExecStart={command}
Restart=on-failure
RestartSec=10
StandardOutput=journal
StandardError=journal
SyslogIdentifier=ohlryn-{bot}
# SIGINT, because that is what the run installs a handler for: it finishes the
# tick it is on and releases the runtime directory. SIGTERM would be the default
# and would leave the lock held until the kernel closed the descriptor.
KillSignal=SIGINT
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
"""


@dataclass(frozen=True, slots=True)
class BundleFile:
    """One file to ship, and where it goes relative to the release directory."""

    source: Path
    relative: PurePosixPath
    sha256: str


@dataclass(frozen=True, slots=True)
class Bundle:
    """Everything one bot needs, and the digest that names it."""

    digest: str
    files: tuple[BundleFile, ...]


@dataclass(frozen=True, slots=True)
class ManagedEnvironmentFile:
    """One local secret file and the immutable server path it becomes."""

    source: Path
    target: PurePosixPath
    sha256: str


@dataclass(frozen=True, slots=True)
class Step:
    """One command, with the sentence a reviewer reads instead of the command."""

    label: str
    argv: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DeployPlan:
    """What deploying one bot will do, in the order it will do it."""

    bot: str
    server: str
    release: PurePosixPath
    unit_name: str
    unit_text: str
    bundle: Bundle
    steps: tuple[Step, ...]
    environment_files: tuple[ManagedEnvironmentFile, ...] = ()


def build_bundle(manifest: DeployManifest, bot_name: str) -> Bundle:
    """Collect what this bot needs, and name it after its contents.

    The manifest's own directory is the bundle root, so the relative paths inside
    the documents keep meaning what they meant. A document outside it is refused
    rather than flattened: rewriting a path would change a file that a digest
    elsewhere was taken over.
    """

    bot = manifest.bot(bot_name)
    root = manifest.path.parent
    files = [_bundle_file(manifest.path, PurePosixPath(manifest.path.name))]
    for named in (bot.config, bot.live):
        if named is not None:
            files.append(_bundle_file(named, _inside(root, named, "document")))
    workspace = _workspace_directory(bot)
    entries = {entry.relative: entry for entry in files}
    for source in (*bot.sources, *((workspace,) if workspace is not None else ())):
        paths: tuple[Path, ...]
        if source.is_file():
            paths = (source,)
        elif source.is_dir():
            paths = tuple(sorted(_files_under(source)))
        else:
            raise LiveConfigError(f"bots.{bot.name} names a source that is not a file: {source}")
        for path in paths:
            if not path.resolve().is_relative_to(root):
                raise LiveConfigError(f"a bundle source points outside its root: {path}")
            relative = _inside(root, path, "source")
            if relative not in entries:
                entries[relative] = _bundle_file(path, relative)
    ordered = tuple(sorted(entries.values(), key=lambda entry: entry.relative.as_posix()))
    return Bundle(digest=_digest(ordered), files=ordered)


def build_deploy_plan(
    manifest: DeployManifest,
    bot_name: str,
    *,
    environment_files: Sequence[Path] = (),
) -> DeployPlan:
    """Every command that puts one bot on its machine, in order.

    Ship, then check, then restart. The check reads the new bundle while the old
    process is still running, so a release that does not assemble never becomes a
    stopped bot.
    """

    bot = manifest.bot(bot_name)
    if bot.is_local:
        raise LiveConfigError(
            f"bots.{bot_name} names no server, so there is nothing to ship; "
            f"run it here with: ohlryn live run --deploy {manifest.path} --bot {bot_name}"
        )
    server = manifest.servers[bot.server or ""]
    managed_environment = _managed_environment_files(bot, environment_files)
    release_root = _release_root(server)
    bundle = build_bundle(manifest, bot.name)
    _outlives_the_release(manifest, bot)
    release = PurePosixPath(release_root.as_posix()) / bot.name / bundle.digest
    incoming = release.with_name(f"{bundle.digest}.incoming")
    unit_name = bot.unit_name
    competing_unit = (
        f"ohlryn-bot-{bot.name}.service"
        if unit_name == f"ohlryn-{bot.name}.service"
        else f"ohlryn-{bot.name}.service"
    )
    unit_text = render_unit(server, bot, release=release, manifest_name=manifest.path.name)
    steps = (
        Step(
            "refuse a competing Ohlryn unit",
            _remote(
                server,
                "sh",
                "-c",
                f"active=$(systemctl is-active {shlex.quote(competing_unit)} 2>/dev/null || true); "
                "enabled=$(systemctl is-enabled "
                f"{shlex.quote(competing_unit)} 2>/dev/null || true); "
                'test "$active" != active && '
                'case "$enabled" in disabled|masked|not-found) exit 0;; *) exit 1;; esac',
            ),
        ),
        *_ship(server, bundle, incoming=incoming, release=release),
        *_ship_environment(server, bot, managed_environment),
        # Before the restart, deliberately. `doctor` does not acquire the runtime
        # directory, so it can answer for the new release while the old process
        # still holds it -- which is the only moment where finding a broken
        # bundle costs nothing.
        _doctor(server, bot, release=release, manifest_name=manifest.path.name),
        _preserve_unit(server, unit_name, bundle.digest),
        *_install_unit(server, unit_name),
        Step("reload the service manager", _sudo(server, "systemctl", "daemon-reload")),
        Step(
            "enable at boot" if bot.enabled else "disable at boot",
            _sudo(server, "systemctl", "enable" if bot.enabled else "disable", unit_name),
        ),
        Step(
            "restart the bot on the new release",
            _sudo(server, "systemctl", "restart", unit_name),
        ),
        Step("verify it is running", _remote(server, "systemctl", "is-active", unit_name)),
    )
    return DeployPlan(
        bot=bot.name,
        server=server.name,
        release=release,
        unit_name=unit_name,
        unit_text=unit_text,
        bundle=bundle,
        steps=steps,
        environment_files=managed_environment,
    )


def _managed_environment_files(
    bot: BotDeployment, sources: Sequence[Path]
) -> tuple[ManagedEnvironmentFile, ...]:
    if not sources:
        return ()
    if len(sources) != len(bot.env_files):
        raise LiveConfigError(
            f"bots.{bot.name} names {len(bot.env_files)} remote environment files but "
            f"{len(sources)} local environment files were supplied"
        )
    managed = []
    for index, (source, target_path) in enumerate(zip(sources, bot.env_files, strict=True)):
        if source.is_symlink() or not source.is_file():
            raise LiveConfigError(
                f"environment file {index + 1} for bots.{bot.name} must be a regular file, "
                f"not {source}"
            )
        mode = stat.S_IMODE(source.stat().st_mode)
        if mode != 0o600:
            raise LiveConfigError(f"environment file {source} must have mode 0600, not {mode:04o}")
        source = source.resolve()
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        target = PurePosixPath(target_path.as_posix())
        if digest not in target.name:
            raise LiveConfigError(
                f"managed environment target {target} must include its SHA-256 {digest}; "
                "a versioned path keeps rollback bound to the previous values"
            )
        managed.append(ManagedEnvironmentFile(source=source, target=target, sha256=digest))
    return tuple(managed)


def _release_root(server: ServerSettings) -> Path:
    """Where bundles are published, held to a shape a deploy can act on.

    Absolute, because the target host resolves it and a relative path would be
    read against whatever directory the ssh session started in -- the release
    would land somewhere nobody chose. And not the filesystem root: the plan
    creates directories under this and removes a staging one with `rm -rf`, so a
    value that names the whole filesystem is a typo worth refusing rather than
    carrying out.
    """

    if server.release_root is None:
        raise LiveConfigError(
            f"deploy manifest servers.{server.name} needs release_root to receive a bundle"
        )
    root = server.release_root
    if not root.is_absolute():
        raise LiveConfigError(
            f"deploy manifest servers.{server.name}.release_root must be an absolute path "
            f"on the target host, not {root}"
        )
    if root == Path(root.anchor):
        raise LiveConfigError(
            f"deploy manifest servers.{server.name}.release_root is the filesystem root; "
            "name a directory to publish releases under"
        )
    return root


def _outlives_the_release(manifest: DeployManifest, bot: BotDeployment) -> None:
    """Refuse a deployed bot whose durable state sits inside what a release replaces.

    The runtime directory holds the ledger, the checkpoint, the event log and the
    bot's own log. A release directory is named after its contents, so the next
    one is a different directory -- and a runtime directory inside the bundle
    goes with it. The bot would start every release with an empty ledger, and the
    log that recorded whatever made the release necessary would be gone with it.

    Only for a deployed bot. Resolving to somewhere under the bundle is the right
    answer for a run on the machine a person is sitting at, and the committed
    example does exactly that.
    """

    from ohlryn.application.live.config import load_live_run_config

    directory = load_live_run_config(bot.config, live=bot.live).runtime.directory
    root = manifest.path.parent.resolve()
    if directory.is_relative_to(root):
        raise LiveConfigError(
            f"bots.{bot.name} keeps its runtime directory inside the bundle "
            f"({directory}); a release replaces the bundle, so the ledger and the log "
            "would start empty on every deploy. Give runtime.directory a path outside it"
        )


def render_unit(
    server: ServerSettings,
    bot: BotDeployment,
    *,
    release: PurePosixPath,
    manifest_name: str,
) -> str:
    """One unit for one bot. Every setting it reads is in the release it names."""

    environment = "".join(f"EnvironmentFile={path.as_posix()}\n" for path in bot.env_files)
    manifest = release / manifest_name
    command = (
        f"/usr/bin/env PYTHONPATH={release} {server.executable} live run "
        f"--deploy {manifest} --bot {bot.name}"
    )
    return _UNIT_TEMPLATE.format(
        bot=bot.name,
        user="" if server.service_user is None else f"User={server.service_user}\n",
        release=release.as_posix(),
        environment=environment,
        command=command,
    )


def _ship(
    server: ServerSettings,
    bundle: Bundle,
    *,
    incoming: PurePosixPath,
    release: PurePosixPath,
) -> Iterator[Step]:
    """Into a staging name, then moved. A release directory that exists is whole.

    Copying straight into the final path would leave a half-shipped release
    looking like a complete one, and the name is a digest -- so the next deploy
    of the same contents would find it there and ship nothing.
    """

    yield Step(
        "make room for the new release",
        _remote(server, "rm", "-rf", "--", incoming.as_posix()),
    )
    directories = sorted({(incoming / entry.relative).parent.as_posix() for entry in bundle.files})
    yield Step(
        "create the release directories",
        _remote(server, "install", "-d", "-m", "0755", "--", *directories),
    )
    for entry in bundle.files:
        yield Step(
            f"copy {entry.relative.as_posix()}",
            (
                "scp",
                "-q",
                "--",
                str(entry.source),
                f"{server.host}:{(incoming / entry.relative).as_posix()}",
            ),
        )
    yield _verify_bundle(server, incoming, bundle, "verify transferred bundle bytes")
    yield Step(
        "publish the release under its digest",
        _remote(
            server,
            "sh",
            "-c",
            # Only when it is not already there. The name is the contents, so a
            # directory that exists holds exactly this bundle; replacing it would
            # rewrite files a running process is reading for no change at all.
            f"test -d {shlex.quote(release.as_posix())} "
            f"|| mv -- {shlex.quote(incoming.as_posix())} {shlex.quote(release.as_posix())}",
        ),
    )
    yield _verify_bundle(server, release, bundle, "verify published bundle bytes")
    yield Step(
        "remove unused staging directory", _remote(server, "rm", "-rf", "--", incoming.as_posix())
    )


def _ship_environment(
    server: ServerSettings,
    bot: BotDeployment,
    files: Sequence[ManagedEnvironmentFile],
) -> Iterator[Step]:
    """Install secret bytes outside the release before doctor reads them."""

    owner = server.service_user or "root"
    for index, entry in enumerate(files, start=1):
        suffix = "" if len(files) == 1 else f" {index}"
        staged = PurePosixPath("/tmp") / f".ohlryn-{bot.name}-{entry.sha256}.env"
        staged_q = shlex.quote(staged.as_posix())
        target_q = shlex.quote(entry.target.as_posix())
        parent_q = shlex.quote(entry.target.parent.as_posix())
        owner_q = shlex.quote(owner)
        expected = shlex.quote(entry.sha256)
        yield Step(
            f"prepare managed environment staging{suffix}",
            _remote(
                server,
                "sh",
                "-c",
                f"if [ -e {staged_q} ]; then "
                f"test -f {staged_q} && test ! -L {staged_q} && rm -f -- {staged_q}; fi",
            ),
        )
        yield Step(
            f"copy managed environment{suffix}",
            (
                "scp",
                "-p",
                "-q",
                "--",
                str(entry.source),
                f"{server.host}:{staged.as_posix()}",
            ),
        )
        yield Step(
            f"verify staged managed environment{suffix}",
            _remote(
                server,
                "sh",
                "-c",
                f"test -f {staged_q} && test ! -L {staged_q} && "
                f'test "$(stat -c %a {staged_q})" = 600 && '
                f"test \"$(sha256sum {staged_q} | cut -d ' ' -f 1)\" = {expected}",
            ),
        )
        yield Step(
            f"install managed environment{suffix}",
            _sudo(
                server,
                "sh",
                "-c",
                f"if [ -e {parent_q} ]; then "
                f"test -d {parent_q} && test ! -L {parent_q} && "
                f'test "$(stat -c %a {parent_q})" = 700 && '
                f'test "$(stat -c %U:%G {parent_q})" = {owner_q}:{owner_q}; '
                f"else install -d -m 0700 -o {owner_q} -g {owner_q} {parent_q}; fi && "
                f"if [ -e {target_q} ]; then test -f {target_q} && test ! -L {target_q}; "
                f"else install -m 0600 -o {owner_q} -g {owner_q} {staged_q} {target_q}; fi",
            ),
        )
        yield Step(
            f"verify managed environment{suffix}",
            _sudo(
                server,
                "sh",
                "-c",
                f"test -f {target_q} && test ! -L {target_q} && "
                f'test "$(stat -c %a {target_q})" = 600 && '
                f'test "$(stat -c %U:%G {target_q})" = {owner_q}:{owner_q} && '
                f"test \"$(sha256sum {target_q} | cut -d ' ' -f 1)\" = {expected}",
            ),
        )
        yield Step(
            f"remove managed environment staging{suffix}",
            _remote(server, "rm", "-f", "--", staged.as_posix()),
        )


def _verify_bundle(server: ServerSettings, root: PurePosixPath, bundle: Bundle, label: str) -> Step:
    """Check the copied bytes against the hashes used to name this plan."""

    expected = json.dumps(
        [(entry.relative.as_posix(), entry.sha256) for entry in bundle.files], separators=(",", ":")
    )
    script = (
        "import hashlib,json,pathlib,sys;"
        "root=pathlib.Path(sys.argv[1]);expected=json.loads(sys.argv[2]);"
        "bad=[name for name,digest in expected "
        "if (root/name).is_symlink() or not (root/name).is_file() "
        "or hashlib.sha256((root/name).read_bytes()).hexdigest()!=digest];"
        "sys.exit('bundle bytes differ: '+', '.join(bad)) if bad else None"
    )
    return Step(label, _remote(server, "python3", "-c", script, root.as_posix(), expected))


def _install_unit(server: ServerSettings, unit_name: str) -> Iterator[Step]:
    staged = PurePosixPath("/tmp") / unit_name
    yield Step(
        "stage the unit",
        ("ssh", server.host, f"cat > {shlex.quote(staged.as_posix())}"),
    )
    yield Step(
        "install the unit",
        _sudo(
            server,
            "install",
            "-m",
            "0644",
            "--",
            staged.as_posix(),
            (UNIT_DIRECTORY / unit_name).as_posix(),
        ),
    )


def _preserve_unit(server: ServerSettings, unit_name: str, digest: str) -> Step:
    """Leave the exact overwritten unit available for a manual revert."""

    target = UNIT_DIRECTORY / unit_name
    backup = UNIT_DIRECTORY / f"{unit_name}.before-{digest}"
    source = shlex.quote(target.as_posix())
    saved = shlex.quote(backup.as_posix())
    required = (
        "echo 'existing Ohlryn unit is missing' >&2; exit 1"
        if unit_name.startswith("ohlryn-bot-")
        else ":"
    )
    return Step(
        "preserve the previous unit",
        _sudo(
            server,
            "sh",
            "-c",
            f"if [ -e {source} ]; then test -f {source} && test ! -L {source} && "
            f"if [ -e {saved} ]; then test -f {saved} && test ! -L {saved}; fi && "
            f"install -m 0644 -- {source} {saved}; "
            f"else {required}; fi",
        ),
    )


def _remote(server: ServerSettings, *argv: str, run_as: str | None = None) -> tuple[str, ...]:
    command = shlex.join(argv)
    if run_as is not None:
        command = f"sudo -n -u {shlex.quote(run_as)} {command}"
    return ("ssh", server.host, command)


def _sudo(server: ServerSettings, *argv: str) -> tuple[str, ...]:
    return ("ssh", server.host, f"sudo -n {shlex.join(argv)}")


def _doctor(
    server: ServerSettings,
    bot: BotDeployment,
    *,
    release: PurePosixPath,
    manifest_name: str,
) -> Step:
    """Assemble the release with the environment its systemd unit will receive."""

    command = [
        "systemd-run",
        "--quiet",
        "--wait",
        "--pipe",
        "--collect",
        "--service-type=exec",
    ]
    if server.service_user is not None:
        command.append(f"--uid={server.service_user}")
    command.extend(f"--property=EnvironmentFile={path.as_posix()}" for path in bot.env_files)
    command.extend(
        (
            "env",
            f"PYTHONPATH={release}",
            server.executable,
            "live",
            "doctor",
            "--deploy",
            (release / manifest_name).as_posix(),
            "--bot",
            bot.name,
        )
    )
    return Step("assemble the new release without running it", _sudo(server, *command))


def _workspace_directory(bot: BotDeployment) -> Path | None:
    """The strategy source this bot drives, read the way the run reads it."""

    from ohlryn.application.live.config import load_live_run_config

    workspace = load_live_run_config(bot.config, live=bot.live).workspace
    if workspace is None:
        return None
    if not workspace.is_dir():
        raise LiveConfigError(
            f"bots.{bot.name} names a workspace that is not a directory: {workspace}"
        )
    return workspace


def _files_under(directory: Path) -> Iterable[Path]:
    return (
        path for path in directory.rglob("*") if path.is_file() and "__pycache__" not in path.parts
    )


def _inside(root: Path, path: Path, what: str) -> PurePosixPath:
    try:
        relative = path.relative_to(root)
    except ValueError:
        raise LiveConfigError(
            f"a bundle is the manifest's own directory, and this {what} is outside it: {path}"
        ) from None
    return PurePosixPath(*relative.parts)


def _digest(files: Sequence[BundleFile]) -> str:
    """One digest over every shipped path and its bytes.

    The paths are in it as well as the contents: two bundles holding the same
    files under different names are different deployments, and a digest that
    could not tell them apart would let one be published as the other.
    """

    running = hashlib.sha256()
    for entry in files:
        running.update(entry.relative.as_posix().encode("utf-8"))
        running.update(b"\0")
        running.update(bytes.fromhex(entry.sha256))
    return running.hexdigest()[:16]


def _bundle_file(source: Path, relative: PurePosixPath) -> BundleFile:
    return BundleFile(source, relative, hashlib.sha256(source.read_bytes()).hexdigest())


__all__ = [
    "UNIT_DIRECTORY",
    "Bundle",
    "BundleFile",
    "DeployPlan",
    "ManagedEnvironmentFile",
    "Step",
    "build_bundle",
    "build_deploy_plan",
    "render_unit",
]

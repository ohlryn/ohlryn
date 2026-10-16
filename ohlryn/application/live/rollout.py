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

from ohlryn.application.live.config import (
    LIVE_RUN_READY_LINE,
    POSITION_DISAGREEMENT_MARK,
    UNOWNED_VENUE_ORDERS_MARK,
    VERIFIED_RUN_ENV,
)
from ohlryn.application.live.deploy import (
    BotDeployment,
    DeployManifest,
    ServerSettings,
    reference_signs,
)
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.application.root import OHLRYN_ROOT_ENV, runtime_id

#: Where a rendered unit is installed. Fixed rather than configurable: a unit
#: somewhere else is a unit the service manager does not read, and the one
#: deployment that needed a different path would be better served by a symlink
#: than by every reader of this having to find out where units went.
UNIT_DIRECTORY = PurePosixPath("/etc/systemd/system")
NEEDRESTART_CONFIG = PurePosixPath("/etc/needrestart/conf.d/90-ohlryn-bots.conf")
NEEDRESTART_RULE = "$nrconf{override_rc}{qr(^ohlryn-)} = 0;\n"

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

#: How often a deployed bot's reference is refreshed. Every bot on a host waits
#: on one lock, so this is also the cadence of the host's refresh queue.
REFERENCE_INTERVAL = "15min"
#: How long a refresh waits for the host lock before its run counts as failed.
#: The waiting is done by ``flock``, a process of a few megabytes, rather than
#: by an interpreter that has already loaded the engine.
REFERENCE_LOCK_WAIT_SECONDS = 900

_REFERENCE_SERVICE_TEMPLATE = """\
[Unit]
Description=Ohlryn reference refresh for {bot}
After=network-online.target
Wants=network-online.target

[Service]
# One refresh, run by the release the bot itself runs. The host lock makes the
# bots on one machine take turns: a refresh is a backtest, and several at once
# would compete for the CPU and the exchange's rate limit.
Type=oneshot
{user}WorkingDirectory={release}
{environment}ExecStart={command}
StandardOutput=journal
StandardError=journal
SyslogIdentifier=ohlryn-reference-{runtime_id}
"""

_REFERENCE_TIMER_TEMPLATE = """\
[Unit]
Description=Refresh the Ohlryn reference for {bot} every {interval}

[Timer]
OnBootSec={interval}
OnUnitActiveSec={interval}
RandomizedDelaySec=2min
Unit={service}

[Install]
WantedBy=timers.target
"""

STAGE_UNIT_LABEL = "stage the unit"
#: Where a candidate plan crosses from "nothing running changed" to "the
#: registry names the new candidate" (a reapply confirms instead), and where
#: the bot itself is restarted. Each label starts with these words, and what a
#: failure left running is read from them (``deploy_failure_effect``).
ACTIVATE_LABEL = "activate the candidate"
CONFIRM_ACTIVE_LABEL = "confirm the candidate is still active"
RESTART_LABEL = "restart the bot"
STAGE_REFERENCE_SERVICE_LABEL = "stage the reference service"
STAGE_REFERENCE_TIMER_LABEL = "stage the reference timer"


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
    #: The sealed candidate's own digest, for a candidate deploy -- distinct
    #: from ``bundle.digest`` (the capsule's), and what ``registry.rollback``/
    #: ``retire`` need to name a target. ``None`` for the bundle path, which
    #: has no registry entry to name.
    candidate_digest: str | None = None
    #: The reference refresh this bot's release runs on a timer. Candidate
    #: deploys and rollbacks install both; the bundle path installs neither.
    reference_unit_text: str | None = None
    reference_timer_text: str | None = None
    #: The candidate is the one already active on the host: nothing is shipped
    #: or registered, only its environment and units are reinstalled.
    reapply: bool = False

    def stdin_for(self, step: Step) -> str | None:
        """The text a staging step writes on the host, fed to it on stdin.

        Units are rendered here and never written to the operator's disk, so the
        executor pipes each one into the step that stages it.
        """

        return {
            STAGE_UNIT_LABEL: self.unit_text,
            STAGE_REFERENCE_SERVICE_LABEL: self.reference_unit_text,
            STAGE_REFERENCE_TIMER_LABEL: self.reference_timer_text,
        }.get(step.label)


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
    candidate_digest: str | None = None,
    active_candidate_digest: str | None = None,
) -> DeployPlan:
    """Every command that puts one bot on its machine, in order.

    Ship, then check, then restart. The check reads the new bundle while the old
    process is still running, so a release that does not assemble never becomes a
    stopped bot.

    A bot naming ``candidate_root``/``candidate_digest`` takes the candidate
    path instead -- ship the capsule, materialize it on the target, register
    and activate it in that host's release registry, then check and restart
    against the release it produced. Everything from "the plan is the
    product" to "check before restart" still holds; only what gets shipped
    and what the unit points at differ.

    ``active_candidate_digest`` is what the host's registry names active, as
    the caller just read it. Naming the candidate itself makes this a reapply:
    the release is already there and active, so only its environment and
    units are reinstalled and the service restarted.
    """

    bot = manifest.bot(bot_name)
    if candidate_digest is not None:
        return _build_candidate_deploy_plan(
            manifest,
            bot_name,
            environment_files=environment_files,
            candidate_digest=candidate_digest,
            active_candidate_digest=active_candidate_digest,
        )
    if bot.is_local:
        raise LiveConfigError(
            f"bots.{bot_name} names no server, so there is nothing to ship; "
            f"run it here with: ohlryn live run --deploy {manifest.path} --bot {bot_name}"
        )
    server = manifest.servers[bot.server or ""]
    managed_environment = _managed_environment_files(bot, environment_files)
    release_root = _release_root(server)
    bundle = build_bundle(manifest, bot.name)
    _outlives_the_release(bot.name, bot.config, bot.live, boundary=manifest.path.parent.resolve())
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
                'case "$enabled" in ""|disabled|masked|not-found) exit 0;; *) exit 1;; esac',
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
        *_needrestart_steps(server, unit_name),
        Step(
            "enable at boot" if bot.enabled else "disable at boot",
            _sudo(server, "systemctl", "enable" if bot.enabled else "disable", unit_name),
        ),
        Step(
            f"{RESTART_LABEL} on the new release",
            _sudo(server, "systemctl", "restart", unit_name),
        ),
        _verify_running_step(server, unit_name),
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


def _build_candidate_deploy_plan(
    manifest: DeployManifest,
    bot_name: str,
    *,
    environment_files: Sequence[Path],
    candidate_digest: str,
    active_candidate_digest: str | None,
) -> DeployPlan:
    """The candidate path ``build_deploy_plan`` takes for a capsule/candidate bot.

    Ship, materialize and register (``prepare``) come from ``remote_materialize``
    (imported here, not at module level: that module imports ``Step`` from this
    one, so importing it back at the top would be a cycle) and stop short of
    activating. Activation happens here, after ``live doctor`` has checked the
    materialized release -- the same "ship, check, then restart" order the
    bundle path holds to, since activating is the promise that this release is
    the one that runs. Everything after -- preserve the previous unit, install,
    restart, verify -- reuses the exact same helpers the bundle path does; only
    what gets shipped and what the unit points at differ.

    Reapplying the active candidate ships and registers nothing: the release
    is materialized and the registry already names it, and ``activate`` refuses
    the active digest. In activate's place it confirms the candidate is still
    the active one, so a deploy that replaced it meanwhile stops the reapply
    before its unit is installed.
    """

    from ohlryn.application.live.remote_materialize import (
        build_activate_step,
        build_confirm_active_step,
        release_python,
        verified_run_directory,
    )
    from ohlryn.application.live.remote_materialize import (
        build_candidate_deploy_plan as build_candidate_shipment_plan,
    )
    from ohlryn.deployment import local_store

    bot = manifest.bot(bot_name)
    assert bot.candidate_root is not None  # noqa: S101 - derived for every v2 bot
    if bot.is_local:
        raise LiveConfigError(
            f"bots.{bot_name} names no server, so there is nothing to materialize"
        )
    server = manifest.servers[bot.server or ""]
    managed_environment = _managed_environment_files(bot, environment_files)
    try:
        candidate = local_store.read_candidate(bot.candidate_root, candidate_digest)
        capsule = candidate["capsule"]
        capsule_directory = local_store.capsule_directory(bot.candidate_root, capsule["digest"])
        candidate_path = local_store.candidate_path(bot.candidate_root, candidate_digest)
        reapply = candidate["digest"] == active_candidate_digest
        shipment_steps = (
            ()
            if reapply
            else build_candidate_shipment_plan(
                server,
                bot.name,
                capsule_directory,
                candidate_path,
                managed_root=server.managed_root,
            )
        )
    except ValueError as exc:
        raise LiveConfigError(f"bots.{bot_name}'s candidate is invalid: {exc}") from exc
    config_document, live_document = _candidate_capsule_documents(capsule, bot)
    verified_manifest, verified_sha256 = _verified_run_manifest(bot, candidate)
    verified_run = verified_run_directory(server.managed_root, candidate["digest"])
    # Reading the documents means this CLI's loader, whose rules may be newer
    # than the engine sealed with them. A reapplied release is not moved, and
    # it already runs from where these documents put it; `live doctor` below
    # still reads them with the release's own engine. A rollback does not read
    # them here either.
    if not reapply:
        _outlives_the_release(
            bot_name,
            capsule_directory / "payload" / config_document,
            None if live_document is None else capsule_directory / "payload" / live_document,
            boundary=capsule_directory.resolve(),
        )
    digest = capsule["digest"]
    release = server.managed_root / "releases" / digest
    unit_name = bot.unit_name
    competing_unit = (
        f"ohlryn-bot-{bot.name}.service"
        if unit_name == f"ohlryn-{bot.name}.service"
        else f"ohlryn-{bot.name}.service"
    )
    unit_text = render_candidate_unit(
        server,
        bot,
        release=release,
        config_document=config_document,
        live_document=live_document,
        verified_run=verified_run,
    )
    reference_unit_text = render_reference_unit(
        server, bot, release=release, config_document=config_document
    )
    reference_timer_text = render_reference_timer(bot)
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
                'case "$enabled" in ""|disabled|masked|not-found) exit 0;; *) exit 1;; esac',
            ),
        ),
        _prepare_server_root(server),
        *shipment_steps,
        *_ship_verified_run(
            server,
            verified_manifest,
            verified_sha256,
            verified_run,
            candidate_path=candidate_path if "verification" in candidate else None,
        ),
        *_ship_environment(server, bot, managed_environment),
        # Check before activating, the same reason the bundle path checks before
        # restarting: `activate` flips this bot's registry pointer, a promise
        # that this release runs, so nothing should make that promise until
        # `live doctor` has already proven the release assembles.
        _candidate_doctor(
            server,
            bot,
            release=release,
            config_document=config_document,
            live_document=live_document,
            verified_run=verified_run,
        ),
        build_confirm_active_step(
            server,
            managed_root=server.managed_root,
            bot=bot.name,
            candidate_digest=candidate["digest"],
        )
        if reapply
        else build_activate_step(
            server,
            release_python(server.managed_root, digest),
            managed_root=server.managed_root,
            bot=bot.name,
            candidate_digest=candidate["digest"],
        ),
        _preserve_unit(server, unit_name, digest),
        *_install_unit(server, unit_name),
        *_install_reference_units(server, bot),
        Step("reload the service manager", _sudo(server, "systemctl", "daemon-reload")),
        *_needrestart_steps(server, unit_name),
        Step(
            "enable at boot" if bot.enabled else "disable at boot",
            _sudo(server, "systemctl", "enable" if bot.enabled else "disable", unit_name),
        ),
        *_start_reference_timer(server, bot),
        # The operator approved this plan, and a bot the plan starts is meant
        # to trade: a runtime nobody has armed yet is armed with it. Only that
        # one. A halt an incident latched still waits for its exact re-arm.
        *(
            (_arm_new_runtime_step(server, bot, release_python(server.managed_root, digest)),)
            if bot.enabled
            else ()
        ),
        Step(
            f"{RESTART_LABEL} on its active release"
            if reapply
            else f"{RESTART_LABEL} on the new release",
            _sudo(server, "systemctl", "restart", unit_name),
        ),
        # A reapplied release is the one already running, possibly built before
        # the run printed its ready line -- the same reason a rollback does not
        # require it.
        _verify_running_step(server, unit_name, require_ready=not reapply),
    )
    return DeployPlan(
        bot=bot.name,
        server=server.name,
        release=release,
        unit_name=unit_name,
        unit_text=unit_text,
        bundle=_capsule_bundle(capsule_directory, capsule),
        steps=steps,
        environment_files=managed_environment,
        candidate_digest=candidate["digest"],
        reference_unit_text=reference_unit_text,
        reference_timer_text=reference_timer_text,
        reapply=reapply,
    )


def build_rollback_plan(manifest: DeployManifest, bot_name: str, *, to: str) -> DeployPlan:
    """Roll a candidate-mode bot back to a candidate it still holds retained.

    Ships nothing: the target already has this release materialized from
    when it was first activated (materializing never deletes a still-
    referenced release), so this only re-checks it, swaps the registry's
    active pointer (``registry.rollback``, refused for anything that is not
    an actual retained target for this bot), and re-points/restarts the
    systemd unit. Requires no local capsule or candidate files at all --
    everything needed (the registry entry, the target candidate document) is
    read live from the host itself, over ssh, which is the whole point: a
    rollback should not depend on whatever the operator's local checkout
    happens to still have on disk.

    ``to`` may be a full candidate digest or an unambiguous prefix of one,
    matched only against this bot's ``retained`` list -- never ``active`` or
    ``pending``, the same distinction ``registry.rollback`` itself enforces.
    """

    import subprocess

    from ohlryn.application.live.remote_materialize import (
        build_rollback_step,
        read_remote_candidate,
        read_remote_registry_entry,
        release_python,
        verified_run_directory,
    )

    bot = manifest.bot(bot_name)
    if bot.candidate_root is None:
        raise LiveConfigError(f"bots.{bot_name} names no candidate_root; nothing to roll back")
    if bot.is_local:
        raise LiveConfigError(f"bots.{bot_name} names no server, so there is nothing to roll back")
    server = manifest.servers[bot.server or ""]
    try:
        entry = read_remote_registry_entry(server, server.managed_root, bot.name)
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        raise LiveConfigError(
            f"bots.{bot_name}'s remote registry could not be read over ssh: {exc}"
        ) from exc
    if entry is None:
        raise LiveConfigError(
            f"bots.{bot_name} has never been deployed to {server.name}; nothing to roll back to"
        )
    active = entry.get("active")
    if not isinstance(active, dict) or not isinstance(active.get("candidate_digest"), str):
        raise LiveConfigError(f"bots.{bot_name} has no active candidate to roll back from")
    active_digest = active["candidate_digest"]
    try:
        control_candidate = read_remote_candidate(server, server.managed_root, active_digest)
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        raise LiveConfigError(
            f"bots.{bot_name}'s active candidate {active_digest} could not be read: {exc}"
        ) from exc
    retained_digest = _match_retained_digest(entry, to, bot_name)
    try:
        candidate = read_remote_candidate(server, server.managed_root, retained_digest)
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        raise LiveConfigError(
            f"bots.{bot_name}'s retained candidate {retained_digest} could not be read: {exc}"
        ) from exc
    capsule = candidate["capsule"]
    config_document, live_document = _candidate_capsule_documents(capsule, bot)
    digest = capsule["digest"]
    release = server.managed_root / "releases" / digest
    unit_name = bot.unit_name
    # Retained candidates were deployed through this same plan, so the run
    # that verified them is already under the server's verified/ directory.
    verified_run = verified_run_directory(server.managed_root, retained_digest)
    unit_text = render_candidate_unit(
        server,
        bot,
        release=release,
        config_document=config_document,
        live_document=live_document,
        verified_run=verified_run,
    )
    # The reference follows the bot: after a rollback it is refreshed by the
    # release the bot runs again, not by the one it was rolled back from.
    reference_unit_text = render_reference_unit(
        server, bot, release=release, config_document=config_document
    )
    reference_timer_text = render_reference_timer(bot)
    steps = (
        # Check before the promise, the same reason the deploy path checks
        # before activating: rollback is also a promise that this release
        # runs, so nothing should make it until doctor has re-proven the
        # release still assembles.
        _candidate_doctor(
            server,
            bot,
            release=release,
            config_document=config_document,
            live_document=live_document,
            verified_run=verified_run,
        ),
        build_rollback_step(
            server,
            release_python(server.managed_root, control_candidate["capsule"]["digest"]),
            managed_root=server.managed_root,
            bot=bot.name,
            candidate_digest=retained_digest,
        ),
        _preserve_unit(server, unit_name, digest),
        *_install_unit(server, unit_name),
        *_install_reference_units(server, bot),
        Step("reload the service manager", _sudo(server, "systemctl", "daemon-reload")),
        *_needrestart_steps(server, unit_name),
        Step(
            "enable at boot" if bot.enabled else "disable at boot",
            _sudo(server, "systemctl", "enable" if bot.enabled else "disable", unit_name),
        ),
        *_start_reference_timer(server, bot),
        Step(
            f"{RESTART_LABEL} on the rolled-back release",
            _sudo(server, "systemctl", "restart", unit_name),
        ),
        _verify_running_step(server, unit_name, require_ready=False),
    )
    return DeployPlan(
        bot=bot.name,
        server=server.name,
        release=release,
        unit_name=unit_name,
        unit_text=unit_text,
        # Nothing is shipped, so there is no local payload to enumerate --
        # the capsule digest alone is still meaningful identity for a receipt.
        bundle=Bundle(digest=digest, files=()),
        steps=steps,
        candidate_digest=retained_digest,
        reference_unit_text=reference_unit_text,
        reference_timer_text=reference_timer_text,
    )


def _match_retained_digest(entry: dict, requested: str, bot_name: str) -> str:
    """Resolve ``requested`` (a full digest or an unambiguous prefix) against
    a bot's actual retained rollback targets. Deliberately narrow: matching
    against ``active``/``pending`` too would let this "roll back" to the
    release already running, or to one nothing has finished registering yet
    -- ``registry.rollback`` itself refuses both for the same reason.
    """

    retained = [item["candidate_digest"] for item in entry.get("retained", ())]
    matches = [digest for digest in retained if digest == requested or digest.startswith(requested)]
    if not matches:
        raise LiveConfigError(
            f"bots.{bot_name} has no retained candidate matching {requested!r}; retained: "
            f"{', '.join(sorted(retained)) or 'none'}"
        )
    if len(matches) > 1:
        raise LiveConfigError(
            f"bots.{bot_name}: {requested!r} matches more than one retained candidate: "
            f"{', '.join(sorted(matches))}; give more of the digest"
        )
    return matches[0]


def _candidate_capsule_documents(capsule: dict, bot: BotDeployment) -> tuple[str, str | None]:
    """Which of a capsule's own embedded documents are this bot's config and live.

    Named by the manifest, not by a fixed convention: ``strategy-run.jsonc`` is
    the one strategy document a capsule embeds, but the live document varies by
    account (``live-a.jsonc``, ``live-b.jsonc``, ...), and a capsule shared by
    several bots may embed more than one. Using this bot's own ``config``/
    ``live`` file names, rather than a name guessed at here, is what keeps a
    bot pointed at the account its manifest actually names.
    """

    documents = capsule.get("documents", {})
    config_document = bot.config.name
    if config_document not in documents:
        raise LiveConfigError(
            f"capsule at {capsule.get('digest', '?')} has no {config_document!r} among its "
            f"documents; bots.{bot.name}.config names a document this capsule does not embed"
        )
    live_document = None if bot.live is None else bot.live.name
    if live_document is not None and live_document not in documents:
        raise LiveConfigError(
            f"capsule at {capsule.get('digest', '?')} has no {live_document!r} among its "
            f"documents; bots.{bot.name}.live names a document this capsule does not embed"
        )
    return config_document, live_document


def _capsule_bundle(capsule_directory: Path, capsule: dict) -> Bundle:
    """The capsule's own content-addressed identity, in ``Bundle`` shape.

    ``Bundle`` declares nothing bundle-specific -- a digest and files with
    their own sha256 -- so a candidate deploy's receipt can record exactly
    what it shipped through the same ``bundle_digest``/``bundle_files``
    fields ``deploy_receipt.py`` already reads, without that module needing
    to know a candidate deploy exists.
    """

    from ohlryn.deployment.integrity import payload_files

    files = [
        BundleFile(
            capsule_directory / "capsule.json",
            PurePosixPath("capsule.json"),
            hashlib.sha256((capsule_directory / "capsule.json").read_bytes()).hexdigest(),
        )
    ]
    for relative, digest in payload_files(capsule).items():
        files.append(
            BundleFile(
                capsule_directory / "payload" / relative,
                PurePosixPath("payload") / relative,
                digest,
            )
        )
    ordered = tuple(sorted(files, key=lambda entry: entry.relative.as_posix()))
    return Bundle(digest=capsule["digest"], files=ordered)


def render_candidate_unit(
    server: ServerSettings,
    bot: BotDeployment,
    *,
    release: PurePosixPath,
    config_document: str,
    live_document: str | None,
    verified_run: PurePosixPath,
) -> str:
    """One unit for one candidate-mode bot.

    Every setting it reads is inside the release the capsule materialized --
    no ``PYTHONPATH`` manipulation, no deploy manifest shipped for the
    runtime to read back from. The release's own launcher is already
    isolated to exactly the engine and dependencies its capsule declared.
    """

    environment = (
        _unit_environment(OHLRYN_ROOT_ENV, server.root.as_posix())
        + _unit_environment(VERIFIED_RUN_ENV, verified_run.as_posix())
        + "".join(f"EnvironmentFile={path.as_posix()}\n" for path in bot.env_files)
    )
    launcher = release / "bin" / "ohlryn"
    parts = [
        f"{OHLRYN_ROOT_ENV}={server.root.as_posix()}",
        f"{VERIFIED_RUN_ENV}={verified_run.as_posix()}",
        launcher.as_posix(),
        "live",
        "run",
        "--config",
        (release / "payload" / config_document).as_posix(),
    ]
    if live_document is not None:
        parts += ["--live", (release / "payload" / live_document).as_posix()]
    if bot.serving is not None:
        # No manifest ships with the release, so the monitor it declared is
        # stated on the command line; ``live run`` rebuilds the same settings.
        parts += [
            "--serve-id",
            bot.serving.id,
            "--serve-host",
            bot.serving.host,
            "--serve-port",
            str(bot.serving.port),
            "--allow-origin",
            ",".join(bot.serving.allow_origins),
        ]
    command = "/usr/bin/env " + shlex.join(parts)
    return _UNIT_TEMPLATE.format(
        bot=bot.name,
        user=f"User={server.service_user}\n",
        release=release.as_posix(),
        environment=environment,
        command=command,
    )


def reference_unit_names(bot: BotDeployment) -> tuple[str, str]:
    """The reference refresh's service and timer, named by the bot's runtime id."""

    stem = f"ohlryn-reference-{runtime_id(bot.name)}"
    return f"{stem}.service", f"{stem}.timer"


def render_reference_unit(
    server: ServerSettings,
    bot: BotDeployment,
    *,
    release: PurePosixPath,
    config_document: str,
) -> str:
    """One oneshot refresh of this bot's reference, run by the bot's own release.

    The release's launcher is the engine the bot runs, so the reference is
    produced by exactly that engine and strategy. ``flock`` waits for the host
    lock before the interpreter starts, which is what lets every bot on a host
    share one queue without each keeping a loaded interpreter waiting. It reads
    only the bot document: a candidate release holds one merged document --
    and, on a venue whose history is read with the bot's keys (KIS), the bot's
    environment files, as the bot's own unit loads them.
    """

    launcher = release / "bin" / "ohlryn"
    command = shlex.join(
        [
            "/usr/bin/flock",
            "-w",
            str(REFERENCE_LOCK_WAIT_SECONDS),
            (server.managed_root / "reference.lock").as_posix(),
            launcher.as_posix(),
            "reference",
            "refresh",
            "--config",
            (release / "payload" / config_document).as_posix(),
            "--bot",
            runtime_id(bot.name),
        ]
    )
    return _REFERENCE_SERVICE_TEMPLATE.format(
        bot=bot.name,
        runtime_id=runtime_id(bot.name),
        user=f"User={server.service_user}\n",
        release=release.as_posix(),
        environment=_unit_environment(OHLRYN_ROOT_ENV, server.root.as_posix())
        + (
            "".join(f"EnvironmentFile={path.as_posix()}\n" for path in bot.env_files)
            if reference_signs(bot)
            else ""
        ),
        command=command,
    )


def render_reference_timer(bot: BotDeployment) -> str:
    """The schedule for :func:`render_reference_unit`'s service."""

    service, _timer = reference_unit_names(bot)
    return _REFERENCE_TIMER_TEMPLATE.format(
        bot=bot.name, interval=REFERENCE_INTERVAL, service=service
    )


def _install_reference_units(server: ServerSettings, bot: BotDeployment) -> Iterator[Step]:
    service, timer = reference_unit_names(bot)
    yield from _stage_and_install(
        server,
        service,
        stage=STAGE_REFERENCE_SERVICE_LABEL,
        install="install the reference service",
    )
    yield from _stage_and_install(
        server, timer, stage=STAGE_REFERENCE_TIMER_LABEL, install="install the reference timer"
    )


def _start_reference_timer(server: ServerSettings, bot: BotDeployment) -> tuple[Step, ...]:
    """Enable the timer, and restart it so an edited schedule takes effect now.

    A bot declared off stops its timer too: refreshing a reference nobody is
    trading against would only spend the host's CPU and the exchange's limit.
    """

    _service, timer = reference_unit_names(bot)
    if not bot.enabled:
        return (
            Step(
                "stop the reference timer",
                _sudo(server, "systemctl", "disable", "--now", timer),
            ),
        )
    return (
        Step("enable the reference timer", _sudo(server, "systemctl", "enable", timer)),
        Step("start the reference timer", _sudo(server, "systemctl", "restart", timer)),
    )


def _candidate_doctor(
    server: ServerSettings,
    bot: BotDeployment,
    *,
    release: PurePosixPath,
    config_document: str,
    live_document: str | None,
    verified_run: PurePosixPath,
) -> Step:
    """Assemble the candidate release with the environment its unit will receive."""

    command = [
        "systemd-run",
        "--quiet",
        "--wait",
        "--pipe",
        "--collect",
        "--service-type=exec",
    ]
    command.append(f"--uid={server.service_user}")
    command.append(f"--property=Environment={OHLRYN_ROOT_ENV}={server.root.as_posix()}")
    command.append(f"--property=Environment={VERIFIED_RUN_ENV}={verified_run.as_posix()}")
    command.extend(f"--property=EnvironmentFile={path.as_posix()}" for path in bot.env_files)
    command.extend(
        (
            "env",
            f"{OHLRYN_ROOT_ENV}={server.root.as_posix()}",
            f"{VERIFIED_RUN_ENV}={verified_run.as_posix()}",
            (release / "bin" / "ohlryn").as_posix(),
            "live",
            "doctor",
            "--config",
            (release / "payload" / config_document).as_posix(),
        )
    )
    if live_document is not None:
        command.extend(("--live", (release / "payload" / live_document).as_posix()))
    return Step("assemble the new release without running it", _sudo(server, *command))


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


def _outlives_the_release(
    bot_name: str, config: Path, live: Path | None, *, boundary: Path
) -> None:
    """Refuse a deployed bot whose durable state sits inside what a release replaces.

    The runtime directory holds the ledger, the checkpoint, the event log and the
    bot's own log. A release directory is named after its contents, so the next
    one is a different directory -- and a runtime directory inside the bundle
    goes with it. The bot would start every release with an empty ledger, and the
    log that recorded whatever made the release necessary would be gone with it.

    ``config``/``live`` and ``boundary`` are the documents and the directory that
    will actually exist on the target -- for the bundle path that is the bundle's
    own root; for a candidate that is the capsule's ``payload`` directory, which
    is what the release's own ``payload`` mirrors byte for byte. Checking the
    operator's local copies against the local manifest's directory would answer
    a question about files that are never shipped.

    Only for a deployed bot. Resolving to somewhere under the bundle is the right
    answer for a run on the machine a person is sitting at, and the committed
    example does exactly that.
    """

    if live is None:
        from ohlryn.application.live.config import load_live_run_config

        directory = load_live_run_config(config).runtime.directory
    else:
        # Q4.5-A removes sidecars from the runtime loader. The v1 deploy
        # manifest still names them until Q4.5-C rewrites that manifest, so
        # rollout planning reads only the durable runtime location here; it
        # never assembles or starts the removed two-document runtime.
        from ohlryn.application.live.bot_config import (
            _load_legacy_deploy_live_document,
            read_runtime,
        )

        live_document = _load_legacy_deploy_live_document(live)
        directory = read_runtime(live_document, live.parent.resolve()).directory
    if directory.is_relative_to(boundary):
        raise LiveConfigError(
            f"bots.{bot_name} keeps its runtime directory inside the bundle "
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

    environment = _unit_environment(OHLRYN_ROOT_ENV, server.root.as_posix()) + "".join(
        f"EnvironmentFile={path.as_posix()}\n" for path in bot.env_files
    )
    manifest = release / manifest_name
    command = (
        f"/usr/bin/env PYTHONPATH={release} {OHLRYN_ROOT_ENV}={server.root.as_posix()} "
        f"{server.executable} live run "
        f"--deploy {manifest} --bot {bot.name}"
    )
    return _UNIT_TEMPLATE.format(
        bot=bot.name,
        user=f"User={server.service_user}\n",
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


def _verified_run_manifest(bot: BotDeployment, candidate: dict) -> tuple[Path, str]:
    """The local run manifest this candidate sealed, and the digest it sealed.

    The order gate reads only a run's ``manifest.json``, so that one small
    file is what ships -- never the run's datasets. It must still be the exact
    file the candidate attested, or the gate would hold the bot to a run the
    candidate never verified.
    """

    assert bot.candidate_root is not None  # noqa: S101 - checked by the caller
    from ohlryn.deployment import local_store

    attested = candidate["attestation"].get("run_files", {}).get("manifest.json")
    if not isinstance(attested, str):
        raise LiveConfigError(
            f"bots.{bot.name}'s candidate attests no run manifest.json; rebuild the candidate"
        )
    path = local_store.run_artifact_directory(bot.candidate_root, candidate["digest"])
    path = path / "manifest.json"
    try:
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        raise LiveConfigError(
            f"bots.{bot.name}'s verification run manifest {path} cannot be read ({exc}); "
            "rebuild the candidate"
        ) from exc
    if actual != attested:
        raise LiveConfigError(
            f"bots.{bot.name}'s verification run manifest {path} is not the one its "
            "candidate sealed; rebuild the candidate"
        )
    if "verification" in candidate:
        from ohlryn.deployment.candidate import require_local_run_binding

        try:
            require_local_run_binding(candidate, path.read_bytes())
        except (OSError, ValueError) as exc:
            raise LiveConfigError(
                f"bots.{bot.name}'s local performance evidence is invalid: {exc}"
            ) from exc
    return path, attested


def _ship_verified_run(
    server: ServerSettings,
    source: Path,
    sha256: str,
    directory: PurePosixPath,
    *,
    candidate_path: Path | None = None,
) -> Iterator[Step]:
    """Ship the original run and, for local performance, its sealed evidence.

    One shipment: each file is checked against its digest on the target and
    only then replaces what that directory held.
    """
    from ohlryn.application.live.remote_materialize import ship_files_step

    files = {"manifest.json": (source, sha256)}
    label = "ship the verified run manifest"
    if candidate_path is not None:
        files["candidate.json"] = (
            candidate_path,
            hashlib.sha256(candidate_path.read_bytes()).hexdigest(),
        )
        label += " and local performance evidence"
    yield ship_files_step(
        f"{label} (verified by bytes)",
        server,
        files,
        directory,
        what="verified run",
        replace=False,
    )


def _ship_environment(
    server: ServerSettings,
    bot: BotDeployment,
    files: Sequence[ManagedEnvironmentFile],
) -> Iterator[Step]:
    """Install secret bytes outside the release before doctor reads them."""

    owner = server.service_user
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
                # An existing runtime directory must belong to the service user
                # and be writable by nobody else; its group and read bits are
                # left alone (an observer group may read the ledger there), and
                # the environment file itself is still installed 0600.
                f"if [ -e {parent_q} ]; then "
                f"test -d {parent_q} && test ! -L {parent_q} && "
                f'test "$(stat -c %U {parent_q})" = {owner_q} && '
                f'test -z "$(find {parent_q} -maxdepth 0 -perm /022)"; '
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


def _prepare_server_root(server: ServerSettings) -> Step:
    """Create the server root and its shared directories before anything writes into them.

    Materialize and register run as the ssh user, and the bot and the reference
    timer write under ``<root>/data`` and ``<root>/reference``. The root's
    parent (``/var/lib`` by default) is root-owned, so only sudo can create it;
    once created, the root belongs to the service user like every state
    directory below it. A directory that already exists is left as it is --
    re-owning one could cut off whoever else reads it -- but must be a real
    directory rather than a symlink to somewhere else.
    """

    owner = shlex.quote(server.service_user)
    commands = []
    for directory in (server.root, server.managed_root, server.data_root, server.reference_root):
        target = shlex.quote(directory.as_posix())
        commands.append(
            f"if [ -e {target} ]; then test -d {target} && test ! -L {target}; "
            f"else install -d -m 0755 -o {owner} -g {owner} {target}; fi"
        )
    return Step("prepare the server root", _sudo(server, "sh", "-c", " && ".join(commands)))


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
    yield from _stage_and_install(
        server, unit_name, stage=STAGE_UNIT_LABEL, install="install the unit"
    )


def _stage_and_install(
    server: ServerSettings, unit_name: str, *, stage: str, install: str
) -> Iterator[Step]:
    """Write a unit to the host from stdin (see ``DeployPlan.stdin_for``), then
    install it where the service manager reads units."""

    staged = PurePosixPath("/tmp") / unit_name
    yield Step(
        stage,
        ("ssh", server.host, f"cat > {shlex.quote(staged.as_posix())}"),
    )
    yield Step(
        install,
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


def _preserve_unit(server: ServerSettings, unit_name: str, _digest: str) -> Step:
    """Leave the exact overwritten unit available for a manual revert."""

    target = UNIT_DIRECTORY / unit_name
    # One recoverable previous unit per bot; digest-suffixed copies accumulated
    # forever even though only current and previous releases are retained.
    backup = UNIT_DIRECTORY / f"{unit_name}.before"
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


def _needrestart_steps(server: ServerSettings, unit_name: str) -> tuple[Step, Step]:
    """Install idempotently and prove this unit is excluded before restart."""

    target = shlex.quote(NEEDRESTART_CONFIG.as_posix())
    content = shlex.quote(NEEDRESTART_RULE)
    install = (
        "if [ ! -d /etc/needrestart ]; then "
        "echo 'needrestart not installed; exclusion skipped'; exit 0; fi; "
        "tmp=$(mktemp); trap 'rm -f \"$tmp\"' EXIT; "
        f'printf %s {content} > "$tmp"; '
        f'if ! cmp -s "$tmp" {target}; then install -m 0644 -- "$tmp" {target}; fi'
    )
    perl = (
        "our %nrconf; do '/etc/needrestart/needrestart.conf'; "
        "for my $f (glob('/etc/needrestart/conf.d/*.conf')) { do $f; } "
        "my $unit=$ARGV[0]; for my $pattern (keys %{$nrconf{override_rc}}) { "
        "exit 0 if $unit =~ /$pattern/ && $nrconf{override_rc}{$pattern} == 0; } exit 1;"
    )
    verify = (
        "if [ ! -d /etc/needrestart ]; then exit 0; fi; "
        f"perl -e {shlex.quote(perl)} {shlex.quote(unit_name)}"
    )
    return (
        Step("install the needrestart exclusion", _sudo(server, "sh", "-c", install)),
        Step("verify the needrestart exclusion", _sudo(server, "sh", "-c", verify)),
    )


def _remote(server: ServerSettings, *argv: str, run_as: str | None = None) -> tuple[str, ...]:
    command = shlex.join(argv)
    if run_as is not None:
        command = f"sudo -n -u {shlex.quote(run_as)} {command}"
    return ("ssh", server.host, command)


#: How long a restarted bot has to say it is ready before the deploy calls the
#: restart failed. A live account took about eight seconds to reach recovery;
#: the margin is for exchange metadata, history and strategy warm-up.
STARTUP_SIGNAL_TIMEOUT_SECONDS = 120

#: The shortest a restarted bot must stay up with one process, signal or not --
#: the window the check held before it read the signal at all.
STARTUP_SETTLE_SECONDS = 10

VERIFY_STARTED_LABEL = "verify the bot finishes starting"
ARM_NEW_RUNTIME_LABEL = "arm safety-control if this runtime was never armed"

#: Run by the release about to start, against the latch in the bot's runtime
#: directory, with only what every release since safety-control has: ``status``
#: and ``rearm``. A runtime with no latch at all -- a new directory -- is armed
#: as ``live safety re-arm --incident-id uninitialized`` arms it. Every other
#: state is left exactly as it is: running, an incident's halt (which only its
#: own re-arm clears), and a latch it cannot read.
_ARM_NEW_RUNTIME_SCRIPT = (
    "import asyncio,sys\n"
    "from pathlib import Path\n"
    "from ohlryn.application.live.errors import SafetyTransitionError\n"
    "from ohlryn.application.live.safety import (\n"
    "    UNINITIALIZED_INCIDENT_ID, LedgerSafetyRepository, SafetyArtifactStatus)\n"
    "latch = LedgerSafetyRepository(Path(sys.argv[1]))\n"
    "status = asyncio.run(latch.status())\n"
    "if status.artifact_status is SafetyArtifactStatus.MISSING:\n"
    "    try:\n"
    "        status = asyncio.run(latch.rearm(UNINITIALIZED_INCIDENT_ID))\n"
    "        print('safety-control: armed a runtime that was never armed')\n"
    "    except SafetyTransitionError:\n"
    "        status = asyncio.run(latch.status())\n"
    "print(f'safety-control: {status.state.value} ({status.artifact_status.value}, '\n"
    "      f'incident {status.incident_id or \"none\"})')\n"
)


def _arm_new_runtime_step(
    server: ServerSettings, bot: BotDeployment, python: PurePosixPath
) -> Step:
    """Arm the bot's safety latch if its runtime directory has never had one.

    A new directory starts entry-halted under the synthetic ``uninitialized``
    incident, so that nobody trades from one before deciding to. Applying a
    plan that starts the bot is that decision, made with the plan in view; a
    deploy that left the latch alone started a bot that withheld every entry
    and still reported a clean start.
    """

    runtime = server.root / runtime_id(bot.name)
    return Step(
        ARM_NEW_RUNTIME_LABEL,
        _remote(server, str(python), "-c", _ARM_NEW_RUNTIME_SCRIPT, runtime.as_posix()),
    )


#: The most startup warning lines a deploy brings back. A run that warns more
#: than this in its first seconds has one problem said many times, and the
#: journal on the server keeps every line.
STARTUP_WARNING_LIMIT = 200

#: A live run's own WARNING-or-worse line on its stream handler, which is how
#: it reaches the journal: stderr carries no syslog priority, so the level is
#: read from the text the run wrote (`runtime_logs._STREAM_FORMAT`).
_STARTUP_WARNING_PATTERN = r"^\[[^]]*\] \[(WARNING|ERROR|CRITICAL)\] ."

_UNIT_STARTUP_CHECK = """\
unit=$1
ready=$2
timeout=$3
settle=$4
strict=$5
warnings=$6
limit=$7
pid=$(systemctl show -P MainPID "$unit") || exit 1
restarts=$(systemctl show -P NRestarts "$unit") || exit 1
invocation=$(systemctl show -P InvocationID "$unit") || exit 1
if [ "$pid" = 0 ] || [ -z "$pid" ] || [ -z "$invocation" ]; then
    echo "$unit has no running process" >&2
    exit 1
fi
# What this invocation warned about while it started, on stdout; the
# operator reads it beside the result and the receipt keeps it.
report_warnings() {
    journalctl --quiet --no-pager --output=cat "_SYSTEMD_INVOCATION_ID=$invocation" |
        grep -E -- "$warnings" | head -n "$limit"
    return 0
}
elapsed=0
seen=
while :; do
    sleep 1
    elapsed=$((elapsed + 1))
    state=$(systemctl is-active "$unit") || {
        echo "$unit is $state ${elapsed}s after the restart, before it finished starting" >&2
        exit 1
    }
    current_pid=$(systemctl show -P MainPID "$unit") || exit 1
    current_restarts=$(systemctl show -P NRestarts "$unit") || exit 1
    if [ "$state" != active ] ||
       [ "$current_pid" != "$pid" ] ||
       [ "$current_restarts" != "$restarts" ]; then
        echo "$unit stopped or restarted ${elapsed}s after the restart (state=$state)" >&2
        exit 1
    fi
    if [ -z "$seen" ] &&
       journalctl --quiet --no-pager --output=cat "_SYSTEMD_INVOCATION_ID=$invocation" |
           grep -qxF -- "$ready"; then
        seen=1
    fi
    if [ -n "$seen" ] && [ "$elapsed" -ge "$settle" ]; then
        report_warnings
        exit 0
    fi
    if [ "$elapsed" -ge "$timeout" ]; then
        if [ "$strict" = 1 ]; then
            echo "$unit is running but did not print '$ready' within ${timeout}s" >&2
            exit 1
        fi
        echo "warning: $unit stayed up ${timeout}s without printing '$ready';" \
            "a release older than this check never prints it" >&2
        report_warnings
        exit 0
    fi
done
"""


def _verify_running_step(
    server: ServerSettings, unit_name: str, *, require_ready: bool = True
) -> Step:
    """Wait for the restarted process to say it finished starting.

    A live process can be alive and still on its way to failing: recovery reads
    the checkpoint and the venue, and refuses to run on what it cannot resolve,
    seconds after systemd has called the unit active. So the check waits for
    the line the run prints once recovery has passed and its strategies have
    started, read from this invocation's own journal so an earlier run's line
    cannot answer for it. Until then the same main process must stay active
    with no restart; one that exits, restarts or never says so in time fails.

    ``require_ready`` is off for a rollback and a reapply only: their target may
    be a release built before the run printed the line. Refusing a rollback
    that is in fact running would leave the operator with no way back at all,
    and refusing a reapply would send them back to the unit it replaced. A crash or
    restart still fails it, and a missing line is reported as a warning.

    Root, unlike the old check: an unprivileged ssh user cannot read the
    journal of a system unit.
    """

    return Step(
        VERIFY_STARTED_LABEL,
        _sudo(
            server,
            "sh",
            "-c",
            _UNIT_STARTUP_CHECK,
            "--",
            unit_name,
            LIVE_RUN_READY_LINE,
            str(STARTUP_SIGNAL_TIMEOUT_SECONDS),
            str(STARTUP_SETTLE_SECONDS),
            "1" if require_ready else "0",
            _STARTUP_WARNING_PATTERN,
            str(STARTUP_WARNING_LIMIT),
        ),
    )


@dataclass(frozen=True, slots=True)
class StartupWarning:
    """One WARNING-or-worse line the restarted bot logged while it started."""

    kind: str
    line: str


#: The kinds a deploy names apart, each with the words its lines contain.
STARTUP_WARNING_KINDS: tuple[tuple[str, str], ...] = (
    ("unowned_venue_orders", UNOWNED_VENUE_ORDERS_MARK),
    ("position_disagreement", POSITION_DISAGREEMENT_MARK),
)


def startup_warnings(output: str) -> tuple[StartupWarning, ...]:
    """Read the startup check's stdout as the warnings it brought back."""

    found = []
    for raw in output.splitlines():
        line = raw.strip()
        if not line:
            continue
        kind = next((kind for kind, mark in STARTUP_WARNING_KINDS if mark in line), "other")
        found.append(StartupWarning(kind, line))
    return tuple(found)


def startup_failure_guidance(
    plan: DeployPlan, *, manifest: Path, previous_candidate: str | None
) -> tuple[str, ...]:
    """What an operator can do when the restarted bot did not finish starting.

    The unit has `Restart=on-failure`, so a release that cannot start keeps
    retrying until systemd gives up; the bot is not trading meanwhile. The
    previous candidate is still retained in the registry, and the unit it ran
    under is kept beside the new one.
    """

    lines = [
        f"the bot did not finish starting on {plan.candidate_digest or plan.release}; "
        f"read why on {plan.server} with: sudo journalctl -u {plan.unit_name} -n 200",
        f"the unit it replaced is kept at {(UNIT_DIRECTORY / plan.unit_name).as_posix()}.before",
    ]
    return (*lines, way_back(plan, manifest=manifest, previous_candidate=previous_candidate))


def way_back(plan: DeployPlan, *, manifest: Path, previous_candidate: str | None) -> str:
    """How to undo this deploy: the previous candidate, the replaced unit, or a stop."""

    if plan.reapply:
        # The candidate did not change; what did is the unit and its
        # environment, so the way back is the unit this one replaced.
        unit = (UNIT_DIRECTORY / plan.unit_name).as_posix()
        return (
            f"go back to the unit it replaced on {plan.server} with: "
            f"sudo install -m 0644 -- {unit}.before {unit} && sudo systemctl daemon-reload && "
            f"sudo systemctl restart {plan.unit_name}"
        )
    if previous_candidate is not None and previous_candidate != plan.candidate_digest:
        return "go back to the previous candidate with: " + shlex.join(
            (
                "ohlryn",
                "rollback",
                "--deploy",
                str(manifest),
                "--bot",
                plan.bot,
                "--to",
                previous_candidate,
            )
        )
    return (
        f"there is no previous candidate to go back to; stop it on {plan.server} with: "
        f"sudo systemctl stop {plan.unit_name}"
    )


def deploy_failure_effect(
    plan: DeployPlan, failed_index: int, *, manifest: Path, previous_candidate: str | None
) -> tuple[str, tuple[str, ...]]:
    """What a failure at one step left running, and what to do next.

    Read from where the step sits in the plan's own order: nothing before
    activation (or, for a reapply, the confirmation that stands in for it)
    changes what runs; after it, the registry names the new candidate while
    the old process still runs until the restart; from the restart on, the
    bot may not be running at all. ``failed_index`` is zero-based.
    """

    labels = [step.label for step in plan.steps]
    gate = next(
        (
            index
            for index, label in enumerate(labels)
            if label.startswith((ACTIVATE_LABEL, CONFIRM_ACTIVE_LABEL))
        ),
        None,
    )
    restart = next(
        (index for index, label in enumerate(labels) if label.startswith(RESTART_LABEL)), None
    )
    retry = "fix the cause above, then run deploy apply again"
    if failed_index >= len(labels):
        release = "its active release" if plan.reapply else "the new release"
        return (f"running on {release}; every step, its startup check included, passed", ())
    if gate is None or restart is None:
        return ("unknown at this step; inspect the server before retrying", (retry,))
    guidance = startup_failure_guidance(
        plan, manifest=manifest, previous_candidate=previous_candidate
    )
    if failed_index <= gate:
        if previous_candidate is None:
            return ("unchanged; no candidate was active and nothing was started", (retry,))
        return (f"unchanged; it still runs candidate {previous_candidate[:12]}", (retry,))
    if failed_index < restart:
        # The bot has not been restarted, so there is no new journal to read;
        # its reference timer, started just before, may already run the new
        # release.
        units = "its units and reference timer may be partly replaced"
        if plan.reapply:
            return (
                f"still running its active candidate; the registry is unchanged, but {units}",
                (retry, guidance[-1]),
            )
        active = (plan.candidate_digest or "")[:12]
        if previous_candidate is None:
            return (
                f"not started yet; the registry already names {active} active and {units}",
                (retry,),
            )
        return (
            f"still running its previous release until restarted, but the registry "
            f"already names {active} active and {units}",
            (retry, guidance[-1]),
        )
    return "may not be running: it was being restarted on the new release", guidance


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
    command.append(f"--uid={server.service_user}")
    command.append(f"--property=Environment={OHLRYN_ROOT_ENV}={server.root.as_posix()}")
    command.extend(f"--property=EnvironmentFile={path.as_posix()}" for path in bot.env_files)
    command.extend(
        (
            "env",
            f"PYTHONPATH={release}",
            f"{OHLRYN_ROOT_ENV}={server.root.as_posix()}",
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


def _unit_environment(name: str, value: str) -> str:
    """Render one systemd Environment directive without permitting new directives."""

    if any(character in value for character in ("\0", "\n", "\r")):
        raise LiveConfigError(f"systemd environment {name} contains a control character")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'Environment="{name}={escaped}"\n'


def _workspace_directory(bot: BotDeployment) -> Path | None:
    """The strategy source this bot drives, read the way the run reads it."""

    from ohlryn.application.live.bot_config import load_bot_document
    from ohlryn.application.live.config import _workspace

    document = load_bot_document(bot.config)
    workspace = _workspace(None, document.get("workspace"), bot.config.parent.resolve())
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
    "STARTUP_SETTLE_SECONDS",
    "STARTUP_SIGNAL_TIMEOUT_SECONDS",
    "STARTUP_WARNING_KINDS",
    "STARTUP_WARNING_LIMIT",
    "VERIFY_STARTED_LABEL",
    "ARM_NEW_RUNTIME_LABEL",
    "StartupWarning",
    "Step",
    "build_bundle",
    "build_deploy_plan",
    "build_rollback_plan",
    "reference_unit_names",
    "render_candidate_unit",
    "render_reference_timer",
    "render_reference_unit",
    "render_unit",
    "startup_failure_guidance",
    "startup_warnings",
    "way_back",
]

"""Which bots run where, and who may look at them.

A bot is stated by documents that say what it trades and which account it
reaches. Neither says *where the process runs* or *who may watch it*, and for
good reason: those change when the machine changes, not when the account does.
Held in the same file they would multiply -- running one account on a second host
would mean a second copy of that account's document, and a copy is something
that can differ from the one a backtest verified.

So they are stated here, once per deployment, beside the pair they point at:

    strategy document   what is traded          (the backtest reads this)
    live document       which account           (venue, runtime)
    this manifest       where, and who looks    (server, serving, logging)

**Nothing here reaches the bot spec.** A manifest cannot state a strategy, an
account, a venue or a runtime. It names the documents that do, so the values a
run trades on come from the files that were verified and from nowhere else.

**Structural checks happen when this file is read; cross-document checks do
not.** Whether two bots collide on a port is answerable from this file alone.
Whether two bots share a runtime directory or an account is not -- it needs
their documents, which on any one host may not all exist. `check_deployments`
does those, and `live doctor` is where they are asked.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from ohlryn.application.live.bot_config import (
    SCHEMA_VERSION,
    _closed,
    _env_name,
    _object,
    _resolve,
    _text,
)
from ohlryn.application.live.documents import require_exact_schema_version
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.application.root import SERVER_DEFAULT_ROOT
from ohlryn.config import parse_jsonc

_TOP_LEVEL_FIELDS = frozenset({"schema_version", "servers", "bots"})
_SERVER_FIELDS = frozenset({"host", "release_root", "service_user", "ohlryn", "root"})
_BOT_FIELDS = frozenset(
    {
        "config",
        "live",
        "server",
        "serving",
        "logging",
        "enabled",
        "env_files",
        "unit_name",
        "sources",
        "candidate_root",
        "candidate_digest",
        "capsule_build",
    }
)
_SERVING_FIELDS = frozenset(
    {"id", "host", "port", "allow_origins", "auth", "operator_writes", "reference_directory"}
)
_AUTH_FIELDS = frozenset({"token_env", "username_env", "password_env"})
_LOGGING_FIELDS = frozenset({"level"})
_CAPSULE_BUILD_FIELDS = frozenset({"project", "source_roots", "strategy_wheel", "engine"})
_ENGINE_BUILD_FIELDS = frozenset({"repository", "wheel", "git_ref"})
_DIGEST_PATTERN = re.compile(r"[0-9a-f]{64}")

#: Loopback. A console reachable from the network is a decision worth stating,
#: not one to inherit from an omitted field.
DEFAULT_SERVING_HOST = "127.0.0.1"

#: What the unit runs. A path because a deployment installs the engine into a
#: virtualenv of its own; the bare name is right when it is on the service
#: user's PATH, which is the simpler arrangement and so the default.
DEFAULT_OHLRYN_EXECUTABLE = "ohlryn"

#: Where Ohlryn keeps everything it owns on a candidate-mode server, unless a
#: manifest says otherwise. ``/var/lib/<name>`` is the FHS location for state
#: a program owns and manages itself -- the same reasoning Docker keeps its
#: own images, layers and container state under ``/var/lib/docker`` rather
#: than asking every host to decide; ``/srv`` is for data a host *serves
#: out*, a different thing, and not what this tree is.
#:
#: The one path an operator states. ``managed_root`` (materialized releases,
#: dependency layers, the release registry), ``reference_root`` (reference
#: artifacts), and the shared market-data store are siblings derived from it:
#: ``<root>/runtime``, ``<root>/reference``, and ``<root>/data``.
DEFAULT_ROOT = PurePosixPath(SERVER_DEFAULT_ROOT)

#: Levels this accepts. Spelled out rather than handed to ``logging`` by name,
#: which would accept any string and leave a typo silently meaning WARNING.
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


@dataclass(frozen=True, slots=True)
class ServingSettings:
    """What a bot exposes, and which environment holds the credentials for it."""

    id: str
    host: str
    port: int
    allow_origins: tuple[str, ...]
    token_env: str | None
    username_env: str | None
    password_env: str | None
    operator_writes: bool
    reference_directory: Path | None


@dataclass(frozen=True, slots=True)
class ServerSettings:
    """A machine a bot can be placed on. Reached over ssh, never by the bot itself."""

    name: str
    host: str
    release_root: Path | None
    service_user: str | None
    executable: str
    #: Where a candidate-mode bot's capsule is materialized on this host (Q1's
    #: managed root: releases/, wheels/, dependencies/, registry/,
    #: candidates/). Derived from the manifest's ``root`` as ``<root>/runtime``
    #: -- see ``DEFAULT_ROOT``.
    managed_root: PurePosixPath
    #: Where this host's reference-refresh loop publishes bots' reference
    #: artifacts. Derived from the manifest's ``root`` as ``<root>/reference``,
    #: a sibling of ``managed_root`` rather than nested under it -- reference
    #: data is not part of what a release manages, and the release GC never
    #: has reason to walk into it.
    reference_root: PurePosixPath

    @property
    def root(self) -> PurePosixPath:
        """The single server root every derived directory belongs to."""

        return self.managed_root.parent

    @property
    def data_root(self) -> PurePosixPath:
        """The candle and funding store shared by every bot on this server."""

        return self.root / "data"


@dataclass(frozen=True, slots=True)
class EngineBuildSettings:
    """Which Ohlryn build becomes a bot's capsule.

    Either a repository to build a fresh wheel from, or an already-built
    wheel to reuse -- always paired with the exact Git commit it names, the
    same pairing ``EngineWheel``/``build_engine_wheel`` already require.
    """

    repository: Path | None
    wheel: Path | None
    git_ref: str


@dataclass(frozen=True, slots=True)
class CapsuleBuildSettings:
    """How ``ohlryn build-candidate`` builds this bot's capsule.

    Read only by that command, never by ``ohlryn deploy`` -- a bot may be
    deploy-only, its candidate already built and published elsewhere, in
    which case this is absent. ``source_roots``/``strategy_wheel`` mirror
    ``build_capsule``'s own mutually-exclusive source declaration, both
    resolved against ``project`` -- the strategy project's own root, holding
    its ``pyproject.toml``/``uv.lock`` -- which is not necessarily where this
    manifest's ``config``/``live`` documents happen to live.
    """

    project: Path
    source_roots: tuple[str, ...]
    strategy_wheel: Path | None
    engine: EngineBuildSettings


@dataclass(frozen=True, slots=True)
class BotDeployment:
    """One bot: the documents it is, the machine it is on, and who watches it."""

    name: str
    config: Path
    live: Path | None
    server: str | None
    serving: ServingSettings | None
    log_level: str | None
    enabled: bool
    #: Files the service manager loads before the process starts, holding the
    #: values the documents name. Paths on the target host, never contents:
    #: systemd reads them, so the process itself never sees the file and there is
    #: no ordering problem in naming it here.
    env_files: tuple[Path, ...]
    unit_name: str
    sources: tuple[Path, ...]
    #: A local content-addressed store (``local_store.py``'s layout) and the
    #: one explicit decision this manifest states: which sealed candidate, by
    #: its own digest, to deploy right now. Not a path to a capsule/candidate
    #: pair -- every other path (which capsule, where its payload lives) is
    #: derived from the candidate document itself, never typed by hand. Both
    #: or neither, since one without the other names nothing.
    candidate_root: Path | None
    candidate_digest: str | None
    #: How to build a new candidate for this bot, when this manifest is also
    #: used with ``ohlryn build-candidate``. Independent of candidate_root/
    #: candidate_digest: a bot can be build-capable without one being active
    #: yet, or deploy-only with no build declaration at all.
    capsule_build: CapsuleBuildSettings | None

    @property
    def is_local(self) -> bool:
        """Whether this bot runs wherever the command was typed.

        A bot with no server is not an incomplete bot. It is the one a person
        runs on their own machine to see the same screen before shipping it.
        """

        return self.server is None


@dataclass(frozen=True, slots=True)
class DeployManifest:
    """Every bot one operator deploys, and the machines available to them."""

    path: Path
    servers: dict[str, ServerSettings]
    bots: dict[str, BotDeployment]

    def bot(self, name: str) -> BotDeployment:
        """The named deployment, or a refusal that says which names exist.

        Listing them costs nothing and is what a caller who mistyped needs; a
        bare "not found" makes them open the file to learn what they meant.
        """

        try:
            return self.bots[name]
        except KeyError:
            known = ", ".join(sorted(self.bots)) or "none"
            raise LiveConfigError(
                f"deploy manifest {self.path} has no bot {name!r}; it states: {known}"
            ) from None

    def server(self, name: str) -> ServerSettings:
        """The named machine, or a refusal that says which names exist.

        Host-level commands (installing a reference-refresh timer, say) name
        a server directly rather than through a bot, so they need the same
        "not found" niceness ``bot`` already gives.
        """

        try:
            return self.servers[name]
        except KeyError:
            known = ", ".join(sorted(self.servers)) or "none"
            raise LiveConfigError(
                f"deploy manifest {self.path} has no server {name!r}; it states: {known}"
            ) from None


def load_deploy_manifest(path: Path) -> DeployManifest:
    """Read one deploy manifest, resolving its document paths against itself."""

    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise LiveConfigError(f"cannot read deploy manifest {path}: {exc}") from exc
    document = _object(parse_jsonc(text), "deploy manifest")
    _closed(document, _TOP_LEVEL_FIELDS, "deploy manifest")
    require_exact_schema_version(
        document.get("schema_version"),
        expected=SCHEMA_VERSION,
        label="deploy manifest",
        error=LiveConfigError,
    )
    root = path.parent.resolve()
    servers = {
        name: _read_server(name, value)
        for name, value in _object(document.get("servers", {}), "deploy manifest servers").items()
    }
    declared = _object(document.get("bots"), "deploy manifest bots")
    if not declared:
        raise LiveConfigError("deploy manifest requires at least one bot")
    bots = {name: _read_bot(name, value, root, servers) for name, value in declared.items()}
    manifest = DeployManifest(path=path.resolve(), servers=servers, bots=bots)
    _refuse_serving_collisions(manifest)
    return manifest


def check_deployments(manifest: DeployManifest) -> list[str]:
    """Every collision that needs the bots' own documents, as findings.

    Three, and the third is the expensive one:

    * **Two bots on one runtime directory.** ``flock`` already refuses the
      second process, so this turns a startup failure into an answer before
      anything is shipped.
    * **Two bots on one environment file for credentials.** Two accounts whose
      keys are read from the same variables are one account.
    * **Two bots on one account.** This is the one nothing else can see. The
      lock guards a *directory*, so two bots with different directories and the
      same credentials both start, both believe they own the order book, and
      both resubmit what the other placed. It is visible only here, because only
      here are two bots named together.

    Returned as findings rather than raised: a manifest may reference a document
    that is not on this host, and a report that stopped at the first missing file
    would answer nothing about the rest. Reading them all and saying what was
    unreadable is the more useful answer.
    """

    from ohlryn.application.live.bot_config import (
        _load_legacy_deploy_live_document,
        load_bot_document,
        read_venue,
    )

    findings: list[str] = []
    directories: dict[Path, str] = {}
    accounts: dict[tuple[str, ...], str] = {}
    for name in sorted(manifest.bots):
        bot = manifest.bots[name]
        if not bot.enabled:
            continue
        try:
            document = load_bot_document(bot.config)
            if bot.live is not None:
                document = _load_legacy_deploy_live_document(bot.live)
            runtime = _object(document.get("runtime"), f"bots.{name} runtime")
            directory = _resolve(
                (bot.live or bot.config).parent.resolve(),
                _text(runtime.get("directory"), f"bots.{name} runtime.directory"),
            )
            credentials = tuple(sorted(read_venue(document).credential_envs.values()))
        except LiveConfigError as exc:
            findings.append(f"bots.{name}: {exc}")
            continue
        first = directories.setdefault(directory, name)
        if first != name:
            findings.append(
                f"bots.{name} and bots.{first} share the runtime directory {directory}; "
                "the second process to start will be refused"
            )
        owner = accounts.setdefault(credentials, name)
        if owner != name:
            findings.append(
                f"bots.{name} and bots.{owner} read the same credentials "
                f"({', '.join(credentials)}); two processes on one account each believe "
                "they own the order book"
            )
    return findings


def _read_server(name: str, value: object) -> ServerSettings:
    server = _object(value, f"deploy manifest servers.{name}")
    _closed(server, _SERVER_FIELDS, f"deploy manifest servers.{name}")
    release_root = server.get("release_root")
    root = server.get("root")
    resolved_root = (
        DEFAULT_ROOT
        if root is None
        else PurePosixPath(_text(root, f"deploy manifest servers.{name}.root"))
    )
    if not resolved_root.is_absolute():
        raise LiveConfigError(
            f"deploy manifest servers.{name}.root must be an absolute path: {resolved_root}"
        )
    if resolved_root.parent == resolved_root:
        raise LiveConfigError(
            f"deploy manifest servers.{name}.root is the filesystem root; "
            "state a directory below it"
        )
    if any(ord(character) < 32 or ord(character) == 127 for character in str(resolved_root)):
        raise LiveConfigError(
            f"deploy manifest servers.{name}.root must not contain control characters"
        )
    return ServerSettings(
        name=name,
        host=_text(server.get("host"), f"deploy manifest servers.{name}.host"),
        release_root=(
            None
            if release_root is None
            else Path(_text(release_root, f"deploy manifest servers.{name}.release_root"))
        ),
        service_user=(
            None
            if server.get("service_user") is None
            else _text(server["service_user"], f"deploy manifest servers.{name}.service_user")
        ),
        executable=_text(
            server.get("ohlryn", DEFAULT_OHLRYN_EXECUTABLE),
            f"deploy manifest servers.{name}.ohlryn",
        ),
        managed_root=resolved_root / "runtime",
        reference_root=resolved_root / "reference",
    )


def _read_bot(
    name: str, value: object, root: Path, servers: dict[str, ServerSettings]
) -> BotDeployment:
    label = f"deploy manifest bots.{name}"
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name) is None:
        raise LiveConfigError(f"{label} name must be a systemd-safe bot name")
    bot = _object(value, label)
    _closed(bot, _BOT_FIELDS, label)
    server = bot.get("server")
    if server is not None:
        server = _text(server, f"{label}.server")
        if server not in servers:
            known = ", ".join(sorted(servers)) or "none"
            raise LiveConfigError(f"{label}.server {server!r} is not a declared server: {known}")
    enabled = bot.get("enabled", True)
    if type(enabled) is not bool:
        raise LiveConfigError(f"{label}.enabled must be true or false")
    unit_name = bot.get("unit_name", f"ohlryn-{name}.service")
    allowed_units = {f"ohlryn-{name}.service", f"ohlryn-bot-{name}.service"}
    if unit_name not in allowed_units:
        raise LiveConfigError(
            f"{label}.unit_name must be one of {', '.join(sorted(allowed_units))}"
        )
    candidate_root = bot.get("candidate_root")
    candidate_digest = bot.get("candidate_digest")
    if candidate_digest is not None and candidate_root is None:
        raise LiveConfigError(f"{label} needs candidate_root to look up candidate_digest in")
    return BotDeployment(
        name=name,
        config=_resolve(root, _text(bot.get("config"), f"{label}.config")),
        live=(
            None if bot.get("live") is None else _resolve(root, _text(bot["live"], f"{label}.live"))
        ),
        server=server,
        serving=(None if bot.get("serving") is None else _read_serving(name, bot["serving"], root)),
        log_level=_read_log_level(bot.get("logging"), f"{label}.logging"),
        enabled=enabled,
        env_files=_read_env_files(bot.get("env_files", ()), f"{label}.env_files"),
        unit_name=unit_name,
        sources=_read_sources(bot.get("sources", ()), root, f"{label}.sources"),
        candidate_root=(
            None
            if candidate_root is None
            else _resolve(root, _text(candidate_root, f"{label}.candidate_root"))
        ),
        candidate_digest=(
            None
            if candidate_digest is None
            else _digest(candidate_digest, f"{label}.candidate_digest")
        ),
        capsule_build=(
            None
            if bot.get("capsule_build") is None
            else _read_capsule_build(name, bot["capsule_build"], root)
        ),
    )


def _digest(value: object, label: str) -> str:
    text = _text(value, label)
    if _DIGEST_PATTERN.fullmatch(text) is None:
        raise LiveConfigError(f"{label} must be a sha256 digest (64 lowercase hex characters)")
    return text


def _read_capsule_build(bot_name: str, value: object, root: Path) -> CapsuleBuildSettings:
    label = f"deploy manifest bots.{bot_name}.capsule_build"
    build = _object(value, label)
    _closed(build, _CAPSULE_BUILD_FIELDS, label)
    source_roots = build.get("source_roots")
    strategy_wheel = build.get("strategy_wheel")
    if (source_roots is None) == (strategy_wheel is None):
        raise LiveConfigError(f"{label} needs exactly one of source_roots or strategy_wheel")
    return CapsuleBuildSettings(
        project=_resolve(root, _text(build.get("project"), f"{label}.project")),
        source_roots=(
            ()
            if source_roots is None
            else tuple(
                _text(entry, f"{label}.source_roots[{index}]")
                for index, entry in enumerate(_as_list(source_roots, f"{label}.source_roots"))
            )
        ),
        strategy_wheel=(
            None
            if strategy_wheel is None
            else _resolve(root, _text(strategy_wheel, f"{label}.strategy_wheel"))
        ),
        engine=_read_engine_build(bot_name, build.get("engine"), root),
    )


def _read_engine_build(bot_name: str, value: object, root: Path) -> EngineBuildSettings:
    label = f"deploy manifest bots.{bot_name}.capsule_build.engine"
    engine = _object(value, label)
    _closed(engine, _ENGINE_BUILD_FIELDS, label)
    repository = engine.get("repository")
    wheel = engine.get("wheel")
    if (repository is None) == (wheel is None):
        raise LiveConfigError(f"{label} needs exactly one of repository or wheel")
    return EngineBuildSettings(
        repository=(
            None if repository is None else _resolve(root, _text(repository, f"{label}.repository"))
        ),
        wheel=(None if wheel is None else _resolve(root, _text(wheel, f"{label}.wheel"))),
        git_ref=_text(engine.get("git_ref"), f"{label}.git_ref"),
    )


def _as_list(value: object, label: str) -> list[object]:
    if not isinstance(value, (list, tuple)) or not value:
        raise LiveConfigError(f"{label} must be a non-empty array")
    return list(value)


def _read_sources(value: object, root: Path, label: str) -> tuple[Path, ...]:
    if not isinstance(value, (list, tuple)):
        raise LiveConfigError(f"{label} must be an array of files or directories")
    return tuple(
        _resolve(root, _text(entry, f"{label}[{index}]")) for index, entry in enumerate(value)
    )


def _read_env_files(value: object, label: str) -> tuple[Path, ...]:
    """Absolute paths on the target host, stated once each.

    Absolute because the service manager resolves them, not this file, and a
    relative path would be read against whatever directory systemd happened to
    be in. Listed rather than single because the arrangement that keeps an
    account's keys away from the console's is two files.
    """

    if not isinstance(value, (list, tuple)):
        raise LiveConfigError(f"{label} must be an array of paths")
    files = []
    for index, entry in enumerate(value):
        path = Path(_text(entry, f"{label}[{index}]"))
        if not path.is_absolute():
            raise LiveConfigError(f"{label}[{index}] must be an absolute path on the target host")
        if path in files:
            raise LiveConfigError(f"{label}[{index}] names {path} twice")
        files.append(path)
    return tuple(files)


def _read_serving(bot_name: str, value: object, root: Path) -> ServingSettings:
    label = f"deploy manifest bots.{bot_name}.serving"
    serving = _object(value, label)
    _closed(serving, _SERVING_FIELDS, label)
    port = serving.get("port")
    if type(port) is not int or not 1 <= port <= 65535:
        raise LiveConfigError(f"{label}.port must be a TCP port between 1 and 65535")
    auth = _object(serving.get("auth"), f"{label}.auth")
    _closed(auth, _AUTH_FIELDS, f"{label}.auth")
    token_env = _optional_env(auth, "token_env", f"{label}.auth")
    username_env = _optional_env(auth, "username_env", f"{label}.auth")
    password_env = _optional_env(auth, "password_env", f"{label}.auth")
    # Both or neither: a username without a password is not half an operator,
    # it is a surface nobody can sign in to that still refuses reads.
    if bool(username_env) != bool(password_env):
        raise LiveConfigError(f"{label}.auth needs username_env and password_env together")
    # A served API with no credentials at all is not a lighter deployment, it is
    # an open one. Required rather than defaulted, because a default here would
    # be a protection that is absent exactly where nobody looked.
    if token_env is None and username_env is None:
        raise LiveConfigError(f"{label}.auth requires token_env or username_env and password_env")
    operator_writes = serving.get("operator_writes", False)
    if type(operator_writes) is not bool:
        raise LiveConfigError(f"{label}.operator_writes must be true or false")
    reference_directory = serving.get("reference_directory")
    return ServingSettings(
        # Defaults to the bot's own name. Naming it twice is one more thing two
        # files can disagree about, for a value the manifest already holds.
        id=_text(serving.get("id", bot_name), f"{label}.id"),
        host=_text(serving.get("host", DEFAULT_SERVING_HOST), f"{label}.host"),
        port=port,
        allow_origins=_read_origins(serving.get("allow_origins", ()), f"{label}.allow_origins"),
        token_env=token_env,
        username_env=username_env,
        password_env=password_env,
        operator_writes=operator_writes,
        reference_directory=(
            None
            if reference_directory is None
            else _resolve(root, _text(reference_directory, f"{label}.reference_directory"))
        ),
    )


def _read_origins(value: object, label: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise LiveConfigError(f"{label} must be an array of origins")
    origins = []
    for index, entry in enumerate(value):
        origin = _text(entry, f"{label}[{index}]")
        if not origin.startswith(("http://", "https://")) or origin.endswith("/"):
            raise LiveConfigError(
                f"{label}[{index}] must be an http(s) origin with no trailing slash"
            )
        origins.append(origin)
    return tuple(origins)


def _read_log_level(value: object, label: str) -> str | None:
    if value is None:
        return None
    logging_block = _object(value, label)
    _closed(logging_block, _LOGGING_FIELDS, label)
    if "level" not in logging_block:
        return None
    level = _text(logging_block["level"], f"{label}.level")
    if level not in LOG_LEVELS:
        raise LiveConfigError(f"{label}.level must be one of {list(LOG_LEVELS)}")
    return level


def _optional_env(auth: dict[str, Any], field: str, label: str) -> str | None:
    value = auth.get(field)
    return None if value is None else _env_name(value, f"{label}.{field}")


def _refuse_serving_collisions(manifest: DeployManifest) -> None:
    """Two bots on one machine cannot answer on the same port.

    Answerable from this file alone, so it is answered while reading it. The
    collision that needs the bots' own documents -- two of them trading one
    account -- is in `check_deployments`.
    """

    seen: dict[tuple[str | None, int], str] = {}
    for name in sorted(manifest.bots):
        bot = manifest.bots[name]
        if bot.serving is None or not bot.enabled:
            continue
        key = (bot.server, bot.serving.port)
        first = seen.get(key)
        if first is not None:
            where = "this machine" if bot.server is None else f"server {bot.server}"
            raise LiveConfigError(
                f"deploy manifest bots.{name} serves port {bot.serving.port} on {where}, "
                f"which bots.{first} already serves"
            )
        seen[key] = name


__all__ = [
    "DEFAULT_OHLRYN_EXECUTABLE",
    "DEFAULT_ROOT",
    "DEFAULT_SERVING_HOST",
    "LOG_LEVELS",
    "BotDeployment",
    "CapsuleBuildSettings",
    "DeployManifest",
    "EngineBuildSettings",
    "ServerSettings",
    "ServingSettings",
    "check_deployments",
    "load_deploy_manifest",
]

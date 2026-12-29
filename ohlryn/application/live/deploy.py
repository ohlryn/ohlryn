"""Read the TOML placement manifest for standalone Ohlryn bots.

The manifest names a strategy project, an operator-owned environment file,
monitor policy, and where each bot runs. Trading behavior stays in the
strategy documents and is assembled into one generated bot document only when
Ohlryn builds or starts that bot. Structural checks happen while parsing;
cross-bot credential ownership checks happen in :func:`check_deployments`.
"""

from __future__ import annotations

import hashlib
import re
import stat
import subprocess
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ohlryn.application.live.bot_config import (
    _closed,
    _object,
    _resolve,
    _text,
)
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.application.root import SERVER_DEFAULT_ROOT, OhlrynRootError, resolve_ohlryn_root
from ohlryn.application.root import runtime_id as runtime_id_for

_TOP_LEVEL_FIELDS = frozenset(
    {"schema_version", "repository", "candidate", "monitor", "servers", "bots"}
)
_CANDIDATE_FIELDS = frozenset({"backtest"})
_MONITOR_FIELDS = frozenset({"host", "allow_origin"})
_SERVER_FIELDS = frozenset({"host", "release_root", "ohlryn", "root", "keep_rollbacks"})
_BOT_FIELDS = frozenset(
    {
        "server",
        "strategies",
        "environment_file",
        "monitor_port",
        "notifications",
        "enabled",
    }
)
#: The exchange a bot trades on, declared in its environment file.
EXCHANGE_ENV = "EXCHANGE"
#: Which account on it, declared beside the exchange: unset for the account the
#: file's keys open, or ``paper`` for a paper account the bot keeps itself,
#: filled against the venue's public market and needing no keys.
ACCOUNT_ENV = "ACCOUNT"
PAPER_ACCOUNT = "paper"


@dataclass(frozen=True, slots=True)
class DeployVenue:
    """What a bot on one exchange is assembled with, beyond its strategies.

    The environment names are the deploy's own convention -- a bot document only
    ever names variables -- so each exchange has one fixed set rather than one
    per bot. What the venue itself permits (a margin mode, a leverage ceiling)
    is not here: the connector declares that, and assembly reads it there.
    """

    #: The venue's ``market``, which the bot document states for the record.
    market: str
    #: Where the candidate's verification and the reference read history from.
    #: A crypto venue publishes its own; US stocks live in the ``us`` store
    #: whichever broker trades them.
    data_exchange: str
    #: Bot document credential field -> environment variable. Every one is required.
    credentials: tuple[tuple[str, str], ...]
    #: The variable that identifies the account, which two enabled bots may not
    #: share, and what the refusal calls it.
    account_env: str
    account_label: str
    #: Carried into the document only when the file states a value.
    optional_credentials: tuple[tuple[str, str], ...] = ()
    #: What a paper bot's document names: the keys reading the venue's market
    #: takes, where its quotes are signed. None names the account.
    market_data_credentials: tuple[tuple[str, str], ...] = ()
    #: Whether this bot's reference refresh signs with its keys. A crypto
    #: venue's history is public and its refresh never sees them; a broker's is
    #: not (``ohlryn.application.reference.broker``), so its refresh unit
    #: loads the bot's environment file as the bot's own unit does.
    reference_signs: bool = False

    @property
    def credential_envs(self) -> tuple[str, ...]:
        return tuple(env for _field, env in self.credentials)

    @property
    def market_data_envs(self) -> tuple[str, ...]:
        return tuple(env for _field, env in self.market_data_credentials)


#: Every exchange a deploy manifest can place a bot on.
DEPLOY_VENUES: Mapping[str, DeployVenue] = {
    "binance": DeployVenue(
        market="futures",
        data_exchange="binance",
        credentials=(
            ("api_key_env", "BINANCE_API_KEY"),
            ("secret_key_env", "BINANCE_SECRET_KEY"),
        ),
        account_env="BINANCE_API_KEY",
        account_label="API key",
    ),
    "bybit": DeployVenue(
        market="futures",
        data_exchange="bybit",
        credentials=(
            ("api_key_env", "BYBIT_API_KEY"),
            ("secret_key_env", "BYBIT_SECRET_KEY"),
        ),
        account_env="BYBIT_API_KEY",
        account_label="API key",
    ),
    "kis": DeployVenue(
        market="stock",
        data_exchange="us",
        credentials=(
            ("app_key_env", "KIS_APP_KEY"),
            ("app_secret_env", "KIS_APP_SECRET"),
            ("account_no_env", "KIS_ACCOUNT_NO"),
        ),
        # The account number, not the app key: it is what names the account,
        # and the venue's order and balance calls are keyed by it.
        account_env="KIS_ACCOUNT_NO",
        account_label="account number",
        # The execution-notice stream's login. An accelerator: without it the
        # bot learns fills by polling, so a file that leaves it out still deploys.
        optional_credentials=(("hts_id_env", "KIS_HTS_ID"),),
        # Every quote is signed with a token minted from the app key, so a
        # paper bot holds the app's two keys -- and no account number.
        market_data_credentials=(
            ("app_key_env", "KIS_APP_KEY"),
            ("app_secret_env", "KIS_APP_SECRET"),
        ),
        reference_signs=True,
    ),
}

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


@dataclass(frozen=True, slots=True)
class MonitorSettings:
    """The common monitor endpoint policy for every bot in a manifest."""

    host: str
    allow_origins: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ServerSettings:
    """A machine a bot can be placed on. Reached over ssh, never by the bot itself."""

    name: str
    host: str
    release_root: Path | None
    #: The account ssh logs in as, which is also the account every bot, the
    #: reference timer and the server root belong to. Not a manifest field:
    #: deploying already needs that account's sudo, so a separate runtime
    #: account would separate nothing, and two names could only disagree.
    service_user: str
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
    keep_rollbacks: int | None = None

    @property
    def root(self) -> PurePosixPath:
        """The single server root every derived directory belongs to."""

        return self.managed_root.parent

    @property
    def data_root(self) -> PurePosixPath:
        """The candle and funding store shared by every bot on this server."""

        return self.root / "data"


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
    #: A local content-addressed store (``local_store.py``'s layout). Candidate
    #: identity is supplied by the candidate just built or by the deploy CLI,
    #: never persisted in the placement manifest.
    candidate_root: Path | None
    #: Canonical strategy documents assembled into this bot at deploy time.
    strategies: tuple[Path, ...] = ()
    #: Operator-owned secret environment file, resolved against the manifest.
    environment_file: Path | None = None
    monitor_port: int | None = None
    notifications: str = "telegram"
    repository: Path | None = None

    @property
    def is_local(self) -> bool:
        """Whether this bot runs wherever the command was typed.

        A bot with no server is not an incomplete bot. It is the one a person
        runs on their own machine to see the same screen before shipping it.
        """

        return self.server in {None, "local"}

    @property
    def runtime_id(self) -> str:
        return self.name.replace("_", "-")


@dataclass(frozen=True, slots=True)
class DeployManifest:
    """Every bot one operator deploys, and the machines available to them."""

    path: Path
    repository: Path
    monitor: MonitorSettings
    servers: dict[str, ServerSettings]
    bots: dict[str, BotDeployment]
    candidate_backtest: bool = True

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
        with path.open("rb") as stream:
            parsed = tomllib.load(stream)
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise LiveConfigError(f"cannot read deploy manifest {path}: {exc}") from exc
    document = _object(parsed, "deploy manifest")
    _closed(document, _TOP_LEVEL_FIELDS, "deploy manifest")
    root = path.parent.resolve()
    repository = _resolve(root, _text(document.get("repository"), "deploy manifest repository"))
    monitor = _read_monitor(document.get("monitor"))
    servers = {
        name: _read_server(name, value)
        for name, value in _object(document.get("servers", {}), "deploy manifest servers").items()
    }
    if "local" in servers:
        raise LiveConfigError("deploy manifest servers.local is reserved for local bots")
    declared = _object(document.get("bots"), "deploy manifest bots")
    if not declared:
        raise LiveConfigError("deploy manifest requires at least one bot")
    bots = {
        name: _read_bot(name, value, root, repository, monitor, servers)
        for name, value in declared.items()
    }
    manifest = DeployManifest(
        path=path.resolve(),
        repository=repository,
        monitor=monitor,
        servers=servers,
        bots=bots,
        candidate_backtest=_read_candidate_backtest(document.get("candidate", {})),
    )
    _refuse_serving_collisions(manifest)
    return manifest


def _read_candidate_backtest(value: object) -> bool:
    candidate = _object(value, "deploy manifest candidate")
    _closed(candidate, _CANDIDATE_FIELDS, "deploy manifest candidate")
    backtest = candidate.get("backtest", True)
    if type(backtest) is not bool:
        raise LiveConfigError("deploy manifest candidate.backtest must be true or false")
    return backtest


def check_deployments(manifest: DeployManifest) -> list[str]:
    """Validate required environment values and reject shared API keys.

    Structural runtime-id and port collisions are rejected while parsing.
    Account ownership needs the operator's environment files, so it is
    reported here as findings without ever retaining or printing secret
    values. A paper bot owns no account: it needs only the keys reading its
    venue's market takes, if any, and none of the keys its file holds claims an
    account. That is what lets one file serve a bot first as paper and then,
    without its ``ACCOUNT`` line, funded -- except where the market's keys are
    an app's (KIS), whose paper file must not hold the account number beside
    them. An app's keys are one request budget, so two enabled bots may not
    share one either.
    """

    findings: list[str] = []
    accounts: dict[tuple[str, str], str] = {}
    #: The app whose keys read a venue's signed market, by bot. Not an account
    #: -- a paper bot holds one too -- but one request budget at the venue,
    #: which two running bots would each spend as if it were theirs.
    apps: dict[tuple[str, str], str] = {}
    for name in sorted(manifest.bots):
        bot = manifest.bots[name]
        if not bot.enabled:
            continue
        try:
            environment = read_deploy_environment(bot.environment_file)
            exchange = deploy_exchange(environment, bot.environment_file)
            venue = DEPLOY_VENUES[exchange]
            paper = deploy_account(environment, bot.environment_file, exchange) == PAPER_ACCOUNT
            required_names = [
                *(venue.market_data_envs if paper else venue.credential_envs),
                "WEB_USERNAME",
                "WEB_PASSWORD",
            ]
            if bot.notifications != "none":
                required_names.extend(["TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID", "SERVER_NAME"])
            missing = [name for name in required_names if not environment.get(name)]
            if missing:
                raise LiveConfigError(
                    f"environment file requires {', '.join(missing)} for {exchange}"
                )
            # The keyed data sources the strategies name: their reference
            # refresh reads them with the bot's own environment.
            vendor_keys = [
                name for name in declared_source_keys(bot.strategies) if not environment.get(name)
            ]
            if vendor_keys:
                raise LiveConfigError(
                    f"environment file requires {', '.join(vendor_keys)} for the data sources "
                    "its strategies name"
                )
            if venue.market_data_envs:
                app = environment[venue.market_data_envs[0]]
                sharer = apps.setdefault(
                    (exchange, hashlib.sha256(app.encode("utf-8")).hexdigest()), name
                )
                if sharer != name:
                    findings.append(
                        f"bots.{name} and bots.{sharer} use the same {exchange} app key; "
                        "their runs would split its request budget, so give each bot an "
                        "app of its own"
                    )
            if paper:
                if venue.market_data_envs and environment.get(venue.account_env):
                    # Beside the app's keys it is all an order takes, in an
                    # environment the paper process is started with.
                    raise LiveConfigError(
                        f"environment file holds {venue.account_env}, which a paper bot on "
                        f"{exchange} must not: with the app's keys it opens the account"
                    )
                continue
            account = environment.get(venue.account_env)
            assert account
            identity = (exchange, hashlib.sha256(account.encode("utf-8")).hexdigest())
        except (LiveConfigError, OSError, UnicodeError) as exc:
            findings.append(f"bots.{name}: {exc}")
            continue
        owner = accounts.setdefault(identity, name)
        if owner != name:
            findings.append(
                f"bots.{name} and bots.{owner} use the same {exchange} {venue.account_label}; "
                "one account may be owned by only one enabled bot"
            )
    return findings


def _read_monitor(value: object) -> MonitorSettings:
    monitor = _object(value, "deploy manifest monitor")
    _closed(monitor, _MONITOR_FIELDS, "deploy manifest monitor")
    raw_origins = _text(monitor.get("allow_origin"), "deploy manifest monitor.allow_origin")
    origins = tuple(part.strip() for part in raw_origins.split(",") if part.strip())
    if not origins:
        raise LiveConfigError("deploy manifest monitor.allow_origin must name an origin")
    return MonitorSettings(
        host=_text(monitor.get("host"), "deploy manifest monitor.host"),
        allow_origins=_read_origins(origins, "deploy manifest monitor.allow_origin"),
    )


def ssh_login_user(host: str, label: str) -> str:
    """The account ``ssh <host>`` logs in as, as ssh itself resolves it.

    ``ssh -G`` prints the effective client configuration without connecting,
    so ``user@host``, a ``User`` line in ``~/.ssh/config`` and the local
    default all resolve exactly as the deploy's own ssh commands will.
    """

    try:
        result = subprocess.run(
            ("ssh", "-G", host), check=True, capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise LiveConfigError(f"{label}: could not resolve the ssh login user: {exc}") from exc
    for line in result.stdout.splitlines():
        key, _, value = line.partition(" ")
        if key == "user" and re.fullmatch(r"[a-z_][a-z0-9_.-]*\$?", value):
            return value
    raise LiveConfigError(f"{label}: ssh -G {host!r} names no usable login user")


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
    keep_rollbacks = server.get("keep_rollbacks")
    if keep_rollbacks is not None and (type(keep_rollbacks) is not int or keep_rollbacks < 1):
        raise LiveConfigError(
            f"deploy manifest servers.{name}.keep_rollbacks must be a whole number of 1 or more"
        )
    host = _text(server.get("host"), f"deploy manifest servers.{name}.host")
    return ServerSettings(
        name=name,
        host=host,
        release_root=(
            None
            if release_root is None
            else Path(_text(release_root, f"deploy manifest servers.{name}.release_root"))
        ),
        service_user=ssh_login_user(host, f"deploy manifest servers.{name}.host"),
        executable=_text(
            server.get("ohlryn", DEFAULT_OHLRYN_EXECUTABLE),
            f"deploy manifest servers.{name}.ohlryn",
        ),
        managed_root=resolved_root / "runtime",
        reference_root=resolved_root / "reference",
        keep_rollbacks=keep_rollbacks,
    )


def _read_bot(
    name: str,
    value: object,
    root: Path,
    repository: Path,
    monitor: MonitorSettings,
    servers: dict[str, ServerSettings],
) -> BotDeployment:
    label = f"deploy manifest bots.{name}"
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name) is None:
        raise LiveConfigError(f"{label} name must be a systemd-safe bot name")
    bot = _object(value, label)
    _closed(bot, _BOT_FIELDS, label)
    server = _text(bot.get("server"), f"{label}.server")
    if server != "local" and server not in servers:
        known = ", ".join(["local", *sorted(servers)])
        raise LiveConfigError(f"{label}.server {server!r} is not a declared server: {known}")
    enabled = bot.get("enabled", True)
    if type(enabled) is not bool:
        raise LiveConfigError(f"{label}.enabled must be true or false")
    strategies = tuple(
        _resolve(repository, _text(entry, f"{label}.strategies[{index}]"))
        for index, entry in enumerate(_as_list(bot.get("strategies"), f"{label}.strategies"))
    )
    monitor_port = bot.get("monitor_port")
    if type(monitor_port) is not int or not 1 <= monitor_port <= 65535:
        raise LiveConfigError(f"{label}.monitor_port must be a TCP port between 1 and 65535")
    notifications = bot.get("notifications", "telegram")
    if notifications not in {"telegram", "none"}:
        raise LiveConfigError(f"{label}.notifications must be 'telegram' or 'none'")
    environment_file = _resolve(
        root, _text(bot.get("environment_file"), f"{label}.environment_file")
    )
    runtime_id = runtime_id_for(name)
    try:
        local_root = resolve_ohlryn_root("local", anchor=repository)
    except OhlrynRootError as exc:
        raise LiveConfigError(str(exc)) from exc
    try:
        environment_digest = hashlib.sha256(environment_file.read_bytes()).hexdigest()
    except OSError as exc:
        raise LiveConfigError(
            f"cannot read {label}.environment_file {environment_file}: {exc}"
        ) from exc
    installed_environment = (
        environment_file
        if server == "local"
        else Path(str(servers[server].root / runtime_id / f"environment-{environment_digest}"))
    )
    return BotDeployment(
        name=name,
        # The document does not exist until assembly. This deterministic name is
        # both the local generated path and the payload name candidate building
        # and rollout share. Tool output stays outside the operator's project.
        config=local_root.bot_state(runtime_id) / f"{runtime_id}.json",
        live=None,
        server=server,
        serving=ServingSettings(
            id=runtime_id,
            host=monitor.host,
            port=monitor_port,
            allow_origins=monitor.allow_origins,
            token_env=None,
            username_env="WEB_USERNAME",
            password_env="WEB_PASSWORD",
            operator_writes=False,
        ),
        log_level=None,
        enabled=enabled,
        env_files=(installed_environment,),
        unit_name=f"ohlryn-{runtime_id}.service",
        sources=strategies,
        candidate_root=local_root.candidates,
        strategies=strategies,
        environment_file=environment_file,
        monitor_port=monitor_port,
        notifications=notifications,
        repository=repository,
    )


def deploy_exchange(environment: Mapping[str, str], path: Path | None) -> str:
    """The exchange a bot's environment file declares in ``EXCHANGE``.

    Only the variable name and the supported names are ever reported: the
    file holds the bot's secrets, so no value read from it is echoed back.
    """

    exchange = environment.get(EXCHANGE_ENV, "").strip().lower()
    if exchange not in DEPLOY_VENUES:
        supported = ", ".join(sorted(DEPLOY_VENUES))
        state = "is missing or empty" if not exchange else "names an unsupported exchange"
        raise LiveConfigError(
            f"environment file {path} {EXCHANGE_ENV} {state}; it must be one of: {supported}"
        )
    return exchange


def deploy_account(environment: Mapping[str, str], path: Path | None, exchange: str) -> str | None:
    """The account a bot's environment file declares in ``ACCOUNT``, if any.

    ``None`` is the account the file's keys open; ``paper`` is a paper account.
    Anything else is refused rather than read as either: a misspelled
    ``paper`` taken for the keys' account would trade money the operator meant
    to keep out of it.
    """

    account = environment.get(ACCOUNT_ENV, "").strip().lower()
    if not account:
        return None
    if account != PAPER_ACCOUNT:
        raise LiveConfigError(
            f"environment file {path} {ACCOUNT_ENV} must be {PAPER_ACCOUNT!r} or unset"
        )
    return account


def reference_signs(bot: BotDeployment) -> bool:
    """Whether this bot's reference refresh needs the keys its environment file holds.

    A broker's, which signs its history with the bot's keys; and any bot whose
    strategies name a keyed data source -- ``data.sources``, ``macro``,
    ``signal_inputs`` -- which the refresh fetches with the vendor key the file
    holds under its fixed name. Without the file that key is not there, and
    the refresh keeps every such series as it was first stored.
    """

    if bot.environment_file is None:
        return False
    if declared_source_keys(bot.strategies):
        return True
    # Read, not validated: whether ``EXCHANGE`` is stated and supported is the
    # plan's check (``deploy_exchange``), and rendering a unit must not become
    # a second place that refuses a file.
    exchange = read_deploy_environment(bot.environment_file).get(EXCHANGE_ENV, "")
    venue = DEPLOY_VENUES.get(exchange.strip().lower())
    return venue is not None and venue.reference_signs


def declared_source_keys(documents: Sequence[Path]) -> list[str]:
    """The key variables of the keyed data sources these strategy documents name.

    A document that cannot be read is left to the checks that read it for what
    it is.
    """

    from ohlryn.acquisition.credentials import SOURCE_KEY_VARIABLES, declared_sources
    from ohlryn.config import parse_jsonc

    named: set[str] = set()
    for path in documents:
        try:
            document = parse_jsonc(Path(path).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            continue
        if isinstance(document, dict):
            named |= declared_sources(document.get("data"), document.get("strategies") or [])
    return [SOURCE_KEY_VARIABLES[source] for source in sorted(named & set(SOURCE_KEY_VARIABLES))]


def read_deploy_environment(path: Path | None) -> dict[str, str]:
    """Read the exact secret environment declaration named by a bot."""

    if path is None:
        raise LiveConfigError("bot names no environment_file")
    if path.is_symlink() or not path.is_file():
        raise LiveConfigError(f"environment file {path} must be a regular file")
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode != 0o600:
        raise LiveConfigError(f"environment file {path} must have mode 0600, not {mode:04o}")
    values: dict[str, str] = {}
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator or not key.strip():
            raise LiveConfigError(f"environment file {path}:{number} must be NAME=value")
        key = key.strip()
        if key in values:
            raise LiveConfigError(f"environment file {path} repeats {key}")
        values[key] = value.strip().strip('"').strip("'")
    return values


def _as_list(value: object, label: str) -> list[object]:
    if not isinstance(value, (list, tuple)) or not value:
        raise LiveConfigError(f"{label} must be a non-empty array")
    return list(value)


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


def _refuse_serving_collisions(manifest: DeployManifest) -> None:
    """Two bots on one machine cannot answer on the same port.

    Answerable from this file alone, so it is answered while reading it. The
    collision that needs the bots' own documents -- two of them trading one
    account -- is in `check_deployments`.
    """

    seen: dict[tuple[str | None, int], str] = {}
    runtimes: dict[tuple[str | None, str], str] = {}
    for name in sorted(manifest.bots):
        bot = manifest.bots[name]
        if not bot.enabled:
            continue
        runtime_key = (bot.server, bot.runtime_id)
        first_runtime = runtimes.get(runtime_key)
        if first_runtime is not None:
            raise LiveConfigError(
                f"deploy manifest bots.{name} and bots.{first_runtime} resolve to the same "
                f"runtime id {bot.runtime_id!r} on server {bot.server!r}"
            )
        runtimes[runtime_key] = name
        if bot.serving is None:
            continue
        key = (bot.server, bot.serving.port)
        first = seen.get(key)
        if first is not None:
            where = "this machine" if bot.is_local else f"server {bot.server}"
            raise LiveConfigError(
                f"deploy manifest bots.{name} serves port {bot.serving.port} on {where}, "
                f"which bots.{first} already serves"
            )
        seen[key] = name


__all__ = [
    "DEFAULT_OHLRYN_EXECUTABLE",
    "DEFAULT_ROOT",
    "DEPLOY_VENUES",
    "BotDeployment",
    "DeployManifest",
    "DeployVenue",
    "MonitorSettings",
    "ServerSettings",
    "ServingSettings",
    "check_deployments",
    "load_deploy_manifest",
    "read_deploy_environment",
]

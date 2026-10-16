"""Assemble one deployable bot document from canonical strategy documents."""

from __future__ import annotations

import copy
import json
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ohlryn.application.live.deploy import (
    DEPLOY_VENUES,
    PAPER_ACCOUNT,
    BotDeployment,
    DeployVenue,
    ServerSettings,
    deploy_account,
    deploy_exchange,
    read_deploy_environment,
)
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.application.root import OhlrynRootError, resolve_ohlryn_root
from ohlryn.config import resolve_backtest_document, validate_backtest_document

_TELEGRAM_ENVS = {
    "type": "telegram",
    "token_env": "TELEGRAM_TOKEN",
    "chat_id_env": "TELEGRAM_CHAT_ID",
    "server_name_env": "SERVER_NAME",
}
_SHARED_FIELDS = (
    ("account", "settlement_currency"),
    ("account", "initial_cash"),
    ("account", "fx_conversion"),
    ("account", "margin", "policy"),
    ("account", "margin", "max_leverage"),
    ("account", "margin", "short_enabled"),
    ("execution_policy",),
    ("mark_policy",),
    ("liquidation_policy",),
    # Where the bot's history begins: one window per bot, because candidate
    # verification and every reference refresh walk the assembled document.
    ("data", "start"),
    # Which source each kind of history is read from: one view per bot, which
    # the candidate is verified on and every reference refresh downloads into.
    ("data", "sources"),
)


def assemble_bot_document(
    bot: BotDeployment,
    *,
    server: ServerSettings | None,
    verified_runs: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build and validate the single document candidate verification executes."""

    if not bot.strategies or bot.repository is None:
        raise LiveConfigError(f"bots.{bot.name} names no strategy documents")
    # The environment file declares the exchange: it decides the credential
    # names, the venue, and the data the candidate is verified on.
    environment = read_deploy_environment(bot.environment_file)
    exchange = deploy_exchange(environment, bot.environment_file)
    venue = DEPLOY_VENUES[exchange]
    # And which account on it: the keys', or a paper account (``ACCOUNT=paper``).
    paper = deploy_account(environment, bot.environment_file, exchange) == PAPER_ACCOUNT
    sources = [_read_strategy(path) for path in bot.strategies]
    first_path, first = sources[0]
    for path, document in sources[1:]:
        _require_shared_profile(first_path, first, path, document)

    strategies: list[dict[str, Any]] = []
    seen: set[str] = set()
    instruments: dict[str, dict[str, Any]] = {}
    workspace_roots: set[Path] = set()
    workspace_layouts: set[str] = set()
    for path, document in sources:
        # A strategy document names the exchange it was researched on; the bot
        # trades on the exchange its environment file declares, and the
        # assembled ``data`` below reads that exchange, so one document serves
        # a bot on each exchange.
        _mapping(document.get("data"), f"{path} data")
        workspace = _mapping(document.get("workspace"), f"{path} workspace")
        if workspace.get("source", "external") != "external":
            raise LiveConfigError(f"{path} workspace.source must be 'external'")
        layout = workspace.get("layout", "nested")
        if layout not in {"nested", "direct"}:
            raise LiveConfigError(f"{path} workspace.layout must be 'nested' or 'direct'")
        workspace_layouts.add(layout)
        declared_workspace = workspace.get("path")
        if not isinstance(declared_workspace, str) or not declared_workspace.strip():
            raise LiveConfigError(f"{path} workspace.path must be a non-empty string")
        resolved_workspace = Path(declared_workspace)
        if not resolved_workspace.is_absolute():
            resolved_workspace = (path.parent / resolved_workspace).resolve()
        else:
            resolved_workspace = resolved_workspace.resolve()
        try:
            resolved_workspace.relative_to(bot.repository.resolve())
        except ValueError as exc:
            raise LiveConfigError(
                f"{path} workspace.path must resolve inside repository {bot.repository}"
            ) from exc
        workspace_roots.add(resolved_workspace)

        source_cost = copy.deepcopy(document.get("cost_model"))
        declared = document.get("strategies")
        if not isinstance(declared, list) or not declared:
            raise LiveConfigError(f"{path} requires a non-empty strategies array")
        for raw in declared:
            if not isinstance(raw, dict):
                raise LiveConfigError(f"{path} strategy entry must be an object")
            strategy = copy.deepcopy(raw)
            strategy_id = strategy.get("id")
            if not isinstance(strategy_id, str) or not strategy_id:
                raise LiveConfigError(f"{path} strategy requires id")
            if strategy_id in seen:
                raise LiveConfigError(f"duplicate strategy id: {strategy_id}")
            seen.add(strategy_id)
            strategy["cost_model"] = copy.deepcopy(strategy.get("cost_model", source_cost))
            _inline_schedule(strategy)
            run = (verified_runs or {}).get(strategy_id)
            if run is not None:
                live = strategy.setdefault("live", {})
                if not isinstance(live, dict):
                    raise LiveConfigError(f"strategy {strategy_id!r} live must be an object")
                live["verified_run"] = run
            strategies.append(strategy)

        for instrument in document.get("instruments", []):
            if not isinstance(instrument, dict) or not isinstance(instrument.get("id"), str):
                raise LiveConfigError(f"{path} instrument registry entry is invalid")
            identifier = instrument["id"]
            previous = instruments.setdefault(identifier, copy.deepcopy(instrument))
            if previous != instrument:
                raise LiveConfigError(
                    f"instrument {identifier!r} differs between strategy documents"
                )

    if len(workspace_roots) != 1:
        raise LiveConfigError("strategy workspace.path values must resolve to one source root")
    if len(workspace_layouts) != 1:
        raise LiveConfigError("strategy workspace.layout values must match")
    workspace_root = next(iter(workspace_roots))
    workspace_path = workspace_root.relative_to(bot.repository.resolve()).as_posix()
    # Exactly what the strategy documents declare; leverage comes from them.
    profile_account = copy.deepcopy(first["account"])
    _require_venue_account(bot, exchange, first_path, profile_account)

    if bot.is_local:
        try:
            runtime_directory = resolve_ohlryn_root("local", anchor=bot.repository).bot_state(
                bot.runtime_id
            )
        except OhlrynRootError as exc:
            raise LiveConfigError(str(exc)) from exc
    else:
        if server is None:
            raise LiveConfigError(f"bots.{bot.name} names no deploy server")
        runtime_directory = Path(str(server.root)) / bot.runtime_id
    runtime: dict[str, Any] = {
        "directory": str(runtime_directory),
        "orders": "enabled",
    }
    if bot.notifications != "none":
        runtime["notifier"] = dict(_TELEGRAM_ENVS)
    assembled: dict[str, Any] = {
        "workspace": {
            "source": "external",
            "path": workspace_path,
            **({"layout": "direct"} if "direct" in workspace_layouts else {}),
        },
        "account": profile_account,
        "venue": {
            "exchange": exchange,
            "market": venue.market,
            "position_mode": "one-way",
            "testnet": False,
            # A paper account in place of the keys: the bot reaches the venue's
            # public market only, with the paper defaults, holding what reading
            # that market takes where its quotes are signed.
            **(
                {"paper": {}, **_market_credentials(venue)}
                if paper
                else {"credentials": _credentials(venue, environment)}
            ),
        },
        # The top-level value remains the source-compatible default. Every
        # strategy also carries its actual model, which execution now reads.
        "cost_model": copy.deepcopy(first["cost_model"]),
        "execution_policy": copy.deepcopy(
            first.get("execution_policy", {"event_order": "candle_event_order_v1"})
        ),
        "mark_policy": copy.deepcopy(first["mark_policy"]),
        "liquidation_policy": copy.deepcopy(first["liquidation_policy"]),
        # The history of the environment file's exchange: its own for a crypto
        # venue, the ``us`` store for a US stock broker. A stated ``start`` bounds the
        # history candidate verification downloads and walks, and so every
        # reference refresh too -- what keeps a one-minute bot from walking
        # every candle since its listing. ``end`` is never carried: a deployed
        # bot's reference has to keep reaching the candle that just closed.
        # The stated ``sources`` are what the reference refreshes from the
        # vendors; without them the bot reads, and keeps, the unlabeled files.
        "data": {
            "exchange": venue.data_exchange,
            **({"start": first["data"]["start"]} if "start" in first["data"] else {}),
            **(
                {"sources": copy.deepcopy(first["data"]["sources"])}
                if "sources" in first["data"]
                else {}
            ),
        },
        "runtime": runtime,
        "strategies": strategies,
    }
    if instruments:
        assembled["instruments"] = list(instruments.values())
    try:
        validate_backtest_document(json.dumps(assembled))
    except (TypeError, ValueError) as exc:
        raise LiveConfigError(f"assembled bot {bot.name!r} is invalid: {exc}") from exc
    return assembled


def _credentials(venue: DeployVenue, environment: Mapping[str, str]) -> dict[str, str]:
    """The variable names the document points the connector at, never their values.

    An optional one is named only when the file holds it: a name with nothing
    behind it fails to resolve when the bot starts, which would make leaving
    out an accelerator cost the whole run.
    """

    credentials = dict(venue.credentials)
    credentials.update(
        (field, env) for field, env in venue.optional_credentials if environment.get(env)
    )
    return credentials


def _market_credentials(venue: DeployVenue) -> dict[str, dict[str, str]]:
    return (
        {"credentials": dict(venue.market_data_credentials)}
        if venue.market_data_credentials
        else {}
    )


def _require_venue_account(
    bot: BotDeployment, exchange: str, path: Path, account: Mapping[str, Any]
) -> None:
    """Refuse strategies verified on an account the venue cannot be.

    The connector says whether its account has a margin mode at all. Where it
    has none, the backtest that verified the strategies has to have simulated
    a cash account -- which is also what holds them to leverage 1 and no
    shorts -- or the run would trade an account its evidence never saw.
    """

    from ohlryn.application.live.composition import _BUILTIN_VENUES
    from ohlryn.application.live.plugins import load_plugin

    connector = load_plugin(_BUILTIN_VENUES[exchange], label="live connector")
    if getattr(connector, "MARGIN_SUPPORTED", True) is not False:
        return
    policy = _at(account, ("margin", "policy"))
    if policy != "cash":
        raise LiveConfigError(
            f"bots.{bot.name} trades on {exchange}, whose account has no margin; "
            f"{path} account.margin.policy must be 'cash', not {policy!r}"
        )


def bot_document_bytes(document: Mapping[str, Any]) -> bytes:
    return (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def publish_bot_document(path: Path, document: Mapping[str, Any]) -> Path:
    """Atomically publish one generated bot document outside authored inputs."""

    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(bot_document_bytes(document))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def _read_strategy(path: Path) -> tuple[Path, dict[str, Any]]:
    if not path.is_file():
        raise LiveConfigError(f"strategy document is missing: {path}")
    try:
        resolved = resolve_backtest_document(path).document
    except (OSError, UnicodeError, ValueError) as exc:
        raise LiveConfigError(f"cannot resolve strategy document {path}: {exc}") from exc
    return path, resolved


def _require_shared_profile(
    first_path: Path,
    first: Mapping[str, Any],
    path: Path,
    document: Mapping[str, Any],
) -> None:
    for field_path in _SHARED_FIELDS:
        expected = _at(first, field_path)
        actual = _at(document, field_path)
        if actual != expected:
            dotted = ".".join(field_path)
            raise LiveConfigError(
                f"{path} {dotted} differs from {first_path}; one bot requires matching {dotted}"
            )


def _at(document: Mapping[str, Any], path: tuple[str, ...]) -> object:
    value: object = document
    for part in path:
        if not isinstance(value, Mapping) or part not in value:
            return None
        value = value[part]
    return value


def _mapping(value: object, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise LiveConfigError(f"{label} must be an object")
    return value


def _inline_schedule(strategy: dict[str, Any]) -> None:
    schedule = strategy.get("parameter_schedule")
    if schedule is None:
        return
    if not isinstance(schedule, list):
        raise LiveConfigError("resolved parameter_schedule must be an array")
    for window in schedule:
        if not isinstance(window, dict):
            raise LiveConfigError("parameter_schedule window must be an object")
        window.pop("source", None)


__all__ = ["assemble_bot_document", "bot_document_bytes", "publish_bot_document"]

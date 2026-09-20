"""What one live process is, read out of the documents that describe the bot.

This reads the half a running process needs -- where its durable state lives,
how often it wakes, which venue it reaches, whether order writes are open at
all, and which strategies it drives.

**One document or two.** The bot document holds what a backtest reads; a live
document may hold what only a live run reads, so that *the file a strategy was
verified against* is the file a live run is given. Their fields do not overlap,
which is why the pair is read as a union rather than as an override: there is no
rule about which one wins, because no field has two possible owners. Stating a
live block in both is refused rather than resolved.

**Each document resolves its own relative paths.** A live document sitting
beside its deployment names ``runtime.directory`` relative to itself, not to
wherever the strategy document happens to be checked out, so moving either file
does not silently move the other's directories.

Nothing here restates a strategy. A strategy written in two places is a strategy
that can be written differently, and the difference arrives as a live run that
does not do what was verified.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ohlryn.application.live.bot_config import (
    ORDER_MODES,
    SCHEMA_VERSION,
    AccountSettings,
    LiveOrderPolicy,
    RuntimeSettings,
    VenueSettings,
    load_bot_document,
    load_live_document,
    read_account,
    read_execution_policy,
    read_runtime,
    read_strategy_execution_policy,
    read_venue,
    require_no_live_blocks,
)
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.application.live.shared_config import SharedStrategyConfig, strategy_settings
from ohlryn.application.live.stored_candles import LocalCandleStore
from ohlryn.backtest.engine.market import MarketType


@dataclass(frozen=True, slots=True)
class LiveRunConfig:
    """One resolved live run, with every declared path made absolute."""

    schema_version: int
    config_path: Path
    #: The live document this run was given, when it was given one. Kept so a
    #: report can name both halves of what it assembled rather than one.
    live_path: Path | None
    workspace: Path | None
    account: AccountSettings
    runtime: RuntimeSettings
    venue: VenueSettings
    execution_policy: LiveOrderPolicy | None
    #: Where this run reads history it already has. Declared by the same
    #: ``data`` block the backtest half of the document declares, so one
    #: document cannot point its two halves at different candles.
    candle_store: LocalCandleStore | None
    strategies: tuple[SharedStrategyConfig, ...]

    @property
    def orders_requested(self) -> bool:
        """Whether this document asks for order writes at all.

        The config is the switch. There is no second one to type on the command
        line: a deployed process is started by a unit file that was written
        once, so a flag that had to be typed every time was a flag that lived in
        that file anyway -- ceremony rather than a gate. What still has to agree
        is the verified run, which is a fact about the strategy rather than a
        second copy of the operator's intent.
        """

        return self.runtime.orders_enabled


def load_live_run_config(
    path: Path,
    *,
    live: Path | None = None,
    runtime_directory: Path | None = None,
    workspace: Path | None = None,
) -> LiveRunConfig:
    """Read the live half of one bot, resolving each document's paths against itself.

    A document that names its inputs relatively is the same bot wherever it is
    checked out, so relative references resolve against the file rather than
    against the working directory the command happened to start in. With a live
    document that holds for both files independently.
    """

    document = load_bot_document(path)
    root = path.parent.resolve()
    if live is None:
        live_document, live_root = document, root
    else:
        require_no_live_blocks(document)
        live_document = load_live_document(live)
        live_root = live.parent.resolve()
    execution_policy = read_execution_policy(document)
    return LiveRunConfig(
        schema_version=SCHEMA_VERSION,
        config_path=path.resolve(),
        live_path=live.resolve() if live is not None else None,
        workspace=_workspace(workspace, document.get("workspace"), root),
        account=read_account(document),
        runtime=read_runtime(live_document, live_root, runtime_directory),
        venue=read_venue(live_document),
        execution_policy=execution_policy,
        candle_store=_candle_store(document.get("data"), root),
        strategies=_strategies(
            document,
            root=root,
            config_path=path.resolve(),
            default_execution_policy=execution_policy,
        ),
    )


def _candle_store(declared: object, root: Path) -> LocalCandleStore | None:
    """The store the document declares, or ``None`` when it declares none.

    The backtest half reads this block too, and refuses a field it does not
    know. This reads the subset that says *where*, leaves the window to the
    half that walks one, and resolves a relative directory against the document
    for the same reason every other declared path resolves against it.
    """

    if declared is None:
        return None
    if not isinstance(declared, dict):
        raise LiveConfigError("bot config data must be an object")
    stated = declared.get("dir")
    if stated is None:
        return None
    if type(stated) is not str or not stated.strip():
        raise LiveConfigError("bot config data dir must be a non-empty string")
    exchange = declared.get("exchange")
    if type(exchange) is not str or not exchange.strip():
        raise LiveConfigError("bot config data requires an exchange to read a store")
    try:
        market_type = MarketType(declared.get("market_type", MarketType.CRYPTO))
    except ValueError as exc:
        raise LiveConfigError(
            f"bot config data market_type is not one this engine reads: {exc}"
        ) from exc
    candidate = Path(stated)
    directory = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
    return LocalCandleStore(
        directory=directory,
        exchange=exchange.strip(),
        market_type=market_type,
    )


def _workspace(override: Path | None, declared: object, root: Path) -> Path | None:
    """Where strategy source is read from, which both modes resolve the same way."""

    if override is not None:
        return override.resolve()
    if declared is None:
        return None
    if not isinstance(declared, dict):
        raise LiveConfigError("bot config workspace must be an object")
    stated = declared.get("path")
    if stated is None:
        return None
    if type(stated) is not str or not stated.strip():
        raise LiveConfigError("bot config workspace path must be a non-empty string")
    candidate = Path(stated)
    return candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()


def _strategies(
    document: dict[str, Any],
    *,
    root: Path,
    config_path: Path,
    default_execution_policy: LiveOrderPolicy | None,
) -> tuple[SharedStrategyConfig, ...]:
    declared = document.get("strategies")
    if not isinstance(declared, list) or not declared:
        raise LiveConfigError("bot config requires a non-empty strategies array")
    resolved = []
    seen: set[str] = set()
    for index, entry in enumerate(declared):
        if not isinstance(entry, dict):
            raise LiveConfigError(f"bot config strategies[{index}] must be an object")
        raw_id = entry.get("id")
        settings = strategy_settings(
            document,
            entry,
            root=root,
            config_path=config_path,
            execution_policy=read_strategy_execution_policy(
                entry,
                default_execution_policy,
                strategy_id=raw_id if isinstance(raw_id, str) else f"index {index}",
            ),
        )
        if settings.strategy_id in seen:
            raise LiveConfigError(f"bot config repeats strategy id {settings.strategy_id!r}")
        seen.add(settings.strategy_id)
        resolved.append(settings)
    return tuple(resolved)


__all__ = [
    "ORDER_MODES",
    "SCHEMA_VERSION",
    "LiveRunConfig",
    "load_live_run_config",
]

"""What one live process is, read out of its bot document.

This reads the half a running process needs -- where its durable state lives,
how often it wakes, which venue it reaches, whether order writes are open at
all, and which strategies it drives.

Live-only strategy values live under each strategy's closed ``live`` block.
There is no sidecar and therefore no merge or precedence rule. Relative paths
resolve against the one document that owns them.

Nothing here restates a strategy. A strategy written in two places is a strategy
that can be written differently, and the difference arrives as a live run that
does not do what was verified.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ohlryn.application.live.bot_config import (
    ORDER_MODES,
    AccountSettings,
    LiveOrderPolicy,
    RuntimeSettings,
    VenueSettings,
    load_bot_document,
    read_account,
    read_execution_policy,
    read_runtime,
    read_strategy_execution_policy,
    read_venue,
)
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.application.live.shared_config import SharedStrategyConfig, strategy_settings
from ohlryn.application.live.stored_candles import LocalCandleStore
from ohlryn.application.root import resolve_ohlryn_root
from ohlryn.backtest.engine.market import MarketType
from ohlryn.calendar import require_order_eligible_decisions
from ohlryn.strategy_data import NEXT_SESSION_OPEN

#: The absolute run directory a deployed unit names as the verified run of every
#: strategy in its bot document. See ``_with_environment_verified_run``.
VERIFIED_RUN_ENV = "OHLRYN_VERIFIED_RUN"

#: The environment variable that turns on memory diagnostics for one run. Named
#: here, not in ``memory_diagnostics``, because the runner reads it to decide
#: whether to import that module at all.
MEMORY_DIAGNOSTICS_ENV = "OHLRYN_MEMORY_DIAGNOSTICS"

#: What `ohlryn live run` prints once recovery has passed and every strategy has
#: started. A deploy waits for it in the journal of the restarted unit: a process
#: that is merely alive may still be on its way to refusing its checkpoint.
LIVE_RUN_READY_LINE = "live run ready: recovered and started every strategy"

#: Words the two startup warnings that explain a stuck account always contain.
#: A deploy reads the restarted unit's journal and names these apart from the
#: rest, so they are spelled once here and used by the lines that say them.
UNOWNED_VENUE_ORDERS_MARK = "open order(s) this run does not own"
POSITION_DISAGREEMENT_MARK = "this run's strategies together hold"

#: The owner an operator's own holdings on the account are kept under, beside
#: the strategies and never as one of them. Reserved: a strategy declaring it
#: would have its positions read as an operator's, and an operator's as its own.
MANUAL_OWNER = "manual"


@dataclass(frozen=True, slots=True)
class LiveRunConfig:
    """One resolved live run, with every declared path made absolute."""

    config_path: Path
    #: Kept temporarily for report compatibility; the single-document format
    #: always resolves this to ``None``.
    live_path: Path | None
    workspace: Path | None
    account: AccountSettings
    runtime: RuntimeSettings
    venue: VenueSettings
    execution_policy: LiveOrderPolicy | None
    #: Where this run reads history it already has. Declared by the same
    #: run-level ``data`` block. Strategy historical source overrides apply
    #: only to backtests; live drivers share this store and the bound venue.
    candle_store: LocalCandleStore | None
    strategies: tuple[SharedStrategyConfig, ...]
    workspace_layout: str = "nested"
    #: The machine's data directory, which the run-level store reads from when
    #: one is declared and every strategy's signal inputs read from always.
    data_directory: Path | None = None

    @property
    def orders_requested(self) -> bool:
        """Whether this document asks for order writes at all, to a paper account too.

        The config is the switch. There is no second one to type on the command
        line: a deployed process is started by a unit file that was written
        once, so a flag that had to be typed every time was a flag that lived in
        that file anyway -- ceremony rather than a gate. What still has to agree
        is the verified run, which is a fact about the strategy rather than a
        second copy of the operator's intent.
        """

        return self.runtime.orders == "enabled"

    @property
    def order_mode(self) -> str:
        """``disabled``, ``paper`` or ``enabled``: whether orders go, and to which account.

        Two statements in the document: ``runtime.orders`` says whether the run
        sends orders, and ``venue.paper`` in place of ``venue.credentials`` says
        they go to a paper account.
        """

        if not self.orders_requested:
            return "disabled"
        return "paper" if self.venue.paper is not None else "enabled"


def load_live_run_config(
    path: Path,
    *,
    live: Path | None = None,
    runtime_directory: Path | None = None,
    workspace: Path | None = None,
) -> LiveRunConfig:
    """Read one bot document and resolve its paths against the document.

    A document that names its inputs relatively is the same bot wherever it is
    checked out, so relative references resolve against the file rather than
    against the working directory the command happened to start in.
    """

    if live is not None:
        raise LiveConfigError(
            "a live sidecar is no longer supported; put each strategy's live values "
            "under its live block"
        )
    document = load_bot_document(path)
    root = path.parent.resolve()
    local_root = resolve_ohlryn_root("local", anchor=path)
    resolved_workspace = _workspace(workspace, document.get("workspace"), root)
    data_directory = local_root.data
    if local_root.project_storage:
        from ohlryn.project import find_project

        if find_project(path) is None:
            # A generated local document is outside its strategy project.
            # Use the declared workspace for data, even when --workspace
            # replaces the code location for this one run.
            declared_workspace = _workspace(None, document.get("workspace"), root)
            if declared_workspace is not None:
                source_project = find_project(declared_workspace)
                if source_project is not None and source_project.data is not None:
                    data_directory = source_project.data
    live_document, live_root = document, root
    execution_policy = read_execution_policy(document)
    venue = read_venue(live_document)
    return LiveRunConfig(
        config_path=path.resolve(),
        live_path=None,
        workspace=resolved_workspace,
        workspace_layout=_workspace_layout(document.get("workspace")),
        account=read_account(document),
        runtime=read_runtime(live_document, live_root, runtime_directory),
        venue=venue,
        execution_policy=execution_policy,
        candle_store=_candle_store(
            document.get("data"),
            local_root.path,
            data_dir=data_directory,
        ),
        data_directory=(data_directory or local_root.path / "data").resolve(),
        strategies=_strategies(
            document,
            root=root,
            config_path=path.resolve(),
            default_execution_policy=execution_policy,
            stock=venue.market == "stock",
        ),
    )


def _candle_store(
    declared: object, root: Path, *, data_dir: Path | None = None
) -> LocalCandleStore | None:
    """The store the document declares, or ``None`` when it declares none.

    Both execution modes derive the location as ``<OHLRYN_ROOT>/data`` and
    derive the market type from the exchange. The window remains owned by the
    backtest half that walks it; the document's own directory is irrelevant to
    this machine-wide cache.
    """

    if declared is None:
        return None
    if not isinstance(declared, dict):
        raise LiveConfigError("bot config data must be an object")
    unknown = sorted(set(declared) - {"exchange", "start", "end", "sources"})
    if unknown:
        raise LiveConfigError(f"unknown bot config data field: {unknown[0]}")
    exchange = declared.get("exchange")
    if type(exchange) is not str or not exchange.strip():
        raise LiveConfigError("bot config data requires an exchange to read a store")
    exchange = exchange.strip()
    market_type = MarketType.STOCK if exchange == "us" else MarketType.CRYPTO
    directory = (data_dir or root / "data").resolve()
    sources = None
    if "sources" in declared:
        from ohlryn.data.equity_store import parse_data_sources

        try:
            sources = parse_data_sources(declared["sources"], label="bot config data sources")
        except ValueError as exc:
            raise LiveConfigError(str(exc)) from exc
    return LocalCandleStore(
        directory=directory,
        exchange=exchange,
        market_type=market_type,
        sources=sources,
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


def _workspace_layout(declared: object) -> str:
    if declared is None:
        return "nested"
    if not isinstance(declared, dict):
        raise LiveConfigError("bot config workspace must be an object")
    layout = declared.get("layout", "nested")
    if layout not in {"nested", "direct"}:
        raise LiveConfigError("bot config workspace.layout must be 'nested' or 'direct'")
    return layout


def _strategies(
    document: dict[str, Any],
    *,
    root: Path,
    config_path: Path,
    default_execution_policy: LiveOrderPolicy | None,
    stock: bool,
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
        # A backtest runs these; a live run that accepted them would trade
        # other candles, or at another time, than the run that verified it.
        requirements = settings.requirements
        if requirements.session_bars_from is not None:
            raise LiveConfigError(
                f"strategy {settings.strategy_id!r}: a live run does not build session candles "
                "from session_bars_from yet"
            )
        if requirements.after_close_fill != NEXT_SESSION_OPEN:
            raise LiveConfigError(
                f"strategy {settings.strategy_id!r}: a live run fills a decision on a session's "
                f"last candle at the next open; after_close_fill {requirements.after_close_fill!r} "
                "is not run live yet"
            )
        # The check a backtest of this document makes while it is assembled. A
        # live run would not trade nothing: it holds each decision for the next
        # open and trades the 24-hour candle there, which no backtest verified.
        try:
            require_order_eligible_decisions(
                settings.calendar, settings.requirements.primary_timeframe, stock=stock
            )
        except ValueError as exc:
            raise LiveConfigError(f"strategy {settings.strategy_id!r}: {exc}") from exc
        if settings.strategy_id == MANUAL_OWNER:
            raise LiveConfigError(
                f"strategy id {MANUAL_OWNER!r} is reserved for the operator's manual holdings"
            )
        seen.add(settings.strategy_id)
        resolved.append(_with_environment_verified_run(settings))
    return tuple(resolved)


def _with_environment_verified_run(settings: SharedStrategyConfig) -> SharedStrategyConfig:
    """Apply the run the deployed unit names, to a strategy that names none.

    A deployed bot document is sealed inside its capsule before the backtest
    that verifies it exists, so it cannot name that run itself; the unit
    names it instead, the same way it names ``OHLRYN_ROOT``. That run covers
    every strategy of the assembled document. A strategy that already names
    its own is refused rather than silently overridden: two runs claiming the
    same strategy leave nobody sure which one the order gate held it to.
    """

    stated = os.environ.get(VERIFIED_RUN_ENV)
    if not stated:
        return settings
    if settings.verified_run is not None:
        raise LiveConfigError(
            f"strategy {settings.strategy_id!r} names its own verified_run and "
            f"{VERIFIED_RUN_ENV} names another; state only one"
        )
    path = Path(stated)
    if not path.is_absolute():
        raise LiveConfigError(f"{VERIFIED_RUN_ENV} must be an absolute path: {stated}")
    return replace(settings, verified_run=path.resolve())


__all__ = [
    "MANUAL_OWNER",
    "ORDER_MODES",
    "VERIFIED_RUN_ENV",
    "LiveRunConfig",
    "load_live_run_config",
]

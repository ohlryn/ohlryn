"""Assembling one live run, and stopping before anything is opened.

Assembling is the whole preflight. Everything a run refuses before its first
decision -- a config field it does not read, a plugin that will not import, a
strategy that does not answer the calls the loop makes, an environment variable
the deployment forgot, a verified run that is not this engine's -- is decided by
putting the run together. So ``live doctor`` is this function followed by a
report, and ``live run`` is this function followed by opening what it named.

Nothing here opens a socket, takes a lock, writes a file or calls
``initialize``. That is what makes the same code answerable offline.
"""

from __future__ import annotations

import inspect
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from ohlryn.application.live.account import (
    resolve_credentials,
)
from ohlryn.application.live.candle_cache import LiveCandleCache
from ohlryn.application.live.config import LiveRunConfig
from ohlryn.application.live.driver import LiveStrategyDriver
from ohlryn.application.live.errors import (
    LiveConfigError,
    LivePluginError,
)
from ohlryn.application.live.handler import LiveHandler
from ohlryn.application.live.orders import (
    OrderGateDecision,
    PaperBook,
    build_venue,
    decide_order_gate,
    missing_credentials,
)
from ohlryn.application.live.persistence import CHECKPOINT_FILE, checkpoint_records_orders
from ohlryn.application.live.plugins import load_plugin, plugin_path
from ohlryn.application.live.shared_config import SharedStrategyConfig
from ohlryn.application.live.trade_store import ledger_records_history
from ohlryn.application.live.verified import require_verified
from ohlryn.calendar import get_calendar
from ohlryn.data.signal_inputs import StoredSignalCandles, missing_signal_bars
from ohlryn.live import IExchange, Secret
from ohlryn.live.exchange.declarations import (
    VenueDeclarationError,
    VenueDeclarations,
    credential_names,
)
from ohlryn.live.instruments import LINEAR_PERPETUAL_ID
from ohlryn.strategy import IStrategy
from ohlryn.strategy.loader import (
    DiagnosticStatus,
    StrategyCatalog,
    StrategyLoader,
    WorkspaceStrategySource,
)
from ohlryn.strategy.portfolio_execution import MarketOrders

# Venues this package ships a connector for. A profile that names one of these
# needs no plugin; anything else states its own ``connector`` reference, which
# is what lets a consumer bring a venue Ohlryn has never heard of.
_BUILTIN_VENUES: Mapping[str, str] = {
    "binance": "ohlryn.live:BinanceFuturesClient",
    "bybit": "ohlryn.live:BybitFuturesClient",
    "kis": "ohlryn.live:KisUsStockClient",
}


@dataclass(frozen=True, slots=True)
class LiveComposition:
    """One assembled live run, before any resource has been acquired."""

    config: LiveRunConfig
    venue: IExchange
    venue_reference: str
    #: What the connector declares about itself, read once from the delegate
    #: before it is wrapped. Carried rather than re-read so that every
    #: assembly decision holds the same answer and a malformed declaration is
    #: refused here rather than wherever its consumer happens to run.
    #:
    #: Replacing ``venue`` with `dataclasses.replace` does not replace this, and
    #: it cannot be derived from ``venue`` to compensate: the field holds the
    #: *delegate's* declarations, and ``venue`` may be the read-only view, which
    #: carries none of them. A replacement venue needs its own read.
    declarations: VenueDeclarations
    strategies: tuple[LiveHandler, ...]
    gate: OrderGateDecision
    #: What the connector said about the endpoint it opened: ``True`` on a
    #: rehearsal one, ``False`` explicitly not, ``None`` where it does not say.
    #: Read from the connector itself, before it is wrapped -- a read-only view
    #: forwards no such attribute, so asking the composed venue would report
    #: every run as unconfirmed.
    testnet_confirmed: bool | None


def compose_live_run(config: LiveRunConfig) -> LiveComposition:
    """Put one live run together without starting it."""

    venue_settings = config.venue
    paper = config.order_mode == "paper"
    _require_runtime_of_this_mode(config)
    _require_store_for_declared_reads(config)
    # A paper run names only what reading the public market takes, if
    # anything: the connector is built for that market and has no account to
    # sign for. `_venue` holds the names to the connector's declaration.
    credentials = resolve_credentials(venue_settings.credential_envs)
    reference = _venue_reference(config)
    with plugin_path(config.workspace):
        delegate = _venue(
            reference,
            credentials,
            testnet=venue_settings.testnet,
            token_cache_path=_token_cache_path(config),
            public_only=paper,
            balance_currency=config.account.settlement_currency,
        )
        _validate_execution_policies(delegate, config.strategies)
        # Read here, where the venue first exists, so a malformed declaration is
        # refused while the run is still being assembled rather than when
        # whichever consumer happens to run first reaches it.
        #
        # Translated because a declaration that means nothing is a fault in a
        # third-party connector, which is what `LivePluginError` is for and what
        # `_venue` already wraps construction faults in. Left raw it reaches the
        # command line as a traceback, which tells an operator that Ohlryn is
        # broken rather than that their connector is.
        try:
            declarations = VenueDeclarations.of(delegate)
        except (VenueDeclarationError, AttributeError) as exc:
            raise LivePluginError(f"live connector {reference!r} declares {exc}") from exc
        _validate_settlement(declarations, delegate, config)
        _validate_dynamic_universe(declarations, delegate, config)
        _validate_cash_account(declarations, delegate, config)
        # One copy of each candle series for the whole run: strategies reading
        # the same coin at the same timeframe read it from the venue once.
        candles = LiveCandleCache()
        # One reader of the run's signal inputs: strategies reading the same
        # fund's closes read its files once until they change.
        signals = _signal_reader(config)
        strategies = tuple(
            _strategy(
                declaration,
                config,
                candles,
                conditional_orders_supported=declarations.conditional_orders_supported,
                signal_reader=signals,
            )
            for declaration in config.strategies
        )
        _validate_portfolio_execution(declarations, delegate, strategies)
        # Held against the run that verified it while the strategies are still
        # importable from the same workspace they were resolved in.
        verified = _verified(config)
        _validate_account_leverage(
            config.strategies,
            strategies,
            _account_leverage_ceiling(declarations, config.account.max_leverage),
        )
    gate = decide_order_gate(
        account_id=venue_settings.exchange,
        mode=config.order_mode,
        verified=verified,
    )

    return LiveComposition(
        config=config,
        venue=build_venue(delegate, gate.authorization, paper=_paper_book(config, gate)),
        venue_reference=reference,
        strategies=strategies,
        gate=gate,
        declarations=declarations,
        testnet_confirmed=_testnet_confirmation(delegate),
    )


#: The file a paper run keeps its simulated account in, beside its other state.
PAPER_BOOK_NAME: Final = "paper_venue.db"


def _require_runtime_of_this_mode(config: LiveRunConfig) -> None:
    """Refuse a runtime directory whose ledger describes the other kind of account.

    The ledger in ``trades.db`` is shared by every mode, because nothing above
    the venue knows which one it runs in. So a directory a paper run used holds
    paper positions and orders, and a run on the account restoring it would
    reconcile them against an account that never held them; the reverse hands
    a paper book, which starts empty, a ledger of real positions to close.
    Read here, before anything is opened, from what the directory already
    holds: a paper book, or orders and trades the account made.
    """

    directory = config.runtime.directory
    holds_paper = (directory / PAPER_BOOK_NAME).is_file()
    if config.order_mode == "paper":
        if not holds_paper and _holds_account_history(directory):
            raise LiveConfigError(
                f"runtime directory {directory} holds the ledger of a run on the account "
                "(or a trades.db this check could not read); a paper run needs a "
                "runtime.directory of its own"
            )
    elif holds_paper:
        raise LiveConfigError(
            f"runtime directory {directory} holds a paper book ({PAPER_BOOK_NAME}) and the "
            "ledger of the paper run that kept it; a run on the account needs a "
            "runtime.directory of its own"
        )


def _holds_account_history(directory: Path) -> bool:
    """Whether a run has recorded an order or a trade here.

    A directory whose safety state was initialized and nothing else is still
    new, which is how a deployment prepares one before its first run. Each
    store answers for its own file, and one it cannot read answers yes.
    """

    return checkpoint_records_orders(directory / CHECKPOINT_FILE) or ledger_records_history(
        directory / "trades.db"
    )


def _paper_book(config: LiveRunConfig, gate: OrderGateDecision) -> PaperBook | None:
    """The book a paper grant trades on, named but not opened."""

    if not gate.paper:
        return None
    settings = config.venue.paper
    if settings is None:  # pragma: no cover - a paper grant is given only for venue.paper
        raise LiveConfigError("a paper run states no paper account")
    # A share trades in its exchange's hours and a broker's order rests for
    # the session, as the backtest fills stocks in ``nyse_rth`` only.
    calendar = get_calendar("nyse_rth") if config.venue.market == "stock" else None
    return PaperBook(
        settings=settings, path=config.runtime.directory / PAPER_BOOK_NAME, calendar=calendar
    )


def _verified(config: LiveRunConfig) -> bool:
    """Whether every strategy still matches the run that verified it.

    Only asked of a run that wants to trade. A read-only run is not held to it
    because it is not trading: the gate is already closed, and refusing here
    would stop the safe run somebody uses to look at what a strategy would do.
    """

    if not config.orders_requested:
        return False
    require_verified(config.strategies, config.workspace, workspace_layout=config.workspace_layout)
    return True


def _validate_execution_policies(
    venue: IExchange, strategies: tuple[SharedStrategyConfig, ...]
) -> None:
    for shared in strategies:
        policy = shared.execution_policy
        if policy is None or policy.time_in_force is None:
            continue
        supported = venue.supported_time_in_force(policy.order_type)
        if policy.time_in_force not in supported:
            stated = ", ".join(sorted(value.value for value in supported)) or "none"
            raise LiveConfigError(
                f"venue {venue.name!r} does not support {policy.order_type.value}/"
                f"{policy.time_in_force.value} for strategy {shared.strategy_id!r}; "
                f"supported time_in_force values: {stated}"
            )


def _validate_settlement(
    declarations: VenueDeclarations, venue: IExchange, config: LiveRunConfig
) -> None:
    """One linear account sizes all its strategies against one wallet."""
    if declarations.instrument_id_grammar != LINEAR_PERPETUAL_ID:
        return
    currency = venue.balance_currency
    configured = config.account.settlement_currency
    if configured is not None and configured != currency:
        raise LiveConfigError(
            f"account.settlement_currency {configured!r} does not match "
            f"the {venue.name} connector's balance currency {currency!r}"
        )
    for strategy in config.strategies:
        for instrument in strategy.instrument_ids:
            match = LINEAR_PERPETUAL_ID.pattern.fullmatch(instrument)
            if match and match["quote"] != currency:
                raise LiveConfigError(
                    f"strategy {strategy.strategy_id!r} instrument {instrument!r} "
                    f"does not settle in account.settlement_currency {currency!r}"
                )
        universe = strategy.instrument_universe
        if universe is not None and universe.quote != currency:
            raise LiveConfigError(
                f"strategy {strategy.strategy_id!r} instrument_universe.quote {universe.quote!r} "
                f"does not match account.settlement_currency {currency!r}"
            )


def _validate_dynamic_universe(
    declarations: VenueDeclarations, venue: IExchange, config: LiveRunConfig
) -> None:
    declared = [
        shared.strategy_id for shared in config.strategies if shared.instrument_universe is not None
    ]
    if declared and not declarations.instrument_catalog_supported:
        raise LiveConfigError(
            f"venue {venue.name!r} does not publish the authoritative instrument catalog "
            f"required by dynamic universe strategy {declared[0]!r}"
        )


def _validate_portfolio_execution(
    declarations: VenueDeclarations, venue: IExchange, strategies: Sequence[LiveStrategyDriver]
) -> None:
    """A venue that takes no market order runs only a portfolio declared as limits.

    Refused rather than quoted for it: the ladder's offsets are a price the
    strategy states and the backtest reads, and turning market orders into
    limits here would trade at a price neither of them chose.
    """

    if declarations.market_orders_supported:
        return
    for driver in strategies:
        if isinstance(driver.portfolio_execution, MarketOrders):
            raise LiveConfigError(
                f"strategy {driver.strategy_id!r} sends its portfolio rebalance at market, and "
                f"venue {venue.name!r} takes no market order; declare the ladder on the "
                "strategy, execution = LimitLadder(...)"
            )


def _validate_cash_account(
    declarations: VenueDeclarations, venue: IExchange, config: LiveRunConfig
) -> None:
    """A cash account is the venue's fact and the document's word, and they must agree.

    Both are read downstream, by different readers: the screen takes the
    document's ``account.margin.policy``, notifications and the cost ledger the
    venue's ``MARGIN_SUPPORTED``. Left free to differ, one bot is reported as a
    cash account in one place and with leverage and funding in another -- and a
    margin venue cannot be bound to ``cash`` at all.
    """

    cash = config.account.margin_policy == "cash"
    if cash == (not declarations.margin_supported):
        return
    if cash:
        raise LiveConfigError(
            f"bot config account.margin.policy is cash and venue {venue.name!r} has a margin "
            "account; state cross or isolated"
        )
    raise LiveConfigError(
        f"venue {venue.name!r} has no margin account, so bot config account.margin.policy "
        f"must be cash, not {config.account.margin_policy!r}"
    )


def _account_leverage_ceiling(
    declarations: VenueDeclarations, configured: float | None
) -> float | None:
    """The ceiling this run is held to, from the venue first and the config second.

    Where the venue states one, that is the limit and the config may only
    tighten it. This is the whole reason the venue declares it: an operator who
    omits ``account.margin.max_leverage`` on a cash account was previously left
    with no check at all, because the ceiling was whatever the config said and
    the config said nothing.

    A config asking for *more* than the venue permits is refused rather than
    quietly clamped. Writing ``3`` against an account that cannot leverage at
    all is a misunderstanding of the account, and clamping it to 1 would let
    the run proceed with the misunderstanding intact.
    """

    venue_ceiling = declarations.max_account_leverage
    if venue_ceiling is None:
        return configured
    if configured is None:
        return float(venue_ceiling)
    if configured > venue_ceiling:
        raise LiveConfigError(
            f"account ceiling {configured} exceeds what the venue allows ({venue_ceiling}); "
            "this account cannot be leveraged that far"
        )
    return configured


def _validate_account_leverage(
    declarations: tuple[SharedStrategyConfig, ...],
    strategies: tuple[LiveStrategyDriver, ...],
    ceiling: float | None,
) -> None:
    if ceiling is None:
        return
    for declaration, strategy in zip(declarations, strategies, strict=True):
        leverage = strategy.sizing_leverage
        if leverage > ceiling:
            raise LiveConfigError(
                f"strategy {strategy.strategy_id!r} resolved sizing leverage {leverage} "
                f"above account ceiling {ceiling}"
            )
        for instrument_id in declaration.pair_params:
            leverage = strategy.sizing_leverage_for(instrument_id)
            if leverage > ceiling:
                raise LiveConfigError(
                    f"strategy {strategy.strategy_id!r} instrument {instrument_id!r} resolved "
                    f"sizing leverage {leverage} above account ceiling {ceiling}"
                )


def _venue_reference(config: LiveRunConfig) -> str:
    """Which connector this bot reaches its venue through.

    A named exchange this package ships a connector for needs nothing stated. A
    venue Ohlryn has never heard of states its own ``connector``, which is what
    lets a consumer bring one.
    """

    if config.venue.connector is not None:
        return config.venue.connector
    builtin = _BUILTIN_VENUES.get(config.venue.exchange)
    if builtin is None:
        raise LiveConfigError(
            f"no connector ships for exchange {config.venue.exchange!r}; "
            f"state one as the bot config's venue.connector, or use one of "
            f"{sorted(_BUILTIN_VENUES)}"
        )
    return builtin


#: Where a connector that caches a venue token is told to keep it. Under the
#: run's own directory rather than a shared temporary one: a venue token is a
#: bearer credential for a live account, and the run already owns a place for
#: durable state that a deployment chose.
_TOKEN_CACHE_NAME: Final = "venue-token.json"


def token_cache_path(runtime_directory: Path) -> Path:
    """Where a token-caching connector keeps its token for the run in this directory.

    Public because a run's own reference refresh signs with the same key and
    must read the same token rather than mint one beside it.
    """

    return Path(runtime_directory) / _TOKEN_CACHE_NAME


def _token_cache_path(config: LiveRunConfig) -> Path:
    """The file a token-caching connector is offered.

    Offered rather than resolved by the connector, because ``ohlryn.live``
    never learns where a deployment keeps its secrets. Deciding that is this
    layer's job, and it is the reason a connector that caches has somewhere
    safe to cache *by default* — without one, every restart mints a new token
    and a venue that rate-limits issuance refuses the second restart in a
    minute.
    """

    return token_cache_path(config.runtime.directory)


def _accepts_token_cache(factory: object) -> bool:
    return _declares_keyword(factory, "token_cache_path")


def _declares_keyword(factory: object, name: str) -> bool:
    """Pass optional settings only to a factory that explicitly names them."""

    try:
        parameters = inspect.signature(factory).parameters  # type: ignore[arg-type]
    except (TypeError, ValueError):  # pragma: no cover - builtins and C callables
        return False
    if any(p.kind is p.VAR_KEYWORD for p in parameters.values()):
        return False
    return name in parameters and parameters[name].kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    )


def _venue(
    reference: str,
    credentials: Mapping[str, Secret],
    *,
    testnet: bool,
    token_cache_path: Path | None = None,
    public_only: bool = False,
    balance_currency: str | None = None,
) -> IExchange:
    """Build the connector, asking for a rehearsal endpoint only when one is stated.

    ``testnet`` is passed through rather than translated, because which venues
    publish a rehearsal endpoint is the connector's knowledge, not this layer's.
    Whether a connector *can* be asked is read from its own signature before the
    call, so "this venue has no testnet" stays a different refusal from "this
    connector failed to build" -- telling an operator to drop ``venue.testnet``
    is advice that moves the run to production, and it must not be the answer to
    an unrelated fault.
    """

    factory = load_plugin(reference, label="live connector")
    if not callable(factory):
        raise LivePluginError(f"live connector {reference!r} is not callable")
    if testnet and not _accepts_testnet(factory):
        raise LivePluginError(
            f"live connector {reference!r} publishes no testnet endpoint to ask for; "
            "drop venue.testnet only if you mean to reach the venue's live endpoint, "
            "or state a connector that has a rehearsal one"
        )
    keywords: dict[str, object] = {**credentials}
    if testnet:
        keywords["testnet"] = True
    if balance_currency is not None and _declares_keyword(factory, "balance_currency"):
        keywords["balance_currency"] = balance_currency
    if token_cache_path is not None and _accepts_token_cache(factory):
        keywords["token_cache_path"] = token_cache_path
    try:
        venue = factory(**keywords)
    except Exception as exc:  # noqa: BLE001 - the reference is the useful context
        hint = (
            "; a paper run builds its connector with its MARKET_DATA_CREDENTIALS alone, "
            "so the connector has to accept being built for the public market"
            if public_only
            else ""
        )
        raise LivePluginError(
            f"live connector {reference!r} failed to build: "
            f"{_without_credentials(str(exc), credentials)}{hint}"
        ) from None
    if not isinstance(venue, IExchange):
        raise LivePluginError(f"live connector {reference!r} did not build an IExchange")
    # A paper run never makes these reads on the connector -- its book answers
    # them -- so whether the connector could be asked to fail fast is moot.
    sleeping = () if public_only else _reads_that_would_sleep(venue)
    if sleeping:
        raise LivePluginError(
            f"live connector {reference!r} does not accept retry_rate_limit on "
            f"{sleeping[0]}, so the trading loop cannot ask it to fail fast. Take the "
            "keyword on the account reads and raise ExchangeRateLimited under it"
        )
    if testnet and getattr(venue, "testnet", None) is False:
        # It took the argument and did not act on it. Nothing downstream would
        # notice, and the operator asked for the one property that decides
        # whether a mistake costs money.
        raise LivePluginError(
            f"live connector {reference!r} accepted venue.testnet and reports it is not "
            "on a testnet endpoint"
        )
    if public_only:
        # The connector was asked for the public market, and what it would need
        # to sign an order is exactly what this run must not hold: it is given
        # the keys reading that market takes, and those alone.
        try:
            market_keys = credential_names(venue, "MARKET_DATA_CREDENTIALS")
        except (VenueDeclarationError, AttributeError) as exc:
            raise LivePluginError(f"live connector {reference!r} declares {exc}") from exc
        if set(credentials) != set(market_keys):
            raise LiveConfigError(
                f"a paper run on {venue.name!r} is built with the credentials reading its "
                f"market takes, {sorted(market_keys)}, and no others; the document names "
                f"{sorted(credentials)}"
            )
        return venue
    try:
        absent = missing_credentials(venue, credentials)
    except (VenueDeclarationError, AttributeError) as exc:
        # The earliest declaration read on this path, and it had no handler:
        # a connector whose `REQUIRED_CREDENTIALS` means nothing reached the
        # command line as a traceback. Same translation as the read below,
        # because it is the same kind of fault.
        raise LivePluginError(f"live connector {reference!r} declares {exc}") from exc
    if absent:
        raise LiveConfigError(
            f"venue {venue.name!r} requires the credentials {list(absent)}, "
            "which the account profile does not name"
        )
    return venue


def _accepts_testnet(factory: object) -> bool:
    """Whether this connector can be asked for a rehearsal endpoint at all.

    Read from the factory rather than from a table here, so a consumer's own
    connector answers for itself. A factory whose signature cannot be read, or
    that takes arbitrary keywords, is given the benefit of the doubt and
    answered by the post-condition after it is built instead.
    """

    try:
        parameters = inspect.signature(factory).parameters  # type: ignore[arg-type]
    except (TypeError, ValueError):  # pragma: no cover - builtins and C callables
        return True
    if any(parameter.kind is parameter.VAR_KEYWORD for parameter in parameters.values()):
        return True
    return "testnet" in parameters


def _reads_that_would_sleep(venue: IExchange) -> tuple[str, ...]:
    """The audit's account reads this connector cannot be asked to fail fast on.

    Asked here because the alternative is finding out on the first audit that
    reads the account, and the three reads fail differently enough that no
    operator would recognise them as one cause. A mismatched ``get_positions``
    or ``get_open_orders`` arrives as a ``TypeError`` inside the generic
    observation handler: "account observation failed", repeating until the
    configured threshold halts entries. A mismatched ``get_balance`` is worse,
    because the monitor catches it, records the account as unknown and says
    nothing else -- the run trades on, and the only symptom is a capital panel
    that never fills in. A contract a run cannot meet is a refusal at start-up.

    Same benefit of the doubt as :func:`_accepts_testnet`: a signature that
    cannot be read, or one taking arbitrary keywords, is left alone.
    """

    unable = []
    for name in ("get_positions", "get_open_orders", "get_balance"):
        read = getattr(venue, name, None)
        if read is None:
            continue
        try:
            parameters = inspect.signature(read).parameters
        except (TypeError, ValueError):  # pragma: no cover - builtins and C callables
            continue
        if any(parameter.kind is parameter.VAR_KEYWORD for parameter in parameters.values()):
            continue
        if "retry_rate_limit" not in parameters:
            unable.append(name)
    return tuple(unable)


def _testnet_confirmation(venue: IExchange) -> bool | None:
    """Whether the built connector says it is on a rehearsal endpoint.

    ``None`` where it does not report one either way, which is the honest answer
    for a venue Ohlryn has never seen: the run asked, and nothing can confirm
    what it got.
    """

    reported = getattr(venue, "testnet", None)
    return reported if type(reported) is bool else None


#: Below this length a value is not searched for in a refusal. A one- or
#: two-character "secret" is a fixture rather than a credential, and matching it
#: would redact the message instead of the secret.
_SHORTEST_SEARCHABLE_CREDENTIAL = 6


def _without_credentials(message: str, credentials: Mapping[str, Secret]) -> str:
    """Take any resolved credential back out of text that is about to be printed.

    A connector is third-party code, and one that formats its own key into the
    exception it raises would otherwise put a live credential on stdout by way
    of ``live doctor``. This cannot make such a connector safe -- it can only
    stop this package from being the thing that prints it.
    """

    for secret in credentials.values():
        value = secret.reveal()
        if len(value) >= _SHORTEST_SEARCHABLE_CREDENTIAL:
            message = message.replace(value, "<redacted>")
    return message


def _sources_that_did_not_import(catalog: StrategyCatalog[IStrategy]) -> str:
    """Why the workspace may not hold the class, when it does not hold it.

    The loader records each file it could not import and carries the reason;
    ``select`` answers only with the names it did find, which for a workspace
    whose one file failed is ``<none>``. A deployment reads that as "I named the
    class wrong" when what happened is a dependency the target host does not
    have -- the likeliest way a first deploy to a new machine fails.

    Only on the way to a refusal, and only the import failures. A workspace ships
    whole, so it can hold files for bots other than this one; a file that failed
    is worth naming as a possible cause, never worth refusing a healthy bot for.
    The backtest half makes the stricter choice for its own reason: there, every
    source belongs to the run being assembled.
    """

    failed = [item for item in catalog.diagnostics if item.status is DiagnosticStatus.IMPORT_ERROR]
    if not failed:
        return ""
    reported = "; ".join(f"{item.path} did not import: {item.message}" for item in failed)
    return f" ({reported})"


def _require_store_for_declared_reads(config: LiveRunConfig) -> None:
    """Refuse dividends or macro series a run has no data store to read them from.

    They are read from the store the document's ``data`` block declares. Without
    one, the first read raises inside a decision -- which the decision cannot
    hold for -- where a backtest of the same document reads them, so the run is
    refused before it starts instead.
    """

    if config.candle_store is not None:
        return
    for shared in config.strategies:
        declared = [
            name
            for name, values in (
                ("dividends", shared.requirements.dividends),
                ("macro", shared.requirements.macro),
            )
            if values
        ]
        if declared:
            raise LiveConfigError(
                f"strategy {shared.strategy_id!r} declares {' and '.join(declared)}, which a "
                "live run reads from its data store; declare the bot's data block"
            )


def _signal_reader(config: LiveRunConfig) -> StoredSignalCandles | None:
    """Require vendor layers at startup. Exchange candles can recover on refresh."""

    declared = [shared for shared in config.strategies if shared.requirements.candle_inputs]
    if not declared:
        return None
    if config.data_directory is None:
        raise LiveConfigError("signal inputs need a data directory to read them from")
    for shared in declared:
        # Public market files can be restored by Reference. An unavailable read
        # must not prevent the running strategy from managing existing trades.
        missing = missing_signal_bars(
            config.data_directory,
            (d for d in shared.requirements.candle_inputs if not d.market_type),
        )
        if missing:
            raise LiveConfigError(
                f"strategy {shared.strategy_id!r} declares signal inputs no source layer under "
                f"{config.data_directory} holds bars for: {', '.join(missing)}"
            )
    return StoredSignalCandles(config.data_directory)


def _strategy(
    shared: SharedStrategyConfig,
    config: LiveRunConfig,
    candles: LiveCandleCache,
    *,
    conditional_orders_supported: bool = True,
    signal_reader: StoredSignalCandles | None = None,
) -> LiveStrategyDriver:
    """Wrap one canonical ``IStrategy`` in the driver that runs it live.

    The class is found the way a backtest finds it: by name, in the workspace
    the document names. One mechanism rather than two -- a live run that
    resolved strategies differently could load a different class than the run
    that verified this one, and no fingerprint would notice because the
    fingerprint attests whatever was loaded.
    """

    label = f"strategy {shared.strategy_id!r}"
    if config.workspace is None:
        raise LiveConfigError(
            f"{label} names the class {shared.class_name!r} and this document states no "
            "workspace to find it in"
        )
    try:
        loader = StrategyLoader(IStrategy)  # type: ignore[type-abstract]
        catalog = loader.load(
            WorkspaceStrategySource(config.workspace, direct=config.workspace_layout == "direct"),
            attested_sources=True,
        )
    except (ValueError, LookupError, TypeError, OSError) as exc:
        raise LivePluginError(f"{label} could not be loaded: {exc}") from None
    try:
        strategy_type = catalog.select(shared.class_name)
    except (ValueError, LookupError, TypeError) as exc:
        raise LivePluginError(
            f"{label} could not be loaded: {exc}{_sources_that_did_not_import(catalog)}"
        ) from None
    return LiveStrategyDriver(
        strategy_id=shared.strategy_id,
        strategy_type=strategy_type,
        params=shared.params,
        pair_params=shared.pair_params,
        instrument_ids=shared.instrument_ids,
        instrument_universe=shared.instrument_universe,
        requirements=shared.requirements,
        capital_weight=shared.capital_weight,
        calendar=shared.calendar,
        stop_loss_placement=shared.stop_loss_placement,
        take_profit_placement=shared.take_profit_placement,
        entry_target_placement=shared.entry_target_placement,
        conditional_orders_supported=conditional_orders_supported,
        entry_lead_seconds=shared.entry_lead_seconds,
        parameter_schedule=shared.parameter_schedule,
        order_policy=shared.execution_policy,
        candle_store=config.candle_store,
        candle_cache=candles,
        signal_reader=signal_reader,
    )


__all__ = ["LiveComposition", "compose_live_run", "token_cache_path"]

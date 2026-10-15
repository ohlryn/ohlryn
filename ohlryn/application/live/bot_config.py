"""One document, read for the live half of what it says.

A bot is one thing, so it is one file. The backtest reads this document for the
market it simulates; a live run reads the same document for the venue it reaches
and the process it becomes. Neither restates the strategy, which is the whole
point: a strategy written twice is a strategy that can be written differently,
and the difference shows up as a live run that does not do what was verified.

**Subjects, not modes.** Fields are grouped by what they are -- the account, the
venue, the instruments, the calendar, how execution resolves -- rather than by
which mode reads them. A mode-shaped document invites the one mistake that
matters here: a field that both modes need, filed under one of them, silently
absent from the other. The calendar was exactly that before this existed.

What is genuinely one mode's own still lives under its own subject. A runtime
directory and an audit cadence are the process, and a simulation has neither,
so they sit in ``runtime`` -- named for what they are rather than for who
reads them.
"""

from __future__ import annotations

import itertools
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from ohlryn.application.live.errors import LiveConfigError

# One document, one rule for the fields it may carry and ignore -- read here for
# the live half and by ``load_backtest_spec`` for the backtest half.
from ohlryn.backtest._validation import SpecValidationError
from ohlryn.backtest.spec import _coerce_cost_model
from ohlryn.config import _IGNORED_ROOT_FIELDS, parse_jsonc
from ohlryn.live import TimeInForce
from ohlryn.models.trade import OrderType

EVENT_ORDER = "candle_event_order_v1"

#: Whether a run sends orders. ``disabled`` is not a default a caller may drift
#: out of by editing one field: opening writes needs this *and* a verified run
#: whose fingerprints still match what is about to trade. *Where* the orders go
#: is the venue's account: the one ``venue.credentials`` opens, or a paper book
#: this process keeps when the venue states ``paper`` instead.
ORDER_MODES = ("disabled", "enabled")

#: Ten percent. Past it a sell would fill near nothing, and no market this
#: simulates moves that far against an order that is filled at once.
_PAPER_MAX_SLIPPAGE_BPS: Final = 1000.0
#: Venues a paper run cannot stand in front of. KIS publishes its own
#: rehearsal account, and its cash-equity rules are not what the paper book
#: simulates.
_PAPER_REFUSED_EXCHANGES: Final = frozenset({"kis"})
#: What a document in the earlier paper format is told: ``runtime.orders:
#: "paper"`` and a ``runtime.paper`` block are now a ``venue.paper`` account.
_PAPER_MOVED: Final = (
    "bot config runtime orders is 'disabled' or 'enabled'; a paper account is the "
    "venue's: state runtime.orders 'enabled' and venue.paper ({} for its defaults) "
    "in place of runtime.paper"
)

#: Each strategy still states the instruments it trades under its own
#: ``instruments`` key, read by ``shared_config.strategy_settings``. The
#: top-level ``instruments`` is a different field: the run-level historical
#: registry a dynamic (``instrument_universe``) strategy resolves against in
#: backtest (see ``ohlryn.config._resolve_strategy_instruments``). Live never
#: reads it -- a live run re-resolves its universe from the venue's catalog on
#: every refresh -- but the field lives in the same document, so a live loader
#: that refused it would refuse the document its own backtest half requires.
_TOP_LEVEL_FIELDS = frozenset(
    {
        *_IGNORED_ROOT_FIELDS,
        "workspace",
        "account",
        "venue",
        "cost_model",
        "execution_policy",
        "mark_policy",
        "liquidation_policy",
        "data",
        "runtime",
        "strategies",
        "instruments",
    }
)
#: What a live document may state. It is the live half of ``_TOP_LEVEL_FIELDS``
#: and nothing else: a live document that could restate a strategy or an
#: account would be a second place to write what the backtest verified, which
#: is the one thing splitting the document must not buy.
_LIVE_DOCUMENT_FIELDS = frozenset({"venue", "runtime"})
_VENUE_FIELDS = frozenset(
    {"exchange", "market", "position_mode", "connector", "testnet", "credentials", "paper"}
)
#: One of these pairs has to be stated. Which pair depends on the venue, so
#: this layer checks that a complete one is present rather than which: a
#: connector that wanted different keywords than it got fails to build, and
#: that refusal names the connector.
_CREDENTIAL_PAIRS = (
    ("api_key_env", "secret_key_env"),
    ("app_key_env", "app_secret_env"),
)
_CREDENTIAL_FIELDS = frozenset(
    {
        "api_key_env",
        "secret_key_env",
        "passphrase_env",
        "app_key_env",
        "app_secret_env",
        "account_no_env",
        "hts_id_env",
    }
)
_RUNTIME_FIELDS = frozenset(
    {
        "directory",
        "account_audit_interval_seconds",
        "stream_safety_net_seconds",
        "orders",
        "plugins",
        "safety",
        "notifier",
        "portfolio_limit_orders",
    }
)
_PORTFOLIO_LIMIT_FIELDS = frozenset({"offset_steps_bps", "requote_seconds"})
_PAPER_FIELDS = frozenset({"starting_balance", "maker_fee", "taker_fee", "slippage_bps"})
_PLUGIN_FIELDS = frozenset({"repository", "event_sink", "notifier"})
_SAFETY_FIELDS = frozenset(
    {"account_observation_failure_threshold", "order_command_refusal_threshold"}
)
#: The audit's default cadence. A minute because that is the window a venue
#: counts request weight in, so one audit per window is the most a run can make
#: without its own audits competing for the same budget -- and because the
#: funding attribution this run's residual evidence feeds wants a reading
#: within five minutes either side of a settlement, which a minute clears with
#: room for a refusal or two. Long enough to cost almost nothing, short enough
#: that a liquidation nobody's order caused is seen inside a minute.
_DEFAULT_ACCOUNT_AUDIT_SECONDS: Final = 60.0
#: How often a run with a healthy order stream still asks the venue about what
#: the stream reports: each resting order, the whole open-order book and the
#: balance. The stream is how fills are learned; this is how a missed update
#: or an order someone else placed is caught. Five minutes because every
#: resting order polled every ten seconds is what spent half a shared IP's
#: request budget, and a missed fill five minutes late is a grid level re-laid
#: five minutes late -- a venue-side stop fires on the venue either way.
_DEFAULT_STREAM_SAFETY_NET_SECONDS: Final = 300.0

#: What funding attribution needs: a residual-evidence row within this of a
#: settlement, on *each* side of it. The audit is what writes those rows, which
#: is what makes the audit's cadence a reporting constraint and not only a
#: request-budget one. Mirrors `_MAX_FUNDING_EVIDENCE_DISTANCE` in the trade
#: store; the contract test holds the two together.
_FUNDING_EVIDENCE_WINDOW_SECONDS: Final = 300.0

#: Stand-downs a congested run spends before it stops calling congestion
#: congestion: the one it forgives and the one it counts. The counted one still
#: stands down, so it still suppresses an audit and still belongs in the gap.
#: Mirrors `_RATE_LIMIT_OBSERVATION_GRACE_WINDOWS + 1` in the runner.
_CONGESTION_WINDOWS_SPENT: Final = 2
_CONGESTION_WINDOW_SECONDS: Final = 60.0

#: The longest audit interval the funding evidence window permits once the
#: stand-downs a congested spell can add are taken off; what the schema
#: publishes, and checked below.
_MAX_ACCOUNT_AUDIT_SECONDS: Final = (
    _FUNDING_EVIDENCE_WINDOW_SECONDS - _CONGESTION_WINDOWS_SPENT * _CONGESTION_WINDOW_SECONDS
)

_EXECUTION_FIELDS = frozenset({"event_order", "orders"})
_ORDER_POLICY_FIELDS = frozenset({"order_type", "time_in_force", "timeout_seconds"})


@dataclass(frozen=True, slots=True)
class PaperSettings:
    """How a paper run's book fills what it is sent, and what it starts with."""

    #: The settlement-currency balance the book opens with.
    starting_balance: float
    #: Fractions of notional: ``0.0002`` is 0.02%.
    maker_fee: float
    taker_fee: float
    #: What a market order pays against the price it saw, in basis points.
    slippage_bps: float


@dataclass(frozen=True, slots=True)
class VenueSettings:
    """Which venue this bot reaches, and which environment holds its keys.

    Never the keys themselves. A document that carried a secret would be a
    document nobody can check into anything, and the one field it saved would
    cost the file its whole reason for existing.
    """

    exchange: str
    market: str
    position_mode: str
    connector: str | None
    testnet: bool
    credential_envs: Mapping[str, str]
    #: The paper account this run trades instead of the venue's, when the
    #: document states one; then there are no credentials.
    paper: PaperSettings | None = None


@dataclass(frozen=True, slots=True)
class TelegramSettings:
    """Environment references for the explicitly selected built-in provider."""

    token_env: str
    chat_id_env: str
    server_name_env: str


@dataclass(frozen=True, slots=True)
class PortfolioLimitOrders:
    """How a portfolio rebalance is quoted on a venue that takes no market order.

    Each order is a limit priced through the current price -- above it to
    buy, below it to sell -- so it takes the book the way a market order
    would while never filling worse than its offset. The first quote of an
    instrument in a session is ``offset_steps_bps[0]`` through; one left
    unfilled is withdrawn after ``requote_seconds`` and quoted again from the
    price then, one step wider. The last step is the ceiling: a quote at it
    that does not fill ends the session's attempt, and the next session starts
    again from the first step, for as long as the strategy's start window
    lasts. A quote that would still be resting at the session's close is
    placed at the ceiling straight away, and withdrawn at the close.
    """

    offset_steps_bps: tuple[float, ...] = (10.0, 30.0, 50.0)
    requote_seconds: int = 60

    @property
    def ceiling_bps(self) -> float:
        return self.offset_steps_bps[-1]


@dataclass(frozen=True, slots=True)
class RuntimeSettings:
    """The process: where its durable state lives and how often it audits.

    There is no cadence for decisions here. A live run has no periodic tick:
    every candle close, lead window, order deadline and retry is a timer of
    its own, and prices, fills and operator commands arrive as events. The one
    period a document may state is the account audit, which is a REST cost
    paid against a budget the venue counts.
    """

    directory: Path
    #: How often the account is audited against the venue, for observation.
    #: The audit reports a disagreement; it does not decide an order.
    account_audit_interval_seconds: float
    #: How often what a healthy order stream reports is still checked by REST.
    #: While the stream is down the run polls at ``order_timeout`` and audits
    #: open orders with every account audit instead.
    stream_safety_net_seconds: float
    #: One of :data:`ORDER_MODES`.
    orders: str
    repository: str | None
    event_sink: str | None
    notifier: str | None
    account_observation_failure_threshold: int | None
    order_command_refusal_threshold: int | None
    telegram: TelegramSettings | None = None
    #: ``None`` where the document states none. Whether a venue needs one is
    #: the venue's to say, so the default is applied where the venue is known.
    portfolio_limit_orders: PortfolioLimitOrders | None = None


@dataclass(frozen=True, slots=True)
class LiveOrderPolicy:
    """Uniform primary-order execution chosen by the deployment."""

    order_type: OrderType
    time_in_force: TimeInForce | None
    timeout_seconds: int


def _read_document(path: Path, label: str) -> dict[str, Any]:
    """Parse one JSONC contract document into an object."""

    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise LiveConfigError(f"cannot read {label} {path}: {exc}") from exc
    return _object(parse_jsonc(text), label)


def load_bot_document(path: Path) -> dict[str, Any]:
    """Read one bot document and hold it to the shape both modes read."""

    document = _read_document(path, "bot config")
    unknown = sorted(set(document) - _TOP_LEVEL_FIELDS)
    if unknown:
        raise LiveConfigError(f"unknown bot config field: {unknown[0]}")
    return document


def load_live_document(path: Path) -> dict[str, Any]:
    """Refuse the removed sidecar authoring surface."""

    raise LiveConfigError(
        "a live sidecar is no longer supported; put each strategy's live values "
        "under its live block"
    )


def _load_legacy_deploy_live_document(path: Path) -> dict[str, Any]:
    """Read the deploy manifest's temporary v1 sidecar until Q4.5-C.

    The runtime authoring surface is already closed by ``load_live_document``.
    Deployment planning still needs the old file's runtime and venue metadata
    while its manifest schema is migrated in the next merge-gated phase.
    """

    document = _read_document(path, "deploy live config")
    unknown = sorted(set(document) - _LIVE_DOCUMENT_FIELDS - _IGNORED_ROOT_FIELDS)
    if unknown:
        raise LiveConfigError(f"unknown deploy live config field: {unknown[0]}")
    return document


def require_no_live_blocks(document: Mapping[str, Any]) -> None:
    """Refuse a bot document that states what the live document now owns.

    Stated in both files, ``venue`` and ``runtime`` would need a rule for which
    one wins, and the pair would be free to disagree. There is no such rule
    here: the two documents are read as a union because their fields do not
    overlap, and this is what keeps that true.
    """

    for field in sorted(_LIVE_DOCUMENT_FIELDS):
        if field in document:
            raise LiveConfigError(
                f"bot config must not state {field} when a live config is given: "
                "the live config owns it"
            )


#: What the account permits, which is not a strategy's to choose. Cross margin
#: pools one account's collateral, so which policy is in force is a property of
#: the account and is stated once, in the block named after it.
_MARGIN_POLICIES = ("cash", "cross", "isolated")


@dataclass(frozen=True, slots=True)
class AccountSettings:
    """What the venue must be set to before this bot may trade."""

    margin_policy: str
    max_leverage: float | None


def read_account(document: Mapping[str, Any]) -> AccountSettings:
    """The account's own margin policy, read where the backtest reads it.

    Both modes take it from the same field, so a simulation cannot resolve one
    policy while the deployment sets the venue to another. What each strategy
    runs *at* is its own ``custom_leverage``; what the account permits is here.
    """

    account = document.get("account")
    if not isinstance(account, Mapping):
        raise LiveConfigError("bot config requires an account")
    margin = account.get("margin")
    if not isinstance(margin, Mapping):
        raise LiveConfigError("bot config requires account.margin")
    policy = margin.get("policy")
    if policy not in _MARGIN_POLICIES:
        raise LiveConfigError(f"account.margin.policy must be one of {list(_MARGIN_POLICIES)}")
    stated = margin.get("max_leverage")
    if stated is None:
        return AccountSettings(margin_policy=policy, max_leverage=None)
    if type(stated) is bool or not isinstance(stated, (int, float)) or not stated > 0:
        raise LiveConfigError("account.margin.max_leverage must be a number above zero")
    return AccountSettings(margin_policy=policy, max_leverage=float(stated))


def read_venue(document: Mapping[str, Any]) -> VenueSettings:
    """What this bot trades on. Required, because a live run has to reach one."""

    venue = _object(document.get("venue"), "bot config venue")
    _closed(venue, _VENUE_FIELDS, "bot config venue")
    exchange = _text(venue.get("exchange"), "bot config venue exchange")
    testnet = venue.get("testnet", False)
    if type(testnet) is not bool:
        raise LiveConfigError("bot config venue testnet must be true or false")
    paper: PaperSettings | None = None
    if "paper" in venue:
        # A paper account in place of the venue's. Refused beside keys rather
        # than one of them ignored: a key named here would be read by nothing,
        # and the one document that must never be mistaken for a funded
        # account is the one that looks most like it.
        if "credentials" in venue:
            raise LiveConfigError(
                "bot config venue states both credentials and paper; a run trades one "
                "account: drop paper to trade the account the keys open, or credentials "
                "to trade a paper book"
            )
        if testnet:
            raise LiveConfigError(
                "a paper account decides on the venue's live market; drop venue.testnet, "
                "which would feed it a rehearsal market instead"
            )
        if _order_mode(document) != "enabled":
            raise LiveConfigError(
                "a paper account is traded by a run that sends orders; state "
                "runtime.orders 'enabled', or drop venue.paper"
            )
        paper = _read_paper(document, venue["paper"], exchange)
        credentials: dict[str, Any] = {}
    else:
        credentials = _object(venue.get("credentials"), "bot config venue credentials")
        _closed(credentials, _CREDENTIAL_FIELDS, "bot config venue credentials")
        if not any(all(name in credentials for name in pair) for pair in _CREDENTIAL_PAIRS):
            wanted = " or ".join(" + ".join(pair) for pair in _CREDENTIAL_PAIRS)
            raise LiveConfigError(f"bot config venue credentials requires {wanted}")
    return VenueSettings(
        exchange=exchange,
        market=_text(venue.get("market"), "bot config venue market"),
        position_mode=_text(venue.get("position_mode"), "bot config venue position_mode"),
        connector=(
            None
            if venue.get("connector") is None
            else _plugin_reference(venue["connector"], "bot config venue connector")
        ),
        testnet=testnet,
        credential_envs={
            name: _env_name(credentials[name], f"bot config venue credentials {name}")
            for name in sorted(credentials)
        },
        paper=paper,
    )


def read_runtime(
    document: Mapping[str, Any],
    root: Path,
    override: Path | None = None,
) -> RuntimeSettings:
    """Where this process keeps what it must not lose, and how often it audits."""

    runtime = _object(document.get("runtime"), "bot config runtime")
    if "paper" in runtime:
        # Where an earlier format put it. Named rather than refused as an
        # unknown field, so the document says where the paper account went.
        raise LiveConfigError(_PAPER_MOVED)
    if "tick_interval_seconds" in runtime:
        # Named rather than refused as an unknown field, so a document from
        # before the periodic tick was removed says what to do.
        raise LiveConfigError(
            "bot config runtime tick_interval_seconds is no longer supported: a live run "
            "has no periodic tick, so drop the field"
        )
    _closed(runtime, _RUNTIME_FIELDS, "bot config runtime")
    if "directory" not in runtime:
        raise LiveConfigError("bot config runtime requires directory")
    directory = (
        override.resolve()
        if override is not None
        else _resolve(root, _text(runtime["directory"], "bot config runtime directory"))
    )
    audit = runtime.get("account_audit_interval_seconds", _DEFAULT_ACCOUNT_AUDIT_SECONDS)
    if type(audit) is bool or not isinstance(audit, (int, float)) or audit <= 0:
        raise LiveConfigError(
            "bot config runtime account_audit_interval_seconds must be a positive number"
        )
    safety_net = runtime.get("stream_safety_net_seconds", _DEFAULT_STREAM_SAFETY_NET_SECONDS)
    if type(safety_net) is bool or not isinstance(safety_net, (int, float)) or safety_net <= 0:
        raise LiveConfigError(
            "bot config runtime stream_safety_net_seconds must be a positive number"
        )
    # The audit is on a timer of its own, so the widest gap between two
    # evidence rows is the interval plus the stand-downs a congested spell
    # costs. Named when it does not fit.
    widest_gap = audit + _CONGESTION_WINDOWS_SPENT * _CONGESTION_WINDOW_SECONDS
    if widest_gap > _FUNDING_EVIDENCE_WINDOW_SECONDS:
        allowed = _FUNDING_EVIDENCE_WINDOW_SECONDS - _CONGESTION_WINDOWS_SPENT * (
            _CONGESTION_WINDOW_SECONDS
        )
        raise LiveConfigError(
            f"bot config runtime account_audit_interval_seconds {audit:g}s is too long: "
            f"through a congested spell it can leave {widest_gap:g}s between the evidence "
            "rows that say which trade a funding fee belongs to, and anything past "
            f"{_FUNDING_EVIDENCE_WINDOW_SECONDS:g}s leaves settlements with no evidence near "
            "them, so their fees are recorded against no trade and this run's reported cost "
            f"is quietly short by them. Use at most {allowed:g}s"
        )
    mode = _order_mode(document)
    plugins = _object(runtime.get("plugins", {}), "bot config runtime plugins")
    _closed(plugins, _PLUGIN_FIELDS, "bot config runtime plugins")
    safety = _object(runtime.get("safety", {}), "bot config runtime safety")
    _closed(safety, _SAFETY_FIELDS, "bot config runtime safety")
    telegram = _read_notifier(runtime, plugins)
    return RuntimeSettings(
        telegram=telegram,
        portfolio_limit_orders=_portfolio_limit_orders(runtime),
        directory=directory,
        account_audit_interval_seconds=float(audit),
        stream_safety_net_seconds=float(safety_net),
        orders=mode,
        repository=_optional_reference(plugins, "repository"),
        event_sink=_optional_reference(plugins, "event_sink"),
        notifier=_optional_reference(plugins, "notifier"),
        account_observation_failure_threshold=_optional_positive_integer(
            safety, "account_observation_failure_threshold"
        ),
        order_command_refusal_threshold=_optional_positive_integer(
            safety, "order_command_refusal_threshold"
        ),
    )


def _portfolio_limit_orders(runtime: Mapping[str, Any]) -> PortfolioLimitOrders | None:
    if "portfolio_limit_orders" not in runtime:
        return None
    label = "bot config runtime portfolio_limit_orders"
    stated = _object(runtime["portfolio_limit_orders"], label)
    _closed(stated, _PORTFOLIO_LIMIT_FIELDS, label)
    default = PortfolioLimitOrders()
    steps = stated.get("offset_steps_bps", list(default.offset_steps_bps))
    # Widening, and under 100%: a sell priced at or below zero is not an order.
    if (
        not isinstance(steps, list)
        or not steps
        or any(
            type(step) is bool
            or not isinstance(step, (int, float))
            or not math.isfinite(step)
            or not 0 < step < 10_000
            for step in steps
        )
        or any(later <= earlier for earlier, later in itertools.pairwise(steps))
    ):
        raise LiveConfigError(
            f"{label} offset_steps_bps must be a non-empty list of increasing numbers "
            "above 0 and below 10000"
        )
    seconds = stated.get("requote_seconds", default.requote_seconds)
    if type(seconds) is not int or seconds < 1:
        raise LiveConfigError(f"{label} requote_seconds must be a positive integer")
    return PortfolioLimitOrders(
        offset_steps_bps=tuple(float(step) for step in steps), requote_seconds=seconds
    )


def _order_mode(document: Mapping[str, Any]) -> str:
    """The order mode a document states, read where both its readers need it."""

    runtime = document.get("runtime")
    if not isinstance(runtime, Mapping):
        # Refused by `read_runtime`, which is the reader that owns the block.
        return "disabled"
    # Stated as the value itself. An object holding one field said the same
    # thing in more characters, and every reader had to learn the wrapper
    # before they could read the switch.
    mode = runtime.get("orders", "disabled")
    if mode == "paper":
        raise LiveConfigError(_PAPER_MOVED)
    if mode not in ORDER_MODES:
        raise LiveConfigError(f"bot config runtime orders must be one of {list(ORDER_MODES)}")
    return mode


def _read_paper(document: Mapping[str, Any], value: object, exchange: str) -> PaperSettings:
    """How the paper account fills: what it states, else what the backtest assumed.

    A paper run is the live path checked under the backtest's own assumptions,
    so what it leaves unstated is the backtest's: the starting cash in
    ``account.initial_cash``, and the commission and slippage in ``cost_model``.
    The backtest charges one commission whether a fill made or took liquidity,
    so it is both the maker and the taker fee here.
    """

    stated = _object(value, "bot config venue paper")
    _closed(stated, _PAPER_FIELDS, "bot config venue paper")
    if exchange in _PAPER_REFUSED_EXCHANGES:
        raise LiveConfigError(
            f"venue.paper does not simulate {exchange!r}; use the venue's own rehearsal "
            "account through venue.testnet instead"
        )
    fees = [
        _fraction(stated[name], f"bot config venue paper {name}")
        if name in stated
        else _fraction(
            _backtest_cost(document, "commission", name),
            f"bot config cost_model commission (venue.paper {name})",
        )
        for name in ("maker_fee", "taker_fee")
    ]
    if "starting_balance" in stated:
        balance = stated["starting_balance"]
        label = "bot config venue paper starting_balance"
    else:
        # The backtest's own starting cash, so a paper run opens where the run
        # that verified it opened rather than at a number nobody chose.
        account = document.get("account")
        balance = account.get("initial_cash") if isinstance(account, Mapping) else None
        label = "bot config venue paper starting_balance (or account.initial_cash)"
    if type(balance) is bool or not isinstance(balance, (int, float)) or not balance > 0:
        raise LiveConfigError(f"{label} must be a number above zero")
    slippage = (
        stated["slippage_bps"]
        if "slippage_bps" in stated
        else _backtest_cost(document, "slippage", "slippage_bps") * 10_000
    )
    if (
        type(slippage) is bool
        or not isinstance(slippage, (int, float))
        or not 0 <= slippage < _PAPER_MAX_SLIPPAGE_BPS
    ):
        raise LiveConfigError(
            "bot config venue paper slippage_bps must be from 0 up to "
            f"{_PAPER_MAX_SLIPPAGE_BPS:g} (basis points)"
        )
    return PaperSettings(
        starting_balance=float(balance),
        maker_fee=fees[0],
        taker_fee=fees[1],
        slippage_bps=float(slippage),
    )


def _backtest_cost(document: Mapping[str, Any], component: str, field: str) -> float:
    """The rate the strategies' backtests charged for ``component``.

    Each strategy may carry its own ``cost_model`` over the document's, but
    the paper account is one for the whole run and cannot tell whose order a
    fill is. Where they differ it charges the highest, so no strategy's paper
    result is better than its own backtest assumed.
    """

    default = document.get("cost_model")
    strategies = document.get("strategies")
    declared = [
        strategy.get("cost_model", default) if isinstance(strategy, Mapping) else default
        for strategy in (strategies if isinstance(strategies, list) else [])
    ] or [default]
    rates: list[float] = []
    for model in declared:
        if model is None:
            raise LiveConfigError(
                f"bot config venue paper {field} is not stated and no cost_model says it"
            )
        try:
            part = getattr(_coerce_cost_model(model, "cost_model"), component)
        except SpecValidationError as exc:
            raise LiveConfigError(f"bot config cost_model: {exc}") from exc
        # A disabled component carries rate zero; the spec refuses anything else.
        rates.append(float(part.rate))
    return max(rates)


def _fraction(value: object, label: str) -> float:
    if type(value) is bool or not isinstance(value, (int, float)) or not 0 <= value < 0.01:
        raise LiveConfigError(
            f"{label} must be a fraction of notional from 0 up to 0.01 (0.0005 is 0.05%)"
        )
    return float(value)


def _read_notifier(
    runtime: Mapping[str, Any], plugins: Mapping[str, Any]
) -> TelegramSettings | None:
    if "notifier" not in runtime:
        return None
    settings = _object(runtime["notifier"], "bot config runtime notifier")
    fields = {"type", "token_env", "chat_id_env", "server_name_env"}
    _closed(settings, frozenset(fields), "bot config runtime notifier")
    if settings.get("type") != "telegram":
        raise LiveConfigError("bot config runtime notifier type must be telegram")
    if plugins.get("notifier") is not None:
        raise LiveConfigError("choose runtime.notifier or runtime.plugins.notifier, not both")
    envs = {}
    for field in ("token_env", "chat_id_env", "server_name_env"):
        value = settings.get(field)
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
            raise LiveConfigError(
                f"bot config runtime notifier {field} must be an environment variable name"
            )
        envs[field] = value
    return TelegramSettings(**envs)


def read_execution_policy(document: Mapping[str, Any]) -> LiveOrderPolicy | None:
    """Read the optional primary-order policy without inventing a fallback."""

    return _read_execution_policy(
        document.get("execution_policy", {}),
        label="bot config execution_policy",
        require_orders=False,
    )


def read_strategy_execution_policy(
    entry: Mapping[str, Any],
    default: LiveOrderPolicy | None,
    *,
    strategy_id: str,
) -> LiveOrderPolicy | None:
    """Resolve one strategy's override over the bot default."""

    live = entry.get("live", {})
    if not isinstance(live, Mapping):
        raise LiveConfigError(f"strategy {strategy_id!r} live must be an object")
    if "execution_policy" not in live:
        return default
    return _read_execution_policy(
        live["execution_policy"],
        label=f"strategy {strategy_id!r} live execution_policy",
        require_orders=True,
    )


def _read_execution_policy(
    value: object,
    *,
    label: str,
    require_orders: bool,
) -> LiveOrderPolicy | None:
    execution = _object(value, label)
    _closed(execution, _EXECUTION_FIELDS, label)
    event_order = execution.get("event_order")
    if event_order is not None and event_order != EVENT_ORDER:
        raise LiveConfigError(f"{label} event_order must be {EVENT_ORDER}")
    stated = execution.get("orders")
    if stated is None:
        if require_orders:
            raise LiveConfigError(f"{label} requires orders")
        return None
    policy_label = f"{label} orders"
    policy = _object(stated, policy_label)
    _closed(policy, _ORDER_POLICY_FIELDS, policy_label)
    raw_type = policy.get("order_type")
    if type(raw_type) is not str:
        raise LiveConfigError(f"{policy_label} order_type must be MARKET or LIMIT")
    try:
        order_type = OrderType(raw_type.upper())
    except ValueError as exc:
        raise LiveConfigError(f"{policy_label} order_type must be MARKET or LIMIT") from exc
    if order_type not in {OrderType.MARKET, OrderType.LIMIT}:
        raise LiveConfigError(f"{policy_label} order_type must be MARKET or LIMIT")
    raw_tif = policy.get("time_in_force")
    if order_type is OrderType.LIMIT:
        if type(raw_tif) is not str:
            raise LiveConfigError(f"{label} LIMIT orders require time_in_force")
        try:
            time_in_force = TimeInForce(raw_tif.upper())
        except ValueError as exc:
            raise LiveConfigError(f"{policy_label} has unknown time_in_force {raw_tif!r}") from exc
    else:
        if raw_tif is not None:
            raise LiveConfigError(f"{label} MARKET orders must not state time_in_force")
        time_in_force = None
    timeout = policy.get("timeout_seconds")
    if type(timeout) is not int or timeout < 1:
        raise LiveConfigError(f"{policy_label} timeout_seconds must be a positive integer")
    return LiveOrderPolicy(
        order_type=order_type,
        time_in_force=time_in_force,
        timeout_seconds=timeout,
    )


def _optional_reference(plugins: Mapping[str, Any], name: str) -> str | None:
    if plugins.get(name) is None:
        return None
    return _plugin_reference(plugins[name], f"bot config runtime plugins {name}")


def _optional_positive_integer(values: Mapping[str, Any], name: str) -> int | None:
    value = values.get(name)
    if value is None:
        return None
    if type(value) is not int or value < 1:
        raise LiveConfigError(f"bot config runtime safety {name} must be a positive integer")
    return value


def _resolve(root: Path, declared: str) -> Path:
    candidate = Path(declared)
    return candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()


def _object(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise LiveConfigError(f"{label} must be an object")
    return value


def _closed(document: Mapping[str, object], allowed: frozenset[str], label: str) -> None:
    unknown = sorted(set(document) - allowed)
    if unknown:
        raise LiveConfigError(f"unknown {label} field: {unknown[0]}")


def _text(value: object, label: str) -> str:
    if type(value) is not str or not value.strip():
        raise LiveConfigError(f"{label} must be a non-empty string")
    return value


def _env_name(value: object, label: str) -> str:
    name = _text(value, label)
    if not name.replace("_", "").isalnum() or name[0].isdigit():
        raise LiveConfigError(f"{label} must name an environment variable")
    return name


def _plugin_reference(value: object, label: str) -> str:
    reference = _text(value, label)
    module, separator, attribute = reference.partition(":")
    if not separator or not module.strip() or not attribute.strip():
        raise LiveConfigError(f"{label} must be spelled 'module.path:attribute', not {reference!r}")
    return reference


__all__ = [
    "EVENT_ORDER",
    "ORDER_MODES",
    "AccountSettings",
    "PaperSettings",
    "PortfolioLimitOrders",
    "RuntimeSettings",
    "LiveOrderPolicy",
    "VenueSettings",
    "load_bot_document",
    "load_live_document",
    "read_account",
    "read_runtime",
    "read_execution_policy",
    "read_strategy_execution_policy",
    "read_venue",
    "require_no_live_blocks",
]

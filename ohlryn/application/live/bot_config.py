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
directory and a tick interval are the process, and a simulation has neither, so
they sit in ``runtime`` -- named for what they are rather than for who reads
them.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from ohlryn.application.live.errors import LiveConfigError

# One document, one rule for the fields it may carry and ignore -- read here for
# the live half and by ``load_backtest_spec`` for the backtest half.
from ohlryn.config import _IGNORED_ROOT_FIELDS, parse_jsonc
from ohlryn.live import TimeInForce
from ohlryn.models.trade import OrderType

EVENT_ORDER = "candle_event_order_v1"

#: The three order modes. ``disabled`` is not a default a caller may drift out
#: of by editing one field: opening writes needs this *and* a verified run whose
#: fingerprints still match what is about to trade. ``paper`` passes the same
#: gate and writes to a book this process keeps instead of to the venue.
ORDER_MODES = ("disabled", "paper", "enabled")

#: What each venue charges a regular account, as fractions of notional, for a
#: paper run that states no fee of its own. The base tier, because that is
#: what an account starts at and a simulation should not assume a discount.
#: Binance USDⓈ-M VIP 0 (https://www.binance.com/en/fee/futureFee) and Bybit
#: perpetual non-VIP (https://www.bybit.com/en/help-center/article/Trading-Fee-Structure).
PAPER_DEFAULT_FEES: Final = {
    "binance": (0.0002, 0.0005),
    "bybit": (0.0002, 0.00055),
}
#: Price impact a paper market order pays against the price it saw, in basis
#: points. A real market order crosses the spread and walks the book; filling
#: one at the very price that was read would make every paper result a little
#: better than any account could reach.
PAPER_DEFAULT_SLIPPAGE_BPS: Final = 2.0
#: Ten percent. Past it a sell would fill near nothing, and no market this
#: simulates moves that far against an order that is filled at once.
_PAPER_MAX_SLIPPAGE_BPS: Final = 1000.0
#: Venues a paper run cannot stand in front of. KIS publishes its own
#: rehearsal account, and its cash-equity rules are not what the paper book
#: simulates.
_PAPER_REFUSED_EXCHANGES: Final = frozenset({"kis"})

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
    {"exchange", "market", "position_mode", "connector", "testnet", "credentials"}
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
        "tick_interval_seconds",
        "account_audit_interval_seconds",
        "stream_safety_net_seconds",
        "orders",
        "paper",
        "plugins",
        "safety",
        "notifier",
    }
)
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

#: The longest audit interval any tick interval could permit -- the limit as
#: the tick approaches zero, which is what the schema publishes. The real bound
#: is joint and is checked below, because the audit fires on the first tick at
#: or past its deadline rather than on a timer, so a slower tick buys a longer
#: gap for the same stated interval.
_MAX_ACCOUNT_AUDIT_SECONDS: Final = (
    _FUNDING_EVIDENCE_WINDOW_SECONDS - _CONGESTION_WINDOWS_SPENT * _CONGESTION_WINDOW_SECONDS
)

_EXECUTION_FIELDS = frozenset({"event_order", "orders"})
_ORDER_POLICY_FIELDS = frozenset({"order_type", "time_in_force", "timeout_seconds"})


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


@dataclass(frozen=True, slots=True)
class TelegramSettings:
    """Environment references for the explicitly selected built-in provider."""

    token_env: str
    chat_id_env: str
    server_name_env: str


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
class RuntimeSettings:
    """The process: where its durable state lives and how often it wakes."""

    directory: Path
    tick_interval_seconds: float
    #: How often the account is audited against the venue. Separate from the
    #: tick because they answer different questions: the tick is a clock a
    #: candle close and an order deadline need, and the audit is a REST cost
    #: paid against a budget the venue counts. Tying them made the cheap thing
    #: set the price of the expensive one.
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
    #: How the paper book fills, present exactly when ``orders`` is ``paper``.
    paper: PaperSettings | None = None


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
    if _order_mode(document) == "paper":
        # Refused rather than ignored. A paper run reaches the venue without
        # keys, so a key named here would be read by nothing -- and the one
        # document that must never be mistaken for a funded account is the
        # one that looks most like it.
        if "credentials" in venue:
            raise LiveConfigError(
                "a paper run reaches the venue without keys; drop venue.credentials, "
                "or state runtime.orders 'enabled' to trade the account they open"
            )
        if testnet:
            raise LiveConfigError(
                "a paper run decides on the venue's live market; drop venue.testnet, "
                "which would feed it a rehearsal market instead"
            )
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
    )


def read_runtime(
    document: Mapping[str, Any],
    root: Path,
    override: Path | None = None,
) -> RuntimeSettings:
    """Where this process keeps what it must not lose, and how often it wakes."""

    runtime = _object(document.get("runtime"), "bot config runtime")
    _closed(runtime, _RUNTIME_FIELDS, "bot config runtime")
    if "directory" not in runtime:
        raise LiveConfigError("bot config runtime requires directory")
    directory = (
        override.resolve()
        if override is not None
        else _resolve(root, _text(runtime["directory"], "bot config runtime directory"))
    )
    interval = runtime.get("tick_interval_seconds", 5)
    if type(interval) is bool or not isinstance(interval, (int, float)) or interval <= 0:
        raise LiveConfigError("bot config runtime tick_interval_seconds must be a positive number")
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
    # Both knobs set the widest gap between two evidence rows, so both are named
    # when it does not fit. The audit is not on a timer: it fires on the first
    # tick at or past each deadline, so every attempt it takes to get through
    # costs up to one more tick on top of the interval and the stand-downs.
    attempts = _CONGESTION_WINDOWS_SPENT + 1
    widest_gap = (
        audit + _CONGESTION_WINDOWS_SPENT * _CONGESTION_WINDOW_SECONDS + attempts * interval
    )
    if widest_gap > _FUNDING_EVIDENCE_WINDOW_SECONDS:
        allowed = (
            _FUNDING_EVIDENCE_WINDOW_SECONDS
            - _CONGESTION_WINDOWS_SPENT * _CONGESTION_WINDOW_SECONDS
            - attempts * interval
        )
        raise LiveConfigError(
            f"bot config runtime account_audit_interval_seconds {audit:g}s is too long beside a "
            f"tick of {interval:g}s: through a congested spell those two can leave "
            f"{widest_gap:g}s between the evidence rows that say which trade a funding fee "
            f"belongs to, and anything past {_FUNDING_EVIDENCE_WINDOW_SECONDS:g}s leaves "
            "settlements with no evidence near them, so their fees are recorded against no "
            f"trade and this run's reported cost is quietly short by them. Use at most "
            f"{allowed:g}s, or shorten the tick"
        )
    mode = _order_mode(document)
    paper = _read_paper(document, runtime, mode)
    plugins = _object(runtime.get("plugins", {}), "bot config runtime plugins")
    _closed(plugins, _PLUGIN_FIELDS, "bot config runtime plugins")
    safety = _object(runtime.get("safety", {}), "bot config runtime safety")
    _closed(safety, _SAFETY_FIELDS, "bot config runtime safety")
    telegram = _read_notifier(runtime, plugins)
    return RuntimeSettings(
        telegram=telegram,
        directory=directory,
        tick_interval_seconds=float(interval),
        account_audit_interval_seconds=float(audit),
        stream_safety_net_seconds=float(safety_net),
        orders=mode,
        paper=paper,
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
    if mode not in ORDER_MODES:
        raise LiveConfigError(f"bot config runtime orders must be one of {list(ORDER_MODES)}")
    return mode


def _read_paper(
    document: Mapping[str, Any], runtime: Mapping[str, Any], mode: str
) -> PaperSettings | None:
    """How the paper book fills, with what each venue charges where nothing is stated.

    A block on a run that is not paper is refused: a starting balance nobody
    reads looks like a statement about the account the run trades.
    """

    if mode != "paper":
        if "paper" in runtime:
            raise LiveConfigError("bot config runtime paper applies only to runtime.orders 'paper'")
        return None
    stated = _object(runtime.get("paper", {}), "bot config runtime paper")
    _closed(stated, _PAPER_FIELDS, "bot config runtime paper")
    venue = document.get("venue")
    exchange = venue.get("exchange") if isinstance(venue, Mapping) else None
    if exchange in _PAPER_REFUSED_EXCHANGES:
        raise LiveConfigError(
            f"runtime.orders 'paper' does not simulate {exchange!r}; use the venue's own "
            "rehearsal account through venue.testnet instead"
        )
    defaults = PAPER_DEFAULT_FEES.get(exchange) if isinstance(exchange, str) else None
    fees = []
    for index, name in enumerate(("maker_fee", "taker_fee")):
        if name in stated:
            fees.append(_fraction(stated[name], f"bot config runtime paper {name}"))
        elif defaults is not None:
            fees.append(defaults[index])
        else:
            raise LiveConfigError(
                f"bot config runtime paper requires {name}: no default is known for "
                f"exchange {exchange!r}"
            )
    if "starting_balance" in stated:
        balance = stated["starting_balance"]
        label = "bot config runtime paper starting_balance"
    else:
        # The backtest's own starting cash, so a paper run opens where the run
        # that verified it opened rather than at a number nobody chose.
        account = document.get("account")
        balance = account.get("initial_cash") if isinstance(account, Mapping) else None
        label = "bot config runtime paper starting_balance (or account.initial_cash)"
    if type(balance) is bool or not isinstance(balance, (int, float)) or not balance > 0:
        raise LiveConfigError(f"{label} must be a number above zero")
    slippage = stated.get("slippage_bps", PAPER_DEFAULT_SLIPPAGE_BPS)
    if (
        type(slippage) is bool
        or not isinstance(slippage, (int, float))
        or not 0 <= slippage < _PAPER_MAX_SLIPPAGE_BPS
    ):
        raise LiveConfigError(
            "bot config runtime paper slippage_bps must be from 0 up to "
            f"{_PAPER_MAX_SLIPPAGE_BPS:g} (basis points)"
        )
    return PaperSettings(
        starting_balance=float(balance),
        maker_fee=fees[0],
        taker_fee=fees[1],
        slippage_bps=float(slippage),
    )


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
    "PAPER_DEFAULT_FEES",
    "PAPER_DEFAULT_SLIPPAGE_BPS",
    "AccountSettings",
    "PaperSettings",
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

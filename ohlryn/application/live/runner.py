"""The live process: what it opens, in what order, and how it puts it back.

One object owns the whole lifecycle, and it owns it as a stack. Every resource
is pushed onto an :class:`~contextlib.AsyncExitStack` *before* it is used, so a
failure halfway through startup unwinds exactly what was acquired, in reverse,
without a shutdown path that has to guess which attributes exist yet. The same
stack unwinds a normal stop and a signal, so there is one teardown rather than
three that drift apart.

There is no periodic tick. Everything with a moment of its own -- a candle
closing, a lead window opening, an order's deadline, a refused entry's retry,
the account audit -- is a timer, and everything without one -- a pushed price,
a fill, an operator's command, the safety latch closing -- is an event. All of
them go through one serial queue (`schedule.py`), most urgent first, so no two
of them touch the coordinator or the ledger at once. A strategy that raises
loses that turn and nothing else -- one strategy's bad afternoon is not a
reason to stop managing another's orders.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import signal
import time
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Hashable,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import Enum
from fractions import Fraction
from pathlib import Path
from typing import Any, Protocol, cast

import pandas as pd

from ohlryn.application.accounts import AccountLock, account_fingerprint_of
from ohlryn.application.live.composition import LiveComposition, compose_live_run
from ohlryn.application.live.config import (
    LIVE_RUN_READY_LINE,
    MANUAL_OWNER,
    MEMORY_DIAGNOSTICS_ENV,
    UNOWNED_VENUE_ORDERS_MARK,
    load_live_run_config,
)
from ohlryn.application.live.control import ControlStore
from ohlryn.application.live.control_runner import (
    CommandOwner,
    ControlRejection,
    ManualInstruments,
    ManualOwner,
    OperatorControl,
)
from ohlryn.application.live.cost_ledger import LiveCostLedger
from ohlryn.application.live.decrease_admission import StrategyDecreaseAdmission
from ohlryn.application.live.doctor import describe
from ohlryn.application.live.driver import CANDLE_CLOSE_GRACE
from ohlryn.application.live.entry_blocks import EntryBlockRejection, EntryBlocks, parse_moment
from ohlryn.application.live.errors import (
    LiveApplicationError,
    LiveConfigError,
    LivePluginError,
    LiveVenueError,
    SafetyControlError,
)
from ohlryn.application.live.grid_state import prepared_grid_intent, retired_grid_cancellations
from ohlryn.application.live.handler import (
    CancelOrder,
    LeadingHandler,
    LiveContext,
    LiveHandler,
    LiveOrderBook,
    OrderCommand,
    PortfolioHandler,
    ProtectingHandler,
    SubmitOrder,
)
from ohlryn.application.live.health import (
    SETTLING_GRACE,
    Observation,
    PriceHealth,
    RuntimeHealth,
)
from ohlryn.application.live.leverage import LeverageAdmission, LeverageAdmissionError
from ohlryn.application.live.manual_attribution import placed_by_ohlryn, placed_by_the_venue
from ohlryn.application.live.manual_exits import AttachedExit, ExitRejection, ManualExits
from ohlryn.application.live.manual_market import ManualMarket
from ohlryn.application.live.manual_risk import ManualRiskRecorder, cause_of, stop_risk
from ohlryn.application.live.monitoring import (
    MonitorStrategy,
    RuntimeMonitorRecorder,
    RuntimeMonitorSnapshot,
    not_recorded,
)
from ohlryn.application.live.notify import (
    ALERT_OWNED,
    REPEAT_KEY,
    EventNotifier,
    Notifier,
    SilentNotifier,
    announce,
    as_notifier,
    drain,
)
from ohlryn.application.live.observation import (
    Availability,
    ObservationValue,
    ProcessStatus,
    RunCounters,
    RuntimeObservationReader,
    RuntimeObservationRecorder,
    stop_protection_of,
)
from ohlryn.application.live.operator_observation import json_value
from ohlryn.application.live.order_recovery import (
    OrderRecovery,
    recover_managed_order,
    terminal_and_projected,
)
from ohlryn.application.live.persistence import (
    FileExecutionRepository,
    JsonlEventSink,
    RuntimeDirectory,
)
from ohlryn.application.live.plugins import call_plugin, plugin_path
from ohlryn.application.live.portfolio_margin import AccountSubmission, NetMargin, opposing_owners
from ohlryn.application.live.position_ledger import (
    NET_TOLERANCE,
    RECENT_FILL_GRACE,
    LedgerFedSink,
    LivePositionLedger,
)
from ohlryn.application.live.runtime_logs import configure_runtime_logging
from ohlryn.application.live.safety import (
    UNINITIALIZED_INCIDENT_ID,
    LedgerSafetyRepository,
    SafetyStatus,
    SafetyTransitionError,
)
from ohlryn.application.live.schedule import LiveScheduler, Priority, Run
from ohlryn.application.live.streams import (
    MarkPriceCache,
    StreamedFills,
    StreamedPrices,
    market_stream_binding,
    order_stream_binding,
)
from ohlryn.application.live.trace_logs import TraceLogHealth, record_runtime_trace
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.live import (
    CONDITIONAL_ORDER_TYPES,
    AmbiguousOrderSubmission,
    Clock,
    DuplicateOrderError,
    EventSink,
    ExchangeOrder,
    ExchangePosition,
    ExchangePositionDirection,
    ExchangeRateLimited,
    ExecutionEvent,
    ExecutionEventKind,
    ExecutionOrderRole,
    ExecutionOrderSnapshot,
    ExecutionPolicy,
    ExecutionRepository,
    ExecutionStatus,
    IExchange,
    InstrumentSymbols,
    InvalidClientOrderIdentity,
    LiveExecutionCoordinator,
    MarginMode,
    MarkPrice,
    OrderIntent,
    OrderSide,
    OrderStatus,
    PositionReconciliationKind,
    StrategyRisk,
    SystemClock,
    UnsupportedOperation,
)
from ohlryn.live._order_identity import is_compact_grid_order_id
from ohlryn.live._quantity import quantity_difference, quantity_total
from ohlryn.live.errors import HistoryBudgetDeferred, HistoryReadDeferred, LiveError
from ohlryn.live.exchange.declarations import VenueDeclarations
from ohlryn.live.instruments import LINEAR_PERPETUAL_ID, STOCK_TICKER_ID
from ohlryn.live.trace import (
    TraceStage,
    trace_active,
    trace_current,
    trace_key,
    trace_span,
    traced,
)
from ohlryn.models.trade import OrderType, PositionEffect, Trade
from ohlryn.strategy.portfolio import PortfolioTargetError

logger = logging.getLogger("ohlryn.live")

#: How many unowned orders one alert names before it only counts the rest.
EXTERNAL_ORDERS_SHOWN = 20

#: Set by the deployment launcher (``ohlryn.deployment._host``) when it started
#: a release whose layers no longer match their record.
_INTEGRITY_WARNING_ENV = "OHLRYN_RUNTIME_INTEGRITY_WARNING"

#: How long the account observation stands down after the venue refuses it for
#: asking too often. A venue counts request weight in one-minute windows and
#: resets them on the minute, so a run that was refused has already spent the
#: window it was refused in; a minute is what it takes for the next attempt to
#: be asked of a fresh budget rather than of the same exhausted one. Asking
#: again on the next tick would cost a refusal to learn what this one already
#: said.
_RATE_LIMIT_OBSERVATION_STAND_DOWN: float = 60.0


#: How many successive stand-downs are still read as a busy minute. One: the
#: refusal that follows a whole window of this run not asking at all was not
#: drawn by this run's cadence, and an excuse with no ceiling is how an IP ban
#: -- which a venue reports with the same code as congestion, and which lasts
#: hours rather than seconds -- would keep an unaudited run trading forever.
#: Past this, a refusal counts as the failed observation it has become, and
#: the operator's own `account_observation_failure_threshold` decides the rest.
_RATE_LIMIT_OBSERVATION_GRACE_WINDOWS: int = 1

#: The least time between two audits forced by a reconnect. A socket that
#: reopens faster than this is flapping rather than recovering, and auditing
#: every one of its reconnections would put the run back on the per-tick REST
#: it just stopped making -- in the minutes when the venue is least likely to
#: want it. Normal audits are a minute apart, so this is never in a real
#: reconnection's way; what a flap loses is the promptness of its audit, not
#: the coverage, because the next one covers the same gap.
_MIN_SECONDS_BETWEEN_FORCED_AUDITS: float = 10.0

#: How often the screen's balance is read while the order stream is not
#: healthy -- the monitor's own default.
_MONITOR_ACCOUNT_INTERVAL = timedelta(minutes=1)

_RATE_LIMIT_OBSERVATION_STAND_DOWN_DELTA = timedelta(seconds=_RATE_LIMIT_OBSERVATION_STAND_DOWN)

#: How often the run sweeps its own schedule: says it is alive, and looks for a
#: moment it should have had a timer for and has not. A constant rather than a
#: setting, because a healthy run finds nothing on any cadence, and what it
#: finds is a defect to be fixed rather than a dial to be turned.
SWEEP_INTERVAL = timedelta(seconds=30)
#: How far past its moment an item has to be before the sweep calls it overdue.
#: A timer registered a moment ago for a moment just passed is running next.
SWEEP_TOLERANCE = timedelta(seconds=5)
#: The least time between two looks at the registered levels on a busy price
#: stream. The queue picks the most urgent due task after every task, and a
#: watch posted on every message would be due again before any decision was.
PRICE_WATCH_SPACING = timedelta(milliseconds=250)
#: How many one-second re-deliveries a settled order whose fill is still in the
#: outbox is given before its strategy is no longer told.
SETTLE_REDELIVERY_LIMIT = 60
#: How often the registered levels are held against a fetched price, whether
#: or not the venue pushes one. On a healthy price stream the fetch reads the
#: cache the stream fills and costs no request; without a stream, or with one
#: whose last price is older than the cache allows, it reads the venue. The
#: one cadence left that is a poll, and the safety net under the stream.
PRICE_POLL_INTERVAL = timedelta(seconds=5)
#: The least time before the coordinator is asked again about what is due. An
#: order whose look cannot settle it is due again at once, and this is what
#: keeps that from being a loop.
COORDINATOR_FLOOR = timedelta(seconds=1)
#: The longest the screen's account and quotes go between captures.
MONITOR_INTERVAL_CEILING = timedelta(minutes=1)
#: How often the operator's closing levels and entry blocks are held against
#: what rests at the venue when nothing has asked sooner. An order changing, a
#: holding changing and an operator command each converge at once; this is
#: what catches a level whose order was refused, or a pass that failed. In
#: memory unless an order has to be sent, so it is the old tick's cadence.
MANUAL_CONVERGE_INTERVAL = timedelta(seconds=5)


HEALTH_OBSERVE_SECONDS = 5.0

_ORDER_REFUSED = "order refused"
_ORDER_UNKNOWN = "order outcome unknown"
_FILL_UNRECORDED = "fill not recorded"
_STOP_MISSING = "protective stop missing"
_PROTECTION_FAILED = "protection after fill failed"
_POSITION_MISMATCH = "position mismatch"
_ACCOUNT_FAILED = "account audit failed"
_ACCOUNT_LATE = "account audit late"
_BALANCE_UNREAD = "account balance unread"
_HISTORY_FAILED = "order history failed"
_HISTORY_STALLED = "order history stalled"
_ENTRY_HALTED = "entry halted"
_LATCH_UNREAD = "safety latch unreadable"
_STRATEGY_FAILED = "strategy failed"
_TASK_FAILED = "task failed"
_TASK_OVERDUE = "task overdue"
_SCHEDULER_STALLED = "scheduler stalled"
_STREAM_DOWN = "stream down"
_TRACE_LOG = "trace log"
_TRANSIENT_HISTORY_DEFERRALS = frozenset({"network_deferred", "priority_yield"})


@dataclass(frozen=True, slots=True)
class _RefusedOrder:
    strategy_id: str
    symbol: str | None
    client_order_id: str
    increase: bool
    cancel: bool
    at: datetime


class _HealthObservedSink:
    def __init__(
        self,
        delegate: EventSink,
        *,
        observed: Callable[[ExecutionEvent], None],
        unrecorded: Callable[[ExecutionEvent], None],
    ) -> None:
        self._delegate = delegate
        self._observed = observed
        self._unrecorded = unrecorded

    async def emit(self, event: ExecutionEvent) -> None:
        try:
            await self._delegate.emit(event)
        except Exception:
            self._unrecorded(event)
            raise
        self._observed(event)


class AccountObservation(Enum):
    """What one account audit learned by asking the venue."""

    #: The venue answered and the evidence was applied.
    FRESH = "fresh"
    #: The venue refused for request rate, or the run is standing down from an
    #: earlier such refusal. Nothing is wrong; nothing was looked at either.
    DEFERRED = "deferred"
    #: The reading did not happen and the reason was not congestion.
    FAILED = "failed"


@dataclass(slots=True)
class _AccountOutage:
    """The account readings that failed since the last one that did not.

    A venue that is down fails every audit the same way: 2026-12-04, thirty
    connection timeouts in 72 minutes were thirty alerts. Each cause is alerted
    on its first failure only, and the reading that finally succeeds announces
    the end with what was withheld, so silence after an alert means the
    account is still unread. Every failure is still logged in full, and the
    safety threshold counts them as before -- this decides who hears, not what
    the run does.
    """

    since: datetime
    #: Failures per cause, in the order the causes first appeared.
    causes: dict[str, int] = field(default_factory=dict)

    def first(self, failure: BaseException) -> bool:
        """Count one failure; whether its cause is new to this outage."""

        cause = type(failure).__name__
        code = getattr(failure, "code", None)
        if code is not None:
            cause = f"{cause} {code}"
        count = self.causes.get(cause, 0)
        self.causes[cause] = count + 1
        return count == 0

    def recovery(self, now: datetime) -> str:
        failed = sum(self.causes.values())
        minutes = max(0, round((now - self.since).total_seconds() / 60))
        causes = ", ".join(f"{cause} ×{count}" for cause, count in self.causes.items())
        return (
            f"✅ account observation recovered after {failed} failed "
            f"reading{'s' if failed != 1 else ''} over {minutes}m, since "
            f"{self.since.astimezone(UTC):%H:%M:%S} UTC: {causes}"
        )


def _unprojected_fill(coordinator: LiveExecutionCoordinator) -> Callable[[str], bool]:
    """Whether a fill on this symbol is still waiting in the delivery outbox."""

    def pending(symbol: str) -> bool:
        return any(
            coordinator.has_pending_fill_projection(order.client_order_id)
            for order in coordinator.orders(symbol)
        )

    return pending


@dataclass(frozen=True, slots=True)
class LiveRunSummary:
    """What one finished process did, for the line it prints on the way out."""

    #: How many scheduled tasks the run carried out.
    tasks: int
    submitted: int
    cancelled: int
    suppressed: int
    refused: int
    #: Orders this run declined to send because they breached a limit the
    #: config states. Counted apart from ``refused``, which is what a venue or
    #: a fault did: this one is the run's own decision and an operator reading
    #: it is reading their own policy taking effect.
    breached: int
    unmanaged_orders: int


async def run_live_application(
    config_path: Path,
    *,
    live: Path | None = None,
    log_level: str | None = None,
    attach: Callable[[LiveApplication], Iterable[AttachedService]] | None = None,
    runtime_directory: Path | None = None,
    workspace: Path | None = None,
    rounds: int | None = None,
    clock: Clock | None = None,
) -> int:
    """Assemble, open, drive and close one live process.

    ``attach`` is how a caller gives this run services to keep alive for its
    length -- an HTTP transport, typically. A callable rather than the services
    themselves, because each of them needs the application that does not exist
    until this function builds it. Named as a callable, and not by what it
    returns, is also what lets this layer stay ignorant of any transport: the
    caller imports the server package, this does not.

    ``log_level`` is what turns this run's own logging on -- a ``bot.log`` in the
    runtime directory, the same lines on stderr, and every credential removed
    from both. Left out, logging stays whatever the caller configured, because a
    host that embedded this owns that decision.

    Returns ``0`` for a run that finished with nothing refused and ``1`` for one
    that had a command refused. Everything else either refuses before the run
    (a ``LiveApplicationError`` the command turns into an exit status) or is a
    strategy's own exception, left to surface with its own traceback.
    """

    # Before anything of this run exists, so the config, the venue and the
    # strategies are all allocated under tracemalloc -- and imported only when
    # asked, so a run without the variable never loads the module or tracemalloc.
    diagnostics = None
    if os.environ.get(MEMORY_DIAGNOSTICS_ENV):
        from ohlryn.application.live.memory_diagnostics import MemoryDiagnostics

        diagnostics = MemoryDiagnostics.from_environment(
            os.environ[MEMORY_DIAGNOSTICS_ENV], variable=MEMORY_DIAGNOSTICS_ENV
        )
    try:
        config = load_live_run_config(
            config_path, live=live, runtime_directory=runtime_directory, workspace=workspace
        )
        # Installed here rather than by the command, because everything it needs is
        # in the config and this is the first moment the config exists. Only when a
        # level is asked for: a host that embedded this function owns its own
        # logging, and taking its root logger over uninvited would move its lines
        # somewhere it did not choose. The command always asks.
        if log_level is not None:
            configure_runtime_logging(config, level=log_level)
        composition = compose_live_run(config)
        for line in describe(composition):
            print(line)

        application = LiveApplication(composition, clock=clock or SystemClock())
        for service in attach(application) if attach is not None else ():
            application.attach(service)

        def ready() -> None:
            # Printed rather than logged: the deploy reads this line from the
            # journal to tell a restart that took from one still on its way to
            # failing, and a log level or a notifier that keeps its own lines
            # must not hide it.
            print(LIVE_RUN_READY_LINE, flush=True)
            if diagnostics is not None:
                diagnostics.start_snapshots()

        summary = await application.run(rounds=rounds, on_ready=ready)
    finally:
        if diagnostics is not None:
            diagnostics.stop()
    if summary.unmanaged_orders:
        print(f"unmanaged orders observed and left untouched: {summary.unmanaged_orders}")
    print(
        f"stopped after {summary.tasks} task{'' if summary.tasks == 1 else 's'}: "
        f"{summary.submitted} submitted, {summary.cancelled} cancelled, "
        f"{summary.suppressed} suppressed, {summary.refused} refused, "
        f"{summary.breached} over a stated limit"
    )
    # A run whose commands were all refused -- an expired key, an IP ban, too
    # little margin -- ends looking exactly like a quiet one to whatever started
    # it. Ohlryn does not decide how many refusals are too many, because that
    # threshold is an operator's policy; it does decline to call such a run a
    # success.
    return 1 if summary.refused else 0


def _sizing_leverage(handler: LiveHandler) -> float:
    """What one handler sizes at, or 1x where it does not say.

    Read the way :attr:`LiveHandler.decision_retention` is read: the protocol
    declares it and a handler this package did not write may not have it.
    Unstated means unlevered, which is the conservative reading -- an account
    left at 1x posts more margin than one levered, never less.
    """

    stated = getattr(handler, "sizing_leverage", None)
    if type(stated) is bool or not isinstance(stated, (int, float)) or stated <= 0:
        return 1.0
    return float(stated)


class _RunMarketSource:
    """The run's own account and market view, readable before it has one.

    A transport is attached before the run acquires anything, so this has to be
    able to say "nothing observed yet" rather than assume the recorder exists.

    The run reads through this too. Its operator projection used to parse back
    the document it had just written. It now sees the object the capture
    produced -- the same value it was getting, and none of the work.
    """

    __slots__ = ("_recorder",)

    def __init__(self, recorder: Callable[[], RuntimeMonitorRecorder | None]) -> None:
        self._recorder = recorder

    async def read(self) -> ObservationValue[RuntimeMonitorSnapshot]:
        recorder = self._recorder()
        return not_recorded() if recorder is None else await recorder.read()


class AttachedService(Protocol):
    """Something the run keeps alive for exactly as long as it is itself alive.

    The runner starts it once the runtime directory is held and cancels it
    before that directory is released, so a service can never answer for a
    runtime this process does not own.

    A protocol rather than a class, still: a host that would rather run a
    different ASGI server writes its own and attaches that. What changed is that
    the transport package now ships one, because this engine also ships the
    screen that reads its API -- so the choice to expose an HTTP surface is no
    longer only the embedder's. This used to say the opposite, and the reasoning
    it gave was the transport's; what such a transport actually configures is
    this run's own lifecycle. It is not named here: this layer does not know the
    transport, which is what `test_trading_layers_never_depend_on_the_server_transport`
    keeps true.
    """

    async def serve(self) -> None:
        """Run until cancelled."""


def _capital_section(
    monitoring: ObservationValue[RuntimeMonitorSnapshot],
    strategies: list[dict[str, Any]],
) -> dict[str, Any]:
    """The account's worth as the monitor last read it, beside each strategy's sizing capital."""

    value = monitoring.value
    account = None if value is None else value.account
    return {
        "availability": monitoring.availability.value
        if account is None
        else account.availability.value,
        "reason": json_value(monitoring.reason if account is None else account.reason),
        "captured_at": None if value is None else value.captured_at,
        "account": None if account is None else json_value(account.value),
        "cashflows": None if value is None else json_value(value.cash_flows),
        "strategies": strategies,
    }


class LiveApplication:
    """One assembled run, from the first resource it opens to the last it closes."""

    def __init__(
        self,
        composition: LiveComposition,
        *,
        clock: Clock,
    ) -> None:
        self._leverage_admission: LeverageAdmission | None = None
        self._live_context: LiveContext | None = None
        self._composition = composition
        self._clock = clock
        self._services: list[AttachedService] = []
        # The run's own handle on the ledger. `context.store` is the narrower
        # protocol a strategy sees, and the account's capital is not something
        # a strategy writes.
        self._trade_store: SqliteTradeStore | None = None
        # The one queue every timer and event goes through, and the clock it
        # reads. Made here so a check can register and run work without
        # opening a venue.
        self._scheduler = LiveScheduler(lambda: self._clock.now())
        # How many tasks have changed this run's state, and the operator
        # document built at the count it was built at. The document is built
        # when the console asks rather than by a task, and each build is a new
        # mapping rather than an edit of the last, so whatever a slow reader is
        # part-way through serialising stays the answer it started from. The
        # lock makes the endpoints a screen asks for together wait on one
        # build instead of each starting their own.
        self._revision = 0
        self._document: tuple[int, Mapping[str, Any]] | None = None
        self._document_lock = asyncio.Lock()
        # What the capital history was last recorded from: the monitor's
        # account and cash-flow readings, held by identity, and each strategy's
        # sizing capital. See `_record_capital`.
        self._capital_recorded: tuple[object, object, list[dict[str, Any]]] | None = None
        # The account reading strategies last sized from, held by identity: the
        # monitor hands back the same one until its next read.
        self._capital_followed: object | None = None
        # The two things a reader standing beside this run needs, bound as the
        # run reaches them. A transport is attached before either exists, so
        # both stay readable as `None` rather than being promised up front.
        self._recorder: RuntimeObservationRecorder | None = None
        self._monitor: RuntimeMonitorRecorder | None = None
        self._coordinator: LiveExecutionCoordinator | None = None
        self._observations = RuntimeObservationReader(
            composition.config.runtime.directory,
            recorded=lambda: None if self._recorder is None else self._recorder.observation(),
            orders=lambda: None if self._coordinator is None else self._coordinator.orders(),
        )
        self._market = _RunMarketSource(lambda: self._monitor)
        self._market_binding: Any = None
        self._streamed_prices: StreamedPrices | None = None
        self._order_binding: Any = None
        self._control_store: ControlStore | None = None
        self._operator_control: OperatorControl | None = None
        # Strategy and operator increases alike: see `_apply_commands`.
        self._increase_admission = asyncio.Lock()
        self._account_submission = AccountSubmission()
        self._stopping = asyncio.Event()
        self._portfolio_resume_ids: set[str] = set()
        # (strategy, instrument) pairs whose position changed since its stop and
        # target were last reconciled. Filled from the fill projection, drained
        # by the queue alone -- see `_protect_filled`.
        self._protection_due: set[tuple[str, str]] = set()
        self._settle_redeliveries: dict[str, int] = {}
        # What the queue's tasks need and the run opens along the way.
        self._safety: LedgerSafetyRepository | None = None
        self._costs: LiveCostLedger | None = None
        # The earliest the price watch may look again; see `_prices_moved`.
        self._price_watch_after = datetime.min.replace(tzinfo=UTC)
        self._order_update_sequence = 0
        # How each strategy's last decision of each kind was timed, for the
        # operator document and the log: scheduled, started, decided, sent.
        self._decision_timings: dict[tuple[str, str], dict[str, Any]] = {}
        # Overdue items the sweep found and ran. Zero on a healthy run.
        self._sweep_recovered = 0
        # The safety incident this run last converged on, so the sweep does
        # not cancel the same entry orders every half minute.
        self._converged_incident: str | None = None
        self._submitted = 0
        self._cancelled = 0
        self._suppressed = 0
        self._refused = 0
        self._breached = 0
        self._unmanaged_orders = 0
        self._passive_recovered_orders = 0
        self._account_observation_failure_streak = 0
        # Whether the streak past the threshold has been said (stream healthy)
        # or acted on (stream down); each once, until an audit succeeds.
        self._audit_failures_announced = False
        self._audit_failures_tripped = False
        # The failed account readings since the last good one, by cause; see
        # `_AccountOutage`. `None` while the last reading succeeded.
        self._account_outage: _AccountOutage | None = None
        # When the account observation may be attempted again, on the monotonic
        # clock, after the venue refused it for asking too often. `None` is
        # "now"; it is never set by anything but a rate-limit refusal.
        self._account_observation_stand_down_until: float | None = None
        # Successive stand-downs with no reading in between. What bounds how
        # long "the venue was busy" may go on being the answer.
        self._account_observation_stand_downs = 0
        # When the account was last audited against the venue, on the monotonic
        # clock. `None` is "never".
        self._account_audited_at: float | None = None
        # The order stream's socket count the last full reconciliation
        # covered. A different count now means the socket was replaced, and
        # the gap it left is precisely the fills nobody pushed.
        self._account_audited_stream_epoch: int | None = None
        # Whether the last account audit succeeded. What a run without an
        # order stream answers "may I add exposure" from. True until the first
        # audit says otherwise: startup reconciles before anything routes.
        self._audit_ok = True
        # When the venue's open-order book was last read, on the monotonic
        # clock. Separate from the account audit because the two have different
        # floors: positions are read every audit for the funding evidence they
        # write, and the order book -- the heavy read -- only on the stream's
        # safety-net cadence while the stream is healthy.
        self._orders_audited_at: float | None = None
        # Set by the order stream when an order this run did not place moves on
        # the account; the next audit reads the order book instead of waiting.
        self._order_audit_requested = False
        self._order_command_refusal_streak = 0
        self._external_order_ids: set[tuple[str, str, str]] = set()
        # Unowned conditional orders resting on the venue. Each holds back
        # exposure-increasing orders on its symbol: a stop someone else left
        # can fire on the position a new entry opens, and close it behind the
        # ledger's back. Released only once a complete read no longer lists it.
        self._unowned_conditionals: dict[tuple[str, str, str], ExchangeOrder] = {}
        # The unowned orders the latest book read listed, and the list the
        # operator was last told about. Only a change is news.
        self._listed_external_orders: dict[tuple[str, str, str], ExchangeOrder] = {}
        # Read-only display observations are independent of entry admission holds.
        self._observed_external_conditionals: dict[tuple[str, str, str], ExchangeOrder] = {}
        # A symbol enters this set only after a verified external Manual protector
        # actually allowed an increasing order. Its safety must keep being checked:
        # the operator can reduce the Manual holding or amend the protector later.
        self._admitted_manual_protection_symbols: set[str] = set()
        # The last unsafe condition reported per admitted exception. Clearing it
        # after recovery makes a later, new break visible without repeating one
        # unchanged state on every fill or audit.
        self._announced_manual_protection_breaks: dict[str, str] = {}
        # A Manual holding that crossed through zero into the other direction
        # can mean an app-wide close consumed strategy quantity. Keep its
        # original sign so the same reversal is announced once, then clear it
        # when the Manual share returns to zero or that direction.
        self._announced_manual_share_reversals: dict[str, float] = {}
        self._announced_external_orders: frozenset[tuple[str, str, str]] = frozenset()
        self._position_mismatch_symbols: set[str] = set()
        # What routine order polls have been announced as differing from the
        # run, by order: the same difference is said once.
        self._announced_order_mismatches: dict[str, tuple[Any, float | None]] = {}
        # The account's positions as the latest audit read them, by canonical
        # symbol, and when. What the operator screen measures a difference
        # against; never what an order is sized from.
        self._cost_ledger: LiveCostLedger | None = None
        self._external_account_orders: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._external_order_history_truncated = False
        self._external_manual_instruments: set[str] = set()
        self._external_tracking_symbols: set[str] = set()
        self._external_tracking_errors: dict[str, str] = {}
        self._manual_exits: ManualExits | None = None
        # Instruments the operator keeps an eye on, held or not, per bot account.
        self._manual_watchlist: list[str] = []
        self._mark_prices: MarkPriceCache | None = None
        self._entry_blocks: EntryBlocks | None = None
        # Each (block, strategy, instrument) whose held-back entry was said, once.
        self._reported_blocks: set[tuple[int, str, str]] = set()
        self._manual_risk: ManualRiskRecorder | None = None
        # The unexplained difference per symbol the account's order history was
        # last searched for, so one standing difference is searched for once.
        self._explained_residuals: dict[str, str] = {}
        # Per symbol, the (ledger, account) quantities the run last failed to
        # take the account's count at, when, and why: tried again after
        # `_ACCOUNT_RETRY`, not on every audit.
        self._account_refusals: dict[str, tuple[str, datetime, str]] = {}
        self._ledger: LivePositionLedger | None = None
        self._observed_positions: dict[str, ExchangePosition] = {}
        self._positions_observed_at: datetime | None = None
        # Each symbol whose ledger/venue disagreement the operator was told
        # about, as the (ledger, venue) quantities they were told.
        self._announced_mismatches: dict[str, tuple[float, float]] = {}
        # Where state alerts go; bound once the run's notifier is open.
        self._state_notifier: Notifier | None = None
        self._logged_position_evidence: dict[str, tuple[object, ...]] = {}
        self._health = RuntimeHealth()
        self._price_health = PriceHealth(self._health)
        self._refused_orders: dict[str, _RefusedOrder] = {}
        self._serving_since: datetime | None = None
        self._account_checked_at: datetime | None = None
        self._history_idle_audits: dict[str, int] = {}
        self._history_tracked = 0
        self._trace_log: TraceLogHealth | None = None
        self._trace_losses_seen = 0
        self._trace_written_at_loss = 0
        # What undeclared strategy IDs were last reported as owning, so an
        # audit repeats the alarm only when something new is left behind.
        self._reported_undeclared_owners: frozenset[tuple[str, str, str]] = frozenset()
        self._instrument_symbols = InstrumentSymbols.passthrough()
        self._decrease_admission: StrategyDecreaseAdmission | None = None
        self._decrease_admission_ready = False
        # The operator's own limits, per strategy, read once. Empty for a
        # config that states none, which is every config that has not asked to
        # be bounded.
        self._safety_limits: Mapping[str, Mapping[str, Any]] = {
            shared.strategy_id: shared.safety_limits
            for shared in composition.config.strategies
            if shared.safety_limits
        }

    def stop(self) -> None:
        """Ask the queue to finish the task it is on and unwind."""

        self._stopping.set()

    def attach(self, service: AttachedService) -> None:
        """Hand the run a service to keep alive for the length of the run.

        Attaching after the run has started would give the caller a service
        this run never begins, and the silence would read as one that started
        and found nothing to do.
        """

        if self._live_context is not None or self._stopping.is_set():
            raise LiveApplicationError("a service must be attached before the run starts")
        self._services.append(service)

    async def operator_document(self) -> Mapping[str, Any] | None:
        """The operator document, built when first asked after each task that changed state.

        ``None`` is the honest answer for a process that has not run a task;
        substituting an empty document here would make "nothing has been
        observed yet" indistinguishable from "there is nothing to observe".

        Built when the console asks, for a reader that was once another
        process reading a file. A run nobody is watching builds nothing, and
        every request until the next task completes gets the one built first.

        What it describes is the moment it was built, not a task boundary. A
        request is answered on the loop the tasks run on, and can arrive while
        a task is suspended part-way -- after a strategy ranked its candidates
        and before it finished placing the entries it selected, say. Each part
        that reads trading state is read in one synchronous pass, before
        anything here awaits, so the parts agree with each other; such a
        document is replaced by the first request after that task completes.
        A build that fails is logged and answered with the last document
        built.
        """

        async with self._document_lock:
            revision = self._revision
            context = self._live_context
            if revision == 0 or context is None:
                return None
            held = self._document
            if held is not None and held[0] == revision:
                return held[1]
            try:
                document = await self._observation_document(context)
            except Exception:
                logger.exception("could not build this run's operator document")
                return None if held is None else held[1]
            self._document = (revision, document)
            return document

    @property
    def observations(self) -> RuntimeObservationReader:
        """This run answering for itself, for a transport attached beside it.

        Readable before the run starts because the transport is attached before
        it: what it answers then is "nothing observed yet", which is what an
        operator watching a slow start-up needs to be told.
        """

        return self._observations

    @property
    def market(self) -> _RunMarketSource:
        """This run's account and market view, for the same transport.

        Separate from :attr:`observations` because they are refreshed on
        different cadences and one can be absent while the other answers: the
        account is sampled at a bounded interval and the venue can refuse it,
        while the run's own lifecycle is always known to the run.
        """

        return self._market

    def analyzed_rows(
        self,
        strategy_id: str,
        instrument_id: str,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 0,
    ) -> list[dict[str, Any]] | None:
        """One instrument's analysed candles, sliced out of the run when asked.

        Asked for separately: :meth:`operator_document` says what the run looks
        like for every strategy at once, while a chart
        wants a window of one instrument at the moment someone opens it. Those
        are different questions on different cadences, so they are different
        accessors rather than one document carrying both. Why the document no
        longer carries the rows is in
        :meth:`~ohlryn.application.live.driver.LiveStrategyDriver.operator_observation`.

        ``None`` is a strategy this run is not composed of, or an instrument that
        strategy is not trading.
        """

        for strategy in self._composition.strategies:
            if getattr(strategy, "strategy_id", None) != strategy_id:
                continue
            slice_rows = getattr(strategy, "analyzed_rows", None)
            if not callable(slice_rows):
                return None
            return slice_rows(instrument_id, since=since, until=until, limit=limit)
        return None

    async def run(
        self,
        *,
        rounds: int | None = None,
        on_ready: Callable[[], None] | None = None,
    ) -> LiveRunSummary:
        """Open, recover, start every strategy, serve the queue, and close one live process.

        ``on_ready`` is called once, when recovery has passed and every strategy
        has started -- the moment this run starts serving. A process supervisor
        reads that as "the restart took"; until then a run that is still alive
        may yet refuse its checkpoint and exit.

        ``rounds`` bounds a smoke run: each round decides the latest closed
        candle and runs everything due, then the run leaves; see `_serve`.
        """

        config = self._composition.config
        recorder: RuntimeObservationRecorder | None = None
        try:
            instruments = sorted(
                {instrument for shared in config.strategies for instrument in shared.instrument_ids}
            )
            # Pure config and symbol spelling checks happen before this process
            # acquires a runtime directory or opens durable state.  The same
            # immutable instance then crosses both application ingress seams.
            try:
                instrument_symbols = InstrumentSymbols.bind(
                    instruments,
                    self._composition.venue.clean_symbol,
                    self._composition.declarations.instrument_id_grammar,
                )
            except ValueError as exc:
                raise LiveConfigError(str(exc)) from exc
            self._instrument_symbols = instrument_symbols

            async with AsyncExitStack() as stack:
                runtime = stack.enter_context(RuntimeDirectory(config.runtime.directory).acquired())
                self._trace_log = await stack.enter_async_context(
                    record_runtime_trace(runtime.directory)
                )
                stack.enter_context(trace_span(TraceStage.LIVE_RUN))
                # The directory lock above keeps two runs out of one *directory*.
                # What two runs actually share is the account, and a venue that
                # can name its own is locked by that instead -- so a second live
                # document with its own directory, or an allocation submission
                # beside this run, is refused here rather than discovered when
                # the exchange has already taken both orders.
                #
                # **Only a run that can write.** The danger is two processes
                # placing orders; a run with orders disabled is structurally
                # outside that set, every write on it raising instead. Locking
                # it too would buy nothing and would refuse the monitoring run,
                # the read-only observer and the `--rounds 1` smoke test
                # against a production config -- paths an operator has reason to
                # start beside a live driver.
                #
                # Before the venue is initialized, for the same reason the
                # allocation path takes it there: connecting mints tokens and
                # writes caches that two runs would both do before either
                # noticed the other.
                if self._composition.gate.orders_enabled:
                    account = account_fingerprint_of(self._composition.venue)
                    if account is not None:
                        stack.enter_context(AccountLock(account))
                # Always. Whether an operator can reach this run is decided by
                # the API's credentials, not here -- and a run that accepted a
                # command with nothing to consume it would answer "queued" to a
                # request that never executes.
                self._control_store = ControlStore(runtime.directory)
                # Called only after the runtime lock is this process's own: a
                # request that was executing when the last run died is marked
                # uncertain, never requeued.
                self._control_store.recover_interrupted()
                # A pause or resume left queued is a setting, and still stands.
                # An order command left queued was accepted when nothing could
                # carry it out; it is refused, never sent this late.
                self._control_store.drain_lifecycle()
                self._control_store.refuse_queued_orders(
                    "bot_not_running", "The bot was not running when this was accepted."
                )
                # Started here, under the acquired directory and before the venue:
                # an operator whose start-up is slow gets an endpoint that answers
                # "not observed yet" rather than a refused connection, which is the
                # difference between a run that is still opening and one that died.
                await self._attached(stack)
                stack.push_async_callback(
                    _cancel_service, asyncio.create_task(self._watch_health())
                )
                recorder = RuntimeObservationRecorder()
                self._recorder = recorder
                await self._record(
                    lambda: recorder.started(
                        at=self._clock.now(),
                        orders_enabled=self._composition.gate.orders_enabled,
                        heartbeat_interval_seconds=SWEEP_INTERVAL.total_seconds(),
                        order_mode=self._composition.gate.mode,
                    )
                )
                # First, and before anything that can fail. A notifier opened after
                # them cannot report them failing: the messages go somewhere nothing
                # is draining, and the outage is silent until somebody notices by
                # other means.
                notifier = self._notifier(runtime)
                # Bound before it starts: its worker renders fills a previous run
                # left pending straight away, and both answers are the venue's
                # declarations, known before the venue is even opened.
                observe_venue = getattr(notifier, "observe_venue", None)
                currency = getattr(self._composition.venue, "balance_currency", None)
                # Nothing here may fail before the notifier is up, so a venue
                # that names no currency leaves the notifier unbound.
                if callable(observe_venue) and isinstance(currency, str):
                    observe_venue(
                        currency,
                        cash_account=not self._composition.declarations.margin_supported,
                    )
                # This callback is registered before startup and outlives venue,
                # strategy and ledger teardown, keeping ERROR forwarding alive.
                if isinstance(notifier, EventNotifier):
                    stack.push_async_callback(notifier.close)
                await notifier.start()
                if drift := os.environ.get(_INTEGRITY_WARNING_ENV):
                    # The launcher let a release that no longer matches its record
                    # start rather than leave the bot down; a person has to know.
                    logger.error("release integrity check failed: %s", drift)
                    await announce(
                        notifier,
                        "error",
                        f"started despite a failed release integrity check: {drift}",
                    )
                try:
                    summary = await self._opened(
                        stack,
                        runtime,
                        notifier,
                        recorder,
                        instruments=instruments,
                        instrument_symbols=instrument_symbols,
                        rounds=rounds,
                        on_ready=on_ready,
                    )
                except Exception as exc:
                    await announce(notifier, "error", f"live run failed to start: {exc}")
                    # Flushed rather than closed: closing here would leave the
                    # errors raised by the teardown that follows with no consumer,
                    # which is the same failure one layer down.
                    await drain(notifier)
                    raise
        except Exception:
            if recorder is not None:
                await self._record(
                    lambda: recorder.failed(at=self._clock.now(), counters=self._counters())
                )
            raise
        if recorder is not None:
            await self._record(
                lambda: recorder.stopped(at=self._clock.now(), counters=self._counters())
            )
        return summary

    async def _opened(
        self,
        stack: AsyncExitStack,
        runtime: RuntimeDirectory,
        notifier: Notifier,
        recorder: RuntimeObservationRecorder,
        *,
        instruments: Sequence[str],
        instrument_symbols: InstrumentSymbols,
        rounds: int | None,
        on_ready: Callable[[], None] | None = None,
    ) -> LiveRunSummary:
        """Everything a run acquires once there is somewhere to report it."""

        venue = self._composition.venue
        self._decrease_admission = None
        self._decrease_admission_ready = False
        self._state_notifier = notifier
        repository = self._repository(runtime)
        safety = LedgerSafetyRepository(runtime.directory)
        event_sink = self._event_sink(runtime)
        if isinstance(notifier, EventNotifier):
            event_sink = notifier.connect_events(repository, event_sink)
        # Opened after the directory is this process's own, so two runs
        # cannot both hold the ledger, and closed by the same stack that
        # releases the lock.
        store = SqliteTradeStore(runtime.directory / "trades.db")
        self._trade_store = store
        stack.callback(store.close)
        ledger = LivePositionLedger(store)
        await ledger.restore()
        self._ledger = ledger
        for row in await store.account_orders(include_open=True, limit=201):
            self._external_account_orders[
                (row["instrument_id"], row["order_family"], row["venue_order_id"])
            ] = row
        self._retain_account_orders()
        self._entry_blocks = EntryBlocks(runtime.directory / "trades.db", self._clock.now)
        await self._entry_blocks.load()

        # Pushed before use: a connector that fails partway through
        # ``initialize`` may already hold a session, and the only way to be
        # sure it is released is to have promised to release it first.
        stack.push_async_callback(_bounded, venue.close, "the venue session")
        async with _venue_phase("opening the venue session"):
            await venue.initialize()

        # A dynamic strategy's own ``instruments`` are the history it was
        # tested on, not what the venue lists today. Anything bound before
        # the first resolve -- margin, leverage, symbols -- would be bound
        # over instruments that may have been delisted since.
        if any(
            not shared.instrument_ids or shared.instrument_universe is not None
            for shared in self._composition.config.strategies
        ):
            async with _venue_phase("reading the authoritative instrument catalog"):
                catalog = venue.get_instrument_catalog()
            for handler in self._composition.strategies:
                resolve = getattr(handler, "resolve_instrument_universe", None)
                if callable(resolve):
                    resolve(catalog, now=self._clock.now())
            instruments = sorted(
                {
                    instrument
                    for handler in self._composition.strategies
                    for instrument in getattr(handler, "instrument_ids", ())
                }
            )
            try:
                instrument_symbols = InstrumentSymbols.bind(
                    instruments,
                    venue.clean_symbol,
                    self._composition.declarations.instrument_id_grammar,
                )
            except ValueError as exc:
                raise LiveConfigError(str(exc)) from exc
            self._instrument_symbols = instrument_symbols

        await self._bind_saved_grid_symbols(store, instrument_symbols, venue)
        await self._bind_saved_manual_symbols(store, ledger, instrument_symbols, venue)
        coordinator = LiveExecutionCoordinator(
            venue,
            repository,
            _HealthObservedSink(
                LedgerFedSink(
                    ledger,
                    event_sink,
                    self._leverage_by_strategy(),
                    on_projected=self._fill_projected,
                ),
                observed=self._order_event_observed,
                unrecorded=self._order_event_unrecorded,
            ),
            policy=self._execution_policy(),
            instrument_symbols=instrument_symbols,
            # The delegate's, read at composition. `venue` is what
            # `build_venue` returned, which on a read-only run is a view
            # carrying none of them.
            declarations=self._composition.declarations,
        )
        # Where a pushed price lands. Empty and harmless on a venue that
        # pushes none: every read finds nothing there and fetches, which is
        # what every read did before there was a cache.
        prices = MarkPriceCache()
        self._mark_prices = prices

        async def submit_decrease(intent: OrderIntent) -> bool:
            context = LiveContext(
                self._clock.now(),
                _market_view(self._composition, prices),
                LiveOrderBook(coordinator),
                self._composition.gate.orders_enabled,
                store,
                ledger,
            )
            return await self._submit_account_order(coordinator, intent, context=context)

        admission = StrategyDecreaseAdmission(
            coordinator,
            ledger,
            instrument_symbols,
            state_store=store,
            submit_order=submit_decrease,
            # The view a strategy reads: a decrease is priced from the
            # stream when it has one, rather than with a request per order.
            venue=_market_view(self._composition, prices),
        )
        await admission.restore()
        self._decrease_admission = admission

        async def route_manual_exit(command: OrderIntent | str) -> bool:
            order: OrderCommand = (
                CancelOrder(command) if isinstance(command, str) else SubmitOrder(command)
            )
            return await self._route(coordinator, safety, order, self._clock.now())

        self._manual_exits = ManualExits(
            store=store,
            ledger=ledger,
            coordinator=coordinator,
            route=route_manual_exit,
            round_quantity=self._round_down,
            minimum_quantity=self._minimum_quantity,
            now=self._clock.now,
            alert=self._alert,
        )
        await self._manual_exits.load()
        saved_watchlist = await store.get_kv(_WATCHLIST_KEY)
        self._manual_watchlist = (
            [str(item) for item in saved_watchlist] if isinstance(saved_watchlist, list) else []
        )
        self._manual_risk = ManualRiskRecorder(
            record=store.record_manual_risk_event,
            levels=self._manual_exits.working,
            account=self._account_reading,
            mark=self._observed_mark,
        )
        ledger.on_manual_change = self._manual_holding_changed
        # Restore identities before the stream opens. Otherwise a fill
        # pushed while the strict open-book read is in flight has nothing
        # to match and can be lost before per-order recovery begins.
        await coordinator.recover([])
        # Only now does the book hold what the last run left, so a notifier
        # that reads order facts gets it here rather than re-reading the
        # checkpoint file on its own schedule.
        observe_orders = getattr(notifier, "observe_orders", None)
        if callable(observe_orders):
            observe_orders(coordinator.orders)
        # Opened before recovery reads the venue, so an order that fills
        # while the run is still starting is heard rather than waited for.
        # The teardown is promised before the socket exists, for the reason
        # the venue session's is.
        market = market_stream_binding(
            venue, sorted({*instruments, *(trade.pair for trade in ledger.positions())})
        )
        self._market_binding = market
        if market is not None:
            quotes = StreamedPrices(
                market, prices, clean_symbol=venue.clean_symbol, on_price=self._prices_moved
            )
            stack.push_async_callback(_bounded, quotes.close, "the venue price stream")
            try:
                await quotes.open()
            except Exception:
                # As with fills: an accelerator that would not start leaves
                # the run correct and asking the venue for every price --
                # which the poll timer does only while no stream is held.
                logger.exception("could not open this venue's price stream; prices are fetched")
            else:
                self._streamed_prices = quotes

        binding = order_stream_binding(venue)
        self._order_binding = binding
        if binding is not None and self._order_stream_epoch() is None:
            logger.warning(
                "this venue's order stream does not publish how many sockets it has "
                "opened, so a reconnection cannot be told from a quiet socket; the "
                "account is audited on its interval alone and a dropped socket's gap "
                "waits for it"
            )
        if binding is not None:
            fills = StreamedFills(
                binding,
                coordinator,
                before_update=lambda: self._record(
                    lambda: recorder.update_started(at=self._clock.now())
                ),
                after_update=lambda: self._record(
                    lambda: recorder.update_completed(
                        at=self._clock.now(), counters=self._counters()
                    )
                ),
                after_projection=self._after_order_change,
                on_foreign_update=self._request_order_audit,
                on_reconnect=self._stream_reconnected,
                enqueue=self._enqueue_order_update,
            )
            stack.push_async_callback(_bounded, fills.close, "the venue order stream")
            try:
                await fills.open()
            except Exception:
                # An accelerator that would not start. The run is correct
                # without it and slower, and saying so is better than
                # refusing to trade over a socket.
                logger.exception("could not open this venue's order stream; fills are polled for")

        self._leverage_admission = LeverageAdmission(
            venue,
            self._composition.config.account.max_leverage,
            self._composition.strategies,
            instrument_symbols,
            fixed_leverage=_fixed_leverage(self._composition.declarations),
        )
        await self._leverage_admission.restore(store)
        async with _venue_phase("setting the account's margin and leverage"):
            await self._bind_margin(venue)

        # Only an already acknowledged subscription can be covered by
        # these reads. An ACK arriving during recovery needs a later audit.
        recovery_stream_epoch = self._order_stream_epoch() if self._stream_connected() else None
        async with _venue_phase("reading the orders already resting"):
            await self._recover(
                coordinator, venue, store=store, ledger=ledger, checkpoint_restored=True
            )
            if self._composition.gate.orders_enabled:
                async with self._account_submission.hold():
                    self._submitted += await admission.recover(venue)
                self._decrease_admission_ready = True
                for symbol in instruments:
                    await self._resume_decreases(admission, symbol)
        # Offered to a reader only now. A coordinator that exists but has
        # not read back what the last run left resting answers "no orders",
        # and an empty answer is indistinguishable from a true one -- an
        # operator watching a restart would see the orders they are
        # restarting *for* disappear and come back.
        self._coordinator = coordinator
        # Said before the first decision: the ledger has just been taken
        # back from disk and the venue has just been read, and this is the
        # one moment where the two can be compared before anything acts.
        async with _venue_phase("reading the positions already open"):
            observed = await venue.get_positions()
        await self._bind_external_order_symbols([position.symbol for position in observed])
        await self._collect_external_manual(
            coordinator, ledger, observed, tuple(self._listed_external_orders.values())
        )
        await self._reconcile_positions(coordinator, ledger, observed)
        self._report_undeclared_owners(coordinator, ledger, startup=True)
        # The full reconciliation just done is what the stream's socket is
        # measured against from here on, and what a run without a stream
        # answers "may I add exposure" from until its first audit.
        self._account_audited_stream_epoch = (
            recovery_stream_epoch
            if self._stream_connected() and self._order_stream_epoch() == recovery_stream_epoch
            else None
        )
        self._account_audited_at = time.monotonic()
        self._orders_audited_at = self._account_audited_at
        self._audit_ok = True
        self._account_checked()
        await self._converge_manual_exits()
        costs = LiveCostLedger(
            store,
            venue,
            symbols=sorted(
                {
                    *instruments,
                    *self._external_manual_instruments,
                    *(trade.pair for trade in ledger.manual_positions()),
                }
            ),
            funding=self._composition.declarations.margin_supported,
        )
        self._cost_ledger = costs
        stack.push_async_callback(_bounded, costs.close, "the live cost ledger")
        await costs.start()

        context = LiveContext(
            now=self._clock.now(),
            market=_market_view(self._composition, prices),
            order_book=LiveOrderBook(coordinator),
            orders_enabled=self._composition.gate.orders_enabled,
            store=store,
            ledger=ledger,
        )
        self._live_context = context
        await self._sync_held_prices(context)
        portfolio_prices = getattr(notifier, "observe_portfolio_prices", None)
        if callable(portfolio_prices):
            portfolio_prices(context.market.get_current_price)
        for strategy in self._composition.strategies:
            stack.push_async_callback(_bounded, strategy.stop, f"strategy {strategy.strategy_id}")
            await strategy.start(context)

        if self._control_store is not None:
            self._operator_control = OperatorControl(
                self._control_store,
                self._composition.strategies,
                coordinator,
                self._route,
                self._breaches_limits,
                safety,
                admission,
                increase_admission=self._increase_admission,
                refuse_increase=self._increase_refusal,
                entry_block=self._operator_entry_block,
                manual_instruments=ManualInstruments(
                    refusal=self._manual_instrument_refusal,
                    prepare=self._prepare_manual_instrument,
                    leverage=self._manual_leverage,
                    attach=self._attach_manual_exits,
                ),
                handlers={
                    "import_capital_baseline": self._import_capital,
                    "resolve_leverage": self._resolve_leverage,
                    "manual_cash_flow_add": self._manual_cash_flow_add,
                    "manual_cash_flow_edit": self._manual_cash_flow_edit,
                    "manual_cash_flow_delete": self._manual_cash_flow_delete,
                    "adopt_residual": self._adopt_residual,
                    "release_manual": self._release_manual,
                    "restate_split": self._restate_split,
                    "manual_exit_set": self._manual_exit_set,
                    "manual_exit_remove": self._manual_exit_remove,
                    "manual_venue_exit_cancel": self._manual_venue_exit_cancel,
                    "manual_venue_order_cancel": self._manual_venue_order_cancel,
                    "manual_watch": self._manual_watch,
                    "block_entries": self._block_entries,
                    "lift_entry_block": self._lift_entry_block,
                    "resume_portfolio": self._resume_portfolio_command,
                    "safety_halt": self._safety_halt_command,
                    "safety_rearm": self._safety_rearm_command,
                },
            )
            # Unwound before the coordinator and the stores it writes to are:
            # a command arriving after that is refused, not sent into them.
            stack.callback(setattr, self, "_operator_control", None)
        self._install_signal_handlers(stack)
        await announce(
            notifier,
            "info",
            f"live run started on {venue.name} with orders {self._composition.gate.mode}",
        )
        for strategy in self._composition.strategies:
            summary = getattr(strategy, "placement_summary", None)
            if callable(summary):
                logger.info(
                    "strategy %s placement: %s",
                    strategy.strategy_id,
                    ", ".join(f"{key}={value}" for key, value in summary().items()),
                )
        stack.push_async_callback(_bounded, lambda: drain(notifier), "the notifier")
        if on_ready is not None:
            on_ready()
        await self._record(lambda: recorder.running(at=self._clock.now()))
        monitor = RuntimeMonitorRecorder(store)
        self._monitor = monitor
        await self._serve(
            coordinator,
            safety,
            context,
            recorder,
            monitor,
            venue=venue,
            costs=costs,
            rounds=rounds,
        )
        await self._record(lambda: recorder.stopping(at=self._clock.now()))

        return LiveRunSummary(
            tasks=int(self._scheduler.stats()["ran"]),
            submitted=self._submitted,
            cancelled=self._cancelled,
            suppressed=self._suppressed,
            refused=self._refused,
            breached=self._breached,
            unmanaged_orders=self._unmanaged_orders,
        )

    def _counters(self) -> RunCounters:
        return RunCounters(
            submitted=self._submitted,
            cancelled=self._cancelled,
            suppressed=self._suppressed,
            refused=self._refused,
            limit_breaches=self._breached,
            unmanaged_orders=self._unmanaged_orders,
        )

    async def _record(self, operation: Callable[[], Awaitable[None]]) -> None:
        """Observation failure is visible in logs but never becomes a trading failure."""

        try:
            await operation()
        except Exception:
            logger.exception("could not publish this run's observation state")

    def _leverage_by_strategy(self) -> Mapping[str | tuple[str, str], int]:
        """What each strategy declared, which a fill needs and does not carry.

        A fill says a quantity and a price. Turning that into the stake a
        position was opened for needs the leverage the strategy declared, and
        the only place that is stated is its own config.
        """

        resolved: dict[str | tuple[str, str], int] = {}
        for handler in self._composition.strategies:
            resolved[handler.strategy_id] = max(int(_sizing_leverage(handler)), 1)
            per_instrument = getattr(handler, "sizing_leverage_for", None)
            if callable(per_instrument):
                symbols = {
                    *getattr(handler, "instrument_ids", ()),
                    *getattr(handler, "configured_instrument_parameter_ids", ()),
                }
                for symbol in symbols:
                    resolved[(handler.strategy_id, symbol)] = max(int(per_instrument(symbol)), 1)
        return resolved

    def _execution_policy(self) -> ExecutionPolicy:
        """Keep an order recognisable for as long as its decision can be remade.

        A driven strategy recognises its own order by an id it recomputes from
        the candle that produced it, so a restart does not decide that candle
        twice. The coordinator drops a terminal order after this TTL, and the
        default is measured in minutes while a candle is measured in hours --
        which would leave the id guard absent for most of the window it exists
        to cover. Each strategy that has a timeframe says how long it needs;
        a run of low-level plugins, which own their own ids, keeps the default.
        """

        policy = ExecutionPolicy()
        # Asked of the object rather than of the contract: the low-level
        # LiveHandler protocol has no such member, and a plugin answering it
        # owns its own ids and needs nothing from this.
        needed = [
            retention
            for strategy in self._composition.strategies
            if isinstance(retention := getattr(strategy, "decision_retention", None), timedelta)
        ]
        longest = max(needed, default=policy.retired_order_ttl)
        if longest <= policy.retired_order_ttl:
            return policy
        return ExecutionPolicy(retired_order_ttl=longest)

    # ---- resources -------------------------------------------------------

    def _repository(self, runtime: RuntimeDirectory) -> ExecutionRepository:
        return self._adapter(
            self._composition.config.runtime.repository,
            runtime,
            label="live repository",
            contract="ExecutionRepository",
            required=("load_checkpoint", "save_checkpoint"),
            default=lambda: FileExecutionRepository(runtime.checkpoint_path),
        )

    def _notifier(self, runtime: RuntimeDirectory) -> Notifier:
        """Where this run's news goes, which is the log unless a config says otherwise."""

        telegram = self._composition.config.runtime.telegram
        if telegram is not None:
            from ohlryn.application.live.telegram import TelegramNotifier

            return TelegramNotifier(
                runtime.directory,
                telegram,
                clock=self._clock.now,
                strategy_names={
                    shared.strategy_id: shared.class_name
                    for shared in self._composition.config.strategies
                },
                paper=self._composition.gate.paper,
            )
        if self._composition.config.runtime.notifier is None:
            return SilentNotifier()
        return as_notifier(
            self._adapter(
                self._composition.config.runtime.notifier,
                runtime,
                label="live notifier",
                contract="Notifier",
                required=("notify",),
                default=SilentNotifier,
            )
        )

    def _event_sink(self, runtime: RuntimeDirectory) -> EventSink:
        return self._adapter(
            self._composition.config.runtime.event_sink,
            runtime,
            label="live event sink",
            contract="EventSink",
            required=("emit",),
            default=lambda: JsonlEventSink(runtime.event_log_path),
        )

    def _adapter(
        self,
        reference: str | None,
        runtime: RuntimeDirectory,
        *,
        label: str,
        contract: str,
        required: tuple[str, ...],
        default: Callable[[], Any],
    ) -> Any:
        """A durable adapter: the portable one unless the config named another.

        The duck-type check is what turns "your factory returned the wrong
        thing" into a refusal at startup rather than an AttributeError on the
        first fill, which is the tick where it is least welcome.
        """

        if reference is None:
            return default()
        with plugin_path(self._composition.config.workspace):
            adapter = call_plugin(reference, label=label, runtime_directory=runtime.directory)
        missing = [name for name in required if not callable(getattr(adapter, name, None))]
        if missing:
            raise LivePluginError(
                f"{label} {reference!r} does not answer the {contract} contract: "
                f"it has no {missing[0]}"
            )
        return adapter

    async def _recover(
        self,
        coordinator: LiveExecutionCoordinator,
        venue: IExchange,
        *,
        store: SqliteTradeStore | None = None,
        ledger: LivePositionLedger | None = None,
        checkpoint_restored: bool = False,
    ) -> None:
        """Restore the last checkpoint and reconcile it against what the venue shows."""

        listed_as_known: frozenset[str] = frozenset()
        try:
            exchange_snapshot = list(await venue.get_open_orders_strict())
            complete_book = True
        except UnsupportedOperation:
            # A connector without a complete-book contract keeps its existing
            # startup behavior. Binance and Bybit implement the strict read;
            # their conditional orders must never disappear behind a partial
            # success response.
            exchange_snapshot = list(await venue.get_open_orders())
            complete_book = False
        if checkpoint_restored:
            # Read before the snapshot is applied below: once it is, a fill the
            # book shows would already look known. Only a complete book may
            # answer for an order -- a partial one can leave it out.
            if complete_book:
                listed_as_known = coordinator.listed_as_known(exchange_snapshot)
            managed = coordinator.orders()
            managed_client_ids = {order.client_order_id for order in managed}
            managed_order_ids = {order.order_id for order in managed if order.order_id is not None}
            for snapshot_order in exchange_snapshot:
                if (
                    snapshot_order.client_order_id in managed_client_ids
                    or snapshot_order.order_id in managed_order_ids
                ):
                    await coordinator.on_exchange_update(snapshot_order)
            restored = coordinator.orders()
        else:
            restored = await coordinator.recover(exchange_snapshot)
        pending = [order for order in restored if not order.status.is_terminal]
        # An open-book snapshot cannot name an order that filled or was
        # cancelled while the process was down. Resolve every durable managed
        # identity before a strategy gets control, including those absent from
        # the snapshot. The coordinator projects any newly found fill through
        # its existing idempotent ledger sink.
        for order in pending:
            if terminal_and_projected(coordinator, order.client_order_id):
                continue
            # Still resting exactly as the checkpoint left it, as the open book
            # just showed: a lookup would only say so again. This is the test the
            # resting poll applies to a listing, and it leaves anything else --
            # missing from the book, filled further, triggered, matched twice --
            # to its own lookup. An order with a fill still undelivered is looked
            # up too; applying the book flushes those, so this is only a guard.
            if order.client_order_id in listed_as_known and not (
                coordinator.has_pending_fill_projection(order.client_order_id)
            ):
                continue
            result = await recover_managed_order(coordinator, venue, order)
            if isinstance(result, InvalidClientOrderIdentity):
                if self._composition.gate.orders_enabled:
                    raise result
                # A passive run cannot add exposure. Keep its existing
                # per-order isolation so one malformed legacy identity does
                # not suppress observation of its healthy peers.
                logger.error(
                    "read-only startup cannot query managed order %s; it remains unresolved",
                    order.client_order_id,
                    exc_info=result,
                )
                continue
            if result is OrderRecovery.MISSING:
                if not self._composition.gate.orders_enabled:
                    logger.warning(
                        "read-only startup cannot resolve managed order %s; it remains unresolved",
                        order.client_order_id,
                    )
                    continue
                if coordinator.may_never_have_been_placed(order.client_order_id):
                    # Refusing to start would also stop the tick loop, the only
                    # thing that closes such an order once the denial has held
                    # and the account agrees -- a run that restarts into it
                    # would never start again.
                    logger.warning(
                        "the venue has no record of managed order %s, which it never "
                        "acknowledged; it stays open until the venue keeps denying it and "
                        "the account agrees it never filled",
                        order.client_order_id,
                    )
                    continue
                raise LiveVenueError(
                    f"managed order {order.client_order_id!r} could not be resolved "
                    "during startup recovery"
                )
            if result is OrderRecovery.OWNERSHIP_LOST:
                raise LiveVenueError(
                    f"managed order {order.client_order_id!r} lost its ownership "
                    "during startup recovery"
                )
        if store is not None:
            await self._recover_prepared_grid(
                coordinator,
                venue,
                store,
                ledger,
                open_ids={order.client_order_id for order in exchange_snapshot},
            )
        unprojected = [
            order.client_order_id
            for order in coordinator.orders()
            if coordinator.has_pending_fill_projection(order.client_order_id)
        ]
        if unprojected:
            message = (
                f"managed order {unprojected[0]!r} has an unprojected fill during startup recovery"
            )
            if self._composition.gate.orders_enabled:
                raise LiveVenueError(message)
            logger.warning("%s; read-only observation continues", message)
        if pending and not self._composition.gate.orders_enabled:
            logger.warning(
                "this runtime directory has %d order(s) a read-only run cannot manage; "
                "their fills are still observed and checkpointed, but no timeout expires "
                "and no cancellation is requested until a run with orders enabled takes "
                "the directory over",
                len(pending),
            )
        self._passive_recovered_orders = (
            0 if self._composition.gate.orders_enabled else len(pending)
        )
        self._unmanaged_orders = self._passive_recovered_orders
        self._remember_external_orders(coordinator, exchange_snapshot, complete=complete_book)
        await self._announce_external_orders()

    async def _recover_prepared_grid(
        self,
        coordinator: LiveExecutionCoordinator,
        venue: IExchange,
        store: SqliteTradeStore,
        ledger: LivePositionLedger | None,
        *,
        open_ids: set[str],
    ) -> None:
        """Adopt only prepared attempts proved to exist under their saved ID."""

        for strategy in self._composition.strategies:
            strategy_id = strategy.strategy_id
            prefix = f"grid_ladder:{strategy_id}:"
            saved_states = await store.get_kv_by_prefix(prefix)
            symbols = set(getattr(strategy, "instrument_ids", ()))
            symbols.update(key.removeprefix(prefix) for key in saved_states)
            symbols.update(
                order.symbol for order in coordinator.orders() if order.strategy_id == strategy_id
            )
            if ledger is not None:
                symbols.update(trade.pair for trade in ledger.positions_of(strategy_id))
            for symbol in sorted(symbols):
                state = saved_states.get(f"{prefix}{symbol}")
                if not isinstance(state, dict):
                    continue
                attempt_ids = state.get("attempt_ids", ())
                if not isinstance(attempt_ids, list):
                    continue
                registered = {
                    client_order_id: coordinator.get_order(client_order_id)
                    for client_order_id in attempt_ids
                }
                terminal = [
                    order
                    for order in registered.values()
                    if order is not None
                    and order.status.is_terminal
                    and not coordinator.has_pending_fill_projection(order.client_order_id)
                ]
                trade_order_ids: set[str] = set()
                if any(order.cumulative_filled_quantity > 0 for order in terminal):
                    trade_order_ids = {
                        order.client_order_id
                        for trade in await store.get_trades(pair=symbol, strategy_id=strategy_id)
                        for order in trade.orders
                    }
                confirmed = set(state.get("confirmed_terminal_ids", ()))
                confirmed.update(
                    order.client_order_id
                    for order in terminal
                    if order.cumulative_filled_quantity == 0
                    or order.client_order_id in trade_order_ids
                )
                attempts = state.get("prepared_attempts")
                if (
                    isinstance(attempts, dict)
                    and self._composition.config.runtime.event_sink is None
                ):
                    retired = {
                        identity
                        for identity, order in registered.items()
                        if order is None
                        and identity not in confirmed
                        and identity not in attempts
                        and identity not in open_ids
                        and is_compact_grid_order_id(identity)
                        and not coordinator.has_pending_fill_projection(identity)
                    }
                    if retired:
                        runtime = RuntimeDirectory(self._composition.config.runtime.directory)
                        confirmed.update(
                            await asyncio.to_thread(
                                retired_grid_cancellations,
                                runtime.event_log_path,
                                retired,
                                strategy_id=strategy_id,
                                symbol=symbol,
                            )
                        )
                if confirmed != set(state.get("confirmed_terminal_ids", ())):
                    state = {**state, "confirmed_terminal_ids": sorted(confirmed)}
                    await store.set_kv(f"grid_ladder:{strategy_id}:{symbol}", state)
                if not isinstance(attempts, dict):
                    continue
                for client_order_id in attempt_ids:
                    if client_order_id in confirmed:
                        continue
                    if registered[client_order_id] is not None:
                        continue
                    saved = attempts.get(client_order_id)
                    if not isinstance(saved, dict):
                        logger.error(
                            "prepared Grid attempt %s has no recoverable intent; "
                            "new Grid exposure remains blocked",
                            client_order_id,
                        )
                        continue
                    try:
                        intent = prepared_grid_intent(saved, strategy_id=strategy_id, symbol=symbol)
                        if intent.client_order_id != client_order_id:
                            raise ValueError("prepared Grid attempt ID disagrees with its key")
                        observed = await venue.get_order(
                            symbol=symbol,
                            order_id=None,
                            client_order_id=client_order_id,
                        )
                        if observed is None:
                            raise LiveVenueError("venue could not confirm the prepared order")
                    except Exception:
                        logger.exception(
                            "prepared Grid attempt %s could not be adopted; "
                            "new Grid exposure remains blocked",
                            client_order_id,
                        )
                        continue
                    try:
                        await coordinator.adopt_prepared(intent, observed)
                    except (ValueError, DuplicateOrderError):
                        logger.exception(
                            "prepared Grid attempt %s disagrees with its venue observation; "
                            "new Grid exposure remains blocked",
                            client_order_id,
                        )
                        continue
                    if coordinator.has_pending_fill_projection(client_order_id):
                        raise LiveVenueError(
                            f"prepared Grid attempt {client_order_id!r} has an unprojected fill"
                        )

    async def _bind_saved_grid_symbols(
        self,
        store: SqliteTradeStore,
        instrument_symbols: InstrumentSymbols,
        venue: IExchange,
    ) -> None:
        """Bind venue aliases for durable ladders before order recovery or stream updates."""

        saved_symbols: set[str] = set()
        for strategy in self._composition.strategies:
            prefix = f"grid_ladder:{strategy.strategy_id}:"
            states = await store.get_kv_by_prefix(prefix)
            saved_symbols.update(key.removeprefix(prefix) for key in states)
        if saved_symbols:
            try:
                instrument_symbols.add(sorted(saved_symbols), venue.clean_symbol)
            except ValueError as exc:
                raise LiveConfigError(str(exc)) from exc

    async def _explain_from_history(
        self,
        coordinator: LiveExecutionCoordinator,
        ledger: LivePositionLedger,
        symbol: str,
        position: ExchangePosition | None,
        now: datetime,
    ) -> bool:
        """Book an unexplained difference as the operator's when the venue's history proves it.

        Read from the account's orders since the account last agreed with the
        ledger: fills of orders no Ohlryn run placed and the venue did not
        place itself. Booked only when they account for the whole difference,
        exactly -- anything else (a liquidation, a fill still on its way, an
        order this history does not list) stays a difference for an operator.
        Each difference is searched for once; a pushed update for somebody
        else's order brings the audit, and so this, forward.

        This is also how fills made while the bot was down, or before the
        version that knows the operator's holdings was deployed, find their
        owner on the first audit.
        """

        residual = ledger.external_residual(symbol, position)
        store = self._trade_store
        if (
            abs(residual) <= NET_TOLERANCE
            or store is None
            or symbol in self._external_tracking_symbols
        ):
            return False
        if _fills_unsettled(coordinator, ledger, symbol, now) is not None:
            # A strategy fill the ledger has not caught up with -- a market order
            # not settled, a fill still in the outbox (a fired stop among them),
            # or one the venue's position read may not show yet. Asked again at
            # the next audit, so not remembered as decided.
            return False
        key = f"{residual:.12g}"
        if self._explained_residuals.get(symbol) == key:
            return False
        self._explained_residuals[symbol] = key
        began = await store.residual_episode_start(symbol)
        start = max((began or now - _HISTORY_LOOKBACK) - _HISTORY_MARGIN, now - _HISTORY_LOOKBACK)
        try:
            orders = await self._composition.venue.get_orders(symbol, start, now)
        except Exception:
            logger.warning(
                "%s: could not read the account's order history to explain a difference",
                symbol,
                exc_info=True,
            )
            return False
        candidates: list[tuple[ExchangeOrder, float]] = []
        for order in orders:
            if (
                order.exec_qty <= NET_TOLERANCE
                or placed_by_ohlryn(order.client_order_id)
                or placed_by_ohlryn(order.parent_client_order_id)
                or placed_by_the_venue(order)
                or coordinator.knows(order)
                or await store.owns_venue_order(order.order_id)
            ):
                continue
            if not order.authorship_known:
                # A liquidation or a fired Ohlryn stop could look exactly like
                # this; booking it as the operator's would hide that.
                logger.info(
                    "%s: the venue's history cannot say who placed order %s; the %g "
                    "difference stays for an operator to explain",
                    symbol,
                    order.order_id,
                    residual,
                )
                return False
            unbooked = quantity_difference(
                order.exec_qty, await ledger.booked_external(symbol, order.order_id)
            )
            if unbooked > NET_TOLERANCE:
                candidates.append((order, unbooked))
        explained = quantity_total(
            unbooked if order.side is OrderSide.BUY else -unbooked for order, unbooked in candidates
        )
        if not candidates or abs(quantity_difference(explained, residual)) > NET_TOLERANCE:
            logger.info(
                "%s: fills placed outside Ohlryn since %s account for %g of a %g difference; "
                "it stays for an operator to explain",
                symbol,
                start.isoformat(),
                explained,
                residual,
            )
            return False
        if await self._own_conditional_may_have_fired(coordinator, symbol):
            logger.info(
                "%s: a stop or take profit of this run may have fired without its fill "
                "recorded yet; the %g difference is not booked as the operator's",
                symbol,
                residual,
            )
            return False
        manual_before = _signed_amount(ledger.position(symbol, MANUAL_OWNER))
        leverage = self._bound_leverage(symbol)
        for order, _unbooked in candidates:
            await ledger.attribute_external(
                symbol,
                order_id=order.order_id,
                side=order.side,
                cumulative_quantity=order.exec_qty,
                cumulative_quote=order.exec_quote or order.avg_price * order.exec_qty,
                at=order.updated_at,
                leverage=leverage,
            )
        await self._observe_manual_share_reversal(symbol, manual_before, ledger)
        await self._inform(
            f"📝 {symbol}: {len(candidates)} fill(s) placed outside Ohlryn "
            f"({', '.join(order.client_order_id or order.order_id for order, _ in candidates)}) "
            f"explain the {residual:g} difference and are booked as the operator's manual "
            f"holding (now {_signed_amount(ledger.position(symbol, MANUAL_OWNER)):g})"
        )
        return True

    async def _own_conditional_may_have_fired(self, coordinator: Any, symbol: str) -> bool:
        """Whether a resting stop or take profit of this run is no longer resting at the venue.

        A fired conditional order can reach the venue's history -- as the
        separate order it places, under the venue's own client id -- before its
        fill reaches the ledger, and however long ago the order was placed. That
        fill then explains the difference exactly, and is no one's but this
        run's. Asked of the venue order by order; anything but "still waiting
        for its trigger" is reason enough not to book.
        """

        venue = self._composition.venue
        for order in coordinator.orders(symbol):
            if order.status.is_terminal or order.order_type not in CONDITIONAL_ORDER_TYPES:
                continue
            try:
                seen = await venue.get_order(symbol, client_order_id=order.client_order_id)
            except Exception:
                logger.warning(
                    "%s: could not ask the venue about conditional order %s",
                    symbol,
                    order.client_order_id,
                    exc_info=True,
                )
                return True
            if (
                seen is None
                or seen.conditional_triggered
                or seen.exec_qty > NET_TOLERANCE
                or seen.status is not OrderStatus.PENDING
            ):
                return True
        return False

    async def _converge_manual_exits(self, symbol: str | None = None) -> None:
        """Keep the venue's orders for the operator's closing levels true to their holding.

        Every instrument with a manual holding or a level, or just ``symbol``
        when an order there changed. A failure is the levels', not the task's:
        the manual timer (`MANUAL_CONVERGE_INTERVAL`) tries again.
        """

        exits, ledger = self._manual_exits, self._ledger
        if exits is None or ledger is None or not self._composition.gate.orders_enabled:
            return
        symbols = (
            [symbol]
            if symbol is not None
            else sorted({*exits.instruments(), *(t.pair for t in ledger.manual_positions())})
        )
        for instrument in symbols:
            try:
                before = exits.cached(instrument)
                await exits.converge(instrument)
                remaining = {level.exit_id for level in exits.cached(instrument)}
                removed_stops = [
                    level
                    for level in before
                    if level.role == "sl" and level.exit_id not in remaining
                ]
                for level in removed_stops:
                    order = (
                        None
                        if level.client_order_id is None
                        else exits.coordinator.get_order(level.client_order_id)
                    )
                    if (
                        order is not None
                        and order.status in (ExecutionStatus.CANCELED, ExecutionStatus.EXPIRED)
                        and order.cancel_requested_at is None
                    ):
                        await self._record_stop_change(instrument, "sl_removed", cause="venue_app")
                        break
            except Exception:
                logger.exception(
                    "%s: could not keep the manual closing levels on the venue", instrument
                )

    async def _manual_holding_changed(
        self, holding: Trade, effect: PositionEffect, tag: str | None, at: datetime
    ) -> None:
        self._schedule_manual_protection_reassessment(holding.pair)
        if effect is PositionEffect.CLOSE and self._manual_exits is not None:
            await self._manual_exits.forget(holding.pair)
        if self._manual_risk is None:
            return
        kind = {
            PositionEffect.OPEN: "opened",
            PositionEffect.CLOSE: "closed",
        }.get(effect, "quantity")
        await self._manual_risk.changed(holding, kind=kind, cause=cause_of(tag), at=at)

    async def _record_stop_change(
        self, symbol: str, kind: str, *, cause: str = "dashboard"
    ) -> None:
        """A stop of the operator's holding was set, moved, resized or removed."""

        holding = None if self._ledger is None else self._ledger.position(symbol, MANUAL_OWNER)
        if holding is not None and self._manual_risk is not None:
            await self._manual_risk.changed(holding, kind=kind, cause=cause, at=self._clock.now())

    def _account_reading(self) -> tuple[float | None, float | None]:
        account: Any = self._capital_followed
        value = None if account is None else account.value
        if value is None:
            return None, None
        return value.wallet_balance, value.unrealized_pnl

    def _observed_mark(self, symbol: str) -> float | None:
        position = self._observed_positions.get(symbol)
        return None if position is None else position.mark_price

    def _round_down(self, symbol: str, quantity: float) -> float:
        try:
            return float(self._composition.venue.round_amount_down(symbol, quantity))
        except Exception:
            return quantity

    def _minimum_quantity(self, symbol: str) -> float | None:
        try:
            return self._composition.venue.get_min_order_quantity(symbol)
        except Exception:
            return None

    def _bound_leverage(self, symbol: str) -> int:
        """The leverage a booking on ``symbol`` records: whatever the symbol is bound at."""

        helper, context = self._leverage_admission, self._live_context
        if helper is not None and context is not None:
            try:
                return helper.manual_leverage(symbol, None, context)
            except LeverageAdmissionError:
                pass
        return max(int(self._operator_manual().sizing_leverage_for(symbol)), 1)

    def _operator_manual(self) -> ManualOwner:
        return ManualOwner(self._composition.strategies)

    async def _bind_saved_manual_symbols(
        self,
        store: SqliteTradeStore,
        ledger: LivePositionLedger,
        instrument_symbols: InstrumentSymbols,
        venue: IExchange,
    ) -> None:
        """Bind venue aliases for instruments only the operator trades, before anything reads them.

        No strategy declares them, so without this the account's position there
        reads as some other symbol and every audit reports the operator's own
        holding as a disagreement; an order left resting there would not be
        recognised when the venue reports it.
        """

        saved = await store.get_kv_by_prefix(_MANUAL_INSTRUMENT_PREFIX)
        symbols = {key.removeprefix(_MANUAL_INSTRUMENT_PREFIX) for key in saved}
        symbols.update(trade.pair for trade in ledger.manual_positions())
        self._external_manual_instruments.update(symbols)
        if symbols:
            try:
                instrument_symbols.add(sorted(symbols), venue.clean_symbol)
            except ValueError as exc:
                raise LiveConfigError(str(exc)) from exc

    def _manual_instrument_refusal(self, instrument: str) -> str | None:
        """Why the operator may not trade ``instrument`` here, or ``None``.

        Any instrument the venue lists as trading in the kind of contract this
        venue's ids name -- a perpetual, or a share -- whether or not a strategy
        trades it. A venue that publishes no catalog allows only the instruments
        this run's strategies trade.
        """

        if any(
            instrument in getattr(strategy, "instrument_ids", ())
            for strategy in self._composition.strategies
        ):
            return None
        try:
            catalog = self._composition.venue.get_instrument_catalog()
        except Exception:
            return "instrument_not_traded_by_this_run"
        for entry in catalog.entries:
            if entry.instrument_id == instrument:
                if entry.contract != self._manual_contract() or entry.status != "trading":
                    return "instrument_not_tradable"
                if not self._settles_in_account_currency(entry):
                    return "instrument_settles_in_another_currency"
                return None
        return "instrument_unknown_to_venue"

    def _manual_contract(self) -> str | None:
        """The catalog contract the operator trades here, named by the venue's id grammar."""

        return _MANUAL_CONTRACTS.get(self._composition.declarations.instrument_id_grammar)

    def _settles_in_account_currency(self, entry: Any) -> bool:
        """Use the same wallet for manual selection, even before a strategy has pairs."""

        if self._composition.declarations.instrument_id_grammar != LINEAR_PERPETUAL_ID:
            return True
        settles = entry.settlement_currency or entry.quote
        return settles.upper() == self._composition.venue.balance_currency

    async def _prepare_manual_instrument(self, instrument: str) -> None:
        """Make an instrument only the operator trades known to this run, durably.

        Its alias is bound and remembered, so the account and the order stream
        read it under its canonical id now and after a restart; its margin mode
        follows the account's policy. Leverage is set by leverage admission
        when the order is admitted.
        """

        venue = self._composition.venue
        known = self._instrument_symbols.venue(instrument) != instrument or any(
            instrument in getattr(strategy, "instrument_ids", ())
            for strategy in self._composition.strategies
        )
        if known:
            return
        try:
            self._instrument_symbols.add([instrument], venue.clean_symbol)
        except ValueError as exc:
            raise ControlRejection("instrument_alias_conflict") from exc
        if self._trade_store is not None:
            await self._trade_store.set_kv(_MANUAL_INSTRUMENT_PREFIX + instrument, True)
        if self._cost_ledger is not None:
            self._cost_ledger.add_symbols([instrument])
        if self._streamed_prices is not None:
            extra = market_stream_binding(venue, [instrument])
            if extra is not None:
                self._streamed_prices.add_symbols(extra)
        if (
            self._composition.gate.orders_enabled
            and self._composition.declarations.margin_supported
        ):
            await venue.ensure_margin_mode(
                (instrument,), MarginMode(self._composition.config.account.margin_policy)
            )

    def _manual_leverage(self, instrument: str, requested: int | None, context: LiveContext) -> int:
        helper = self._leverage_admission
        if helper is None:
            raise ControlRejection("leverage_admission_unavailable")
        try:
            return helper.manual_leverage(instrument, requested, context)
        except LeverageAdmissionError as exc:
            raise ControlRejection(exc.code) from None

    def _remember_external_orders(
        self,
        coordinator: LiveExecutionCoordinator,
        observed: Sequence[ExchangeOrder],
        *,
        complete: bool = False,
        advisory: bool = False,
    ) -> set[tuple[str, str, str]]:
        """Count venue orders this coordinator does not own, without acting on them.

        Returns the held conditional orders this read did not list. A
        ``complete`` read releases them; any other read may have left the
        conditional half out, so its silence is a question for a complete one.
        An ``advisory`` read names a new unowned order without holding entries
        for it; the hold is a full reconciliation's to place.
        """

        managed = coordinator.orders()
        managed_client_ids = {order.client_order_id for order in managed}
        managed_order_ids = {order.order_id for order in managed if order.order_id is not None}
        # Keyed by the configured spelling: the venue lists its own, and what
        # holds an entry back is compared against the intent's symbol.
        listed = {
            (
                self._instrument_symbols.canonical(order.symbol),
                order.client_order_id,
                order.order_id,
            ): order
            for order in observed
            if order.client_order_id not in managed_client_ids
            and order.order_id not in managed_order_ids
        }
        self._listed_external_orders = listed
        external_ids = set(listed)
        new_ids = external_ids - self._external_order_ids
        if new_ids:
            logger.warning(
                "the venue reports %d %s; they are observed and left untouched",
                len(new_ids),
                UNOWNED_VENUE_ORDERS_MARK,
            )
            self._unmanaged_orders += len(new_ids)
        # Remembered so each is counted once: a later non-strict read can omit
        # a conditional order on a partial venue response and list it again
        # after. A plain unowned order holds nothing back; a conditional one
        # holds back entries on its symbol until a complete read drops it.
        self._external_order_ids.update(external_ids)
        for key, order in listed.items():
            if order.type in CONDITIONAL_ORDER_TYPES:
                self._observed_external_conditionals[key] = order
                if not advisory:
                    self._unowned_conditionals[key] = order
        unlisted = (
            set(self._unowned_conditionals) | set(self._observed_external_conditionals)
        ) - external_ids
        if complete:
            for key in unlisted:
                self._unowned_conditionals.pop(key, None)
                self._observed_external_conditionals.pop(key, None)
            self._sync_external_exits()
            return set()
        self._sync_external_exits()
        return unlisted

    def _sync_external_exits(self) -> None:
        if self._manual_exits is not None:
            self._manual_exits.observe_venue_orders(
                replace(order, symbol=key[0])
                for key, order in self._observed_external_conditionals.items()
            )

    async def _confirm_conditionals_gone(
        self,
        coordinator: LiveExecutionCoordinator,
        unlisted: set[tuple[str, str, str]],
    ) -> None:
        """Ask a complete read whether held conditional orders are really gone.

        One read per symbol, and only when a held order went unlisted -- which
        is rare. A connector without a complete read has nothing better to
        offer than the read just made, so that read answers. A complete read
        that fails answers nothing, and the hold stays.
        """

        if not unlisted:
            return
        venue = self._composition.venue
        for symbol in sorted({key[0] for key in unlisted}):
            held = {key for key in unlisted if key[0] == symbol}
            try:
                listed = await venue.get_open_orders_strict(symbol)
            except UnsupportedOperation:
                gone = held
            except Exception:
                logger.warning(
                    "could not confirm whether the unowned conditional orders on %s are gone; "
                    "entries there stay held",
                    symbol,
                    exc_info=True,
                )
                continue
            else:
                still = {
                    (
                        self._instrument_symbols.canonical(order.symbol),
                        order.client_order_id,
                        order.order_id,
                    )
                    for order in listed
                }
                gone = held - still
            for key in gone:
                self._unowned_conditionals.pop(key, None)
                self._observed_external_conditionals.pop(key, None)
        self._sync_external_exits()

    def _conditional_hold_reason(self, symbol, intent=None, context=None) -> str | None:
        orders = [order for key, order in self._unowned_conditionals.items() if key[0] == symbol]
        if not orders:
            return None
        from ohlryn.application.live.manual_protection_admission import (
            manual_protection_hold_reason,
        )

        return manual_protection_hold_reason(
            symbol, orders, self._external_account_orders, context or self._live_context, intent
        )

    async def _remember_manual_protection_admission(self, symbol: str) -> None:
        """Remember that this symbol relied on the narrow Manual exception."""

        if any(key[0] == symbol for key in self._unowned_conditionals):
            self._admitted_manual_protection_symbols.add(symbol)
            if self._trade_store is not None:
                await self._trade_store.set_kv(_MANUAL_PROTECTION_ADMISSION_PREFIX + symbol, True)

    async def _restore_manual_protection_admissions(self) -> None:
        """Restore exception admissions that must survive a process restart."""
        if self._trade_store is None:
            return
        saved = await self._trade_store.get_kv_by_prefix(_MANUAL_PROTECTION_ADMISSION_PREFIX)
        self._admitted_manual_protection_symbols.update(
            key.removeprefix(_MANUAL_PROTECTION_ADMISSION_PREFIX) for key in saved
        )

    async def _refresh_manual_protection_orders(self, symbol: str) -> bool:
        """Replace stale resting-protector evidence before warning about it."""
        read = getattr(self._composition.venue, "get_open_orders_strict", None)
        if not callable(read):
            return False
        try:
            observed = await read(symbol)
        except Exception:
            logger.warning("%s: could not refresh Manual protectors before reassessment", symbol)
            return False
        listed = {
            (
                self._instrument_symbols.canonical(order.symbol),
                order.client_order_id,
                order.order_id,
            ): order
            for order in observed
        }
        for cache in (self._unowned_conditionals, self._observed_external_conditionals):
            for key in tuple(cache):
                if key[0] == symbol and key not in listed:
                    cache.pop(key, None)
                elif key in listed:
                    cache[key] = listed[key]
        return True

    def _schedule_manual_protection_reassessment(self, symbol: str) -> None:
        if symbol not in self._admitted_manual_protection_symbols:
            return
        self._scheduler.post(
            ("manual-protection-reassessment", symbol),
            self._run_manual_protection_reassessment,
            priority=Priority.PROTECT,
            label="Manual protection reassessment",
            payload=symbol,
        )

    async def _run_manual_protection_reassessment(
        self, now: datetime, payloads: tuple[Any, ...]
    ) -> None:
        for symbol in set(payloads):
            await self._reassess_admitted_manual_protection(symbol)

    async def _reassess_admitted_manual_protection(self, symbol: str) -> None:
        """Alert once if an exception entry's protector no longer remains safe."""

        if symbol not in self._admitted_manual_protection_symbols:
            return
        if not any(key[0] == symbol for key in self._unowned_conditionals):
            self._admitted_manual_protection_symbols.discard(symbol)
            self._announced_manual_protection_breaks.pop(symbol, None)
            return
        reason = self._conditional_hold_reason(symbol)
        if reason is None:
            self._announced_manual_protection_breaks.pop(symbol, None)
            return
        if await self._refresh_manual_protection_orders(symbol):
            if not any(key[0] == symbol for key in self._unowned_conditionals):
                self._admitted_manual_protection_symbols.discard(symbol)
                self._announced_manual_protection_breaks.pop(symbol, None)
                if self._trade_store is not None:
                    await self._trade_store.delete_kv(_MANUAL_PROTECTION_ADMISSION_PREFIX + symbol)
                return
            reason = self._conditional_hold_reason(symbol)
            if reason is None:
                self._announced_manual_protection_breaks.pop(symbol, None)
                return
        if self._announced_manual_protection_breaks.get(symbol) == reason:
            return
        self._announced_manual_protection_breaks[symbol] = reason
        await self._alert(
            f"⚠️ {symbol}: a Manual protective-order exception that allowed a prior entry is "
            f"no longer safe ({reason}). New exposure-increasing orders remain held; "
            "the external order was not changed."
        )

    async def _reassess_admitted_manual_protections(self) -> None:
        await self._restore_manual_protection_admissions()
        for symbol in tuple(self._admitted_manual_protection_symbols):
            await self._reassess_admitted_manual_protection(symbol)

    async def _observe_manual_share_reversal(
        self, symbol: str, before: float, ledger: LivePositionLedger
    ) -> None:
        """Warn once when an external fill reverses the operator's Manual share.

        This only observes the durable ledger; it neither sizes nor submits an
        order. Returning to zero or the original direction resolves the alert.
        """
        after = _signed_amount(ledger.position(symbol, MANUAL_OWNER))
        original = self._announced_manual_share_reversals.get(symbol)
        if original is not None:
            if abs(after) <= NET_TOLERANCE or (after > 0) == (original > 0):
                self._announced_manual_share_reversals.pop(symbol, None)
            return
        if (
            abs(before) <= NET_TOLERANCE
            or abs(after) <= NET_TOLERANCE
            or (before > 0) == (after > 0)
        ):
            return
        self._announced_manual_share_reversals[symbol] = before
        await self._alert(
            f"⚠️ {symbol}: Manual share crossed through zero ({before:g} → {after:g}) while "
            f"strategy holdings {ledger.strategy_net(symbol):g}; an app-wide close may have "
            "closed strategy quantity. No order was sent."
        )

    async def _announce_external_orders(self) -> None:
        """Tell the operator which unowned orders the venue lists, when that list changes.

        The log line above counts them; this names them, because an order this
        run did not place is the one thing on the account it will never act on
        -- a stop left by an earlier engine fires on the venue and closes a
        position this run's ledger still holds. Said at startup when there are
        any, and again only when a read lists a different set, so an order
        that rests for days is one message rather than one per audit.
        """

        listed = self._listed_external_orders
        current = frozenset(listed)
        if current == self._announced_external_orders:
            return
        self._announced_external_orders = current
        held = sorted({key[0] for key in self._unowned_conditionals})
        held_note = (
            f" Exposure-increasing orders stay held on {', '.join(held)} until a complete read "
            "confirms their conditional orders are gone."
            if held
            else ""
        )
        if not listed:
            await self._alert(
                "✅ The venue no longer lists any open order this run does not own." + held_note
            )
            return
        lines = [_describe_external_order(order) for order in listed.values()]
        lines.sort()
        shown = lines[:EXTERNAL_ORDERS_SHOWN]
        if len(lines) > len(shown):
            shown.append(f"... and {len(lines) - len(shown)} more")
        await self._alert(
            f"⚠️ The venue lists {len(lines)} {UNOWNED_VENUE_ORDERS_MARK}. "
            "Identified external user orders are tracked as Manual; "
            "strategy and uncertain orders keep their ownership boundary."
            + held_note
            + "\n"
            + "\n".join(f"- {line}" for line in shown)
        )

    async def _alert(self, message: str) -> None:
        """Send a state alert, on the run's notifier, without letting it fail the tick."""

        if self._state_notifier is not None:
            await announce(self._state_notifier, "warning", message)

    async def _reconcile_positions(
        self,
        coordinator: LiveExecutionCoordinator,
        ledger: LivePositionLedger,
        observed: Sequence[ExchangePosition],
        *,
        only: str | None = None,
        advisory: bool = False,
    ) -> None:
        """Durably classify each changed gap between ledger and venue state.

        ``only`` classifies one instrument from a reading of the whole account,
        for an operator command that has just changed what the ledger expects
        there and should not wait for the next audit to see it agree.
        ``advisory`` announces a disagreement without holding entries for it
        and releases a hold when the two agree again; see `_observe_account`.
        """

        canonical = (
            replace(position, symbol=self._instrument_symbols.canonical(position.symbol))
            for position in observed
        )
        by_symbol = {position.symbol: position for position in canonical}
        observed_at = self._clock.now()
        if only is None:
            self._observed_positions = dict(by_symbol)
            # When the whole account was last read; one instrument re-read on
            # its own does not make the others any fresher.
            self._positions_observed_at = observed_at
        elif only in by_symbol:
            self._observed_positions[only] = by_symbol[only]
        else:
            self._observed_positions.pop(only, None)
        positions = (
            ledger.positions() if only is None else ledger.positions(only) if trace_active() else ()
        )
        trace_positions: dict[str, list[str]] = {}
        if trace_active():
            for trade in positions:
                if trade.orders:
                    trace_positions.setdefault(trade.pair, []).append(
                        trace_key("position", trade.orders[0].client_order_id)
                    )
        symbols = (
            [only]
            if only is not None
            else sorted(
                {
                    *by_symbol,
                    *(trade.pair for trade in positions),
                    *self._logged_position_evidence,
                    # An instrument with an order the venue has not acknowledged,
                    # flat or not: whether the account agrees with the ledger there
                    # is what decides if that order may be closed as never placed.
                    *(
                        order.symbol
                        for order in coordinator.orders()
                        if order.status is ExecutionStatus.SUBMITTING and order.order_id is None
                    ),
                }
            )
        )
        for symbol in symbols:
            with trace_span(TraceStage.POSITION_AUDIT) as trace:
                if keys := trace_positions.get(symbol):
                    trace["ohlryn.position.keys"] = keys
                expected = ledger.expectation(symbol)
                venue_position = by_symbol.get(symbol)
                await ledger.record_residual_evidence(symbol, venue_position, at=observed_at)
                reconciliation = await coordinator.reconcile_position(
                    expected,
                    venue_position,
                    now=observed_at,
                    symbol=symbol,
                )
                if reconciliation.kind is not PositionReconciliationKind.MATCHED and (
                    await self._explain_from_history(
                        coordinator, ledger, symbol, venue_position, observed_at
                    )
                ):
                    expected = ledger.expectation(symbol)
                    reconciliation = await coordinator.reconcile_position(
                        expected, venue_position, now=observed_at, symbol=symbol
                    )
            if reconciliation.kind is PositionReconciliationKind.MATCHED:
                self._health.recover(
                    _POSITION_MISMATCH, symbol, "the ledger and the venue agree", now=observed_at
                )
                self._logged_position_evidence.pop(symbol, None)
                self._position_mismatch_symbols.discard(symbol)
                self._explained_residuals.pop(symbol, None)
                if self._announced_mismatches.pop(symbol, None) is not None:
                    await self._alert(
                        f"✅ {symbol}: this run's strategies and the venue agree again "
                        f"({ledger.net(symbol):g}). Exposure-increasing orders on it "
                        "are no longer held for the disagreement"
                    )
                continue
            if not advisory:
                self._position_mismatch_symbols.add(symbol)
            split_refusal = None
            # On an advisory audit too: a healthy order stream is when the run
            # reads the account, and a difference it could take stays one.
            if self._splits_shares():
                split_refusal = self._take_account_quantity(
                    ledger, symbol, venue_position, observed_at
                )
                if split_refusal is None:
                    # Being taken: its own message says what came of it.
                    continue
            evidence = (
                reconciliation.kind,
                None if expected is None else expected.direction,
                None if expected is None else expected.quantity,
                None if venue_position is None else venue_position.direction,
                None if venue_position is None else venue_position.position_amount,
            )
            if self._logged_position_evidence.get(symbol) == evidence:
                continue
            self._logged_position_evidence[symbol] = evidence
            if not ledger.report_disagreement(symbol, venue_position, now=observed_at):
                continue
            self._health.report(
                _POSITION_MISMATCH,
                symbol,
                now=observed_at,
                level=logging.ERROR,
                cause=reconciliation.kind.value,
                detail=f"ledger {ledger.net(symbol):g}, venue {_signed_position(venue_position):g}",
            )
            held = ledger.net(symbol)
            reported = held + ledger.external_residual(symbol, venue_position)
            if self._announced_mismatches.get(symbol) == (held, reported):
                continue
            self._announced_mismatches[symbol] = (held, reported)
            await self._alert(
                f"⚠️ {symbol}: this run's strategies together hold "
                f"{ledger.strategy_net(symbol):g}{ledger.manual_clause(symbol)} and the venue "
                f"reports {reported:g}. Nothing is corrected automatically. "
                "Exposure-increasing orders on it are held until the two agree; orders "
                "that reduce what the ledger holds are still sent"
                f"{_split_hint(held, reported, split_refusal) if self._splits_shares() else ''}"
            )

    def _take_account_quantity(
        self,
        ledger: LivePositionLedger,
        symbol: str,
        position: ExchangePosition | None,
        now: datetime,
    ) -> str | None:
        """Restate a lone strategy's holding to what the account holds, and trade on.

        ``None`` once the restatement is queued; otherwise why it is not, for
        the warning that holds entries back instead. Which holdings may be
        restated is :func:`~ohlryn.application.live.splits.account_restatement`'s
        rule; this carries it out through the same ``restate_split`` an
        operator sends, so the same checks refuse it (an order resting, a fill
        just landed -- after a restart too, from the fills the ledger kept).
        Queued rather than run here, so it never runs beside a decision. Asked
        on every audit the difference stands, a refusal again after
        :data:`_ACCOUNT_RETRY`: one missed while the run started is not lost.
        """

        from ohlryn.application.live.splits import account_restatement

        if self._operator_control is None or self._live_context is None:
            return "bot_not_running"
        held = ledger.net(symbol)
        account = held + ledger.external_residual(symbol, position)
        ratio = account_restatement(
            strategies=len(self._composition.strategies),
            holders=len(
                {
                    trade.strategy_id
                    for trade in ledger.positions(symbol)
                    if trade.strategy_id != MANUAL_OWNER
                }
            ),
            held=held,
            strategy_held=ledger.strategy_net(symbol),
            account=account,
        )
        if isinstance(ratio, str):
            return ratio
        key = f"{held:.12g}/{account:.12g}"
        refused = self._account_refusals.get(symbol)
        if refused is not None and refused[0] == key and now - refused[1] < _ACCOUNT_RETRY:
            return refused[2]
        request = {
            "request_id": "account-quantity",
            "action": "restate_split",
            "instrument_id": symbol,
            "ratio": str(ratio),
            "expected_venue_amount": abs(account),
        }

        async def take(at: datetime, _payloads: tuple[Any, ...]) -> None:
            context = self._live_context
            if context is None:
                return
            try:
                await self._restate_split(request, replace(context, now=at), taken=(held, account))
            except ControlRejection as refusal:
                self._account_refusals[symbol] = (key, at, str(refusal))
                logger.info("%s: the account's count was not taken: %s", symbol, refusal)
                return
            self._account_refusals.pop(symbol, None)

        self._scheduler.post(
            ("account-quantity", symbol), take, priority=Priority.EVENT, label="account quantity"
        )
        return None

    def _splits_shares(self) -> bool:
        """Whether this venue's instruments are shares, which split; contracts do not."""

        from ohlryn.live.instruments import STOCK_TICKER_ID

        declarations = getattr(self._composition, "declarations", None)
        return getattr(declarations, "instrument_id_grammar", None) == STOCK_TICKER_ID

    def _report_undeclared_owners(
        self,
        coordinator: LiveExecutionCoordinator,
        ledger: LivePositionLedger,
        *,
        startup: bool = False,
    ) -> None:
        """Say when a strategy ID this config does not declare still owns something.

        A renamed or removed strategy leaves its orders and positions behind
        under the old ID. Nothing decides for that ID any more, so its resting
        orders can still fill and its positions have no exit -- and the run
        would carry on looking healthy. Warned rather than refused: the
        operator clears it with ``close_position``/``cancel_order`` naming the
        old ID, which this run has to be up to accept.

        At startup it is said whenever there is anything to say. After that,
        only when an owner, instrument or kind appears that was not in the last
        report, so a cleanup in progress does not repeat the alarm every audit.
        """

        # The operator's own holdings and orders have an owner: the operator.
        declared = {strategy.strategy_id for strategy in self._composition.strategies}
        declared.add(MANUAL_OWNER)
        orders: dict[tuple[str, str], int] = {}
        for order in coordinator.orders():
            if (
                order.strategy_id is not None
                and order.strategy_id not in declared
                and not order.status.is_terminal
            ):
                key = (order.strategy_id, order.symbol)
                orders[key] = orders.get(key, 0) + 1
        positions = {
            (trade.strategy_id, trade.pair): trade
            for trade in ledger.positions()
            if trade.strategy_id is not None and trade.strategy_id not in declared
        }
        found = frozenset(
            {(sid, symbol, "orders") for sid, symbol in orders}
            | {(sid, symbol, "position") for sid, symbol in positions}
        )
        previous, self._reported_undeclared_owners = self._reported_undeclared_owners, found
        if not found:
            if previous:
                logger.info("no undeclared strategy ID owns orders or positions any more")
            return
        if not startup and found <= previous:
            return
        details = [
            f"{sid} {symbol}: {count} open order(s)"
            for (sid, symbol), count in sorted(orders.items())
        ] + [
            f"{sid} {symbol}: {trade.side.name} {trade.current_amount:g} (trade {trade.id})"
            for (sid, symbol), trade in sorted(positions.items())
        ]
        logger.error(
            "strategy IDs this config does not declare still own state that no strategy "
            "manages: %s; clear it with close_position or cancel_order naming that strategy_id",
            "; ".join(details),
        )

    async def _observe(self, coordinator: LiveExecutionCoordinator) -> None:
        """Apply what the venue currently reports about every order still open.

        Reads only. It cannot expire an order or request a cancellation, which
        is what the startup warning tells the operator; what it does do is keep
        a read-only run's checkpoint and event log honest about fills.

        Every open order is asked about, not only the ones past their deadline
        as ``coordinator.tick`` does. The deadline exists to decide when to
        *cancel*, and this path cannot; seeing a fill is the entire reason
        someone restarted read-only. The cost is one read per open order per
        tick, and the open orders are this process's own, so the bound is the
        order book a previous run left behind.
        """

        for snapshot in coordinator.orders():
            if snapshot.status.is_terminal:
                continue
            try:
                observation = await self._composition.venue.get_order(
                    symbol=snapshot.symbol,
                    order_id=snapshot.order_id,
                    client_order_id=snapshot.client_order_id,
                )
            except InvalidClientOrderIdentity:
                logger.exception(
                    "managed order %s has an invalid restored venue identity; "
                    "it remains recoverable while other orders are observed",
                    snapshot.client_order_id,
                )
                continue
            if observation is not None:
                await coordinator.on_exchange_update(observation)

    async def _reconcile_stream_gap(self, coordinator: LiveExecutionCoordinator) -> None:
        """Resolve managed orders the stream may have missed while disconnected."""

        for snapshot in coordinator.orders():
            if snapshot.status.is_terminal:
                continue
            if terminal_and_projected(coordinator, snapshot.client_order_id):
                continue
            result = await recover_managed_order(coordinator, self._composition.venue, snapshot)
            if isinstance(result, InvalidClientOrderIdentity):
                raise result
            if result is OrderRecovery.MISSING:
                if coordinator.may_never_have_been_placed(snapshot.client_order_id):
                    # Failing here would fail the audit that follows, and that
                    # audit's position match is what lets the tick loop close
                    # this order: the two would wait on each other forever.
                    continue
                raise LiveVenueError(
                    f"managed order {snapshot.client_order_id!r} could not be resolved "
                    "after order stream reconnection"
                )
            if result is OrderRecovery.OWNERSHIP_LOST:
                raise LiveVenueError(
                    f"managed order {snapshot.client_order_id!r} lost ownership "
                    "after order stream reconnection"
                )
            if result is OrderRecovery.FILL_PENDING:
                raise LiveVenueError(
                    f"managed order {snapshot.client_order_id!r} has an unprojected fill "
                    "after order stream reconnection"
                )

    async def _observe_account(
        self,
        coordinator: LiveExecutionCoordinator,
        ledger: LivePositionLedger,
        *,
        orders: bool = True,
        advisory: bool = False,
    ) -> None:
        """Read the account and the order book, and apply what they show.

        Both reads are asked without the transport's rate-limit retry. The
        retry is a sleep, and a sleep here is a sleep in the trading queue: a
        decision waiting behind a busy minute has missed the candle close it
        was scheduled for. The evidence this gathers is advisory -- what the
        ledger holds is what the run trades on -- so going without it costs a
        reading, and waiting for it costs the decision.

        ``advisory`` is the periodic audit while the order stream is healthy:
        a disagreement it finds is announced and recorded, and a hold an
        earlier full reconciliation placed is released when it finds the two
        agree, but it places no hold itself. The stream is what the run acts
        on; the audit is what says when the two disagree.
        """

        venue = self._composition.venue
        # Both readings are taken before either is applied, so a refusal on the
        # second one leaves the tick having changed nothing. Half-applying it
        # would record a position reconciliation against a moment whose order
        # book was never read, and nothing downstream can tell that from a tick
        # that saw both.
        #
        # ``orders=False`` reads positions alone. Positions are what the funding
        # evidence is written from, so they keep the audit's cadence; the whole
        # open-order book is by far the heavier read, and while the order stream
        # is healthy an order that moves reaches the run through it.
        observed_positions = await venue.get_positions(retry_rate_limit=False)
        observed_orders = (
            list(await venue.get_open_orders(retry_rate_limit=False)) if orders else None
        )
        await self._collect_external_manual(
            coordinator, ledger, observed_positions, observed_orders
        )
        await self._reconcile_positions(coordinator, ledger, observed_positions, advisory=advisory)
        if observed_orders is not None:
            unlisted = self._remember_external_orders(
                coordinator, observed_orders, advisory=advisory
            )
            await self._confirm_conditionals_gone(coordinator, unlisted)
            await self._announce_external_orders()
        await self._reassess_admitted_manual_protections()
        self._report_undeclared_owners(coordinator, ledger)

    async def _bind_external_order_symbols(self, symbols: Sequence[str]) -> None:
        """Bind catalog aliases for observed instruments without changing venue settings."""
        venue = self._composition.venue
        unknown = {
            symbol for symbol in symbols if self._instrument_symbols.canonical(symbol) == symbol
        }
        if not unknown:
            return
        try:
            catalog = venue.get_instrument_catalog()
        except (AttributeError, UnsupportedOperation):
            return
        added = [entry.instrument_id for entry in catalog.entries if entry.venue_symbol in unknown]
        if added:
            self._external_manual_instruments.update(added)
            self._instrument_symbols.add(added, venue.clean_symbol)
            if self._trade_store is not None:
                await self._trade_store.set_kv_many(
                    {_MANUAL_INSTRUMENT_PREFIX + symbol: True for symbol in added}
                )
            if self._cost_ledger is not None:
                self._cost_ledger.add_symbols(added)

    async def _collect_external_manual(
        self,
        coordinator: LiveExecutionCoordinator,
        ledger: LivePositionLedger,
        positions: Sequence[ExchangePosition],
        orders: Sequence[ExchangeOrder] | None,
    ) -> None:
        from ohlryn.application.live.external_manual_orders import (
            observe_account_order,
            sync_external_manual_orders,
        )

        store, venue = self._trade_store, self._composition.venue
        if store is None or not callable(getattr(venue, "get_account_order_history", None)):
            return
        symbols = {trade.pair for trade in ledger.positions()}
        symbols.update(self._manual_watchlist)
        symbols.update(self._external_manual_instruments)
        symbols.update(
            instrument
            for strategy in self._composition.strategies
            for instrument in getattr(strategy, "instrument_ids", ())
        )
        symbols.update(row["instrument_id"] for row in self._external_account_orders.values())
        symbols.update(self._instrument_symbols.canonical(p.symbol) for p in positions)
        symbols.update(self._instrument_symbols.canonical(o.symbol) for o in orders or ())
        for order in orders or ():
            symbol = self._instrument_symbols.canonical(order.symbol)
            row = await observe_account_order(
                store, ledger, coordinator, order, symbol, path="rest"
            )
            self._external_account_orders[(symbol, order.order_family, order.order_id)] = row
        begin = getattr(venue, "begin_account_order_history_batch", None)
        if callable(begin):
            begin()
        ordered_symbols = sorted(symbols)
        offset = getattr(self, "_external_history_rotation", 0) % max(len(ordered_symbols), 1)
        self._external_history_rotation = offset + 1
        ordered_symbols = ordered_symbols[offset:] + ordered_symbols[:offset]
        audit = trace_current(TraceStage.SCHEDULED_WORK)
        if audit is not None:
            audit["history.symbols_checked"] = len(ordered_symbols)
        self._history_tracked = len(ordered_symbols)
        for symbol in ordered_symbols:
            manual_before = _signed_amount(ledger.position(symbol, MANUAL_OWNER))
            position = next(
                (p for p in positions if self._instrument_symbols.canonical(p.symbol) == symbol),
                None,
            )
            try:
                rows = await sync_external_manual_orders(
                    store,
                    ledger,
                    venue,
                    coordinator,
                    symbol,
                    self._clock.now(),
                    leverage=self._bound_leverage(symbol),
                    residual=ledger.external_residual(symbol, position),
                )
            except UnsupportedOperation:
                continue
            except HistoryReadDeferred as exc:
                self._external_tracking_symbols.add(symbol)
                reason = "history_deferred:" + str(exc)
                if self._external_tracking_errors.get(symbol) != reason:
                    logger.info("%s: external Manual %s; progress retained", symbol, reason)
                self._external_tracking_errors[symbol] = reason
                self._history_deferred(symbol, exc)
                continue
            except Exception:
                self._external_tracking_symbols.add(symbol)
                self._external_tracking_errors[symbol] = "history_incomplete"
                logger.warning(
                    "%s: external Manual history incomplete; cursor retained", symbol, exc_info=True
                )
                self._problem(_HISTORY_FAILED, symbol, level=logging.WARNING, already_logged=True)
                continue
            self._history_idle_audits.pop(symbol, None)
            self._recovered(_HISTORY_FAILED, symbol, "its history was collected")
            self._external_tracking_symbols.add(symbol)
            cursor = await store.get_kv("external_manual_cursor:" + symbol) or {}
            if cursor.get("initialized") and not cursor.get("error"):
                self._external_tracking_errors.pop(symbol, None)
            else:
                self._external_tracking_errors[symbol] = cursor.get("error", "bootstrap_unverified")
            for row in rows:
                self._external_account_orders[
                    (symbol, row["order_family"], row["venue_order_id"])
                ] = row
            await self._observe_manual_share_reversal(symbol, manual_before, ledger)
        self._observe_history_progress(symbols)
        # The durable store keeps history; the observation cache serves the
        # bounded current API page rather than growing for the run's lifetime.
        self._retain_account_orders()

    def _history_deferred(self, symbol: str, deferral: HistoryReadDeferred) -> None:
        if deferral.pages_saved:
            self._history_idle_audits.pop(symbol, None)
        else:
            self._history_idle_audits[symbol] = self._history_idle_audits.get(symbol, 0) + 1
        reason = str(deferral)
        if (
            not isinstance(deferral, HistoryBudgetDeferred)
            and reason not in _TRANSIENT_HISTORY_DEFERRALS
        ):
            self._problem(_HISTORY_FAILED, symbol, level=logging.WARNING, cause=reason)

    def _observe_history_progress(self, tracked: set[str]) -> None:
        now = self._clock.now()
        self._history_idle_audits = {
            symbol: audits
            for symbol, audits in self._history_idle_audits.items()
            if symbol in tracked
        }
        for problem in self._health.problems(_HISTORY_FAILED):
            if problem.subject not in tracked:
                self._health.withdraw(
                    _HISTORY_FAILED, problem.subject, "it is no longer tracked", now=now
                )
        stalled = sorted(
            symbol for symbol, audits in self._history_idle_audits.items() if audits > len(tracked)
        )
        if stalled:
            self._health.hold(
                _HISTORY_STALLED,
                "account",
                now=now,
                level=logging.WARNING,
                detail=f"{len(stalled)} of {len(tracked)} instruments moved nowhere in a full "
                f"rotation, {stalled[0]} among them",
            )
        else:
            self._health.recover(
                _HISTORY_STALLED, "account", "every instrument is progressing", now=now
            )

    # ---- the schedule ----------------------------------------------------

    async def _serve(
        self,
        coordinator: LiveExecutionCoordinator,
        safety: LedgerSafetyRepository,
        context: LiveContext,
        recorder: RuntimeObservationRecorder,
        monitor: RuntimeMonitorRecorder,
        *,
        venue: IExchange,
        costs: LiveCostLedger,
        rounds: int | None,
    ) -> None:
        """Run every timer and event through the one queue until asked to stop.

        ``rounds`` bounds a smoke run: each round asks every strategy for the
        latest closed candle now and runs everything that is due, which is
        what the first moments of a run do, and then the run leaves rather
        than waiting for the next candle to close.
        """

        self._safety = safety
        self._monitor = monitor
        self._costs = costs
        scheduler = self._scheduler
        scheduler.on_failure(self._task_failed)
        scheduler.on_success(self._task_succeeded)
        self._serving_since = self._clock.now()
        try:
            # Once, before anything decides: a latch left closed by the last
            # run, or by an operator while this one was down, still has entry
            # orders resting that it withholds.
            await self._converge_safety(coordinator, safety)
            self._schedule_startup(self._clock.now())
            if rounds is None:
                await scheduler.serve(self._stopping)
                return
            for round_index in range(rounds):
                if self._stopping.is_set():
                    break
                if round_index:
                    self._schedule_round(self._clock.now())
                # What is due at the round's start, and what those tasks post;
                # a timer that comes due while the round runs waits for the
                # next round, as it would have waited for the next tick.
                await scheduler.run_due(self._clock.now())
        finally:
            scheduler.shutdown()

    def _task_failed(self, error: BaseException, label: str) -> None:
        logger.error("live task %s failed", label, exc_info=error)
        self._problem(_TASK_FAILED, label, cause=type(error).__name__, already_logged=True)

    def _task_succeeded(self, label: str) -> None:
        self._recovered(_TASK_FAILED, label, "it ran again without failing")
        self._recovered(_TASK_OVERDUE, label, "it ran")

    def _problem(
        self,
        kind: str,
        subject: str,
        *,
        level: int = logging.ERROR,
        cause: str = "",
        detail: str = "",
        already_logged: bool = False,
    ) -> None:
        self._health.report(
            kind,
            subject,
            now=self._clock.now(),
            level=level,
            cause=cause,
            detail=detail,
            already_logged=already_logged,
        )

    def _recovered(self, kind: str, subject: str, evidence: str) -> None:
        self._health.recover(kind, subject, evidence, now=self._clock.now())

    async def _watch_health(self) -> None:
        while not self._stopping.is_set():
            now = self._clock.now()
            try:
                self._observe_health(now)
            except Exception as failure:
                self._problem(
                    "status unreadable",
                    "this run",
                    level=logging.WARNING,
                    cause=type(failure).__name__,
                )
                self._health.summarize(now, (Observation("health unknown", confirmed=False),))
            else:
                self._recovered("status unreadable", "this run", "read again")
            until_next_minute = 60 - now.second - now.microsecond / 1_000_000
            with suppress(TimeoutError):
                async with asyncio.timeout(min(HEALTH_OBSERVE_SECONDS, until_next_minute)):
                    await self._stopping.wait()

    def _observe_health(self, now: datetime) -> None:
        self._observe_trace_log(now)
        if self._serving_since is None:
            self._health.summarize(now, (Observation("starting", confirmed=False),))
            return
        observations = [
            self._observe_scheduler(now),
            self._observe_prices(now),
            self._observe_account_audit(now),
        ]
        self._observe_streams(now)
        self._observe_orders(now)
        deferred = sum(
            reason.startswith("history_deferred:")
            for reason in self._external_tracking_errors.values()
        )
        if deferred:
            observations.append(
                Observation(f"order history waiting ({deferred}/{self._history_tracked})")
            )
        self._health.summarize(now, observations)

    def _observe_scheduler(self, now: datetime) -> Observation:
        reading = self._observations.process(captured_at=now)
        process = reading.value
        if process is None or process.status not in {ProcessStatus.RUNNING, ProcessStatus.UPDATING}:
            return Observation("scheduler not running", confirmed=False)
        serving_since = self._serving_since or now
        allowed = process.heartbeat_interval_seconds * 3
        if process.last_heartbeat_at is None and (now - serving_since).total_seconds() <= allowed:
            return Observation("scheduler unconfirmed", confirmed=False)
        if reading.availability is Availability.AVAILABLE:
            self._health.recover(_SCHEDULER_STALLED, "heartbeat", "it beat again", now=now)
            return Observation("scheduler ok")
        last = process.last_heartbeat_at
        running = self._scheduler.running
        self._health.hold(
            _SCHEDULER_STALLED,
            "heartbeat",
            now=now,
            level=logging.WARNING,
            detail=f"last {'none' if last is None else f'{last:%H:%M:%S} UTC'}"
            + ("" if running is None else f", running {running}"),
        )
        return Observation("scheduler stalled", confirmed=False)

    def _observe_prices(self, now: datetime) -> Observation:
        prices, ledger = self._mark_prices, self._ledger
        if prices is None or ledger is None:
            return Observation("prices unconfirmed", confirmed=False)
        quotes, venue = self._streamed_prices, self._composition.venue
        pushes_marks = not self._splits_shares()
        required: set[str] = set()
        waiting: set[str] = set()
        polled: set[str] = set()

        def streamed(symbol: str) -> bool:
            return quotes is not None and quotes.covers(symbol)

        for strategy in self._composition.strategies:
            watches_at = getattr(strategy, "watches_prices_at", None)
            open_now = not callable(watches_at) or bool(watches_at(now))
            polls = callable(getattr(strategy, "watch_prices", None))
            watched = {trade.pair for trade in ledger.positions_of(strategy.strategy_id)}
            watched.update(getattr(strategy, "entry_watched_instrument_ids", ()))
            for symbol in watched:
                if polls and open_now:
                    polled.add(symbol)
                if streamed(symbol) and pushes_marks:
                    required.add(symbol)
                elif polls:
                    (required if open_now else waiting).add(symbol)
            for symbol in getattr(
                strategy, "price_instrument_ids", getattr(strategy, "instrument_ids", ())
            ):
                if streamed(symbol) and pushes_marks:
                    required.add(symbol)
                elif polls and open_now and prices.failing(venue.clean_symbol(symbol)):
                    required.add(symbol)
                elif not open_now:
                    waiting.add(symbol)
        required.update(
            trade.pair
            for trade in ledger.manual_positions()
            if pushes_marks and streamed(trade.pair)
        )
        return self._price_health.observe(
            {symbol: prices.received_at(venue.clean_symbol(symbol), now) for symbol in required},
            waiting - required,
            now,
            polled=polled,
        )

    def _account_checked(self) -> None:
        self._account_checked_at = self._clock.now()
        for kind in (_ACCOUNT_FAILED, _ACCOUNT_LATE):
            self._recovered(kind, "account", "the account was read and compared")

    def _observe_account_audit(self, now: datetime) -> Observation:
        allowed = (
            2 * timedelta(seconds=self._composition.config.runtime.account_audit_interval_seconds)
            + _RATE_LIMIT_OBSERVATION_STAND_DOWN_DELTA
        )
        checked = self._account_checked_at
        since = checked or self._serving_since or now
        if now - since > allowed:
            last = "none since start" if checked is None else f"{checked:%H:%M:%S} UTC"
            self._health.hold(
                _ACCOUNT_LATE,
                "account",
                now=now,
                level=logging.WARNING,
                detail=f"last completed {last}",
            )
            return Observation("account audit late", confirmed=False)
        if self._health.is_open(_ACCOUNT_FAILED, "account"):
            return Observation("account audit failing", confirmed=False)
        if checked is None:
            return Observation("account audit unconfirmed", confirmed=False)
        if self._account_observation_stand_down_until is not None:
            return Observation("account audit rate limited", confirmed=False)
        return Observation("account audit ok")

    def _observe_streams(self, now: datetime) -> None:
        quotes = self._streamed_prices
        needed = {
            "orders": self._order_binding,
            "prices": self._market_binding
            if quotes is not None and quotes.expected_streams
            else None,
        }
        for name, binding in needed.items():
            connected = getattr(getattr(binding, "manager", None), "connected", None)
            if connected is True:
                self._health.recover(_STREAM_DOWN, name, "the stream is connected", now=now)
            elif connected is False:
                self._health.hold(
                    _STREAM_DOWN, name, now=now, level=logging.WARNING, grace=SETTLING_GRACE
                )

    def _observe_orders(self, now: datetime) -> None:
        coordinator, ledger = self._coordinator, self._ledger
        if coordinator is None or ledger is None:
            return
        orders = coordinator.orders()
        by_id = {order.client_order_id: order for order in orders}
        for problem in self._health.problems(_ORDER_UNKNOWN):
            order = by_id.get(problem.subject)
            if order is None or order.status.is_terminal:
                self._health.recover(
                    _ORDER_UNKNOWN, problem.subject, "the order reached its end", now=now
                )
            elif (
                order.last_venue_observed_at is not None
                and order.last_venue_observed_at > problem.latest
            ):
                self._health.recover(
                    _ORDER_UNKNOWN, problem.subject, "the venue reported the order", now=now
                )
        for order in orders:
            if order.status is ExecutionStatus.SUBMITTING and order.order_id is None:
                self._health.hold(
                    _ORDER_UNKNOWN,
                    order.client_order_id,
                    now=now,
                    level=logging.ERROR,
                    detail=_order_reference(order.symbol, order.client_order_id),
                    grace=SWEEP_INTERVAL,
                )
        self._observe_refused_orders(by_id, ledger, now)
        self._observe_stops(orders, ledger, now)

    def _observe_refused_orders(
        self,
        orders: Mapping[str, ExecutionOrderSnapshot],
        ledger: LivePositionLedger,
        now: datetime,
    ) -> None:
        for subject, refused in tuple(self._refused_orders.items()):
            order = orders.get(refused.client_order_id)
            if refused.cancel:
                settled = "the order reached its end"
                resolved = order is None or order.status.is_terminal
            else:
                settled = "the position is closed"
                resolved = (
                    not refused.increase
                    and refused.symbol is not None
                    and ledger.position(refused.symbol, refused.strategy_id) is None
                )
            if resolved:
                del self._refused_orders[subject]
                self._health.recover(_ORDER_REFUSED, subject, settled, now=now)

    def _observe_stops(
        self,
        orders: tuple[ExecutionOrderSnapshot, ...],
        ledger: LivePositionLedger,
        now: datetime,
    ) -> None:
        missing: set[str] = set()
        held: set[str] = set()
        for trade in ledger.positions():
            subject = f"{trade.strategy_id} {trade.pair}"
            held.add(subject)
            unprotected = self._unprotected_quantity(trade, orders)
            if unprotected <= NET_TOLERANCE:
                continue
            missing.add(subject)
            refused = trade.get_custom_data("live_venue_protection_shortfall:vsl") is not None
            self._health.hold(
                _STOP_MISSING,
                subject,
                now=now,
                level=logging.ERROR,
                detail=f"{unprotected:g} of {trade.current_amount:g} unprotected",
                grace=timedelta(0) if refused else SETTLING_GRACE,
            )
        for kind in (_STOP_MISSING, _PROTECTION_FAILED):
            for problem in self._health.problems(kind):
                if problem.subject not in held:
                    self._health.recover(kind, problem.subject, "the position is closed", now=now)
        self._health.recover_missing(
            _STOP_MISSING, missing, "the stop is confirmed for the whole position", now=now
        )

    def _unprotected_quantity(
        self, trade: Trade, orders: tuple[ExecutionOrderSnapshot, ...]
    ) -> float:
        protection = stop_protection_of(trade, orders)
        if protection is None or protection.unprotected_quantity <= NET_TOLERANCE:
            return 0.0
        if trade.get_custom_data("live_venue_protection_shortfall:vsl") is not None:
            return protection.unprotected_quantity
        owner = trade.get_custom_data("live_position_order_id:vsl")
        acknowledged = sum(
            order.amount - order.cumulative_filled_quantity
            for order in orders
            if order.client_order_id == owner
            and order.order_id is not None
            and not order.status.is_terminal
            and not order.conditional_triggered
        )
        missing = quantity_difference(protection.requested_quantity, acknowledged)
        if missing <= NET_TOLERANCE:
            return 0.0
        return self._round_down(trade.pair, missing)

    def _observe_trace_log(self, now: datetime) -> None:
        trace = self._trace_log
        if trace is None:
            return
        if trace.lost > self._trace_losses_seen:
            self._problem(
                _TRACE_LOG,
                "records lost",
                level=logging.WARNING,
                detail=f"{trace.lost - self._trace_losses_seen} records",
            )
            self._trace_losses_seen = trace.lost
            self._trace_written_at_loss = trace.written
        elif trace.written > self._trace_written_at_loss:
            for problem in self._health.problems(_TRACE_LOG):
                if problem.subject == "records lost" and now - problem.latest >= timedelta(
                    minutes=1
                ):
                    self._health.recover(
                        _TRACE_LOG,
                        problem.subject,
                        f"writing again, {trace.lost} lost in total",
                        now=now,
                    )
        for subject, failing, evidence in (
            ("rotation failing", trace.rotation_failing, "the file rotated"),
            ("compression failing", trace.archive_failures > 0, "closed files are compressed"),
            ("over its size limit", trace.bytes_over_limit > 0, "back within the limit"),
        ):
            if failing:
                self._health.hold(_TRACE_LOG, subject, now=now, level=logging.WARNING)
            else:
                self._health.recover(_TRACE_LOG, subject, evidence, now=now)

    def _order_event_observed(self, event: ExecutionEvent) -> None:
        identity = event.client_order_id
        if identity is None:
            return
        if event.kind in (ExecutionEventKind.FILL_APPLIED, ExecutionEventKind.TERMINAL_CONFIRMED):
            self._recovered(_FILL_UNRECORDED, identity, "the ledger holds the fill")
        if event.kind is ExecutionEventKind.RECOVERY_REQUIRED:
            self._problem(_ORDER_UNKNOWN, identity, detail=_order_reference(event.symbol, identity))
        elif event.kind not in (
            ExecutionEventKind.SUBMISSION_REGISTERED,
            ExecutionEventKind.CANCEL_REQUESTED,
        ):
            self._recovered(_ORDER_UNKNOWN, identity, f"the venue answered: {event.kind.value}")
        if event.strategy_id != MANUAL_OWNER or event.logical_risk is StrategyRisk.INCREASE:
            return
        subject = _order_subject(MANUAL_OWNER, event.symbol, event.side, event.tag)
        if event.kind is ExecutionEventKind.SUBMISSION_REJECTED:
            self._order_refused(
                subject,
                _RefusedOrder(
                    MANUAL_OWNER, event.symbol, identity, False, False, self._clock.now()
                ),
                "rejected",
            )
        elif event.kind is ExecutionEventKind.ORDER_ACCEPTED:
            self._order_accepted(subject)

    def _order_event_unrecorded(self, event: ExecutionEvent) -> None:
        if event.client_order_id is not None:
            self._problem(
                _FILL_UNRECORDED,
                event.client_order_id,
                detail=_order_reference(event.symbol, event.client_order_id),
            )

    def _order_refused(self, subject: str, refused: _RefusedOrder, cause: str) -> None:
        self._refused_orders[subject] = refused
        self._problem(
            _ORDER_REFUSED,
            subject,
            cause=cause,
            detail=_order_reference(refused.symbol, refused.client_order_id),
        )

    def _order_accepted(self, subject: str) -> None:
        if self._refused_orders.pop(subject, None) is not None:
            self._recovered(_ORDER_REFUSED, subject, "the venue accepted the order")

    def _forget_superseded_entries(self, strategy_id: str, decided_at: datetime) -> None:
        for subject, refused in tuple(self._refused_orders.items()):
            if refused.increase and refused.strategy_id == strategy_id and refused.at < decided_at:
                del self._refused_orders[subject]
                self._health.withdraw(
                    _ORDER_REFUSED,
                    subject,
                    "the next decision did not ask for it again",
                    now=self._clock.now(),
                )

    def _safety_observed(self, status: SafetyStatus) -> None:
        if status.exposure_allowed:
            self._recovered(_ENTRY_HALTED, "safety latch", "the latch is armed")
            return
        unarmed = status.incident_id == UNINITIALIZED_INCIDENT_ID
        self._health.hold(
            _ENTRY_HALTED,
            "safety latch",
            now=self._clock.now(),
            level=logging.WARNING if unarmed else logging.ERROR,
            cause=status.incident_id or status.artifact_status.value,
            detail=status.reason or "",
        )

    def _schedule_startup(self, now: datetime) -> None:
        """Set every timer the run keeps, as the first moments of a run set them.

        The latest closed candle is decided now, as the first tick decided
        it; the lead windows, the coordinator, the audit, the monitor and the
        sweep each take their own moment from here on.
        """

        for strategy in self._composition.strategies:
            self._scheduler.at(
                ("candle", strategy.strategy_id),
                now,
                self._run_candle_close,
                priority=Priority.DECISION,
                label="candle close",
                payload=(strategy.strategy_id, now),
                group="candle",
            )
            self._schedule_lead(strategy, now)
            self._schedule_universe(strategy, now)
        self._scheduler.at(
            ("coordinator",),
            now,
            self._run_coordinator,
            priority=Priority.EVENT,
            label="order deadlines",
        )
        # The start-up reconciliation just read the account; the first
        # periodic audit is an interval away from it.
        self._scheduler.at(
            ("audit",),
            now
            + timedelta(seconds=self._composition.config.runtime.account_audit_interval_seconds),
            self._run_audit,
            priority=Priority.MAINTENANCE,
            label="account audit",
        )
        self._scheduler.at(
            ("monitor",), now, self._run_monitor, priority=Priority.MAINTENANCE, label="monitor"
        )
        self._scheduler.at(
            ("sweep",),
            now + SWEEP_INTERVAL,
            self._run_sweep,
            priority=Priority.MAINTENANCE,
            label="sweep",
        )
        self._schedule_manual(now)
        # The poll stands whether or not a stream is held: under a healthy
        # stream it reads the cached price and costs no request; with the
        # stream down, or never opened, it is what keeps the registered
        # levels watched.
        self._scheduler.at(
            ("prices",),
            now + PRICE_POLL_INTERVAL,
            self._run_price_watch,
            priority=Priority.PROTECT,
            label="price watch",
        )

    def _schedule_round(self, now: datetime) -> None:
        """What a further smoke round asks for now: every close, the audit, the monitor."""

        for strategy in self._composition.strategies:
            self._scheduler.at(
                ("candle", strategy.strategy_id),
                now,
                self._run_candle_close,
                priority=Priority.DECISION,
                label="candle close",
                payload=(strategy.strategy_id, now),
                group="candle",
            )
        self._scheduler.at(
            ("coordinator",),
            now,
            self._run_coordinator,
            priority=Priority.EVENT,
            label="order deadlines",
        )
        self._scheduler.at(
            ("audit",), now, self._run_audit, priority=Priority.MAINTENANCE, label="account audit"
        )
        self._scheduler.at(
            ("monitor",), now, self._run_monitor, priority=Priority.MAINTENANCE, label="monitor"
        )
        self._scheduler.at(
            ("manual",), now, self._run_manual, priority=Priority.MAINTENANCE, label="manual levels"
        )

    def _schedule_manual(self, now: datetime) -> None:
        """Be back for the operator's levels and blocks: on the interval, or when a block begins."""

        when = now + MANUAL_CONVERGE_INTERVAL
        blocks = self._entry_blocks
        begins = None if blocks is None else blocks.next_start()
        if begins is not None:
            when = min(when, max(begins, now))
        self._scheduler.at(
            ("manual",),
            when,
            self._run_manual,
            priority=Priority.MAINTENANCE,
            label="manual levels",
        )

    def _schedule_candle(self, strategy: LiveHandler, now: datetime) -> None:
        # Never sooner than a moment from now: a close that was just decided is
        # not decided again on the same instant.
        when = max(strategy.next_decision_at(self._context_at(now), now), now + COORDINATOR_FLOOR)
        self._scheduler.at(
            ("candle", strategy.strategy_id),
            when,
            self._run_candle_close,
            priority=Priority.DECISION,
            label="candle close",
            payload=(strategy.strategy_id, when),
            group="candle",
        )

    def _pull_candle_forward(self, strategy: LiveHandler, now: datetime) -> None:
        """Bring the strategy's next close forward if it now wants one sooner.

        Never later: a close standing due is not put off by a settlement that
        happened to run first, which is how a candle would go undecided.
        """

        wanted = max(strategy.next_decision_at(self._context_at(now), now), now + COORDINATOR_FLOOR)
        standing = self._scheduler.timer_at(("candle", strategy.strategy_id))
        if standing is not None and standing <= wanted:
            return
        self._scheduler.at(
            ("candle", strategy.strategy_id),
            wanted,
            self._run_candle_close,
            priority=Priority.DECISION,
            label="candle close",
            payload=(strategy.strategy_id, wanted),
            group="candle",
        )

    def _schedule_lead(self, strategy: LiveHandler, now: datetime) -> None:
        next_lead_at = getattr(strategy, "next_lead_at", None)
        when = next_lead_at(now) if callable(next_lead_at) else None
        if when is None:
            return
        # A window asked for this instant is over: a handler that answered
        # without recording it must not be asked for the same window again.
        if self._scheduler.running is not None and when <= now:
            when = now + COORDINATOR_FLOOR
        self._scheduler.at(
            ("lead", strategy.strategy_id),
            max(when, now),
            self._run_lead,
            priority=Priority.DECISION,
            label="lead entry",
            payload=(strategy.strategy_id, when),
            group="lead",
        )

    def _schedule_universe(self, strategy: LiveHandler, now: datetime) -> None:
        next_refresh = getattr(strategy, "next_universe_refresh_at", None)
        when = next_refresh() if callable(next_refresh) else None
        if when is None:
            return
        self._scheduler.at(
            ("universe", strategy.strategy_id),
            max(when, now),
            self._run_universe,
            priority=Priority.MAINTENANCE,
            label="universe refresh",
            payload=strategy.strategy_id,
        )

    def _schedule_coordinator(self, now: datetime) -> None:
        """Ask the coordinator when it next has something to do, and be there."""

        coordinator = self._coordinator
        next_due_at = getattr(coordinator, "next_due_at", None)
        if coordinator is None or not callable(next_due_at):
            return
        when = next_due_at(now)
        if when is None:
            self._scheduler.cancel(("coordinator",))
            return
        # Never in a hot loop: an order due that a look cannot settle is due
        # again at once, and the floor is what keeps that from spinning. And
        # never pushed back: a timer already set for an earlier moment stands,
        # or a price stream pushing faster than the floor would move the
        # deadline ahead of itself forever.
        target = max(when, now + COORDINATOR_FLOOR)
        standing = self._scheduler.timer_at(("coordinator",))
        if standing is not None and standing <= target:
            # Earlier, or already due and about to run: left as it is.
            return
        self._scheduler.at(
            ("coordinator",),
            target,
            self._run_coordinator,
            priority=Priority.EVENT,
            label="order deadlines",
        )

    def _prices_moved(self, price: MarkPrice) -> None:
        """A pushed price: have the watch look, no sooner than its spacing allows.

        Called on every message of every subscribed stream. One timer stands
        for all of them, and it is never set closer than `PRICE_WATCH_SPACING`
        to the last look, so a busy stream cannot keep a decision waiting
        behind an endless run of watches.
        """

        when = max(self._clock.now(), self._price_watch_after)
        standing = self._scheduler.timer_at(("prices",))
        if standing is not None and standing <= when:
            return
        self._scheduler.at(
            ("prices",),
            when,
            self._run_price_watch,
            priority=Priority.PROTECT,
            label="price watch",
        )

    def _enqueue_order_update(
        self, apply: Callable[[ExchangeOrder], Awaitable[None]], update: ExchangeOrder
    ) -> None:
        """Put a pushed order update through the queue, in the order it arrived."""

        self._order_update_sequence += 1

        async def run(now: datetime, payloads: tuple[Any, ...]) -> None:
            await apply(update)
            if (
                self._trade_store is not None
                and self._ledger is not None
                and self._coordinator is not None
            ):
                from ohlryn.application.live.external_manual_orders import observe_account_order

                await self._bind_external_order_symbols([update.symbol])
                symbol = self._instrument_symbols.canonical(update.symbol)
                row = await observe_account_order(
                    self._trade_store,
                    self._ledger,
                    self._coordinator,
                    update,
                    symbol,
                    path="ws",
                )
                self._external_account_orders[(symbol, update.order_family, update.order_id)] = row

        self._scheduler.post(
            ("order-update", self._order_update_sequence),
            run,
            priority=Priority.PROTECT,
            label="order update",
        )

    def _stream_reconnected(self, epoch: int) -> None:
        """The order stream came back on a new socket; reconcile the gap it left."""

        self._scheduler.post(
            ("reconnect",),
            self._run_reconnected,
            priority=Priority.PROTECT,
            label="stream reconnection",
            payload=epoch,
        )

    def _context_at(self, now: datetime) -> LiveContext:
        context = self._live_context
        if context is None:
            raise RuntimeError("the live context is not open")
        return replace(context, now=now)

    # ---- tasks -----------------------------------------------------------

    async def _run_candle_close(self, now: datetime, payloads: tuple[Any, ...]) -> None:
        strategies = self._strategies_named(payload[0] for payload in payloads)
        scheduled = {payload[0]: payload[1] for payload in payloads}
        try:
            await self._decide(strategies, "candle", now, scheduled=scheduled)
        finally:
            after = self._clock.now()
            for strategy in strategies:
                self._schedule_candle(strategy, after)
            self._schedule_coordinator(after)
            self._revision += 1

    async def _run_lead(self, now: datetime, payloads: tuple[Any, ...]) -> None:
        strategies = self._strategies_named(payload[0] for payload in payloads)
        scheduled = {payload[0]: payload[1] for payload in payloads}
        try:
            await self._decide(strategies, "lead", now, scheduled=scheduled)
        finally:
            after = self._clock.now()
            for strategy in strategies:
                self._schedule_lead(strategy, after)
            self._schedule_coordinator(after)
            self._revision += 1

    async def _run_price_watch(self, now: datetime, payloads: tuple[Any, ...]) -> None:
        self._price_watch_after = now + PRICE_WATCH_SPACING
        coordinator, safety = self._coordinator, self._safety
        if coordinator is None or safety is None:
            return
        context = self._context_at(now)
        try:
            for strategy in self._composition.strategies:
                watch = getattr(strategy, "watch_prices", None)
                if not callable(watch):
                    continue
                try:
                    commands = await watch(context)
                except Exception:
                    logger.exception(
                        "strategy %s could not hold its levels against the price",
                        strategy.strategy_id,
                    )
                    _mark_work_failed("strategy_exception")
                    self._problem(
                        _STRATEGY_FAILED,
                        f"{strategy.strategy_id} price watch",
                        already_logged=True,
                    )
                    continue
                self._recovered(
                    _STRATEGY_FAILED,
                    f"{strategy.strategy_id} price watch",
                    "it watched the price again",
                )
                if commands:
                    await self._apply_commands(
                        coordinator,
                        safety,
                        strategy,
                        commands,
                        now,
                        context,
                        allow_increase=self._exposure_ready,
                    )
        finally:
            # The poll stands whether or not a stream is held -- behind a
            # price that was pushed while this watch ran, which set its own,
            # earlier timer and must not be put off by the poll's.
            poll_at = now + PRICE_POLL_INTERVAL
            standing = self._scheduler.timer_at(("prices",))
            if standing is None or standing > poll_at:
                self._scheduler.at(
                    ("prices",),
                    poll_at,
                    self._run_price_watch,
                    priority=Priority.PROTECT,
                    label="price watch",
                )
            self._schedule_coordinator(self._clock.now())

    async def _run_protect_filled(self, now: datetime, payloads: tuple[Any, ...]) -> None:
        coordinator, safety = self._coordinator, self._safety
        if coordinator is None or safety is None:
            return
        try:
            await self._protect_filled(coordinator, safety)
        finally:
            self._schedule_coordinator(self._clock.now())

    async def _run_protection_retry(self, now: datetime, payloads: tuple[Any, ...]) -> None:
        self._protection_due.update(payloads)
        await self._run_protect_filled(now, ())

    def _schedule_portfolio_retry(self, strategy: LiveHandler) -> None:
        # A target that stopped short asks to be tried again at a moment no
        # fill or candle is bound to reach: a half-hour candle would hold the
        # rest of a rebalance that long behind a venue a second late.
        retry_at = getattr(strategy, "portfolio_retry_at", None)
        if not callable(retry_at):
            return
        key = ("portfolio-retry", strategy.strategy_id)
        at = cast(PortfolioHandler, strategy).portfolio_retry_at()
        if at is None or at <= self._clock.now():
            self._scheduler.cancel(key)
            return
        self._scheduler.at(
            key,
            at,
            self._run_portfolio_retry,
            priority=Priority.EVENT,
            label="portfolio retry",
            payload=strategy.strategy_id,
        )

    async def _run_portfolio_retry(self, now: datetime, payloads: tuple[Any, ...]) -> None:
        self._portfolio_resume_ids.update(payloads)
        await self._run_resume_portfolios(now, ())

    async def _run_resume_portfolios(self, now: datetime, payloads: tuple[Any, ...]) -> None:
        coordinator, safety = self._coordinator, self._safety
        if coordinator is None or safety is None or self._live_context is None:
            return
        try:
            await self._resume_portfolios(coordinator, safety, self._live_context)
        finally:
            self._schedule_coordinator(self._clock.now())

    async def _run_coordinator(self, now: datetime, payloads: tuple[Any, ...]) -> None:
        """Settle what the coordinator has due: deadlines, confirmations, the outbox."""

        coordinator = self._coordinator
        if coordinator is None:
            return
        try:
            if self._composition.gate.orders_enabled:
                healthy = self._order_stream_healthy()
                coordinator.poll_resting_every(self._safety_net() if healthy else None)
                # While the stream is healthy a difference the routine poll
                # of a resting order finds is an update the stream did not
                # push. It is applied -- the ledger is right again now, not at
                # the next reconnection -- and announced, so it is never
                # corrected quietly. With the stream down the poll is what the
                # run learns from, and it applies as it always has.
                changed = await coordinator.tick(
                    now,
                    hold_resting_polls=self._lead_window_open(now) and healthy,
                    announce_resting_polls=healthy,
                )
                await self._announce_order_mismatches(coordinator)
                for order in changed:
                    await self._after_order_change(order.symbol, order)
                context = self._live_context
                if context is not None:
                    await self._resume_operator_commands(context, now)
            else:
                # ``tick`` ends by asking the venue to cancel a due order, which
                # a read-only run has no capability to do. Skipping it entirely
                # would also stop *observing*, though -- a recovered order that
                # fills would never be applied and never reach the event log --
                # so the reading half is driven here instead.
                await self._observe(coordinator)
        except Exception:
            logger.exception("live order reconciliation failed")
            self._problem(_TASK_FAILED, "order reconciliation", already_logged=True)
        else:
            self._recovered(_TASK_FAILED, "order reconciliation", "it ran again without failing")
        finally:
            self._schedule_coordinator(self._clock.now())
            self._revision += 1

    async def _announce_order_mismatches(self, coordinator: LiveExecutionCoordinator) -> None:
        """Say what a routine poll found of a resting order that the stream had not pushed."""

        taken = getattr(coordinator, "take_observed_mismatches", None)
        if not callable(taken):
            return
        for mismatch in taken():
            seen = (mismatch.seen_status, mismatch.seen_filled)
            if self._announced_order_mismatches.get(mismatch.client_order_id) == seen:
                continue
            self._announced_order_mismatches[mismatch.client_order_id] = seen
            held = f"{mismatch.known_status.value} with {mismatch.known_filled:g} filled"
            if mismatch.seen_status is None:
                await self._alert(
                    f"⚠️ {mismatch.symbol}: a routine poll found the venue listing nothing under "
                    f"order {mismatch.client_order_id}, which this run holds as {held}. "
                    "Nothing is applied from that: the order is asked about again before "
                    "anything is decided on it"
                )
                continue
            await self._alert(
                f"⚠️ {mismatch.symbol}: a routine poll found the venue reporting order "
                f"{mismatch.client_order_id} as {mismatch.seen_status.value} with "
                f"{mismatch.seen_filled or 0.0:g} filled, while this run held it as {held}. "
                "The order stream is healthy, so this is an update it did not push. "
                "What the venue reports is applied to the ledger now"
            )

    async def _run_reconnected(self, now: datetime, payloads: tuple[Any, ...]) -> None:
        """Reconcile every open order and the account after the stream came back."""

        coordinator = self._coordinator
        context = self._live_context
        if coordinator is None or context is None or not self._stream_connected():
            return
        # The socket now, not the one that was announced: a flapping stream
        # announces several, and the reconciliation covers whichever is up.
        current = self._order_stream_epoch()
        epoch = current if current is not None else max(int(payload) for payload in payloads)
        logger.info(
            "the order stream reconnected (socket %d); reconciling the gap it left before "
            "any order that adds exposure is let through",
            epoch,
        )
        try:
            await self._reconcile_stream_gap(coordinator)
            await self._observe_account(coordinator, context.ledger, orders=True, advisory=False)
        except ExchangeRateLimited as refusal:
            logger.warning(
                "the venue refused the reconnection audit for request rate (%s); exposure "
                "stays held and the audit is tried again",
                refusal,
            )
            self._scheduler.at(
                ("reconnect-retry",),
                now + _RATE_LIMIT_OBSERVATION_STAND_DOWN_DELTA,
                self._run_reconnected,
                priority=Priority.PROTECT,
                label="stream reconnection",
                payload=epoch,
            )
            return
        except Exception:
            logger.exception("could not reconcile after the order stream reconnected")
            self._problem(_TASK_FAILED, "stream gap reconciliation", already_logged=True)
            self._scheduler.at(
                ("reconnect-retry",),
                now + timedelta(seconds=_MIN_SECONDS_BETWEEN_FORCED_AUDITS),
                self._run_reconnected,
                priority=Priority.PROTECT,
                label="stream reconnection",
                payload=epoch,
            )
            return
        # A replacement or lost subscription during the reads leaves another
        # gap. Its ACK/listener or the epoch sweep will request the next audit.
        if not self._stream_connected() or self._order_stream_epoch() != epoch:
            return
        self._account_audited_stream_epoch = epoch
        self._account_audited_at = time.monotonic()
        self._orders_audited_at = self._account_audited_at
        self._audit_ok = True
        self._account_checked()
        self._recovered(_TASK_FAILED, "stream gap reconciliation", "the gap is reconciled")
        self._scheduler.cancel(("reconnect-retry",))
        self._schedule_coordinator(self._clock.now())
        self._revision += 1

    async def _run_safety(self, now: datetime, payloads: tuple[Any, ...]) -> None:
        coordinator, safety = self._coordinator, self._safety
        if coordinator is None or safety is None:
            return
        await self._converge_safety(coordinator, safety)
        self._schedule_coordinator(self._clock.now())
        self._revision += 1

    async def _run_audit(self, now: datetime, payloads: tuple[Any, ...]) -> None:
        """Observe the account on its interval, out of the way of a lead window."""

        closing = self._lead_window_closing(now)
        if closing is not None and self._audit_is_routine():
            # A round trip the early decision would wait behind. Held for the
            # window and taken straight after it. Only the routine is held: a
            # reason to look now -- a failed audit, a book read the stream
            # asked for, a stand-down just ended -- is never held.
            self._scheduler.at(
                ("audit",),
                closing + CANDLE_CLOSE_GRACE,
                self._run_audit,
                priority=Priority.MAINTENANCE,
                label="account audit",
            )
            return
        interval = timedelta(
            seconds=self._composition.config.runtime.account_audit_interval_seconds
        )
        try:
            outcome = await self._audit(now)
        finally:
            later = self._clock.now()
            stand_down = self._account_observation_stand_down_until
            if stand_down is not None:
                wait = max(stand_down - time.monotonic(), 0.0)
                when = later + timedelta(seconds=wait)
            else:
                when = later + interval
            self._scheduler.at(
                ("audit",),
                when,
                self._run_audit,
                priority=Priority.MAINTENANCE,
                label="account audit",
            )
            self._revision += 1
        if outcome is AccountObservation.FRESH:
            self._schedule_coordinator(self._clock.now())

    async def _run_monitor(self, now: datetime, payloads: tuple[Any, ...]) -> None:
        monitor, context = self._monitor, self._live_context
        if monitor is None or context is None:
            return
        try:
            await self._sync_held_prices(context)
            interval = (
                self._safety_net() if self._order_stream_healthy() else _MONITOR_ACCOUNT_INTERVAL
            )
            monitor.observe_account_every(interval)
            await self._record(
                lambda: monitor.capture(
                    at=now,
                    market=context.market,
                    strategies=cast(Sequence[MonitorStrategy], self._composition.strategies),
                    live_symbols=tuple(trade.pair for trade in context.ledger.positions()),
                )
            )
            try:
                await self._follow_account()
            except Exception:
                # The last capital stands; the next reading is tried again.
                logger.exception("could not size strategies from this account reading")
            await self._observe_balance()
            await self._record(self._record_capital)
        finally:
            self._scheduler.at(
                ("monitor",),
                self._clock.now() + min(interval, MONITOR_INTERVAL_CEILING),
                self._run_monitor,
                priority=Priority.MAINTENANCE,
                label="monitor",
            )
            self._revision += 1

    async def _observe_balance(self) -> None:
        value = (await self._market.read()).value
        if value is None:
            return
        if value.account.availability is Availability.UNKNOWN:
            self._health.hold(
                _BALANCE_UNREAD,
                "account",
                now=self._clock.now(),
                level=logging.WARNING,
                detail="" if value.account.reason is None else value.account.reason.value,
            )
        elif value.account.availability is Availability.AVAILABLE:
            self._recovered(_BALANCE_UNREAD, "account", "the balance was read")

    async def _run_manual(self, now: datetime, payloads: tuple[Any, ...]) -> None:
        coordinator, safety = self._coordinator, self._safety
        try:
            await self._converge_manual_exits()
            if coordinator is not None and safety is not None:
                await self._converge_entry_blocks(coordinator, safety)
        finally:
            self._schedule_manual(self._clock.now())
            self._schedule_coordinator(self._clock.now())
            self._revision += 1

    async def _run_universe(self, now: datetime, payloads: tuple[Any, ...]) -> None:
        context, costs = self._live_context, self._costs
        if context is None or costs is None:
            return
        strategies = self._strategies_named(payloads)
        try:
            await self._refresh_dynamic_universes(
                self._composition.venue, costs, context, now, only=strategies
            )
            await self._sync_held_prices(context)
        finally:
            after = self._clock.now()
            for strategy in strategies:
                self._schedule_universe(strategy, after)
            self._revision += 1

    async def _run_sweep(self, now: datetime, payloads: tuple[Any, ...]) -> None:
        """Say the run is alive, and look for anything that should have run and has not.

        Internal state only: no venue is asked. Every moment the run keeps is
        a timer it registered itself, so what this finds is a timer that was
        not registered -- a defect -- and it registers it now, says so in the
        log and to the operator, and counts it. A healthy run finds nothing.
        """

        recorder = self._recorder
        try:
            if recorder is not None:
                await self._record(lambda: recorder.heartbeat(at=now, counters=self._counters()))
            overdue = self._overdue_work(now)
            for label, key, run, priority, payload in overdue:
                logger.warning(
                    "internal sweep: %s was due and had no timer; running it now. This is a "
                    "scheduling defect, not a venue problem",
                    label,
                )
                self._sweep_recovered += 1
                self._problem(
                    _TASK_OVERDUE,
                    label.split(" for ")[0],
                    level=logging.WARNING,
                    already_logged=True,
                )
                self._scheduler.at(key, now, run, priority=priority, label=label, payload=payload)
            if overdue:
                _mark_work_failed("overdue_work")
                await self._alert(
                    f"⚠️ The run's internal sweep found {len(overdue)} overdue item(s) with no "
                    f"timer and ran them: {', '.join(item[0] for item in overdue)}. "
                    "Nothing was lost, but this is a scheduling defect worth a look."
                )
            await self._sweep_safety(now)
            self._sweep_stream_epoch()
        finally:
            self._scheduler.at(
                ("sweep",),
                self._clock.now() + SWEEP_INTERVAL,
                self._run_sweep,
                priority=Priority.MAINTENANCE,
                label="sweep",
            )
            self._revision += 1

    def _overdue_work(self, now: datetime) -> list[tuple[str, Hashable, Run, Priority, Any]]:
        """Every moment this run should have a timer for, and has not."""

        scheduler = self._scheduler
        found: list[tuple[str, Hashable, Run, Priority, Any]] = []
        tolerance = SWEEP_TOLERANCE
        context = self._live_context
        for strategy in self._composition.strategies:
            key = ("candle", strategy.strategy_id)
            if scheduler.timer_at(key) is None and context is not None:
                found.append(
                    (
                        f"candle close for {strategy.strategy_id}",
                        key,
                        self._run_candle_close,
                        Priority.DECISION,
                        (strategy.strategy_id, now),
                    )
                )
            next_lead_at = getattr(strategy, "next_lead_at", None)
            if callable(next_lead_at):
                lead_key = ("lead", strategy.strategy_id)
                due = next_lead_at(now)
                if (
                    due is not None
                    and due <= now - tolerance
                    and scheduler.timer_at(lead_key) is None
                ):
                    found.append(
                        (
                            f"lead entry for {strategy.strategy_id}",
                            lead_key,
                            self._run_lead,
                            Priority.DECISION,
                            (strategy.strategy_id, due),
                        )
                    )
        coordinator = self._coordinator
        if coordinator is not None:
            due = coordinator.next_due_at(now)
            if (
                due is not None
                and due <= now - tolerance
                and scheduler.timer_at(("coordinator",)) is None
            ):
                found.append(
                    (
                        "order deadlines",
                        ("coordinator",),
                        self._run_coordinator,
                        Priority.EVENT,
                        None,
                    )
                )
        if scheduler.timer_at(("audit",)) is None:
            found.append(("account audit", ("audit",), self._run_audit, Priority.MAINTENANCE, None))
        if scheduler.timer_at(("manual",)) is None:
            found.append(
                ("manual levels", ("manual",), self._run_manual, Priority.MAINTENANCE, None)
            )
        if self._monitor is not None and scheduler.timer_at(("monitor",)) is None:
            found.append(("monitor", ("monitor",), self._run_monitor, Priority.MAINTENANCE, None))
        if scheduler.timer_at(("prices",)) is None:
            found.append(
                ("price watch", ("prices",), self._run_price_watch, Priority.PROTECT, None)
            )
        if self._protection_due and not scheduler.has_events:
            found.append(
                (
                    "protection after fill",
                    ("protect",),
                    self._run_protect_filled,
                    Priority.PROTECT,
                    None,
                )
            )
        if self._portfolio_resume_ids and not scheduler.has_events:
            found.append(
                (
                    "portfolio resume",
                    ("portfolio",),
                    self._run_resume_portfolios,
                    Priority.EVENT,
                    None,
                )
            )
        return found

    async def _sweep_safety(self, now: datetime) -> None:
        """Converge on a halt latched from outside -- an operator CLI with no API to reach."""

        safety = self._safety
        if safety is None or not self._composition.gate.orders_enabled:
            return
        try:
            status = await safety.status()
        except Exception:
            logger.exception("the sweep could not read the safety latch")
            _mark_work_failed("safety_unreadable")
            self._problem(_LATCH_UNREAD, "safety latch", already_logged=True)
            return
        self._recovered(_LATCH_UNREAD, "safety latch", "it was read again")
        self._safety_observed(status)
        incident = status.incident_id
        if status.exposure_allowed:
            self._converged_incident = None
            return
        if incident is not None and incident != self._converged_incident:
            logger.warning(
                "the safety latch is closed (incident %s) and this run has not converged on "
                "it; cancelling resting entry orders now",
                incident,
            )
            self._scheduler.post(
                ("safety",), self._run_safety, priority=Priority.PROTECT, label="safety convergence"
            )
            self._converged_incident = incident

    def _sweep_stream_epoch(self) -> None:
        """Catch a socket that was replaced without the manager announcing it."""

        epoch = self._order_stream_epoch()
        if (
            not self._stream_connected()
            or epoch is None
            or epoch == self._account_audited_stream_epoch
        ):
            return
        if self._scheduler.timer_at(("reconnect-retry",)) is not None:
            return
        logger.warning(
            "internal sweep: the order stream is on socket %d and the last reconciliation "
            "covered socket %s; reconciling now",
            epoch,
            self._account_audited_stream_epoch,
        )
        self._sweep_recovered += 1
        self._stream_reconnected(epoch)

    def _strategies_named(self, ids: Iterable[str]) -> list[LiveHandler]:
        wanted = set(ids)
        return [
            strategy for strategy in self._composition.strategies if strategy.strategy_id in wanted
        ]

    def _lead_window_closing(self, now: datetime) -> datetime | None:
        closings = [
            closing
            for strategy in self._composition.strategies
            if callable(lead_window_closing := getattr(strategy, "lead_window_closing", None))
            and (closing := lead_window_closing(now)) is not None
        ]
        return min(closings) if closings else None

    def _lead_window_open(self, now: datetime) -> bool:
        return self._lead_window_closing(now) is not None

    # ---- deciding --------------------------------------------------------

    async def _decide(
        self,
        strategies: Sequence[LiveHandler],
        trigger: str,
        now: datetime,
        *,
        scheduled: Mapping[str, datetime] | None = None,
        portfolio_only: frozenset[str] | None = None,
    ) -> None:
        """Ask these strategies at once and submit what they answer one at a time.

        ``trigger`` names the door: ``candle`` is the closed candle,
        ``lead`` the entry decided ahead of the close, ``portfolio`` a
        portfolio target carried on after a fill. Every strategy decides at
        once: reading candles and deciding does not wait on another
        strategy's reads, decision or submission, and the candles they share
        are read once. Submitting is one at a time, in the order decisions
        end: the gate an order passes reads what the account holds and has
        asked for, so it must see every order submitted before it.
        """

        coordinator, safety = self._coordinator, self._safety
        base = self._live_context
        if coordinator is None or safety is None or base is None:
            return
        context = LiveContext(
            now=now,
            market=base.market,
            order_book=base.order_book,
            orders_enabled=base.orders_enabled,
            store=base.store,
            ledger=base.ledger,
        )
        self._live_context = context
        if self._operator_control is not None and self._operator_control.store.status()["paused"]:
            return
        allow_increase = self._exposure_ready
        ticked: set[str] = set()
        submission = asyncio.Lock()
        broken: list[BaseException] = []
        timings = self._decision_timings

        async def submit(strategy: LiveHandler, commands: Sequence[OrderCommand]) -> None:
            if broken:
                # A submission that broke ends the round, as it did when
                # strategies took turns. What broke may be what keeps entries
                # closed -- a safety halt that could not be recorded -- so no
                # strategy still waiting its turn is let in on the way down.
                logger.error(
                    "strategy %s: not submitting this round's orders after an earlier "
                    "submission failed",
                    strategy.strategy_id,
                )
                return
            try:
                await self._apply(
                    coordinator,
                    safety,
                    strategy,
                    commands,
                    now,
                    context,
                    allow_increase=allow_increase,
                )
                ticked.add(strategy.strategy_id)
                timings[(strategy.strategy_id, trigger)]["submitted_at"] = self._clock.now()
                if trigger == "candle":
                    self._forget_superseded_entries(strategy.strategy_id, now)
                # Inside the same turn, so a fill this submission made is
                # protected before the next strategy's orders are let in --
                # through the same gate, so its failures end the turns still
                # waiting too. A strategy still deciding is not asked: a handler
                # is not re-entrant, and its own close reconciles its stop.
                await self._protect_filled(coordinator, safety, ticked=frozenset(ticked))
            except BaseException as exc:
                broken.append(exc)
                raise

        @traced(TraceStage.STRATEGY_DECISION)
        async def decide(strategy: LiveHandler) -> Sequence[OrderCommand] | None:
            trace = trace_current(TraceStage.STRATEGY_DECISION)
            if trace is not None:
                trace["ohlryn.strategy.trigger"] = trigger
            if self._read_paused() is True:
                # Paused by a request while this round was asking strategies:
                # one that has not started deciding is not asked. What the
                # others answer is still sent, entries excepted -- see
                # `_apply_commands`.
                if trace is not None:
                    trace["ohlryn.strategy.result"] = "paused"
                return None
            timing: dict[str, Any] = {
                "trigger": trigger,
                "scheduled_at": None if scheduled is None else scheduled.get(strategy.strategy_id),
                "started_at": self._clock.now(),
                "decided_at": None,
                "submitted_at": None,
            }
            timings[(strategy.strategy_id, trigger)] = timing
            token = getattr(strategy, "portfolio_resume_token", None)
            before = token() if portfolio_only is None and callable(token) else None
            try:
                if portfolio_only is not None:
                    answer = await cast(PortfolioHandler, strategy).resume_portfolio(context)
                elif trigger == "lead":
                    answer = await cast(LeadingHandler, strategy).on_lead(context)
                else:
                    answer = await strategy.on_candle_close(context)
            except Exception:
                # One strategy's failure is not a reason to stop managing
                # another's orders, or to drop the round that reconciles them.
                if trace is not None:
                    trace["error.type"] = "strategy_exception"
                logger.exception("strategy %s failed to decide (%s)", strategy.strategy_id, trigger)
                self._problem(
                    _STRATEGY_FAILED, f"{strategy.strategy_id} {trigger}", already_logged=True
                )
                return None
            self._recovered(
                _STRATEGY_FAILED, f"{strategy.strategy_id} {trigger}", "it decided again"
            )
            if not answer and before is not None and callable(token) and token() != before:
                # A turn that moved the target on without sending anything has
                # no fill coming to wake it, and the next candle may be a
                # session away. It goes on as a fill's turn would.
                self._portfolio_resume_ids.add(strategy.strategy_id)
                self._scheduler.post(
                    ("portfolio",),
                    self._run_resume_portfolios,
                    priority=Priority.EVENT,
                    label="portfolio resume",
                )
            self._schedule_portfolio_retry(strategy)
            timing["decided_at"] = self._clock.now()
            logger.info(
                "decision timing: strategy=%s trigger=%s scheduled=%s started=%s decided=%s "
                "commands=%d",
                strategy.strategy_id,
                trigger,
                None if timing["scheduled_at"] is None else timing["scheduled_at"].isoformat(),
                timing["started_at"].isoformat(),
                timing["decided_at"].isoformat(),
                len(answer),
            )
            if trace is not None:
                trace["ohlryn.strategy.result"] = "commands" if answer else "no_commands"
                for command in answer:
                    if isinstance(command, SubmitOrder):
                        with trace_span(TraceStage.ORDER_PLANNED) as planned:
                            planned["ohlryn.order.key"] = trace_key(
                                "order", command.intent.client_order_id
                            )
                            planned["ohlryn.order.role"] = command.intent.role.value
            return answer

        async def decide_and_submit(strategy: LiveHandler) -> None:
            if getattr(strategy, "decides_from_the_account", False):
                # A decision that reads the whole account -- the venue's net
                # position, the balance, every strategy's pending margin --
                # would read another strategy's order half-submitted. It
                # decides between submissions instead, and submits in the
                # same turn.
                async with submission:
                    commands = await decide(strategy)
                    if commands is not None:
                        await submit(strategy, commands)
                        # Admitting the orders reads the account again, and
                        # can stop the target short with a retry of its own.
                        self._schedule_portfolio_retry(strategy)
                return
            commands = await decide(strategy)
            if commands is None:
                return
            async with submission:
                await submit(strategy, commands)

        outcomes = await asyncio.gather(
            *(
                decide_and_submit(strategy)
                for strategy in strategies
                if portfolio_only is None or strategy.strategy_id in portfolio_only
            ),
            return_exceptions=True,
        )
        failures = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
        for failure in failures[1:]:
            logger.error("another submission also failed this round", exc_info=failure)
        if failures:
            raise failures[0]

    async def _attached(self, stack: AsyncExitStack) -> None:
        """Run every attached service beside the loop, and take it down with the loop.

        Each gets its own task so one failing cannot take the others with it,
        and the stack cancels them on the way out -- before the runtime
        directory is released, so none of them outlives the claim it answers
        for. A service that fails is reported rather than swallowed: an
        observation endpoint that died at start-up looks exactly like one that
        is merely quiet, and an operator would go on trusting it.
        """

        for service in self._services:
            task = asyncio.create_task(service.serve())
            stack.push_async_callback(_cancel_service, task)

    async def _follow_account(self) -> None:
        """Hand each strategy the wallet balance the monitor just read.

        The monitor already reads the account on its own interval for the
        screen and the capital history; sizing follows that reading rather
        than asking the venue again. A reading the monitor could not take
        leaves the last capital standing -- an unknown balance is not a zero
        one.
        """

        monitoring = await self._market.read()
        value = monitoring.value
        account = None if value is None else value.account
        if account is None or account is self._capital_followed or account.value is None:
            return
        self._capital_followed = account
        at = self._clock.now()
        for strategy in self._composition.strategies:
            follow = getattr(strategy, "follow_account", None)
            if callable(follow):
                follow(
                    account.value.wallet_balance,
                    at=at,
                    unrealized_pnl=account.value.unrealized_pnl,
                )

    async def _record_capital(self) -> None:
        """Record the account's worth when what it is read from has changed.

        The account's worth is durable evidence, not an observation artefact:
        a single reading answers "how much is there now", and only the series
        answers "how far below its peak". It goes in the same file as the
        trades that moved it, so a run keeps one database rather than two.

        The monitor re-reads the account and its cash flows on their own
        intervals and hands back the same reading in between, so a reading
        held by identity is one already recorded. The store's own comparison
        still decides what a new reading adds.
        """

        if self._trade_store is None:
            return
        strategies = self._strategy_capital()
        monitoring = await self._market.read()
        value = monitoring.value
        account = None if value is None else value.account
        cash_flows = None if value is None else value.cash_flows
        recorded = self._capital_recorded
        if (
            recorded is not None
            and recorded[0] is account
            and recorded[1] is cash_flows
            and recorded[2] == strategies
        ):
            return
        await self._trade_store.record_capital(_capital_section(monitoring, strategies))
        self._capital_recorded = (account, cash_flows, strategies)

    def _strategy_capital(self) -> list[dict[str, Any]]:
        return [
            {"strategy_id": strategy.strategy_id, **observe()}
            for strategy in self._composition.strategies
            if callable(observe := getattr(strategy, "capital_observation", None))
        ]

    async def _observation_document(self, context: LiveContext) -> Mapping[str, Any]:
        # Everything that reads trading state is read here, before the first
        # await: a task can run between two awaits, and a document whose
        # strategies were read either side of one would describe no moment at
        # all. What is awaited below is read on its own cadence.
        strategies = []
        for strategy in self._composition.strategies:
            observe = getattr(strategy, "operator_observation", None)
            if callable(observe):
                strategies.append(observe(context))
        capital = [{"strategy_id": item["strategy_id"], **item["capital"]} for item in strategies]
        manual = self._manual_observation(context)
        entry_blocks = [] if self._entry_blocks is None else self._entry_blocks.history()
        schedule = self._schedule_observation()
        market_expected = (
            [] if self._streamed_prices is None else list(self._streamed_prices.expected_streams)
        )
        order_expected = (
            [] if self._order_binding is None else list(self._order_binding.subscriptions)
        )
        monitoring = await self._market.read()
        if self._trade_store is not None and manual["holdings"]:
            confirmed = await self._trade_store.confirmed_commissions(
                [row["position_id"] for row in manual["holdings"]]
            )
            for row in manual["holdings"]:
                fees = confirmed.get(row["position_id"])
                if fees is not None:
                    row["fees"] = fees
                    row["fees_confirmed"] = True
        return {
            "strategies": strategies,
            "streams": {
                "market": await self._stream_observation(self._market_binding, market_expected),
                "orders": await self._stream_observation(self._order_binding, order_expected),
            },
            "capital": _capital_section(monitoring, capital),
            "manual": manual,
            "entry_blocks": entry_blocks,
            "schedule": schedule,
        }

    def _account_order_page(self):
        from ohlryn.application.live.account_order_view import account_order_window

        rows, truncated = account_order_window(self._external_account_orders.values())
        return rows, truncated or self._external_order_history_truncated

    def _retain_account_orders(self):
        rows, truncated = self._account_order_page()
        self._external_order_history_truncated = truncated
        self._external_account_orders = {
            (row["instrument_id"], row["order_family"], row["venue_order_id"]): row for row in rows
        }

    def _manual_observation(self, context: LiveContext) -> dict[str, Any]:
        """The operator's own holdings, orders and account, and what nobody explains.

        A difference is measured against the latest audit's reading, so it can
        trail a fill by one audit; registering one is compare-and-set against a
        fresh read, never against this.
        """

        ledger = context.ledger
        observed = self._observed_positions
        wallet, unrealized = self._account_reading()
        exits = self._manual_exits
        holdings = []
        for trade in ledger.manual_positions():
            position = observed.get(trade.pair)
            mark = position.mark_price if position is not None else None
            levels = [] if exits is None else exits.working(trade.pair)
            assessed = stop_risk(trade, levels)
            strategies = ledger.strategy_net(trade.pair)
            holdings.append(
                {
                    "position_id": trade.id,
                    "instrument_id": trade.pair,
                    "side": trade.side.name.lower(),
                    "amount": trade.current_amount,
                    "average_price": trade.current_average_price,
                    "leverage": trade.leverage,
                    "pnl_model": "linear"
                    if getattr(getattr(self._composition.config, "venue", None), "exchange", None)
                    in {"binance", "bybit", "kis"}
                    else "unknown",
                    "contract_multiplier": trade.multiplier,
                    "settlement_currency": getattr(context.market, "balance_currency", None),
                    "mark_price": mark,
                    "unrealized_pnl": (
                        (mark - trade.current_average_price)
                        * trade.current_amount
                        * trade.side.value
                        * trade.multiplier
                        if mark is not None and math.isfinite(mark) and mark > 0
                        else None
                    ),
                    "fees": trade.fees,
                    "fees_confirmed": bool(trade.orders)
                    and all(
                        order.provenance.get("fee_status") == "confirmed" for order in trade.orders
                    ),
                    "funding_fee": trade.funding_fee,
                    "source": cause_of(trade.get_custom_data("enter_tag")),
                    "origins": sorted(
                        {order.provenance.get("origin", "unknown") for order in trade.orders}
                    ),
                    "opened_at": trade.entry_date.isoformat(),
                    "updated_at": max(order.timestamp for order in trade.orders).isoformat()
                    if trade.orders
                    else trade.entry_date.isoformat(),
                    "exits": [] if exits is None else exits.observation(trade.pair),
                    "risk": {
                        "amount": assessed.risk,
                        "coverage": assessed.coverage,
                        "pct_capital": None
                        if assessed.risk is None or not wallet
                        else assessed.risk / wallet,
                        "pct_equity": None
                        if assessed.risk is None or not wallet or unrealized is None
                        else assessed.risk / (wallet + unrealized),
                    },
                    "strategies": strategies,
                    # A strategy leaning the other way on this one-way symbol:
                    # the closing levels go out as plain orders, not reduce-only.
                    "plain_exits": abs(strategies) > NET_TOLERANCE
                    and (strategies > 0) != (trade.side.value > 0),
                }
            )
        orders = []
        for order in context.order_book.pending(strategy_id=MANUAL_OWNER):
            if order.role is not ExecutionOrderRole.PRIMARY:
                continue
            orders.append(
                {
                    "origin": "manual_tab",
                    "client_order_id": order.client_order_id,
                    "instrument_id": order.symbol,
                    "side": order.side.value.lower(),
                    "order_type": order.order_type.value,
                    "price": order.price,
                    "amount": order.amount,
                    "filled": order.cumulative_filled_quantity,
                    "status": order.status.value,
                    "risk": order.logical_risk.value if order.logical_risk else None,
                    "created_at": order.created_at.isoformat(),
                    "exits": [] if exits is None else exits.attached(order.client_order_id),
                }
            )
        residuals = []
        if self._positions_observed_at is not None:
            for symbol in sorted({*observed, *(trade.pair for trade in ledger.positions())}):
                position = observed.get(symbol)
                residual = ledger.external_residual(symbol, position)
                if abs(residual) <= NET_TOLERANCE:
                    continue
                last_fill = ledger.last_fill_at(symbol)
                if last_fill is not None and last_fill >= self._positions_observed_at:
                    # The account was read before this fill: the ledger is ahead of
                    # the reading, not apart from the account. The next read says.
                    continue
                strategies = ledger.strategy_net(symbol)
                residuals.append(
                    {
                        "instrument_id": symbol,
                        "residual": residual,
                        "strategies": strategies,
                        "manual": ledger.net(symbol) - strategies,
                        "venue": _signed_position(position),
                        "entries_held": symbol in self._position_mismatch_symbols,
                    }
                )
        account: Any = self._capital_followed
        reading = None if account is None else account.value
        account_orders, history_truncated = self._account_order_page()
        return {
            "owner": MANUAL_OWNER,
            "instruments": sorted(
                {
                    instrument
                    for strategy in self._composition.strategies
                    for instrument in getattr(strategy, "instrument_ids", ())
                }
            ),
            "observed_at": None
            if self._positions_observed_at is None
            else self._positions_observed_at.isoformat(),
            "account": {
                "wallet": wallet,
                "available": None if reading is None else reading.free,
                "unrealized_pnl": unrealized,
                "margin_policy": self._composition.config.account.margin_policy,
            },
            "holdings": holdings,
            "orders": orders,
            "account_orders": account_orders,
            "account_order_history_truncated": history_truncated,
            "external_tracking_errors": dict(self._external_tracking_errors),
            "residuals": residuals,
            "watchlist": list(self._manual_watchlist),
        }

    def _schedule_observation(self) -> dict[str, Any]:
        """What the run has set for itself, and how its last decisions were timed."""

        return {
            "timers": [
                {
                    "key": [
                        json_value(part)
                        for part in (work.key if isinstance(work.key, tuple) else (work.key,))
                    ],
                    "at": json_value(work.when),
                    "priority": work.priority.name.lower(),
                    "label": work.label,
                }
                for work in self._scheduler.timers()
            ],
            "running": self._scheduler.running,
            "decisions": [
                {
                    "strategy_id": strategy_id,
                    "trigger": trigger,
                    "scheduled_at": json_value(timing["scheduled_at"]),
                    "started_at": json_value(timing["started_at"]),
                    "decided_at": json_value(timing["decided_at"]),
                    "submitted_at": json_value(timing["submitted_at"]),
                }
                for (strategy_id, trigger), timing in sorted(self._decision_timings.items())
            ],
            "exposure_ready": self._exposure_ready,
            "sweep_recovered": self._sweep_recovered,
            "tasks": json_value(self._scheduler.stats()),
        }

    async def _stream_observation(self, binding: Any, expected: list[str]) -> dict[str, Any]:
        unknown: dict[str, Any] = {
            "availability": "unavailable",
            "connection_state": None,
            "registered": [],
            "active": [],
            "pending": [],
            "failed": {},
            "expected": expected,
            "missing_expected": expected,
        }
        if binding is None:
            return unknown
        status = getattr(binding.manager, "get_subscription_status", None)
        if not callable(status):
            return {**unknown, "availability": "unknown"}
        try:
            result = json_value(await status())
        except Exception:
            return {**unknown, "availability": "unknown"}
        # Subscription error strings originate remotely and may echo credentials.
        # Preserve failed stream identities while exposing a bounded reason.
        result["failed"] = {str(key): "subscription_failed" for key in result.get("failed", {})}
        return {
            **unknown,
            **result,
            "availability": "available",
            "expected": expected,
            "missing_expected": sorted(set(expected) - set(result.get("active", []))),
        }

    async def _refresh_dynamic_universes(
        self,
        venue: IExchange,
        costs: LiveCostLedger,
        context: LiveContext,
        now: datetime,
        *,
        only: Sequence[LiveHandler] | None = None,
    ) -> None:
        due: list[Any] = []
        for handler in self._composition.strategies if only is None else only:
            refresh_due = getattr(handler, "universe_refresh_due", None)
            if callable(refresh_due) and refresh_due(now):
                due.append(handler)
        if not due:
            return
        async with _venue_phase("refreshing the authoritative instrument catalog"):
            snapshot = venue.get_instrument_catalog()
        before = {
            instrument
            for handler in self._composition.strategies
            for instrument in getattr(handler, "instrument_ids", ())
        }
        for handler in due:
            handler.resolve_instrument_universe(snapshot, now=now, context=context)
        after = {
            instrument
            for handler in self._composition.strategies
            for instrument in getattr(handler, "instrument_ids", ())
        }
        added = sorted(after - before)
        if added:
            try:
                self._instrument_symbols.add(added, venue.clean_symbol)
            except ValueError as exc:
                raise LiveConfigError(str(exc)) from exc
            costs.add_symbols(added)
            if self._streamed_prices is not None:
                extra = market_stream_binding(venue, added)
                if extra is not None:
                    self._streamed_prices.add_symbols(extra)
            async with _venue_phase("setting newly selected instruments' margin and leverage"):
                await self._bind_margin(venue, startup=False)

    async def _sync_held_prices(self, context: LiveContext) -> None:
        quotes = self._streamed_prices
        if quotes is None:
            return
        try:
            symbols = {trade.pair for trade in context.ledger.positions()}
            for strategy in self._composition.strategies:
                symbols.update(
                    getattr(
                        strategy, "price_instrument_ids", getattr(strategy, "instrument_ids", ())
                    )
                )
            await quotes.sync(tuple(sorted(symbols)))
        except Exception:
            logger.exception("could not update strategy price subscriptions; prices are fetched")

    # ---- the account audit -----------------------------------------------

    async def _audit(self, now: datetime) -> AccountObservation:
        """Observe the account on its interval, and say what came of it.

        Observation: what it finds is reported, recorded as evidence and
        announced, and -- while the order stream is healthy -- changes no
        order decision. The stream is what the run acts on; this is what says
        when the stream and the account disagree. While the stream is down or
        absent, the audit is the run's picture of the venue again, and what
        it finds holds entries as it always did.

        A read the venue *throttled* counts toward nothing and stands the
        audit down for a minute: the account is not in doubt, the minute's
        request budget was. After `_RATE_LIMIT_OBSERVATION_GRACE_WINDOWS`
        stand-downs with no reading in between, a refusal is counted like any
        other failed reading, because a venue reports an hours-long ban with
        the same code it reports a busy minute with.
        """

        coordinator, context, safety = self._coordinator, self._live_context, self._safety
        if coordinator is None or context is None or safety is None:
            return AccountObservation.FAILED
        healthy = self._order_stream_healthy()
        stand_down_until = self._account_observation_stand_down_until
        if stand_down_until is not None:
            if time.monotonic() < stand_down_until:
                if not healthy:
                    self._audit_ok = False
                return (
                    AccountObservation.DEFERRED
                    if self._spending_the_congestion_excuse()
                    else AccountObservation.FAILED
                )
            self._account_observation_stand_down_until = None
            logger.info("asking the venue about the account again after its rate-limit refusal")
        orders_due = self._order_book_audit_due(healthy=healthy)
        try:
            await self._observe_account(
                coordinator, context.ledger, orders=orders_due, advisory=healthy
            )
        except ExchangeRateLimited as refusal:
            self._account_observation_stand_downs += 1
            self._account_observation_stand_down_until = (
                time.monotonic() + _RATE_LIMIT_OBSERVATION_STAND_DOWN
            )
            if not healthy:
                # A run with no stream to act on did not look: nothing new is
                # admitted until it has.
                self._audit_ok = False
            if self._spending_the_congestion_excuse():
                logger.warning(
                    "the venue refused the account observation for request rate (%s); "
                    "standing down for %.0fs",
                    refusal,
                    _RATE_LIMIT_OBSERVATION_STAND_DOWN,
                )
                return AccountObservation.DEFERRED
            logger.warning(
                "the venue has now refused the account observation in %d successive request-rate "
                "windows; this run has not seen its account for %.0fs and stops calling that "
                "congestion",
                self._account_observation_stand_downs,
                self._account_observation_stand_downs * _RATE_LIMIT_OBSERVATION_STAND_DOWN,
            )
            self._problem(
                _ACCOUNT_FAILED,
                "account",
                level=logging.WARNING,
                cause="rate limited",
                already_logged=True,
            )
            if not healthy:
                self._audit_ok = False
            await self._count_account_observation_failure(safety)
            return AccountObservation.FAILED
        except Exception as failure:
            outage = self._account_outage
            if outage is None:
                outage = self._account_outage = _AccountOutage(since=self._clock.now())
            logger.exception(
                "live account observation failed",
                extra=None if outage.first(failure) else {ALERT_OWNED: True},
            )
            self._problem(
                _ACCOUNT_FAILED, "account", cause=type(failure).__name__, already_logged=True
            )
            if not healthy:
                self._audit_ok = False
            await self._count_account_observation_failure(safety)
            return AccountObservation.FAILED

        self._account_checked()
        self._account_observation_failure_streak = 0
        self._audit_failures_announced = False
        self._audit_failures_tripped = False
        self._account_observation_stand_downs = 0
        self._account_audited_at = time.monotonic()
        outage, self._account_outage = self._account_outage, None
        if outage is not None:
            await self._alert(outage.recovery(self._clock.now()))
        if not healthy:
            self._audit_ok = True
        if orders_due:
            self._orders_audited_at = self._account_audited_at
            self._order_audit_requested = False
        return AccountObservation.FRESH

    @property
    def _exposure_ready(self) -> bool:
        """Whether this run's picture of the venue is current enough to add exposure.

        With an order stream: the socket is up and it is the socket the last
        full reconciliation covered. A socket that dropped has left a gap
        nobody pushed, and until the reconnection reconciles it, nothing that
        adds exposure goes out; what takes it off still does. Without a
        stream, the last account audit succeeded.
        """

        epoch = self._order_stream_epoch()
        if epoch is not None:
            return self._stream_connected() and epoch == self._account_audited_stream_epoch
        return self._audit_ok

    def _order_stream_epoch(self) -> int | None:
        """How many sockets this run's order stream has opened, if it has one.

        ``None`` for a run with no order stream, or a binding that does not
        publish the count: both mean "this cannot tell a reconnect from a
        quiet socket", and such a run answers from its audits.
        """

        binding = self._order_binding
        if binding is None:
            return None
        epoch = getattr(getattr(binding, "manager", None), "connection_epoch", None)
        return epoch if isinstance(epoch, int) else None

    def _stream_connected(self) -> bool:
        manager = getattr(self._order_binding, "manager", None)
        return getattr(manager, "connected", False) is True

    def _order_stream_healthy(self) -> bool:
        """Whether the order stream is what this run learns its fills from now.

        Connected, and connected on the socket the last reconciliation
        covered: a socket that came back since has left a gap nobody pushed,
        and until that is reconciled the fast poll is what covers it. A run
        with no stream, one that never opened, or one whose manager gave up
        reconnecting is not healthy, and polls as it always has.
        """

        if not self._stream_connected():
            return False
        epoch = self._order_stream_epoch()
        return epoch is not None and epoch == self._account_audited_stream_epoch

    def _safety_net(self) -> timedelta:
        return timedelta(seconds=self._composition.config.runtime.stream_safety_net_seconds)

    def _request_order_audit(self) -> None:
        """Read the open-order book at the next audit; see ``StreamedFills``.

        Brought forward rather than waited for: an order this run did not
        place moved on the account, and the audit is what names it.
        """

        self._order_audit_requested = True
        now = self._clock.now()
        audited_at = self._account_audited_at
        if (
            audited_at is None
            or time.monotonic() - audited_at >= _MIN_SECONDS_BETWEEN_FORCED_AUDITS
        ):
            self._scheduler.at(
                ("audit",),
                now,
                self._run_audit,
                priority=Priority.MAINTENANCE,
                label="account audit",
            )

    def _audit_is_routine(self) -> bool:
        """Whether nothing but the elapsed interval makes this audit due."""

        return (
            self._account_audited_at is not None
            and not self._order_audit_requested
            and self._account_observation_stand_down_until is None
            and self._account_observation_failure_streak == 0
            and self._account_observation_stand_downs == 0
        )

    def _order_book_audit_due(self, *, healthy: bool) -> bool:
        """Whether this audit reads the open-order book as well as positions.

        Every audit while the stream is not healthy, as before. While it is, on
        the safety-net cadence -- or at once when the stream reports an order
        this run did not place, since that is the order book changing under it.
        """

        if not healthy or self._order_audit_requested:
            return True
        audited_at = self._orders_audited_at
        return (
            audited_at is None
            or time.monotonic() - audited_at >= self._safety_net().total_seconds()
        )

    def _spending_the_congestion_excuse(self) -> bool:
        """Whether "the venue was busy" is still an answer this run will accept."""

        return self._account_observation_stand_downs <= _RATE_LIMIT_OBSERVATION_GRACE_WINDOWS

    async def _count_account_observation_failure(self, safety: LedgerSafetyRepository) -> None:
        """Hold one more failure against the threshold the operator configured.

        Counting only. Each caller has already said in its own words what went
        wrong, because a rate-limit refusal and a dead endpoint do not read the
        same to an operator even though they count the same here.
        """

        self._account_observation_failure_streak += 1
        threshold = self._composition.config.runtime.account_observation_failure_threshold
        # At or past the threshold, not only at it: a streak that was only said
        # while the stream was healthy keeps counting, and must still trip the
        # latch the moment the stream is down.
        if threshold is not None and self._account_observation_failure_streak >= threshold:
            if self._order_stream_healthy():
                if self._audit_failures_announced:
                    return
                self._audit_failures_announced = True
                # The audit is observation only while the stream is healthy:
                # the run learns its fills from the stream, and an audit that
                # cannot be made takes nothing from that. Said, not acted on.
                logger.warning(
                    "account observation failed %d consecutive time%s; the order stream is "
                    "healthy, so the run keeps trading on what it pushes and the safety "
                    "latch is not tripped",
                    threshold,
                    "s" if threshold != 1 else "",
                )
                await self._alert(
                    f"⚠️ account observation failed {threshold} consecutive "
                    f"time{'s' if threshold != 1 else ''}. The order stream is healthy, so "
                    "this run keeps trading on what the stream pushes; the audit is "
                    "observation only and trips the safety latch only while the stream is down"
                )
                return
            if self._audit_failures_tripped:
                return
            self._audit_failures_tripped = True
            await self._trip_safety(
                safety,
                trigger="account-observation-failures",
                reason=(
                    f"account observation failed {threshold} consecutive "
                    f"time{'s' if threshold != 1 else ''}"
                ),
            )

    # ---- fills -----------------------------------------------------------

    def _fill_projected(self, event: ExecutionEvent) -> None:
        if not event.strategy_id:
            return
        context = self._live_context
        if (
            trace_active()
            and context is not None
            and event.kind is ExecutionEventKind.FILL_APPLIED
            and event.client_order_id is not None
        ):
            trade = context.ledger.position(event.symbol, event.strategy_id)
            with trace_span(TraceStage.POSITION_FILL) as trace:
                trace["ohlryn.order.key"] = trace_key("order", event.client_order_id)
                trace["ohlryn.fill.event_key"] = trace_key("event", event.event_id)
                if trade is not None and trade.orders:
                    trace["ohlryn.position.key"] = trace_key(
                        "position", trade.orders[0].client_order_id
                    )
        self._schedule_manual_protection_reassessment(event.symbol)
        if event.tag == "portfolio_rebalance":
            self._portfolio_resume_ids.add(event.strategy_id)
            self._scheduler.post(
                ("portfolio",),
                self._run_resume_portfolios,
                priority=Priority.EVENT,
                label="portfolio resume",
            )
        elif event.logical_risk in {StrategyRisk.INCREASE, StrategyRisk.DECREASE}:
            # The sink also reports terminal cancellations with no fill.
            # Those change the order book, not the position lifecycle.
            if (
                event.logical_risk is StrategyRisk.DECREASE
                and event.cumulative_filled_quantity <= 0
            ):
                return
            context = self._live_context
            if (
                event.logical_risk is StrategyRisk.DECREASE
                and context is not None
                and context.ledger.position(event.symbol, event.strategy_id) is None
            ):
                self._protection_due.discard((event.strategy_id, event.symbol))
                self._scheduler.cancel(("protect-retry", event.strategy_id, event.symbol))
                return
            self._protection_due.add((event.strategy_id, event.symbol))
            self._scheduler.post(
                ("protect",),
                self._run_protect_filled,
                priority=Priority.PROTECT,
                label="protection after fill",
            )

    async def _protect_filled(
        self,
        coordinator: LiveExecutionCoordinator,
        safety: LedgerSafetyRepository,
        *,
        ticked: frozenset[str] | None = None,
    ) -> None:
        """Reconcile the stop and target after every owned fill, including reductions.

        A fill reaches the ledger whenever the venue says so -- in the
        acknowledgement, or pushed a few milliseconds later -- and the position
        is unprotected from then until its stop is registered: a local one
        with the price watch, a venue one resting at the venue. This asks the
        strategy for the same reconciliation a close runs, so the close that
        follows finds the stop -- and a venue target -- in place and sends
        nothing.

        Only the queue calls it -- as its own task, and within a decision
        right after each strategy's submission, inside the same turn of the
        submission lock -- because a handler is not re-entrant: the projection
        that queued the work runs under the coordinator's lock and only
        signals.

        Within a decision, ``ticked`` names the strategies already decided in
        it; the rest are left for their own turn, which comes moments later
        and publishes the analysis their stop callback reads.
        """

        while not self._stopping.is_set():
            due = {item for item in self._protection_due if ticked is None or item[0] in ticked}
            if not due:
                break
            self._protection_due -= due
            context = self._live_context
            if context is None:
                # The first decision has not run yet. It reconciles every held
                # position's stop anyway; keeping these would only spin.
                continue
            # Not skipped while paused. A paused run asks no strategy, so a
            # fill that lands after the pause -- an entry sent just before it,
            # an operator's manual one -- would otherwise rest unguarded until
            # the run is resumed. The stop takes risk off, which a pause still
            # sends; an increase cannot come out of this path.
            context = replace(context, now=self._clock.now())
            for strategy in self._composition.strategies:
                protect = getattr(strategy, "protect_position", None)
                if not callable(protect):
                    continue
                for strategy_id, symbol in sorted(due):
                    if strategy_id != strategy.strategy_id:
                        continue
                    with trace_span(TraceStage.POSITION_PROTECTION) as trace:
                        if trace_active():
                            trade = context.ledger.position(symbol, strategy_id)
                            if trade is not None and trade.orders:
                                trace["ohlryn.position.key"] = trace_key(
                                    "position", trade.orders[0].client_order_id
                                )
                        try:
                            commands = await cast(ProtectingHandler, strategy).protect_position(
                                context, symbol
                            )
                        except Exception:
                            trace["error.type"] = "protection_failed"
                            logger.exception(
                                "strategy %s could not protect %s after its fill; retrying in %gs",
                                strategy.strategy_id,
                                symbol,
                                COORDINATOR_FLOOR.total_seconds(),
                            )
                            self._problem(
                                _PROTECTION_FAILED, f"{strategy_id} {symbol}", already_logged=True
                            )
                            self._scheduler.at(
                                ("protect-retry", strategy_id, symbol),
                                self._clock.now() + COORDINATOR_FLOOR,
                                self._run_protection_retry,
                                priority=Priority.PROTECT,
                                label="protection retry",
                                payload=(strategy_id, symbol),
                            )
                            continue
                        trace["ohlryn.position.protection"] = (
                            "commands" if commands else "no_changes"
                        )
                        await self._apply_commands(
                            coordinator,
                            safety,
                            strategy,
                            commands,
                            context.now,
                            context,
                            allow_increase=self._exposure_ready,
                        )
                        self._recovered(
                            _PROTECTION_FAILED,
                            f"{strategy_id} {symbol}",
                            "the strategy reconciled its protection",
                        )
                        self._scheduler.cancel(("protect-retry", strategy_id, symbol))

    async def _resume_portfolios(self, coordinator, safety, context) -> None:
        # Called only from the queue, after coordinator locks are released.
        # What it is handed is what the run opened; a check driving it by
        # hand hands it its own, and the turn below reads them from the run.
        self._coordinator = coordinator
        self._safety = safety
        if self._live_context is None:
            self._live_context = context
        while self._portfolio_resume_ids and not self._stopping.is_set():
            requested = frozenset(self._portfolio_resume_ids)
            self._portfolio_resume_ids.clear()
            handlers = [
                cast(PortfolioHandler, s)
                for s in self._composition.strategies
                if s.strategy_id in requested and callable(getattr(s, "resume_portfolio", None))
            ]
            before = {s.strategy_id: s.portfolio_resume_token() for s in handlers}
            # What a turn did before asking: settle the orders that are due,
            # so a fill still in the outbox reaches the ledger the target reads.
            await self._run_coordinator(self._clock.now(), ())
            await self._decide(
                list(self._composition.strategies),
                "portfolio",
                self._clock.now(),
                portfolio_only=requested,
            )
            for strategy in handlers:
                if before[strategy.strategy_id] != strategy.portfolio_resume_token():
                    self._portfolio_resume_ids.add(strategy.strategy_id)
                # Unchanged tokens do not erase signals queued while the
                # decision awaited storage or transport. Those belong to the
                # next pass.

    async def _resolve_leverage(
        self, request: dict[str, Any], context: LiveContext
    ) -> tuple[str, dict[str, Any]]:
        helper, control = self._leverage_admission, self._operator_control
        if helper is None or control is None or not context.orders_enabled:
            raise ControlRejection("leverage_resolution_unavailable")
        original = control.store.get(request["original_request_id"])
        client_id, symbol = request["client_order_id"], request["instrument_id"]
        if (
            original is None
            or original["action"] != "manual_entry"
            or original["status"] != "uncertain"
        ):
            raise ControlRejection("original_request_not_uncertain_entry")
        if control.coordinator.get_order(client_id) is not None:
            raise ControlRejection("order_submission_already_observed")
        if not any(
            row.get("client_order_id") == client_id
            for row in (original.get("result") or {}).get("outcomes", [])
        ):
            raise ControlRejection("original_order_identity_mismatch")
        proof_key = "ohlryn:live:leverage-resolution:" + request["original_request_id"]
        binding = helper.pending_binding(symbol)
        proof = await context.store.get_kv(proof_key)
        expected = {
            "client_order_id": client_id,
            "strategy_id": request["strategy_id"],
            "leverage": request["leverage"],
            "symbol": symbol,
        }
        if binding is not None:
            if any(binding.get(key) != value for key, value in expected.items() if key != "symbol"):
                raise ControlRejection("pending_leverage_identity_mismatch")
            await context.store.set_kv(proof_key, expected)
        elif proof != expected or helper.bindings().get(symbol) != request["leverage"]:
            raise ControlRejection("pending_leverage_evidence_missing")
        intent = OrderIntent(
            client_id,
            symbol,
            OrderSide.BUY,
            OrderType.MARKET,
            1,
            strategy_id=request["strategy_id"],
            sizing_leverage=int(request["leverage"]),
        )
        async with control.safety.exposure_admission() as status:
            if not status.exposure_allowed:
                raise ControlRejection("safety_halted")
            try:
                await helper.admit(
                    intent,
                    context,
                    fill_projection_pending=_unprojected_fill(control.coordinator),
                )
            except LeverageAdmissionError:
                raise ControlRejection("leverage_admission_refused") from None
            except Exception:
                return "uncertain", {"outcomes": [], "reason": "leverage_confirmation_uncertain"}
        resolution = {
            "retry_allowed": True,
            "resolving_request_id": request["request_id"],
            "resolved_at": context.now.isoformat(),
            "kind": "leverage_binding_confirmed_no_order_submission",
        }
        control.store.finish(
            original["request_id"],
            "uncertain",
            result={**(original.get("result") or {}), "resolution": resolution},
            error=original.get("error"),
        )
        return "completed", {"outcomes": [], "resolution": resolution}

    async def _import_capital(
        self, request: dict[str, Any], context: LiveContext
    ) -> tuple[str, dict[str, Any]]:
        if self._control_store is None or self._trade_store is None:
            raise ControlRejection("capital_writer_unavailable")
        evidence = request["evidence"]
        selected = evidence.get("strategy_id")
        if "strategy_id" in evidence and (
            not isinstance(selected, str)
            or selected == "account"
            or selected not in {strategy.strategy_id for strategy in self._composition.strategies}
        ):
            raise ControlRejection("invalid_capital_evidence")
        trades = await context.store.get_trades(strategy_id=selected)
        earliest = min((trade.entry_date for trade in trades), default=None)
        try:
            basis = await self._trade_store.import_capital_evidence(
                evidence,
                runtime_identity=self._control_store.runtime_identity,
                exchange=self._composition.config.venue.exchange,
                currency=context.market.balance_currency,
                strategy_ids={strategy.strategy_id for strategy in self._composition.strategies},
                earliest_trade_at=earliest,
                now=context.now,
            )
        except (ValueError, TypeError, KeyError, OverflowError):
            raise ControlRejection("invalid_capital_evidence") from None
        return "completed", {"outcomes": [], "basis": basis}

    async def _manual_cash_flow_add(
        self, request: dict[str, Any], context: LiveContext
    ) -> tuple[str, dict[str, Any]]:
        if self._trade_store is None:
            raise ControlRejection("capital_writer_unavailable")
        window = {
            "observed_from": request["observed_from"],
            "observed_to": request["observed_to"],
            "flows": request["flows"],
            "note": request.get("note"),
        }
        try:
            window_id = await self._trade_store.add_manual_cash_flow_window(
                window, currency=context.market.balance_currency, now=context.now
            )
        except (ValueError, TypeError, KeyError, OverflowError):
            raise ControlRejection("invalid_manual_cash_flow_window") from None
        return "completed", {"outcomes": [], "window_id": window_id}

    async def _manual_cash_flow_edit(
        self, request: dict[str, Any], context: LiveContext
    ) -> tuple[str, dict[str, Any]]:
        if self._trade_store is None:
            raise ControlRejection("capital_writer_unavailable")
        window = {
            "observed_from": request["observed_from"],
            "observed_to": request["observed_to"],
            "flows": request["flows"],
            "note": request.get("note"),
        }
        try:
            await self._trade_store.update_manual_cash_flow_window(
                int(request["window_id"]),
                window,
                currency=context.market.balance_currency,
                now=context.now,
            )
        except KeyError:
            raise ControlRejection("manual_cash_flow_window_not_found") from None
        except (ValueError, TypeError, OverflowError):
            raise ControlRejection("invalid_manual_cash_flow_window") from None
        return "completed", {"outcomes": []}

    async def _manual_cash_flow_delete(
        self, request: dict[str, Any], context: LiveContext
    ) -> tuple[str, dict[str, Any]]:
        if self._trade_store is None:
            raise ControlRejection("capital_writer_unavailable")
        try:
            await self._trade_store.delete_manual_cash_flow_window(int(request["window_id"]))
        except KeyError:
            raise ControlRejection("manual_cash_flow_window_not_found") from None
        return "completed", {"outcomes": []}

    async def _adopt_residual(
        self, request: dict[str, Any], context: LiveContext
    ) -> tuple[str, dict[str, Any]]:
        """Book the difference the operator saw as their own, if it is still that difference.

        Compare-and-set: the command carries the signed quantity the screen
        showed, and the account is read again here. Anything else -- the
        difference moved, or a fill is still on its way to the ledger -- is
        refused, never booked as whatever it has become. No order is sent.
        """

        control = self._operator_control
        if control is None:
            raise ControlRejection("bot_not_running")
        symbol = self._instrument_symbols.canonical(request["instrument_id"])
        owner = request.get("strategy_id")
        strategy = None
        if owner is not None:
            # Booked to a strategy, it is what that strategy holds and plans
            # from -- so it must be one of the strategy's own instruments.
            strategy = self._declared_strategy(owner)
            if symbol not in strategy.instrument_ids:
                raise ControlRejection("instrument_not_traded_by_strategy")
        elif symbol not in control.manual.instrument_ids:
            raise ControlRejection("instrument_not_traded_by_this_run")
        coordinator, ledger = control.coordinator, context.ledger
        await self._settle_open_orders(coordinator, symbol)
        self._refuse_while_fills_settle(coordinator, ledger, symbol, context.now)
        observed = await self._composition.venue.get_positions(retry_rate_limit=False)
        position = next(
            (
                item
                for item in observed
                if self._instrument_symbols.canonical(item.symbol) == symbol
            ),
            None,
        )
        residual = ledger.external_residual(symbol, position)
        expected = request["amount"] * (1.0 if request["side"] == "long" else -1.0)
        if abs(residual) <= NET_TOLERANCE:
            raise ControlRejection("no_unexplained_difference")
        if abs(residual - expected) > NET_TOLERANCE:
            raise ControlRejection("residual_changed")
        price = position.mark_price if position is not None else 0.0
        if not math.isfinite(price) or price <= 0:
            price = float(await context.market.get_current_price(symbol))
        sizing = getattr(strategy, "sizing_leverage_for", None)
        leverage = (
            sizing(symbol) if callable(sizing) else control.manual.sizing_leverage_for(symbol)
        )
        try:
            held = await ledger.adopt(
                symbol,
                residual,
                price=price,
                at=context.now,
                client_order_id=f"manual-adopt:{request['request_id']}",
                leverage=max(int(leverage), 1),
                owner=MANUAL_OWNER if owner is None else owner,
            )
        except Exception:
            # Turning a holding to the other side books twice; a failure after
            # the first leaves part of it booked, which is not a refusal.
            logger.exception("%s: registering a manual holding failed part-way", symbol)
            return "uncertain", {"reason": "manual_booking_incomplete"}
        await self._reconcile_after_manual_change(coordinator, ledger, observed, symbol)
        whose, effect = (
            ("the operator's manual holding", "it no longer counts as a disagreement")
            if owner is None
            else (f"strategy {owner}'s holding", "the strategy plans from it")
        )
        await self._inform(
            f"📝 {symbol}: registered {residual:g} as {whose} "
            f"(now {_signed_amount(ledger.position(symbol, owner or MANUAL_OWNER)):g}). "
            f"No order was sent; {effect}"
        )
        return "completed", {"manual": _manual_row(held)}

    async def _release_manual(
        self, request: dict[str, Any], context: LiveContext
    ) -> tuple[str, dict[str, Any]]:
        """Forget the operator's holding of one instrument. No order is sent.

        If the account still holds that quantity, the audit below reports it as
        a disagreement again -- which is what releasing a holding that is still
        there means.
        """

        control = self._operator_control
        if control is None:
            raise ControlRejection("bot_not_running")
        symbol = self._instrument_symbols.canonical(request["instrument_id"])
        coordinator, ledger = control.coordinator, context.ledger
        held = ledger.position(symbol, MANUAL_OWNER)
        if held is None:
            raise ControlRejection("manual_not_held")
        if coordinator.pending_orders(symbol, strategy_id=MANUAL_OWNER):
            # A resting entry or close would land on a holding that no longer
            # exists. Closing levels are withdrawn below, with the holding.
            raise ControlRejection("manual_orders_pending")
        self._refuse_while_fills_settle(coordinator, ledger, symbol, context.now)
        observed = await self._composition.venue.get_positions(retry_rate_limit=False)
        price = float(await context.market.get_current_price(symbol))
        if not math.isfinite(price) or price <= 0:
            raise ControlRejection("market_price_unavailable")
        released = await ledger.release(
            symbol,
            price=price,
            at=context.now,
            client_order_id=f"manual-release:{request['request_id']}",
        )
        await self._reconcile_after_manual_change(coordinator, ledger, observed, symbol)
        await self._converge_manual_exits(symbol)
        await self._inform(
            f"📝 {symbol}: released the operator's manual holding of "
            f"{_signed_amount(held):g}. No order was sent"
        )
        return "completed", {"manual": None if released is None else _manual_row(released)}

    async def _restate_split(
        self,
        request: dict[str, Any],
        context: LiveContext,
        *,
        taken: tuple[float, float] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Restate every holding of an instrument across a split the account already shows.

        A split is not a fill: the account holds the new number of shares the
        morning after, the ledger still holds the old one, and every strategy
        holding the instrument stops on the disagreement. Compare-and-set, as a
        registration is: the account is read again and the command is carried
        out only if it holds exactly the ledger times the ratio, and exactly
        what the operator saw. A cash-in-lieu remainder, an order still
        resting or a fill on its way is refused, never restated around. No
        order is sent.
        """

        from ohlryn.application.live.splits import (
            SplitPortfolio,
            describe_split,
            likely_split,
            parse_ratio,
            ratio_text,
            restated_trade,
            scaled,
        )

        control = self._operator_control
        if control is None:
            raise ControlRejection("bot_not_running")
        symbol = self._instrument_symbols.canonical(request["instrument_id"])
        ratio = parse_ratio(request["ratio"])
        coordinator, ledger = control.coordinator, context.ledger
        if not ledger.positions(symbol):
            raise ControlRejection("nothing_held")
        await self._settle_open_orders(coordinator, symbol)
        if coordinator.pending_orders(symbol, include_protective=True):
            # A resting order is priced in the old units.
            raise ControlRejection("orders_pending")
        if self._manual_exits is not None and self._manual_exits.cached(symbol):
            # The operator's closing levels are prices in the old units too.
            raise ControlRejection("manual_exits_set")
        self._refuse_while_fills_settle(coordinator, ledger, symbol, context.now)
        observed = await self._composition.venue.get_positions(retry_rate_limit=False)
        position = next(
            (
                item
                for item in observed
                if self._instrument_symbols.canonical(item.symbol) == symbol
            ),
            None,
        )
        held = ledger.net(symbol)
        account = held + ledger.external_residual(symbol, position)
        guess = likely_split(abs(held), abs(account))
        split_name = (
            describe_split(*guess)
            if guess is not None
            else f"{ratio.numerator}-for-{ratio.denominator} split"
        )
        if abs(abs(account) - request["expected_venue_amount"]) > NET_TOLERANCE:
            raise ControlRejection("venue_amount_changed")
        if abs(account - scaled(held, ratio)) > NET_TOLERANCE:
            raise ControlRejection("account_is_not_this_split")
        # Every portfolio holding the instrument stops sending orders of it now,
        # before anything below is decided: an order sent while the store is
        # writing would be sized in the old units. Nothing awaits between this
        # and the refusal check, so an order being sent is seen there.
        portfolios = [
            cast(SplitPortfolio, strategy)
            for strategy in self._composition.strategies
            if callable(getattr(strategy, "begin_portfolio_split", None))
        ]
        for strategy in portfolios:
            strategy.begin_portfolio_split(symbol)

        def give_up() -> None:
            for strategy in portfolios:
                strategy.end_portfolio_split(symbol)

        def adopt() -> None:
            # Each on its own: one portfolio failing to take it in must not
            # leave the next one holding the instrument back.
            for strategy in portfolios:
                try:
                    strategy.adopt_portfolio_split(symbol, ratio)
                except Exception:
                    logger.exception("%s: a portfolio could not take in the split", symbol)

        handed_over = False
        try:
            writes: dict[str, Any] = {}
            for strategy in portfolios:
                refusal = strategy.portfolio_split_refusal(symbol)
                if refusal is not None:
                    raise ControlRejection(refusal)
                restated = strategy.portfolio_split_writes(symbol, ratio)
                if restated:
                    writes.update(restated)
            # The total agreeing is not each owner holding whole shares: one for
            # ten across 1 + 19 is 2 on the account and 0.1 + 1.9 in the ledger.
            quantities = [
                restated_trade(trade, ratio).current_amount for trade in ledger.positions(symbol)
            ]
            for state in writes.values():
                if symbol in (state.get("amounts") or {}):
                    quantities.append(state["amounts"][symbol])
                if symbol in (state.get("dust") or {}):
                    quantities.append(state["dust"][symbol]["quantity"])
            lot = self._composition.venue.round_amount
            if any(
                abs(float(lot(symbol, quantity)) - quantity) > NET_TOLERANCE
                for quantity in quantities
            ):
                raise ControlRejection("owner_split_not_whole")
            from ohlryn.application.attention import attention_store_key

            mark = None
            if taken is not None:
                # The run's own restatement to the account (`_take_account_quantity`):
                # the record a reader sees and the mark on the cost are written
                # with the quantities, so neither is lost to a stop between.
                taken_record, mark = _account_taken(symbol, ratio, taken, ledger, context.now)
                writes[attention_store_key(symbol)] = taken_record
            # From here the store's outcome decides: taken in when it commits,
            # given up when it does not, even if this command is cancelled.
            handed_over = True
            trades = await ledger.restate_split(
                symbol, ratio, state=writes, on_stored=adopt, on_failed=give_up, mark=mark
            )
        except ControlRejection:
            raise
        except Exception:
            # One transaction: nothing was rewritten.
            give_up()
            logger.exception("%s: restating the holdings across a split failed", symbol)
            raise ControlRejection("restatement_not_stored") from None
        finally:
            if not handed_over:
                give_up()
        for strategy in portfolios:
            # The store holds the copy written with the trades; this one
            # carries what the strategies decided while it was written.
            try:
                await strategy.save_portfolio(context)
            except Exception:
                logger.exception("%s: saving a restated portfolio failed", symbol)
        await self._reconcile_after_manual_change(coordinator, ledger, observed, symbol)
        if taken is not None:
            await self._alert(taken_record["message"])
        else:
            await self._inform(
                f"📝 {symbol}: restated across a {split_name} "
                f"(ratio {ratio_text(ratio)}); the holdings now come to {ledger.net(symbol):g}, "
                "every price divided by the ratio and the money as it was. No order was sent"
            )
        return "completed", {
            "restated": [
                {
                    "strategy_id": trade.strategy_id,
                    "amount": trade.current_amount,
                    "average_price": trade.current_average_price,
                }
                for trade in trades
            ]
        }

    async def _manual_watch(
        self, request: dict[str, Any], context: LiveContext
    ) -> tuple[str, dict[str, Any]]:
        """Add an instrument to the operator's watchlist, or take one off it."""

        symbol = self._instrument_symbols.canonical(request["instrument_id"])
        watched = [item for item in self._manual_watchlist if item != symbol]
        if request["watch"]:
            refusal = self._manual_instrument_refusal(symbol)
            if refusal is not None:
                raise ControlRejection(refusal)
            watched.append(symbol)
        if self._trade_store is not None:
            await self._trade_store.set_kv(_WATCHLIST_KEY, watched)
        self._manual_watchlist = watched
        return "completed", {"watchlist": watched}

    def manual_market(self) -> ManualMarket:
        """What the operator screen reads about any instrument, asked when it is open."""

        from ohlryn.application.live.manual_chart import ManualChartRead

        # Runtime registration normally calls this once; preserve the cache if asked again.
        if not hasattr(self, "_manual_chart_read"):
            self._manual_chart_read = ManualChartRead(
                self._composition.venue,
                venue_id=self._composition.config.venue.exchange,
                canonical=self._instrument_symbols.canonical,
            )
        return ManualMarket(
            chart=self._manual_chart_read,
            search=self._manual_search,
            quote=self._manual_quote,
            candles=self._manual_candles,
            leverage=self._manual_leverage_binding,
        )

    async def _manual_search(self, query: str, limit: int = 30) -> list[dict[str, Any]]:
        try:
            catalog = self._composition.venue.get_instrument_catalog()
        except Exception:
            entries = []
        else:
            contract = self._manual_contract()
            entries = [
                entry.instrument_id
                for entry in catalog.entries
                if entry.contract == contract
                and entry.status == "trading"
                and self._settles_in_account_currency(entry)
            ]
        declared = {
            instrument: strategy
            for strategy in self._composition.strategies
            for instrument in getattr(strategy, "instrument_ids", ())
        }
        known = sorted({*entries, *declared})
        needle = query.strip().upper().replace("/", "")
        held = {trade.pair for trade in self._ledger.manual_positions()} if self._ledger else set()
        rows = []
        for instrument in known:
            if needle and needle not in instrument.upper().replace("/", ""):
                continue
            strategy = declared.get(instrument)
            rows.append(
                {
                    "instrument_id": instrument,
                    "strategy_id": None if strategy is None else strategy.strategy_id,
                    "strategy_leverage": None if strategy is None else _sizing_leverage(strategy),
                    "held": instrument in held,
                    "watched": instrument in self._manual_watchlist,
                }
            )
            if len(rows) >= limit:
                break
        return rows

    async def _manual_quote(self, instrument: str) -> dict[str, Any]:
        symbol = self._instrument_symbols.canonical(instrument)
        venue = self._composition.venue
        refusal = self._manual_instrument_refusal(symbol)
        price = None
        try:
            price = float(await venue.get_current_price(symbol))
        except Exception:
            logger.info("%s: no price for the operator screen", symbol, exc_info=True)
        reading = (
            None
            if self._mark_prices is None
            else self._mark_prices.latest(venue.clean_symbol(symbol), self._clock.now())
        )
        binding = self._manual_leverage_binding(symbol)
        ledger = self._ledger
        holders = (
            []
            if ledger is None
            else [
                {
                    "strategy_id": trade.strategy_id,
                    "side": trade.side.name.lower(),
                    "amount": trade.current_amount,
                }
                for trade in ledger.positions(symbol)
                if trade.strategy_id != MANUAL_OWNER
            ]
        )
        declared = [
            strategy.strategy_id
            for strategy in self._composition.strategies
            if symbol in getattr(strategy, "instrument_ids", ())
        ]
        return {
            "instrument_id": symbol,
            "tradable": refusal is None,
            "refusal": refusal,
            "price": price,
            "mark_price": None if reading is None else reading.price,
            "funding_rate": None if reading is None else reading.funding_rate,
            "next_funding_at": None
            if reading is None
            else datetime.fromtimestamp(reading.next_funding_time / 1000, tz=UTC).isoformat(),
            "price_precision": _venue_value(venue.get_price_precision, symbol),
            "min_quantity": _venue_value(venue.get_min_order_quantity, symbol),
            "min_notional": _venue_value(getattr(venue, "get_min_notional_value", None), symbol),
            "leverage": binding["leverage"],
            "leverage_fixed_by": binding["fixed_by"],
            "declared_by": declared,
            "strategy_positions": holders,
            "strategy_net": None if ledger is None else ledger.strategy_net(symbol),
        }

    def _manual_leverage_binding(self, instrument: str) -> dict[str, Any]:
        """The leverage ``instrument`` is bound at and who fixes it; ``None`` before going live."""

        symbol = self._instrument_symbols.canonical(instrument)
        leverage, fixed_by = None, None
        if self._leverage_admission is not None and self._live_context is not None:
            leverage, fixed_by = self._leverage_admission.manual_binding(symbol, self._live_context)
        return {"leverage": leverage, "fixed_by": fixed_by}

    async def _manual_candles(
        self, instrument: str, timeframe: str, limit: int
    ) -> list[dict[str, Any]]:
        symbol = self._instrument_symbols.canonical(instrument)
        frame = await self._composition.venue.fetch_ohlcv(symbol, timeframe, limit=limit)
        rows = []
        for index, row in frame.iterrows():
            stamp = row["date"] if "date" in frame.columns else index
            rows.append(
                {
                    "time": int(pd.Timestamp(stamp).timestamp()),
                    "open": float(row["open"]),
                    "high": float(row["high"]),
                    "low": float(row["low"]),
                    "close": float(row["close"]),
                    "volume": float(row["volume"]),
                }
            )
        return rows

    async def _block_entries(
        self, request: dict[str, Any], context: LiveContext
    ) -> tuple[str, dict[str, Any]]:
        """Hold back new exposure for a period, for the bot, an instrument or a strategy."""

        blocks = self._entry_blocks
        if blocks is None:
            raise ControlRejection("bot_not_running")
        scope, target = request["scope"], request.get("target")
        if scope == "instrument" and target is not None:
            target = self._instrument_symbols.canonical(target)
        if scope == "strategy" and target not in {
            strategy.strategy_id for strategy in self._composition.strategies
        }:
            raise ControlRejection("strategy_missing_or_ambiguous")
        starts_at = None if request.get("starts_at") is None else parse_moment(request["starts_at"])
        ends_at = None if request.get("ends_at") is None else parse_moment(request["ends_at"])
        if request.get("duration_seconds") is not None:
            ends_at = (starts_at or self._clock.now()) + timedelta(
                seconds=request["duration_seconds"]
            )
        try:
            block = await blocks.add(
                scope=scope,
                target=target,
                starts_at=starts_at,
                ends_at=ends_at,
                cancel_pending=request.get("cancel_pending", True),
                include_operator=request.get("include_operator", False),
                reason=request.get("reason"),
                requested_by=request["request_id"],
            )
        except EntryBlockRejection as exc:
            raise ControlRejection(exc.code) from None
        if self._live_context is not None:
            await self._converge_entry_blocks_now()
        begins = blocks.next_start()
        standing = self._scheduler.timer_at(("manual",))
        if begins is not None and (standing is None or begins < standing):
            # A block set to begin later cancels what rests the moment it does.
            self._scheduler.at(
                ("manual",),
                begins,
                self._run_manual,
                priority=Priority.MAINTENANCE,
                label="manual levels",
            )
        await self._inform(
            f"🚫 entry block {block.block_id}: no new entries for "
            f"{'the whole bot' if scope == 'bot' else f'{scope} {target}'} from "
            f"{block.starts_at.isoformat()} until "
            f"{'lifted' if block.ends_at is None else block.ends_at.isoformat()}"
            + (f" ({block.reason})" if block.reason else "")
        )
        return "completed", {"block": block.to_dict(self._clock.now())}

    async def _lift_entry_block(
        self, request: dict[str, Any], context: LiveContext
    ) -> tuple[str, dict[str, Any]]:
        blocks = self._entry_blocks
        if blocks is None:
            raise ControlRejection("bot_not_running")
        try:
            block = await blocks.lift(request["block_id"], reason=request.get("reason"))
        except EntryBlockRejection as exc:
            raise ControlRejection(exc.code) from None
        await self._inform(f"✅ entry block {block.block_id} lifted; entries resume")
        return "completed", {"block": block.to_dict(self._clock.now())}

    async def _resume_portfolio_command(
        self, request: dict[str, Any], context: LiveContext
    ) -> tuple[str, dict[str, Any]]:
        """Resume a portfolio target that stopped short, on the operator's word.

        It is planned again from what the strategy holds -- so a holding the
        operator entered by hand and adopted to the strategy is not bought
        twice -- and its quotes start again from the first step. Its orders go
        through the same portfolio resume a fill asks for, inside a session.
        """

        from ohlryn.application.live.portfolio import PortfolioResumeRefused

        if self._operator_control is None:
            raise ControlRejection("bot_not_running")
        strategy_id = request["strategy_id"]
        resume = getattr(self._declared_strategy(strategy_id), "resume_stopped_portfolio", None)
        if not callable(resume):
            raise ControlRejection("portfolio_not_configured")
        try:
            resumed = await resume(context)
        except PortfolioResumeRefused as exc:
            raise ControlRejection(exc.code) from None
        self._portfolio_resume_ids.add(strategy_id)
        self._scheduler.post(
            ("portfolio",),
            self._run_resume_portfolios,
            priority=Priority.EVENT,
            label="portfolio resume",
        )
        unfinished = ", ".join(resumed["unfinished"]) or "none"
        await self._inform(
            f"▶️ {strategy_id}: portfolio rebalance resumed by the operator "
            f"(unfinished: {unfinished}); quoted again from the first step"
        )
        return "completed", {"portfolio": resumed}

    def _declared_strategy(self, strategy_id: str) -> LiveHandler:
        """The strategy this run declares under that id, or the command is refused."""

        strategy = next(
            (s for s in self._composition.strategies if s.strategy_id == strategy_id), None
        )
        if strategy is None:
            raise ControlRejection("strategy_missing_or_ambiguous")
        return strategy

    def _operator_entry_block(self, strategy_id: str, symbol: str) -> str | None:
        blocks = self._entry_blocks
        if blocks is None:
            return None
        return (
            "entry_blocked"
            if blocks.blocking(strategy_id, symbol, operator=True) is not None
            else None
        )

    async def _converge_entry_blocks_now(self) -> None:
        control = self._operator_control
        if control is not None:
            await self._converge_entry_blocks(control.coordinator, control.safety)

    async def _converge_entry_blocks(
        self, coordinator: LiveExecutionCoordinator, safety: LedgerSafetyRepository
    ) -> None:
        """Cancel the resting entries a block that has begun covers, once per block."""

        blocks = self._entry_blocks
        if blocks is None or not self._composition.gate.orders_enabled:
            return
        for block in blocks.in_force():
            if not block.cancel_pending or block.cancelled_at is not None:
                continue
            for order in coordinator.pending_orders():
                operator = (order.tag or "").startswith("operator_") or (
                    order.strategy_id == MANUAL_OWNER
                )
                if (
                    order.strategy_id is not None
                    and order.logical_risk is StrategyRisk.INCREASE
                    and order.role is ExecutionOrderRole.PRIMARY
                    and block.covers(order.strategy_id, order.symbol, operator=operator)
                ):
                    try:
                        await self._route(
                            coordinator,
                            safety,
                            CancelOrder(order.client_order_id),
                            self._clock.now(),
                        )
                    except Exception:
                        logger.exception(
                            "could not cancel entry %s for block %d",
                            order.client_order_id,
                            block.block_id,
                        )
            await blocks.mark_cancelled(block.block_id)

    async def _manual_exit_set(
        self, request: dict[str, Any], context: LiveContext
    ) -> tuple[str, dict[str, Any]]:
        """Add one closing level to the operator's holding, or move or resize one."""

        exits = self._manual_exits
        if exits is None:
            raise ControlRejection("bot_not_running")
        symbol = self._instrument_symbols.canonical(request["instrument_id"])
        try:
            level = await exits.set(
                symbol,
                exit_id=request.get("exit_id"),
                role=request["role"],
                kind=request["kind"],
                price=request["price"],
                fraction=request.get("size"),
                mark=await self._mark(symbol, context),
            )
        except ExitRejection as exc:
            raise ControlRejection(exc.code) from None
        await self._converge_manual_exits(symbol)
        if level.role == "sl":
            stops = [item for item in exits.cached(symbol) if item.role == "sl"]
            await self._record_stop_change(
                symbol,
                "sl_moved"
                if request.get("exit_id")
                else "sl_set"
                if len(stops) == 1
                else "sl_added",
            )
        return "completed", {"exit": level.to_dict()}

    async def _manual_venue_exit_cancel(
        self, request: dict[str, Any], context: LiveContext
    ) -> tuple[str, dict[str, Any]]:
        return await self._cancel_external_order(request, context, require_exit=True)

    async def _manual_venue_order_cancel(self, request, context):
        return await self._cancel_external_order(request, context, require_exit=False)

    async def _cancel_external_order(self, request, context, *, require_exit):
        """Cancel the exact external exit the operator selected, without adopting it."""
        from ohlryn.application.live.manual_exits import venue_exit_level

        if not context.orders_enabled or not self._composition.gate.orders_enabled:
            raise ControlRejection("orders_disabled")
        exits = self._manual_exits
        if exits is None:
            raise ControlRejection("bot_not_running")
        symbol = self._instrument_symbols.canonical(request["instrument_id"])
        target_id = request["venue_order_id"]
        venue = self._composition.venue
        async with self._account_submission.hold():
            holding = context.ledger.position(symbol, MANUAL_OWNER)
            if require_exit and holding is None:
                raise ControlRejection("manual_position_not_found")
            try:
                observed = await venue.get_open_orders_strict(symbol)
            except Exception:
                raise ControlRejection("venue_orders_unavailable") from None
            matches = [
                replace(order, symbol=symbol)
                for order in observed
                if self._instrument_symbols.canonical(order.symbol) == symbol
                and order.order_id == target_id
                and (
                    not request.get("order_family") or order.order_family == request["order_family"]
                )
                and (
                    not request.get("client_order_id")
                    or order.client_order_id == request["client_order_id"]
                )
            ]
            if len(matches) != 1 or (
                require_exit and venue_exit_level(holding, matches[0]) is None
            ):
                raise ControlRejection("venue_exit_not_found_or_changed")
            target = matches[0]
            from ohlryn.application.live.external_manual_orders import account_order_fingerprint

            if request.get("cancel_fingerprint") and request[
                "cancel_fingerprint"
            ] != account_order_fingerprint(target):
                raise ControlRejection("venue_order_changed_review_again")
            if not require_exit:
                source = self._external_account_orders.get(
                    (symbol, target.order_family, target.order_id), {}
                )
                if (
                    source.get("owner") != MANUAL_OWNER
                    or source.get("origin") != "venue_external"
                    or not target.authorship_known
                ):
                    raise ControlRejection("venue_order_ownership_unverified")
            if any(
                known.client_order_id == target.client_order_id or known.order_id == target.order_id
                for known in exits.coordinator.orders(symbol)
            ):
                raise ControlRejection("venue_exit_is_managed")

            cancel_status_confirmed = False

            async def audit(status: str) -> None:
                if self._trade_store is not None:
                    from ohlryn.application.live.external_manual_orders import (
                        record_manual_order_action,
                    )

                    row = await record_manual_order_action(
                        self._trade_store,
                        context.ledger,
                        exits.coordinator,
                        replace(
                            target,
                            status=OrderStatus.CANCELED,
                            updated_at=max(context.now, target.updated_at),
                        )
                        if status == "completed" and cancel_status_confirmed
                        else target,
                        symbol,
                        request_id=request["request_id"],
                        at=context.now,
                        status=status,
                    )
                    self._external_account_orders[
                        (symbol, target.order_family, target.order_id)
                    ] = row

            await audit("attempted")
            try:
                try:
                    if target.order_family == "algo" or (
                        require_exit and not request.get("order_family")
                    ):
                        reply = await venue.cancel_algo_order(
                            symbol=symbol, algo_id=target.order_id
                        )
                    else:
                        reply = await venue.cancel_order(symbol=symbol, order_id=target.order_id)
                except UnsupportedOperation:
                    reply = await venue.cancel_order(symbol=symbol, order_id=target.order_id)
                cancel_status_confirmed = isinstance(reply, Mapping) and str(
                    reply.get("algoStatus") or reply.get("status") or ""
                ).lower() in {"canceled", "cancelled"}
                remaining = await venue.get_open_orders_strict(symbol)
                if any(
                    order.order_id == target.order_id and order.order_family == target.order_family
                    for order in remaining
                ):
                    raise RuntimeError("venue exit cancellation not confirmed")
            except Exception:
                # A timeout may follow a successful cancel. The durable receipt
                # keeps this attempt uncertain; a repeated request never sends again.
                logger.warning(
                    "could not confirm the selected venue exit cancellation", exc_info=True
                )
                await audit("uncertain")
                return "uncertain", {
                    "outcomes": [
                        {
                            "status": "uncertain",
                            "error": {
                                "code": "venue_exit_cancel_uncertain",
                                "message": "Check venue state; cancellation was attempted.",
                            },
                        }
                    ]
                }
            for cache in (
                self._observed_external_conditionals,
                self._unowned_conditionals,
                self._listed_external_orders,
            ):
                for key, observed_order in tuple(cache.items()):
                    if (
                        key[0] == symbol
                        and key[2] == target.order_id
                        and observed_order.order_family == target.order_family
                    ):
                        cache.pop(key)
            self._sync_external_exits()
            await audit("completed")
            self._cancelled += 1
            return "completed", {"venue_order_id": target.order_id}

    async def _manual_exit_remove(
        self, request: dict[str, Any], context: LiveContext
    ) -> tuple[str, dict[str, Any]]:
        exits = self._manual_exits
        if exits is None:
            raise ControlRejection("bot_not_running")
        symbol = self._instrument_symbols.canonical(request["instrument_id"])
        try:
            removed = await exits.remove(symbol, request["exit_id"])
        except ExitRejection as exc:
            raise ControlRejection(exc.code) from None
        if removed.role == "sl":
            await self._record_stop_change(symbol, "sl_removed")
        await self._converge_manual_exits(symbol)
        return "completed", {"exit": removed.to_dict()}

    async def _attach_manual_exits(
        self, entry_client_order_id: str, symbol: str, exits: list[AttachedExit]
    ) -> None:
        if self._manual_exits is not None:
            await self._manual_exits.attach(entry_client_order_id, symbol, exits)

    async def _mark(self, symbol: str, context: LiveContext) -> float | None:
        """The price a level is checked against so it does not fire the moment it rests."""

        position = self._observed_positions.get(symbol)
        if position is not None and math.isfinite(position.mark_price) and position.mark_price > 0:
            return position.mark_price
        try:
            return float(await context.market.get_current_price(symbol))
        except Exception:
            return None

    async def _settle_open_orders(self, coordinator: LiveExecutionCoordinator, symbol: str) -> None:
        """Ask the venue about every open order on ``symbol`` before a booking.

        A resting order -- a strategy's venue stop, a limit -- can have filled
        at the venue while its fill is still on its way: a stream gap, a late
        push. The account would then show that fill as a difference nobody
        explains, and booking it as the operator's would hide it behind a
        reconciled ledger while the strategy still believes it holds. Read
        here, its fill reaches the ledger first, and the guard after this
        refuses the booking.
        """

        for snapshot in coordinator.orders(symbol):
            if snapshot.status.is_terminal:
                continue
            observation = await self._composition.venue.get_order(
                symbol=snapshot.symbol,
                order_id=snapshot.order_id,
                client_order_id=snapshot.client_order_id,
            )
            if observation is None:
                if coordinator.may_never_have_been_placed(snapshot.client_order_id):
                    continue
                raise ControlRejection("orders_unresolved")
            await coordinator.on_exchange_update(observation)

    def _refuse_while_fills_settle(
        self,
        coordinator: LiveExecutionCoordinator,
        ledger: LivePositionLedger,
        symbol: str,
        now: datetime,
    ) -> None:
        """Refuse a booking while the ledger may still be behind the account.

        A market order not yet settled, a fill still in the outbox, or one
        applied seconds ago that the venue's position read may not show yet:
        each makes the difference on screen something other than the
        operator's, and booking it would hide a strategy's fill as theirs.
        """

        unsettled = _fills_unsettled(coordinator, ledger, symbol, now)
        if unsettled is not None:
            raise ControlRejection(unsettled)

    async def _reconcile_after_manual_change(
        self,
        coordinator: LiveExecutionCoordinator,
        ledger: LivePositionLedger,
        observed: Sequence[ExchangePosition],
        symbol: str,
    ) -> None:
        # The booking is durable already; failing to classify it now only
        # leaves that to the next audit, and must not read as the command failing.
        try:
            await self._reconcile_positions(coordinator, ledger, observed, only=symbol)
        except Exception:
            logger.exception("%s: could not reconcile after a manual holding changed", symbol)

    async def _inform(self, message: str) -> None:
        if self._state_notifier is not None:
            await announce(self._state_notifier, "info", message)

    async def operator_command(self, request_id: str) -> None:
        """Carry out one accepted operator command now, or refuse it now.

        What the API calls, in this process, for a command it has just written
        to the inbox -- the bot's own order interface, rather than the inbox
        read on the next tick. One that cannot be carried out now is refused
        with the reason: the run is not running, or it adds exposure while the
        run is paused or has not reconciled its account. One that takes risk
        off is carried out in both of those.
        """

        store = self._control_store
        if store is None:
            return
        control, context = self._operator_control, self._live_context
        if control is None or context is None or self._stopping.is_set():
            store.refuse(request_id, "bot_not_running", "The bot is not running; nothing was sent.")
            return

        async def run(now: datetime, payloads: tuple[Any, ...]) -> None:
            await control.execute(request_id, replace(context, now=now))
            self._schedule_coordinator(self._clock.now())
            self._revision += 1

        # Through the queue, so it never runs beside a decision; it is still
        # carried out in this request, at most one running task away. A halt
        # takes risk off and goes ahead of a decision due at the same moment,
        # as a stop that the price reached does.
        record = store.get(request_id)
        action = record.get("action") if isinstance(record, dict) else None
        priority = Priority.PROTECT if action == "safety_halt" else Priority.EVENT
        await self._scheduler.run_now(
            ("operator", request_id), run, priority=priority, label="operator command"
        )

    async def _resume_operator_commands(self, context: LiveContext, now: datetime) -> None:
        """Carry on commands waiting on an order, in case its update went unannounced.

        Not a command read from the inbox: one already carried out and waiting
        for an increase's cancellation is carried on here too, because the
        update that settled that order may have reached the run by a path that
        does not announce it. A failure here is the command's, not the tick's.
        """

        if self._operator_control is None:
            return
        try:
            await self._operator_control.resume(replace(context, now=now))
        except Exception:
            logger.exception("could not carry on the operator commands waiting on an order")

    def _increase_refusal(self) -> str | None:
        """Why an operator's increase may not go out right now, if it may not."""

        if self._read_paused() is not False:
            return "paused"
        if not self._exposure_ready:
            return "account_not_reconciled"
        return None

    async def _after_order_change(
        self, symbol: str, order: ExecutionOrderSnapshot | None = None
    ) -> None:
        """Carry on what was waiting for an order on ``symbol`` to settle.

        A deferred decrease, an operator command waiting on a cancellation,
        and -- for an order that reached its end -- whatever its strategy
        asks for on that: a ladder level to replace, a decrease to ask for
        again, a round trip to announce.
        """

        admission = self._decrease_admission
        if admission is not None:
            await self._resume_decreases(admission, symbol)
        await self._converge_manual_exits(symbol)
        control, context = self._operator_control, self._live_context
        if control is not None and context is not None:
            await control.resume(replace(context, now=self._clock.now()), symbol)
        coordinator, safety = self._coordinator, self._safety
        if (
            order is None
            or not order.status.is_terminal
            or order.strategy_id is None
            or coordinator is None
            or safety is None
            or context is None
        ):
            return
        if coordinator.has_pending_fill_projection(order.client_order_id):
            # Its fill has not reached the ledger yet; the strategy would read
            # a position the fill has not changed. Asked again in a moment,
            # by which time the outbox has delivered it -- for as long as a
            # stuck outbox is worth waiting on, and then no more.
            tries = self._settle_redeliveries.get(order.client_order_id, 0) + 1
            self._settle_redeliveries[order.client_order_id] = tries
            if tries > SETTLE_REDELIVERY_LIMIT:
                logger.warning(
                    "order %s settled %d seconds ago and its fill is still not projected; "
                    "its strategy is not told again",
                    order.client_order_id,
                    tries,
                )
                self._settle_redeliveries.pop(order.client_order_id, None)
                return
            settled_order = order

            async def later(now: datetime, payloads: tuple[Any, ...]) -> None:
                await self._after_order_change(settled_order.symbol, settled_order)

            self._scheduler.at(
                ("settled", order.client_order_id),
                self._clock.now() + timedelta(seconds=1),
                later,
                priority=Priority.PROTECT,
                label="settled submission",
            )
            return
        self._settle_redeliveries.pop(order.client_order_id, None)
        for strategy in self._composition.strategies:
            if strategy.strategy_id != order.strategy_id:
                continue
            settled = getattr(strategy, "on_order_settled", None)
            if not callable(settled):
                continue
            now = self._clock.now()
            try:
                commands = await settled(replace(context, now=now), order)
            except Exception:
                logger.exception(
                    "strategy %s could not answer for its settled order %s",
                    strategy.strategy_id,
                    order.client_order_id,
                )
                continue
            if commands:
                await self._apply_commands(
                    coordinator,
                    safety,
                    strategy,
                    commands,
                    now,
                    replace(context, now=now),
                    allow_increase=self._exposure_ready,
                )
            # A close this order cut short -- a decision deferred behind it, a
            # resize placed before the exits were asked -- names now as its
            # next decision; the candle is asked again inside itself. A close
            # already standing sooner is left where it is.
            self._pull_candle_forward(strategy, self._clock.now())

    async def _resume_decreases(
        self,
        admission: StrategyDecreaseAdmission,
        symbol: str,
    ) -> None:
        if not self._decrease_admission_ready:
            return
        async with self._account_submission.hold():
            self._submitted += await admission.on_projection(symbol)

    async def _converge_safety(
        self,
        coordinator: LiveExecutionCoordinator,
        safety: LedgerSafetyRepository,
    ) -> None:
        """Cancel only this coordinator's pending entry orders while halted.

        The coordinator aggregate is the authority boundary: venue orders that
        do not appear in it are external/manual and are never candidates.
        """

        if not self._composition.gate.orders_enabled:
            return
        status = await safety.status()
        if status.exposure_allowed:
            return
        for order in coordinator.orders():
            if (
                order.status.is_terminal
                or order.logical_risk is StrategyRisk.DECREASE
                or order.cancel_requested_at is not None
            ):
                continue
            try:
                await coordinator.cancel(order.client_order_id)
            except Exception:
                logger.exception(
                    "safety-control could not cancel owned entry order %s",
                    order.client_order_id,
                )
            else:
                self._cancelled += 1

    async def _apply(
        self,
        coordinator: LiveExecutionCoordinator,
        safety: LedgerSafetyRepository,
        strategy: LiveHandler,
        commands: Sequence[OrderCommand],
        now: datetime,
        context: LiveContext,
        *,
        allow_increase: bool,
    ) -> None:
        prepare = getattr(strategy, "prepare_portfolio_order", None)
        result = getattr(strategy, "portfolio_order_result", None)
        for command in commands:
            increase = (
                isinstance(command, SubmitOrder)
                and command.intent.logical_risk is StrategyRisk.INCREASE
            )
            if increase:
                await self._increase_admission.acquire()
            try:
                async with self._account_submission.hold():
                    portfolio = await prepare(context, command) if callable(prepare) else None
                    if portfolio is False:
                        break
                    await self._apply_commands(
                        coordinator,
                        safety,
                        strategy,
                        (command,),
                        now,
                        context,
                        allow_increase=allow_increase,
                        admission_locked=True,
                    )
                    if portfolio is True:
                        if not callable(result):
                            raise RuntimeError("portfolio submission result handler is missing")
                        if not await result(context, command):
                            break
            finally:
                if increase:
                    self._increase_admission.release()

    async def _apply_commands(
        self,
        coordinator: LiveExecutionCoordinator,
        safety: LedgerSafetyRepository,
        strategy: LiveHandler,
        commands: Sequence[OrderCommand],
        now: datetime,
        context: LiveContext,
        *,
        allow_increase: bool,
        admission_locked: bool = False,
    ) -> None:
        for command in commands:
            increase = (
                isinstance(command, SubmitOrder)
                and command.intent.logical_risk is StrategyRisk.INCREASE
            )
            # Held from the checks below through the submission, and shared with
            # operator commands. Two increases checked side by side could both
            # pass a limit only one of them fits under; and an operator's close
            # or pause landing between this check and the send -- the request
            # runs between this tick's awaits -- must find it either already
            # sent, or not yet checked.
            if increase and not admission_locked:
                await self._increase_admission.acquire()
            try:
                conditional_reason = (
                    self._conditional_hold_reason(command.intent.symbol, command.intent, context)
                    if increase and isinstance(command, SubmitOrder)
                    else None
                )
                if (
                    isinstance(command, SubmitOrder)
                    and command.intent.logical_risk is StrategyRisk.INCREASE
                    and (
                        not allow_increase
                        or command.intent.symbol in self._position_mismatch_symbols
                        or conditional_reason is not None
                    )
                ):
                    self._suppressed += 1
                    reason = (
                        "account_not_reconciled"
                        if not allow_increase
                        else "position_mismatch"
                        if command.intent.symbol in self._position_mismatch_symbols
                        else conditional_reason or "unowned_conditional_order"
                    )
                    logger.warning(
                        "strategy %s: not submitting exposure-increasing order %s while "
                        "account or order ownership reconciliation is incomplete; "
                        "symbol=%s reason=%s",
                        strategy.strategy_id,
                        command.intent.client_order_id,
                        command.intent.symbol,
                        reason,
                    )
                    _note_held(
                        strategy,
                        command,
                        reason,
                    )
                    await self._discard_unsent_grid_attempt(context, command)
                    continue
                block = (
                    self._entry_blocks.blocking(
                        strategy.strategy_id, command.intent.symbol, operator=False
                    )
                    if increase
                    and self._entry_blocks is not None
                    and isinstance(command, SubmitOrder)
                    else None
                )
                if block is not None:
                    assert isinstance(command, SubmitOrder)
                    self._suppressed += 1
                    key = (block.block_id, strategy.strategy_id, command.intent.symbol)
                    if key not in self._reported_blocks:
                        self._reported_blocks.add(key)
                        logger.warning(
                            "strategy %s: entry block %d holds back exposure-increasing orders "
                            "on %s; this signal is skipped, not sent when the block ends",
                            strategy.strategy_id,
                            block.block_id,
                            command.intent.symbol,
                        )
                    _note_held(strategy, command, "entry_block")
                    await self._discard_unsent_grid_attempt(context, command)
                    continue
                if (
                    self._operator_control is not None
                    and isinstance(command, SubmitOrder)
                    and command.intent.logical_risk is StrategyRisk.INCREASE
                    and self._operator_control.blocks_increase(
                        strategy.strategy_id, command.intent.symbol
                    )
                ):
                    self._suppressed += 1
                    logger.warning(
                        "strategy %s: not submitting exposure-increasing order %s while an "
                        "operator close of %s is in progress",
                        strategy.strategy_id,
                        command.intent.client_order_id,
                        command.intent.symbol,
                    )
                    _note_held(strategy, command, "operator_close_in_progress")
                    await self._discard_unsent_grid_attempt(context, command)
                    continue
                if (
                    isinstance(command, SubmitOrder)
                    and command.intent.logical_risk is StrategyRisk.INCREASE
                    and self._read_paused() is not False
                ):
                    # A pause is carried out the moment it is accepted, so it can
                    # land after this tick asked its strategies and before what
                    # they answered is sent. What adds exposure is held back; what
                    # takes it off still goes, because holding back a stop loss is
                    # not what pausing means. A pause that cannot be read is
                    # treated as one here, and only here.
                    self._suppressed += 1
                    logger.warning(
                        "strategy %s: not submitting exposure-increasing order %s; the run "
                        "was paused while this tick was deciding",
                        strategy.strategy_id,
                        command.intent.client_order_id,
                    )
                    _note_held(strategy, command, "paused")
                    await self._discard_unsent_grid_attempt(context, command)
                    continue
                breach = await self._breaches_limits(strategy, command, context)
                if breach is not None:
                    self._breached += 1
                    logger.warning(
                        "strategy %s: not sending this order because %s",
                        strategy.strategy_id,
                        breach,
                    )
                    _note_held(strategy, command, "safety_limit")
                    await self._discard_unsent_grid_attempt(context, command)
                    continue
                try:
                    routed = await self._route(coordinator, safety, command, now)
                except Exception as exc:
                    # Counted as well as logged: otherwise a run whose commands are
                    # all being refused reads exactly like a quiet one, and
                    # "nothing was submitted" looks like "nothing was wanted".
                    self._refused += 1
                    self._order_command_refusal_streak += 1
                    target = _command_target(coordinator, command)
                    code = _refusal_code(exc)
                    # One line that says what and why. The traceback below it is
                    # for whoever debugs the connector; the operator reading an
                    # alert needs the order and the venue's own answer, and a
                    # refusal that repeats every tick is the same news each time.
                    logger.exception(
                        "strategy %s: %s %s was refused: %s",
                        strategy.strategy_id,
                        type(command).__name__,
                        target.text,
                        _refusal_reason(exc),
                        extra={
                            REPEAT_KEY: (
                                strategy.strategy_id,
                                type(command).__name__,
                                target.symbol,
                                target.side,
                                target.tag,
                                code,
                            )
                        },
                    )
                    if not isinstance(exc, AmbiguousOrderSubmission):
                        self._order_refused(
                            _command_subject(strategy.strategy_id, command, target),
                            _RefusedOrder(
                                strategy.strategy_id,
                                target.symbol,
                                _command_order_id(command),
                                increase,
                                isinstance(command, CancelOrder),
                                now,
                            ),
                            code,
                        )
                    threshold = self._composition.config.runtime.order_command_refusal_threshold
                    if threshold == self._order_command_refusal_streak:
                        await self._trip_safety(
                            safety,
                            trigger="order-command-refusals",
                            reason=(
                                f"routed order commands were refused {threshold} consecutive "
                                f"time{'s' if threshold != 1 else ''}"
                            ),
                        )
                    self._settle_if_done(coordinator, command)
                else:
                    if routed:
                        self._order_command_refusal_streak = 0
                        self._order_accepted(
                            _command_subject(
                                strategy.strategy_id,
                                command,
                                _command_target(coordinator, command),
                            )
                        )
                        self._settle_if_done(coordinator, command)
                    else:
                        if increase:
                            _note_held(strategy, command, "order_gate")
                        elif isinstance(command, SubmitOrder):
                            _trace_order_admission(command.intent, "order_gate")
                        await self._discard_unsent_grid_attempt(context, command)
            finally:
                if increase and not admission_locked:
                    self._increase_admission.release()

    def _settle_if_done(self, coordinator: LiveExecutionCoordinator, command: OrderCommand) -> None:
        """An outcome the submission itself returned -- refused, filled, filled in part and
        done -- is an outcome like one the venue pushes later: the strategy hears it.

        Through the queue, as the next task, rather than inside the submission:
        what the strategy answers -- the remainder of a decrease asked for
        again, a stop it now waits to place -- is applied on its own turn.
        """

        if not isinstance(command, SubmitOrder):
            return
        lookup = getattr(coordinator, "get_order", None)
        done = lookup(command.intent.client_order_id) if callable(lookup) else None
        if done is None or not getattr(done, "status", None) or not done.status.is_terminal:
            return

        async def run(now: datetime, payloads: tuple[Any, ...]) -> None:
            await self._after_order_change(done.symbol, done)

        self._scheduler.post(
            ("settled", done.client_order_id),
            run,
            priority=Priority.PROTECT,
            label="settled submission",
        )

    def _read_paused(self) -> bool | None:
        """Whether the operator has paused this run; ``None`` when that cannot be read."""

        if self._operator_control is None:
            return False
        try:
            return bool(self._operator_control.store.status()["paused"])
        except Exception:
            logger.exception("could not read whether this run is paused")
            return None

    async def _discard_unsent_grid_attempt(
        self, context: LiveContext, command: OrderCommand
    ) -> None:
        """Remove an attempt only when routing proved no venue call was made."""

        if not isinstance(command, SubmitOrder):
            return
        client_order_id = command.intent.client_order_id
        if not is_compact_grid_order_id(client_order_id):
            return
        state_key = f"grid_ladder:{command.intent.strategy_id}:{command.intent.symbol}"
        state = await context.store.get_kv(state_key)
        if not isinstance(state, dict) or client_order_id not in state.get("prepared_attempts", {}):
            return
        prepared = dict(state["prepared_attempts"])
        prepared.pop(client_order_id)
        state = {
            **state,
            "prepared_attempts": prepared,
            "attempt_ids": [
                attempt for attempt in state["attempt_ids"] if attempt != client_order_id
            ],
        }
        await context.store.set_kv(state_key, state)

    async def _trip_safety(
        self,
        safety: LedgerSafetyRepository,
        *,
        trigger: str,
        reason: str,
    ) -> None:
        """Latch an automatic incident without making an artifact fault fail open."""

        try:
            status = await safety.halt(
                occurred_at=self._clock.now(),
                trigger=trigger,
                source="live-runner",
                reason=reason,
            )
        except SafetyControlError:
            logger.exception("could not persist automatic safety-control incident")
            return
        except Exception:
            # Not caught -- re-raised below, which takes the run down with the
            # latch still closed. Catching here would turn a latch that could
            # not be written into a run that carries on, which is the one thing
            # this path exists to prevent.
            #
            # What is added is visibility. The incident is lost: nothing durable
            # records it, so the next start-up reads a latch that still says
            # running and the operator is told the run failed. Say plainly, at
            # the moment it happens, that the halt was not recorded.
            logger.critical(
                "safety-control halt was NOT recorded (%s): this run stops with entry "
                "still closed, but the next start-up will not know about this incident "
                "and will come up armed. Re-arm deliberately after reviewing: %s",
                trigger,
                reason,
            )
            self._problem(
                "safety halt not recorded",
                "safety latch",
                level=logging.CRITICAL,
                cause=trigger,
                already_logged=True,
            )
            raise
        logger.error(
            "safety-control entry halt latched: incident %s (%s)",
            status.incident_id,
            reason,
        )
        self._safety_observed(status)
        self._converged_incident = status.incident_id
        # The latch closed this instant; the entry orders it withholds are
        # cancelled this instant too, not at a later look.
        self._scheduler.post(
            ("safety",), self._run_safety, priority=Priority.PROTECT, label="safety convergence"
        )

    async def _safety_halt_command(
        self, request: dict[str, Any], context: LiveContext
    ) -> tuple[str, dict[str, Any]]:
        """Latch the entry halt an operator asked for, and converge on it now."""

        safety = self._safety
        if safety is None:
            raise ControlRejection("safety_unavailable")
        try:
            status = await safety.halt(
                occurred_at=context.now,
                trigger="manual",
                source="operator-api",
                reason=str(request["reason"]),
            )
        except (SafetyControlError, ValueError) as exc:
            logger.error("the operator's safety halt could not be recorded: %s", exc)
            raise ControlRejection("safety_halt_failed") from None
        logger.error(
            "safety-control entry halt latched by the operator: incident %s (%s)",
            status.incident_id,
            request["reason"],
        )
        self._safety_observed(status)
        coordinator = self._coordinator
        if coordinator is not None:
            await self._converge_safety(coordinator, safety)
        self._converged_incident = status.incident_id
        return "completed", {"safety": _safety_document(status)}

    async def _safety_rearm_command(
        self, request: dict[str, Any], context: LiveContext
    ) -> tuple[str, dict[str, Any]]:
        safety = self._safety
        if safety is None:
            raise ControlRejection("safety_unavailable")
        try:
            status = await safety.rearm(str(request["incident_id"]))
        except SafetyTransitionError as exc:
            logger.warning("the operator's safety re-arm was refused: %s", exc)
            raise ControlRejection("safety_rearm_refused") from None
        except (SafetyControlError, ValueError) as exc:
            logger.error("the operator's safety re-arm could not be recorded: %s", exc)
            raise ControlRejection("safety_rearm_failed") from None
        logger.warning("safety-control re-armed by the operator (revision %s)", status.revision)
        self._safety_observed(status)
        self._converged_incident = None
        return "completed", {"safety": _safety_document(status)}

    async def _bind_margin(self, venue: IExchange, *, startup: bool = True) -> None:
        """Assure the configured margin mode, then set each symbol's leverage.

        Order size is computed from a declared leverage. Until this ran, that
        declaration reached the arithmetic and never reached the account, so a
        strategy sized for 3x on an account left at 10x asked for a third of
        the margin it thought it was posting -- and the number that decided
        whether it was liquidated was the account's, not the config's.

        Only on a run that may write. A read-only run has no capability to set
        either, which is the point of it, and a run that cannot trade does not
        need the account changed to be correct about what it is not doing.

        A venue that refuses is a run that stops. Continuing would trade at a
        leverage nothing chose, and there is no reading of that which is safer
        than not trading -- an account is not a place to find out later.
        """

        if not self._composition.gate.orders_enabled:
            return
        if not self._composition.declarations.margin_supported:
            # Not a skipped step -- a step this account does not have. The
            # venue says so itself, so the omission is traceable to a
            # declaration rather than to a connector that answered the call
            # and did nothing, which is the failure this binding exists to
            # prevent.
            logger.info(
                "%s accounts have no margin mode or leverage to bind; neither was set on the venue",
                self._composition.venue_reference,
            )
            return
        # The policy is the account's -- cross margin pools one account's
        # collateral, so it is not a thing two strategies can hold differently.
        # What each strategy runs *at* is its own declaration.
        mode = MarginMode(self._composition.config.account.margin_policy)
        bindings: dict[str, tuple[str, int, list[str]]] = {}
        for handler in self._composition.strategies:
            for symbol in getattr(handler, "instrument_ids", ()):
                per_instrument = getattr(handler, "sizing_leverage_for", None)
                leverage = max(
                    int(
                        per_instrument(symbol)
                        if callable(per_instrument)
                        else _sizing_leverage(handler)
                    ),
                    1,
                )
                canonical = self._instrument_symbols.canonical(symbol)
                key = self._instrument_symbols.correlation_key(canonical)
                existing = bindings.get(key)
                if existing is not None and existing[1] != leverage:
                    raise ValueError(
                        f"shared symbol {canonical} declares conflicting leverage: "
                        f"{existing[1]}x for {', '.join(existing[2])} and "
                        f"{leverage}x for {handler.strategy_id}; no venue setting was changed"
                    )
                if existing is None:
                    bindings[key] = (canonical, leverage, [handler.strategy_id])
                else:
                    existing[2].append(handler.strategy_id)
        # The operator's own holdings depend on their symbol's leverage too. One
        # a strategy now declares at another leverage is the same conflict as
        # two strategies disagreeing; one no strategy declares keeps its own.
        restored_bindings = (
            {} if self._leverage_admission is None else self._leverage_admission.bindings()
        )
        for trade in () if self._ledger is None else self._ledger.manual_positions():
            canonical = self._instrument_symbols.canonical(trade.pair)
            key = self._instrument_symbols.correlation_key(canonical)
            leverage = restored_bindings.get(canonical, max(int(trade.leverage), 1))
            existing = bindings.get(key)
            if existing is None:
                bindings[key] = (canonical, leverage, [MANUAL_OWNER])
            elif existing[1] != leverage and MANUAL_OWNER not in existing[2]:
                message = (
                    f"shared symbol {canonical} declares conflicting leverage: "
                    f"{existing[1]}x for {', '.join(existing[2])} and {leverage}x for "
                    "the operator's manual holding; no venue setting was changed"
                )
                if startup:
                    raise ValueError(message)
                # A dynamic universe selecting it mid-run must not stop the run
                # holding it: the holding keeps its leverage, and leverage
                # admission refuses the strategy's increases there.
                logger.error("%s; that strategy cannot add exposure on it", message)
                bindings[key] = (canonical, leverage, [MANUAL_OWNER])
        ordered_bindings = sorted(bindings.values())
        await venue.ensure_margin_mode(tuple(symbol for symbol, _, _ in ordered_bindings), mode)
        restored = {} if self._leverage_admission is None else self._leverage_admission.bindings()
        for symbol, leverage, strategy_ids in ordered_bindings:
            if symbol in restored:
                continue
            await venue.set_leverage(symbol, leverage)
            logger.info(
                "strategies %s: %s set to %s margin at %dx",
                ", ".join(strategy_ids),
                symbol,
                mode.value,
                leverage,
            )

    async def _breaches_limits(
        self,
        strategy: CommandOwner,
        command: OrderCommand,
        context: LiveContext,
    ) -> str | None:
        """Why this order must not be sent, or ``None`` if nothing says so.

        The limits a live config states are the operator's, not the strategy's.
        A strategy declaring ``max_open_trades`` is saying what it is; a config
        stating ``max_open_positions`` is saying what this deployment is allowed
        to become, and the two are checked separately because the second exists
        to bound a strategy that was wrong about the first.

        Checked here rather than inside the driver for the same reason: a
        strategy cannot be the thing that enforces a limit placed on it.

        Only orders that increase strategy-owned risk are held to these.
        Venue ``reduceOnly`` is account-level wire semantics and cannot answer
        this question on a shared one-way symbol.
        """

        if not isinstance(command, SubmitOrder):
            return None
        intent = command.intent
        if intent.logical_risk is StrategyRisk.DECREASE:
            return None
        limits = self._safety_limits.get(strategy.strategy_id)
        if not limits:
            return None

        cap = limits.get("max_open_positions")
        if cap is not None:
            held = context.ledger.positions_of(strategy.strategy_id)
            committed = {trade.pair for trade in held}
            if intent.tag == "portfolio_rebalance":
                committed.update(
                    order.symbol
                    for order in context.order_book.pending(strategy_id=strategy.strategy_id)
                    if order.logical_risk is StrategyRisk.INCREASE
                )
            opening = intent.symbol not in committed
            if opening and len(committed) >= cap:
                return (
                    f"it would open position {len(committed) + 1} and this config states "
                    f"max_open_positions {cap:g}"
                )

        ceiling = limits.get("max_notional")
        if ceiling is not None:
            price = intent.price
            if price is None:
                try:
                    price = float(await context.market.get_current_price(intent.symbol))
                except Exception:
                    # A limit that cannot be evaluated is not a limit that
                    # passed. The order waits for a tick where the price is
                    # readable, which is also a tick where the venue is
                    # answering at all.
                    return "this run could not read a price to hold it against max_notional"
            notional = float(intent.amount) * price
            if notional > ceiling:
                return (
                    f"its notional {notional:g} is over the max_notional {ceiling:g} "
                    "this config states"
                )
        return None

    async def _route(
        self,
        coordinator: LiveExecutionCoordinator,
        safety: LedgerSafetyRepository,
        command: OrderCommand,
        now: datetime,
    ) -> bool:
        async with self._account_submission.hold():
            return await self._route_locked(coordinator, safety, command, now)

    async def _route_locked(
        self,
        coordinator: LiveExecutionCoordinator,
        safety: LedgerSafetyRepository,
        command: OrderCommand,
        now: datetime,
    ) -> bool:
        if isinstance(command, CancelOrder) and (
            is_compact_grid_order_id(command.client_order_id) or ":g:" in command.client_order_id
        ):
            owned = coordinator.get_order(command.client_order_id)
            if (
                not self._exposure_ready
                or owned is None
                or owned.symbol in self._position_mismatch_symbols
            ):
                self._suppressed += 1
                logger.warning(
                    "not cancelling Grid order %s while account or order ownership "
                    "reconciliation is incomplete",
                    command.client_order_id,
                )
                return False
        enabled = self._composition.gate.orders_enabled
        if isinstance(command, SubmitOrder):
            conditional_reason = (
                self._conditional_hold_reason(command.intent.symbol, command.intent)
                if command.intent.logical_risk is StrategyRisk.INCREASE
                else None
            )
            if command.intent.logical_risk is StrategyRisk.INCREASE and (
                not self._exposure_ready
                or command.intent.symbol in self._position_mismatch_symbols
                or conditional_reason is not None
            ):
                self._suppressed += 1
                logger.warning(
                    "not submitting exposure-increasing order %s while account or order "
                    "ownership reconciliation is incomplete; symbol=%s reason=%s",
                    command.intent.client_order_id,
                    command.intent.symbol,
                    "account_not_reconciled"
                    if not self._exposure_ready
                    else "position_mismatch"
                    if command.intent.symbol in self._position_mismatch_symbols
                    else conditional_reason,
                )
                return False
            if not enabled:
                self._suppressed += 1
                _report_suppressed(command.intent, now)
                return False
            if command.intent.logical_risk is StrategyRisk.INCREASE:
                async with safety.exposure_admission() as status:
                    if not status.exposure_allowed:
                        self._suppressed += 1
                        logger.warning(
                            "safety-control %s (%s): not submitting exposure-increasing order %s",
                            status.state.value,
                            status.reason or status.artifact_status.value,
                            command.intent.client_order_id,
                        )
                        return False
                    if self._leverage_admission is not None:
                        if self._live_context is None:
                            raise RuntimeError("live leverage context unavailable")
                        try:
                            intent = await self._leverage_admission.admit(
                                command.intent,
                                self._live_context,
                                fill_projection_pending=_unprojected_fill(coordinator),
                            )
                        except LeverageAdmissionError as exc:
                            raise ControlRejection(exc.code) from None
                    else:
                        intent = command.intent
                    if not await self._submit_account_order(coordinator, intent):
                        return False
                    await self._remember_manual_protection_admission(intent.symbol)
            else:
                admission = self._decrease_admission
                if admission is not None and command.intent.logical_risk is StrategyRisk.DECREASE:
                    if not await admission.submit(command.intent):
                        return False
                else:
                    if not await self._submit_account_order(coordinator, command.intent):
                        return False
            self._submitted += 1
            return True
        if isinstance(command, CancelOrder):
            if not enabled:
                self._suppressed += 1
                logger.info("orders are disabled: not cancelling %s", command.client_order_id)
                return False
            await coordinator.cancel(command.client_order_id)
            self._cancelled += 1
            return True
        raise TypeError(f"a live strategy returned {type(command).__name__}, not an order command")

    async def _submit_account_order(self, coordinator, intent, *, context=None) -> bool:
        async with self._account_submission.hold():
            context = context or self._live_context
            declarations = getattr(self._composition, "declarations", None)
            if (
                context is not None
                and getattr(declarations, "margin_supported", True)
                and opposing_owners(
                    context, (*context.order_book.pending(include_protective=True), intent)
                )
            ):
                leverage = intent.sizing_leverage or next(
                    (p.leverage for p in context.ledger.positions(intent.symbol)), 1
                )
                try:
                    snapshot = await NetMargin.read(
                        context, {intent.symbol}, lambda symbol: leverage
                    )
                    required = snapshot.additional(((intent.symbol, intent.side, intent.amount),))
                    if required > snapshot.available:
                        raise PortfolioTargetError(
                            "insufficient free margin for the net position change"
                        )
                except (PortfolioTargetError, LiveError, OSError, TimeoutError) as exc:
                    logger.warning("not submitting %s: %s", intent.client_order_id, exc)
                    return False
            _trace_order_admission(intent, "allowed")
            await coordinator.submit(intent)
            return True

    # ---- stopping --------------------------------------------------------

    def _install_signal_handlers(self, stack: AsyncExitStack) -> None:
        """Turn a terminal or a service manager's stop into a normal shutdown.

        Registered on the running loop where the platform supports it. A run
        without handlers still stops on ``KeyboardInterrupt``; it just unwinds
        through the exception rather than through the loop's own exit.
        """

        loop = asyncio.get_running_loop()
        for name in ("SIGINT", "SIGTERM"):
            number = getattr(signal, name, None)
            if number is None:  # pragma: no cover - POSIX has both
                continue
            try:
                loop.add_signal_handler(number, self.stop)
            except (NotImplementedError, RuntimeError, ValueError):  # pragma: no cover
                continue
            stack.callback(_remove_signal_handler, loop, number)


#: How long one teardown step is given before the unwind moves past it. Long
#: enough that an ordinary close finishes, short enough that a hung one does
#: not hold the rest hostage.
TEARDOWN_TIMEOUT = timedelta(seconds=10)


@asynccontextmanager
async def _venue_phase(label: str) -> AsyncIterator[None]:
    """Report a venue that failed while the run was opening, rather than raising it raw.

    A connector is third-party code talking to somebody else's server, and the
    ways it fails -- a clock the exchange will not accept, an endpoint that is
    down, a key that was revoked -- are the outside world rather than a defect
    here. Left unwrapped they reach the command line as a traceback, which
    tells an operator that Ohlryn is broken and buries the line that says what
    to fix.

    Only this runner's own venue calls are wrapped. A strategy raising during
    ``start`` is its own code failing, and calling that a venue fault would
    point an operator at the exchange for a bug in their strategy.
    """

    try:
        yield
    except LiveApplicationError:
        # Already the answer this boundary exists to give.
        raise
    except Exception as exc:
        raise LiveVenueError(f"the venue failed while {label}: {exc}") from exc


async def _bounded(close: Callable[[], Awaitable[None]], label: str) -> None:
    """Run one teardown step, and go on without it if it will not finish.

    The stack unwinds in reverse, so what is released last is what was acquired
    first: the durable store and then the directory lock. Those two are the
    steps that must not be skipped -- a store left open holds a worker thread
    that keeps the process alive, and a lock left held refuses the next run.
    Everything unwound before them talks to a network, and a network step can
    hang rather than fail.

    So a step that will not finish is abandoned and said out loud, rather than
    being waited on by the things that come after it.
    """

    try:
        await asyncio.wait_for(close(), timeout=TEARDOWN_TIMEOUT.total_seconds())
    except TimeoutError:
        logger.warning(
            "closing %s did not finish within %gs; the run is going on without it so the "
            "store and the runtime lock are still released",
            label,
            TEARDOWN_TIMEOUT.total_seconds(),
        )
    except Exception:
        logger.exception("closing %s failed", label)


async def _cancel_service(task: asyncio.Task[None]) -> None:
    """Take one attached service down with the run that hosts it.

    A service that already failed is re-raised here rather than dropped: its
    exception is otherwise only ever seen by the garbage collector, and an
    endpoint that never came up is indistinguishable from one nobody called.
    """

    if task.done():
        # `.exception()` on a cancelled task raises CancelledError, which is
        # not this run's failure to report.
        if not task.cancelled() and (error := task.exception()) is not None:
            raise error
        return
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task


def _remove_signal_handler(loop: asyncio.AbstractEventLoop, number: int) -> None:
    with suppress(NotImplementedError, RuntimeError, ValueError):
        loop.remove_signal_handler(number)


def _market_view(composition: LiveComposition, prices: MarkPriceCache | None = None) -> IExchange:
    """The venue a strategy sees, which never includes the order-writing half.

    On a read-only run the composed venue already is that view; on an authorized
    run it is not, so it is wrapped here. Why a strategy never gets the writing
    half is stated once, on :class:`~ohlryn.application.live.handler.LiveContext`.
    """

    from ohlryn.application.live.orders import ReadOnlyExchange

    # Rewrapped when a cache exists, so it reaches the view a strategy reads.
    # A read-only run is the case that would otherwise be silently left
    # fetching every price it was told it would not have to.
    venue = composition.venue
    if isinstance(venue, ReadOnlyExchange):
        return venue if prices is None else venue.with_prices(prices)
    return ReadOnlyExchange(venue, prices)


#: How far back the account's order history is searched to explain a
#: difference: the venue's own window for one order-history request, and the
#: slack before the account's last agreeing reading, which is sampled per audit.
_HISTORY_LOOKBACK = timedelta(days=7)


def _fills_unsettled(
    coordinator: LiveExecutionCoordinator, ledger: LivePositionLedger, symbol: str, now: datetime
) -> str | None:
    """Why the ledger may still be behind the account on ``symbol``, or None.

    Both ways a difference becomes the operator's -- registered by hand or
    found in the venue's history -- wait for this: booking a difference the
    ledger is about to absorb would hide a strategy's fill as theirs.
    """

    for order in coordinator.orders(symbol):
        if coordinator.has_pending_fill_projection(order.client_order_id) or (
            not order.status.is_terminal and order.order_type is OrderType.MARKET
        ):
            return "orders_in_flight"
    last_fill = ledger.last_fill_at(symbol)
    if last_fill is not None and now - last_fill <= RECENT_FILL_GRACE:
        return "fill_just_landed"
    return None


_HISTORY_MARGIN = timedelta(minutes=5)

#: Where the operator's watchlist is kept, in this bot's own ledger.
_WATCHLIST_KEY = "manual_watchlist"


def _venue_value(read: Callable[[str], Any] | None, symbol: str) -> Any:
    if read is None:
        return None
    try:
        return read(symbol)
    except Exception:
        return None


def _fixed_leverage(declarations: VenueDeclarations) -> int | None:
    """The one leverage every order trades at, where the account has none to set.

    An account with no margin has no leverage setting either -- `_bind_margin`
    finds nothing to bind there -- so its orders trade at its ceiling, and an
    operator's order on a share no strategy trades must not ask the venue to
    bind one.
    """

    if declarations.margin_supported:
        return None
    return int(declarations.max_account_leverage or 1)


#: What the operator may trade from a catalog, by the grammar the venue's ids
#: follow: a perpetual where ids name pairs, a share where they name tickers.
#: A futures catalog also lists dated contracts, and a share venue nothing else.
_MANUAL_CONTRACTS = {LINEAR_PERPETUAL_ID: "perpetual", STOCK_TICKER_ID: "spot"}


#: Store keys naming each instrument only the operator has traded, so its alias
#: is bound again before a restarted run reads the account or recovers orders.
_MANUAL_INSTRUMENT_PREFIX = "manual_instrument:"
_MANUAL_PROTECTION_ADMISSION_PREFIX = "manual_protection_admission:"


def _trace_order_admission(intent: OrderIntent, result: str) -> None:
    if trace_active():
        with trace_span(TraceStage.ORDER_ADMISSION) as trace:
            trace["ohlryn.order.key"] = trace_key("order", intent.client_order_id)
            trace["ohlryn.order.result"] = result


def _note_held(strategy: Any, command: OrderCommand, reason: str) -> None:
    """Tell the strategy's driver why one of its entries was not sent, for its signal state."""

    note = getattr(strategy, "note_held", None)
    if isinstance(command, SubmitOrder):
        _trace_order_admission(command.intent, reason)
        if callable(note):
            note(command.intent.client_order_id, reason)


def _signed_position(position: ExchangePosition | None) -> float:
    if position is None:
        return 0.0
    sign = 1.0 if position.direction is ExchangePositionDirection.LONG else -1.0
    return position.position_amount * sign


def _split_hint(held: float, reported: float, refusal: str | None = None) -> str:
    """A pointer to ``restate_split`` when the account holds a split of the ledger.

    Only a suggestion, named as the split it looks like -- ``1-for-2 reverse
    split with 0.5 share paid in cash`` rather than the ``23/47`` the command
    is given. ``refusal`` is why the run did not restate it itself.
    """

    from ohlryn.application.live.splits import describe_split, likely_split

    unrestated = "" if refusal is None else f" (not restated automatically: {refusal})"
    if held == 0 or reported == 0 or (held > 0) != (reported > 0):
        return unrestated
    guess = likely_split(abs(held), abs(reported))
    if guess is None:
        return unrestated
    ratio = Fraction(str(reported)) / Fraction(str(held))
    hint = (
        f". If it was a {describe_split(*guess)}, restate_split with ratio {ratio} and "
        f"expected_venue_amount {abs(reported):g} restates the holdings"
    )
    return hint + unrestated


def _account_taken(
    symbol: str,
    ratio: Fraction,
    taken: tuple[float, float],
    ledger: LivePositionLedger,
    at: datetime,
) -> tuple[dict[str, Any], Callable[[Trade], None]]:
    """The record of a holding restated to the account's count, and the mark on its cost."""

    from ohlryn.application.attention import COST_ESTIMATED_KEY, account_taken
    from ohlryn.application.live.splits import describe_split, likely_split, scaled

    held, account = taken
    owners = ledger.positions(symbol)
    average = scaled(owners[0].current_average_price, 1 / ratio) if len(owners) == 1 else None
    guess = likely_split(abs(held), abs(account))
    looks = None if guess is None else describe_split(*guess)
    record = account_taken(
        symbol=symbol, ledger=held, account=account, at=at, split=looks, average_price=average
    )
    record["message"] = (
        f"🔁 {symbol}: the ledger held {held:g} and the account {account:g}. This run's one "
        f"strategy now holds the account's {account:g} at the same total cost"
        + ("" if average is None else f", average {average:g}")
        + ", and trades on."
        + ("" if looks is None else f" It looks like a {looks}.")
        + " No order was sent"
    )
    marker = {"at": at.isoformat(), "ledger": held, "account": account}

    def mark(trade: Trade) -> None:
        trade.set_custom_data(COST_ESTIMATED_KEY, marker)

    return record, mark


#: How soon a lone strategy's holding is restated to the account again after
#: the restatement was refused -- an order resting, a fill on its way.
_ACCOUNT_RETRY = timedelta(minutes=5)


def _signed_amount(trade: Trade | None) -> float:
    return 0.0 if trade is None else trade.current_amount * trade.side.value


def _manual_row(trade: Trade) -> dict[str, Any]:
    return {
        "instrument_id": trade.pair,
        "side": trade.side.name.lower(),
        "amount": trade.current_amount if trade.is_open else 0.0,
        "average_price": trade.current_average_price,
        "is_open": trade.is_open,
    }


def _describe_external_order(order: ExchangeOrder) -> str:
    kind = "conditional" if order.type in CONDITIONAL_ORDER_TYPES else "plain"
    price = f" @ {order.price:g}" if order.price > 0 else ""
    return (
        f"{order.symbol} {order.type.value} ({kind}) {order.side.value} "
        f"{order.orig_qty:g}{price} (venue id {order.order_id})"
    )


@dataclass(frozen=True, slots=True)
class _CommandTarget:
    """The order a refused command was about, as an operator names it."""

    text: str
    symbol: str | None = None
    side: str | None = None
    tag: str | None = None


def _command_target(coordinator: LiveExecutionCoordinator, command: OrderCommand) -> _CommandTarget:
    """Name the order a command was for: instrument, direction, size and purpose.

    A submission names itself. A cancellation names only an id, so the order
    is looked up in the coordinator's book; one the book does not hold is
    named by its id alone.
    """

    if isinstance(command, SubmitOrder):
        order: OrderIntent | ExecutionOrderSnapshot | None = command.intent
        identity = command.intent.client_order_id
    elif isinstance(command, CancelOrder):
        identity = command.client_order_id
        order = coordinator.get_order(identity)
    else:
        return _CommandTarget(type(command).__name__)
    if order is None:
        return _CommandTarget(f"for {identity}")
    parts = [
        order.symbol,
        order.side.value,
        f"{order.amount:g}",
        order.order_type.value,
    ]
    if order.reduce_only:
        parts.append("reduce-only")
    if order.tag is not None:
        parts.append(f"tag={order.tag}")
    if order.logical_risk is not None:
        parts.append(f"risk={order.logical_risk.value}")
    parts.append(f"({identity})")
    return _CommandTarget(" ".join(parts), order.symbol, order.side.value, order.tag)


def _order_reference(symbol: str | None, client_order_id: str) -> str:
    key = trace_key("order", client_order_id)
    return " ".join(filter(None, (symbol, client_order_id, f"order_key={key}")))


def _order_subject(
    strategy_id: str, symbol: str | None, side: OrderSide | str | None, tag: str | None
) -> str:
    direction = side.value if isinstance(side, OrderSide) else side
    return " ".join(filter(None, (strategy_id, symbol, direction, tag)))


def _command_order_id(command: OrderCommand) -> str:
    return (
        command.intent.client_order_id
        if isinstance(command, SubmitOrder)
        else command.client_order_id
    )


def _command_subject(strategy_id: str, command: OrderCommand, target: _CommandTarget) -> str:
    if isinstance(command, CancelOrder):
        return f"{strategy_id} cancel {command.client_order_id}"
    return _order_subject(strategy_id, target.symbol, target.side, target.tag)


def _mark_work_failed(error: str) -> None:
    work = trace_current(TraceStage.SCHEDULED_WORK)
    if work is not None:
        work["error.type"] = error


def _refusal_code(exc: BaseException) -> str:
    """What makes two refusals the same refusal: the venue's code, else the kind."""

    code = getattr(exc, "code", None)
    return type(exc).__name__ if code is None else str(code)


def _refusal_reason(exc: BaseException) -> str:
    """The refusal as the venue gave it -- its code and its words -- or the error itself."""

    code = getattr(exc, "code", None)
    message = getattr(exc, "message", None)
    if code is not None and isinstance(message, str):
        venue = getattr(exc, "venue", None)
        source = f"{venue} " if isinstance(venue, str) else ""
        return f"{type(exc).__name__} ({source}code {code}): {message}"
    return f"{type(exc).__name__}: {exc}"


def _safety_document(status: Any) -> dict[str, Any]:
    return {
        "artifact_status": status.artifact_status.value,
        "revision": status.revision,
        "state": status.state.value,
        "incident_id": status.incident_id,
        "occurred_at": None if status.occurred_at is None else status.occurred_at.isoformat(),
        "trigger": status.trigger,
        "source": status.source,
        "reason": status.reason,
        "exposure_allowed": status.exposure_allowed,
    }


def _report_suppressed(intent: OrderIntent, now: datetime) -> None:
    logger.info(
        "orders are disabled: not sending %s %s %s %g @ %s (client id %s) at %s",
        intent.role.value,
        intent.side.value,
        intent.symbol,
        intent.amount,
        "market" if intent.price is None else f"{intent.price:g}",
        intent.client_order_id,
        now.isoformat(),
    )


__all__ = [
    "SWEEP_INTERVAL",
    "AccountObservation",
    "LiveApplication",
    "LiveRunSummary",
    "run_live_application",
]

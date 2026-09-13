"""The live process: what it opens, in what order, and how it puts it back.

One object owns the whole lifecycle, and it owns it as a stack. Every resource
is pushed onto an :class:`~contextlib.AsyncExitStack` *before* it is used, so a
failure halfway through startup unwinds exactly what was acquired, in reverse,
without a shutdown path that has to guess which attributes exist yet. The same
stack unwinds a normal stop and a signal, so there is one teardown rather than
three that drift apart.

What a tick is: the coordinator reconciles the orders it manages, then each
strategy is asked what it wants done, and what it answers is routed through the
coordinator. A strategy that raises loses its tick and nothing else -- one
strategy's bad afternoon is not a reason to stop managing another's orders.
"""

from __future__ import annotations

import asyncio
import logging
import signal
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

from ohlryn.application.live.composition import LiveComposition, compose_live_run
from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.cost_ledger import LiveCostLedger
from ohlryn.application.live.decrease_admission import StrategyDecreaseAdmission
from ohlryn.application.live.doctor import describe
from ohlryn.application.live.errors import (
    LiveApplicationError,
    LiveConfigError,
    LivePluginError,
    LiveVenueError,
    SafetyControlError,
)
from ohlryn.application.live.monitoring import MonitorStrategy, RuntimeMonitorRecorder
from ohlryn.application.live.notify import (
    EventNotifier,
    Notifier,
    SilentNotifier,
    announce,
    as_notifier,
    drain,
)
from ohlryn.application.live.observation import RunCounters, RuntimeObservationRecorder
from ohlryn.application.live.persistence import (
    FileExecutionRepository,
    JsonlEventSink,
    RuntimeDirectory,
)
from ohlryn.application.live.plugins import call_plugin, plugin_path
from ohlryn.application.live.position_ledger import LedgerFedSink, LivePositionLedger
from ohlryn.application.live.safety import FileSafetyRepository
from ohlryn.application.live.streams import (
    MarkPriceCache,
    StreamedFills,
    StreamedPrices,
    market_stream_binding,
    order_stream_binding,
)
from ohlryn.application.live.tick import (
    CancelOrder,
    LiveContext,
    LiveOrderBook,
    OrderCommand,
    SubmitOrder,
    TickHandler,
)
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.live import (
    Clock,
    EventSink,
    ExchangeOrder,
    ExchangePosition,
    ExecutionPolicy,
    ExecutionRepository,
    IExchange,
    InstrumentSymbols,
    InvalidClientOrderIdentity,
    LiveExecutionCoordinator,
    MarginMode,
    OrderIntent,
    PositionReconciliationKind,
    StrategyRisk,
    SystemClock,
)

logger = logging.getLogger("ohlryn.live")


@dataclass(frozen=True, slots=True)
class LiveRunSummary:
    """What one finished process did, for the line it prints on the way out."""

    ticks: int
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
    runtime_directory: Path | None = None,
    workspace: Path | None = None,
    max_ticks: int | None = None,
    clock: Clock | None = None,
) -> int:
    """Assemble, open, drive and close one live process.

    Returns ``0`` for a run that finished with nothing refused and ``1`` for one
    that had a command refused. Everything else either refuses before the run
    (a ``LiveApplicationError`` the command turns into an exit status) or is a
    strategy's own exception, left to surface with its own traceback.
    """

    config = load_live_run_config(
        config_path, runtime_directory=runtime_directory, workspace=workspace
    )
    composition = compose_live_run(config)
    for line in describe(composition):
        print(line)

    application = LiveApplication(composition, clock=clock or SystemClock())
    summary = await application.run(max_ticks=max_ticks)
    if summary.unmanaged_orders:
        print(f"unmanaged orders observed and left untouched: {summary.unmanaged_orders}")
    print(
        f"stopped after {summary.ticks} tick{'' if summary.ticks == 1 else 's'}: "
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


def _sizing_leverage(handler: TickHandler) -> float:
    """What one handler sizes at, or 1x where it does not say.

    Read the way :attr:`TickHandler.decision_retention` is read: the protocol
    declares it and a handler this package did not write may not have it.
    Unstated means unlevered, which is the conservative reading -- an account
    left at 1x posts more margin than one levered, never less.
    """

    stated = getattr(handler, "sizing_leverage", None)
    if type(stated) is bool or not isinstance(stated, (int, float)) or stated <= 0:
        return 1.0
    return float(stated)


class LiveApplication:
    """One assembled run, from the first resource it opens to the last it closes."""

    def __init__(
        self,
        composition: LiveComposition,
        *,
        clock: Clock,
    ) -> None:
        self._composition = composition
        self._clock = clock
        self._stopping = asyncio.Event()
        self._submitted = 0
        self._cancelled = 0
        self._suppressed = 0
        self._refused = 0
        self._breached = 0
        self._unmanaged_orders = 0
        self._passive_recovered_orders = 0
        self._account_observation_failure_streak = 0
        self._order_command_refusal_streak = 0
        self._external_order_ids: set[tuple[str, str, str]] = set()
        self._logged_position_evidence: dict[str, tuple[object, ...]] = {}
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
        """Ask the loop to finish the tick it is on and unwind."""

        self._stopping.set()

    async def run(self, *, max_ticks: int | None = None) -> LiveRunSummary:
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
                    instruments, self._composition.venue.clean_symbol
                )
            except ValueError as exc:
                raise LiveConfigError(str(exc)) from exc
            self._instrument_symbols = instrument_symbols

            async with AsyncExitStack() as stack:
                runtime = stack.enter_context(RuntimeDirectory(config.runtime.directory).acquired())
                recorder = RuntimeObservationRecorder(runtime.directory)
                await self._record(
                    lambda: recorder.started(
                        at=self._clock.now(),
                        orders_enabled=self._composition.gate.orders_enabled,
                        tick_interval_seconds=config.runtime.tick_interval_seconds,
                    )
                )
                # First, and before anything that can fail. A notifier opened after
                # them cannot report them failing: the messages go somewhere nothing
                # is draining, and the outage is silent until somebody notices by
                # other means.
                notifier = self._notifier(runtime)
                # This callback is registered before startup and outlives venue,
                # strategy and ledger teardown, keeping ERROR forwarding alive.
                if isinstance(notifier, EventNotifier):
                    stack.push_async_callback(notifier.close)
                await notifier.start()
                try:
                    summary = await self._opened(
                        stack,
                        runtime,
                        notifier,
                        recorder,
                        instruments=instruments,
                        instrument_symbols=instrument_symbols,
                        max_ticks=max_ticks,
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
        max_ticks: int | None,
    ) -> LiveRunSummary:
        """Everything a run acquires once there is somewhere to report it."""

        venue = self._composition.venue
        self._decrease_admission = None
        self._decrease_admission_ready = False
        # Bound before the body rather than inside it: a teardown callback that
        # swallowed an exception would otherwise turn a failed run into an
        # UnboundLocalError here, which reports nothing about what went wrong.
        ticks = 0
        if True:
            repository = self._repository(runtime)
            safety = FileSafetyRepository(runtime.directory)
            event_sink = self._event_sink(runtime)
            if isinstance(notifier, EventNotifier):
                event_sink = notifier.connect_events(repository, event_sink)
            # Opened after the directory is this process's own, so two runs
            # cannot both hold the ledger, and closed by the same stack that
            # releases the lock.
            store = SqliteTradeStore(runtime.directory / "trades.db")
            stack.callback(store.close)
            ledger = LivePositionLedger(store)
            await ledger.restore()

            # Pushed before use: a connector that fails partway through
            # ``initialize`` may already hold a session, and the only way to be
            # sure it is released is to have promised to release it first.
            stack.push_async_callback(_bounded, venue.close, "the venue session")
            async with _venue_phase("opening the venue session"):
                await venue.initialize()

            if any(not shared.instrument_ids for shared in self._composition.config.strategies):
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
                    instrument_symbols = InstrumentSymbols.bind(instruments, venue.clean_symbol)
                except ValueError as exc:
                    raise LiveConfigError(str(exc)) from exc
                self._instrument_symbols = instrument_symbols

            coordinator = LiveExecutionCoordinator(
                venue,
                repository,
                LedgerFedSink(ledger, event_sink, self._leverage_by_strategy()),
                policy=self._execution_policy(),
                instrument_symbols=instrument_symbols,
            )
            admission = StrategyDecreaseAdmission(
                coordinator,
                ledger,
                instrument_symbols,
                state_store=store,
            )
            await admission.restore()
            self._decrease_admission = admission
            # Opened before recovery reads the venue, so an order that fills
            # while the run is still starting is heard rather than waited for.
            # The teardown is promised before the socket exists, for the reason
            # the venue session's is.
            # Where a pushed price lands. Empty and harmless on a venue that
            # pushes none: every read finds nothing there and fetches, which is
            # what every read did before there was a cache.
            prices = MarkPriceCache()
            market = market_stream_binding(venue, instruments)
            if market is not None:
                quotes = StreamedPrices(market, prices)
                stack.push_async_callback(_bounded, quotes.close, "the venue price stream")
                try:
                    await quotes.open()
                except Exception:
                    # As with fills: an accelerator that would not start leaves
                    # the run correct and asking the venue for every price.
                    logger.exception("could not open this venue's price stream; prices are fetched")

            binding = order_stream_binding(venue)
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
                    after_projection=lambda symbol: self._resume_decreases(admission, symbol),
                )
                stack.push_async_callback(_bounded, fills.close, "the venue order stream")
                try:
                    await fills.open()
                except Exception:
                    # An accelerator that would not start. The run is correct
                    # without it and slower, and saying so is better than
                    # refusing to trade over a socket.
                    logger.exception(
                        "could not open this venue's order stream; fills are polled for"
                    )

            async with _venue_phase("setting the account's margin and leverage"):
                await self._bind_margin(venue)

            async with _venue_phase("reading the orders already resting"):
                await self._recover(coordinator, venue)
                if self._composition.gate.orders_enabled:
                    self._submitted += await admission.recover(venue)
                    self._decrease_admission_ready = True
                    for symbol in instruments:
                        await self._resume_decreases(admission, symbol)
            # Said before the first decision: the ledger has just been taken
            # back from disk and the venue has just been read, and this is the
            # one moment where the two can be compared before anything acts.
            async with _venue_phase("reading the positions already open"):
                observed = await venue.get_positions()
            await self._reconcile_positions(coordinator, ledger, observed)
            costs = LiveCostLedger(store, venue, symbols=instruments)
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
            for strategy in self._composition.strategies:
                stack.push_async_callback(
                    _bounded, strategy.stop, f"strategy {strategy.strategy_id}"
                )
                await strategy.start(context)

            self._install_signal_handlers(stack)
            await announce(
                notifier,
                "info",
                f"live run started on {venue.name} with orders "
                f"{'enabled' if self._composition.gate.orders_enabled else 'disabled'}",
            )
            stack.push_async_callback(_bounded, lambda: drain(notifier), "the notifier")
            await self._record(lambda: recorder.running(at=self._clock.now()))
            monitor = RuntimeMonitorRecorder(runtime.directory)
            ticks = await self._drive(
                coordinator,
                safety,
                context,
                recorder,
                monitor,
                venue=venue,
                costs=costs,
                max_ticks=max_ticks,
            )
            await self._record(lambda: recorder.stopping(at=self._clock.now()))

        return LiveRunSummary(
            ticks=ticks,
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
        # TickHandler protocol has no such member, and a plugin answering it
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

            return TelegramNotifier(runtime.directory, telegram)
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

    async def _recover(self, coordinator: LiveExecutionCoordinator, venue: IExchange) -> None:
        """Restore the last checkpoint and reconcile it against what the venue shows."""

        exchange_snapshot = list(await venue.get_open_orders())
        restored = await coordinator.recover(exchange_snapshot)
        pending = [order for order in restored if not order.status.is_terminal]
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
        self._remember_external_orders(coordinator, exchange_snapshot)

    def _remember_external_orders(
        self,
        coordinator: LiveExecutionCoordinator,
        observed: Sequence[ExchangeOrder],
    ) -> None:
        """Count venue orders this coordinator does not own, without acting on them."""

        managed = coordinator.orders()
        managed_client_ids = {order.client_order_id for order in managed}
        managed_order_ids = {order.order_id for order in managed if order.order_id is not None}
        external_ids = {
            (order.symbol, order.client_order_id, order.order_id)
            for order in observed
            if order.client_order_id not in managed_client_ids
            and order.order_id not in managed_order_ids
        }
        new_ids = external_ids - self._external_order_ids
        if new_ids:
            logger.warning(
                "the venue reports %d open order(s) this run does not own; "
                "they are observed and left untouched",
                len(new_ids),
            )
            self._unmanaged_orders += len(new_ids)
        self._external_order_ids = external_ids

    async def _reconcile_positions(
        self,
        coordinator: LiveExecutionCoordinator,
        ledger: LivePositionLedger,
        observed: Sequence[ExchangePosition],
    ) -> None:
        """Durably classify each changed gap between ledger and venue state."""

        canonical = (
            replace(position, symbol=self._instrument_symbols.canonical(position.symbol))
            for position in observed
        )
        by_symbol = {position.symbol: position for position in canonical}
        observed_at = self._clock.now()
        symbols = sorted(
            {
                *by_symbol,
                *(trade.pair for trade in ledger.positions()),
                *self._logged_position_evidence,
            }
        )
        for symbol in symbols:
            expected = ledger.expectation(symbol)
            venue_position = by_symbol.get(symbol)
            await ledger.record_residual_evidence(symbol, venue_position, at=observed_at)
            reconciliation = await coordinator.reconcile_position(
                expected,
                venue_position,
                now=observed_at,
            )
            if reconciliation.kind is PositionReconciliationKind.MATCHED:
                self._logged_position_evidence.pop(symbol, None)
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
            ledger.report_disagreement(symbol, venue_position, now=observed_at)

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

    async def _observe_account(
        self,
        coordinator: LiveExecutionCoordinator,
        ledger: LivePositionLedger,
    ) -> None:
        """Refresh advisory account evidence once per strategy tick."""

        observed_positions = await self._composition.venue.get_positions()
        await self._reconcile_positions(coordinator, ledger, observed_positions)
        observed_orders = list(await self._composition.venue.get_open_orders())
        self._remember_external_orders(coordinator, observed_orders)

    # ---- the loop --------------------------------------------------------

    async def _drive(
        self,
        coordinator: LiveExecutionCoordinator,
        safety: FileSafetyRepository,
        context: LiveContext,
        recorder: RuntimeObservationRecorder,
        monitor: RuntimeMonitorRecorder,
        *,
        venue: IExchange,
        costs: LiveCostLedger,
        max_ticks: int | None,
    ) -> int:
        interval = self._composition.config.runtime.tick_interval_seconds
        loop = asyncio.get_running_loop()
        ticks = 0
        overran = False
        while not self._stopping.is_set() and (max_ticks is None or ticks < max_ticks):
            started = loop.time()
            await self._record(lambda: recorder.tick_started(at=self._clock.now()))
            await self._refresh_dynamic_universes(venue, costs, context, self._clock.now())
            await self._tick(coordinator, safety, context, self._clock.now())
            await self._record(
                lambda: monitor.capture(
                    at=self._clock.now(),
                    market=context.market,
                    strategies=cast(Sequence[MonitorStrategy], self._composition.strategies),
                )
            )
            ticks += 1
            await self._record(
                lambda: recorder.tick_completed(
                    at=self._clock.now(),
                    counters=self._counters(),
                )
            )
            if max_ticks is not None and ticks >= max_ticks:
                # Breaking rather than looping: the guard above would stop just
                # as well, but only after sleeping out an interval nothing is
                # waiting for, which a bounded smoke run would pay for in full.
                break
            # The interval is a period, not a gap: sleeping the whole of it
            # after the work would make one slow tick push every later one
            # later still. A tick that overran its period has already missed a
            # slot, so the next one waits for the following boundary rather
            # than firing immediately -- firing immediately would turn a slow
            # venue into a poll loop running as fast as it will answer, which
            # is how an account earns a rate-limit ban.
            elapsed = loop.time() - started
            if elapsed > interval and not overran:
                overran = True
                logger.warning(
                    "a tick took %.1fs, longer than the %gs interval; ticks are being "
                    "skipped to stay on the period",
                    elapsed,
                    interval,
                )
            elif elapsed <= interval:
                overran = False
            with suppress(TimeoutError):
                await asyncio.wait_for(
                    self._stopping.wait(), timeout=interval - (elapsed % interval)
                )
        return ticks

    async def _refresh_dynamic_universes(
        self,
        venue: IExchange,
        costs: LiveCostLedger,
        context: LiveContext,
        now: datetime,
    ) -> None:
        due: list[Any] = []
        for handler in self._composition.strategies:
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
            async with _venue_phase("setting newly selected instruments' margin and leverage"):
                await self._bind_margin(venue)

    async def _tick(
        self,
        coordinator: LiveExecutionCoordinator,
        safety: FileSafetyRepository,
        context: LiveContext,
        now: datetime,
    ) -> None:
        try:
            await self._observe_account(coordinator, context.ledger)
        except Exception:
            self._account_observation_failure_streak += 1
            logger.exception("live account observation failed for this tick")
            threshold = self._composition.config.runtime.account_observation_failure_threshold
            if threshold == self._account_observation_failure_streak:
                await self._trip_safety(
                    safety,
                    trigger="account-observation-failures",
                    reason=(
                        f"account observation failed {threshold} consecutive "
                        f"time{'s' if threshold != 1 else ''}"
                    ),
                )
        else:
            self._account_observation_failure_streak = 0

        try:
            if self._composition.gate.orders_enabled:
                changed = await coordinator.tick(now)
                admission = self._decrease_admission
                if admission is not None:
                    for symbol in {order.symbol for order in changed}:
                        await self._resume_decreases(admission, symbol)
            else:
                # ``tick`` ends by asking the venue to cancel a due order, which
                # a read-only run has no capability to do. Skipping it entirely
                # would also stop *observing*, though -- a recovered order that
                # fills would never be applied and never reach the event log --
                # so the reading half is driven here instead.
                await self._observe(coordinator)
        except Exception:
            logger.exception("live order reconciliation failed for this tick")

        await self._converge_safety(coordinator, safety)

        tick_context = LiveContext(
            now=now,
            market=context.market,
            order_book=context.order_book,
            orders_enabled=context.orders_enabled,
            store=context.store,
            ledger=context.ledger,
        )
        for strategy in self._composition.strategies:
            try:
                commands = await strategy.on_tick(tick_context)
            except Exception:
                # One strategy's failure is not a reason to stop managing
                # another's orders, or to drop the tick that reconciles them.
                logger.exception("strategy %s failed this tick", strategy.strategy_id)
                continue
            await self._apply(coordinator, safety, strategy, commands, now, tick_context)

    async def _resume_decreases(
        self,
        admission: StrategyDecreaseAdmission,
        symbol: str,
    ) -> None:
        if not self._decrease_admission_ready:
            return
        self._submitted += await admission.on_projection(symbol)

    async def _converge_safety(
        self,
        coordinator: LiveExecutionCoordinator,
        safety: FileSafetyRepository,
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
        safety: FileSafetyRepository,
        strategy: TickHandler,
        commands: Sequence[OrderCommand],
        now: datetime,
        context: LiveContext,
    ) -> None:
        for command in commands:
            breach = await self._breaches_limits(strategy, command, context)
            if breach is not None:
                self._breached += 1
                logger.warning(
                    "strategy %s: not sending this order because %s",
                    strategy.strategy_id,
                    breach,
                )
                continue
            try:
                routed = await self._route(coordinator, safety, command, now)
            except Exception:
                # Counted as well as logged: otherwise a run whose commands are
                # all being refused reads exactly like a quiet one, and
                # "nothing was submitted" looks like "nothing was wanted".
                self._refused += 1
                self._order_command_refusal_streak += 1
                logger.exception(
                    "strategy %s: %s was refused", strategy.strategy_id, type(command).__name__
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
            else:
                if routed:
                    self._order_command_refusal_streak = 0

    async def _trip_safety(
        self,
        safety: FileSafetyRepository,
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
        logger.error(
            "safety-control entry halt latched: incident %s (%s)",
            status.incident_id,
            reason,
        )

    async def _bind_margin(self, venue: IExchange) -> None:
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
        ordered_bindings = sorted(bindings.values())
        await venue.ensure_margin_mode(tuple(symbol for symbol, _, _ in ordered_bindings), mode)
        for symbol, leverage, strategy_ids in ordered_bindings:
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
        strategy: TickHandler,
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
            opening = all(trade.pair != intent.symbol for trade in held)
            if opening and len(held) >= cap:
                return (
                    f"it would open position {len(held) + 1} and this config states "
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
        safety: FileSafetyRepository,
        command: OrderCommand,
        now: datetime,
    ) -> bool:
        enabled = self._composition.gate.orders_enabled
        if isinstance(command, SubmitOrder):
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
                    await coordinator.submit(command.intent)
            else:
                admission = self._decrease_admission
                if admission is not None and command.intent.logical_risk is StrategyRisk.DECREASE:
                    if not await admission.submit(command.intent):
                        return False
                else:
                    await coordinator.submit(command.intent)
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


def _remove_signal_handler(loop: asyncio.AbstractEventLoop, number: int) -> None:
    with suppress(NotImplementedError, RuntimeError, ValueError):
        loop.remove_signal_handler(number)


def _market_view(composition: LiveComposition, prices: MarkPriceCache | None = None) -> IExchange:
    """The venue a strategy sees, which never includes the order-writing half.

    On a read-only run the composed venue already is that view; on an authorized
    run it is not, so it is wrapped here. Why a strategy never gets the writing
    half is stated once, on :class:`~ohlryn.application.live.tick.LiveContext`.
    """

    from ohlryn.application.live.orders import ReadOnlyExchange

    # Rewrapped when a cache exists, so it reaches the view a strategy reads.
    # A read-only run is the case that would otherwise be silently left
    # fetching every price it was told it would not have to.
    venue = composition.venue
    if isinstance(venue, ReadOnlyExchange):
        return venue if prices is None else venue.with_prices(prices)
    return ReadOnlyExchange(venue, prices)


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


__all__ = ["LiveApplication", "LiveRunSummary", "run_live_application"]

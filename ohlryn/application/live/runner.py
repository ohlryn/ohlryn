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
from collections.abc import Callable, Sequence
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ohlryn.application.live.composition import LiveComposition, compose_live_run
from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.doctor import describe
from ohlryn.application.live.errors import LivePluginError
from ohlryn.application.live.persistence import (
    FileExecutionRepository,
    JsonlEventSink,
    RuntimeDirectory,
)
from ohlryn.application.live.plugins import call_plugin, plugin_path
from ohlryn.application.live.strategy import (
    CancelOrder,
    LiveContext,
    LiveOrderBook,
    LiveStrategy,
    OrderCommand,
    SubmitOrder,
)
from ohlryn.live import (
    Clock,
    EventSink,
    ExecutionRepository,
    IExchange,
    LiveExecutionCoordinator,
    OrderIntent,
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
    unmanaged_orders: int


async def run_live_application(
    config_path: Path,
    *,
    runtime_directory: Path | None = None,
    workspace: Path | None = None,
    command_requested_orders: bool = False,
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
    composition = compose_live_run(config, command_requested_orders=command_requested_orders)
    for line in describe(composition):
        print(line)

    application = LiveApplication(composition, clock=clock or SystemClock())
    summary = await application.run(max_ticks=max_ticks)
    if summary.unmanaged_orders:
        print(f"unmanaged orders left in the runtime directory: {summary.unmanaged_orders}")
    print(
        f"stopped after {summary.ticks} tick{'' if summary.ticks == 1 else 's'}: "
        f"{summary.submitted} submitted, {summary.cancelled} cancelled, "
        f"{summary.suppressed} suppressed, {summary.refused} refused"
    )
    # A run whose commands were all refused -- an expired key, an IP ban, too
    # little margin -- ends looking exactly like a quiet one to whatever started
    # it. Ohlryn does not decide how many refusals are too many, because that
    # threshold is an operator's policy; it does decline to call such a run a
    # success.
    return 1 if summary.refused else 0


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

    def stop(self) -> None:
        """Ask the loop to finish the tick it is on and unwind."""

        self._stopping.set()

    async def run(self, *, max_ticks: int | None = None) -> LiveRunSummary:
        config = self._composition.config
        venue = self._composition.venue
        # Bound before the stack rather than inside it: a teardown callback that
        # swallowed an exception would otherwise turn a failed run into an
        # UnboundLocalError here, which reports nothing about what went wrong.
        ticks = 0
        unmanaged = 0

        async with AsyncExitStack() as stack:
            runtime = stack.enter_context(RuntimeDirectory(config.runtime.directory).acquired())
            repository = self._repository(runtime)
            event_sink = self._event_sink(runtime)

            # Pushed before use: a connector that fails partway through
            # ``initialize`` may already hold a session, and the only way to be
            # sure it is released is to have promised to release it first.
            stack.push_async_callback(venue.close)
            await venue.initialize()

            coordinator = LiveExecutionCoordinator(venue, repository, event_sink)
            unmanaged = await self._recover(coordinator, venue)

            context = LiveContext(
                now=self._clock.now(),
                market=_market_view(self._composition),
                order_book=LiveOrderBook(coordinator),
                orders_enabled=self._composition.gate.orders_enabled,
            )
            for strategy in self._composition.strategies:
                stack.push_async_callback(strategy.stop)
                await strategy.start(context)

            self._install_signal_handlers(stack)
            ticks = await self._drive(coordinator, context, max_ticks=max_ticks)

        return LiveRunSummary(
            ticks=ticks,
            submitted=self._submitted,
            cancelled=self._cancelled,
            suppressed=self._suppressed,
            refused=self._refused,
            unmanaged_orders=unmanaged,
        )

    # ---- resources -------------------------------------------------------

    def _repository(self, runtime: RuntimeDirectory) -> ExecutionRepository:
        return self._adapter(
            self._composition.config.repository,
            runtime,
            label="live repository",
            contract="ExecutionRepository",
            required=("load_checkpoint", "save_checkpoint"),
            default=lambda: FileExecutionRepository(runtime.checkpoint_path),
        )

    def _event_sink(self, runtime: RuntimeDirectory) -> EventSink:
        return self._adapter(
            self._composition.config.event_sink,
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

    async def _recover(self, coordinator: LiveExecutionCoordinator, venue) -> int:
        """Restore the last checkpoint and reconcile it against what the venue shows."""

        restored = await coordinator.recover(list(await venue.get_open_orders()))
        pending = [order for order in restored if not order.status.is_terminal]
        if pending and not self._composition.gate.orders_enabled:
            logger.warning(
                "this runtime directory has %d order(s) a read-only run cannot manage; "
                "their fills are still observed and checkpointed, but no timeout expires "
                "and no cancellation is requested until a run with orders enabled takes "
                "the directory over",
                len(pending),
            )
        return len(pending)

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
            observation = await self._composition.venue.get_order(
                symbol=snapshot.symbol,
                order_id=snapshot.order_id,
                client_order_id=snapshot.client_order_id,
            )
            if observation is not None:
                await coordinator.on_exchange_update(observation)

    # ---- the loop --------------------------------------------------------

    async def _drive(
        self,
        coordinator: LiveExecutionCoordinator,
        context: LiveContext,
        *,
        max_ticks: int | None,
    ) -> int:
        interval = self._composition.config.runtime.tick_interval_seconds
        loop = asyncio.get_running_loop()
        ticks = 0
        overran = False
        while not self._stopping.is_set() and (max_ticks is None or ticks < max_ticks):
            started = loop.time()
            await self._tick(coordinator, context, self._clock.now())
            ticks += 1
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

    async def _tick(
        self,
        coordinator: LiveExecutionCoordinator,
        context: LiveContext,
        now: datetime,
    ) -> None:
        try:
            if self._composition.gate.orders_enabled:
                await coordinator.tick(now)
            else:
                # ``tick`` ends by asking the venue to cancel a due order, which
                # a read-only run has no capability to do. Skipping it entirely
                # would also stop *observing*, though -- a recovered order that
                # fills would never be applied and never reach the event log --
                # so the reading half is driven here instead.
                await self._observe(coordinator)
        except Exception:
            logger.exception("live order reconciliation failed for this tick")

        tick_context = LiveContext(
            now=now,
            market=context.market,
            order_book=context.order_book,
            orders_enabled=context.orders_enabled,
        )
        for strategy in self._composition.strategies:
            try:
                commands = await strategy.on_tick(tick_context)
            except Exception:
                # One strategy's failure is not a reason to stop managing
                # another's orders, or to drop the tick that reconciles them.
                logger.exception("strategy %s failed this tick", strategy.strategy_id)
                continue
            await self._apply(coordinator, strategy, commands, now)

    async def _apply(
        self,
        coordinator: LiveExecutionCoordinator,
        strategy: LiveStrategy,
        commands: Sequence[OrderCommand],
        now: datetime,
    ) -> None:
        for command in commands:
            try:
                await self._route(coordinator, command, now)
            except Exception:
                # Counted as well as logged: otherwise a run whose commands are
                # all being refused reads exactly like a quiet one, and
                # "nothing was submitted" looks like "nothing was wanted".
                self._refused += 1
                logger.exception(
                    "strategy %s: %s was refused", strategy.strategy_id, type(command).__name__
                )

    async def _route(
        self,
        coordinator: LiveExecutionCoordinator,
        command: OrderCommand,
        now: datetime,
    ) -> None:
        enabled = self._composition.gate.orders_enabled
        if isinstance(command, SubmitOrder):
            if not enabled:
                self._suppressed += 1
                _report_suppressed(command.intent, now)
                return
            await coordinator.submit(command.intent)
            self._submitted += 1
            return
        if isinstance(command, CancelOrder):
            if not enabled:
                self._suppressed += 1
                logger.info("orders are disabled: not cancelling %s", command.client_order_id)
                return
            await coordinator.cancel(command.client_order_id)
            self._cancelled += 1
            return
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


def _remove_signal_handler(loop: asyncio.AbstractEventLoop, number: int) -> None:
    with suppress(NotImplementedError, RuntimeError, ValueError):
        loop.remove_signal_handler(number)


def _market_view(composition: LiveComposition) -> IExchange:
    """The venue a strategy sees, which never includes the order-writing half.

    On a read-only run the composed venue already is that view; on an authorized
    run it is not, so it is wrapped here. Why a strategy never gets the writing
    half is stated once, on :class:`~ohlryn.application.live.strategy.LiveContext`.
    """

    from ohlryn.application.live.orders import ReadOnlyExchange

    venue = composition.venue
    return venue if isinstance(venue, ReadOnlyExchange) else ReadOnlyExchange(venue)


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

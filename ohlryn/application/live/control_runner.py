"""Translate operator intent into runner-admitted, strategy-owned commands."""

from __future__ import annotations

import asyncio
import logging
import math
import numbers
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Protocol

from ohlryn.application.live.config import MANUAL_OWNER
from ohlryn.application.live.control import ControlStore
from ohlryn.application.live.decrease_admission import StrategyDecreaseAdmission
from ohlryn.application.live.handler import (
    CancelOrder,
    LiveContext,
    LiveHandler,
    OrderCommand,
    SubmitOrder,
)
from ohlryn.application.live.manual_exits import AttachedExit, ExitRejection, validate_new
from ohlryn.application.live.safety import LedgerSafetyRepository
from ohlryn.live import (
    DefinitiveOrderRejection,
    ExecutionOrderRole,
    InvalidClientOrderIdentity,
    LiveExecutionCoordinator,
    OrderIntent,
    OrderNotSent,
    OrderSide,
    ShortSellingUnsupported,
    StrategyRisk,
    UnsupportedOperation,
)
from ohlryn.live._order_identity import compact_client_order_id, is_compact_grid_order_id
from ohlryn.models.trade import OrderType, PositionSide

logger = logging.getLogger("ohlryn.live")
Route = Callable[
    [LiveExecutionCoordinator, LedgerSafetyRepository, OrderCommand, datetime], Awaitable[bool]
]
CommandHandler = Callable[[dict[str, Any], LiveContext], Awaitable[tuple[str, dict[str, Any]]]]

#: Commands that only take risk off. These are the only ones that may name a
#: strategy this config no longer declares.
_CLEANUP_ACTIONS = frozenset({"close_position", "manual_reduce"})

#: Commands that add exposure, or settle one that did. Refused while the run is
#: paused or has not reconciled its account; everything else is carried out.
INCREASE_ACTIONS = frozenset({"manual_entry", "manual_add", "resolve_leverage", "resume_portfolio"})


class CommandOwner(Protocol):
    """Whose name an operator command is placed and recorded under."""

    @property
    def strategy_id(self) -> str: ...


@dataclass(frozen=True, slots=True)
class UndeclaredOwner:
    """A strategy ID that still owns orders or positions this config no longer declares.

    Renaming a strategy leaves what the old ID placed behind: the ledger and
    the coordinator still attribute it to that ID, and no declared strategy may
    touch it. This owner exists only so an operator can take that risk off in
    the owner's own name -- a cancel, or a decrease the ledger books against
    the owner's trade. It is never asked to decide and never sizes an increase.
    """

    strategy_id: str


@dataclass(frozen=True, slots=True)
class ManualInstruments:
    """What the running bot knows about the instruments an operator's own order may trade.

    ``refusal`` names why an instrument may not be traded (``None`` when it
    may); ``prepare`` binds an instrument no strategy trades before its first
    order; ``leverage`` is the leverage the order trades at, or raises the
    refusal -- leverage is fixed by whoever already depends on the symbol.
    """

    refusal: Callable[[str], str | None]
    prepare: Callable[[str], Awaitable[None]]
    leverage: Callable[[str, int | None, LiveContext], int]
    #: Keeps closing levels an entry carries until it fills.
    attach: Callable[[str, str, list[AttachedExit]], Awaitable[None]] | None = None


def _attached_exits(request: dict[str, Any], direction: str, entry: float) -> list[AttachedExit]:
    """The closing levels an operator's entry carries, checked against where it enters."""

    side = PositionSide.LONG if direction == "long" else PositionSide.SHORT
    levels = []
    for item in request.get("exits") or ():
        try:
            validate_new(side, entry, None, item["role"], item["kind"], item["price"])
        except ExitRejection as exc:
            raise ControlRejection(exc.code) from None
        levels.append(AttachedExit(item["role"], item["kind"], item["price"], item.get("size")))
    for role in ("tp", "sl"):
        sized = [level.fraction for level in levels if level.role == role]
        if (
            sum(1 for fraction in sized if fraction is None) > 1
            or sum(fraction for fraction in sized if fraction is not None) > 1 + 1e-9
        ):
            raise ControlRejection("exits_exceed_holding")
    return levels


class ManualOwner:
    """The operator, as the owner of what they hold on this account outside every strategy.

    Orders placed in this name are booked to the manual holding and to no
    strategy, so no strategy's signal ever closes them. It decides nothing. It
    trades only instruments this run's strategies trade -- the venue, symbol
    mapping and margin binding exist for those -- at the leverage bound there:
    leverage is one setting per symbol on the account, not a thing an operator's
    order may choose apart from the strategies sharing it.
    """

    strategy_id = MANUAL_OWNER

    def __init__(self, strategies: Sequence[LiveHandler]) -> None:
        self._strategies = tuple(strategies)

    @property
    def instrument_ids(self) -> tuple[str, ...]:
        # Read each time: a dynamic universe moves under a running process.
        return tuple(
            dict.fromkeys(
                instrument
                for strategy in self._strategies
                for instrument in getattr(strategy, "instrument_ids", ())
            )
        )

    def sizing_leverage_for(self, instrument: str) -> float:
        for strategy in self._strategies:
            if instrument in getattr(strategy, "instrument_ids", ()):
                per_instrument = getattr(strategy, "sizing_leverage_for", None)
                if callable(per_instrument):
                    return float(per_instrument(instrument))
                return float(getattr(strategy, "sizing_leverage", 1.0))
        return 1.0


Limits = Callable[[CommandOwner, OrderCommand, LiveContext], Awaitable[str | None]]


class ControlRejection(ValueError):
    """A safe, public rejection code, never an exchange response body."""


class OperatorControl:
    def __init__(
        self,
        store: ControlStore,
        strategies: Sequence[LiveHandler],
        coordinator: LiveExecutionCoordinator,
        route: Route,
        limits: Limits,
        safety: LedgerSafetyRepository,
        admission: StrategyDecreaseAdmission | None = None,
        handlers: Mapping[str, CommandHandler] | None = None,
        increase_admission: asyncio.Lock | None = None,
        refuse_increase: Callable[[], str | None] | None = None,
        manual_instruments: ManualInstruments | None = None,
        entry_block: Callable[[str, str], str | None] | None = None,
    ) -> None:
        self.handlers = dict(handlers or {})
        # Held from the limit check through the submission of an increase, and
        # shared with the strategies' own: two increases checked side by side
        # could both pass a limit only one of them fits under.
        self.increase_admission = increase_admission
        # Why an increase may not go out right now -- paused, account not
        # reconciled -- or ``None``. Asked when a command arrives, and again
        # where an increase is admitted: a pause can land in between.
        self.refuse_increase = refuse_increase or (lambda: None)
        self.store = store
        self.strategies = tuple(strategies)
        self.manual = ManualOwner(self.strategies)
        self.manual_instruments = manual_instruments
        # Why an operator's increase by this owner on this instrument is held
        # back by an entry block, or ``None``.
        self.entry_block = entry_block or (lambda _owner, _instrument: None)
        self.coordinator = coordinator
        self.route = route
        self.limits = limits
        self.safety = safety
        self.admission = admission
        self._waiting: dict[
            str, tuple[list[tuple[CommandOwner, OrderCommand]], list[dict[str, Any]], set[str]]
        ] = {}
        # Waiting commands being carried on right now, so an update arriving
        # mid-way does not start the same one twice.
        self._resuming: set[str] = set()
        # What each command still taking risk off is closing, as (strategy,
        # instrument). Marked under the increase admission, so a strategy entry
        # admitted after it is held back -- see `blocks_increase`.
        self._closing: dict[str, set[tuple[str, str]]] = {}

    async def execute(self, request_id: str, context: LiveContext) -> None:
        """Carry out one accepted command now, or refuse it now.

        Called by the request that accepted it, in this process, rather than
        left in the inbox for a later moment: the inbox records the command and
        its receipt; it is not a queue. A command that cannot be carried out
        now is refused with the reason, never kept to run later.
        """

        request = self.store.claim(request_id=request_id)
        if request is None:
            # Already carried out, refused or executing: a repeat of a request.
            return
        try:
            action = request["action"]
            if action in INCREASE_ACTIONS and (refusal := self.refuse_increase()) is not None:
                raise ControlRejection(refusal)
            handler = self.handlers.get(action)
            if handler is not None:
                status, result = await handler(request, context)
                self.store.finish(request_id, status, result={"outcomes": [], **result})
                return
            if not context.orders_enabled:
                raise ControlRejection("orders_disabled")
            plan = await self._plan(request, context)
        except ControlRejection as error:
            self.store.finish(
                request_id,
                "rejected",
                error={
                    "code": str(error),
                    "message": "Command refused before order submission.",
                },
            )
            return
        except Exception:
            logger.exception("operator command planning failed")
            self.store.finish(
                request_id,
                "rejected",
                error={
                    "code": "planning_failed",
                    "message": "Could not safely resolve command targets or sizing.",
                },
            )
            return
        await self._start(request_id, plan, context)

    async def resume(self, context: LiveContext, symbol: str | None = None) -> None:
        """Carry on the commands waiting for an increase's cancellation to settle.

        Called when an order changes -- a pushed update, a poll's answer -- on
        ``symbol``, or on any instrument when it is ``None``. A command that is
        still waiting stays waiting; one whose cancellations have settled sends
        what it was waiting to send.
        """

        for request_id, (plan, outcomes, blockers) in tuple(self._waiting.items()):
            if request_id in self._resuming:
                continue
            if symbol is not None and not any(
                isinstance(command, SubmitOrder) and command.intent.symbol == symbol
                for _strategy, command in plan
            ):
                continue
            self._resuming.add(request_id)
            try:
                await self._execute(request_id, plan, outcomes, blockers, context)
            finally:
                self._resuming.discard(request_id)
                self._settle_closing(request_id)

    async def _start(
        self,
        request_id: str,
        plan: list[tuple[CommandOwner, OrderCommand]],
        context: LiveContext,
    ) -> None:
        try:
            blockers = set()
            cancellations: dict[str, tuple[CommandOwner, OrderCommand]] = {}
            # Under the increase admission: a strategy entry already admitted has
            # been sent and is in the pending list below, to be cancelled; one not
            # admitted yet finds this close marked and is held back.
            async with self._section():
                for strategy, command in plan:
                    if (
                        isinstance(command, SubmitOrder)
                        and command.intent.logical_risk is StrategyRisk.DECREASE
                    ):
                        self._closing.setdefault(request_id, set()).add(
                            (strategy.strategy_id, command.intent.symbol)
                        )
                        for pending in self.coordinator.pending_orders(
                            command.intent.symbol, strategy_id=strategy.strategy_id
                        ):
                            if pending.logical_risk is StrategyRisk.INCREASE:
                                blockers.add(pending.client_order_id)
                                cancellations[pending.client_order_id] = (
                                    strategy,
                                    CancelOrder(pending.client_order_id),
                                )
            plan = [*cancellations.values(), *plan]
            outcomes = [self._outcome(strategy, command, "planned") for strategy, command in plan]
            # Freeze every batch target before the first venue operation.
            self.store.finish(request_id, "executing", result={"outcomes": outcomes})
            await self._execute(request_id, plan, outcomes, blockers, context)
        finally:
            self._settle_closing(request_id)

    def _settle_closing(self, request_id: str) -> None:
        """Drop a command's close-in-progress mark unless it is still waiting to close.

        However the command ended -- carried out, refused, or by an error part
        way -- a mark left behind would hold that strategy's entries back until
        the process restarts, with nothing to say why.
        """

        if request_id not in self._waiting:
            self._closing.pop(request_id, None)

    def blocks_increase(self, strategy_id: str, symbol: str) -> bool:
        if self.admission is not None and self.admission.deferred_request_id(symbol, strategy_id):
            return True
        if any((strategy_id, symbol) in closing for closing in self._closing.values()):
            return True
        if any(
            order.logical_risk is StrategyRisk.DECREASE
            and order.role is ExecutionOrderRole.PRIMARY
            and (order.tag or "").startswith("operator_")
            for order in self.coordinator.pending_orders(symbol, strategy_id=strategy_id)
        ):
            return True
        return any(
            isinstance(command, SubmitOrder)
            and command.intent.logical_risk is StrategyRisk.DECREASE
            and command.intent.symbol == symbol
            and strategy.strategy_id == strategy_id
            for plan, _outcomes, _blockers in self._waiting.values()
            for strategy, command in plan
        )

    async def _execute(
        self,
        request_id: str,
        plan: list[tuple[CommandOwner, OrderCommand]],
        outcomes: list[dict[str, Any]],
        blockers: set[str],
        context: LiveContext,
    ) -> None:
        waiting = False
        for index, (strategy, command) in enumerate(plan):
            if outcomes[index]["status"] not in {"planned", "waiting_for_cancellation"}:
                continue
            try:
                if isinstance(command, SubmitOrder) and blockers:
                    if any(
                        outcome["status"] in {"rejected", "uncertain"}
                        for outcome in outcomes
                        if outcome["client_order_id"] in blockers
                    ):
                        raise ControlRejection("increase_cancellation_failed")
                    if any(
                        (known := self.coordinator.get_order(client_id)) is None
                        or not known.status.is_terminal
                        or self.coordinator.has_pending_fill_projection(client_id)
                        for client_id in blockers
                    ):
                        outcomes[index]["status"] = "waiting_for_cancellation"
                        waiting = True
                        continue
                    # A cancelled increase can still fill before its terminal
                    # projection. Full closes use the resulting owned quantity.
                    if command.intent.tag == "operator_close_position":
                        held = context.ledger.position(command.intent.symbol, strategy.strategy_id)
                        if held is None:
                            raise ControlRejection("position_already_flat")
                        command = SubmitOrder(replace(command.intent, amount=held.current_amount))
                async with self._admission(command):
                    if (
                        isinstance(command, SubmitOrder)
                        and command.intent.logical_risk is StrategyRisk.INCREASE
                        and (
                            (refusal := self.refuse_increase()) is not None
                            or (
                                refusal := self.entry_block(
                                    strategy.strategy_id, command.intent.symbol
                                )
                            )
                            is not None
                        )
                    ):
                        raise ControlRejection(refusal)
                    if await self.limits(strategy, command, context) is not None:
                        raise ControlRejection("safety_limit")
                    routed = await self.route(self.coordinator, self.safety, command, context.now)
                if routed:
                    status = "submitted" if isinstance(command, SubmitOrder) else "cancel_requested"
                elif (
                    isinstance(command, SubmitOrder)
                    and self.admission is not None
                    and self.admission.deferred_request_id(
                        command.intent.symbol, strategy.strategy_id
                    )
                    == command.intent.client_order_id
                ):
                    status = "deferred"
                elif (
                    isinstance(command, SubmitOrder)
                    and self.admission is not None
                    and self.admission.shortfall(command.intent.client_order_id) is not None
                ):
                    raise ControlRejection("below_venue_minimum")
                else:
                    raise ControlRejection("admission_refused")
                outcomes[index]["status"] = status
            except (DefinitiveOrderRejection, InvalidClientOrderIdentity):
                outcomes[index].update(
                    status="rejected",
                    error={
                        "code": "venue_rejected",
                        "message": "Venue definitively rejected this order.",
                    },
                )
            except ShortSellingUnsupported:
                # Definitive, and definitively *ours*: the raise happens before
                # the order is registered and before the venue is called, so
                # nothing was sent and nothing exists. The blanket arm below
                # would call that `uncertain`, which is sticky here -- the
                # resolution flow and the re-submission guard both key on it --
                # and would tell an operator to inspect canonical state for an
                # order that was never created.
                #
                # Not folded into `DefinitiveOrderRejection`: that one says *the
                # venue* refused, and the venue never saw this.
                outcomes[index].update(
                    status="rejected",
                    error={
                        "code": "short_selling_unsupported",
                        "message": "This venue holds no short position.",
                    },
                )
            except (OrderNotSent, UnsupportedOperation):
                # The same reasoning one step later: the order was registered,
                # and the connector refused it before any request went out -- or
                # could not make it at all, a market order on a venue that takes
                # only limits. The coordinator has already closed it as
                # rejected, so `uncertain` here would disagree with the order it
                # describes.
                outcomes[index].update(
                    status="rejected",
                    error={
                        "code": "order_not_sent",
                        "message": "The connector refused this order before sending it.",
                    },
                )
            except ControlRejection as error:
                outcomes[index].update(
                    status="rejected",
                    error={
                        "code": str(error),
                        "message": "Runner admission refused this operation.",
                    },
                )
            except Exception:
                logger.exception("operator order attempt could not be confirmed")
                outcomes[index].update(
                    status="uncertain",
                    error={
                        "code": "order_attempt_uncertain",
                        "message": "Inspect canonical order state; do not resubmit automatically.",
                    },
                )
            self.store.finish(request_id, "executing", result={"outcomes": outcomes})
        if waiting:
            self._waiting[request_id] = (plan, outcomes, blockers)
            self.store.finish(request_id, "executing", result={"outcomes": outcomes})
            return
        self._waiting.pop(request_id, None)
        statuses = {outcome["status"] for outcome in outcomes}
        status = (
            "uncertain"
            if "uncertain" in statuses
            else "rejected"
            if statuses == {"rejected"}
            else "completed"
        )
        self.store.finish(request_id, status, result={"outcomes": outcomes})

    def _admission(self, command: OrderCommand) -> AbstractAsyncContextManager[object]:
        if (
            isinstance(command, SubmitOrder)
            and command.intent.logical_risk is StrategyRisk.INCREASE
        ):
            return self._section()
        return nullcontext()

    def _section(self) -> AbstractAsyncContextManager[object]:
        return self.increase_admission if self.increase_admission is not None else nullcontext()

    @staticmethod
    def _outcome(strategy: CommandOwner, command: OrderCommand, status: str) -> dict[str, Any]:
        return {
            "client_order_id": command.intent.client_order_id
            if isinstance(command, SubmitOrder)
            else command.client_order_id,
            "strategy_id": strategy.strategy_id,
            "instrument_id": command.intent.symbol if isinstance(command, SubmitOrder) else None,
            "status": status,
            "error": None,
        }

    def _strategy(
        self,
        request: dict[str, Any],
        instrument: str | None = None,
        *,
        cleanup: LiveContext | None = None,
    ) -> CommandOwner:
        """The declared strategy a command names, or with ``cleanup`` an undeclared owner.

        An undeclared ID is accepted only while it still owns a position or an
        open order. One that owns nothing is refused exactly as before, so a
        mistyped ID is still a rejection rather than a command that completes
        having done nothing.
        """

        strategy_id = request.get("strategy_id")
        if strategy_id == MANUAL_OWNER:
            if (
                instrument is None
                or instrument in self.manual.instrument_ids
                or (
                    cleanup is not None
                    and cleanup.ledger.position(instrument, MANUAL_OWNER) is not None
                )
            ):
                return self.manual
            if self.manual_instruments is None:
                raise ControlRejection("instrument_not_traded_by_this_run")
            refusal = self.manual_instruments.refusal(instrument)
            if refusal is not None:
                raise ControlRejection(refusal)
            return self.manual
        matches = [
            strategy
            for strategy in self.strategies
            if (strategy_id is None or strategy.strategy_id == strategy_id)
            and (instrument is None or instrument in strategy.instrument_ids)
        ]
        if len(matches) == 1:
            return matches[0]
        if (
            cleanup is not None
            and isinstance(strategy_id, str)
            and not any(strategy.strategy_id == strategy_id for strategy in self.strategies)
            and (
                cleanup.ledger.positions_of(strategy_id)
                or self.coordinator.pending_orders(strategy_id=strategy_id, include_protective=True)
            )
        ):
            return UndeclaredOwner(strategy_id)
        raise ControlRejection("strategy_missing_or_ambiguous")

    async def _plan(
        self, request: dict[str, Any], context: LiveContext
    ) -> list[tuple[CommandOwner, OrderCommand]]:
        action, instrument = request["action"], request.get("instrument_id")
        if action.startswith("cancel_"):
            return self._cancellations(request, context)
        if action == "close_all_positions":
            if request.get("strategy_id") is not None:
                self._strategy(request, cleanup=context)
            # "Everything" is every strategy's. The operator's own holdings are
            # closed only by a command that names them.
            targets = [
                position
                for position in context.ledger.positions(instrument)
                if (
                    position.strategy_id != MANUAL_OWNER
                    if request.get("strategy_id") is None
                    else position.strategy_id == request["strategy_id"]
                )
            ]
            plan = []
            for target in targets:
                child = dict(
                    request,
                    action="close_position",
                    strategy_id=target.strategy_id,
                    instrument_id=target.pair,
                )
                plan.extend(await self._plan(child, context))
            return plan
        if not isinstance(instrument, str):
            raise ControlRejection("instrument_required")
        strategy = self._strategy(
            request, instrument, cleanup=context if action in _CLEANUP_ACTIONS else None
        )
        position = context.ledger.position(instrument, strategy.strategy_id)
        manual = strategy.strategy_id == MANUAL_OWNER
        if not manual and action in {"manual_entry", "manual_add"}:
            # A strategy's manual order is sized and placed the way the
            # strategy's own are: by stake, at market.
            if "amount" in request:
                raise ControlRejection("amount_requires_manual_owner")
            if request.get("order_type", "market") != "market":
                raise ControlRejection("limit_requires_manual_owner")
        if manual and action == "manual_entry" and position is not None:
            # The operator's own holding grows from either button; it is never
            # turned to the other side by an entry.
            if (position.side is PositionSide.LONG) != (request["side"] == "long"):
                raise ControlRejection("opposite_to_manual_holding")
            action = "manual_add"
        leverage = await self._leverage(strategy, request, instrument, position, context)
        if action == "manual_entry" and position is not None:
            raise ControlRejection("position_already_owned")
        if action != "manual_entry" and position is None:
            raise ControlRejection("position_not_owned")
        decreases = action in {"manual_reduce", "close_position"}
        if self.blocks_increase(strategy.strategy_id, instrument):
            raise ControlRejection("close_waiting_for_cancellation")
        if (
            self.admission is not None
            and self.admission.deferred_request_id(instrument, strategy.strategy_id) is not None
        ):
            raise ControlRejection("decrease_already_deferred")
        limit = request.get("order_type") == "limit"
        price: float | None = None
        if decreases:
            assert position is not None
            amount = request.get("amount", position.current_amount)
            # A reduce that leaves less than the venue will trade is a close --
            # decided by decrease admission against the venue's minimums when
            # it is sized, not by a ratio here: 0.1% of a large holding is a
            # position, half a lot is not.
            if amount >= position.current_amount:
                amount = position.current_amount
                action = "close_position"
            side = OrderSide.SELL if position.side is PositionSide.LONG else OrderSide.BUY
        else:
            if (
                not manual
                and action == "manual_entry"
                and context.order_book.pending(instrument, strategy_id=strategy.strategy_id)
            ):
                raise ControlRejection("strategy_orders_pending")
            assert action == "manual_entry" or position is not None
            direction = (
                request["side"]
                if action == "manual_entry"
                else "long"
                if position is not None and position.side is PositionSide.LONG
                else "short"
            )
            side = OrderSide.BUY if direction == "long" else OrderSide.SELL
            if limit:
                price = request["price"]
                sizing_price = float(request["price"])
            else:
                sizing_price = float(await context.market.get_current_price(instrument))
                if not math.isfinite(sizing_price) or sizing_price <= 0:
                    raise ControlRejection("market_price_unavailable")
            stake = request.get("stake_amount")
            if "amount" in request:
                # The operator's own order, stated as the quantity to trade.
                stake = None
            elif stake is None:
                sizing = getattr(strategy, "manual_entry_stake", None)
                if callable(sizing):
                    stake = await sizing(
                        context,
                        instrument,
                        PositionSide.LONG if direction == "long" else PositionSide.SHORT,
                        sizing_price,
                    )
                # A strategy that sizes nothing declines this entry as it
                # declines its own; the operator states the stake instead.
                if stake is None:
                    raise ControlRejection(
                        "amount_required" if manual else "strategy_default_stake_unavailable"
                    )
            if stake is not None:
                # ``numbers.Real`` rather than ``(int, float)``: a default
                # stake computed off a frame column is a numpy scalar, which
                # the strategy's own entries take (see ``_entry_amount``).
                if (
                    type(stake) is bool
                    or not isinstance(stake, numbers.Real)
                    or not math.isfinite(stake)
                    or stake <= 0
                ):
                    raise ControlRejection("invalid_stake")
                stake = float(stake)
            amount = request["amount"] if stake is None else stake * leverage / sizing_price
            attached = _attached_exits(request, direction, sizing_price) if manual else []
            if request.get("exits") and not manual:
                raise ControlRejection("exits_require_manual_owner")
            if manual and self.manual_instruments is not None:
                await self.manual_instruments.prepare(instrument)
        client_id = compact_client_order_id(
            "operator",
            self.store.runtime_identity,
            request["request_id"],
            strategy.strategy_id,
            instrument,
        )
        intent = OrderIntent(
            client_id,
            instrument,
            side,
            OrderType.LIMIT if limit else OrderType.MARKET,
            amount,
            price=price,
            # A resting operator limit waits until it fills or is cancelled.
            rests=limit,
            strategy_id=strategy.strategy_id,
            logical_risk=StrategyRisk.DECREASE if decreases else StrategyRisk.INCREASE,
            tag="operator_" + action,
            sizing_leverage=leverage,
        )
        if not decreases and attached and self.manual_instruments is not None:
            attach = self.manual_instruments.attach
            if attach is None:
                raise ControlRejection("exits_unavailable")
            await attach(client_id, instrument, attached)
        return [(strategy, SubmitOrder(intent))]

    async def _leverage(
        self,
        owner: CommandOwner,
        request: dict[str, Any],
        instrument: str,
        position: Any,
        context: LiveContext,
    ) -> int:
        """The leverage this command's order is sized at, or a refusal."""

        requested = request.get("leverage")
        if owner.strategy_id == MANUAL_OWNER and self.manual_instruments is not None:
            return self.manual_instruments.leverage(
                instrument, None if requested is None else int(requested), context
            )
        leverage_for = getattr(owner, "sizing_leverage_for", None)
        leverage = (
            leverage_for(instrument)
            if callable(leverage_for)
            else getattr(owner, "sizing_leverage", 1.0)
        )
        if not math.isfinite(leverage) or leverage <= 0:
            raise ControlRejection("invalid_configured_leverage")
        if requested is not None:
            # Leverage is the symbol's, bound by the strategies declaring it --
            # an operator's order for a strategy states it only to confirm it.
            bound = (
                self.manual_instruments.leverage(instrument, None, context)
                if self.manual_instruments is not None
                else leverage
            )
            if requested != bound:
                raise ControlRejection("leverage_fixed_by_strategy")
        if position is not None:
            leverage = position.leverage
        if (
            type(leverage) not in (int, float)
            or not math.isfinite(leverage)
            or leverage < 1
            or int(leverage) != leverage
        ):
            raise ControlRejection("invalid_leverage")
        return int(leverage)

    def _cancellations(
        self, request: dict[str, Any], context: LiveContext
    ) -> list[tuple[CommandOwner, OrderCommand]]:
        action = request["action"]
        # Every order a strategy placed, declared or not: an order whose owner
        # was renamed away is still this coordinator's, and nothing else will
        # ever cancel it. Orders that name no strategy stay out.
        orders = [
            order
            for order in self.coordinator.orders(request.get("instrument_id"))
            if order.strategy_id is not None and not order.status.is_terminal
        ]
        if request.get("strategy_id") is not None:
            owner = self._strategy(request, cleanup=context).strategy_id
            orders = [order for order in orders if order.strategy_id == owner]
        elif action != "cancel_order":
            # As with closing everything: "all" is every strategy's. The
            # operator's own orders go only by naming them or their identity.
            orders = [order for order in orders if order.strategy_id != MANUAL_OWNER]
        if action == "cancel_order":
            orders = [
                order
                for order in orders
                if (
                    not request.get("client_order_id")
                    or order.client_order_id == request["client_order_id"]
                )
                and (
                    not request.get("venue_order_id") or order.order_id == request["venue_order_id"]
                )
            ]
            if len(orders) != 1:
                raise ControlRejection("managed_order_not_found_or_ids_disagree")
        if action == "cancel_grid_orders":
            orders = [
                order
                for order in orders
                if order.rests
                and order.role is ExecutionOrderRole.PRIMARY
                and order.order_type is OrderType.LIMIT
                and order.logical_risk is StrategyRisk.INCREASE
                and (
                    is_compact_grid_order_id(order.client_order_id)
                    or order.client_order_id.startswith(
                        f"{order.strategy_id}:{order.symbol.replace('/', '_').replace(':', '_')}:g:"
                    )
                )
            ]
        return [
            (
                self._strategy({"strategy_id": order.strategy_id}, cleanup=context),
                CancelOrder(order.client_order_id),
            )
            for order in orders
        ]

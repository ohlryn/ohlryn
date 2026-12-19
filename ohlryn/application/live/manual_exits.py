"""The orders that close the operator's own holding: take profits and stop losses.

One list per instrument, each entry a level: a take profit (a resting limit, or
a market order the venue fires at a trigger) or a stop loss (a stop market),
for the whole holding (``Full``) or a fixed coin quantity. Whether a level is a
take profit or a stop loss is fixed when it is made: a stop moved past the
entry stays a stop, and then locks a profit rather than risking a loss.

The venue holds each level as a conditional or resting order in the manual
owner's name, so a fill reduces the operator's holding and nobody else's, and
the order works while the bot is down. What the venue receives follows the
holding:

- A ``Full`` level always covers what the holding has left after the fixed
  levels on its side.
- Fixed levels keep their quantity when the holding grows. When it shrinks
  below what they cover, the ones furthest from the entry shrink first.
- Reduce-only is account-net wire semantics. Where a strategy's position
  leans the other way on the same one-way symbol, a reduce-only close would
  be refused or trimmed by the venue, so the level is sent as a plain order
  for exactly the manual quantity -- and withdrawn the moment that quantity
  changes, since a plain order left behind would open a position. The take
  profit and the stop both rest that way: when one fills, the next pass takes
  the other down. Only the bot can do that; a fill while it is away leaves
  the other order to open a position of its own.
- A fixed level is spent as its orders fill: it covers only what it has not
  closed yet and goes once it has closed it all. Sent again, a spent level
  would close what the operator meant to keep. A ``Full`` level has nothing to
  spend and stays while anything is held.

Every trigger is the venue's last price: the connectors send conditional
orders on it and on nothing else.
"""

from __future__ import annotations

import logging
import math
import uuid
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Literal, Protocol

from ohlryn.application.live.config import MANUAL_OWNER
from ohlryn.application.live.position_ledger import NET_TOLERANCE, LivePositionLedger
from ohlryn.backtest.execution import resolve_take_profit_order
from ohlryn.live import (
    ExchangeOrder,
    ExchangePositionSide,
    ExecutionOrderRole,
    ExecutionOrderSnapshot,
    ExecutionStatus,
    OrderIntent,
    OrderSide,
    OrderStatus,
    StrategyRisk,
)
from ohlryn.live._order_identity import new_position_order_id
from ohlryn.live._quantity import quantity_difference, quantity_total
from ohlryn.models.trade import OrderType, PositionSide, Trade

logger = logging.getLogger("ohlryn.live")

Role = Literal["tp", "sl"]
Kind = Literal["limit", "market"]

#: Store keys: the levels of one instrument, and the levels an entry order
#: carries until it fills.
_LEVELS_KEY = "manual_exits:"
_ATTACHED_KEY = "manual_exits_attached:"
#: The tag every level's venue order carries, so a resting one is recognised.
EXIT_TAG = "manual_exit"


class ExitRejection(ValueError):
    """A level that may not be placed, with the public reason."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class ManualExit:
    """One closing level of the operator's holding."""

    exit_id: str
    role: Role
    kind: Kind
    price: float
    #: Coin quantity, or ``None`` for the whole holding.
    quantity: float | None
    #: The venue order that currently carries it, if one was sent.
    client_order_id: str | None = None
    #: How much of that order's fill is already taken off ``quantity``.
    counted: float = 0.0
    #: Orders it replaced whose cancel is still in flight, each with how much
    #: of its fill is already taken off: they can still fill until they end.
    retiring: tuple[tuple[str, float], ...] = ()
    #: Why the venue or the run would not carry it, until the level changes.
    refused: str | None = None
    created_at: str | None = None
    updated_at: str | None = None

    @property
    def full(self) -> bool:
        return self.quantity is None

    def to_dict(self) -> dict[str, Any]:
        return {
            "exit_id": self.exit_id,
            "role": self.role,
            "kind": self.kind,
            "price": self.price,
            "quantity": self.quantity,
            "client_order_id": self.client_order_id,
            "counted": self.counted,
            "retiring": [list(item) for item in self.retiring],
            "refused": self.refused,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> ManualExit:
        return cls(
            exit_id=str(value["exit_id"]),
            role=value["role"],
            kind=value["kind"],
            price=float(value["price"]),
            quantity=None if value.get("quantity") is None else float(value["quantity"]),
            client_order_id=value.get("client_order_id"),
            counted=float(value.get("counted") or 0.0),
            retiring=tuple(
                (str(cid), float(counted)) for cid, counted in value.get("retiring") or ()
            ),
            refused=value.get("refused"),
            created_at=value.get("created_at"),
            updated_at=value.get("updated_at"),
        )


@dataclass(frozen=True, slots=True)
class AttachedExit:
    """A level an entry order carries, sized by a fraction of what that entry fills."""

    role: Role
    kind: Kind
    price: float
    #: Share of the entry's fill, or ``None`` for the whole holding.
    fraction: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "kind": self.kind,
            "price": self.price,
            "fraction": self.fraction,
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> AttachedExit:
        return cls(
            role=value["role"],
            kind=value["kind"],
            price=float(value["price"]),
            fraction=None if value.get("fraction") is None else float(value["fraction"]),
        )


def validate_new(
    side: PositionSide, entry: float, mark: float | None, role: Role, kind: Kind, price: float
) -> None:
    """A new level must sit on its own side of the entry, and not fire at once."""

    if not math.isfinite(price) or price <= 0:
        raise ExitRejection("invalid_price", "a level needs a positive price")
    if role == "sl" and kind != "market":
        raise ExitRejection(
            "stop_loss_is_stop_market",
            "a limit on the losing side fills at once; use a stop market",
        )
    above = price > entry
    if (role == "tp") != (above if side is PositionSide.LONG else not above):
        raise ExitRejection(
            "exit_on_the_wrong_side",
            "a take profit sits beyond the entry in the holding's favour, a stop loss against it",
        )
    validate_trigger(side, mark, role, price)


def validate_trigger(side: PositionSide, mark: float | None, role: Role, price: float) -> None:
    """A level, new or moved, must not be one the venue would fire right away."""

    if not math.isfinite(price) or price <= 0:
        raise ExitRejection("invalid_price", "a level needs a positive price")
    if mark is None or not math.isfinite(mark) or mark <= 0:
        return
    favourable = price > mark if side is PositionSide.LONG else price < mark
    if (role == "tp") != favourable:
        raise ExitRejection(
            "exit_would_fire_now",
            f"a {'take profit' if role == 'tp' else 'stop loss'} at {price:g} would fire "
            f"at once against the mark {mark:g}",
        )


@dataclass(frozen=True, slots=True)
class PlannedExit:
    """A level, and the coin quantity the venue should hold for it now."""

    level: ManualExit
    quantity: float


def plan(
    holding: Trade | None, levels: Sequence[ManualExit]
) -> tuple[list[PlannedExit], list[ManualExit]]:
    """What each level should cover of ``holding``, and the levels as they are kept.

    Per role, fixed levels keep their quantity while it fits; when the holding
    is smaller, the ones furthest from the entry shrink first. The ``Full``
    level covers what is left; with nothing left it is not sent.
    """

    if holding is None or holding.current_amount <= NET_TOLERANCE:
        return [], list(levels)
    held = holding.current_amount
    entry = holding.current_average_price
    planned: list[PlannedExit] = []
    kept: dict[str, ManualExit] = {level.exit_id: level for level in levels}
    for role in ("tp", "sl"):
        fixed = sorted(
            (level for level in levels if level.role == role and not level.full),
            key=lambda level: abs(level.price - entry),
        )
        room = held
        for level in fixed:
            quantity = min(level.quantity or 0.0, room)
            if quantity + NET_TOLERANCE < (level.quantity or 0.0):
                kept[level.exit_id] = replace(level, quantity=quantity)
            room = quantity_difference(room, quantity)
            if quantity > NET_TOLERANCE:
                planned.append(PlannedExit(kept[level.exit_id], quantity))
        for level in levels:
            if level.role == role and level.full and room > NET_TOLERANCE:
                planned.append(PlannedExit(level, room))
    return planned, [
        kept[level.exit_id]
        for level in levels
        if (kept[level.exit_id].quantity or 1) > NET_TOLERANCE
    ]


class _Store(Protocol):
    async def get_kv(self, key: str) -> Any | None: ...

    async def set_kv(self, key: str, value: Any) -> None: ...

    async def delete_kv(self, key: str) -> None: ...

    async def get_kv_by_prefix(self, prefix: str) -> dict[str, Any]: ...


class _Coordinator(Protocol):
    def orders(self, symbol: str | None = None) -> tuple[ExecutionOrderSnapshot, ...]: ...

    def get_order(self, client_order_id: str) -> ExecutionOrderSnapshot | None: ...

    def has_pending_fill_projection(self, client_order_id: str) -> bool: ...


#: Sends one order command the way every other order goes; True when routed.
Route = Callable[[OrderIntent | str], Awaitable[bool]]


@dataclass(slots=True)
class ManualExits:
    """The operator's closing levels: kept durably, and kept true on the venue."""

    store: _Store
    ledger: LivePositionLedger
    coordinator: _Coordinator
    #: Submits an intent, or cancels a client order id.
    route: Route
    #: Coin quantity as the venue would accept it, floored to its step.
    round_quantity: Callable[[str, float], float]
    #: The venue's smallest order quantity for a symbol, if it states one.
    minimum_quantity: Callable[[str], float | None]
    now: Callable[[], datetime]
    #: Sends a state alert: a stop loss the venue will not hold leaves that
    #: share of the holding unprotected, which nobody should learn from a log.
    alert: Callable[[str], Awaitable[None]] | None = None
    #: The levels this run would not send, reported once per level as it is.
    _reported: dict[str, str] = field(default_factory=dict)
    #: Every instrument's levels as last stored, read once at start: the
    #: operator document is built without awaiting.
    _cache: dict[str, list[ManualExit]] = field(default_factory=dict)
    #: The levels each waiting entry carries, by its client order id.
    _attached: dict[str, dict[str, Any]] = field(default_factory=dict)

    _venue_orders: tuple[ExchangeOrder, ...] = ()

    def observe_venue_orders(self, orders: Iterable[ExchangeOrder]) -> None:
        """Replace read-only account observations; never adopt their identities."""
        self._venue_orders = tuple(orders)

    def working(self, instrument: str) -> list[ManualExit]:
        """Only proven resting managed quantity counts toward manual SL risk."""
        levels = []
        for level in self.cached(instrument):
            order = (
                None
                if level.client_order_id is None
                else self.coordinator.get_order(level.client_order_id)
            )
            if (
                order is None
                or order.conditional_triggered
                or order.status
                not in (
                    ExecutionStatus.PENDING,
                    ExecutionStatus.PARTIALLY_FILLED,
                    ExecutionStatus.CANCEL_PENDING,
                )
            ):
                continue
            remaining = quantity_difference(order.amount, order.cumulative_filled_quantity)
            if remaining > NET_TOLERANCE:
                levels.append(replace(level, price=order.price or level.price, quantity=remaining))
        return levels

    def _venue_observation(self, instrument: str, holding: Trade | None) -> list[dict[str, Any]]:
        from ohlryn.application.live.external_manual_orders import account_order_fingerprint

        if holding is None:
            return []
        rows = []
        for order in self._venue_orders:
            level = venue_exit_level(holding, order)
            if level is None:
                continue
            rows.append(
                {
                    **level.to_dict(),
                    "venue_order_id": order.order_id,
                    "source": "venue",
                    "covers": 0.0,
                    "not_sent": None,
                    "order_status": order.status.value.lower(),
                    "reduce_only": order.reduce_only,
                    "position_side": order.position_side.value,
                    "close_position": order.close_position if order.close_position_known else None,
                    "cancel_fingerprint": account_order_fingerprint(order),
                    "order_family": order.order_family,
                    "locks_profit": False,
                }
            )
        return rows

    async def load(self) -> None:
        self._attached = {
            key.removeprefix(_ATTACHED_KEY): document
            for key, document in (await self.store.get_kv_by_prefix(_ATTACHED_KEY)).items()
            if isinstance(document, dict)
        }
        saved = await self.store.get_kv_by_prefix(_LEVELS_KEY)
        self._cache = {
            key.removeprefix(_LEVELS_KEY): [
                ManualExit.from_dict(item) for item in document.get("levels", [])
            ]
            for key, document in saved.items()
            if isinstance(document, dict)
        }

    async def levels(self, instrument: str) -> list[ManualExit]:
        return list(self._cache.get(instrument, ()))

    def cached(self, instrument: str) -> list[ManualExit]:
        return list(self._cache.get(instrument, ()))

    async def _save(self, instrument: str, levels: Iterable[ManualExit]) -> None:
        levels = list(levels)
        if levels:
            await self.store.set_kv(
                _LEVELS_KEY + instrument, {"levels": [level.to_dict() for level in levels]}
            )
            self._cache[instrument] = levels
        else:
            await self.store.delete_kv(_LEVELS_KEY + instrument)
            self._cache.pop(instrument, None)

    def instruments(self) -> list[str]:
        return sorted(self._cache)

    async def set(
        self,
        instrument: str,
        *,
        exit_id: str | None,
        role: Role,
        kind: Kind,
        price: float,
        fraction: float | None,
        mark: float | None,
    ) -> ManualExit:
        """Add a level, or change one in place; a level keeps the role it was made with."""

        holding = self.ledger.position(instrument, MANUAL_OWNER)
        if holding is None:
            raise ExitRejection("manual_not_held", "there is no manual holding to close")
        if fraction is not None and not (0 < fraction <= 1):
            raise ExitRejection("invalid_size", "a level covers a share in (0, 1] or the whole")
        levels = await self.levels(instrument)
        current = next((level for level in levels if level.exit_id == exit_id), None)
        if exit_id is not None and current is None:
            raise ExitRejection("exit_not_found", "no such level on this holding")
        if current is not None:
            role = current.role
            if role == "sl" and kind != "market":
                raise ExitRejection(
                    "stop_loss_is_stop_market",
                    "a limit on the losing side fills at once; use a stop market",
                )
            validate_trigger(holding.side, mark, role, price)
        else:
            validate_new(holding.side, holding.current_average_price, mark, role, kind, price)
        quantity = None if fraction is None or fraction >= 1 else holding.current_amount * fraction
        others = [level for level in levels if level.exit_id != exit_id]
        if quantity is None and any(level.role == role and level.full for level in others):
            raise ExitRejection(
                "full_level_exists", "this side already has a level for the whole holding"
            )
        committed = quantity_total(
            level.quantity or 0.0 for level in others if level.role == role and not level.full
        )
        if quantity is not None and committed + quantity > holding.current_amount + NET_TOLERANCE:
            raise ExitRejection(
                "exits_exceed_holding",
                "the levels on this side would close more than is held",
            )
        if quantity is not None:
            minimum = self.minimum_quantity(instrument)
            rounded = self.round_quantity(instrument, quantity)
            if rounded <= NET_TOLERANCE or (
                minimum is not None and rounded + NET_TOLERANCE < minimum
            ):
                raise ExitRejection(
                    "below_venue_minimum", "this share is smaller than the venue will trade"
                )
        at = self.now().isoformat()
        level = ManualExit(
            exit_id=current.exit_id if current else uuid.uuid4().hex[:12],
            role=role,
            kind=kind,
            price=price,
            quantity=quantity,
            client_order_id=current.client_order_id if current else None,
            counted=current.counted if current else 0.0,
            retiring=current.retiring if current else (),
            created_at=current.created_at if current else at,
            updated_at=at,
        )
        await self._save(
            instrument,
            [*others, level]
            if current is None
            else [level if item.exit_id == exit_id else item for item in levels],
        )
        self._reported.pop(level.exit_id, None)
        return level

    async def forget(self, instrument: str) -> None:
        """Drop every level of a holding that has closed; the next holding starts bare.

        Its venue orders are withdrawn by the next ``converge``, which finds no
        holding to close.
        """

        if instrument in self._cache:
            await self._save(instrument, [])

    async def remove(self, instrument: str, exit_id: str) -> ManualExit:
        levels = await self.levels(instrument)
        removed = next((level for level in levels if level.exit_id == exit_id), None)
        if removed is None:
            raise ExitRejection("exit_not_found", "no such level on this holding")
        await self._save(instrument, [level for level in levels if level.exit_id != exit_id])
        return removed

    async def attach(
        self, entry_client_order_id: str, instrument: str, exits: Sequence[AttachedExit]
    ) -> None:
        """Levels an entry order carries, placed once it fills, sized by what it filled."""

        if exits:
            document = {"instrument": instrument, "exits": [item.to_dict() for item in exits]}
            await self.store.set_kv(_ATTACHED_KEY + entry_client_order_id, document)
            self._attached[entry_client_order_id] = document

    def attached(self, entry_client_order_id: str) -> list[dict[str, Any]]:
        """The levels a waiting entry carries, as the operator screen shows them."""

        document = self._attached.get(entry_client_order_id)
        return [] if document is None else list(document.get("exits", []))

    async def _materialize(self, instrument: str) -> None:
        """Turn the levels an entry carried into the holding's, as far as the entry filled."""

        attached = await self.store.get_kv_by_prefix(_ATTACHED_KEY)
        for key, document in attached.items():
            if not isinstance(document, dict) or document.get("instrument") != instrument:
                continue
            entry_id = key.removeprefix(_ATTACHED_KEY)
            order = self.coordinator.get_order(entry_id)
            filled = 0.0 if order is None else order.cumulative_filled_quantity
            carried = float(document.get("carried") or 0.0)
            terminal = order is None or order.status.is_terminal
            if (
                quantity_difference(filled, carried) > NET_TOLERANCE
                and self.ledger.position(instrument, MANUAL_OWNER) is not None
            ):
                await self._carry(
                    instrument,
                    entry_id,
                    carried,
                    filled,
                    [AttachedExit.from_dict(item) for item in document.get("exits", [])],
                )
                document = {**document, "carried": filled}
                await self.store.set_kv(key, document)
                self._attached[entry_id] = document
            if terminal and not (
                order is not None and self.coordinator.has_pending_fill_projection(entry_id)
            ):
                await self.store.delete_kv(key)
                self._attached.pop(entry_id, None)

    async def _carry(
        self,
        instrument: str,
        entry_id: str,
        carried: float,
        filled: float,
        exits: Sequence[AttachedExit],
    ) -> None:
        """Grow the entry's levels by what it filled since ``carried``.

        Only the growth is added, so what a level has already closed stays
        closed, and a level that is gone -- spent, or removed by the operator --
        comes back only for the newly filled share.
        """

        levels = await self.levels(instrument)
        prefix = f"{entry_id[-8:]}-"
        grown = quantity_difference(filled, carried)
        for index, item in enumerate(exits):
            exit_id = f"{prefix}{index}"
            whole = item.fraction is None or item.fraction >= 1
            quantity = None if whole else grown * (item.fraction or 0.0)
            existing = next((level for level in levels if level.exit_id == exit_id), None)
            if existing is not None:
                if quantity is not None and existing.quantity is not None:
                    levels = [
                        replace(level, quantity=quantity_total((level.quantity or 0.0, quantity)))
                        if level.exit_id == exit_id
                        else level
                        for level in levels
                    ]
                continue
            if quantity is None and carried > NET_TOLERANCE:
                # Placed with the first fill, and spent or removed since.
                continue
            if quantity is None:
                # The entry's whole-holding level replaces the one already on that side.
                levels = [level for level in levels if not (level.role == item.role and level.full)]
            at = self.now().isoformat()
            levels.append(
                ManualExit(
                    exit_id,
                    item.role,
                    item.kind,
                    item.price,
                    quantity,
                    created_at=at,
                    updated_at=at,
                )
            )
        await self._save(instrument, levels)

    async def converge(self, instrument: str) -> None:
        """Make what the venue holds for ``instrument`` match the levels and the holding."""

        await self._materialize(instrument)
        holding = self.ledger.position(instrument, MANUAL_OWNER)
        levels = await self.levels(instrument)
        resting = [
            order
            for order in self.coordinator.orders(instrument)
            if order.strategy_id == MANUAL_OWNER
            and order.role is ExecutionOrderRole.PROTECTIVE
            and (order.tag or "").startswith(EXIT_TAG)
            and not order.status.is_terminal
        ]
        if any(
            self.coordinator.has_pending_fill_projection(order.client_order_id) for order in resting
        ) or any(
            self.coordinator.has_pending_fill_projection(client_order_id)
            for level in levels
            for client_order_id in (
                level.client_order_id,
                *(client_order_id for client_order_id, _ in level.retiring),
            )
            if client_order_id is not None
        ):
            return
        # A venue cancellation is an operator/venue decision, not a request
        # to recreate the old desired level. Our own replacement cancels carry
        # cancel_requested_at and must keep the replacement plan instead.
        active = [level for level in levels if not self._withdrawn_at_venue(level)]
        spent = self._spend(active)
        if spent != levels:
            await self._save(instrument, spent)
            levels = spent
        if holding is None:
            # Nothing left to close: every level goes, and so does every order
            # carrying one -- a plain order left behind would open a position.
            for order in resting:
                await self._cancel(order)
            if levels:
                await self._save(instrument, [])
            return
        planned, kept = plan(holding, levels)
        if kept != levels:
            await self._save(instrument, kept)
            levels = kept
        plain = self._leans_against(instrument, holding)
        wanted: dict[str, PlannedExit] = {}
        for item in planned:
            quantity = self.round_quantity(instrument, item.quantity)
            minimum = self.minimum_quantity(instrument)
            if quantity <= NET_TOLERANCE or (
                minimum is not None and quantity + NET_TOLERANCE < minimum
            ):
                if self._report(item.level, "below_venue_minimum") and item.level.role == "sl":
                    await self._alert_unprotected(
                        instrument, item.level, "smaller than the venue's minimum quantity"
                    )
                continue
            wanted[item.level.exit_id] = PlannedExit(item.level, quantity)
            self._reported.pop(item.level.exit_id, None)
        carried = {level.client_order_id: level for level in levels if level.client_order_id}
        for stale in resting:
            owner = carried.get(stale.client_order_id)
            if owner is None or owner.exit_id not in wanted:
                await self._cancel(stale)
        updates: dict[str, ManualExit] = {}
        for exit_id, item in wanted.items():
            level = item.level
            current: ExecutionOrderSnapshot | None = next(
                (o for o in resting if o.client_order_id == level.client_order_id), None
            )
            intent = self._intent(instrument, holding, level, item.quantity, plain)
            if current is not None and _carries(current, intent):
                continue
            if level.refused is not None and level.refused == _signature(intent):
                continue
            if current is not None:
                if current.status in (ExecutionStatus.SUBMITTING, ExecutionStatus.CANCEL_PENDING):
                    continue
                # A stop is replaced before it is withdrawn, so the holding is
                # never unprotected -- only when both are reduce-only, which the
                # venue will not let fill twice. A plain order on either side, or
                # a resting limit, beside its own replacement could.
                replace_first = (
                    intent.reduce_only
                    and current.reduce_only
                    and intent.order_type is not OrderType.LIMIT
                )
                if not replace_first:
                    await self._cancel(current)
                    continue
            try:
                routed = await self.route(intent)
            except Exception as exc:
                logger.warning(
                    "%s: the venue would not take manual %s level %s: %s",
                    instrument,
                    level.role,
                    exit_id,
                    exc,
                )
                updates[exit_id] = replace(level, refused=_signature(intent))
                if level.role == "sl":
                    await self._alert_unprotected(instrument, level, f"refused by the venue: {exc}")
                continue
            if not routed:
                continue
            updates[exit_id] = replace(
                level,
                client_order_id=intent.client_order_id,
                counted=0.0,
                # Only a replace-first reaches here with an order still resting.
                retiring=level.retiring
                if current is None
                else (*level.retiring, (current.client_order_id, level.counted)),
                refused=None,
            )
            if current is not None:
                await self._cancel(current)
        if updates:
            await self._save(instrument, [updates.get(level.exit_id, level) for level in levels])

    def _withdrawn_at_venue(self, level: ManualExit) -> bool:
        order = (
            None
            if level.client_order_id is None
            else self.coordinator.get_order(level.client_order_id)
        )
        return (
            order is not None
            and order.status in (ExecutionStatus.CANCELED, ExecutionStatus.EXPIRED)
            and order.cancel_requested_at is None
        )

    def _spend(self, levels: list[ManualExit]) -> list[ManualExit]:
        """Take what each level's orders have filled since the last pass off the level.

        The order a replacement superseded counts until it ends, so a fill that
        lands before its cancel does is spent like any other.
        """

        kept: list[ManualExit] = []
        for level in levels:
            spent: ManualExit | None = level
            retiring: list[tuple[str, float]] = []
            for client_order_id, counted in level.retiring:
                if spent is None:
                    break
                spent, order = self._spend_order(spent, client_order_id, counted)
                if order is not None and not order.status.is_terminal:
                    retiring.append((client_order_id, order.cumulative_filled_quantity))
            if spent is not None and tuple(retiring) != spent.retiring:
                spent = replace(spent, retiring=tuple(retiring))
            if spent is not None and spent.client_order_id is not None:
                spent, order = self._spend_order(spent, spent.client_order_id, spent.counted)
                if spent is not None and order is not None:
                    spent = replace(spent, counted=order.cumulative_filled_quantity)
            if spent is not None:
                kept.append(spent)
        return kept

    def _spend_order(
        self, level: ManualExit, client_order_id: str, counted: float
    ) -> tuple[ManualExit | None, ExecutionOrderSnapshot | None]:
        """``level`` less what ``client_order_id`` filled beyond ``counted``; ``None`` if spent."""

        order = self.coordinator.get_order(client_order_id)
        if order is None:
            return level, None
        fresh = quantity_difference(order.cumulative_filled_quantity, counted)
        if fresh <= NET_TOLERANCE:
            return level, order
        if level.full:
            # Sized from the holding by ``plan``, it has nothing to spend; it
            # goes when the holding does.
            return level, order
        left = quantity_difference(level.quantity or 0.0, fresh)
        return (replace(level, quantity=left) if left > NET_TOLERANCE else None), order

    def _leans_against(self, instrument: str, holding: Trade) -> bool:
        strategies = self.ledger.strategy_net(instrument)
        return abs(strategies) > NET_TOLERANCE and (strategies > 0) != (
            holding.side is PositionSide.LONG
        )

    def _intent(
        self, instrument: str, holding: Trade, level: ManualExit, quantity: float, plain: bool
    ) -> OrderIntent:
        side = OrderSide.SELL if holding.side is PositionSide.LONG else OrderSide.BUY
        order_type = (
            resolve_take_profit_order(OrderType(level.kind.upper()), at_venue=True)
            if level.role == "tp"
            else OrderType.STOP_MARKET
        )
        return OrderIntent(
            new_position_order_id(),
            instrument,
            side,
            order_type,
            quantity,
            price=level.price,
            reduce_only=not plain,
            role=ExecutionOrderRole.PROTECTIVE,
            rests=True,
            strategy_id=MANUAL_OWNER,
            logical_risk=StrategyRisk.DECREASE,
            tag=f"{EXIT_TAG}:{level.role}",
        )

    async def _cancel(self, order: ExecutionOrderSnapshot) -> None:
        if order.status is ExecutionStatus.CANCEL_PENDING:
            return
        await self.route(order.client_order_id)

    def _report(self, level: ManualExit, reason: str) -> bool:
        """Note why a level is held back; whether that is news."""

        if self._reported.get(level.exit_id) == reason:
            return False
        self._reported[level.exit_id] = reason
        logger.warning("manual %s level %s is not sent: %s", level.role, level.exit_id, reason)
        return True

    async def _alert_unprotected(self, instrument: str, level: ManualExit, why: str) -> None:
        if self.alert is None:
            return
        await self.alert(
            f"⚠️ {instrument}: the manual stop loss at {level.price:g} is not on the venue "
            f"({why}); that share of the holding has no stop until the level is changed"
        )

    def observation(self, instrument: str) -> list[dict[str, Any]]:
        """The levels as the operator screen shows them, with what the venue holds."""

        holding = self.ledger.position(instrument, MANUAL_OWNER)
        levels = self.cached(instrument)
        planned = {item.level.exit_id: item.quantity for item in plan(holding, levels)[0]}
        rows = []
        for level in levels:
            if self._withdrawn_at_venue(level):
                continue
            order = (
                None
                if level.client_order_id is None
                else self.coordinator.get_order(level.client_order_id)
            )
            rows.append(
                {
                    **level.to_dict(),
                    "source": "managed",
                    "covers": planned.get(level.exit_id, 0.0),
                    # Why this run holds the level back now, if it does.
                    "not_sent": self._reported.get(level.exit_id),
                    "order_status": None if order is None else order.status.value,
                    "reduce_only": None if order is None else order.reduce_only,
                    "locks_profit": holding is not None
                    and level.role == "sl"
                    and (
                        level.price > holding.current_average_price
                        if holding.side is PositionSide.LONG
                        else level.price < holding.current_average_price
                    ),
                }
            )
        return rows + self._venue_observation(instrument, holding)


def venue_exit_level(holding: Trade, order: ExchangeOrder) -> ManualExit | None:
    """One actionable account exit, without assigning its ownership to manual."""
    closing = OrderSide.SELL if holding.side is PositionSide.LONG else OrderSide.BUY
    if (
        order.symbol != holding.pair
        or order.side is not closing
        or order.position_side is not ExchangePositionSide.BOTH
        or order.type not in (OrderType.STOP_MARKET, OrderType.TAKE_PROFIT_MARKET)
        or order.status not in (OrderStatus.PENDING, OrderStatus.PARTIALLY_FILLED)
        or order.conditional_triggered
        or not order.order_id
        or not math.isfinite(order.price)
        or order.price <= 0
    ):
        return None
    remaining = quantity_difference(order.orig_qty, order.exec_qty)
    if not math.isfinite(remaining) or (remaining <= NET_TOLERANCE and not order.close_position):
        return None
    return ManualExit(
        "venue:" + order.order_id,
        "tp" if order.type is OrderType.TAKE_PROFIT_MARKET else "sl",
        "market",
        order.price,
        None if order.close_position else remaining,
        client_order_id=order.client_order_id,
        updated_at=order.updated_at.isoformat(),
    )


def _signature(intent: OrderIntent) -> str:
    return (
        f"{intent.order_type.value}:{intent.price:.12g}:{intent.amount:.12g}:{intent.reduce_only}"
    )


def _carries(order: ExecutionOrderSnapshot, intent: OrderIntent) -> bool:
    """Whether a resting order already is what ``intent`` would send."""

    remaining = quantity_difference(order.amount, order.cumulative_filled_quantity)
    return (
        order.order_type is intent.order_type
        and order.side is intent.side
        and order.reduce_only is intent.reduce_only
        and order.price is not None
        and math.isclose(order.price, intent.price or 0.0, rel_tol=0, abs_tol=1e-12)
        and abs(remaining - intent.amount) <= NET_TOLERANCE
    )


__all__ = [
    "EXIT_TAG",
    "AttachedExit",
    "ExitRejection",
    "ManualExit",
    "ManualExits",
    "PlannedExit",
    "plan",
    "validate_new",
    "validate_trigger",
]

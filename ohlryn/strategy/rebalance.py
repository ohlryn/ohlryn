"""Target weights to slot quantities: the sizing every execution path shares.

The Python backtest, the Rust backtest (``crates/ohlryn-engine/src/rebalance.rs``)
and live admission each read their own account -- cash and used margin, or a
venue's free balance and releasable margin -- and hand what they read to
:func:`size_target`. Budget, target quantities, lot rounding, minimums, kept
holdings and the funding projection are decided here once, so the paths can
differ only in the inputs they pass. ``tests/fixtures/portfolio-sizing.json``
holds the same cases for both languages.

Rules:

- A slot is sized at ``spendable * weight * leverage / sizing_price`` and
  rounded down to a whole lot. One under its minimum is skipped: its share
  stays in cash and no other slot receives it.
- A held slot whose whole target is under its minimum keeps its holding, and
  a holding that cannot be closed (dropped or flipped) is kept too. A kept
  holding's margin is locked out of the budget and it releases nothing.
- ``spendable`` is one scale for every slot. It is cut to what the free funds
  plus the released margin can pay, after fees and slippage on what is traded.
  Skipped slots' weights stay in that projection.
- Fees are an input. A path that does not model them passes ``0``.
- What stays held after the reductions, one too small to send included, and
  every opening and increase together cost at most the budget. Where they would
  not, the earlier slot is filled first and a later one gets only what is left
  (:func:`headroom_quantity`).

The budget caps the quantities here, once. Orders then go out closes and
reductions first, then openings and increases in target slot order, and a price
that moves meanwhile changes neither the quantities nor whether they are done:
what is left to buy only has to be payable from the free balance. No slot is
sent more than its own target, so what a short or skipped slot leaves is never
handed to another.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from ohlryn.models.trade import PositionSide
from ohlryn.strategy.quantity import quantity_delta, slot_quantity

_ROUNDING = 1e-12


class QuantityNormalizer(Protocol):
    def normalize(self, amount: float, price: float, *, allow_dust: bool = False) -> float: ...


@dataclass(frozen=True, slots=True)
class TargetSlot:
    instrument: str
    side: PositionSide
    weight: float
    leverage: float
    #: What one unit of the slot is sized at: price, contract size and any
    #: modelled slippage or limit offset.
    sizing_price: float
    #: The price a minimum notional is checked at.
    notional_price: float
    rule: QuantityNormalizer


@dataclass(frozen=True, slots=True)
class Holding:
    instrument: str
    side: PositionSide
    amount: float
    price: float
    multiplier: float
    #: The leverage it was opened at.
    leverage: float
    #: Margin a full close returns to free funds.
    release: float
    #: Unrealized PnL a full close adds; ``0`` where free funds already hold it.
    profit: float
    #: What a full close is held to: without the minimum notional where the close
    #: can go reduce-only, which venues exempt from it.
    rule: QuantityNormalizer


@dataclass(frozen=True, slots=True)
class Funding:
    """Free funds as the path observed them, and the cost rates it charges."""

    free: float
    fee_rate: float
    slippage_rate: float


@dataclass(frozen=True, slots=True)
class SizedTarget:
    #: One scale for every slot; ``spendable * weight`` is a slot's margin.
    spendable: float
    #: Target quantity by instrument: slots in target order, then kept holdings.
    amounts: dict[str, float]
    #: ``None`` leaves a slot in cash, ``1``/``-1`` keeps a long/short holding.
    skipped: dict[str, int | None]


def affordable_spend(
    budget: float, slots: Sequence[TargetSlot], holdings: Sequence[Holding], funding: Funding
) -> float:
    """The largest spend up to ``budget`` that free funds and released margin pay.

    Never spends retained paper gains: only the reduced share of a holding is
    released, net of its trading costs.
    """

    costs = funding.fee_rate + funding.slippage_rate
    targets = {slot.instrument: slot for slot in slots}
    held = {holding.instrument: holding for holding in holdings}

    def remaining(spend):
        free = funding.free
        needed = 0.0
        for holding in holdings:
            slot = targets.get(holding.instrument)
            desired = (
                spend * slot.weight * holding.leverage / (holding.price * holding.multiplier)
                if slot is not None and slot.side == holding.side
                else 0.0
            )
            if holding.amount > desired:
                fraction = 1 - desired / holding.amount
                released = fraction * holding.release
                profit = fraction * holding.profit
                cost = fraction * holding.amount * holding.price * holding.multiplier * costs
                free += released + profit - cost
        for slot in slots:
            desired = spend * slot.weight
            holding = held.get(slot.instrument)
            current = (
                holding.amount * holding.price * holding.multiplier / slot.leverage
                if holding is not None and holding.side == slot.side
                else 0.0
            )
            if current < desired:
                needed += (desired - current) * (1 + slot.leverage * costs)
        return free - needed

    if remaining(budget) >= 0:
        return budget
    low, high = 0.0, budget
    for _ in range(60):
        mid = (low + high) / 2
        if remaining(mid) >= 1e-8:
            low = mid
        else:
            high = mid
    return low


def size_target(
    budget: float,
    slots: Sequence[TargetSlot],
    holdings: Sequence[Holding],
    funding: Funding | None,
) -> SizedTarget | None:
    """Slot quantities for one admitted target, or ``None`` when nothing can be funded.

    ``funding`` of ``None`` sizes against the budget alone, for a path that
    proves funding another way.
    """

    if not math.isfinite(budget) or budget <= 0:
        return None
    targets = {slot.instrument: slot for slot in slots}
    held = {holding.instrument: holding for holding in holdings}
    retained: dict[str, int | None] = {}
    for holding in holdings:
        slot = targets.get(holding.instrument)
        if slot is not None and slot.side == holding.side:
            continue
        if not holding.rule.normalize(
            holding.amount, holding.price * holding.multiplier, allow_dust=True
        ):
            retained[holding.instrument] = holding.side.value
    spendable = budget
    while True:
        previous = len(retained)
        locked = sum(
            held[p].amount * held[p].price * held[p].multiplier / held[p].leverage for p in retained
        )
        investment = sum(slot.weight for slot in slots if slot.instrument not in retained)
        if locked and investment:
            spendable = min(spendable, max(0.0, budget - locked) / investment)
        if funding is not None:
            spendable = affordable_spend(
                spendable,
                slots,
                [holding for holding in holdings if holding.instrument not in retained],
                funding,
            )
        if investment and spendable <= 0 and not retained:
            return None
        amounts: dict[str, float] = {}
        skipped = dict(retained)
        for slot in slots:
            if slot.instrument in retained:
                continue
            quantity = slot.rule.normalize(
                slot_quantity(spendable, slot.weight, slot.leverage, slot.sizing_price),
                slot.notional_price,
                allow_dust=True,
            )
            if not quantity:
                skipped[slot.instrument] = None
                kept = held.get(slot.instrument)
                if kept is not None and kept.side == slot.side:
                    retained[slot.instrument] = slot.side.value
                continue
            amounts[slot.instrument] = quantity
        if len(retained) == previous:
            break
    for holding in holdings:
        if holding.instrument in retained:
            amounts[holding.instrument] = holding.amount
    return _within_budget(budget, SizedTarget(spendable, amounts, skipped), slots, holdings)


def _within_budget(
    budget: float, sized: SizedTarget, slots: Sequence[TargetSlot], holdings: Sequence[Holding]
) -> SizedTarget:
    amounts, skipped = dict(sized.amounts), dict(sized.skipped)
    resized = {s.instrument: s for s in slots if s.instrument in amounts}
    for instrument in skipped:
        resized.pop(instrument, None)
    committed = 0.0
    growing: dict[str, Holding] = {}
    for holding in holdings:
        kept = holding.amount if holding.instrument in skipped else 0.0
        slot = resized.get(holding.instrument)
        if slot is not None and slot.side == holding.side:
            growing[holding.instrument] = holding
            excess = max(0.0, quantity_delta(holding.amount, amounts[holding.instrument]))
            reduced = slot.rule.normalize(
                excess, holding.price * holding.multiplier, allow_dust=True
            )
            kept = quantity_delta(holding.amount, reduced)
        committed += kept * holding.price * holding.multiplier / holding.leverage
    openings = [slot for name, slot in resized.items() if name not in growing]
    increases = [slot for name, slot in resized.items() if name in growing]
    for slot in (*openings, *increases):
        held = growing.get(slot.instrument)
        current = held.amount if held is not None else 0.0
        leverage = held.leverage if held is not None else slot.leverage
        wanted = slot.rule.normalize(
            max(0.0, quantity_delta(amounts[slot.instrument], current)),
            slot.notional_price,
            allow_dust=True,
        )
        room = budget - committed
        given = wanted
        if wanted and wanted * slot.sizing_price / leverage > room + budget * _ROUNDING:
            given = headroom_quantity(
                wanted, room, leverage, slot.sizing_price, slot.notional_price, slot.rule
            )
            if given or held is not None:
                amounts[slot.instrument] = quantity_delta(current, -given)
            else:
                del amounts[slot.instrument]
                skipped[slot.instrument] = None
        committed += given * slot.notional_price / leverage
    return SizedTarget(sized.spendable, amounts, skipped)


def headroom_quantity(
    wanted: float,
    headroom: float,
    leverage: float,
    sizing_price: float,
    notional_price: float,
    rule: QuantityNormalizer,
) -> float:
    """What an opening or increase sends out of the budget left: ``0`` skips it.

    Called in target slot order with what the earlier slots left, so the first
    slot is filled first. ``wanted`` is the slot's own remaining target, which
    the budget only ever cuts; one cut under its minimum sends nothing.
    """

    return rule.normalize(
        min(wanted, slot_quantity(max(0.0, headroom), 1, leverage, sizing_price)),
        notional_price,
        allow_dust=True,
    )

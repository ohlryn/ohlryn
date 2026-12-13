"""One rebalance round, instrument by instrument: target, order, fill, holding.

Read from the round's checkpoint (``portfolio.result:{strategy}:{target}``),
which is stored before any order goes out and kept through restarts, so a
round is reconciled under one target identity however many runs it took.

For every instrument the target names or the strategy held at the start:

- the quantity sized at the start (``sized``) and the frozen target after
  minimums and funding (``target``), with the reason they differ;
- each order of the round by its client identity, and how it ended: never sent
  (held back or released before transport), rejected, ended unfilled, filled,
  or still working;
- what was bought and sold, each order counted once at its cumulative fill;
- the holding now, and what is left between it and the target.

``balanced`` checks the holding against the start plus the round's own fills.
A difference there is a fill this round cannot account for -- a hand on the
account, a fill not yet booked -- rather than a gap of the round.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from ohlryn.live import OrderSide

#: Why a target quantity is not what was sized at the start.
ADJUSTMENT_REASONS = frozenset(
    {
        # The slot's quantity floored under the venue minimum at the start;
        # its share stays in cash.
        "below_minimum",
        # A holding whose trade would be under the minimum is kept as it is.
        "kept_below_minimum",
        # A price move after the start put an unopened slot under its minimum.
        "below_minimum_at_open",
        # Fresh funds before an opening could not pay the rest of the target.
        "funding_shortfall",
    }
)

_SENT = frozenset({"submitting", "accepted", "ambiguous"})
_UNFILLED = frozenset({"canceled", "expired"})


@dataclass(frozen=True, slots=True)
class OrderOutcome:
    client_order_id: str
    phase: str
    side: str
    quantity: float
    filled: float
    #: ``not_sent``, ``rejected``, ``unfilled``, ``filled`` or ``working``.
    outcome: str
    #: Let go and planned again under a new identity: a withdrawn quote, or an
    #: order released before it was sent.
    replanned: bool


@dataclass(frozen=True, slots=True)
class InstrumentReconciliation:
    symbol: str
    #: Target side, ``1`` long or ``-1`` short; ``None`` when not held to a side.
    side: int | None
    weight: float
    #: Quantity sized at the start; ``None`` for a round started before it was recorded.
    sized: float | None
    #: Frozen target quantity, unsigned; ``0`` for a slot left in cash or a close.
    target: float
    excluded: bool
    #: Why ``target`` differs from ``sized`` (see ``ADJUSTMENT_REASONS``).
    adjustment: str | None
    #: Signed holding at the start; ``None`` when not recorded.
    held_before: float | None
    bought: float
    sold: float
    #: Signed holding now.
    held: float
    #: Signed target minus signed holding.
    residual: float
    #: Whether ``held_before + bought - sold == held``; ``None`` when not checkable.
    balanced: bool | None
    #: Why the holding is not the target: ``excluded``, ``working``, ``dust``,
    #: ``rejected``, ``unfilled``, ``not_sent`` or ``not_ordered``.
    gap: str | None
    orders: tuple[OrderOutcome, ...]


@dataclass(frozen=True, slots=True)
class RoundReconciliation:
    strategy_id: str
    target_id: str
    status: str | None
    budget: float | None
    spendable: float | None
    instruments: tuple[InstrumentReconciliation, ...]

    @property
    def sent_orders(self) -> int:
        return sum(o.outcome != "not_sent" for i in self.instruments for o in i.orders)

    def instrument(self, symbol: str) -> InstrumentReconciliation:
        return next(i for i in self.instruments if i.symbol == symbol)


def _d(value: float) -> Decimal:
    return Decimal(str(value))


def _outcome(entry: Mapping[str, Any], filled: Decimal) -> str:
    status = entry["status"]
    if status in ("planned", "blocked"):
        return "not_sent"
    if status in _SENT:
        return "working"
    if status == "rejected":
        return "rejected"
    if status == "filled" or filled >= _d(entry["amount"]):
        return "filled"
    if status in _UNFILLED:
        return "unfilled"
    return "working"


def reconcile_round(
    state: Mapping[str, Any],
    held: Mapping[str, float],
    *,
    fills: Mapping[str, float] | None = None,
) -> RoundReconciliation:
    """Reconcile a round's checkpoint against the strategy's signed holdings ``held``.

    ``fills`` is cumulative fill evidence by client identity newer than the
    checkpoint (the order book's); an order counts the larger of the two once.
    """

    fills = fills or {}
    weights = {w["instrument_id"]: w for w in state.get("target", {}).get("weights", [])}
    amounts = state.get("amounts") or {}
    skipped = state.get("skipped_minimum") or {}
    slots = state.get("slots") or {}
    adjustments = state.get("adjustments") or {}
    dust = state.get("dust") or {}
    entries: dict[str, list[dict[str, Any]]] = {}
    for entry in state.get("orders") or ():
        entries.setdefault(entry["symbol"], []).append(entry)
    symbols = sorted(set(weights) | set(amounts) | set(slots) | set(entries) | set(held))
    rows = []
    for symbol in symbols:
        weight = weights.get(symbol)
        retained = skipped.get(symbol)
        side = (
            retained
            if retained is not None
            else (weight["side"] if weight is not None and symbol not in skipped else None)
        )
        target = _d(amounts.get(symbol, 0.0)) if side is not None else Decimal(0)
        bought = sold = Decimal(0)
        outcomes = []
        for entry in entries.get(symbol, ()):
            identity = entry["client_order_id"]
            filled = max(_d(entry.get("filled_quantity") or 0.0), _d(fills.get(identity, 0.0)))
            if OrderSide(entry["side"]) is OrderSide.BUY:
                bought += filled
            else:
                sold += filled
            outcomes.append(
                OrderOutcome(
                    identity,
                    entry["phase"],
                    entry["side"],
                    entry["amount"],
                    float(filled),
                    _outcome(entry, filled),
                    bool(entry.get("retired")),
                )
            )
        slot = slots.get(symbol)
        before = None if slot is None else _d(slot["held"])
        now = _d(held.get(symbol, 0.0))
        balanced = (
            None
            if slot is None or before is None or slot.get("restated")
            else before + bought - sold == now
        )
        residual = target * (side or 0) - now
        excluded = symbol in skipped
        live = [o for o in outcomes if not o.replanned]
        if excluded and side is None:
            gap = "excluded"
        elif residual == 0:
            gap = None
        elif any(o.outcome == "working" for o in outcomes):
            gap = "working"
        elif symbol in dust:
            gap = "dust"
        elif any(o.outcome == "rejected" for o in live):
            gap = "rejected"
        elif any(o.outcome == "unfilled" for o in live):
            gap = "unfilled"
        elif any(o.outcome == "not_sent" for o in live):
            # The latest plan for it was held back before transport.
            gap = "not_sent"
        elif any(o.outcome == "unfilled" for o in outcomes):
            gap = "unfilled"
        else:
            gap = "not_ordered"
        rows.append(
            InstrumentReconciliation(
                symbol=symbol,
                side=side,
                weight=0.0 if weight is None else weight["weight"],
                sized=None if slot is None else slot["sized"],
                target=float(target),
                excluded=excluded,
                adjustment=adjustments.get(symbol),
                held_before=None if before is None else float(before),
                bought=float(bought),
                sold=float(sold),
                held=float(now),
                residual=float(residual),
                balanced=balanced,
                gap=gap,
                orders=tuple(outcomes),
            )
        )
    budget = state.get("budget")
    scale = state.get("scale")
    return RoundReconciliation(
        strategy_id=state.get("strategy_id") or state.get("target", {}).get("strategy_id", ""),
        target_id=state.get("target_id") or "",
        status=state.get("status"),
        budget=budget,
        spendable=None if budget is None or scale is None else budget * scale,
        instruments=tuple(rows),
    )


def exposure(reconciliation: RoundReconciliation, state: Mapping[str, Any]) -> dict[str, float]:
    """Long and short margin of the target and of the holding, and the budget left unused.

    Valued at each instrument's sizing price and leverage at the start, so the
    numbers move only with quantities: ``unused`` is the budget no target
    quantity takes, split into the funding scale's cut, the share of slots
    left in cash, and the remainder: lot rounding and reductions for funds.
    """

    slots = state.get("slots") or {}
    totals = {key: Decimal(0) for key in ("target_long", "target_short", "held_long", "held_short")}
    cash_weight = Decimal(0)
    for row in reconciliation.instruments:
        slot = slots.get(row.symbol)
        if slot is None:
            continue
        unit = _d(slot["price"]) / _d(slot["leverage"])
        if row.side is not None:
            key = "target_long" if row.side > 0 else "target_short"
            totals[key] += _d(row.target) * unit
        elif row.excluded:
            cash_weight += _d(row.weight)
        if row.held:
            key = "held_long" if row.held > 0 else "held_short"
            totals[key] += abs(_d(row.held)) * unit
    result = {key: float(value) for key, value in totals.items()}
    if reconciliation.budget is not None and reconciliation.spendable is not None:
        budget = _d(reconciliation.budget)
        spendable = _d(reconciliation.spendable)
        used = totals["target_long"] + totals["target_short"]
        cut = budget - spendable
        in_cash = spendable * cash_weight
        result.update(
            unused=float(budget - used),
            funding_cut=float(cut),
            in_cash=float(in_cash),
            remainder=float(budget - used - cut - in_cash),
        )
    return result

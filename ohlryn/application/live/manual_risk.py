"""What the operator's own holding risks at its stops, recorded each time it changes.

The same definition a strategy trade's entry risk uses (``Trade.entry_risk_pct``):
what the stop would cost, ``|average - stop| x quantity x multiplier``, against
the account's realized capital, and again against its equity. A holding may
have several stops, so they are read as firing nearest the entry first, each
for the quantity it covers (``manual_exits.plan``). A stop moved past the entry
costs nothing and locks a profit; that is recorded as a negative risk. A
holding with no stop has no risk to state, and says so rather than zero.

Every change appends one event -- a stop set, moved or removed; the holding
opened, grown, cut, booked or closed -- so the risk is a history, not only a
number now.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ohlryn.application.live.manual_exits import ManualExit, plan
from ohlryn.models.trade import PositionSide, Trade

logger = logging.getLogger("ohlryn.live")

#: What caused a change of the holding, read from the tag its booking carries.
_CAUSES = {
    "manual_adopt": "registered",
    "manual_external": "venue_app",
    "manual_release": "released",
}


def cause_of(tag: str | None) -> str:
    if tag is None:
        return "unknown"
    if tag in _CAUSES:
        return _CAUSES[tag]
    if tag.startswith("manual_exit:"):
        return "exit_fill"
    if tag.startswith("operator_"):
        return "dashboard"
    return "unknown"


@dataclass(frozen=True, slots=True)
class StopRisk:
    """What the stops of one holding cost if they fire, and how much they cover."""

    stops: list[dict[str, float]]
    #: Signed: positive is a loss, negative a profit already locked. ``None``
    #: when no stop covers any of the holding.
    risk: float | None
    #: Share of the holding the stops cover, 0 to 1.
    coverage: float


def stop_risk(holding: Trade, levels: Sequence[ManualExit]) -> StopRisk:
    planned, _ = plan(holding, levels)
    stops = [item for item in planned if item.level.role == "sl"]
    if not stops:
        return StopRisk([], None, 0.0)
    entry = holding.current_average_price
    sign = 1.0 if holding.side is PositionSide.LONG else -1.0
    risk = sum(
        (entry - item.level.price) * sign * item.quantity * holding.multiplier for item in stops
    )
    covered = sum(item.quantity for item in stops)
    return StopRisk(
        [{"price": item.level.price, "quantity": item.quantity} for item in stops],
        risk,
        min(covered / holding.current_amount, 1.0) if holding.current_amount else 0.0,
    )


@dataclass(slots=True)
class ManualRiskRecorder:
    """Appends the holding's risk to its history at every change."""

    record: Callable[[dict[str, Any]], Awaitable[None]]
    levels: Callable[[str], list[ManualExit]]
    #: The account's realized capital and unrealized PnL as last read.
    account: Callable[[], tuple[float | None, float | None]]
    mark: Callable[[str], float | None]

    def event(self, holding: Trade, *, kind: str, cause: str, at: datetime) -> dict[str, Any]:
        """The event for ``holding`` as it is now, against the account as last read."""

        assessed = stop_risk(holding, self.levels(holding.pair) if holding.is_open else [])
        capital, unrealized = self.account()
        equity = None if capital is None or unrealized is None else capital + unrealized
        risk = assessed.risk
        return {
            "position_id": holding.id,
            "symbol": holding.pair,
            "side": holding.side.name.lower(),
            "at": at.isoformat(),
            "kind": kind,
            "cause": cause,
            "quantity": holding.current_amount if holding.is_open else 0.0,
            "average_price": holding.current_average_price,
            "stops": assessed.stops,
            "mark_price": self.mark(holding.pair),
            "capital": capital,
            "unrealized_pnl": unrealized,
            "risk": risk,
            "risk_pct_capital": None if risk is None or not capital else risk / capital,
            "risk_pct_equity": None if risk is None or not equity else risk / equity,
            "coverage": assessed.coverage,
        }

    async def changed(self, holding: Trade, *, kind: str, cause: str, at: datetime) -> None:
        """Append one event; a failure to record is said, never raised into a fill."""

        if holding.id is None:
            return
        try:
            await self.record(self.event(holding, kind=kind, cause=cause, at=at))
        except Exception:
            logger.exception("%s: could not record the manual holding's risk", holding.pair)


__all__ = ["ManualRiskRecorder", "StopRisk", "cause_of", "stop_risk"]

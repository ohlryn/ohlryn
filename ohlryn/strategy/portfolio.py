"""One immutable, durable target shared by research and live execution.

Strategies own signal time, revision, data identity and weights. Engines call
this only after publishing the whole universe, before any lifecycle callback.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from ohlryn.models.trade import PositionSide

if TYPE_CHECKING:
    from ohlryn.strategy.base import IStrategy


class PortfolioTargetError(ValueError):
    """The full target cannot be established; no position may be mutated."""


@dataclass(frozen=True)
class PortfolioRequest:
    signal_at: datetime
    revision: str
    data_fingerprint: str
    data_through: datetime
    long_count: int
    short_count: int
    deadband: float
    next_rebalance_at: datetime | None = None

    def __post_init__(self) -> None:
        for instant in (self.signal_at, self.data_through):
            if (
                not isinstance(instant, datetime)
                or instant.tzinfo is None
                or instant.utcoffset() is None
            ):
                raise PortfolioTargetError("portfolio timestamps must be timezone aware")
        if self.next_rebalance_at is not None and (
            not isinstance(self.next_rebalance_at, datetime)
            or self.next_rebalance_at.tzinfo is None
            or self.next_rebalance_at.utcoffset() is None
            or self.next_rebalance_at <= self.data_through
        ):
            raise PortfolioTargetError(
                "next rebalance must be timezone aware and after signal availability"
            )
        if self.data_through <= self.signal_at:
            raise PortfolioTargetError("portfolio data must include the closed signal bar")
        if not self.revision or not self.data_fingerprint:
            raise PortfolioTargetError("portfolio needs code/config and data identities")
        if (
            type(self.long_count) is not int
            or type(self.short_count) is not int
            or min(self.long_count, self.short_count) < 0
            or self.long_count + self.short_count == 0
        ):
            raise PortfolioTargetError("portfolio requires a positive slot count")
        if not math.isfinite(self.deadband) or not 0 <= self.deadband < 1:
            raise PortfolioTargetError("portfolio deadband must be in [0, 1)")

    def document(self) -> dict[str, Any]:
        document = {
            **asdict(self),
            "signal_at": self.signal_at.isoformat(),
            "data_through": self.data_through.isoformat(),
        }
        # Keep existing v1 targets readable with their original identity.
        if self.next_rebalance_at is None:
            document.pop("next_rebalance_at")
        else:
            document["next_rebalance_at"] = self.next_rebalance_at.isoformat()
        return document


@dataclass(frozen=True)
class PortfolioWeight:
    instrument_id: str
    side: PositionSide
    weight: float


@dataclass(frozen=True)
class PortfolioTarget:
    strategy_id: str
    request: PortfolioRequest
    weights: tuple[PortfolioWeight, ...]

    def __post_init__(self) -> None:
        if not self.strategy_id or not isinstance(self.weights, tuple):
            raise PortfolioTargetError("portfolio target must be immutable and strategy-owned")
        if len({w.instrument_id for w in self.weights}) != len(self.weights):
            raise PortfolioTargetError("portfolio target contains duplicate instruments")
        for w in self.weights:
            if (
                not w.instrument_id
                or not isinstance(w.side, PositionSide)
                or not math.isfinite(w.weight)
                or w.weight <= 0
            ):
                raise PortfolioTargetError("portfolio weights must be positive finite values")
        if (
            sum(w.side is PositionSide.LONG for w in self.weights) != self.request.long_count
            or sum(w.side is PositionSide.SHORT for w in self.weights) != self.request.short_count
        ):
            raise PortfolioTargetError(
                "portfolio target has fewer or different slots than required"
            )
        if not math.isclose(sum(w.weight for w in self.weights), 1.0, abs_tol=1e-9):
            raise PortfolioTargetError("portfolio weights must sum to one")

    @property
    def identity(self) -> str:
        return _digest(self.document())

    def document(self) -> dict[str, Any]:
        return {
            "version": 1,
            "strategy_id": self.strategy_id,
            "request": self.request.document(),
            "weights": [
                {"instrument_id": w.instrument_id, "side": w.side.value, "weight": w.weight}
                for w in self.weights
            ],
        }

    @classmethod
    def parse(cls, document: Any) -> PortfolioTarget:
        try:
            if document["version"] != 1:
                raise ValueError("unknown version")
            request = dict(document["request"])
            for key in ("signal_at", "data_through"):
                request[key] = datetime.fromisoformat(request[key])
            if request.get("next_rebalance_at") is not None:
                request["next_rebalance_at"] = datetime.fromisoformat(request["next_rebalance_at"])
            return cls(
                document["strategy_id"],
                PortfolioRequest(**request),
                tuple(
                    PortfolioWeight(w["instrument_id"], PositionSide(w["side"]), w["weight"])
                    for w in document["weights"]
                ),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise PortfolioTargetError(f"invalid saved portfolio target: {exc}") from exc


def _digest(document: Any) -> str:
    return hashlib.sha256(
        json.dumps(document, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()
    ).hexdigest()


async def prepare_portfolio_target(
    strategy: IStrategy,
    current_time: datetime,
    instrument_ids: tuple[str, ...],
    *,
    capital_weight: float = 1.0,
) -> PortfolioTarget | None:
    request = strategy.portfolio_request(current_time, instrument_ids)
    if request is None:
        return None
    if not math.isfinite(capital_weight) or not 0 < capital_weight <= 1:
        raise PortfolioTargetError("portfolio capital weight must be in (0, 1]")
    request = replace(
        request,
        revision=_digest(
            {
                "strategy_revision": request.revision,
                "capital_weight": float(capital_weight),
                "instrument_ids": sorted(instrument_ids),
            }
        ),
    )
    if request.data_through > current_time:
        raise PortfolioTargetError("portfolio target cannot read future data")
    key = f"portfolio.target.v1:{strategy.strategy_id}"
    current = strategy.portfolio_snapshot
    if current is None:
        stored = await strategy.repository.get_kv(key)
        if stored is not None:
            current = PortfolioTarget.parse(stored)
            if current.strategy_id != strategy.strategy_id:
                raise PortfolioTargetError("saved portfolio belongs to a different strategy")
    if (
        current is not None
        and (
            current.request.signal_at == request.signal_at
            or (
                current.request.next_rebalance_at is not None
                and current_time < current.request.next_rebalance_at
            )
        )
        and current.request != request
    ):
        raise PortfolioTargetError("input or contract changed during an established cycle")
    if current is None or current.request != request:
        weights = tuple(await strategy.portfolio_weights(request, instrument_ids))
        current = PortfolioTarget(str(strategy.strategy_id), request, weights)
        if not {w.instrument_id for w in weights} <= set(instrument_ids):
            raise PortfolioTargetError(
                "target contains an instrument outside the analyzed universe"
            )
        # Persistence is part of admission, never best effort. A failed write
        # must not allow a trade whose target a restarted process cannot recover.
        await strategy.repository.set_kv(key, current.document())
    if not {w.instrument_id for w in current.weights} <= set(instrument_ids):
        raise PortfolioTargetError("target contains an instrument outside the analyzed universe")
    strategy.portfolio_snapshot = current
    return current

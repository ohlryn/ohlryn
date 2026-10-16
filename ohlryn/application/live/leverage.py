"""Durable symbol leverage changes, admitted only while the account is flat."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any

from ohlryn.application.live.config import MANUAL_OWNER
from ohlryn.application.live.handler import LiveContext, LiveHandler
from ohlryn.live import IExchange, InstrumentSymbols, OrderIntent, StrategyRisk
from ohlryn.strategy import Repository

_STATE_KEY = "ohlryn:live:leverage-bindings:v1"


class LeverageAdmissionError(ValueError):
    """A leverage request could not establish an unambiguous account binding.

    ``code`` is the public refusal an operator command reports.
    """

    def __init__(self, message: str, code: str = "leverage_admission_refused") -> None:
        super().__init__(message)
        self.code = code


def _leverage(value: Any) -> int:
    if (
        type(value) not in (int, float)
        or not math.isfinite(value)
        or value < 1
        or int(value) != value
    ):
        raise LeverageAdmissionError("leverage must be a positive integer")
    return int(value)


class LeverageAdmission:
    """The runner calls this inside its order gate and exposure admission lock.

    Restored bindings include pending changes. Startup must not overwrite either
    state with strategy defaults; only the same request can retry an uncertain
    change, after another fresh flat-account check.
    """

    def __init__(
        self,
        venue: IExchange,
        max_leverage: float | None,
        strategies: Sequence[LiveHandler],
        instrument_symbols: InstrumentSymbols,
        *,
        fixed_leverage: int | None = None,
    ) -> None:
        """``fixed_leverage`` is the one leverage every order trades at on an
        account with no leverage setting -- a cash account, at 1. Nothing is
        bound on the venue there, and asking for another is a refusal.
        """

        self._venue = venue
        self._maximum = max_leverage
        self._fixed = None if fixed_leverage is None else _leverage(fixed_leverage)
        if max_leverage is not None and (
            type(max_leverage) not in (int, float)
            or not math.isfinite(max_leverage)
            or max_leverage < 1
        ):
            raise LeverageAdmissionError("account leverage limit must be finite and at least one")
        self._strategies = {strategy.strategy_id: strategy for strategy in strategies}
        self._symbols = instrument_symbols
        self._records: dict[str, dict[str, Any]] = {}
        self._store: Repository | None = None
        self._lock = asyncio.Lock()

    async def restore(self, store: Repository) -> None:
        """Read bindings before startup margin initialization; never contact the venue."""
        async with self._lock:
            await self._restore(store)

    async def _restore(self, store: Repository) -> None:
        if self._store is store:
            return
        if self._store is not None:
            raise LeverageAdmissionError("leverage admission cannot switch runtime stores")
        document = await store.get_kv(_STATE_KEY)
        records = {}
        if document is not None:
            if not isinstance(document, dict) or not isinstance(document.get("bindings"), dict):
                raise LeverageAdmissionError("invalid leverage binding artifact")
            for symbol, record in document["bindings"].items():
                if not isinstance(symbol, str) or not isinstance(record, dict):
                    raise LeverageAdmissionError("invalid leverage binding artifact")
                if record.get("status") not in ("pending", "applied") or not isinstance(
                    record.get("client_order_id"), str
                ):
                    raise LeverageAdmissionError("invalid leverage binding artifact")
                records[symbol] = {**record, "leverage": _leverage(record.get("leverage"))}
        self._records, self._store = records, store

    def bindings(self) -> dict[str, int]:
        """Canonical symbol -> desired leverage, including unresolved write-ahead changes."""
        return {symbol: record["leverage"] for symbol, record in self._records.items()}

    def pending_binding(self, symbol: str) -> dict[str, Any] | None:
        """Detached evidence for an explicit resolution of an uncertain venue change."""
        record = self._records.get(self._symbols.canonical(symbol))
        return dict(record) if record is not None and record["status"] == "pending" else None

    async def _save(self, symbol: str, record: dict[str, Any], store: Repository) -> None:
        records = {**self._records, symbol: record}
        await store.set_kv(_STATE_KEY, {"bindings": records})
        self._records = records

    async def _require_flat(self, symbol: str, context: LiveContext) -> None:
        key = self._symbols.correlation_key(symbol)

        def matches(value: str) -> bool:
            return self._symbols.correlation_key(value) == key

        if any(matches(trade.pair) for trade in context.ledger.positions()):
            raise LeverageAdmissionError(
                "leverage change requires no owned positions on the symbol"
            )
        if any(
            matches(order.symbol) and not order.status.is_terminal
            for order in context.order_book.all()
        ):
            raise LeverageAdmissionError(
                "leverage change requires no owned pending orders on the symbol"
            )
        try:
            positions = await self._venue.get_positions()
            orders = await self._venue.get_open_orders_strict(symbol)
            if not isinstance(positions, list) or not isinstance(orders, list):
                raise ValueError("invalid account observation")
            for position in positions:
                if matches(position.symbol):
                    amount = position.position_amount
                    if (
                        not isinstance(amount, (int, float))
                        or not math.isfinite(amount)
                        or amount != 0
                    ):
                        raise LeverageAdmissionError(
                            "leverage change requires no account positions on the symbol"
                        )
            if any(matches(order.symbol) for order in orders):
                raise LeverageAdmissionError(
                    "leverage change requires no account open orders on the symbol"
                )
        except LeverageAdmissionError:
            raise
        except Exception:
            raise LeverageAdmissionError("leverage account observations unavailable") from None

    def manual_leverage(
        self,
        symbol: str,
        requested: int | None,
        context: LiveContext,
        *,
        exclude: str | None = None,
    ) -> int:
        """The leverage an operator's own order on ``symbol`` trades at, or a refusal.

        Leverage is one setting per symbol on the account, so it is fixed by
        whoever already depends on it: a strategy that declares the symbol --
        flat or not -- or the operator's own holding or open order there. Only
        a symbol nobody depends on takes the leverage asked for, set on the
        venue when the order is admitted, and only while the account is flat
        there. ``exclude`` is the order being admitted, which is not yet a
        dependant of its own.
        """

        if self._fixed is not None:
            if requested is not None and _leverage(requested) != self._fixed:
                raise LeverageAdmissionError(
                    f"this account trades at {self._fixed}x only",
                    code="leverage_fixed_by_account",
                )
            return self._fixed
        bound, fixed_by = self._manual_binding(symbol, context, exclude=exclude)
        desired = requested if requested is not None else bound
        if desired is None:
            raise LeverageAdmissionError(
                "nothing binds this symbol's leverage yet; state one", code="leverage_required"
            )
        desired = _leverage(desired)
        if fixed_by is not None and bound is not None and desired != bound:
            raise LeverageAdmissionError(
                f"this symbol's leverage is fixed at {bound}x by {fixed_by}",
                code=f"leverage_fixed_by_{fixed_by}",
            )
        return desired

    def manual_binding(self, symbol: str, context: LiveContext) -> tuple[int | None, str | None]:
        """The symbol's bound leverage, and who fixes it (``strategy``, ``manual_holding``)."""

        return self._manual_binding(symbol, context, exclude=None)

    def _manual_binding(
        self, symbol: str, context: LiveContext, *, exclude: str | None
    ) -> tuple[int | None, str | None]:
        """What leverage the symbol is bound at, and who fixes it, if anyone."""

        canonical = self._symbols.canonical(symbol)
        key = self._symbols.correlation_key(canonical)
        record = self._records.get(canonical)
        for strategy in self._strategies.values():
            if any(
                self._symbols.correlation_key(value) == key
                for value in getattr(strategy, "instrument_ids", ())
            ):
                per_instrument = getattr(strategy, "sizing_leverage_for", None)
                declared = _leverage(
                    per_instrument(canonical)
                    if callable(per_instrument)
                    else getattr(strategy, "sizing_leverage", 1)
                )
                return (record["leverage"] if record else declared), "strategy"
        held = context.ledger.position(canonical, MANUAL_OWNER)
        ordering = any(
            order.strategy_id == MANUAL_OWNER
            and order.client_order_id != exclude
            and not order.status.is_terminal
            and self._symbols.correlation_key(order.symbol) == key
            for order in context.order_book.all()
        )
        if held is not None or ordering:
            leverage = record["leverage"] if record else (held.leverage if held else None)
            return leverage, "manual_holding"
        return (record["leverage"] if record else None), None

    async def admit(
        self,
        intent: OrderIntent,
        context: LiveContext,
        *,
        fill_projection_pending: Callable[[str], bool] | None = None,
    ) -> OrderIntent:
        """Keep quantity unchanged; bind sizing leverage before the order can be sent."""
        if intent.logical_risk is StrategyRisk.DECREASE:
            return intent
        if not context.orders_enabled:
            raise LeverageAdmissionError("leverage changes require orders enabled")
        async with self._lock:
            await self._restore(context.store)
            symbol = self._symbols.canonical(intent.symbol)
            declared: int | None
            if intent.strategy_id == MANUAL_OWNER:
                desired = self.manual_leverage(
                    symbol, intent.sizing_leverage, context, exclude=intent.client_order_id
                )
                declared = self._manual_binding(symbol, context, exclude=intent.client_order_id)[0]
            else:
                strategy = self._strategies.get(intent.strategy_id or "")
                if strategy is None:
                    raise LeverageAdmissionError(
                        "leverage request has no configured strategy owner"
                    )
                key = self._symbols.correlation_key(symbol)
                allowed = tuple(getattr(strategy, "instrument_ids", ())) + tuple(
                    trade.pair for trade in context.ledger.positions_of(strategy.strategy_id)
                )
                if not any(self._symbols.correlation_key(value) == key for value in allowed):
                    raise LeverageAdmissionError(
                        "leverage instrument is outside the strategy binding"
                    )
                per_instrument = getattr(strategy, "sizing_leverage_for", None)
                declared = _leverage(
                    per_instrument(symbol)
                    if callable(per_instrument)
                    else getattr(strategy, "sizing_leverage", 1)
                )
                desired = _leverage(
                    intent.sizing_leverage if intent.sizing_leverage is not None else declared
                )
            if self._maximum is not None and desired > self._maximum:
                raise LeverageAdmissionError("requested leverage exceeds the account limit")
            if self._fixed is not None:
                if desired != self._fixed:
                    raise LeverageAdmissionError(
                        f"this account trades at {self._fixed}x only",
                        code="leverage_fixed_by_account",
                    )
                return replace(intent, sizing_leverage=desired)
            record = self._records.get(symbol)
            if record is not None and record["status"] == "pending":
                if (
                    record["client_order_id"] != intent.client_order_id
                    or record["leverage"] != desired
                ):
                    raise LeverageAdmissionError(
                        "an unresolved leverage change requires its original request"
                    )
            elif desired == (record["leverage"] if record else declared):
                return replace(intent, sizing_leverage=desired)
            # A fill the ledger has not projected yet leaves this symbol's exposure
            # unknown, so the flatness check below would read stale state as flat.
            # Only a change reads it: an order that keeps the current binding has
            # already returned above, and refusing those would count an ordinary
            # entry as refused and let a streak of them trip safety.
            if fill_projection_pending is not None and fill_projection_pending(symbol):
                raise LeverageAdmissionError(
                    "leverage change requires every fill on the symbol to be projected"
                )
            await self._require_flat(symbol, context)
            maximum = await self._venue.get_max_leverage(symbol)
            if maximum is not None and desired > _leverage(maximum):
                raise LeverageAdmissionError("requested leverage exceeds the instrument limit")
            pending = {
                "leverage": desired,
                "status": "pending",
                "client_order_id": intent.client_order_id,
                "strategy_id": intent.strategy_id,
            }
            await self._save(symbol, pending, context.store)
            await self._venue.set_leverage_strict(symbol, desired)
            await self._save(symbol, {**pending, "status": "applied"}, context.store)
            return replace(intent, sizing_leverage=desired)

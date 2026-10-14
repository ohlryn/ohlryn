"""One strategy holding a position, a resting protector and an operator to act on it.

Shared by the decrease admission, operator control, risk, capital, leverage and
server control tests, which used to import these from one another's modules.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from _execution_doubles import MemoryRepository, NullEventSink

from ohlryn.application.live.control import ControlStore
from ohlryn.application.live.control_runner import OperatorControl
from ohlryn.application.live.decrease_admission import StrategyDecreaseAdmission
from ohlryn.application.live.handler import LiveContext, LiveOrderBook
from ohlryn.application.live.position_ledger import LedgerFedSink, LivePositionLedger
from ohlryn.application.live.runner import LiveApplication
from ohlryn.application.live.safety import LedgerSafetyRepository
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.live import (
    ExchangeOrder,
    ExchangePositionSide,
    ExecutionOrderRole,
    InstrumentSymbols,
    LiveExecutionCoordinator,
    OrderIntent,
    OrderSide,
    OrderStatus,
    StrategyRisk,
    TimeInForce,
)
from ohlryn.models.trade import OrderType

PAIR = "BTC/USDT:USDT"
RAW_PAIR = "BTCUSDT"
NOW = datetime(2026, 8, 28, tzinfo=UTC)


class AdmissionVenue:
    def __init__(self) -> None:
        self.created: list[dict] = []
        self.cancelled: list[str] = []
        self.queries: list[str] = []
        self.recovered: ExchangeOrder | None = None

    async def create_order(self, **order) -> ExchangeOrder:
        self.created.append(order)
        return venue_order(
            client_order_id=order["client_order_id"],
            order_id=f"venue-{len(self.created)}",
            order_type=OrderType(order["order_type"]),
            side=OrderSide(order["side"]),
            status=OrderStatus.PENDING,
            executed=0.0,
            original=order["amount"],
        )

    async def cancel_algo_order(self, symbol: str, algo_id: str) -> dict:
        self.cancelled.append(algo_id)
        return {}

    async def cancel_order(self, **order) -> dict:
        self.cancelled.append(str(order.get("order_id") or order["client_order_id"]))
        return {}

    async def get_order(self, **order) -> ExchangeOrder | None:
        self.queries.append(str(order.get("order_id") or order["client_order_id"]))
        return self.recovered


def venue_order(
    *,
    client_order_id: str = "protector",
    order_id: str = "venue-1",
    order_type: OrderType = OrderType.STOP_MARKET,
    side: OrderSide = OrderSide.SELL,
    status: OrderStatus,
    executed: float,
    original: float = 1.0,
    updated_at: datetime = NOW,
) -> ExchangeOrder:
    return ExchangeOrder(
        order_id=order_id,
        client_order_id=client_order_id,
        symbol=RAW_PAIR,
        status=status,
        type=order_type,
        side=side,
        position_side=ExchangePositionSide.BOTH,
        price=90.0 if order_type is not OrderType.MARKET else 0.0,
        avg_price=90.0 if executed else 0.0,
        orig_qty=original,
        exec_qty=executed,
        exec_quote=executed * 90.0,
        time_in_force=TimeInForce.GTC,
        updated_at=updated_at,
    )


async def admission_setup(tmp_path, *, side: OrderSide = OrderSide.SELL):
    store = SqliteTradeStore(tmp_path / "trades.db")
    ledger = LivePositionLedger(store)
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id="strategy-a",
        side=OrderSide.BUY if side is OrderSide.SELL else OrderSide.SELL,
        quantity=1.0,
        price=100.0,
        at=NOW - timedelta(hours=1),
        order_id="entry",
        client_order_id="entry",
    )
    venue = AdmissionVenue()
    symbols = InstrumentSymbols.bind((PAIR,), lambda _symbol: RAW_PAIR)
    repository = MemoryRepository()
    coordinator = LiveExecutionCoordinator(
        venue,  # type: ignore[arg-type]
        repository,
        LedgerFedSink(ledger, NullEventSink(), {"strategy-a": 1}),
        instrument_symbols=symbols,
    )
    protector = OrderIntent(
        client_order_id="protector",
        symbol=PAIR,
        side=side,
        order_type=OrderType.STOP_MARKET,
        amount=1.0,
        price=90.0,
        reduce_only=False,
        role=ExecutionOrderRole.PROTECTIVE,
        rests=True,
        strategy_id="strategy-a",
        logical_risk=StrategyRisk.DECREASE,
    )
    await coordinator.submit(protector)
    admission = StrategyDecreaseAdmission(
        coordinator,
        ledger,
        symbols,
        state_store=store,
    )
    close = OrderIntent(
        client_order_id="signed-close",
        symbol=PAIR,
        side=side,
        order_type=OrderType.MARKET,
        amount=1.0,
        reduce_only=False,
        strategy_id="strategy-a",
        logical_risk=StrategyRisk.DECREASE,
    )
    return store, ledger, venue, repository, coordinator, admission, close


async def setup_control(tmp_path):
    store, ledger, venue, repository, coordinator, admission, _ = await admission_setup(tmp_path)
    strategy = SimpleNamespace(strategy_id="strategy-a", instrument_ids=(PAIR,), sizing_leverage=1)
    composition = SimpleNamespace(
        strategies=(strategy,),
        config=SimpleNamespace(
            strategies=(), runtime=SimpleNamespace(directory=tmp_path / "runtime")
        ),
        gate=SimpleNamespace(orders_enabled=True),
    )
    app = LiveApplication(composition, clock=SimpleNamespace(now=lambda: NOW))
    app._decrease_admission = admission
    context = LiveContext(
        NOW,
        SimpleNamespace(get_current_price=AsyncMock(return_value=100)),
        LiveOrderBook(coordinator),
        True,
        store,
        ledger,
    )
    safety = LedgerSafetyRepository(tmp_path / "runtime")
    await safety.rearm((await safety.status()).incident_id)
    inbox = ControlStore(tmp_path / "runtime")
    control = OperatorControl(
        inbox, (strategy,), coordinator, app._route, app._breaches_limits, safety, admission
    )
    return store, ledger, venue, coordinator, admission, context, inbox, control


class VenueWithMinimums(AdmissionVenue):
    """BTC-like rules from Binance's 2026-10-04 exchangeInfo: 0.001 step and minimum."""

    def __init__(
        self,
        *,
        price: float,
        min_notional: float = 50.0,
        min_quantity: float = 0.001,
        account: tuple[str, float] | None = None,
    ) -> None:
        super().__init__()
        self.price = price
        self.min_notional = min_notional
        self.min_quantity = min_quantity
        self.account = account

    def round_amount(self, _symbol: str, amount: float) -> str:
        from decimal import Decimal

        from ohlryn.live.exchange.base import STEP_TOLERANCE, floor_to_step

        return f"{floor_to_step(amount, Decimal('0.001'), tolerance=STEP_TOLERANCE):f}"

    def get_min_order_quantity(self, _symbol: str) -> float:
        return self.min_quantity

    def get_min_notional_value(self, _symbol: str) -> float:
        return self.min_notional

    async def get_current_price(self, _symbol: str) -> float:
        return self.price

    async def get_position(self, _symbol: str):
        if self.account is None:
            return None
        from ohlryn.live import ExchangePosition, ExchangePositionDirection

        direction, quantity = self.account
        return ExchangePosition(
            symbol=RAW_PAIR,
            leverage=1.0,
            mark_price=self.price,
            avg_price=self.price,
            position_side=ExchangePositionSide.BOTH,
            direction=ExchangePositionDirection(direction),
            position_amount=quantity,
            initial_margin=1.0,
            maintenance_margin=0.0,
            unrealized_pnl=0.0,
        )


async def admission_holding(tmp_path, venue: AdmissionVenue, quantity: float):
    store = SqliteTradeStore(tmp_path / "trades.db")
    ledger = LivePositionLedger(store)
    await ledger.apply_fill(
        pair=PAIR,
        strategy_id="strategy-a",
        side=OrderSide.BUY,
        quantity=quantity,
        price=100.0,
        at=NOW,
        order_id="entry",
        client_order_id="entry",
    )
    symbols = InstrumentSymbols.bind((PAIR,), lambda _symbol: RAW_PAIR)
    coordinator = LiveExecutionCoordinator(
        venue,  # type: ignore[arg-type]
        MemoryRepository(),
        LedgerFedSink(ledger, NullEventSink(), {"strategy-a": 1}),
        instrument_symbols=symbols,
    )
    admission = StrategyDecreaseAdmission(coordinator, ledger, symbols, venue=venue)
    return store, admission


def decrease_intent(
    client_order_id: str,
    amount: float,
    *,
    price: float | None = None,
    reduce_only: bool = False,
) -> OrderIntent:
    return OrderIntent(
        client_order_id=client_order_id,
        symbol=PAIR,
        side=OrderSide.SELL,
        order_type=OrderType.MARKET if price is None else OrderType.LIMIT,
        amount=amount,
        price=price,
        reduce_only=reduce_only,
        strategy_id="strategy-a",
        logical_risk=StrategyRisk.DECREASE,
    )


async def execute_accepted(control, context):
    """Carry out every queued command the way the request that accepted it does.

    For checks that accept several commands before looking at what came of them.
    A request carries out only its own command; this walks them in the order
    accepted, after carrying on whatever was waiting on an order to settle.
    """

    await control.resume(context)
    control.store.drain_lifecycle()
    with control.store._connect() as connection:
        queued = [
            row["request_id"]
            for row in connection.execute(
                "SELECT request_id FROM commands WHERE status='queued' ORDER BY rowid"
            )
        ]
    for request_id in queued:
        await control.execute(request_id, context)

"""One causal strategy and its candles, shared by every driver parity check.

The strategy is a moving-average crossover rather than a threshold on the
close, because a threshold answers the same way whether it is asked about a
whole frame or about a prefix of one. A rolling window does not: its first
rows have no answer at all, so a check driving this strategy candle by candle
exercises the warm-up the contract promises rather than only the arithmetic.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pandas as pd
from _execution_doubles import MemoryEventSink, MemoryRepository  # noqa: F401 - re-exported

from ohlryn.live import (
    AccountBalance,
    ExchangeExecution,
    ExchangeOrder,
    ExchangePosition,
    ExchangePositionDirection,
    ExchangePositionSide,
    IExchange,
    MarginMode,
    OrderSide,
    OrderStatus,
    TimeInForce,
)
from ohlryn.models.trade import OrderType
from ohlryn.strategy import IStrategy

EPOCH = datetime(2026, 3, 1, tzinfo=UTC)
PAIR = "EXAMPLE/USDT:USDT"
TIMEFRAME = "1h"
VENUE = "example-venue"

#: A series that crosses in both directions more than once, so an entry and an
#: exit decision each occur more than once and neither can pass by accident.
CLOSES = [
    100.0,
    101.0,
    103.0,
    106.0,
    108.0,
    107.0,
    104.0,
    100.0,
    97.0,
    96.0,
    99.0,
    104.0,
    108.0,
    110.0,
    109.0,
    105.0,
    101.0,
    100.0,
]


class CrossoverStrategy(IStrategy):
    """Hold while the fast mean is above the slow one."""

    fast = 2
    slow = 4
    can_short = False
    custom_leverage = 1
    stake = 100.0

    async def calculate_indicators(self, pair: str, dataframe: pd.DataFrame) -> pd.DataFrame:
        frame = dataframe.copy()
        frame["fast_ma"] = frame["close"].rolling(self.fast).mean()
        frame["slow_ma"] = frame["close"].rolling(self.slow).mean()
        return frame

    async def calculate_entry_trend(self, pair: str, dataframe: pd.DataFrame) -> pd.DataFrame:
        frame = dataframe.copy()
        frame["enter_long"] = (frame["fast_ma"] > frame["slow_ma"]).astype(int)
        return frame

    async def calculate_exit_trend(self, pair: str, dataframe: pd.DataFrame) -> pd.DataFrame:
        frame = dataframe.copy()
        frame["exit_long"] = (frame["fast_ma"] < frame["slow_ma"]).astype(int)
        return frame

    async def custom_stake_amount(
        self, current_time: datetime, pair: str, current_rate: float, side
    ) -> float:
        return self.stake


def candles(
    closes: list[float] = CLOSES,
    *,
    start: datetime = EPOCH,
    step: timedelta = timedelta(hours=1),
) -> pd.DataFrame:
    """The one candle series both modes read, opening where the last one closed.

    Open and close differ so a check cannot confuse the price a decision was
    made on with the price it transacted at: a signal reads the close of the
    candle that produced it and the fill takes the open of the next.
    """

    opens = [closes[0], *closes[:-1]]
    dates = pd.DatetimeIndex([start + index * step for index in range(len(closes))]).as_unit("ns")
    frame = pd.DataFrame(
        {
            "date": dates,
            "open": opens,
            "high": [max(pair) * 1.001 for pair in zip(opens, closes, strict=True)],
            "low": [min(pair) * 0.999 for pair in zip(opens, closes, strict=True)],
            "close": list(closes),
            "volume": [1_000.0] * len(closes),
        }
    )
    frame.index = pd.DatetimeIndex(frame["date"])
    frame.index.name = None
    return frame


class ReplayVenue(IExchange):
    """An offline venue that answers from one candle frame and fills at once.

    Filling immediately is deliberate. It is not what a real venue does, and it
    is exactly what the backtest does, so a parity check compares two decision
    sequences rather than one decision sequence against one queue of latency.
    What is *not* borrowed from the backtest is visibility: this venue serves
    the candle in progress like a real one, so the closed-candle cutoff is
    exercised rather than assumed.
    """

    name = "replay"
    REQUIRED_CREDENTIALS = ()

    def __init__(
        self,
        frame: pd.DataFrame,
        *,
        step: timedelta = timedelta(hours=1),
        defer_fills: bool = False,
        reports_positions: bool = True,
        reveals: bool = False,
        series: tuple[str, ...] | None = None,
        prices_fail_for: tuple[str, ...] = (),
        provisional_closes: dict[int, float] | None = None,
    ) -> None:
        self._frame = frame
        self._step = step
        # A venue that acknowledges an order and does not fill it, which is the
        # window a restart has to survive without asking for a second position.
        self._defer_fills = defer_fills
        # A venue whose position endpoint has not caught up with a fill yet. The
        # account has changed and nothing a caller can read says so.
        self._reports_positions = reports_positions
        # Instruments whose price read raises, so one instrument's bad tick
        # can be told apart from the whole run's.
        self._prices_fail_for = frozenset(prices_fail_for)
        # A price a check states directly, for the cases that are about what
        # the driver does at a price rather than about the series.
        self.price_override: float | None = None
        # Exchange lot-size constraints a check states directly, for the cases
        # that are about an amount too small for the venue to accept.
        self.min_order_quantity_override: float | None = None
        self.min_notional_value_override: float | None = None
        # A venue that publishes one more candle every time it is asked. It is
        # how a whole series is walked by a process whose clock is the real
        # one: every candle these dates carry closed months ago, so what
        # decides the run's pace is what has been published rather than what
        # time it is.
        self._reveals = reveals
        self._revealed = 0
        # What the candle still being written reads as before it closes, by
        # position in the series. A real venue publishes the row in progress
        # and its close moves until the boundary; without that, every check
        # sees the finished candle early and cannot tell a run that read the
        # forming bar from one that read the finished one.
        self._provisional_closes = dict(provisional_closes or {})
        # Every timeframe this fixture has candles for, each thinned out of the
        # base one so its rows abut rather than overlap. Anything else is a
        # timeframe the venue does not publish, which a run has to refuse.
        self._series = {
            label: _thinned(frame, step, label)
            for label in (_timeframe_label(step), *(series or ()))
        }
        self.now = frame.index[0].to_pydatetime()
        self.positions: dict[str, ExchangePosition] = {}
        self.orders: dict[str, ExchangeOrder] = {}
        self.ohlcv_calls = 0
        self.requested_timeframes: list[str] = []
        self._sequence = 0

    # ---- lifecycle -------------------------------------------------------

    async def initialize(self) -> None:
        return None

    async def close(self) -> None:
        return None

    # ---- instrument constraints -----------------------------------------

    def get_min_order_quantity(self, symbol: str) -> float | None:
        return self.min_order_quantity_override

    def get_min_notional_value(self, symbol: str) -> float | None:
        return self.min_notional_value_override

    def get_price_precision(self, symbol: str) -> int | None:
        return 8

    # ---- account ---------------------------------------------------------

    async def set_leverage(self, symbol: str, leverage: int) -> None:
        return None

    async def set_margin_mode(self, symbol: str, margin_mode: MarginMode) -> None:
        return None

    async def get_balance(self, *, retry_rate_limit: bool = True) -> dict[str, AccountBalance]:
        return {}

    async def get_positions(self, *, retry_rate_limit: bool = True) -> list[ExchangePosition]:
        return list(self.positions.values()) if self._reports_positions else []

    async def get_position(self, symbol: str) -> ExchangePosition | None:
        return self.positions.get(symbol) if self._reports_positions else None

    # ---- market ----------------------------------------------------------

    async def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        limit: int = 1000,
        since: datetime | None = None,
    ) -> pd.DataFrame:
        self.ohlcv_calls += 1
        self.requested_timeframes.append(timeframe)
        series = self._series.get(timeframe)
        if series is None:
            # A venue that publishes nothing for a timeframe publishes nothing,
            # rather than an empty frame that reads as "no candles yet".
            return pd.DataFrame(columns=["date", "open", "high", "low", "close", "volume"])
        if self._reveals:
            if timeframe == _timeframe_label(self._step):
                self._revealed = min(self._revealed + 1, len(series))
            return series.iloc[: self._revealed].tail(limit).copy()
        # A venue publishes the candle in progress. Whether that row may reach a
        # decision is the reader's rule, not this one's.
        visible = series[series.index <= pd.Timestamp(self.now)]
        visible = self._with_provisional_close(visible, timeframe)
        return visible.tail(limit).copy()

    def _with_provisional_close(self, visible: pd.DataFrame, timeframe: str) -> pd.DataFrame:
        """The last row as it reads before it closes, when a check asked for one."""

        if not self._provisional_closes or visible.empty:
            return visible
        if timeframe != _timeframe_label(self._step):
            return visible
        opened = visible.index[-1]
        if pd.Timestamp(self.now) >= opened + self._step:
            return visible
        position = int(self._series[timeframe].index.get_loc(opened))
        provisional = self._provisional_closes.get(position)
        if provisional is None:
            return visible
        visible = visible.copy()
        last = len(visible) - 1
        # A forming candle's extremes have only reached as far as its price
        # has, so they move with the provisional close rather than standing at
        # the finished candle's range -- which would not be a price envelope
        # the engine accepts, and would not be true either.
        visible.iloc[last, visible.columns.get_loc("close")] = provisional
        visible.iloc[last, visible.columns.get_loc("high")] = max(
            float(visible.iloc[last]["open"]), provisional
        )
        visible.iloc[last, visible.columns.get_loc("low")] = min(
            float(visible.iloc[last]["open"]), provisional
        )
        return visible

    async def get_current_price(self, symbol: str) -> float:
        if symbol in self._prices_fail_for:
            raise TimeoutError(f"the price endpoint did not answer for {symbol}")
        if self.price_override is not None:
            return self.price_override
        return float(self._in_progress()["open"])

    def _in_progress(self):
        if self._reveals:
            # The candle a decision made on the last published one transacts
            # into, which is the row a backtest fills at.
            return self._frame.iloc[min(self._revealed, len(self._frame) - 1)]
        visible = self._frame[self._frame.index <= pd.Timestamp(self.now)]
        return visible.iloc[-1]

    # ---- orders ----------------------------------------------------------

    async def create_order(
        self,
        symbol: str,
        side: str,
        order_type: str,
        amount: float,
        client_order_id: str | None = None,
        price: float | None = None,
        params: dict | None = None,
        reduce_only: bool = False,
    ) -> ExchangeOrder:
        fill = float(self._in_progress()["open"]) if price is None else price
        self._sequence += 1
        filled = not self._defer_fills
        order = ExchangeOrder(
            order_id=str(self._sequence),
            client_order_id=client_order_id or str(self._sequence),
            symbol=symbol,
            status=OrderStatus.FILLED if filled else OrderStatus.PENDING,
            type=OrderType(order_type),
            side=OrderSide(side),
            position_side=ExchangePositionSide.BOTH,
            price=0.0 if price is None else price,
            avg_price=fill if filled else 0.0,
            orig_qty=amount,
            exec_qty=amount if filled else 0.0,
            exec_quote=fill * amount if filled else 0.0,
            time_in_force=TimeInForce.GTC,
            updated_at=self.now,
        )
        self.orders[order.client_order_id] = order
        if filled:
            self._apply_fill(symbol, OrderSide(side), amount, fill)
        return order

    def _apply_fill(self, symbol: str, side: OrderSide, amount: float, price: float) -> None:
        held = self.positions.get(symbol)
        signed = amount if side is OrderSide.BUY else -amount
        current = (
            0.0
            if held is None
            else (
                held.position_amount
                if held.direction is ExchangePositionDirection.LONG
                else -held.position_amount
            )
        )
        net = current + signed
        if abs(net) < 1e-12:
            self.positions.pop(symbol, None)
            return
        self.positions[symbol] = ExchangePosition(
            symbol=symbol,
            leverage=1.0,
            mark_price=price,
            avg_price=price,
            position_side=ExchangePositionSide.BOTH,
            direction=(
                ExchangePositionDirection.LONG if net > 0 else ExchangePositionDirection.SHORT
            ),
            position_amount=abs(net),
            initial_margin=abs(net) * price,
            maintenance_margin=0.0,
            unrealized_pnl=0.0,
        )

    async def cancel_order(
        self,
        symbol: str,
        order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> dict:
        # A venue that acts on a withdrawal rather than acknowledging it and
        # leaving the order open. Without this a deferred order never reaches a
        # terminal state, and anything downstream that waits for one waits for
        # ever -- which reads as "nothing happened" rather than as a fixture
        # that does not answer.
        for order in self.orders.values():
            names = (order.order_id, order.client_order_id)
            if (order_id in names or client_order_id in names) and (
                order.status is OrderStatus.PENDING
            ):
                self.orders[order.client_order_id] = replace(
                    order, status=OrderStatus.CANCELED, updated_at=self.now
                )
        return {}

    async def cancel_all_open_orders(self, symbol: str) -> dict:
        return {}

    async def get_open_orders(
        self, symbol: str | None = None, *, retry_rate_limit: bool = True
    ) -> list[ExchangeOrder]:
        return [
            order
            for order in self.orders.values()
            if order.status is OrderStatus.PENDING and (symbol is None or order.symbol == symbol)
        ]

    async def get_order(
        self,
        symbol: str,
        order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> ExchangeOrder | None:
        if client_order_id is not None:
            return self.orders.get(client_order_id)
        return next((o for o in self.orders.values() if o.order_id == order_id), None)

    async def get_orders(
        self,
        symbol: str,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        limit: int = 500,
    ) -> list[ExchangeOrder]:
        return list(self.orders.values())

    async def get_executions(self, symbol: str, order_id: str) -> list[ExchangeExecution]:
        return []


class MemoryTradeStore:
    """The trade store a run opens, for a check that has no runtime directory."""

    def __init__(self) -> None:
        self.values: dict = {}
        self.trades: list = []
        self.residuals: list = []

    async def record_position_residual(self, *, symbol, observed_at, residual) -> None:
        self.residuals.append((symbol, observed_at, residual))

    async def get_kv(self, key):
        return self.values.get(key)

    async def set_kv(self, key, value) -> None:
        self.values[key] = value

    async def set_kv_many(self, values) -> None:
        self.values.update(values)

    async def delete_kv(self, key) -> None:
        self.values.pop(key, None)

    async def save_trade(self, trade) -> None:
        self.trades.append(trade)

    async def get_trades(self, pair=None, is_open=None, strategy_id=None):
        return [
            trade
            for trade in self.trades
            if (pair is None or trade.pair == pair)
            and (is_open is None or trade.is_open is is_open)
            and (strategy_id is None or trade.strategy_id == strategy_id)
        ]

    async def last_fills(self):
        """When each instrument last filled, open holding or closed."""

        last: dict = {}
        for trade in self.trades:
            for order in getattr(trade, "orders", None) or []:
                if order.is_filled and (
                    trade.pair not in last or order.timestamp > last[trade.pair]
                ):
                    last[trade.pair] = order.timestamp
        return last


class FixedClock:
    """A clock a test moves itself."""

    def __init__(self, now: datetime) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now

    def set(self, now: datetime) -> None:
        self._now = now


def _thinned(frame: pd.DataFrame, step: timedelta, label: str) -> pd.DataFrame:
    """One row in every ``label``-worth of the base frame.

    Not an aggregation. A coarser frame only has to be a valid frame of its own
    timeframe, and taking every nth row keeps the endpoints abutting exactly.
    """

    unit = label[-1]
    size = int(label[:-1]) * {"m": 60, "h": 3600, "d": 86400}[unit]
    stride, remainder = divmod(size, int(step.total_seconds()))
    if remainder or stride < 1:
        raise ValueError(f"{label} is not a whole multiple of this fixture's step")
    return frame.iloc[::stride].copy()


def _timeframe_label(step: timedelta) -> str:
    """Spell a duration the way a venue's candle endpoint expects it."""

    seconds = int(step.total_seconds())
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds % size == 0:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def make_replay_connector(**credentials: object) -> ReplayVenue:
    """What an end-to-end live config's ``connector`` reference names.

    A fresh venue per run, publishing one candle at a time, so a bounded run
    walks the same series the backtest does without a clock to wait for.
    """

    return ReplayVenue(candles(), reveals=True)


class LateCrossStrategy(CrossoverStrategy):
    """Enters only above a level the series reaches on exactly one close.

    Paired with a provisional close, this is the candle whose signal is not
    there while it is being written and is there once it has closed -- the
    case the lead declares it is willing to be wrong about, and therefore the
    case that says whether the closed candle is still looked at.
    """

    level = 109.5

    async def calculate_indicators(self, pair: str, dataframe: pd.DataFrame) -> pd.DataFrame:
        return dataframe.copy()

    async def calculate_entry_trend(self, pair: str, dataframe: pd.DataFrame) -> pd.DataFrame:
        frame = dataframe.copy()
        frame["enter_long"] = (frame["close"] > self.level).astype(int)
        return frame

    async def calculate_exit_trend(self, pair: str, dataframe: pd.DataFrame) -> pd.DataFrame:
        frame = dataframe.copy()
        frame["exit_long"] = [0] * len(frame)
        return frame


class OneShotBreakoutStrategy(CrossoverStrategy):
    """A signal that is true on exactly one candle, which is what a cross is.

    ``close.shift(1) <= line.shift(1) & close > line`` holds for one bar and
    never again while the price stays above the line. A strategy whose signal
    persists cannot tell a run that read the right bar from one that read the
    bar before it, because both find the signal still standing -- so the
    fixture that asks the question has to put it on a single bar.
    """

    signal_index = 5

    async def calculate_indicators(self, pair: str, dataframe: pd.DataFrame) -> pd.DataFrame:
        return dataframe.copy()

    async def calculate_entry_trend(self, pair: str, dataframe: pd.DataFrame) -> pd.DataFrame:
        frame = dataframe.copy()
        flags = [0] * len(frame)
        if 0 <= self.signal_index < len(frame):
            flags[self.signal_index] = 1
        frame["enter_long"] = flags
        return frame

    async def calculate_exit_trend(self, pair: str, dataframe: pd.DataFrame) -> pd.DataFrame:
        frame = dataframe.copy()
        frame["exit_long"] = [0] * len(frame)
        return frame


__all__ = [
    "CLOSES",
    "EPOCH",
    "PAIR",
    "TIMEFRAME",
    "VENUE",
    "CrossoverStrategy",
    "LateCrossStrategy",
    "OneShotBreakoutStrategy",
    "FixedClock",
    "MemoryEventSink",
    "MemoryRepository",
    "MemoryTradeStore",
    "ReplayVenue",
    "candles",
    "make_replay_connector",
]

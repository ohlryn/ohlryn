"""The rebalancing loop.

One run walks every session in the data once. On a rebalancing session it asks
the strategy for a target, fills the whole portfolio into it, and charges
commission and slippage for doing so; on every session it marks what it holds at
the close and records the equity. Between those two it enforces the one thing a
target cannot decide for itself: whether the account survived the session's low
at all.

What the loop owns is the walk and the account. Which assets a target names, and
why, belongs to the strategy; where the prices came from belongs to the caller.
The loop never reaches for data the session it is on has not produced -- a
target is computed from rows up to and including its own session, and a
``NEXT_OPEN`` fill is priced by the following session, so the decision is always
made with less information than the fill.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType

import pandas as pd

from ohlryn.allocation import AllocationContext, IAllocationStrategy
from ohlryn.backtest.allocation.models import (
    AllocationRun,
    ExecutionMode,
    RebalanceFrequency,
    RebalanceRecord,
)
from ohlryn.backtest.allocation.prices import PriceBoard, is_tradeable
from ohlryn.backtest.allocation.schedule import scheduled_sessions, snap_to_sessions
from ohlryn.backtest.allocation.sessions import SessionPoint, session_instant
from ohlryn.calendar import CalendarId, TradingCalendar, get_calendar


@dataclass(frozen=True)
class _Decision:
    """A target and the session close it was decided on, before any fill."""

    signal_date: pd.Timestamp
    signal_as_of: pd.Timestamp
    target_weights: dict[str, float]


class AllocationBacktester:
    """Walk a price history, rebalancing a whole portfolio into strategy targets."""

    def __init__(
        self,
        *,
        strategy: IAllocationStrategy,
        price_data: Mapping[str, pd.DataFrame],
        initial_capital: float = 10_000.0,
        commission_rate: float = 0.001,
        slippage_rate: float = 0.0,
        frequency: RebalanceFrequency | str = RebalanceFrequency.MONTHLY,
        execution_mode: ExecutionMode | str = ExecutionMode.CLOSE,
        params: Mapping[str, object] | None = None,
        rebalance_dates: Iterable[datetime] | None = None,
        start_date: datetime | None = None,
        calendar_id: CalendarId = CalendarId.NYSE_RTH,
    ) -> None:
        """Configure one run.

        ``frequency`` and ``execution_mode`` accept the string a configuration
        stored as readily as the member, and an unrecognised one is refused here
        rather than quietly taking a branch the caller did not mean.

        ``rebalance_dates`` replaces ``frequency`` entirely when given, and
        ``start_date`` filters the sessions the run walks without shortening the
        price history a target is computed from, so a momentum signal keeps the
        lead-in data it needs on the very first session.
        """
        self._strategy = strategy
        self._price_data = dict(price_data)
        self._initial_capital = initial_capital
        self._commission_rate = commission_rate
        self._slippage_rate = slippage_rate
        # A configuration dialect hands these over as the strings it stored, and
        # the loop compares them by identity. Normalizing once here is what keeps
        # a `"next_open"` that never matched from filling at the close instead --
        # a wrong number rather than an error. An unknown value is refused, the
        # same way `get_calendar` refuses an unknown calendar.
        self._frequency = RebalanceFrequency(frequency)
        self._execution_mode = ExecutionMode(execution_mode)
        self._params: Mapping[str, object] = MappingProxyType(dict(params or {}))
        self._requested_dates = None if rebalance_dates is None else list(rebalance_dates)
        self._start_date = None if start_date is None else pd.Timestamp(start_date)
        self._calendar: TradingCalendar = get_calendar(calendar_id)
        self._prices = PriceBoard(self._price_data)

    def run(self) -> AllocationRun:
        """Walk the run and return its equity, its rebalances and where it ended."""
        sessions = self._prices.sessions
        if self._start_date is not None:
            sessions = [session for session in sessions if session >= self._start_date]
        if len(sessions) < 2:
            return AllocationRun(equity_curve=pd.DataFrame(columns=["date", "equity"]))

        if self._requested_dates is not None:
            rebalance_sessions = snap_to_sessions(self._requested_dates, sessions)
        else:
            rebalance_sessions = scheduled_sessions(
                sessions, frequency=self._frequency, calendar=self._calendar
            )

        capital = self._initial_capital
        holdings: dict[str, float] = {}
        equity_records: list[dict[str, object]] = []
        rebalances: list[RebalanceRecord] = []
        pending: _Decision | None = None

        for session in sessions:
            close_prices = self._prices.close(session)
            open_prices = self._prices.open(session)
            low_prices = self._prices.low(session)
            self._prices.require(
                session,
                close_prices,
                holdings,
                price_type="close",
                purpose="held positions",
            )

            # A decision made on the previous session is filled first, so what it
            # buys is what the rest of this session marks.
            if pending is not None:
                self._require_rebalance_prices(
                    session,
                    holdings,
                    pending.target_weights,
                    close_prices=close_prices,
                    open_prices=open_prices,
                    low_prices=low_prices,
                )
                capital, holdings, record = self._fill(
                    pending,
                    session,
                    capital=capital,
                    holdings=holdings,
                    execution_prices=self._apply_slippage(open_prices),
                    execution_at=session_instant(self._calendar, session, SessionPoint.OPEN),
                    portfolio_value=_mark(capital, holdings, close_prices),
                )
                rebalances.append(record)
                pending = None

            if session in rebalance_sessions:
                decision = self._decide(
                    session,
                    holdings=holdings,
                    close_prices=close_prices,
                    low_prices=low_prices,
                )
                if self._execution_mode is ExecutionMode.NEXT_OPEN:
                    pending = decision
                else:
                    capital, holdings, record = self._fill(
                        decision,
                        session,
                        capital=capital,
                        holdings=holdings,
                        execution_prices=self._apply_slippage(close_prices),
                        execution_at=decision.signal_as_of,
                        portfolio_value=_mark(capital, holdings, close_prices),
                    )
                    rebalances.append(record)

            if holdings:
                self._prices.require(
                    session,
                    low_prices,
                    holdings,
                    price_type="low",
                    purpose="held positions",
                )
                if _mark(capital, holdings, low_prices) <= 0:
                    equity_records.append({"date": session, "equity": 0.0})
                    capital = 0.0
                    holdings = {}
                    break

            equity_records.append(
                {"date": session, "equity": _mark(capital, holdings, close_prices)}
            )

        return AllocationRun(
            equity_curve=pd.DataFrame(equity_records),
            rebalances=tuple(rebalances),
            final_weights=_current_weights(holdings, self._prices.close(sessions[-1])),
        )

    def _decide(
        self,
        session: pd.Timestamp,
        *,
        holdings: Mapping[str, float],
        close_prices: Mapping[str, float],
        low_prices: Mapping[str, float],
    ) -> _Decision:
        """Take a target for a session, refusing one this session cannot price."""
        target_weights = self._target_weights(session)
        self._require_rebalance_prices(
            session,
            holdings,
            target_weights,
            close_prices=close_prices,
            low_prices=self._same_session_fill_lows(low_prices),
        )
        return _Decision(
            signal_date=session,
            signal_as_of=session_instant(self._calendar, session, SessionPoint.CLOSE),
            target_weights=target_weights,
        )

    def _fill(
        self,
        decision: _Decision,
        execution_session: pd.Timestamp,
        *,
        capital: float,
        holdings: dict[str, float],
        execution_prices: Mapping[str, float],
        execution_at: pd.Timestamp,
        portfolio_value: float,
    ) -> tuple[float, dict[str, float], RebalanceRecord]:
        """Turn a decision into a filled book and the record of having filled it.

        Every rebalance arrives here, whether it was decided this session or the
        one before, so what a fill costs and what it records cannot drift apart
        between the two.
        """
        capital, holdings, commission = self._execute(
            capital, holdings, decision.target_weights, execution_prices, execution_session
        )
        return (
            capital,
            holdings,
            RebalanceRecord(
                signal_date=decision.signal_date,
                signal_as_of=decision.signal_as_of,
                execution_date=execution_session,
                execution_at=execution_at,
                target_weights=decision.target_weights,
                portfolio_value=portfolio_value,
                commission=commission,
            ),
        )

    def _target_weights(self, session: pd.Timestamp) -> dict[str, float]:
        """Ask the strategy for a target from rows up to and including a session."""
        context = AllocationContext(
            as_of=session,
            price_data=MappingProxyType(
                {
                    symbol: frame.loc[frame["date"] <= session]
                    for symbol, frame in self._price_data.items()
                }
            ),
            params=self._params,
        )
        # A target may be stated in `Decimal`; this account is kept in `float`.
        return {
            symbol: float(weight)
            for symbol, weight in self._strategy.compute_weights(context).items()
        }

    def _same_session_fill_lows(
        self, low_prices: Mapping[str, float]
    ) -> Mapping[str, float] | None:
        """Return the lows a same-session fill is also validated against.

        A ``NEXT_OPEN`` decision is not filled on the session it was made, so
        that session's low says nothing about whether the fill was possible.
        """
        return low_prices if self._execution_mode is ExecutionMode.CLOSE else None

    def _require_rebalance_prices(
        self,
        session: pd.Timestamp,
        holdings: Mapping[str, float],
        target_weights: Mapping[str, float],
        *,
        close_prices: Mapping[str, float],
        open_prices: Mapping[str, float] | None = None,
        low_prices: Mapping[str, float] | None = None,
    ) -> None:
        """Fail closed unless everything sold or bought can be priced."""
        symbols = set(holdings) | {
            symbol for symbol, weight in target_weights.items() if weight > 0
        }
        if open_prices is not None:
            self._prices.require(
                session,
                open_prices,
                symbols,
                price_type="open",
                purpose="rebalance execution",
                allow_prelisting=True,
            )
        self._prices.require(
            session,
            close_prices,
            symbols,
            price_type="close",
            purpose="rebalance valuation",
            allow_prelisting=True,
        )
        if low_prices is not None:
            self._prices.require(
                session,
                low_prices,
                symbols,
                price_type="low",
                purpose="rebalance valuation",
                allow_prelisting=True,
            )

    def _apply_slippage(self, prices: Mapping[str, float]) -> dict[str, float]:
        """Return buy-side fill prices: a rebalance pays up to get back in."""
        if self._slippage_rate == 0:
            return dict(prices)
        return {symbol: price * (1 + self._slippage_rate) for symbol, price in prices.items()}

    def _execute(
        self,
        capital: float,
        holdings: dict[str, float],
        target_weights: Mapping[str, float],
        execution_prices: Mapping[str, float],
        execution_session: pd.Timestamp,
    ) -> tuple[float, dict[str, float], float]:
        """Sell the whole book and buy the target, returning cash, book and cost.

        Slippage is paid in both directions: ``execution_prices`` are already the
        buy side, and the sell side is moved the same distance the other way, so
        a full turnover is charged the spread twice rather than once.

        A target naming a symbol that has no usable price on the fill session --
        one that had not listed yet, or that this session does not quote -- is
        dropped rather than filled at an invented price. Its weight stays in cash
        for the period.
        """
        if self._slippage_rate > 0:
            sell_prices = {
                symbol: price / (1 + self._slippage_rate) * (1 - self._slippage_rate)
                for symbol, price in execution_prices.items()
            }
        else:
            sell_prices = dict(execution_prices)

        holdings_value = _mark(0.0, holdings, sell_prices)
        sell_commission = holdings_value * self._commission_rate
        available = capital + holdings_value - sell_commission

        new_holdings: dict[str, float] = {}
        buy_turnover = 0.0
        for symbol, weight in target_weights.items():
            price = execution_prices.get(symbol)
            if weight <= 0 or price is None or not is_tradeable(price):
                continue
            if self._prices.is_prelisting(symbol, execution_session):
                continue
            allocated = available * weight
            new_holdings[symbol] = allocated / price
            buy_turnover += allocated

        buy_commission = buy_turnover * self._commission_rate
        return (
            available - buy_turnover - buy_commission,
            new_holdings,
            sell_commission + buy_commission,
        )


def _mark(capital: float, holdings: Mapping[str, float], prices: Mapping[str, float]) -> float:
    """Return cash plus the book marked at one session's prices."""
    return capital + sum(quantity * prices[symbol] for symbol, quantity in holdings.items())


def _current_weights(
    holdings: Mapping[str, float],
    prices: Mapping[str, float],
) -> dict[str, float]:
    """Return what fraction of the book each holding is, empty when there is none."""
    total = sum(quantity * prices[symbol] for symbol, quantity in holdings.items())
    if total == 0:
        return {}
    return {
        symbol: (quantity * prices[symbol]) / total
        for symbol, quantity in holdings.items()
        if quantity > 0
    }

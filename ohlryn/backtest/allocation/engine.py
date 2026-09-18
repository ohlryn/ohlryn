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
from typing import Literal

import pandas as pd

from ohlryn.allocation import AllocationContext, IAllocationStrategy
from ohlryn.backtest.allocation.models import (
    AllocationRun,
    ExecutionMode,
    RebalanceFill,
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
        rebalance_tolerance_pct: float = 0.0,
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
        if not 0 <= rebalance_tolerance_pct <= 100:
            raise ValueError("rebalance_tolerance_pct must be between 0 and 100")
        self._rebalance_tolerance_pct = rebalance_tolerance_pct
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
        capital, holdings, commission, fills = self._execute(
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
                fills=fills,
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
    ) -> tuple[float, dict[str, float], float, tuple[RebalanceFill, ...]]:
        """Trade the difference between the book and the target, and nothing else.

        **Only what changes is traded.** A holding the target leaves where it is
        contributes no delta, so it is not sold and bought back: a real account
        would not, and neither would the live planner, which reaches the same
        decision through `rebalance_tolerance_pct` in `ohlryn.allocation`.
        Turning the whole book over every period charges commission and slippage
        on positions that never moved, which makes a strategy look worse than it
        is and makes this engine disagree with the live one about the same
        rebalance.

        **At the default `rebalance_tolerance_pct` of zero the deltas are exact,
        which is not quite the same as zero.** Because sizing is gross of
        commission, a round that pays commission leaves cash slightly negative
        and the next round's targets a hair smaller, so a book that did not move
        still trades that hair back. It decays by the commission rate each
        round -- measured on a flat two-symbol book at `commission_rate=0.001`:
        0.1001% of the book, then 0.0001%, against 100% every period before this
        change. A non-zero tolerance removes it outright, which is what
        `test_the_drift_a_commission_causes_is_absorbed_by_the_tolerance` pins.

        Slippage is paid only by what trades, and in the costly direction: buys
        fill at ``execution_prices`` and sells at the same distance the other
        way.

        A target naming a symbol that has no usable price on the fill session --
        one that had not listed yet, or that this session does not quote -- is
        not bought, and its weight stays in cash for the period. A *held* symbol
        is always priced, because the loop marks the book before it gets here.
        """

        if self._slippage_rate > 0:
            sell_prices = {
                symbol: price / (1 + self._slippage_rate) * (1 - self._slippage_rate)
                for symbol, price in execution_prices.items()
            }
        else:
            sell_prices = dict(execution_prices)

        # Sized against the book at the session's own marks rather than at the
        # price a full liquidation would have fetched. Nothing is liquidated.
        # Not the `portfolio_value` the record carries: that one is marked at the
        # close, and this is the slippage-applied base the trade was sized on.
        sizing_value = _mark(capital, holdings, execution_prices)
        if sizing_value <= 0:
            return capital, dict(holdings), 0.0, ()

        buyable_weights = {
            symbol: weight
            for symbol, weight in target_weights.items()
            if weight > 0
            and (price := execution_prices.get(symbol)) is not None
            and is_tradeable(price)
            and not self._prices.is_prelisting(symbol, execution_session)
        }
        if self._is_within_tolerance(holdings, buyable_weights, execution_prices, sizing_value):
            return capital, dict(holdings), 0.0, ()

        target_quantities = {
            symbol: sizing_value * weight / execution_prices[symbol]
            for symbol, weight in buyable_weights.items()
        }
        deltas = {
            symbol: target_quantities.get(symbol, 0.0) - holdings.get(symbol, 0.0)
            for symbol in sorted(set(holdings) | set(target_quantities))
        }

        fills: list[RebalanceFill] = []
        commission = 0.0
        new_holdings = dict(holdings)

        # Sells first, because what they free is what the buys spend.
        for symbol, delta in deltas.items():
            if delta >= 0:
                continue
            fill = self._price_leg(symbol, "SELL", -delta, sell_prices[symbol])
            capital += fill.notional - fill.commission
            commission += fill.commission
            remaining = holdings[symbol] - fill.quantity
            if remaining > 0:
                new_holdings[symbol] = remaining
            else:
                new_holdings.pop(symbol, None)
            fills.append(fill)

        for symbol, delta in deltas.items():
            if delta <= 0:
                continue
            fill = self._price_leg(symbol, "BUY", delta, execution_prices[symbol])
            capital -= fill.notional + fill.commission
            commission += fill.commission
            new_holdings[symbol] = holdings.get(symbol, 0.0) + fill.quantity
            fills.append(fill)

        return capital, new_holdings, commission, tuple(fills)

    def _price_leg(
        self, symbol: str, side: Literal["BUY", "SELL"], quantity: float, price: float
    ) -> RebalanceFill:
        """What one symbol's move costs, stated once for both directions.

        `price` already carries slippage in the costly direction -- the caller
        picks which side's price that is. The commission is charged on this
        leg's own notional, so the legs sum to what the rebalance paid.
        """

        notional = quantity * price
        return RebalanceFill(
            symbol=symbol,
            side=side,
            quantity=quantity,
            price=price,
            notional=notional,
            commission=notional * self._commission_rate,
        )

    def _is_within_tolerance(
        self,
        holdings: Mapping[str, float],
        target_weights: Mapping[str, float],
        execution_prices: Mapping[str, float],
        portfolio_value: float,
    ) -> bool:
        """Whether the book is already the target, within the stated tolerance.

        The same question `ohlryn.allocation` asks before it plans an order --
        the set of held symbols has to match the set the target names, and every
        one of them has to be within tolerance of its target weight. The shape
        is the kernel's (`planner.py`, `no_trade`). **Three things about how it
        is asked differ, deliberately, and none of them is an oversight:**

        - `target_weights` here is the *buyable* target: the kernel builds its
          symbol set from every positive weight, while this engine has already
          dropped the ones with no price or still prelisting. A backtest cannot
          trade those, so counting them would force a trade it must then skip.
        - A tolerance of zero short-circuits to `False` below rather than
          comparing for an exact match. At exact equality the deltas are zero
          anyway and nothing trades, so the two agree on the result; what this
          buys is not walking the book when no band was asked for.
        - The kernel compares against `weight * capital_utilization_pct`. This
          engine has no utilization concept at all, so the same tolerance value
          describes a slightly different band on the two sides.

        Zero is the default because a drift band is a policy and this engine
        does not choose one for a run that did not state it.
        """

        if self._rebalance_tolerance_pct <= 0:
            return False
        held = {symbol for symbol, quantity in holdings.items() if quantity > 0}
        if held != set(target_weights):
            return False
        tolerance = self._rebalance_tolerance_pct / 100.0
        return all(
            abs(holdings[symbol] * execution_prices[symbol] / portfolio_value - weight) <= tolerance
            for symbol, weight in target_weights.items()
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

"""The price surface one allocation run marks, fills and fails against.

A rebalancing loop reads the same three prices of a session -- open, low and
close -- for a handful of symbols, once per session, for decades of sessions.
Walking a frame per symbol per session is what makes that slow, so the frames
are turned into one session-indexed board up front and the loop never touches a
frame again.

The board also owns the two questions that decide whether a missing price is a
defect or a fact: whether a symbol had started trading yet, and whether the
price the run needs is present and positive. A run that cannot mark what it
holds stops; it does not carry a stale or absent price forward.
"""

from __future__ import annotations

import math
from collections.abc import Collection, Mapping
from datetime import datetime

import pandas as pd

from ohlryn.backtest.allocation.models import AllocationPriceError


class PriceBoard:
    """Session-indexed open, low and close prices for one universe."""

    def __init__(self, price_data: Mapping[str, pd.DataFrame]) -> None:
        close_index: dict[pd.Timestamp, dict[str, float]] = {}
        open_index: dict[pd.Timestamp, dict[str, float]] = {}
        low_index: dict[pd.Timestamp, dict[str, float]] = {}
        first_listed: dict[str, pd.Timestamp] = {}
        for symbol, frame in price_data.items():
            has_open = "open" in frame.columns
            has_low = "low" in frame.columns
            for position, (session, close) in enumerate(
                zip(frame["date"], frame["close"], strict=True)
            ):
                if session not in close_index:
                    close_index[session] = {}
                    open_index[session] = {}
                    low_index[session] = {}
                close_index[session][symbol] = float(close)
                open_index[session][symbol] = (
                    float(frame["open"].iloc[position]) if has_open else float(close)
                )
                low_index[session][symbol] = (
                    float(frame["low"].iloc[position]) if has_low else float(close)
                )
            closes = pd.to_numeric(frame["close"], errors="coerce")
            valid = closes.map(lambda value: math.isfinite(value) and value > 0)
            if valid.any():
                first_listed[symbol] = frame.loc[valid, "date"].min()
        self._close_index = close_index
        self._open_index = open_index
        self._low_index = low_index
        self._first_listed = first_listed
        self._sessions = sorted(close_index)

    @property
    def sessions(self) -> list[pd.Timestamp]:
        """Every session any symbol in the universe was observed on, in order."""
        return list(self._sessions)

    def close(self, session: datetime) -> dict[str, float]:
        """Return the closing prices observed on a session, empty if none were."""
        return self._close_index.get(pd.Timestamp(session), {})

    def open(self, session: datetime) -> dict[str, float]:
        """Return the opening prices of a session, falling back to its close."""
        return self._open_index.get(pd.Timestamp(session), {})

    def low(self, session: datetime) -> dict[str, float]:
        """Return the session lows, falling back to the close."""
        return self._low_index.get(pd.Timestamp(session), {})

    def is_prelisting(self, symbol: str, session: datetime) -> bool:
        """Return whether a session precedes the first valid close of a symbol.

        A symbol that had not started trading yet is absent rather than broken,
        so the run skips it instead of failing. A symbol that has traded and then
        stops being quoted is a defect and is not covered by this.
        """
        first = self._first_listed.get(symbol)
        return first is not None and session < first

    def require(
        self,
        session: datetime,
        prices: Mapping[str, float],
        symbols: Collection[str],
        *,
        price_type: str,
        purpose: str,
        allow_prelisting: bool = False,
    ) -> None:
        """Fail closed unless every named symbol has a positive, finite price."""
        missing = [
            symbol
            for symbol in symbols
            if not (allow_prelisting and self.is_prelisting(symbol, session))
            and not is_tradeable(prices.get(symbol))
        ]
        if missing:
            raise AllocationPriceError(
                f"missing or invalid {price_type} prices for {purpose} "
                f"on {session.isoformat()}: {', '.join(sorted(missing))}"
            )


def is_tradeable(price: float | None) -> bool:
    """Return whether a price can be marked or filled against."""
    return price is not None and math.isfinite(price) and price > 0

"""In-memory implementation of the strategy persistence boundary.

A backtest has no durable store, but strategies still read and write state
through the same :class:`ohlryn.strategy.Repository` protocol they use live, so
the run keeps one persistence surface instead of two.
"""

from typing import Any

from ohlryn.models.trade import Trade


class InMemoryRepository:
    """Collect trades and key-value state for the duration of one run."""

    def __init__(self) -> None:
        self.trades: list[Trade] = []
        self._kv_store: dict[str, Any] = {}

    async def get_kv(self, key: str) -> Any | None:
        return self._kv_store.get(key)

    async def set_kv(self, key: str, value: Any) -> None:
        self._kv_store[key] = value

    async def delete_kv(self, key: str) -> None:
        if key in self._kv_store:
            del self._kv_store[key]

    async def save_trade(self, trade: Trade) -> None:
        self.trades.append(trade)

    async def get_trades(
        self,
        pair: str | None = None,
        is_open: bool | None = None,
        strategy_id: str | None = None,
    ) -> list[Trade]:
        trades = self.trades
        if pair is not None:
            trades = [t for t in trades if t.pair == pair]
        if is_open is not None:
            trades = [t for t in trades if t.is_open == is_open]
        if strategy_id is not None:
            trades = [t for t in trades if t.strategy_id == strategy_id]
        return trades


__all__ = ["InMemoryRepository"]

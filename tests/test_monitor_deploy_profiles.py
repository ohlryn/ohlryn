"""Offline compatibility checks for the deployment shapes this seam has to carry.

Shapes, not identities. What these pin is that one account running several
strategies answers the monitor contract the same way a smaller one does, and
that it holds on more than one venue -- so the cases are parametrised by the
number of strategies and the exchange, with names that belong to no deployment.
The repository holds no credentials and contacts no exchange.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from _hosted_observation import hosted_app
from fastapi.testclient import TestClient

from ohlryn.application.live.monitoring import RuntimeMonitorRecorder, StrategyMarketState
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.data import Candle, CandleFrame
from ohlryn.live import AccountBalance, AccountCashFlow, AccountCashFlowKind

_NOW = datetime(2026, 9, 1, 12, tzinfo=UTC)


class _ProfileMarket:
    balance_currency = "USDT"

    def __init__(self, exchange: str) -> None:
        self.exchange = exchange

    async def get_balance(self, *, retry_rate_limit: bool = True) -> dict[str, AccountBalance]:
        return {
            "USDT": AccountBalance(
                total_equity=10_125,
                total=10_000,
                free=8_000,
                used=2_000,
                unrealized_pnl=125,
            )
        }

    async def get_current_price(self, _symbol: str) -> float:
        return 3_500.0

    async def get_account_cash_flows(
        self, _start_date: datetime, end_date: datetime
    ) -> list[AccountCashFlow]:
        return [
            AccountCashFlow(
                exchange=self.exchange,
                event_id=f"{self.exchange}-transfer-1",
                kind=AccountCashFlowKind.DEPOSIT,
                amount=500,
                asset="USDT",
                event_time=end_date - timedelta(days=1),
            )
        ]


class _ProfileStrategy:
    def __init__(self, strategy_id: str) -> None:
        self.strategy_id = strategy_id

    def monitor_market_state(self) -> StrategyMarketState:
        return StrategyMarketState(
            strategy_id=self.strategy_id,
            primary_timeframe="1h",
            capital_weight=0.25,
            candles=(
                CandleFrame(
                    "PAXG/USDT:USDT",
                    timedelta(hours=1),
                    (
                        Candle(
                            _NOW - timedelta(hours=1),
                            3_480,
                            3_510,
                            3_470,
                            3_500,
                            25,
                        ),
                    ),
                ),
            ),
        )


@pytest.mark.parametrize(
    ("runtime_id", "exchange", "strategy_ids"),
    [
        ("bot-a", "binance", ("momentum", "grid")),
        (
            "bot-b",
            "bybit",
            ("momentum", "grid", "crossover", "breakout"),
        ),
    ],
)
@pytest.mark.asyncio
async def test_multi_strategy_profiles_share_the_same_read_only_monitor_contract(
    tmp_path: Path,
    runtime_id: str,
    exchange: str,
    strategy_ids: tuple[str, ...],
) -> None:
    runtime = tmp_path / runtime_id
    runtime.mkdir()
    store = SqliteTradeStore(runtime / "trades.db")
    try:
        recorder = RuntimeMonitorRecorder(store)
        await recorder.capture(
            at=_NOW,
            market=_ProfileMarket(exchange),  # type: ignore[arg-type]
            strategies=tuple(_ProfileStrategy(strategy_id) for strategy_id in strategy_ids),
        )
        captured = (await recorder.read()).value
    finally:
        store.close()

    client = TestClient(hosted_app(runtime_id, runtime, market=captured))
    market = client.get("/api/v1/market")
    performance = client.get("/api/v1/performance")

    assert market.status_code == performance.status_code == 200
    assert [
        strategy["strategy_id"] for strategy in market.json()["value"]["strategies"]["value"]
    ] == list(strategy_ids)
    assert market.json()["value"]["account"]["value"]["total_equity"] == 10_125
    assert market.json()["value"]["cash_flows"]["value"]["flows"][0]["kind"] == "deposit"
    assert performance.json()["value"]["closed_trade_count"] == 0
    for method in (client.post, client.put, client.patch, client.delete):
        assert method("/api/v1/market").status_code == 405

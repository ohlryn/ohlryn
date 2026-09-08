from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ohlryn.application.live.monitoring import (
    RuntimeMonitorReader,
    RuntimeMonitorRecorder,
    StrategyMarketState,
)
from ohlryn.application.live.observation import Availability, AvailabilityReason
from ohlryn.data import Candle, CandleFrame
from ohlryn.live import AccountBalance, AccountCashFlow, AccountCashFlowKind

_NOW = datetime(2026, 8, 28, 12, tzinfo=UTC)


class _Market:
    balance_currency = "USDT"

    def __init__(self, *, balance_fails: bool = False) -> None:
        self.balance_fails = balance_fails
        self.price_calls: list[str] = []
        self.balance_calls = 0

    async def get_balance(self) -> dict[str, AccountBalance]:
        self.balance_calls += 1
        if self.balance_fails:
            raise TimeoutError("private account name must not escape")
        return {
            "USDT": AccountBalance(
                total_equity=10_250,
                total=10_000,
                free=8_000,
                used=2_000,
                unrealized_pnl=250,
            )
        }

    async def get_current_price(self, symbol: str) -> float:
        self.price_calls.append(symbol)
        return 60_100.0

    async def get_account_cash_flows(
        self, start_date: datetime, end_date: datetime
    ) -> list[AccountCashFlow]:
        return [
            AccountCashFlow(
                exchange="demo",
                event_id="transfer-1",
                kind=AccountCashFlowKind.DEPOSIT,
                amount=500,
                asset="USDT",
                event_time=end_date - timedelta(days=1),
            )
        ]


class _Strategy:
    def __init__(self, strategy_id: str) -> None:
        self.strategy_id = strategy_id

    def monitor_market_state(self) -> StrategyMarketState:
        frame = CandleFrame(
            "BTC/USDT:USDT",
            timedelta(hours=1),
            (
                Candle(_NOW - timedelta(hours=2), 59_000, 60_000, 58_500, 59_500, 20),
                Candle(_NOW - timedelta(hours=1), 59_500, 60_200, 59_000, 60_000, 25),
            ),
        )
        return StrategyMarketState(
            strategy_id=self.strategy_id,
            primary_timeframe="1h",
            capital_weight=0.5,
            candles=(frame,),
        )


@pytest.mark.asyncio
async def test_monitor_records_balance_and_deduplicated_prices_without_private_fields(
    tmp_path: Path,
) -> None:
    market = _Market()
    recorder = RuntimeMonitorRecorder(tmp_path)

    await recorder.capture(
        at=_NOW,
        market=market,  # type: ignore[arg-type]
        strategies=(_Strategy("momentum"), _Strategy("redacted_5f7bfad4f8f43baf")),
    )

    result = await RuntimeMonitorReader(tmp_path).read()
    assert result.availability is Availability.AVAILABLE
    assert result.value is not None
    assert result.value.account.value is not None
    assert result.value.account.value.total_equity == 10_250
    assert result.value.account.value.baseline_equity == 10_250
    assert result.value.account.value.baseline_at == _NOW
    assert result.value.cash_flows.value is not None
    assert result.value.cash_flows.value.flows[0].kind == "deposit"
    assert result.value.strategies.value is not None
    assert result.value.strategies.value[0].instruments[0].current_price.value == 60_100
    assert len(result.value.strategies.value[0].instruments[0].candles) == 2
    assert market.price_calls == ["BTC/USDT:USDT"]
    text = (tmp_path / "monitor.json").read_text(encoding="utf-8")
    assert "private account name" not in text


@pytest.mark.asyncio
async def test_account_failure_is_unknown_without_hiding_market_data(tmp_path: Path) -> None:
    recorder = RuntimeMonitorRecorder(tmp_path)

    await recorder.capture(
        at=_NOW,
        market=_Market(balance_fails=True),  # type: ignore[arg-type]
        strategies=(_Strategy("momentum"),),
    )

    result = await RuntimeMonitorReader(tmp_path).read()
    assert result.value is not None
    assert result.value.account.availability is Availability.UNKNOWN
    assert result.value.account.reason is AvailabilityReason.ACCOUNT_OBSERVATION_FAILED
    assert result.value.strategies.availability is Availability.AVAILABLE


@pytest.mark.asyncio
async def test_account_balance_is_sampled_at_a_bounded_interval(tmp_path: Path) -> None:
    market = _Market()
    recorder = RuntimeMonitorRecorder(tmp_path, account_interval=timedelta(minutes=1))

    await recorder.capture(at=_NOW, market=market, strategies=(_Strategy("momentum"),))  # type: ignore[arg-type]
    await recorder.capture(
        at=_NOW + timedelta(seconds=5),
        market=market,  # type: ignore[arg-type]
        strategies=(_Strategy("momentum"),),
    )
    await recorder.capture(
        at=_NOW + timedelta(minutes=1),
        market=market,  # type: ignore[arg-type]
        strategies=(_Strategy("momentum"),),
    )

    assert market.balance_calls == 2
    assert market.price_calls == ["BTC/USDT:USDT"] * 3


@pytest.mark.asyncio
async def test_missing_or_corrupt_monitor_artifact_is_explicit(tmp_path: Path) -> None:
    missing = await RuntimeMonitorReader(tmp_path).read()
    assert missing.availability is Availability.UNAVAILABLE
    assert missing.reason is AvailabilityReason.ARTIFACT_NOT_RECORDED

    (tmp_path / "monitor.json").write_text(json.dumps({"version": 99}), encoding="utf-8")
    corrupt = await RuntimeMonitorReader(tmp_path).read()
    assert corrupt.availability is Availability.UNKNOWN
    assert corrupt.reason is AvailabilityReason.ARTIFACT_UNSUPPORTED

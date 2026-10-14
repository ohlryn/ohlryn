"""Authoritative live costs survive the asynchronous exchange-ledger boundary."""

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from ohlryn.application.live.cost_backfill import backup_sqlite, run_cost_backfill
from ohlryn.application.live.cost_ledger import LiveCostLedger
from ohlryn.application.live.observation import (
    Availability,
    AvailabilityReason,
    RuntimeObservationReader,
    RuntimeObservationRecorder,
)
from ohlryn.application.live.position_ledger import LivePositionLedger
from ohlryn.application.live.trade_store import SqliteTradeStore, read_live_trade_snapshot
from ohlryn.live import ExchangeExecution, ObservedCostEvent, OrderSide
from ohlryn.live.errors import BinanceAPIError


def _observations(runtime, recorder: RuntimeObservationRecorder) -> RuntimeObservationReader:
    """The run answering for itself, which is the only reader there is."""

    return RuntimeObservationReader(runtime, recorded=recorder.observation, orders=lambda: None)


class ExecutionLedger:
    name = "binance"

    def __init__(self) -> None:
        self.requests: list[tuple[str, str]] = []

    async def get_executions(self, symbol: str, order_id: str) -> list[ExchangeExecution]:
        self.requests.append((symbol, order_id))
        return [
            ExchangeExecution(
                symbol=symbol,
                order_id=order_id,
                execution_id="fill-1",
                price=100.0,
                amount=0.4,
                quote_amount=40.0,
                commission=0.2,
                commission_asset="USDT",
                realized_pnl=0.0,
                side=OrderSide.BUY,
                is_maker=False,
            ),
            ExchangeExecution(
                symbol=symbol,
                order_id=order_id,
                execution_id="fill-2",
                price=100.0,
                amount=0.6,
                quote_amount=60.0,
                commission=0.3,
                commission_asset="USDT",
                realized_pnl=0.0,
                side=OrderSide.BUY,
                is_maker=False,
            ),
        ]


class RefusingExecutionLedger(ExecutionLedger):
    async def get_executions(self, symbol: str, order_id: str) -> list[ExchangeExecution]:
        self.requests.append((symbol, order_id))
        raise BinanceAPIError(-1003, "private venue message", status=429)


class ZeroExecutionLedger(ExecutionLedger):
    async def get_executions(self, symbol: str, order_id: str) -> list[ExchangeExecution]:
        from dataclasses import replace

        return [
            replace(execution, commission=0.0)
            for execution in await super().get_executions(symbol, order_id)
        ]


class FundingLedger(ExecutionLedger):
    def __init__(self, event_time: datetime) -> None:
        super().__init__()
        self.funding_requests: list[tuple[datetime, datetime]] = []
        self.pair_requests: list[str] = []
        self.event_time = event_time

    @staticmethod
    def clean_symbol(symbol: str) -> str:
        return symbol.split(":", 1)[0].replace("/", "")

    async def get_account_funding_fee_events(
        self, start_date: datetime, end_date: datetime
    ) -> list[ObservedCostEvent]:
        self.funding_requests.append((start_date, end_date))
        await __import__("asyncio").sleep(0)
        return [
            ObservedCostEvent(
                exchange=self.name,
                symbol="BTCUSDT",
                event_type="funding_fee",
                event_id="funding-1",
                amount=0.8,
                asset="USDT",
                event_time=self.event_time,
            )
        ]

    async def get_funding_fee_events(
        self, symbol: str, start_date: datetime, end_date: datetime
    ) -> list[ObservedCostEvent]:
        self.pair_requests.append(symbol)
        return []


class BackfillLedger(FundingLedger):
    async def get_executions_window(
        self, symbol: str, start_date: datetime, end_date: datetime
    ) -> list[ExchangeExecution]:
        self.requests.append((symbol, f"{start_date.isoformat()}:{end_date.isoformat()}"))
        return await ExecutionLedger.get_executions(self, symbol, "venue-order-1")


@pytest.mark.parametrize("ambiguous", [False, True])
async def test_backfill_ownership_counts_trades_instead_of_partial_fill_rows(tmp_path, ambiguous):
    pair = "BTC/USDT:USDT"
    at = datetime(2026, 10, 6, tzinfo=UTC)
    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    ledger = LivePositionLedger(store)
    try:
        for index, quantity in enumerate((0.3, 0.5)):
            owner = "momentum" if not ambiguous or index == 0 else "other"
            client_id = owner
            await ledger.apply_fill(
                pair=pair,
                strategy_id=owner,
                side=OrderSide.BUY,
                quantity=quantity,
                price=100,
                at=at + timedelta(seconds=index),
                order_id="venue-order",
                client_order_id=client_id,
                event_id=f"{client_id}:{index}",
                cumulative_filled_quantity=quantity if ambiguous else (0.3, 0.8)[index],
                fees=(0.1, 0.2)[index],
                terminal=ambiguous or index == 1,
            )
        execution = ExchangeExecution(
            symbol="BTCUSDT",
            order_id="venue-order",
            execution_id="execution-1",
            price=100,
            amount=0.8,
            quote_amount=80,
            commission=0.7,
            commission_asset="USDT",
            realized_pnl=0,
            side=OrderSide.BUY,
            is_maker=False,
        )
        for _ in range(2):
            result = await store.ingest_backfill_commissions(
                exchange="binance",
                executions=[execution],
                symbols={"BTCUSDT": pair},
                available_order_keys={(pair, "venue-order")},
                unavailable_order_keys=set(),
                observed_at=at + timedelta(minutes=1),
            )
            assert result == ((0, 1) if ambiguous else (1, 0))
        if ambiguous:
            assert (await store.cost_reconcile_snapshot()).pending == 1
            snapshots = await read_live_trade_snapshot(path)
            assert all(cost.commission is None for _trade, cost in snapshots)
        else:
            (trade,) = await store.get_trades()
            assert trade.current_amount == 0.8
            assert trade.fees == 0.7
            assert [order.amount for order in trade.orders] == [0.3, 0.5]
            assert sum(order.fees for order in trade.orders) == 0.7
            assert await store.notification_total_fee(trade.id) == 0.7
    finally:
        store.close()


@pytest.mark.parametrize("backfilled", [False, True])
@pytest.mark.parametrize("funded", [False, True])
async def test_nonterminal_fill_invalidates_existing_cost_confirmation_without_creating_one(
    tmp_path, backfilled, funded
):
    pair = "BTC/USDT:USDT"
    at = datetime(2026, 10, 6, tzinfo=UTC)
    path = tmp_path / "trades.db"
    store = SqliteTradeStore(path)
    ledger = LivePositionLedger(store)
    try:

        async def fill(quantity, cumulative, fee):
            return await ledger.apply_fill(
                pair=pair,
                strategy_id="momentum",
                side=OrderSide.BUY,
                quantity=quantity,
                price=100,
                at=at,
                order_id="venue-order",
                client_order_id="managed",
                event_id=f"managed:{cumulative}",
                cumulative_filled_quantity=cumulative,
                fees=fee,
                terminal=False,
            )

        first = ExchangeExecution(
            symbol="BTCUSDT",
            order_id="venue-order",
            execution_id="execution-1",
            price=100,
            amount=0.3,
            quote_amount=30,
            commission=0.7,
            commission_asset="USDT",
            realized_pnl=0,
            side=OrderSide.BUY,
            is_maker=False,
        )

        async def backfill(executions):
            await store.ingest_backfill_commissions(
                exchange="binance",
                executions=executions,
                symbols={"BTCUSDT": pair},
                available_order_keys={(pair, "venue-order")},
                unavailable_order_keys=set(),
                observed_at=at + timedelta(minutes=1),
            )

        trade = await fill(0.3, 0.3, 0.7)
        if funded:
            await store.record_position_residual(symbol=pair, observed_at=at, residual=0)
            assert await store.ingest_funding_events(
                exchange="binance",
                events=[
                    ObservedCostEvent(
                        exchange="binance",
                        symbol="BTCUSDT",
                        event_type="funding_fee",
                        event_id="funding-1",
                        amount=0.4,
                        asset="USDT",
                        event_time=at,
                    )
                ],
                symbols={"BTCUSDT": pair},
                observed_at=at,
            ) == (1, 0)
        if backfilled:
            await backfill([first])
            assert await store.notification_total_fee(trade.id) == 0.7
            with sqlite3.connect(path) as broken:
                broken.execute(
                    "CREATE TRIGGER reject_partial BEFORE INSERT ON orders "
                    "WHEN NEW.amount = 0.5 BEGIN SELECT RAISE(ABORT, 'partial rejected'); END"
                )
            with pytest.raises(sqlite3.IntegrityError, match="partial rejected"):
                await fill(0.5, 0.8, 0.2)
            assert ledger.position(pair, "momentum").current_amount == 0.3
            assert await store.notification_total_fee(trade.id) == 0.7
            with sqlite3.connect(path) as repaired:
                repaired.execute("DROP TRIGGER reject_partial")
        await fill(0.5, 0.8, 0.2)
        (persisted,) = await store.get_trades()
        assert persisted.current_amount == 0.8
        assert persisted.fees == pytest.approx(0.9)
        assert persisted.funding_fee == (0.4 if funded else 0)
        assert [order.fees for order in persisted.orders] == [0.7, 0.2]
        assert await store.notification_total_fee(trade.id) is None
        assert (await store.cost_reconcile_snapshot()).pending == int(backfilled)
        if backfilled:
            from dataclasses import replace

            await backfill(
                [
                    first,
                    replace(
                        first,
                        execution_id="execution-2",
                        amount=0.5,
                        quote_amount=50,
                        commission=0.2,
                    ),
                ]
            )
            # A redelivery of the same projected fill must keep the new confirmation.
            await fill(0.5, 0.8, 0.2)
            assert await store.notification_total_fee(trade.id) == pytest.approx(0.9)
            assert (await store.cost_reconcile_snapshot()).pending == 0
        store.close()
        store = SqliteTradeStore(path)
        (restored,) = await store.get_trades()
        assert restored.current_amount == 0.8
        assert [order.amount for order in restored.orders] == [0.3, 0.5]
        assert restored.fees == pytest.approx(0.9)
        assert restored.funding_fee == (0.4 if funded else 0)
    finally:
        store.close()


@pytest.mark.parametrize("terminal_failure", [False, True])
async def test_nonterminal_fill_preserves_existing_cost_retry_and_failure_gates(
    tmp_path, terminal_failure
):
    at = datetime(2026, 10, 6, tzinfo=UTC)
    store = SqliteTradeStore(tmp_path / "trades.db")
    ledger = LivePositionLedger(store)
    try:

        async def fill(quantity, cumulative, terminal):
            await ledger.apply_fill(
                pair="BTC/USDT:USDT",
                strategy_id="momentum",
                side=OrderSide.BUY,
                quantity=quantity,
                price=100,
                at=at,
                order_id="venue-order",
                client_order_id="managed",
                event_id=f"managed:{cumulative}",
                cumulative_filled_quantity=cumulative,
                terminal=terminal,
            )

        await fill(0.3, 0.3, True)
        (job,) = await store.claim_due_commission_jobs(
            now=at, scheduled_before=at, limit=10, lease=timedelta(minutes=1)
        )
        await store.defer_commission_reconcile(
            job,
            next_attempt_at=at + timedelta(minutes=15),
            error="rate limited",
            terminal=terminal_failure,
        )
        await fill(0.5, 0.8, False)
        assert (
            await store.claim_due_commission_jobs(
                now=at + timedelta(minutes=1),
                scheduled_before=at + timedelta(minutes=1),
                limit=10,
                lease=timedelta(minutes=1),
            )
            == ()
        )
        due = await store.claim_due_commission_jobs(
            now=at + timedelta(minutes=15),
            scheduled_before=at + timedelta(minutes=15),
            limit=10,
            lease=timedelta(minutes=1),
        )
        assert len(due) == (0 if terminal_failure else 1)
    finally:
        store.close()


class FallbackFundingLedger(FundingLedger):
    async def get_account_funding_fee_events(
        self, start_date: datetime, end_date: datetime
    ) -> list[ObservedCostEvent]:
        self.funding_requests.append((start_date, end_date))
        raise NotImplementedError


class RefusingFundingLedger(FundingLedger):
    async def get_account_funding_fee_events(
        self, start_date: datetime, end_date: datetime
    ) -> list[ObservedCostEvent]:
        self.funding_requests.append((start_date, end_date))
        raise BinanceAPIError(-1003, "private venue message", status=429)


class UnsupportedFundingLedger(FallbackFundingLedger):
    async def get_funding_fee_events(
        self, symbol: str, start_date: datetime, end_date: datetime
    ) -> list[ObservedCostEvent]:
        self.pair_requests.append(symbol)
        raise NotImplementedError


async def _one_terminal_fill(store: SqliteTradeStore, *, at: datetime) -> None:
    ledger = LivePositionLedger(store)
    await ledger.apply_fill(
        pair="BTC/USDT:USDT",
        strategy_id="momentum",
        side=OrderSide.BUY,
        quantity=1.0,
        price=100.0,
        at=at,
        order_id="venue-order-1",
        client_order_id="managed-order-1",
        event_id="managed-order-1:fill",
        cumulative_filled_quantity=1.0,
        terminal=True,
    )


async def test_terminal_fill_reconcile_intent_survives_restart_and_publishes_actual_fee(
    tmp_path,
) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    filled_at = datetime(2026, 8, 29, 3, 0, tzinfo=UTC)
    recorder = RuntimeObservationRecorder(run_id="cost-tracer")
    await recorder.started(at=filled_at, orders_enabled=False, heartbeat_interval_seconds=30)

    path = runtime / "trades.db"
    first_store = SqliteTradeStore(path)
    position_ledger = LivePositionLedger(first_store)
    trade = await position_ledger.apply_fill(
        pair="BTC/USDT:USDT",
        strategy_id="momentum",
        side=OrderSide.BUY,
        quantity=1.0,
        price=100.0,
        at=filled_at,
        order_id="venue-order-1",
        client_order_id="managed-order-1",
        fees=7.0,
        event_id="managed-order-1:fill",
        cumulative_filled_quantity=1.0,
        terminal=True,
    )
    assert trade is not None
    first_store.close()
    await recorder.running(at=filled_at)

    pending = await _observations(runtime, recorder).snapshot(captured_at=filled_at)
    pending_fee = pending.strategies.value[0].trades[0].actual_fee  # type: ignore[index,union-attr]
    assert pending_fee.availability is Availability.UNKNOWN
    assert pending_fee.reason is AvailabilityReason.COST_RECONCILE_PENDING
    assert pending.evidence.value is not None
    assert pending.evidence.value.costs.value is not None
    assert pending.evidence.value.costs.value.pending == 1

    exchange = ExecutionLedger()
    reopened = SqliteTradeStore(path)
    costs = LiveCostLedger(reopened, exchange, commission_delay=timedelta(seconds=5))

    assert await costs.reconcile_due_commissions(now=filled_at + timedelta(seconds=4)) == 0
    assert exchange.requests == []
    assert await costs.reconcile_due_commissions(now=filled_at + timedelta(seconds=5)) == 1
    assert exchange.requests == [("BTC/USDT:USDT", "venue-order-1")]

    # Replaying the worker and saving the stale stream projection neither double-counts
    # execution ids nor overwrites the authoritative ledger projection.
    assert await costs.reconcile_due_commissions(now=filled_at + timedelta(minutes=1)) == 0
    await reopened.save_trade(trade)
    reopened.close()

    reconciled = await _observations(runtime, recorder).snapshot(
        captured_at=filled_at + timedelta(minutes=1)
    )
    actual_fee = reconciled.strategies.value[0].trades[0].actual_fee  # type: ignore[index,union-attr]
    assert actual_fee.availability is Availability.AVAILABLE
    assert actual_fee.reason is None
    assert actual_fee.value == 0.5
    assert reconciled.evidence.value is not None
    assert reconciled.evidence.value.costs.value is not None
    assert reconciled.evidence.value.costs.value.pending == 0
    assert reconciled.evidence.value.costs.value.last_success_at == filled_at + timedelta(seconds=5)


async def test_rate_limit_refusal_defers_low_priority_commission_without_a_tight_retry(
    tmp_path,
) -> None:
    at = datetime(2026, 8, 29, 3, 0, tzinfo=UTC)
    store = SqliteTradeStore(tmp_path / "trades.db")
    await _one_terminal_fill(store, at=at)
    exchange = RefusingExecutionLedger()
    costs = LiveCostLedger(store, exchange, commission_delay=timedelta(seconds=5))

    assert await costs.reconcile_due_commissions(now=at + timedelta(seconds=5)) == 1
    assert await costs.reconcile_due_commissions(now=at + timedelta(minutes=14)) == 0
    assert exchange.requests == [("BTC/USDT:USDT", "venue-order-1")]
    assert await costs.reconcile_due_commissions(now=at + timedelta(minutes=15, seconds=5)) == 1
    assert len(exchange.requests) == 2
    stored_error = store._connection.execute(
        "SELECT last_error FROM commission_reconcile_jobs"
    ).fetchone()[0]
    assert stored_error == "BinanceAPIError(code=-1003,status=429)"
    assert "private venue message" not in stored_error
    store.close()


async def test_exchange_confirmed_zero_commission_is_available_not_unknown(tmp_path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    at = datetime(2026, 8, 29, 3, 0, tzinfo=UTC)
    recorder = RuntimeObservationRecorder(run_id="known-zero")
    await recorder.started(at=at, orders_enabled=False, heartbeat_interval_seconds=30)
    store = SqliteTradeStore(runtime / "trades.db")
    await _one_terminal_fill(store, at=at)
    costs = LiveCostLedger(store, ZeroExecutionLedger(), commission_delay=timedelta())

    assert await costs.reconcile_due_commissions(now=at) == 1
    await recorder.running(at=at)
    snapshot = await _observations(runtime, recorder).snapshot(captured_at=at)
    fee = snapshot.strategies.value[0].trades[0].actual_fee  # type: ignore[index,union-attr]
    assert fee.availability is Availability.AVAILABLE
    assert fee.value == 0.0
    store.close()


async def test_repeated_terminal_fills_for_one_order_coalesce_to_one_job(tmp_path) -> None:
    at = datetime(2026, 8, 29, 3, 0, tzinfo=UTC)
    store = SqliteTradeStore(tmp_path / "trades.db")
    ledger = LivePositionLedger(store)
    for sequence, cumulative in ((1, 0.4), (2, 1.0)):
        await ledger.apply_fill(
            pair="BTC/USDT:USDT",
            strategy_id="momentum",
            side=OrderSide.BUY,
            quantity=0.4 if sequence == 1 else 0.6,
            price=100.0,
            at=at,
            order_id="venue-order-1",
            client_order_id="managed-order-1",
            event_id=f"managed-order-1:{sequence}",
            cumulative_filled_quantity=cumulative,
            terminal=True,
        )

    assert (
        store._connection.execute("SELECT COUNT(*) FROM commission_reconcile_jobs").fetchone()[0]
        == 1
    )
    exchange = ExecutionLedger()
    costs = LiveCostLedger(store, exchange, commission_delay=timedelta())
    assert await costs.reconcile_due_commissions(now=at) == 1
    assert exchange.requests == [("BTC/USDT:USDT", "venue-order-1")]
    store.close()


async def test_funding_is_one_account_single_flight_and_needs_durable_zero_residual(
    tmp_path,
) -> None:
    import asyncio

    at = datetime(2026, 8, 29, 8, 0, tzinfo=UTC)
    store = SqliteTradeStore(tmp_path / "trades.db")
    await _one_terminal_fill(store, at=at)
    await store.record_position_residual(symbol="BTC/USDT:USDT", observed_at=at, residual=0.0)
    exchange = FundingLedger(at)
    costs = LiveCostLedger(
        store,
        exchange,
        symbols=("BTC/USDT:USDT", "ETH/USDT:USDT"),
    )

    assert await asyncio.gather(
        costs.reconcile_funding(now=at),
        costs.reconcile_funding(now=at),
    ) == [1, 0]
    assert len(exchange.funding_requests) == 1
    assert exchange.pair_requests == []
    (trade,) = await store.get_trades()
    assert trade.funding_fee == 0.8
    status = await store.cost_reconcile_snapshot()
    assert status.orphan == 0
    assert status.last_success_at == at
    store.close()


async def test_funding_without_residual_evidence_stays_an_account_orphan(tmp_path) -> None:
    at = datetime(2026, 8, 29, 8, 0, tzinfo=UTC)
    store = SqliteTradeStore(tmp_path / "trades.db")
    await _one_terminal_fill(store, at=at)
    exchange = FundingLedger(at)
    costs = LiveCostLedger(store, exchange, symbols=("BTC/USDT:USDT",))

    assert await costs.reconcile_funding(now=at) == 1
    (trade,) = await store.get_trades()
    assert trade.funding_fee == 0.0
    status = await store.cost_reconcile_snapshot()
    assert status.orphan == 1
    row = store._connection.execute(
        "SELECT trade_id, attribution_status FROM cost_ledger WHERE event_id = 'funding-1'"
    ).fetchone()
    assert row["trade_id"] is None
    assert row["attribution_status"] == "orphan"
    store.close()


async def test_funding_uses_per_pair_fanout_only_when_account_query_is_unsupported(
    tmp_path,
) -> None:
    at = datetime(2026, 8, 29, 8, 0, tzinfo=UTC)
    store = SqliteTradeStore(tmp_path / "trades.db")
    exchange = FallbackFundingLedger(at)
    costs = LiveCostLedger(
        store,
        exchange,
        symbols=("BTC/USDT:USDT", "ETH/USDT:USDT"),
    )

    assert await costs.reconcile_funding(now=at) == 3
    assert len(exchange.funding_requests) == 1
    assert exchange.pair_requests == ["BTC/USDT:USDT", "ETH/USDT:USDT"]
    store.close()


async def test_funding_rate_limit_defers_the_single_account_query_for_fifteen_minutes(
    tmp_path,
) -> None:
    at = datetime(2026, 8, 29, 8, 0, tzinfo=UTC)
    store = SqliteTradeStore(tmp_path / "trades.db")
    exchange = RefusingFundingLedger(at)
    costs = LiveCostLedger(store, exchange, symbols=("BTC/USDT:USDT",))

    assert await costs.reconcile_funding(now=at) == 1
    assert await costs.reconcile_funding(now=at + timedelta(minutes=14)) == 0
    assert len(exchange.funding_requests) == 1
    assert await costs.reconcile_funding(now=at + timedelta(minutes=15)) == 1
    assert len(exchange.funding_requests) == 2
    store.close()


async def test_connector_without_any_funding_history_is_durably_unavailable(tmp_path) -> None:
    at = datetime(2026, 8, 29, 8, 0, tzinfo=UTC)
    store = SqliteTradeStore(tmp_path / "trades.db")
    exchange = UnsupportedFundingLedger(at)
    costs = LiveCostLedger(store, exchange, symbols=("BTC/USDT:USDT",))

    assert await costs.reconcile_funding(now=at) == 2
    assert await costs.reconcile_funding(now=at + timedelta(days=1)) == 0
    status = await store.cost_reconcile_snapshot()
    assert status.unavailable == 1
    store.close()


async def test_backfill_is_paced_dry_run_by_default_and_apply_uses_a_backup(tmp_path) -> None:
    at = datetime(2026, 8, 20, 8, 0, tzinfo=UTC)
    end = at + timedelta(days=10)
    database = tmp_path / "trades.db"
    store = SqliteTradeStore(database)
    await _one_terminal_fill(store, at=at)
    await store.record_position_residual(symbol="BTC/USDT:USDT", observed_at=at, residual=0.0)
    exchange = BackfillLedger(at)
    sleeps: list[float] = []

    async def record_sleep(delay: float) -> None:
        sleeps.append(delay)

    dry_run = await run_cost_backfill(
        exchange,
        store,
        database=database,
        start=at,
        end=end,
        request_delay=0.25,
        sleep=record_sleep,
    )

    assert not dry_run.applied
    assert dry_run.requests == 4  # two commission windows + two account funding windows
    assert sleeps == [0.25] * 4
    assert store._connection.execute("SELECT COUNT(*) FROM cost_ledger").fetchone()[0] == 0

    backup = backup_sqlite(database, at=end)
    applied = await run_cost_backfill(
        exchange,
        store,
        database=database,
        start=at,
        end=end,
        apply=True,
        request_delay=0,
        backup=backup,
    )

    assert applied.applied
    assert applied.backup == backup
    assert backup.is_file()
    (trade,) = await store.get_trades()
    assert trade.fees == 0.5
    assert trade.funding_fee == 0.8
    store.close()


async def test_binance_backfill_uses_the_official_three_calendar_month_floor(tmp_path) -> None:
    start = datetime(2026, 5, 1, 8, 0, tzinfo=UTC)
    end = datetime(2026, 8, 31, 8, 0, tzinfo=UTC)
    database = tmp_path / "trades.db"
    store = SqliteTradeStore(database)
    await _one_terminal_fill(store, at=start)
    exchange = BackfillLedger(start)

    summary = await run_cost_backfill(
        exchange,
        store,
        database=database,
        start=start,
        end=end,
        request_delay=0,
    )

    expected_floor = datetime(2026, 5, 31, 8, 0, tzinfo=UTC)
    assert summary.unavailable_commission_ranges == (("BTC/USDT:USDT", start, expected_floor),)
    assert summary.unavailable_funding_range == (start, expected_floor)
    assert expected_floor.isoformat() in exchange.requests[0][1]
    assert exchange.funding_requests[0][0] == expected_floor
    store.close()


async def test_backfill_does_not_complete_a_pending_order_after_the_requested_end(tmp_path) -> None:
    start = datetime(2026, 8, 1, 8, 0, tzinfo=UTC)
    end = start + timedelta(days=7)
    database = tmp_path / "trades.db"
    store = SqliteTradeStore(database)
    await _one_terminal_fill(store, at=start)
    ledger = LivePositionLedger(store)
    await ledger.apply_fill(
        pair="BTC/USDT:USDT",
        strategy_id="later",
        side=OrderSide.BUY,
        quantity=1.0,
        price=100.0,
        at=end + timedelta(days=1),
        order_id="venue-order-later",
        client_order_id="managed-order-later",
        event_id="managed-order-later:fill",
        cumulative_filled_quantity=1.0,
        terminal=True,
    )
    backup = backup_sqlite(database, at=end)

    await run_cost_backfill(
        BackfillLedger(start),
        store,
        database=database,
        start=start,
        end=end,
        apply=True,
        request_delay=0,
        backup=backup,
    )

    status = store._connection.execute(
        "SELECT status FROM commission_reconcile_jobs WHERE venue_order_id = 'venue-order-later'"
    ).fetchone()[0]
    assert status == "pending"
    store.close()


async def test_empty_execution_history_remains_unknown_and_retries(tmp_path):
    class EmptyLedger(ExecutionLedger):
        async def get_executions(self, symbol, order_id):
            return []

    at = datetime(2026, 10, 3, tzinfo=UTC)
    store = SqliteTradeStore(tmp_path / "trades.db")
    try:
        await _one_terminal_fill(store, at=at)
        costs = LiveCostLedger(
            store, EmptyLedger(), commission_delay=timedelta(), jitter=lambda _: 0
        )
        await costs.reconcile_due_commissions(now=at)
        snapshot = await store.cost_reconcile_snapshot()
        assert snapshot.pending == 1
        assert await store.notification_order_fee(1, "BTC/USDT:USDT", "venue-order-1") is None
    finally:
        store.close()


async def test_late_fill_reopens_previously_confirmed_commission(tmp_path):
    class LateLedger(ExecutionLedger):
        complete = False

        async def get_executions(self, symbol, order_id):
            rows = await super().get_executions(symbol, order_id)
            return rows if self.complete else rows[:1]

    at = datetime(2026, 10, 3, tzinfo=UTC)
    store = SqliteTradeStore(tmp_path / "trades.db")
    ledger = LivePositionLedger(store)
    exchange = LateLedger()
    costs = LiveCostLedger(store, exchange, commission_delay=timedelta())
    try:

        async def apply(quantity, cumulative, event_id):
            await ledger.apply_fill(
                pair="BTC/USDT:USDT",
                strategy_id="momentum",
                side=OrderSide.BUY,
                quantity=quantity,
                price=100,
                at=at,
                order_id="venue-order-1",
                client_order_id="managed-order-1",
                event_id=event_id,
                cumulative_filled_quantity=cumulative,
                terminal=True,
            )

        await apply(0.4, 0.4, "first")
        await costs.reconcile_due_commissions(now=at)
        assert await store.notification_order_fee(1, "BTC/USDT:USDT", "venue-order-1") == 0.2
        await apply(0.6, 1.0, "late")
        assert await store.notification_order_fee(1, "BTC/USDT:USDT", "venue-order-1") is None
        exchange.complete = True
        await costs.reconcile_due_commissions(now=at)
        assert await store.notification_order_fee(1, "BTC/USDT:USDT", "venue-order-1") == 0.5
    finally:
        store.close()


async def test_late_fill_between_coverage_read_and_completion_keeps_reconciliation_pending(
    tmp_path,
):
    class PartialHistory(ExecutionLedger):
        complete = False

        async def get_executions(self, symbol, order_id):
            rows = await super().get_executions(symbol, order_id)
            return rows if self.complete else rows[:1]

    at = datetime(2026, 10, 3, tzinfo=UTC)
    store = SqliteTradeStore(tmp_path / "trades.db")
    ledger = LivePositionLedger(store)
    exchange = PartialHistory()
    costs = LiveCostLedger(store, exchange, commission_delay=timedelta())
    try:

        async def apply(quantity, cumulative, event_id):
            await ledger.apply_fill(
                pair="BTC/USDT:USDT",
                strategy_id="momentum",
                side=OrderSide.BUY,
                quantity=quantity,
                price=100,
                at=at,
                order_id="venue-order-1",
                client_order_id="managed-order-1",
                event_id=event_id,
                cumulative_filled_quantity=cumulative,
                terminal=True,
            )

        await apply(0.4, 0.4, "first")
        read = store.commission_expected_quantity

        async def read_then_deliver_late_fill(job):
            expected = await read(job)
            await apply(0.6, 1.0, "late")
            return expected

        store.commission_expected_quantity = read_then_deliver_late_fill
        await costs.reconcile_due_commissions(now=at)
        assert (await store.cost_reconcile_snapshot()).pending == 1
        assert await store.notification_order_fee(1, "BTC/USDT:USDT", "venue-order-1") is None
        store.commission_expected_quantity = read
        exchange.complete = True
        await costs.reconcile_due_commissions(now=at)
        assert await store.notification_order_fee(1, "BTC/USDT:USDT", "venue-order-1") == 0.5
    finally:
        store.close()


async def test_a_venue_that_spells_the_symbol_its_own_way_still_confirms_the_fees(tmp_path):
    """2026-10-05: 두 운영 봇의 모든 체결 알림이 "수수료 미확인"이었다.

    거래소 체결 내역은 `BTCUSDT`처럼 자기 표기로 심볼을 돌려준다. 그 표기 그대로
    원장에 들어간 수수료 행을 알림 조회가 내부 심볼(`BTC/USDT:USDT`)로 찾아
    재조회는 성공했는데 수수료는 영원히 모르는 채였다.
    """

    from dataclasses import replace

    class VenueSpelling(ExecutionLedger):
        async def get_executions(self, symbol, order_id):
            rows = await super().get_executions(symbol, order_id)
            return [replace(row, symbol=symbol.split(":")[0].replace("/", "")) for row in rows]

    at = datetime(2026, 10, 3, tzinfo=UTC)
    store = SqliteTradeStore(tmp_path / "trades.db")
    ledger = LivePositionLedger(store)
    costs = LiveCostLedger(store, VenueSpelling(), commission_delay=timedelta())
    try:
        await ledger.apply_fill(
            pair="BTC/USDT:USDT",
            strategy_id="momentum",
            side=OrderSide.BUY,
            quantity=1.0,
            price=100,
            at=at,
            order_id="venue-order-1",
            client_order_id="managed-order-1",
            event_id="entry",
            cumulative_filled_quantity=1.0,
            terminal=True,
        )
        await costs.reconcile_due_commissions(now=at)

        assert await store.notification_order_fee(1, "BTC/USDT:USDT", "venue-order-1") == 0.5
        assert await store.notification_total_fee(1) == 0.5
        rows = await store._read("SELECT DISTINCT symbol FROM cost_ledger", ())
        assert [row["symbol"] for row in rows] == ["BTC/USDT:USDT"]
        # Rows already written in the venue's spelling are read all the same,
        # without rewriting a running bot's ledger.
        await store._write("UPDATE cost_ledger SET symbol = 'BTCUSDT'", ())
        assert await store.notification_order_fee(1, "BTC/USDT:USDT", "venue-order-1") == 0.5
        assert await store.notification_total_fee(1) == 0.5
    finally:
        store.close()


async def test_a_cash_account_records_its_empty_funding_ledger_without_asking_the_venue(
    tmp_path,
) -> None:
    """No funding exists to collect, so the ledger is complete rather than unknown."""

    from ohlryn.application.live.observation import Availability
    from ohlryn.application.live.performance import read_funding_availability

    at = datetime(2026, 8, 29, 8, 0, tzinfo=UTC)
    store = SqliteTradeStore(tmp_path / "trades.db")
    await _one_terminal_fill(store, at=at)
    exchange = UnsupportedFundingLedger(at)
    costs = LiveCostLedger(store, exchange, symbols=("BTC/USDT:USDT",), funding=False)

    assert await costs.reconcile_funding(now=at) == 0
    assert exchange.funding_requests == [] and exchange.pair_requests == []
    (trade,) = await store.get_trades()
    assert trade.funding_fee == 0.0
    status = await store.cost_reconcile_snapshot()
    assert status.unavailable == 0 and status.last_success_at == at
    availability = read_funding_availability(tmp_path / "trades.db").availability
    assert availability is Availability.AVAILABLE
    store.close()

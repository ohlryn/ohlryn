"""Bounded history reads survive audits and process restarts without re-fetching pages."""

from collections import Counter
from datetime import timedelta

import pytest
from _control_fixtures import NOW
from _live_fixtures import FakeResponse, client_with, error

from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.live.errors import HistoryReadDeferred
from ohlryn.live.exchange.binance._rest import BinanceAPIError
from ohlryn.live.trace import TraceStage, trace_run, trace_span

SYMBOL = "BTC/USDT:USDT"


@pytest.fixture(autouse=True)
def fixed_budget_clock(monkeypatch):
    monkeypatch.setattr(
        "ohlryn.live.exchange.binance._rest._VenueClock.time", lambda _: NOW.timestamp()
    )


async def test_history_pages_resume_after_restart_without_repeating_successful_reads(tmp_path):
    path = tmp_path / "history.db"
    store = SqliteTradeStore(path)
    requests = []
    completed = None
    try:
        for _batch in range(12):
            client, session = client_with(*[FakeResponse([]) for _ in range(2)])
            client._history_budget.cycle_weight = 10
            client.begin_account_order_history_batch()
            try:
                completed = await client.get_account_order_history_resumable(
                    "BTC/USDT:USDT", NOW - timedelta(days=1), NOW, store
                )
            except HistoryReadDeferred:
                pass
            requests.extend(session.requests)
            store.close()
            store = SqliteTradeStore(path)
            if completed is not None:
                break
        assert completed is not None
        assert len(requests) == 15  # trades + ordinary + 13 algo windows
        identities = [
            (
                r["url"],
                str(
                    {
                        k: v
                        for k, v in r["params"].items()
                        if k not in {"timestamp", "signature", "recvWindow"}
                    }
                ),
            )
            for r in requests
        ]
        assert len(set(identities)) == 15
        assert completed.collected_until == NOW
    finally:
        store.close()


async def test_committed_empty_parent_cache_survives_restart_without_ninety_day_rescan(tmp_path):
    store = SqliteTradeStore(tmp_path / "history.db")
    try:
        first, _ = client_with(*[[] for _ in range(15)])
        await first.get_account_order_history_resumable(SYMBOL, NOW - timedelta(days=1), NOW, store)
        await first.commit_account_order_history(SYMBOL, store)
        assert await store.get_kv_by_prefix("binance_history_v1:") == {}
        restarted, session = client_with([], [], [])
        end = NOW + timedelta(minutes=1)
        await restarted.get_account_order_history_resumable(SYMBOL, NOW, end, store)
        assert len(session.requests) == 3
        assert session.params_at(2)["startTime"] == int(NOW.timestamp() * 1000)
    finally:
        store.close()


async def test_durable_minute_budget_does_not_reset_with_client_or_batch(tmp_path):
    store = SqliteTradeStore(tmp_path / "history.db")
    try:
        for _ in range(2):
            client, session = client_with([])
            client._history_budget.minute_weight = 5
            client.begin_account_order_history_batch()
            with pytest.raises(HistoryReadDeferred, match="minute_budget"):
                await client.get_account_order_history_resumable(
                    SYMBOL, NOW - timedelta(days=1), NOW, store
                )
            assert len(session.requests) == (1 if _ == 0 else 0)
    finally:
        store.close()


async def test_high_shared_ip_weight_yields_but_normal_reads_remain_available(tmp_path):
    store = SqliteTradeStore(tmp_path / "history.db")
    client, session = client_with([], [])
    try:
        client._record_rate_limit_headers(
            {"X-MBX-USED-WEIGHT-1M": "1439"}, sent_at=client._history_admission.now()
        )
        with pytest.raises(HistoryReadDeferred, match="ip_weight"):
            await client.get_account_order_history_resumable(SYMBOL, NOW, NOW, store)
        assert not session.requests
        await client._request_async("GET", "/fapi/v1/order", params={"orderId": 42}, signed=True)
        assert len(session.requests) == 1
    finally:
        store.close()


async def test_validation_refusal_keeps_pages_and_backs_off_across_restart(tmp_path):
    store = SqliteTradeStore(tmp_path / "history.db")
    try:
        first, session = client_with(
            [], FakeResponse({"code": -1106, "msg": "refused"}, status=400)
        )
        with pytest.raises(HistoryReadDeferred, match="validation_refused:-1106"):
            await first.get_account_order_history_resumable(SYMBOL, NOW, NOW, store)
        assert len(session.requests) == 2
        second, session = client_with()
        with pytest.raises(HistoryReadDeferred, match="validation_cooldown"):
            await second.get_account_order_history_resumable(SYMBOL, NOW, NOW, store)
        assert not session.requests
        state = await store.get_kv("binance_history_v1:BTCUSDT:state")
        await store.set_kv("binance_history_v1:BTCUSDT:state", {**state, "retry_after": 0})
        second.async_session._responses.extend(FakeResponse([]) for _ in range(14))
        await second.get_account_order_history_resumable(SYMBOL, NOW, NOW, store)
        assert len(session.requests) == 14  # successful userTrades page was preserved
    finally:
        store.close()


async def test_network_wait_yields_without_transport_retries_or_sleep(tmp_path):
    import asyncio

    class SlowResponse(FakeResponse):
        async def read(self):
            await asyncio.sleep(60)

    store = SqliteTradeStore(tmp_path / "history.db")
    client, session = client_with(SlowResponse([]))
    client._history_budget.network_seconds = 0.001
    try:
        with pytest.raises(HistoryReadDeferred, match="network_deferred"):
            await client.get_account_order_history_resumable(SYMBOL, NOW, NOW, store)
        assert len(session.requests) == 1
        assert await store.get_kv("binance_history_v1:BTCUSDT:state") is not None
    finally:
        store.close()


async def test_pending_old_order_is_refreshed_after_the_read_cursor_moves_on(tmp_path):
    from _live_fixtures import order_row, user_trade

    at = int((NOW - timedelta(hours=2)).timestamp() * 1000)
    store = SqliteTradeStore(tmp_path / "history.db")
    try:
        await store.set_kv("binance_history_parents_v1:BTCUSDT", {})
        client, session = client_with(
            [],
            [],
            order_row(order_id="9", executed_qty=".5", updateTime=at),
            [],
            [user_trade(order_id="9", trade_id=42, time=at)],
        )
        history = await client.get_account_order_history_resumable(
            SYMBOL, NOW - timedelta(minutes=5), NOW, store, pending_order_ids=["9"]
        )
        assert session.params_at(2)["orderId"] == 9
        assert session.params_at(4)["orderId"] == 9
        assert history.executions[0].executed_at == NOW - timedelta(hours=2)
        assert history.executions[0].execution_id == "BTCUSDT:42"
    finally:
        store.close()


async def test_incomplete_execution_page_is_refetched_without_repeating_other_pages(tmp_path):
    from _live_fixtures import order_row, user_trade

    store = SqliteTradeStore(tmp_path / "history.db")
    at = int(NOW.timestamp() * 1000)
    try:
        await store.set_kv("binance_history_parents_v1:BTCUSDT", {})
        half = user_trade(order_id="9", trade_id=41, time=at)
        first, session = client_with(
            [half], [order_row(order_id="9", executed_qty="1")], [], [half]
        )
        with pytest.raises(HistoryReadDeferred, match="execution_incomplete"):
            await first.get_account_order_history_resumable(SYMBOL, NOW, NOW, store)
        assert len(session.requests) == 4
        complete, session = client_with([half, user_trade(order_id="9", trade_id=42, time=at)])
        history = await complete.get_account_order_history_resumable(SYMBOL, NOW, NOW, store)
        assert len(session.requests) == 1
        assert session.params_at(0)["orderId"] == 9
        assert len(history.executions) == 2
    finally:
        store.close()


async def test_malformed_successful_response_can_heal_after_cooldown(tmp_path):
    store = SqliteTradeStore(tmp_path / "history.db")
    key = "binance_history_v1:BTCUSDT:state"
    try:
        client, session = client_with([{"bad": "trade"}])
        with pytest.raises(HistoryReadDeferred, match="invalid_evidence"):
            await client.get_account_order_history_resumable(SYMBOL, NOW, NOW, store)
        assert len(session.requests) == 1
        assert await store.get_kv_by_prefix("binance_history_v1:BTCUSDT:page:") == {}
        healed, session = client_with(*[[] for _ in range(15)])
        with pytest.raises(HistoryReadDeferred, match="invalid_evidence"):
            await healed.get_account_order_history_resumable(SYMBOL, NOW, NOW, store)
        assert not session.requests
        state = await store.get_kv(key)
        await store.set_kv(key, {**state, "retry_after": 0})
        history = await healed.get_account_order_history_resumable(SYMBOL, NOW, NOW, store)
        assert history.orders == history.executions == ()
        assert len(session.requests) == 15
    finally:
        store.close()


async def test_default_weight_limits_are_shared_across_symbols_and_batches(tmp_path):
    store = SqliteTradeStore(tmp_path / "history.db")
    client, session = client_with(*[[] for _ in range(60)])
    symbols = ["BTC/USDT:USDT", "ETH/USDT:USDT", "ADA/USDT:USDT", "SOL/USDT:USDT"]
    try:
        for symbol in symbols[:2]:
            await client.get_account_order_history_resumable(symbol, NOW, NOW, store)
        with pytest.raises(HistoryReadDeferred, match="batch_budget"):
            await client.get_account_order_history_resumable(symbols[2], NOW, NOW, store)
        assert len(session.requests) == 40
        assert client._history_budget.used_weight == 200
        client.begin_account_order_history_batch()
        await client.get_account_order_history_resumable(symbols[2], NOW, NOW, store)
        with pytest.raises(HistoryReadDeferred, match="minute_budget"):
            await client.get_account_order_history_resumable(symbols[3], NOW, NOW, store)
        assert len(session.requests) == 48
        assert (await store.get_kv("binance_history_budget_v1"))["weight"] == 240
    finally:
        store.close()


@pytest.mark.parametrize("weight", [None, "1439"])
async def test_resumable_history_reports_the_same_reason_the_audit_counted(tmp_path, weight):
    store = SqliteTradeStore(tmp_path / "history.db")
    client, session = client_with(*[FakeResponse([]) for _ in range(40)])
    client._history_budget.minute_weight = 10_000
    if weight is not None:
        client._record_rate_limit_headers(
            {"X-MBX-USED-WEIGHT-1M": weight}, sent_at=client._history_admission.now()
        )
    client.begin_account_order_history_batch()
    caught = Counter()
    records = []
    try:
        with trace_run(records.append), trace_span(TraceStage.SCHEDULED_WORK) as audit:
            audit["ohlryn.scheduler.work"] = "account audit"
            for number in range(522):
                try:
                    await client.get_account_order_history_resumable(
                        f"S{number}/USDT:USDT", NOW - timedelta(days=1), NOW, store
                    )
                except HistoryReadDeferred as deferral:
                    caught[str(deferral)] += 1
    finally:
        store.close()
    reason = "batch_budget" if weight is None else "ip_weight"
    assert caught == {reason: 520 if weight is None else 522}
    assert records[-1]["attributes"][f"history.deferred.{reason}"] == caught[reason]
    assert len(session.requests) == (40 if weight is None else 0)


async def test_a_deferral_outside_the_account_audit_keeps_its_request_record(tmp_path):
    store = SqliteTradeStore(tmp_path / "history.db")
    client, _ = client_with()
    client._history_budget.cycle_requests = 0
    records = []
    try:
        with trace_run(records.append), trace_span(TraceStage.SCHEDULED_WORK) as work:
            work["ohlryn.scheduler.work"] = "stream reconnection"
            with pytest.raises(HistoryReadDeferred, match="batch_budget"):
                await client.get_account_order_history_resumable(SYMBOL, NOW, NOW, store)
    finally:
        store.close()
    request, parent = records
    assert request["outcome"] == "error"
    assert "history.deferred.batch_budget" not in parent["attributes"]


async def test_a_failed_send_inside_the_account_audit_keeps_its_request_record(tmp_path):
    store = SqliteTradeStore(tmp_path / "history.db")
    client, _ = client_with(error(-1000))
    records = []
    try:
        with trace_run(records.append), trace_span(TraceStage.SCHEDULED_WORK) as work:
            work["ohlryn.scheduler.work"] = "account audit"
            with pytest.raises(BinanceAPIError):
                await client.get_account_order_history_resumable(SYMBOL, NOW, NOW, store)
    finally:
        store.close()
    failed = [row["stage"] for row in records if row["outcome"] == "error"]
    assert failed == [TraceStage.EXCHANGE_WIRE, TraceStage.EXCHANGE_REQUEST]

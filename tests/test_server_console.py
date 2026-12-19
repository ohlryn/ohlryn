"""Existing UI DTOs read real canonical artifacts without opening a writer."""

import contextlib
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from ohlryn.application.live.observation import (
    RunCounters,
    RuntimeObservationReader,
    RuntimeObservationRecorder,
)
from ohlryn.application.live.persistence import FileExecutionRepository
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.live import ExecutionCheckpoint


def bot_document(root, workspace) -> dict:
    """One run's config document, written the way a deployment states it.

    Spelled out rather than produced by a translator: the subject here is what
    these routes answer for a configured run, and a builder standing between
    the test and the document would let a change in the builder decide what
    this is testing.
    """

    return {
        "schema_version": 1,
        "workspace": {"source": "external", "path": str(workspace)},
        "account": {
            "settlement_currency": "USDT",
            "initial_cash": 1000,
            "margin": {"policy": "cross", "max_leverage": 1.0, "short_enabled": True},
            "fx_conversion": None,
        },
        "venue": {
            "exchange": "binance",
            "market": "futures",
            "position_mode": "one-way",
            "testnet": False,
            "credentials": {"api_key_env": "FIXTURE_KEY", "secret_key_env": "FIXTURE_SECRET"},
        },
        "cost_model": {
            "commission": {"enabled": True, "model": "proportional", "rate": 0.0005},
            "slippage": {"enabled": True, "model": "proportional", "rate": 0.0002},
            "funding": {"enabled": True},
        },
        "execution_policy": {"event_order": "candle_event_order_v1"},
        "mark_policy": {"policy": "position_worst"},
        "liquidation_policy": {"maintenance_margin_rate": 0.01},
        "data": {"exchange": "binance"},
        "runtime": {"directory": str(root), "orders": "disabled"},
        "strategies": [
            {
                "id": "fixture",
                "class_name": "FixtureStrategy",
                "timeframe": "1h",
                "required_history_bars": 1000,
                "informative_timeframes": [],
                "live": {
                    "stop_loss": "local",
                    "take_profit": "local",
                    "entry_lead_seconds": 0.0,
                },
                "calendar": "always_open",
                "strategy_params": {},
                "capital_weight": 1.0,
                "instruments": ["BTC/USDT:USDT"],
            }
        ],
    }


@pytest_asyncio.fixture
async def runtime(tmp_path):
    now = datetime.now(UTC)
    root = tmp_path / "runtime"
    root.mkdir()
    path = tmp_path / "bot.json"
    path.write_text(json.dumps(bot_document(root, tmp_path)))
    await FileExecutionRepository(root / "checkpoint.json").save_checkpoint(
        ExecutionCheckpoint(1, now, (), (), (), 0)
    )
    SqliteTradeStore(root / "trades.db").close()
    recorder = RuntimeObservationRecorder()
    await recorder.started(
        at=now - timedelta(seconds=20), orders_enabled=False, heartbeat_interval_seconds=30
    )
    await recorder.running(at=now)
    await recorder.update_started(at=now)
    await recorder.update_completed(at=now, counters=RunCounters())
    await recorder.heartbeat(at=now, counters=RunCounters())
    # What the run is holding. The engine no longer writes these to the runtime
    # directory -- the reader stands beside the run instead of at a distance --
    # so a test that builds the surface has to stand where the run would.
    _SOURCES["recorder"] = recorder
    resting(root)
    _SOURCES["market"] = _UnstartedMarket()
    _SOURCES["analyzed_rows"] = None
    # Shared with every module that imports it, and not every case that sets
    # it puts it back: a run that has not completed a tick holds no document.
    _CURRENT["document"] = None
    return path, root, now


#: What the run would be holding. The `operator_reader` fixture fills it, and
#: `client_for` hands it to the router the way `run_ohlryn_bot` hands it the
#: live application's own current state.
_CURRENT: dict = {"document": None}

#: The same idea for the engine's own observation and market state, which the
#: run holds rather than writes. The `runtime` fixture fills these.
#:
#: `analyzed_rows` is the accessor the run answers a chart's window with. It is
#: not in the document: publishing every strategy's whole retained frame on
#: every tick is what it replaced, so a test that wants a chart drawn registers
#: the rows here rather than writing them into the snapshot.
_SOURCES: dict = {
    "observations": None,
    "market": None,
    "recorder": None,
    "analyzed_rows": None,
}


def rows_accessor(owned):
    """Stand where the run stands: slice on the request, refuse what is not ours.

    `owned` maps (strategy_id, instrument_id) to the analysed rows that run
    holds. Anything else answers `None` -- not this run's -- which is the
    signal a chart answers unavailable on.
    """

    def analyzed_rows(strategy_id, instrument_id, *, since=None, until=None, limit=0):
        rows = owned.get((strategy_id, instrument_id))
        if rows is None:
            return None
        if since is not None:
            rows = [row for row in rows if datetime.fromisoformat(row["date"]) >= since]
        if until is not None:
            rows = [row for row in rows if datetime.fromisoformat(row["date"]) < until]
        return rows[-limit:] if limit else rows

    return analyzed_rows


def observing(root) -> RuntimeObservationRecorder:
    """Put a fresh recorder behind the router, and hand it back to drive.

    These cases used to re-shape the run's state by writing `observation.json`
    and letting the router's file reader pick it up. The run holds that state
    now, so what they re-shape is which run the router is reading.
    """

    recorder = RuntimeObservationRecorder()
    _SOURCES["recorder"] = recorder
    resting(root)
    return recorder


def resting(root, *orders) -> None:
    """What the coordinator is holding, for a case that stages resting orders.

    Orders come from the coordinator now, not from the checkpoint it writes.
    The freshness is the same -- the checkpoint is written on every change --
    but a test that wants the router to see an order has to put it where the
    run keeps it.
    """

    _SOURCES["observations"] = RuntimeObservationReader(
        root, recorded=_SOURCES["recorder"].observation, orders=lambda: orders
    )


class _UnstartedMarket:
    """A run whose market capture has not happened yet."""

    def __init__(self):
        self.snapshot = None

    async def read(self):
        from ohlryn.application.live.monitoring import not_recorded
        from ohlryn.application.live.observation import Availability, ObservationValue

        if self.snapshot is None:
            return not_recorded()
        return ObservationValue(Availability.AVAILABLE, self.snapshot)


def path_of(runtime):
    """The bot config path the `runtime` fixture wrote, for a case that only needs it."""

    return runtime[0]


def registered_for(path, **overrides):
    """The run these routes answer for, as the deployment hands it over.

    One object rather than four arguments, so a case that wants to change one
    piece of the run says which piece.
    """

    from ohlryn.server.runtime import ServedRuntime

    fields = {
        "current": lambda: _CURRENT["document"],
        "analyzed_rows": _SOURCES["analyzed_rows"],
        **overrides,
    }
    return ServedRuntime(
        "fixture-runtime",
        # 설정 문서가 말하는 그 디렉터리다. 추측하면 픽스처가 옮겨질 때 조용히
        # 다른 곳을 가리킨다.
        json.loads(path.read_text())["runtime"]["directory"],
        fields.pop("observations", _SOURCES["observations"]),
        fields.pop("market", _SOURCES["market"]),
        **fields,
    )


def client_for(path, **kwargs):
    from ohlryn.server.console import create_router

    registered = kwargs.pop("registered", None) or registered_for(
        path,
        **{
            k: kwargs.pop(k)
            for k in ("current", "observations", "market", "analyzed_rows")
            if k in kwargs
        },
    )
    app = FastAPI()
    app.include_router(create_router(path, registered=registered, **kwargs))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_dashboard_uses_canonical_process_and_strategy_metadata(runtime):
    path, root, _ = runtime
    # SQLite read-only snapshots may update the WAL read-mark shared memory.
    files = ("checkpoint.json", "trades.db")
    before = {name: (root / name).read_bytes() for name in files}
    async with client_for(path) as client:
        response = await client.get("/api/v1/console/bots")
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["bots"][0]["pair"] == "BTC/USDT:USDT"
    assert result["bots"][0]["config_name"] == "fixture"
    assert result["bots"][0]["strategy_name"] == "FixtureStrategy"
    assert result["bots"][0]["timeframe"] == "1h"
    assert result["bots"][0]["is_running"] is True
    assert result["bots"][0]["current_price"] is None
    assert result["account_balance"] is None
    assert result["open_position_count"] == 0
    assert result["streams"] == []
    assert before == {name: (root / name).read_bytes() for name in files}


@pytest.mark.asyncio
async def test_dashboard_says_which_order_mode_the_process_runs_in(runtime):
    """paper 실행은 봇 목록에서 실계좌와 구분된다. 값은 문서가 아니라 프로세스에서 온다."""

    path, _, now = runtime
    async with client_for(path) as client:
        disabled = (await client.get("/api/v1/console/bots")).json()
    paper = RuntimeObservationRecorder()
    await paper.started(
        at=now - timedelta(seconds=20),
        orders_enabled=True,
        heartbeat_interval_seconds=30,
        order_mode="paper",
    )
    await paper.running(at=now)
    await paper.update_started(at=now)
    await paper.update_completed(at=now, counters=RunCounters())
    await paper.heartbeat(at=now, counters=RunCounters())
    _SOURCES["recorder"] = paper
    resting(path.parent / "runtime")
    async with client_for(path) as client:
        result = (await client.get("/api/v1/console/bots")).json()

    assert disabled["bots"][0]["order_mode"] == "disabled"
    assert result["bots"][0]["order_mode"] == "paper"


@pytest.mark.asyncio
async def test_dashboard_reports_positions_through_a_tick_rather_than_blanking(runtime):
    """틱이 도는 중에도 포지션이 보인다. 다만 지어낸 값이어서는 안 된다.

    예전에는 틱 중의 읽기가 관측 없음으로 돌아와 화면이 틱마다 비었다. ohlryn
    `#135` 가 그 규칙을 걷어냈다 — 그건 찢어진 읽기를 관측한 게 아니라 예측한
    것이었고, 밑의 artifact 들은 그 동안에도 각각 온전했다.

    그래서 이제 확인하는 것은 **값이 관측에서 나왔다는 것**이다. 포지션이 없으면
    0 이고, 그 0 은 관측이 0 이라고 말해서 0 이다 — 틱이 끝나도 답이 달라지지
    않는 것이 그 증거다.
    """

    path, root, now = runtime
    recorder = observing(root)
    await recorder.started(at=now, orders_enabled=False, heartbeat_interval_seconds=30)
    await recorder.running(at=now)
    await recorder.update_started(at=now)
    async with client_for(path) as client:
        response = await client.get("/api/v1/console/bots")
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["bots"][0]["is_running"] is True
        assert result["bots"][0]["position_side"] is None
        during = result["open_position_count"]
        assert during == 0
        await recorder.update_completed(at=now, counters=RunCounters())
        await recorder.heartbeat(at=now, counters=RunCounters())
        settled = (await client.get("/api/v1/console/bots")).json()
        # 틱이 끝났다고 답이 달라지지 않는다 — 둘 다 같은 관측을 읽었다.
        assert settled["open_position_count"] == during


def _candle(open_time, open_, high, low, close, volume):
    return {
        "open_time": open_time,
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
    }


async def publish_market(root, now, *, price_precision=None):
    from ohlryn.application.live.monitoring import RuntimeMonitorRecorder, StrategyMarketState
    from ohlryn.data import CandleFrame
    from ohlryn.live import AccountBalance

    class Market:
        balance_currency = "USDT"

        async def get_balance(self, *, retry_rate_limit=True):
            return {"USDT": AccountBalance(1020, 1000, 980, 20, 20)}

        async def get_current_price(self, symbol):
            return 110

        def get_price_precision(self, symbol):
            """자릿수를 말하지 않는 거래소가 기본값이다 -- 대부분의 fixture 가 그렇다."""

            return price_precision

        async def get_account_cash_flows(self, start, end):
            return []

    class Strategy:
        strategy_id = "fixture"

        def monitor_market_state(self):
            return StrategyMarketState(
                "fixture",
                "1h",
                1,
                (
                    CandleFrame(
                        "BTC/USDT:USDT",
                        timedelta(hours=1),
                        [
                            _candle(now - timedelta(hours=2), 99, 102, 98, 100, 7),
                            _candle(now - timedelta(hours=1), 100, 112, 99, 110, 9),
                        ],
                    ),
                ),
            )

    store = SqliteTradeStore(root / "trades.db")
    try:
        recorder = RuntimeMonitorRecorder(store)
        await recorder.capture(at=now, market=Market(), strategies=[Strategy()])
        _SOURCES["market"].snapshot = (await recorder.read()).value
    finally:
        store.close()


@pytest.mark.asyncio
async def test_candles_come_only_from_the_runs_analysis_and_say_so_when_there_is_none(runtime):
    """차트는 run 이 분석한 행만 그린다. 없으면 없다고 503 으로 답한다.

    예전에는 분석이 없을 때 모니터가 들고 있던 정본 캔들 사본으로 떨어졌다.
    그 사본은 분석과 같은 종목 집합으로 만들어졌으니 분석이 없는 종목에는 사본도
    없었다 -- 매 tick 527 페어 x 500 봉을 들고 있던 이유가 그림 하나 없는 경로였다.
    """

    path, root, now = runtime
    async with client_for(path) as client:
        absent = await client.get("/api/v1/console/BTC%2FUSDT%3AUSDT/candles")
        assert absent.status_code == 503
        assert absent.json()["detail"]["availability"] == "unavailable"
        await publish_market(root, now)
        candles = await client.get(
            "/api/v1/console/BTC%2FUSDT%3AUSDT/candles?limit=1&config=fixture"
        )
        assert candles.status_code == 503, candles.text
        assert candles.json()["detail"] == {
            "availability": "unavailable",
            "section": "candles",
            "reason": "instrument-not-analysed",
        }
        balance = await client.get("/api/v1/console/balance")
        assert balance.json()["wallet_balance"] == 1000
        unknown = await client.get("/api/v1/console/ETHUSDT/candles")
        assert unknown.status_code == 404
        assert (await client.get("/api/v1/console/BTCUSDT/candles?limit=-1")).status_code == 422
        assert (await client.get("/api/v1/console/BTCUSDT/candles?limit=5001")).status_code == 422


@pytest.mark.asyncio
async def test_the_venue_says_what_amounts_are_counted_in_and_whether_there_is_margin(runtime):
    """금액 단위는 잔고를 한 번 읽은 뒤부터 알고, 현금 계좌는 문서가 말한다."""

    path, root, now = runtime
    async with client_for(path) as client:
        before = await client.get("/api/v1/console/venue")
        await publish_market(root, now)
        after = await client.get("/api/v1/console/venue")
        balance = await client.get("/api/v1/console/balance")

    assert before.json() == {"currency": None, "cash_account": False}
    assert after.json() == {"currency": "USDT", "cash_account": False}
    assert balance.json()["currency"] == "USDT"

    document = json.loads(path.read_text())
    document["account"]["margin"] = {"policy": "cash", "max_leverage": 1.0, "short_enabled": False}
    path.write_text(json.dumps(document))
    async with client_for(path) as client:
        cash = await client.get("/api/v1/console/venue")

    assert cash.json() == {"currency": "USDT", "cash_account": True}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "client_order_id", ["fixture:BTC_USDT_USDT:g:2:L:95", "ohg_0123456789abcdef0123456789abcdef"]
)
async def test_pending_grid_order_keeps_ids_remaining_quantity_and_strategy_scope(
    runtime, client_order_id
):
    from ohlryn.live import ExecutionOrderRole, ExecutionOrderSnapshot, ExecutionStatus, OrderSide
    from ohlryn.models.trade import OrderType

    path, root, now = runtime
    order = ExecutionOrderSnapshot(
        client_order_id=client_order_id,
        order_id="venue-limit",
        symbol="BTC/USDT:USDT",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        amount=3,
        price=95,
        reduce_only=False,
        role=ExecutionOrderRole.PRIMARY,
        strategy_id="fixture",
        status=ExecutionStatus.PARTIALLY_FILLED,
        cumulative_filled_quantity=1,
        cumulative_filled_quote=95,
        average_fill_price=95,
        created_at=now,
        updated_at=now,
        deadline=now + timedelta(hours=1),
        cancel_requested_at=None,
        last_fill_at=now,
        event_sequence=2,
        tag="2:L:95",
    )
    await FileExecutionRepository(root / "checkpoint.json").save_checkpoint(
        ExecutionCheckpoint(2, now, (order,), (), (), 0)
    )
    resting(root, order)
    async with client_for(path) as client:
        response = await client.get("/api/v1/console/grid_orders")
        assert response.status_code == 200, response.text
        assert response.json()[0]["order_id"] == "venue-limit"
        assert response.json()[0]["amount"] == 2
        assert response.json()[0]["level"] == 2
        detail = await client.get("/api/v1/console/BTCUSDT/detail?config=fixture")
        assert detail.status_code == 200, detail.text
        assert detail.json()["active_orders"][0]["client_order_id"] == order.client_order_id
        # A run serving no manual market cannot say, and the detail still answers.
        assert detail.json()["leverage_binding"] is None
        assert detail.json()["active_orders"][0]["status"] == "PARTIALLY_FILLED"
        assert (
            await client.get("/api/v1/console/BTCUSDT/detail?config=not-owner")
        ).status_code == 404


async def fill_trade(root, now, *, close=False, reconcile=True, reconcile_funding=True):
    from ohlryn.application.live.position_ledger import LivePositionLedger
    from ohlryn.live import OrderSide

    store = SqliteTradeStore(root / "trades.db")
    try:
        ledger = LivePositionLedger(store)
        await ledger.apply_fill(
            pair="BTC/USDT:USDT",
            strategy_id="fixture",
            side=OrderSide.BUY,
            quantity=2,
            price=100,
            at=now - timedelta(hours=2),
            order_id="entry",
            client_order_id="entry-client",
            event_id="entry-event",
            leverage=10,
            cumulative_filled_quantity=2,
            terminal=True,
        )
        if close:
            await ledger.apply_fill(
                pair="BTC/USDT:USDT",
                strategy_id="fixture",
                side=OrderSide.SELL,
                quantity=2,
                price=110,
                at=now - timedelta(hours=1),
                order_id="exit",
                client_order_id="exit-client",
                event_id="exit-event",
                leverage=10,
                cumulative_filled_quantity=2,
                terminal=True,
            )
        if reconcile:
            jobs = await store.claim_due_commission_jobs(
                now=now, scheduled_before=now, limit=10, lease=timedelta(minutes=1)
            )
            for job in jobs:
                await store.complete_commission_reconcile(
                    job, exchange="fixture", events=[], observed_at=now
                )
        if reconcile_funding:
            await store.set_reconcile_state(
                "funding:fixture:account",
                status="succeeded",
                updated_at=now,
                cursor_at=now,
                last_success_at=now,
            )
    finally:
        store.close()


@pytest.mark.asyncio
async def test_position_and_trade_details_use_owned_ledger_with_real_mark_price(runtime):
    path, root, now = runtime
    await publish_market(root, now)
    await fill_trade(root, now)
    async with client_for(path) as client:
        positions = await client.get("/api/v1/console/positions")
        assert positions.status_code == 200, positions.text
        position = positions.json()[0]
        assert position["amount"] == 2 and position["entry_price"] == 100
        assert position["current_price"] == 110 and position["unrealized_pnl"] == 20
        assert position["strategy_id"] == "fixture"
        assert position["orders"][0]["client_order_id"] == "entry-client"
        detail = await client.get("/api/v1/console/BTCUSDT/detail?config=fixture")
        assert detail.status_code == 200, detail.text
        assert detail.json()["position"] == position
        history = await client.get("/api/v1/console/BTCUSDT/trades?config=fixture")
        assert history.status_code == 200, history.text
        assert history.json()[0]["is_open"] is True
        assert history.json()[0]["net_pnl"] is None


@pytest.mark.asyncio
async def test_performance_closed_trades_and_unconfirmed_costs_are_not_fabricated(runtime):
    path, root, now = runtime
    await publish_market(root, now)
    await fill_trade(root, now, close=True)
    async with client_for(path) as client:
        trades = await client.get("/api/v1/console/trades")
        assert trades.status_code == 200, trades.text
        assert trades.json()[0]["pnl"] == 20
        assert trades.json()[0]["net_pnl"] == 20
        performance = await client.get("/api/v1/console/performance?strategy_id=fixture")
        assert performance.status_code == 200, performance.text
        report = performance.json()
        assert report["total_pnl"] == 20 and report["trade_count"] == 1
        assert report["total_unrealized_pnl"] == 0
        assert report["per_pair"][0]["pair"] == "BTC/USDT:USDT"
        assert report["monthly_returns"][0]["net_pnl"] == 20
        assert report["cumulative_pnl"][0]["pnl"] == 20
        assert report["provisional_net_pnl"] == report["net_pnl"]
        assert report["cumulative_pnl_provisional"] == report["cumulative_pnl"]
        assert report["provisional_cost_source"] == "confirmed_ledger"
        assert report["cost_availability"] == "available"
        assert report["initial_capital"] is None and report["roi_pct"] is None
        assert report["capital_basis"] == "unavailable"


@pytest.mark.asyncio
async def test_capital_endpoint_lists_manual_cash_flow_windows(runtime):
    path, root, now = runtime
    store = SqliteTradeStore(root / "trades.db")
    try:
        window_id = await store.add_manual_cash_flow_window(
            {
                "observed_from": (now - timedelta(hours=1)).isoformat(),
                "observed_to": now.isoformat(),
                "flows": [
                    {
                        "kind": "deposit",
                        "amount": 100,
                        "asset": "USDT",
                        "event_time": now.isoformat(),
                    }
                ],
            },
            currency="USDT",
            now=now,
        )
    finally:
        store.close()
    async with client_for(path) as client:
        response = await client.get("/api/v1/console/capital")
        assert response.status_code == 200, response.text
        body = response.json()
        # No account capital has ever been observed in this fixture, so there
        # is nothing to project yet -- the manual window alone does not
        # fabricate an account reading.
        assert body["account_capital"] is None
        windows = body["manual_cash_flow_windows"]
        assert len(windows) == 1
        assert windows[0]["id"] == window_id
        assert windows[0]["flows"][0]["kind"] == "deposit"


@pytest.mark.asyncio
async def test_unknown_costs_leave_gross_history_and_performance_visible(runtime):
    path, root, now = runtime
    await publish_market(root, now)
    await fill_trade(root, now, close=True, reconcile=False)
    async with client_for(path) as client:
        response = await client.get("/api/v1/console/trades")
        assert response.status_code == 200, response.text
        trade = response.json()[0]
        assert trade["pnl"] == 20
        assert trade["fees"] is None and trade["total_costs"] is None and trade["net_pnl"] is None
        assert trade["orders"][0]["fees"] is None
        assert trade["cost_availability"] == "unavailable"
        response = await client.get("/api/v1/console/performance")
        assert response.status_code == 200, response.text
        report = response.json()
        assert report["total_pnl"] == 20 and report["trade_count"] == 1
        assert report["total_fees"] == 0
        assert report["total_costs"] == 0
        assert report["unconfirmed_cost_trade_count"] == 1
        assert report["net_pnl"] is None
        assert report["provisional_net_pnl"] == pytest.approx(20)
        assert report["provisional_total_costs"] == pytest.approx(0)
        assert report["cumulative_pnl_provisional"][-1]["pnl"] == pytest.approx(20)
        assert report["per_pair"][0]["net_pnl"] is None
        assert report["monthly_returns"][0]["net_pnl"] is None
        assert report["cumulative_pnl"] == []
        assert report["cumulative_pnl_gross"][0]["pnl"] == 20
        assert report["initial_capital"] is None and report["roi_pct"] is None
        assert report["capital_basis"] == "unavailable"
        assert report["cost_availability"] == "unavailable"
        assert report["availability"]["net_pnl"] == "unavailable"


@pytest.mark.asyncio
async def test_performance_reports_only_owned_cost_events_as_partial_subtotal(runtime):
    from ohlryn.live import ObservedCostEvent

    path, root, now = runtime
    await publish_market(root, now)
    await fill_trade(root, now, close=True, reconcile=False)
    store = SqliteTradeStore(root / "trades.db")
    try:
        jobs = await store.claim_due_commission_jobs(
            now=now, scheduled_before=now, limit=10, lease=timedelta(minutes=1)
        )
        assert len(jobs) == 2
        confirmed_fill = ObservedCostEvent(
            exchange="fixture",
            symbol=jobs[0].symbol,
            event_type="commission",
            event_id="one-confirmed-fill",
            amount=0.4,
            asset="USDT",
            event_time=now,
            order_id=jobs[0].venue_order_id,
        )
        await store.complete_commission_reconcile(
            jobs[0],
            exchange="fixture",
            events=[confirmed_fill, confirmed_fill],
            observed_at=now,
        )
        # This legacy scalar is not an exchange-ledger event and cannot enter the subtotal.
        store._connection.execute("UPDATE trades SET fees = 9")
        trade_id = store._connection.execute("SELECT id FROM trades").fetchone()[0]
        store._connection.execute(
            "INSERT INTO cost_ledger (exchange,event_type,event_id,symbol,amount,asset,"
            "event_time,venue_order_id,trade_id,attribution_status,observed_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                "fixture",
                "commission",
                "legacy-matched",
                "BTC/USDT:USDT",
                8.6,
                "USDT",
                now.isoformat(),
                None,
                trade_id,
                "matched",
                now.isoformat(),
            ),
        )
        store._connection.commit()
    finally:
        store.close()

    async with client_for(path) as client:
        report = (await client.get("/api/v1/console/performance")).json()
        assert report["total_fees"] == pytest.approx(0.4)
        assert report["total_costs"] == pytest.approx(0.4)
        assert report["unconfirmed_cost_trade_count"] == 1
        assert report["cost_availability"] == "unavailable"
        assert report["net_pnl"] is None
        assert report["provisional_total_fees"] == pytest.approx(9)
        assert report["provisional_total_costs"] == pytest.approx(9)
        assert report["provisional_net_pnl"] == pytest.approx(11)
        assert report["per_pair"][0]["provisional_net_pnl"] == pytest.approx(11)
        assert report["monthly_returns"][0]["provisional_net_pnl"] == pytest.approx(11)
        assert report["per_pair"][0]["total_costs"] == pytest.approx(0.4)
        assert report["per_pair"][0]["unconfirmed_cost_trade_count"] == 1
        assert report["monthly_returns"][0]["total_costs"] == pytest.approx(0.4)
        assert report["monthly_returns"][0]["unconfirmed_cost_trade_count"] == 1

    store = SqliteTradeStore(root / "trades.db")
    try:
        await store.complete_commission_reconcile(
            jobs[1], exchange="fixture", events=[], observed_at=now
        )
    finally:
        store.close()
    async with client_for(path) as client:
        complete = (await client.get("/api/v1/console/performance")).json()
        assert complete["total_costs"] == pytest.approx(0.4)
        assert complete["unconfirmed_cost_trade_count"] == 0
        assert complete["cost_availability"] == "available"
        assert complete["net_pnl"] == pytest.approx(19.6)
        assert complete["provisional_net_pnl"] == pytest.approx(11)
        assert complete["provisional_cost_source"] == "stored_trade_and_confirmed_ledger"
        assert complete["stored_cost_trade_count"] == 1
        assert complete["cumulative_pnl"][-1]["pnl"] == pytest.approx(19.6)

    store = SqliteTradeStore(root / "trades.db")
    try:
        store._connection.execute("UPDATE trades SET funding_fee = -2")
        store._connection.execute(
            "INSERT INTO cost_ledger (exchange,event_type,event_id,symbol,amount,asset,"
            "event_time,venue_order_id,trade_id,attribution_status,observed_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                "fixture",
                "funding_fee",
                "legacy-funding",
                "BTC/USDT:USDT",
                -2,
                "USDT",
                now.isoformat(),
                None,
                trade_id,
                "matched",
                now.isoformat(),
            ),
        )
        store._connection.commit()
    finally:
        store.close()
    async with client_for(path) as client:
        with_funding = (await client.get("/api/v1/console/performance")).json()
        assert with_funding["total_funding_fee"] == 0
        assert with_funding["provisional_total_funding_fee"] == pytest.approx(-2)
        assert with_funding["provisional_total_costs"] == pytest.approx(7)
        assert with_funding["provisional_net_pnl"] == pytest.approx(13)


@pytest.mark.asyncio
async def test_event_logs_have_stable_byte_cursor_and_do_not_expose_raw_payload(runtime):
    path, root, now = runtime
    events = root / "events.jsonl"
    first = {
        "event_id": "first",
        "kind": "order_accepted",
        "severity": "info",
        "symbol": "BTC/USDT:USDT",
        "occurred_at": now.isoformat(),
        "strategy_id": "fixture",
        "message": "private raw payload",
    }
    events.write_text(json.dumps(first) + "\n")
    async with client_for(path) as client:
        response = await client.get("/api/v1/console/logs?limit=1")
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["file_name"] == "events.jsonl (execution events)"
        assert "first" in result["lines"][0]
        assert "private raw payload" not in response.text
        with events.open("a") as target:
            target.write(json.dumps({**first, "event_id": "second", "severity": "error"}) + "\n")
        fresh = await client.get(f"/api/v1/console/logs?cursor={result['cursor']}&level=ERROR")
        assert len(fresh.json()["lines"]) == 1
        assert "second" in fresh.json()["lines"][0]
        repeated = await client.get(f"/api/v1/console/logs?cursor={fresh.json()['cursor']}")
        assert repeated.json()["lines"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("level", "expected"),
    [
        ("INFO", ["INFO", "WARNING", "ERROR", "CRITICAL"]),
        ("WARNING", ["WARNING", "ERROR", "CRITICAL"]),
        ("ERROR", ["ERROR", "CRITICAL"]),
    ],
)
async def test_event_log_minimum_level_includes_critical_with_ui_color_markers(
    runtime, level, expected
):
    path, root, now = runtime
    events = root / "events.jsonl"
    records = [
        {
            "event_id": severity,
            "kind": "runtime_event",
            "severity": severity.lower(),
            "symbol": "BTC/USDT:USDT",
            "occurred_at": now.isoformat(),
        }
        for severity in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
    ]
    events.write_text("".join(json.dumps(record) + "\n" for record in records))
    async with client_for(path) as client:
        response = await client.get(f"/api/v1/console/logs?level={level}")
        assert response.status_code == 200, response.text
        result = response.json()
        assert [line.split()[1] for line in result["lines"]] == [
            f"[{severity}]" for severity in expected
        ]
        assert result["cursor"] == events.stat().st_size
        repeated = await client.get(f"/api/v1/console/logs?level={level}&cursor={result['cursor']}")
        assert repeated.json()["lines"] == []


@pytest.mark.asyncio
async def test_strategy_metadata_is_configured_source_without_importing_or_creating_strategy(
    runtime,
):
    path, root, _ = runtime
    source = path.parent / "fixture_strategy.py"
    source.write_text(
        'raise RuntimeError("must never import strategy in observer")\n'
        'class FixtureStrategy:\n    charts = {"main_plot": {"sma": {"color": "blue"}}}\n'
    )
    async with client_for(path) as client:
        response = await client.get("/api/v1/console/strategy/info")
        assert response.status_code == 200, response.text
        info = response.json()[0]
        assert info["strategy_name"] == "FixtureStrategy"
        assert info["config_content"]["pairs"] == ["BTC/USDT:USDT"]
        assert "must never import" in info["strategy_source"]
        assert info["strategy_file"] == "fixture_strategy.py"
        for endpoint in ("streams/status", "universe"):
            response = await client.get(f"/api/v1/console/{endpoint}")
            assert response.status_code == 503
            assert response.json()["detail"]["availability"] == "unavailable"


@pytest.mark.asyncio
async def test_stale_or_missing_runtime_never_looks_empty_and_healthy(runtime):
    path, root, now = runtime
    # A run whose last completed tick is an hour behind its own cadence.
    stale = observing(root)
    await stale.started(
        at=now - timedelta(hours=2), orders_enabled=False, heartbeat_interval_seconds=30
    )
    await stale.running(at=now - timedelta(hours=1))
    await stale.update_started(at=now - timedelta(hours=1))
    await stale.update_completed(at=now - timedelta(hours=1), counters=RunCounters())
    await stale.heartbeat(at=now - timedelta(hours=1), counters=RunCounters())
    async with client_for(path) as client:
        response = await client.get("/api/v1/console/bots")
        assert response.status_code == 503
        assert response.json()["detail"]["reason"] == "runtime-stale"
        # And a run that has observed nothing at all is refused too, rather
        # than answered empty.
        observing(root)
        assert (await client.get("/api/v1/console/bots")).status_code == 503


@pytest.mark.asyncio
async def test_stale_monitor_values_are_not_presented_as_current(runtime):
    path, root, now = runtime
    await publish_market(root, now - timedelta(hours=1))
    async with client_for(path) as client:
        dashboard = await client.get("/api/v1/console/bots")
        assert dashboard.status_code == 200
        assert dashboard.json()["bots"][0]["current_price"] is None
        assert dashboard.json()["account_balance"] is None
        assert (await client.get("/api/v1/console/balance")).status_code == 503


@pytest.mark.asyncio
async def test_performance_selection_does_not_depend_on_unrelated_unknown_costs(runtime):
    from ohlryn.models.trade import PositionSide, Trade

    path, root, now = runtime
    await publish_market(root, now)
    await fill_trade(root, now, close=True)
    store = SqliteTradeStore(root / "trades.db")
    try:
        await store.save_trade(
            Trade(
                pair="ETH/USDT:USDT",
                strategy_id="other",
                side=PositionSide.LONG,
                entry_date=now - timedelta(days=4),
                entry_price=50,
                stake_amount=50,
                amount=1,
                leverage=1,
                is_open=False,
                # 하루 전이 아니라 사흘 전이다. `fill_trade`는 `now - 1시간`에
                # 청산하는데, UTC 자정 직후에는 그것이 전날로 넘어가 "하루 전"
                # 거래와 같은 날짜 버킷으로 합쳐진다 — 그러면 이 테스트는
                # 하루 중 한 시간 동안만 실패한다.
                exit_date=now - timedelta(days=3),
                exit_price=40,
                pnl=-10,
            )
        )
        confirmed_trade_id = store._connection.execute(
            "SELECT id FROM trades WHERE pair = 'BTC/USDT:USDT'"
        ).fetchone()[0]
        store._connection.executemany(
            "INSERT INTO cost_ledger (exchange,event_type,event_id,symbol,amount,asset,"
            "event_time,venue_order_id,trade_id,attribution_status,observed_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    "fixture",
                    event_type,
                    event_id,
                    "BTC/USDT:USDT",
                    amount,
                    "USDT",
                    now.isoformat(),
                    None,
                    confirmed_trade_id,
                    "owned",
                    now.isoformat(),
                )
                for event_type, event_id, amount in (
                    ("commission", "confirmed-commission", 0.4),
                    ("funding_fee", "confirmed-funding", -0.1),
                )
            ],
        )
        store._connection.commit()
    finally:
        store.close()
    async with client_for(path) as client:
        selected = await client.get("/api/v1/console/performance?strategy_id=fixture")
        assert selected.status_code == 200, selected.text
        assert selected.json()["total_costs"] == pytest.approx(0.3)
        assert selected.json()["net_pnl"] == pytest.approx(19.7)
        assert selected.json()["available_strategies"] == ["fixture", "other"]
        overall = await client.get("/api/v1/console/performance")
        assert overall.status_code == 200, overall.text
        assert overall.json()["total_pnl"] == 10
        assert overall.json()["total_costs"] == pytest.approx(0.3)
        assert overall.json()["unconfirmed_cost_trade_count"] == 1
        assert overall.json()["net_pnl"] is None
        assert overall.json()["provisional_net_pnl"] == pytest.approx(9.7)
        assert overall.json()["cumulative_pnl_provisional"][-1]["pnl"] == pytest.approx(9.7)
        assert [p["net_pnl"] for p in overall.json()["per_pair"]] == pytest.approx([19.7, None])
        assert [p["total_costs"] for p in overall.json()["per_pair"]] == pytest.approx([0.3, 0])
        assert [p["cost_availability"] for p in overall.json()["per_pair"]] == [
            "available",
            "unavailable",
        ]
        assert [p["net_pnl"] for p in overall.json()["daily_returns"]] == [
            None,
            pytest.approx(19.7),
        ]
        assert [p["total_costs"] for p in overall.json()["daily_returns"]] == pytest.approx(
            [0, 0.3]
        )
        by_pair = await client.get("/api/v1/console/performance?pair=BTC%2FUSDT%3AUSDT")
        assert by_pair.status_code == 200, by_pair.text
        assert by_pair.json()["net_pnl"] == pytest.approx(19.7)


@pytest.mark.asyncio
async def test_provisional_performance_groups_simultaneous_closes_and_signed_funding(runtime):
    from ohlryn.models.trade import PositionSide, Trade

    path, root, now = runtime
    await publish_market(root, now)
    store = SqliteTradeStore(root / "trades.db")
    try:
        for pair, pnl, fees, funding in (
            ("BTC/USDT:USDT", 20, 3, -2),
            ("ETH/USDT:USDT", -5, 0, 0),
        ):
            await store.save_trade(
                Trade(
                    pair=pair,
                    strategy_id="fixture",
                    side=PositionSide.LONG,
                    entry_date=now - timedelta(hours=1),
                    entry_price=100,
                    stake_amount=100,
                    amount=1,
                    leverage=1,
                    is_open=False,
                    exit_date=now,
                    exit_price=100 + pnl,
                    pnl=pnl,
                    fees=fees,
                    funding_fee=funding,
                )
            )
    finally:
        store.close()

    async with client_for(path) as client:
        report = (await client.get("/api/v1/console/performance")).json()
        assert report["provisional_total_fees"] == pytest.approx(3)
        assert report["provisional_total_funding_fee"] == pytest.approx(-2)
        assert report["provisional_net_pnl"] == pytest.approx(14)
        assert report["net_pnl"] is None
        assert report["cumulative_pnl_provisional"] == [
            {"time": int(now.timestamp()), "pnl": pytest.approx(14)}
        ]
        assert [p["provisional_net_pnl"] for p in report["per_pair"]] == pytest.approx([19, -5])
        assert report["daily_returns"][0]["provisional_net_pnl"] == pytest.approx(14)
        selected = (await client.get("/api/v1/console/performance?pair=BTC%2FUSDT%3AUSDT")).json()
        assert selected["provisional_net_pnl"] == pytest.approx(19)
        assert selected["cumulative_pnl_provisional"][-1]["pnl"] == pytest.approx(19)


@pytest.mark.asyncio
async def test_open_position_remains_visible_with_unconfirmed_commission(runtime):
    path, root, now = runtime
    await publish_market(root, now)
    await fill_trade(root, now, reconcile=False)
    async with client_for(path) as client:
        response = await client.get("/api/v1/console/positions")
        assert response.status_code == 200, response.text
        position = response.json()[0]
        assert position["unrealized_pnl"] == 20
        assert position["orders"][0]["fees"] is None
        assert position["cost_availability"] == "unavailable"


@pytest.mark.asyncio
async def test_a_position_the_account_disagrees_with_has_no_result(runtime):
    """원장 수량이 계좌와 다르면(예: 반영 안 된 분할) 그 수량으로 계산한 손익을 보이지 않는다."""

    path, root, now = runtime
    await publish_market(root, now)
    await fill_trade(root, now)
    store = SqliteTradeStore(root / "trades.db")
    try:
        await store.record_position_residual(
            symbol="BTC/USDT:USDT", observed_at=now + timedelta(hours=1), residual=-0.5
        )
    finally:
        store.close()
    async with client_for(path) as client:
        response = await client.get("/api/v1/console/positions")
        assert response.status_code == 200, response.text
        position = response.json()[0]
        assert (position["unrealized_pnl"], position["unrealized_pnl_pct"]) == (None, None)
        assert position["venue_mismatch"] is True
        report = (await client.get("/api/v1/console/performance")).json()
        assert report["total_unrealized_pnl"] is None


@pytest.mark.asyncio
async def test_a_position_restated_to_the_account_says_its_cost_is_estimated(runtime):
    """계좌 수량으로 반영된 보유는 손익을 보이되 원가가 불일치 뒤 추정임을 표시한다."""

    from ohlryn.application.attention import COST_ESTIMATED_KEY

    path, root, now = runtime
    await publish_market(root, now)
    await fill_trade(root, now)
    store = SqliteTradeStore(root / "trades.db")
    try:
        (trade,) = await store.get_trades(is_open=True)
        trade.set_custom_data(COST_ESTIMATED_KEY, {"at": now.isoformat()})
        await store.save_trade(trade)
    finally:
        store.close()
    async with client_for(path) as client:
        position = (await client.get("/api/v1/console/positions")).json()[0]

    assert position["cost_basis"] == "estimated_after_mismatch"
    assert position["unrealized_pnl"] is not None


@pytest.mark.asyncio
async def test_position_of_an_undeclared_owner_is_listed_under_its_real_owner(runtime):
    """설정에서 사라진 전략 ID 의 포지션은 그 ID 로 보여야 close 가 그 ID 를 보낼 수 있다."""

    from ohlryn.application.live.position_ledger import LivePositionLedger
    from ohlryn.live import OrderSide

    path, root, now = runtime
    await publish_market(root, now)
    await fill_trade(root, now)
    store = SqliteTradeStore(root / "trades.db")
    try:
        await LivePositionLedger(store).apply_fill(
            pair="BTC/USDT:USDT",
            strategy_id="renamed_away",
            side=OrderSide.BUY,
            quantity=1,
            price=100,
            at=now - timedelta(hours=1),
            order_id="orphan",
            client_order_id="orphan-client",
        )
    finally:
        store.close()
    async with client_for(path) as client:
        response = await client.get("/api/v1/console/positions")
        assert response.status_code == 200, response.text
        by_owner = {row["strategy_id"]: row for row in response.json()}
        assert set(by_owner) == {"fixture", "renamed_away"}
        assert by_owner["renamed_away"]["current_price"] == 110
        assert by_owner["renamed_away"]["unrealized_pnl"] == 10


@pytest.mark.asyncio
@pytest.mark.parametrize("updating", [False, True])
async def test_pause_projection_uses_only_the_public_control_reader(runtime, monkeypatch, updating):
    import sys
    from types import ModuleType

    # The stand-in below only has the reader. Imported for the first time
    # under it, `ohlryn.server` fails on the `ControlStore` it also takes from
    # that module, and leaves a half-imported package for every later test on
    # the same worker -- which is how this passed in file order and failed alone.
    import ohlryn.server.console  # noqa: F401

    path, root, now = runtime
    if updating:
        recorder = observing(root)
        await recorder.started(at=now, orders_enabled=False, heartbeat_interval_seconds=30)
        await recorder.running(at=now)
        await recorder.update_started(at=now)
    module = ModuleType("ohlryn.application.live.control")

    def read_control_status(runtime_directory):
        assert runtime_directory == root
        return {"enabled": True, "paused": True}

    module.read_control_status = read_control_status
    monkeypatch.setitem(sys.modules, module.__name__, module)
    async with client_for(path) as client:
        response = await client.get("/api/v1/console/bots")
        assert response.status_code == 200, response.text
        assert response.json()["bots"][0]["is_running"] is False

        def unreadable(*args):
            raise ValueError("control-state-invalid")

        module.read_control_status = unreadable
        rejected = await client.get("/api/v1/console/bots")
        assert rejected.status_code == 503
        assert rejected.json()["detail"]["section"] == "control"


@pytest.mark.asyncio
async def test_the_installed_reader_reads_pause_state_without_writing_to_the_ledger(runtime):
    """제어 상태는 그 명령이 만들 주문과 같은 원장에서 읽는다.

    별도 control 디렉터리를 가리킬 일이 없으므로 다른 runtime을 집는 경로도 없다 —
    막던 실수가 구조적으로 사라졌다. 남은 성질은 조회가 원장을 쓰지 않는다는 것이다.
    """
    from ohlryn.application.live.control import ControlStore

    path, root, _ = runtime
    async with client_for(path) as client:
        assert (await client.get("/api/v1/console/bots")).json()["bots"][0]["is_running"] is True

        ControlStore(root).set_paused(True)
        before = (root / "trades.db").read_bytes()
        paused = await client.get("/api/v1/console/bots")
        assert paused.status_code == 200, paused.text
        assert paused.json()["bots"][0]["is_running"] is False
        assert (root / "trades.db").read_bytes() == before

        ControlStore(root).set_paused(False)
        assert (await client.get("/api/v1/console/bots")).json()["bots"][0]["is_running"] is True


def reference_metadata(path, now, strategy_id="fixture"):
    from ohlryn.reference import build_reference_identity

    end = now.replace(minute=0, second=0, microsecond=0)
    return {
        "schema_version": 2,
        "identity": build_reference_identity(
            json.loads(path.read_text()), "fixture-runtime", strategy_id
        ),
        "generated_at": now.isoformat(),
        "data_start": (end - timedelta(days=3)).isoformat(),
        "data_end": end.isoformat(),
        "coverage": {
            "complete": True,
            "series": [
                {
                    "pair": "BTC/USDT:USDT",
                    "timeframe": "1h",
                    "complete": True,
                    "last_open": (end - timedelta(hours=1)).isoformat(),
                    "last_close": end.isoformat(),
                }
            ],
            "funding": [
                {"pair": "BTC/USDT:USDT", "complete": True, "observed_through": end.isoformat()}
            ],
        },
    }


@pytest.mark.asyncio
async def test_risk_references_preserve_metadata_and_trade_filters(runtime):
    """A reference answers with its own figures and trades, and no live risk state."""

    from ohlryn.models.trade import PositionSide, Trade

    path, root, now = runtime
    references = root.parent / "references"
    references.mkdir()
    trade = Trade(
        pair="BTC/USDT:USDT",
        strategy_id="fixture",
        side=PositionSide.LONG,
        entry_date=now - timedelta(days=2),
        entry_price=100,
        stake_amount=100,
        amount=1,
        leverage=1,
        is_open=False,
        exit_date=now - timedelta(days=1),
        exit_price=110,
        pnl=10,
    )
    document = {
        **reference_metadata(path, now),
        "trades": [trade.to_dict()],
        "trade_mdd": -3.25,
        "equity_curve": [{"equity": 1000}, {"equity": 1100}, {"equity": 1080}],
    }
    reference = references / "fixture.ref.json"
    reference.write_text(json.dumps(document))
    before = reference.read_bytes()
    async with client_for(path, reference_directory=references) as client:
        response = await client.get(
            "/api/v1/console/risk_status?config=fixture&pair=BTCUSDT&include_trades=step1"
        )
        assert response.status_code == 200, response.text
        status = response.json()
        assert status["strategy_id"] == "fixture" and status["has_reference"] is True
        assert status["availability"] == {"reference": "available"}
        for runtime_field in ("enabled", "state", "scale", "drawdown_pct", "simulated_trades"):
            assert runtime_field not in status
        assert status["ref_generated_at"] == document["generated_at"]
        assert status["ref_data_end"] == document["data_end"]
        assert status["reference_drawdown_pct"] == -3.25
        assert status["reference_drawdown_basis"] == "trade_mdd"
        assert status["reference_equity"] == 1080 and status["reference_peak"] == 1100
        assert status["reference_trade_count"] == 1
        assert [trade["pnl"] for trade in status["vanilla_trades"]] == [10]
        all_statuses = (await client.get("/api/v1/console/risk_status")).json()
        assert len(all_statuses) == 1 and all_statuses[0]["vanilla_trades"] is None
        other_pair = (
            await client.get("/api/v1/console/risk_status?pair=ETHUSDT&include_trades=step1")
        ).json()
        assert other_pair[0]["vanilla_trades"] == []
        assert (await client.get("/api/v1/console/risk_status?config=other")).status_code == 404
        for retired in ("step2", "both", "invalid"):
            assert (
                await client.get(f"/api/v1/console/risk_status?include_trades={retired}")
            ).status_code == 422
    assert reference.read_bytes() == before


@pytest.mark.asyncio
async def test_risk_reference_absence_corruption_and_escape_are_explicit(runtime):
    path, root, _ = runtime
    references = root.parent / "references"
    async with client_for(path) as client:
        status = (await client.get("/api/v1/console/risk_status?config=fixture")).json()
        assert status["has_reference"] is None
        assert status["availability"] == {"reference": "unavailable"}
        assert status["reference_reason"] == "reference-directory-not-configured"
    async with client_for(path, reference_directory=references) as client:
        status = (await client.get("/api/v1/console/risk_status?config=fixture")).json()
        assert status["has_reference"] is False
        assert status["reference_reason"] == "reference-not-found"
        assert not references.exists()
        references.mkdir()
        reference = references / "fixture.ref.json"
        for document in (
            '{"trades": [null]}',
            '{"trades": [], "trade_mdd": NaN}',
            '{"broken": true}',
        ):
            reference.write_text(document)
            response = await client.get(
                "/api/v1/console/risk_status?config=fixture&include_trades=step1"
            )
            assert response.status_code == 200, response.text
            assert response.json()["availability"]["reference"] != "available"
        reference.unlink()
        outside = root.parent / "outside.json"
        outside.write_text('{"trades": []}')
        reference.symlink_to(outside)
        escaped = (await client.get("/api/v1/console/risk_status?config=fixture")).json()
        assert escaped["reference_reason"] == "reference-artifact-unreadable-or-invalid"
        reference.unlink()
        reference.write_text(
            json.dumps({**reference_metadata(path, datetime.now(UTC)), "trades": []})
        )
        empty = (
            await client.get("/api/v1/console/risk_status?config=fixture&include_trades=step1")
        ).json()
        assert empty["has_reference"] is True and empty["reference_trade_count"] == 0
        assert empty["vanilla_trades"] == []
        assert empty["reference_equity"] is None and empty["reference_peak"] is None
        assert empty["reference_drawdown_pct"] is None


@pytest.fixture
def operator_history(runtime):
    """The analysed rows `read_history` serves.

    The snapshot states only how many there are, so a test that wants to change
    what the chart shows changes them here rather than through the snapshot.
    """

    _, _, now = runtime
    return [
        {
            "date": (now - timedelta(hours=1)).isoformat(),
            "open": 100,
            "high": 112,
            "low": 99,
            "close": 111,
            "volume": 9,
            "dynamic_line": 105,
            "enter_long": True,
            "exit_short": None,
        }
    ]


@pytest.fixture
def operator_reader(runtime, operator_history):
    _, _root, now = runtime
    rows = operator_history
    data = {
        "strategies": [
            {
                "strategy_id": "fixture",
                "charts": {"main_plot": {"dynamic_line": {"color": "blue"}}},
                "instruments": [
                    {
                        "instrument_id": "BTC/USDT:USDT",
                        # override 가 아닌 종목은 charts 를 싣지 않는다 -- driver 가
                        # 그렇게 낸다. 화면은 전략 단위 charts 로 그린다.
                        "analyzed": True,
                    }
                ],
                "selection": {
                    "capability": "candle",
                    "instruments": ["BTC/USDT:USDT"],
                    "candidates": [],
                    "selected": [],
                    "held": [],
                },
            }
        ],
        "streams": {},
    }
    # 이 문서가 곧 run의 현재 상태다. 저장본을 흉내 내던 가짜 모듈은 그 저장본이
    # 없어지면서 함께 갔다 — 이제 조회는 도는 루프가 들고 있는 참조를 읽는다.
    #
    # 행 자체는 문서에 없다. 문서는 분석의 모양(열과 as_of)만 싣고, 창은 물을 때
    # run이 잘라 준다 — 그래서 여기서도 접근자로 등록한다.
    _CURRENT["document"] = data
    _SOURCES["analyzed_rows"] = rows_accessor({("fixture", "BTC/USDT:USDT"): rows})
    try:
        yield data
    finally:
        _CURRENT["document"] = None
        _SOURCES["analyzed_rows"] = None


@pytest.mark.asyncio
async def test_native_analyzed_history_and_dynamic_charts_are_served_without_reexecuting_strategy(
    runtime, operator_reader, operator_history
):
    path, root, now = runtime
    await publish_market(root, now)
    (path.parent / "fixture_strategy.py").write_text(
        'raise RuntimeError("do not import")\nclass FixtureStrategy: pass\n'
    )
    async with client_for(path) as client:
        detail = await client.get("/api/v1/console/BTCUSDT/detail?config=fixture")
        assert detail.status_code == 200, detail.text
        assert detail.json()["chart_config"] == operator_reader["strategies"][0]["charts"]
        candles = await client.get("/api/v1/console/BTCUSDT/candles?config=fixture&limit=0")
        assert candles.status_code == 200, candles.text
        row = candles.json()[0]
        assert row["close"] == 111 and row["indicators"] == {"dynamic_line": 105}
        assert row["signals"] == {
            "enter_long": True,
            "enter_short": None,
            "exit_long": None,
            "exit_short": None,
        }
        operator_history[0]["dynamic_line"] = 107
        updated = await client.get(
            f"/api/v1/console/BTCUSDT/candles?since={row['time']}&config=fixture"
        )
        assert updated.json()[0]["indicators"]["dynamic_line"] == 107
        info = (await client.get("/api/v1/console/strategy/info")).json()[0]
        assert info["chart_config"] == detail.json()["chart_config"]
        instrument = operator_reader["strategies"][0]["instruments"][0]
        instrument["charts"] = {"main_plot": {"pair_only": {"color": "red"}}}
        operator_history[0]["pair_only"] = 108
        pair_detail = (await client.get("/api/v1/console/BTCUSDT/detail?config=fixture")).json()
        pair_candles = (await client.get("/api/v1/console/BTCUSDT/candles?config=fixture")).json()
        assert pair_detail["chart_config"] == instrument["charts"]
        assert pair_candles[0]["indicators"] == {"pair_only": 108}


@pytest.mark.asyncio
async def test_native_stream_subscription_facts_are_visible(runtime, operator_reader):
    path, _, _ = runtime
    operator_reader["streams"] = {
        "market": {
            "availability": "available",
            "connection_state": "connected",
            "registered": ["btc", "eth"],
            "active": ["btc"],
            "pending": ["eth"],
            "failed": {},
            "expected": ["btc", "eth"],
            "missing_expected": ["eth"],
        },
        "orders": {
            "availability": "available",
            "connection_state": "reconnecting",
            "registered": ["orders"],
            "active": [],
            "pending": [],
            "failed": {"orders": "connection-interrupted"},
            "expected": ["orders"],
            "missing_expected": ["orders"],
        },
    }
    async with client_for(path) as client:
        response = await client.get("/api/v1/console/streams/status")
        assert response.status_code == 200, response.text
        streams = response.json()
        assert streams[0]["stream_type"] == "market" and streams[0]["active"] == ["btc"]
        assert streams[0]["missing_expected"] == ["eth"]
        assert streams[1]["connection_state"] == "reconnecting" and streams[1]["failed"] == [
            "orders"
        ]
        dashboard = (await client.get("/api/v1/console/bots")).json()
        assert dashboard["streams"] == streams
        # The run's document has no risk state to merge; the reference answers alone.
        reference = (await client.get("/api/v1/console/risk_status?config=fixture")).json()
        assert reference["availability"] == {"reference": "unavailable"}
        assert "state" not in reference and "enabled" not in reference


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy_id", ["fixture", "market-fixture_us"])
async def test_native_universe_keeps_policy_selection_and_held_instruments_without_fills(
    runtime, operator_reader, strategy_id
):
    path, _, now = runtime
    strategy = operator_reader["strategies"][0]
    strategy["strategy_id"] = strategy_id
    selected = {
        "instrument_id": "BTC/USDT:USDT",
        "side": "long",
        "ranking_data": {"_fixture": 0.75, "_avg_dollar_volume": 1000000},
    }
    excluded = {
        "instrument_id": "ETH/USDT:USDT",
        "side": "short",
        "ranking_data": {"score": -0.1},
    }
    analyzed_only = {
        "instrument_id": "XRP/USDT:USDT",
        "side": "long",
        "ranking_data": {"_avg_dollar_volume": 500000},
    }
    strategy["selection"] = {
        "capability": "cross_sectional",
        "instruments": ["BTC/USDT:USDT", "ETH/USDT:USDT"],
        "captured_at": now.isoformat(),
        "universe_snapshot_identity": "selection-1",
        "candidates": [selected, excluded, analyzed_only],
        "selected": [selected],
        "held": [{"instrument_id": "ETH/USDT:USDT", "side": "short"}],
        "last_rebalance": None,
    }
    document = json.loads(path.read_text())
    document["strategies"][0]["id"] = strategy_id
    path.write_text(json.dumps(document))
    # Keep the configured fixed list: cross-sectional capability comes from the
    # runtime, not from the shape of the config.
    assert "instrument_universe" not in document["strategies"][0]
    async with client_for(path) as client:
        response = await client.get("/api/v1/console/universe")
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["universe_snapshot_identity"] == "selection-1"
        assert result["entries"][0]["score"] == 0.75 and result["entries"][0]["side"] == "LONG"
        assert result["entries"][0]["is_position"] is False
        assert result["entries"][1]["is_position"] is True and result["entries"][1]["side"] is None
        assert result["entries"][1]["avg_dollar_volume"] is None
        assert [row["pair"] for row in result["entries"]] == [
            "BTC/USDT:USDT",
            "ETH/USDT:USDT",
        ]
        assert result["last_rebalance"] is None
        dashboard = (await client.get("/api/v1/console/bots")).json()
        assert [b["pair"] for b in dashboard["bots"]] == ["BTC/USDT:USDT", "ETH/USDT:USDT"]
        assert all(b["is_cross_sectional"] for b in dashboard["bots"])


@pytest.mark.asyncio
async def test_runtime_logs_come_from_the_run_own_log_file(runtime, operator_reader):
    """로그는 이제 런타임 디렉터리의 파일에서 온다.

    같은 텍스트가 stdout으로도 나가 service manager의 journal에 들어간다.
    화면이 읽는 것은 파일 쪽이고, 커서는 바이트 오프셋이다.
    """
    from ohlryn.application.live.runtime_logs import RUNTIME_LOG_NAME

    path, root, now = runtime
    (root / RUNTIME_LOG_NAME).write_text(
        f"[{now.isoformat()}] [INFO] routine\n"
        f"[{now.isoformat()}] [CRITICAL] restart failed token=[REDACTED]\n",
        encoding="utf-8",
    )
    async with client_for(path) as client:
        response = await client.get("/api/v1/console/logs?level=ERROR")
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["file_name"] == RUNTIME_LOG_NAME
        assert result["cursor_kind"] == "byte_offset"
        assert "[CRITICAL] restart failed token=[REDACTED]" in result["lines"][0]
        assert "routine" not in "".join(result["lines"])
        assert result["truncated"] is False
        repeated = await client.get(f"/api/v1/console/logs?level=ERROR&cursor={result['cursor']}")
        assert repeated.json()["lines"] == [] and repeated.json()["cursor"] == result["cursor"]


@pytest.mark.asyncio
async def test_universe_defaults_to_sorted_strategy_and_lists_empty_cross_sectional_strategies(
    runtime, operator_reader
):
    from copy import deepcopy

    path, _, _ = runtime
    document = json.loads(path.read_text())
    template = document["strategies"][0]
    document["strategies"] = [
        {**template, "id": name, "capital_weight": 0.5} for name in ("zeta", "alpha")
    ]
    path.write_text(json.dumps(document))
    observed = operator_reader["strategies"][0]
    operator_reader["strategies"] = []
    for name in ("zeta", "alpha"):
        row = deepcopy(observed)
        row["strategy_id"] = name
        row["selection"]["capability"] = "cross_sectional"
        operator_reader["strategies"].append(row)
    async with client_for(path) as client:
        default = await client.get("/api/v1/console/universe")
        assert default.status_code == 200, default.text
        assert default.json()["strategy_id"] == "alpha"
        assert default.json()["strategies"] == ["alpha", "zeta"]
        assert default.json()["entries"] == []
        selected = (await client.get("/api/v1/console/universe?config=zeta")).json()
        assert selected["strategy_id"] == "zeta" and selected["strategies"] == ["alpha", "zeta"]
        assert (await client.get("/api/v1/console/universe?config=missing")).status_code == 404


@pytest.mark.asyncio
async def test_funding_without_reconciliation_provenance_is_unknown_not_zero(runtime):
    path, root, now = runtime
    await publish_market(root, now)
    await fill_trade(root, now, close=True, reconcile=True, reconcile_funding=False)
    store = SqliteTradeStore(root / "trades.db")
    try:
        trade_id = store._connection.execute("SELECT id FROM trades").fetchone()[0]
        store._connection.execute(
            "INSERT INTO cost_ledger (exchange,event_type,event_id,symbol,amount,asset,"
            "event_time,venue_order_id,trade_id,attribution_status,observed_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                "fixture",
                "funding_fee",
                "confirmed-credit",
                "BTC/USDT:USDT",
                -0.25,
                "USDT",
                now.isoformat(),
                None,
                trade_id,
                "owned",
                now.isoformat(),
            ),
        )
        store._connection.execute("UPDATE trades SET funding_fee = 9")
        store._connection.commit()
    finally:
        store.close()
    async with client_for(path) as client:
        trade = (await client.get("/api/v1/console/trades")).json()[0]
        assert trade["fees"] == 0
        assert trade["funding_fee"] is None
        assert trade["total_costs"] is None
        report = (await client.get("/api/v1/console/performance")).json()
        assert report["total_funding_fee"] == pytest.approx(-0.25)
        assert report["total_costs"] == pytest.approx(-0.25)
        assert report["unconfirmed_cost_trade_count"] == 1
        assert report["net_pnl"] is None
        assert report["provisional_total_funding_fee"] == pytest.approx(9)
        assert report["provisional_net_pnl"] == pytest.approx(11)
        assert report["total_pnl"] == 20


@pytest.mark.asyncio
async def test_unrecorded_selection_is_unavailable_and_still_shows_held_instruments(
    runtime, operator_reader
):
    """아직 한 번도 선정하지 않은 상태는 빈 유니버스가 아니다.

    저장된 선정 기록이 없는 첫 실행에서 candidates만 보고 화면을 그리면 원장이
    확인한 보유 종목까지 사라진다.
    """
    path, _, now = runtime
    strategy = operator_reader["strategies"][0]
    strategy["selection"] = {
        "capability": "cross_sectional",
        "instruments": ["BTC/USDT:USDT", "ETH/USDT:USDT"],
        "captured_at": None,
        "universe_snapshot_identity": None,
        "candidates": [],
        "selected": [],
        "held": [{"instrument_id": "ETH/USDT:USDT", "side": "short"}],
        "last_rebalance": None,
    }
    async with client_for(path) as client:
        result = (await client.get("/api/v1/console/universe")).json()
        assert result["availability"]["selection"] == "unavailable"
        assert result["reason"] == "selection-not-recorded"
        assert result["open_positions"] == 1
        # 보유 종목은 선정 기록 없이도 원장에서 확인된 사실이므로 사라지면 안 된다.
        assert [row["pair"] for row in result["entries"]] == ["ETH/USDT:USDT"]
        assert result["entries"][0]["is_position"] is True
        assert result["entries"][0]["score"] is None


@pytest.mark.asyncio
async def test_a_universe_instrument_that_is_not_selected_or_held_is_unavailable_not_a_crash(
    runtime, operator_reader
):
    """동적 유니버스에는 있지만 지금 고르지도 들고 있지도 않은 종목의 상세.

    대시보드는 선정/보유만 싣고 selection은 유니버스 전체를 해석하므로 둘이 어긋난다.
    availability 봉투 없는 500은 소비자가 "무슨 일이 일어났는지"를 알 수 없게 만든다.
    """
    path, _, now = runtime
    strategy = operator_reader["strategies"][0]
    strategy["selection"] = {
        "capability": "cross_sectional",
        "instruments": ["BTC/USDT:USDT", "ETH/USDT:USDT"],
        "captured_at": now.isoformat(),
        "universe_snapshot_identity": "selection-1",
        "candidates": [],
        "selected": [],
        "held": [],
        "last_rebalance": None,
    }
    async with client_for(path) as client:
        response = await client.get("/api/v1/console/ETH/USDT:USDT/detail")
        assert response.status_code == 503, response.text
        assert response.json()["detail"]["reason"] == "instrument-not-selected"


@pytest.mark.asyncio
async def test_the_answer_comes_from_what_the_run_is_holding(runtime, operator_reader):
    """조회는 run이 건넨 문서를 그대로 답한다.

    저장본을 읽지 않는다는 것은 이제 테스트가 지킬 성질이 아니라 구조다 —
    읽을 저장본이 없다. 남은 것은 건넨 값이 나오는가다.
    """
    from ohlryn.server.console.operator import streams as operator_streams

    path, _root, _now = runtime
    live = {
        **operator_reader,
        "streams": {
            "market": {"availability": "available", "connection_state": "read-from-the-run"}
        },
    }

    async with client_for(path, current=lambda: live) as client:
        response = await client.get("/api/v1/console/streams/status")

    assert response.status_code == 200, response.text
    assert operator_streams(operator_reader) == []
    assert [entry["connection_state"] for entry in response.json()] == ["read-from-the-run"]


@pytest.mark.asyncio
async def test_a_run_that_has_not_finished_a_tick_says_so(runtime, operator_reader):
    """tick을 하나도 못 끝낸 run의 답은 빈 문서가 아니라 '없음'이다."""

    path, _root, _now = runtime

    async with client_for(path, current=lambda: None) as client:
        response = await client.get("/api/v1/console/streams/status")

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["reason"] == "stream-state-not-recorded"


@pytest.mark.asyncio
async def test_the_chart_is_drawn_from_the_rows_the_run_is_already_holding(
    runtime, operator_reader, operator_history
):
    """분석된 봉은 run이 이미 들고 있다. `since`/`limit`은 요청 때 좁힌다.

    어떤 요청이 어떻게 잘라 갔는지에 맞춰 두 번째 사본을 두면, 그 사본이 곧
    다른 질문에는 틀린 답이 된다.
    """
    path, _root, now = runtime

    async with client_for(path) as client:
        response = await client.get("/api/v1/console/BTCUSDT/candles?config=fixture")
        ahead = await client.get(
            f"/api/v1/console/BTCUSDT/candles?config=fixture&since={int(now.timestamp()) + 3600}"
        )

    assert response.status_code == 200, response.text
    assert [row["close"] for row in response.json()] == [111]
    # 원장 그대로가 아니라 분석된 행이라는 증거: signals가 실려 있다.
    assert response.json()[0]["signals"]["enter_long"] is True
    assert ahead.json() == []


@pytest.mark.asyncio
async def test_the_ledger_stays_readable_while_a_tick_is_in_flight(runtime, operator_reader):
    """tick이 도는 중에도 원장은 읽힌다.

    러너는 tick이 도는 동안 자기 상태를 `updating`으로 선언하고, 그 선언은
    간격의 절반가량을 차지한다. 조회가 그 선언만 보고 실패하면 디스크에
    멀쩡히 있는 원장을 두고 네 번에 한 번꼴로 "연결 끊김"이 뜬다.

    프로세스가 하나가 되면서 그 선언이 답하던 질문("다른 프로세스가 쓰는 중인가")
    자체가 사라졌다.
    """
    path, root, now = runtime
    await fill_trade(root, now, close=False)
    await publish_market(root, now)

    recorder = observing(root)
    await recorder.started(at=now, orders_enabled=False, heartbeat_interval_seconds=30)
    await recorder.running(at=now)
    await recorder.update_started(at=now)  # 이 시점부터 status는 `updating`이다

    async with client_for(path) as client:
        trades = await client.get("/api/v1/console/trades")
        positions = await client.get("/api/v1/console/positions")

    assert trades.status_code == 200, trades.text
    assert positions.status_code == 200, positions.text
    assert [row["pair"] for row in positions.json()] == ["BTC/USDT:USDT"]


@pytest.mark.asyncio
async def test_a_stopped_run_can_still_show_what_it_traded(runtime, operator_reader):
    """멈춘 run의 거래 내역은 그때 가장 보고 싶은 것이다.

    이건 원래도 되던 동작이고, 프로세스 상태 확인을 걷어내면서 깨지지 않았음을
    고정한다. 거래는 durable fact이라 그것을 남긴 프로세스가 살아 있는지와
    무관하다.
    """
    path, root, now = runtime
    await fill_trade(root, now, close=True)

    recorder = observing(root)
    await recorder.started(at=now, orders_enabled=False, heartbeat_interval_seconds=30)
    await recorder.running(at=now)
    from ohlryn.application.live.observation import RunCounters

    await recorder.stopped(at=now, counters=RunCounters())

    async with client_for(path) as client:
        response = await client.get("/api/v1/console/trades")

    assert response.status_code == 200, response.text
    assert [row["pair"] for row in response.json()] == ["BTC/USDT:USDT"]


@pytest.mark.asyncio
async def test_the_bot_app_serves_the_screen_beside_its_own_observation_routes(runtime):
    """한 프로세스가 자기 API 와 자기 화면의 API 를 함께 서빙한다.

    번역 계층이 프로세스 경계를 넘으려고 존재했는데 그 경계가 없어졌다. 여기서
    고정하는 것은 두 표면이 같은 앱 위에 있고, 앱을 세울 때 화면 쪽이 엔진 쪽을
    가리지 않는다는 것이다.
    """

    from ohlryn.server.app import create_app

    path, root, now = runtime
    await publish_market(root, now)
    app = create_app(
        "fixture-runtime",
        root,
        observations=_SOURCES["observations"],
        market=_SOURCES["market"],
        bot_config=path,
        workspace=path.parent,
        current=lambda: _CURRENT["document"],
        analyzed_rows=rows_accessor({}),
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/api/v1/snapshot")).status_code == 200
        assert (await client.get("/api/v1/market")).status_code == 404
        screen = await client.get("/api/v1/console/bots")

    assert screen.status_code == 200, screen.text
    assert [bot["pair"] for bot in screen.json()["bots"]] == ["BTC/USDT:USDT"]


async def test_trades_503_records_the_reason_on_the_http_request(runtime):
    from _hosted_observation import hosted_app

    from ohlryn.live.trace import TraceStage, trace_run

    path, root, _ = runtime
    (root / "trades.db").write_bytes(b"invalid SQLite artifact")
    app = hosted_app("fixture-runtime", root, bot_config=path, analyzed_rows=rows_accessor({}))
    records = []
    with trace_run(records.append):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/api/v1/console/trades")

    assert response.status_code == 503
    assert response.json()["detail"]["reason"] == "artifact-unreadable"
    (request,) = [row for row in records if row["stage"] == TraceStage.HTTP_REQUEST]
    assert request["attributes"]["http.route"] == "/api/v1/console/trades"
    assert request["attributes"]["http.response.status_code"] == 503
    assert request["attributes"]["ohlryn.api.unavailable_reason"] == "artifact-unreadable"


@pytest.mark.asyncio
async def test_the_screen_refuses_a_removed_live_sidecar(runtime, tmp_path):
    """화면의 라우트는 문서를 다시 읽는다 -- 그러므로 두 절반을 다 받아야 한다.

    라이브 문서에 venue 와 runtime 이 있는 봇에게 전략 문서만 건네면 여기서
    거절한다. 배포가 고른 바로 그 분리에서 화면이 안 열리는 것이므로, 조용한
    열화가 아니라 기능의 부재다.
    """

    from ohlryn.server.app import create_app

    path, root, now = runtime
    await publish_market(root, now)
    document = json.loads(path.read_text(encoding="utf-8"))
    live_path = tmp_path / "live.json"
    live_path.write_text(
        json.dumps(
            {
                "schema_version": document["schema_version"],
                "venue": document.pop("venue"),
                "runtime": document.pop("runtime"),
            }
        ),
        encoding="utf-8",
    )
    strategy_path = tmp_path / "strategy.json"
    strategy_path.write_text(json.dumps(document), encoding="utf-8")

    from ohlryn.application.live.errors import LiveConfigError

    with pytest.raises(LiveConfigError, match="live sidecar is no longer supported"):
        create_app(
            "fixture-runtime",
            root,
            observations=_SOURCES["observations"],
            market=_SOURCES["market"],
            bot_config=strategy_path,
            live_config=live_path,
            workspace=path.parent,
            current=lambda: _CURRENT["document"],
            analyzed_rows=rows_accessor({}),
        )


@pytest.mark.asyncio
async def test_a_deployment_that_serves_no_screen_does_not_carry_its_routes(runtime):
    """화면을 서빙하지 않는 배포에는 화면의 라우트가 없다.

    이 DTO 들은 한 소비자의 계약이다. 그 소비자가 없는 배포에까지 공개 표면으로
    따라붙으면, 엔진이 안 쓰이는 화면 모양에 묶인다.
    """

    from ohlryn.server.app import create_app

    path, root, now = runtime
    app = create_app(
        "fixture-runtime", root, observations=_SOURCES["observations"], market=_SOURCES["market"]
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/api/v1/snapshot")).status_code == 200
        assert (await client.get("/api/v1/console/bots")).status_code == 404


@pytest.mark.asyncio
async def test_the_screens_routes_are_behind_the_same_credentials_as_the_engines(runtime):
    """화면의 라우트도 엔진의 라우트와 같은 자격증명 뒤에 있다.

    이것들은 포지션·잔고·체결을 그대로 싣는다. 앱 옆에 따로 세우면 미들웨어가
    `/api/v1/` 로 매칭하는 범위 밖으로 나가고, 인증 없이 읽히는 표면이 생긴다.
    """

    from ohlryn.server.app import create_app

    path, root, now = runtime
    await publish_market(root, now)
    app = create_app(
        "fixture-runtime",
        root,
        observations=_SOURCES["observations"],
        market=_SOURCES["market"],
        access_token="monitor-access-token-for-tests-32",
        bot_config=path,
        workspace=path.parent,
        current=lambda: _CURRENT["document"],
        analyzed_rows=rows_accessor({}),
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        refused = await client.get("/api/v1/console/bots")
        allowed = await client.get(
            "/api/v1/console/bots",
            headers={"Authorization": "Bearer monitor-access-token-for-tests-32"},
        )

    assert refused.status_code == 401
    assert refused.json() == {"detail": "authentication required"}
    assert allowed.status_code == 200, allowed.text


def test_owning_the_screen_did_not_publish_it():
    """화면을 소유하기로 한 것이 그 화면을 공개 표면으로 올린 것은 아니다.

    이 15 라우트의 DTO 는 한 소비자의 어휘다. `ohlryn.server` 의 공개 export 에
    끼면 화면 문구 하나 고치는 일이 공개 계약을 바꾸는 일이 된다. 그래서 여기서
    고정하는 것은 넷이 그대로라는 것이다.
    """

    import ohlryn.server as server

    # `ApiService` 는 화면의 뷰가 아니라 embedder 가 앱을 호스팅하는 도구다 --
    # `create_app` 과 같은 부류라 공개 표면에 있다. 화면의 라우트는 그 목록에
    # 들어오지 않는다는 것이 이 테스트가 지키는 것이다.
    assert sorted(server.__all__) == [
        "ApiService",
        "ServedRuntime",
        "SnapshotDTO",
        "create_app",
        "require_operator",
    ]
    assert not hasattr(server, "create_router")


@pytest.mark.asyncio
async def test_indicator_availability_follows_the_data_not_the_chart_settings(
    runtime, operator_reader
):
    """지표가 "사용 가능"인지는 설정이 아니라 행이 정한다.

    차트 설정은 관측 문서에 남는다. 행은 남지 않는다 — run 이 물을 때 답한다.
    설정으로 판정하면 run 이 분석을 하나도 들고 있지 않아도 계속 available 이라
    답하고, 화면은 그 배지 아래에 지표 없는 캔들을 그린다. 배지가 틀린 화면은
    정직하게 unavailable 인 화면보다 원인을 찾기 어렵다.
    """

    path, _root, _now = runtime
    (path.parent / "fixture_strategy.py").write_text(
        'class FixtureStrategy:\n    charts = {"main_plot": {"dynamic_line": {"color": "blue"}}}\n'
    )

    async with client_for(path) as client:
        detail = await client.get("/api/v1/console/BTCUSDT/detail?config=fixture")
        info = await client.get("/api/v1/console/strategy/info")

    assert detail.status_code == 200, detail.text
    assert detail.json()["availability"]["chart_indicators"] == "available"
    assert info.status_code == 200, info.text
    assert info.json()[0]["availability"]["chart_indicators"] == "available"


@pytest.mark.asyncio
async def test_a_run_holding_no_analysis_says_so_instead_of_claiming_indicators(
    runtime, operator_reader
):
    """캔들 라우트가 그릴 분석이 없다고 답하는 바로 그 조건에서 unavailable 이라고 답한다.

    캔들 라우트와 같은 신호를 본다 — 그래야 배지와 화면이 갈리지 않는다.
    설정(`chart_config`)은 그대로 내려간다: 무엇을 그릴지는 아는데 그릴 것이
    없다는 뜻이고, 둘은 다른 질문이다.
    """

    path, root, now = runtime
    await publish_market(root, now)
    (path.parent / "fixture_strategy.py").write_text(
        'class FixtureStrategy:\n    charts = {"main_plot": {"dynamic_line": {"color": "blue"}}}\n'
    )
    # 같은 문서, 같은 차트 설정. 달라진 것은 run 이 분석을 들고 있지 않다는 것뿐.
    _SOURCES["analyzed_rows"] = rows_accessor({})

    async with client_for(path) as client:
        detail = await client.get("/api/v1/console/BTCUSDT/detail?config=fixture")
        info = await client.get("/api/v1/console/strategy/info")
        candles = await client.get("/api/v1/console/BTCUSDT/candles?config=fixture&limit=1")

    assert detail.json()["availability"]["chart_indicators"] == "unavailable"
    assert info.json()[0]["availability"]["chart_indicators"] == "unavailable"
    # 설정은 여전히 안다.
    assert detail.json()["chart_config"] == {"main_plot": {"dynamic_line": {"color": "blue"}}}
    # 그리고 캔들 라우트도 그릴 분석이 없다고 답한다 — 배지가 화면과 같은 말을 한다.
    assert candles.status_code == 503, candles.text
    assert candles.json()["detail"]["reason"] == "instrument-not-analysed"


@pytest.mark.asyncio
async def test_a_price_is_rounded_the_way_its_venue_says_to_round_it(runtime):
    """자릿수는 화면의 취향이 아니라 거래소가 말하는 종목 사실이다.

    모든 종목에 8 을 쓰고 있었다. 그래서 축과 현재가와 SL 라인이
    `77038.55069843` 로 렌더된다 — 그 거래소가 그렇게 호가하지 않는데도.
    """

    path, root, now = runtime
    await publish_market(root, now, price_precision=3)

    async with client_for(path) as client:
        bots = await client.get("/api/v1/console/bots")

    assert bots.status_code == 200, bots.text
    entry = bots.json()["bots"][0]
    assert entry["price_precision"] == 3


@pytest.mark.asyncio
async def test_a_venue_that_never_said_is_drawn_with_the_display_default(runtime):
    """모른다와 2 자리다는 다른 답이다. 엔진은 앞의 것을, 화면은 그릴 숫자를 받는다.

    엔진은 `None` 을 싣고 값을 지어내지 않는다. 표시 기본값은 화면의 라우트가
    고른다 -- 그 결정은 엔진의 관측에 섞이지 않는다.
    """

    path, root, now = runtime
    await publish_market(root, now)

    async with client_for(path) as client:
        bots = await client.get("/api/v1/console/bots")

    # 엔진이 들고 있는 것: 말해 주지 않았다.
    observed = _SOURCES["market"].snapshot.strategies.value[0].instruments[0]
    assert observed.price_precision is None
    # 화면이 받는 것: 그릴 수 있는 숫자.
    entry = bots.json()["bots"][0]
    assert entry["price_precision"] == 2


@pytest.mark.asyncio
async def test_the_universe_counts_analysed_instruments_from_what_the_run_publishes(
    runtime, operator_reader
):
    """`cached_pairs` 는 run 이 분석을 들고 있는 종목 수다.

    옛 계약이 `row_count` 였고 그 필드는 문서에서 사라졌다. 소비자가 따라오지
    못해 `/universe` 가 KeyError 로 500 을 냈다 — 교차 종목 전략을 쓰는 배포에서
    화면 한 칸이 아니라 라우트 전체가 죽는다. 세는 값 자체는 없어지지 않았다:
    종목마다 `analyzed` 로 실린다.
    """

    path, _root, now = runtime
    strategy = operator_reader["strategies"][0]
    # 아직 분석되지 않은 종목.
    strategy["instruments"].append({"instrument_id": "ETH/USDT:USDT", "analyzed": False})
    strategy["selection"] = {
        "capability": "cross_sectional",
        "instruments": ["BTC/USDT:USDT", "ETH/USDT:USDT"],
        "captured_at": now.isoformat(),
        "candidates": [],
        "selected": [],
        "held": [],
    }

    async with client_for(path) as client:
        response = await client.get("/api/v1/console/universe")

    assert response.status_code == 200, response.text
    assert response.json()["cached_pairs"] == 1


@pytest.mark.asyncio
async def test_an_instrument_analysed_yet_is_told_apart_from_one_that_is_not_ours(
    runtime, operator_reader
):
    """빈 창과 「우리 것이 아니다」는 다른 답이고, 다른 그림으로 이어진다.

    `None` 은 이 run 이 다루지 않는 종목이라 정본 캔들로 물러선다. `[]` 는 다루긴
    하는데 아직 분석이 없는 종목이라 빈 분석 차트가 된다. 배지는 둘 다
    `unavailable` 이다 — 어느 쪽도 지표를 싣지 않기 때문이고, 배지가 답하는 질문은
    그것 하나다.
    """

    path, root, now = runtime
    await publish_market(root, now)
    (path.parent / "fixture_strategy.py").write_text(
        'class FixtureStrategy:\n    charts = {"main_plot": {"dynamic_line": {"color": "blue"}}}\n'
    )
    # 다루는 종목인데 아직 프레임이 없다 -- 접근자가 빈 창으로 답한다.
    _SOURCES["analyzed_rows"] = rows_accessor({("fixture", "BTC/USDT:USDT"): []})

    async with client_for(path) as client:
        detail = await client.get("/api/v1/console/BTCUSDT/detail?config=fixture")
        info = await client.get("/api/v1/console/strategy/info")
        candles = await client.get("/api/v1/console/BTCUSDT/candles?config=fixture&limit=1")

    assert detail.json()["availability"]["chart_indicators"] == "unavailable"
    assert info.json()[0]["availability"]["chart_indicators"] == "unavailable"
    # unavailable 이 아니다: run 이 답했고, 그 답이 비어 있다.
    assert candles.status_code == 200, candles.text
    assert candles.json() == []


@pytest.mark.asyncio
async def test_asking_for_the_whole_window_still_names_a_ceiling(runtime, operator_reader):
    """`limit=0` 은 접근자에게 "전부" 이고, 화면은 차트를 열 때마다 그렇게 부른다.

    그 변환은 순수 파이썬이라 GIL 을 쥔다. 쥐고 있는 루프가 거래 tick 을 도는
    그 루프다. 예전에는 run 이 tick 마다 미리 변환해 캐시했고 요청은 그 캐시를
    잘랐다 — #144 가 그 비용을 걷어내면서 변환이 요청 쪽으로 왔다. 그래서 "전부"
    는 이 라우트가 이미 서명에 적어 둔 상한이어야 한다.
    """

    asked: list[int] = []

    def spy(strategy_id, instrument_id, *, since=None, limit=0):
        asked.append(limit)
        return []

    _SOURCES["analyzed_rows"] = spy

    async with client_for(path_of(runtime)) as client:
        await client.get("/api/v1/console/BTCUSDT/candles?config=fixture&limit=0")
        await client.get("/api/v1/console/BTCUSDT/candles?config=fixture&limit=250")

    assert asked == [5000, 250]


@pytest.mark.asyncio
async def test_the_badge_converts_one_row_rather_than_the_window(runtime, operator_reader):
    """배지는 "행이 있는가" 만 묻는다. 그 답에 창 전체를 변환할 이유가 없다.

    `/strategy/info` 는 전략마다 한 번씩 이걸 부른다. 한 행과 보유 프레임 전체는
    4ms 와 150-200ms 의 차이다.
    """

    asked: list[int] = []

    def spy(strategy_id, instrument_id, *, since=None, limit=0):
        asked.append(limit)
        return [{"date": "2026-01-01T00:00:00+00:00", "close": 1}]

    _SOURCES["analyzed_rows"] = spy
    (path_of(runtime).parent / "fixture_strategy.py").write_text("class FixtureStrategy: pass\n")

    async with client_for(path_of(runtime)) as client:
        await client.get("/api/v1/console/strategy/info")

    assert asked == [1]


@pytest.mark.asyncio
async def test_a_venue_that_quotes_whole_numbers_is_taken_at_its_word(runtime):
    """0 자릿수는 거래소가 실제로 줄 수 있는 답이고, "모른다" 가 아니다.

    둘을 하나의 참/거짓으로 읽으면 정수로 호가하는 종목이 표시 기본값 2 로
    렌더된다 -- 거래소가 그렇게 호가하지 않는데도.
    """

    path, root, now = runtime
    await publish_market(root, now, price_precision=0)

    async with client_for(path) as client:
        entry = (await client.get("/api/v1/console/bots")).json()["bots"][0]

    assert entry["price_precision"] == 0


@pytest.mark.asyncio
async def test_serving_the_screen_without_the_runs_rows_is_refused_at_assembly(runtime):
    """화면을 서빙한다고 해 놓고 행을 못 내놓는 배포는 조립 때 거절한다.

    `observations`·`market` 이 필수인 이유와 같다. 빠뜨림이 조용히 기능을 줄이는
    자리이기 때문이다 — 차트는 계속 그려지고 지표만 없어지므로, 원인이 배선에
    있다는 것을 아무것도 말해 주지 않는다.
    """

    from ohlryn.server.app import create_app

    path, root, _now = runtime
    common = {
        "observations": _SOURCES["observations"],
        "market": _SOURCES["market"],
        "bot_config": path,
        "workspace": path.parent,
    }

    with pytest.raises(ValueError, match="analyzed_rows"):
        create_app("fixture-runtime", root, **common)

    # 화면을 서빙하지 않는 배포는 그대로 조립된다 -- 규칙은 `bot_config` 에 붙는다.
    create_app(
        "fixture-runtime", root, observations=common["observations"], market=common["market"]
    )


@pytest.mark.asyncio
async def test_the_app_hands_the_console_the_whole_run(runtime):
    """조립이 run 의 네 조각을 하나로 담는다.

    `ServedRuntime` 은 "이 서버가 답하는 run" 을 뜻하는데 절반만 들고 있었고,
    나머지 절반은 그 옆을 따라 느슨한 인자로 흘렀다. 그래서 세 조각만 건네도
    아무 계층도 알아채지 못했다. 여기서 고정하는 것은 조립이 넷 다 담는다는
    것이다 -- 빠지면 화면이 조용히 줄어드는 자리이므로, 그 사실을 화면 응답이
    아니라 조립 결과에서 본다.
    """

    from ohlryn.server.app import create_app

    path, root, _now = runtime

    def accessor(strategy_id, instrument_id, *, since=None, limit=0):
        return []

    app = create_app(
        "fixture-runtime",
        root,
        observations=_SOURCES["observations"],
        market=_SOURCES["market"],
        bot_config=path,
        workspace=path.parent,
        current=lambda: _CURRENT["document"],
        analyzed_rows=accessor,
    )

    registered = app.state.served_runtime
    assert registered.reader is _SOURCES["observations"]
    assert registered.market is _SOURCES["market"]
    assert registered.analyzed_rows is accessor
    assert registered.current is not None and registered.current() is _CURRENT["document"]


async def test_reference_legacy_file_is_unverified_and_keeps_last_data_time(runtime):
    path, root, now = runtime
    refs = root.parent / "references"
    refs.mkdir()
    (refs / "fixture.ref.json").write_text(
        json.dumps(
            {
                "trades": [],
                "trade_mdd": -3.25,
                "data_end": "2026-08-04T17:00:00+00:00",
                "generated_at": now.isoformat(),
            }
        )
    )
    async with client_for(path, reference_directory=refs) as client:
        response = await client.get(
            "/api/v1/console/risk_status?config=fixture&include_trades=step1"
        )
    assert response.status_code == 200
    status = response.json()
    assert status["availability"]["reference"] == "unverified"
    assert status["reference_reason"] == "reference-provenance-missing"
    assert status["ref_data_end"] == "2026-08-04T17:00:00+00:00"
    assert status["reference_drawdown_pct"] is None
    assert status["vanilla_trades"] is None


async def test_reference_identity_staleness_and_refresh_failure_hide_performance(runtime):
    path, root, now = runtime
    refs = root.parent / "references"
    refs.mkdir()
    artifact = {
        **reference_metadata(path, now - timedelta(minutes=5)),
        "trades": [],
        "trade_mdd": -3.25,
    }
    file = refs / "fixture.ref.json"
    async with client_for(path, reference_directory=refs) as client:
        wrong = json.loads(json.dumps(artifact))
        wrong["identity"]["exchange"] = "bybit"
        file.write_text(json.dumps(wrong))
        status = (await client.get("/api/v1/console/risk_status?config=fixture")).json()
        assert status["availability"]["reference"] == "mismatch"
        assert status["reference_drawdown_pct"] is None
        stale = json.loads(json.dumps(artifact))
        old = now.replace(minute=0, second=0, microsecond=0) - timedelta(days=7)
        stale["data_start"] = (old - timedelta(days=1)).isoformat()
        stale["data_end"] = old.isoformat()
        stale["coverage"]["series"][0].update(
            last_open=(old - timedelta(hours=1)).isoformat(), last_close=old.isoformat()
        )
        file.write_text(json.dumps(stale))
        status = (await client.get("/api/v1/console/risk_status?config=fixture")).json()
        assert status["availability"]["reference"] == "stale"
        assert status["ref_data_end"] == old.isoformat()
        file.write_text(json.dumps(artifact))
        (refs / "fixture.failure.json").write_text(
            json.dumps(
                {
                    "identity": artifact["identity"],
                    "attempted_at": now.isoformat(),
                    "complete": False,
                    "reason": "HTTP 403 funding",
                }
            )
        )
        status = (await client.get("/api/v1/console/risk_status?config=fixture")).json()
        assert status["reference_reason"] == "reference-refresh-failed"
        assert status["reference_drawdown_pct"] is None
        assert status["reference_failure"]["reason"] == "HTTP 403 funding"


def count_whole_ledger_reads(monkeypatch) -> list[object]:
    """Every read of the whole ledger from here on, one entry per read.

    Counted at the one function every whole-ledger read goes through -- the
    snapshot reader and the router's own `trades()` both reach it -- so a route
    that still pays for the whole ledger is caught whichever path it took.
    """

    from ohlryn.application.live import trade_store

    calls: list[object] = []
    read = trade_store._read_live_trade_snapshot

    def counted(path):
        calls.append(path)
        return read(path)

    monkeypatch.setattr(trade_store, "_read_live_trade_snapshot", counted)
    return calls


@pytest.mark.asyncio
async def test_polled_console_routes_answer_without_reading_the_whole_ledger(runtime, monkeypatch):
    """BotDetail이 5초마다 묻는 값들은 원장 전체를 읽지 않고 나온다.

    `market()`은 tick 주기만, `active_orders()`·`grids()`는 코디네이터의 주문만,
    `dashboard()`는 열린 포지션만 쓴다. 예전에는 넷 다 관측 스냅샷 전체 --
    지금까지 기록된 모든 거래와 거래당 쿼리 셋 -- 를 만들어 그중 한 값을 꺼냈다.
    닫힌 거래를 하나 같이 두는 것은, 답이 열린 거래만으로 나온다는 것을 보이기
    위해서다.
    """

    from ohlryn.live import ExecutionOrderRole, ExecutionOrderSnapshot, ExecutionStatus, OrderSide
    from ohlryn.models.trade import OrderType, PositionSide, Trade

    path, root, now = runtime
    await publish_market(root, now)
    await fill_trade(root, now)
    store = SqliteTradeStore(root / "trades.db")
    try:
        await store.save_trade(
            Trade(
                pair="ETH/USDT:USDT",
                strategy_id="fixture",
                side=PositionSide.SHORT,
                entry_date=now - timedelta(days=2),
                entry_price=50,
                stake_amount=50,
                amount=1,
                leverage=1,
                is_open=False,
                exit_date=now - timedelta(days=1),
                exit_price=40,
                pnl=10,
            )
        )
    finally:
        store.close()
    resting(
        root,
        ExecutionOrderSnapshot(
            client_order_id="fixture:BTC_USDT_USDT:g:2:L:95",
            order_id="venue-limit",
            symbol="BTC/USDT:USDT",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            amount=3,
            price=95,
            reduce_only=False,
            role=ExecutionOrderRole.PRIMARY,
            strategy_id="fixture",
            status=ExecutionStatus.PENDING,
            cumulative_filled_quantity=0,
            cumulative_filled_quote=0,
            average_fill_price=0,
            created_at=now,
            updated_at=now,
            deadline=now + timedelta(hours=1),
            cancel_requested_at=None,
            last_fill_at=None,
            event_sequence=1,
            tag="2:L:95",
        ),
    )
    reads = count_whole_ledger_reads(monkeypatch)
    async with client_for(path) as client:
        bots = await client.get("/api/v1/console/bots")
        balance = await client.get("/api/v1/console/balance")
        grid = await client.get("/api/v1/console/grid_orders")

    assert reads == []
    assert bots.status_code == 200, bots.text
    assert bots.json()["open_position_count"] == 1
    assert bots.json()["bots"][0]["position_side"] == "LONG"
    assert bots.json()["bots"][0]["current_price"] == 110
    assert balance.status_code == 200, balance.text
    assert balance.json()["wallet_balance"] == 1000
    assert grid.status_code == 200, grid.text
    assert [(row["level"], row["order_id"], row["amount"]) for row in grid.json()] == [
        (2, "venue-limit", 3)
    ]


@pytest.mark.asyncio
async def test_risk_reference_is_parsed_once_until_the_file_changes(runtime, monkeypatch):
    """참조 파일은 바뀌었을 때만 다시 파싱한다.

    파일은 최대 64MB이고 화면은 10초마다 묻는다. 같은 파일을 매번 통째로
    파싱하던 것을, 연 파일의 inode·mtime·크기가 그대로면 지난 결과로 답하게
    했다. 바뀐 파일은 새 값으로 답해야 한다 -- producer처럼 이름 바꾸기로
    교체한 경우와, 손으로 제자리에서 고친 경우 둘 다.
    """

    import os

    from ohlryn.server.console import risk

    path, root, now = runtime
    references = root.parent / "references"
    references.mkdir()
    reference = references / "fixture.ref.json"
    document = {**reference_metadata(path, now), "trades": [], "trade_mdd": -3.25}
    reference.write_text(json.dumps(document))

    parsed: list[int] = []

    class CountingJson:
        @staticmethod
        def loads(raw, **kwargs):
            parsed.append(len(raw))
            return json.loads(raw, **kwargs)

    monkeypatch.setattr(risk, "json", CountingJson)

    async def drawdown(client):
        response = await client.get("/api/v1/console/risk_status?config=fixture")
        assert response.status_code == 200, response.text
        assert response.json()["availability"]["reference"] == "available"
        return response.json()["reference_drawdown_pct"]

    async with client_for(path, reference_directory=references) as client:
        assert await drawdown(client) == -3.25
        assert await drawdown(client) == -3.25
        assert len(parsed) == 1

        replacement = references / "fixture.ref.json.tmp"
        replacement.write_text(json.dumps({**document, "trade_mdd": -4.5}))
        os.replace(replacement, reference)
        assert await drawdown(client) == -4.5
        assert await drawdown(client) == -4.5
        assert len(parsed) == 2

        reference.write_text(json.dumps({**document, "trade_mdd": -12.75}))
        assert await drawdown(client) == -12.75
        assert len(parsed) == 3


@pytest.mark.asyncio
async def test_risk_reference_rewritten_in_place_at_the_same_size_is_read_again(runtime):
    """같은 크기로 제자리에서 다시 쓴 참조 파일도, 시각이 바뀌었으면 새 값으로 답한다.

    inode와 크기가 그대로이니 이 경우를 가르는 것은 수정 시각뿐이다. 캐시 키에서
    mtime이 빠지면 이전 문서의 값이 계속 나간다. 시각은 `os.utime`으로 직접
    옮겨 둔다 -- 파일시스템의 시각 해상도에 이 테스트를 맡기지 않는다.
    """

    import os

    path, root, now = runtime
    references = root.parent / "references"
    references.mkdir()
    reference = references / "fixture.ref.json"
    document = {**reference_metadata(path, now), "trades": [], "trade_mdd": -3.25}
    reference.write_text(json.dumps(document))
    first = reference.stat()

    async with client_for(path, reference_directory=references) as client:
        status = (await client.get("/api/v1/console/risk_status?config=fixture")).json()
        assert status["reference_drawdown_pct"] == -3.25

        reference.write_text(json.dumps({**document, "trade_mdd": -4.75}))
        os.utime(reference, ns=(first.st_atime_ns, first.st_mtime_ns + 5_000_000_000))
        rewritten = reference.stat()
        assert (rewritten.st_ino, rewritten.st_size) == (first.st_ino, first.st_size)

        status = (await client.get("/api/v1/console/risk_status?config=fixture")).json()
        assert status["reference_drawdown_pct"] == -4.75


def test_risk_status_keeps_a_summary_not_the_reference_it_read(runtime):
    """상태만 묻는 요청 뒤에 남는 것은 요약이지, 파일 크기에 비례하는 문서가 아니다.

    참조 파일은 전략마다 수십 MB이고, 파싱한 문서는 그 몇 배다. 그걸 프로세스가
    살아 있는 내내 전략 수만큼 들고 있으면 라이브 봇 서버의 메모리를 다 쓴다.
    거래 2000건(약 3MB) 문서로 재서, 요청 뒤에 남은 할당이 파일의 수십 분의 일도
    안 된다는 것을 고정한다.
    """

    import gc
    import tracemalloc

    from ohlryn.models.trade import PositionSide, Trade
    from ohlryn.reference import build_reference_identity
    from ohlryn.server.console.risk import read_reference_status

    path, root, now = runtime
    references = root.parent / "references"
    references.mkdir()
    rows = [
        Trade(
            pair="BTC/USDT:USDT",
            strategy_id="fixture",
            side=PositionSide.LONG,
            entry_date=now - timedelta(days=2, minutes=index),
            entry_price=100,
            stake_amount=100,
            amount=1,
            leverage=1,
            is_open=False,
            exit_date=now - timedelta(days=1),
            exit_price=110,
            pnl=10,
        ).to_dict()
        for index in range(4000)
    ]
    reference = references / "fixture.ref.json"
    reference.write_text(
        json.dumps(
            {
                **reference_metadata(path, now),
                "trades": rows,
                "equity_curve": [{"equity": 1000 + index} for index in range(2000)],
            }
        )
    )
    identity = build_reference_identity(json.loads(path.read_text()), "fixture-runtime", "fixture")

    gc.collect()
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        status = read_reference_status("fixture", references, expected_identity=identity)
        del status
        gc.collect()
        retained = tracemalloc.get_traced_memory()[0] - before
    finally:
        tracemalloc.stop()

    assert reference.stat().st_size > 2_000_000
    assert retained < 100_000, retained


def test_risk_trades_answer_is_the_one_whose_key_matched(runtime, monkeypatch):
    """마지막 거래 답은 키가 맞은 바로 그 항목에서 나온다.

    요청은 워커 스레드에서 돈다. 키를 비교한 뒤 칸을 다시 읽어 답을 꺼내면, 그
    사이 다른 요청이 넣은 답 -- 다른 페어나 다른 전략의 거래 -- 이 나간다. 비교
    도중에 칸을 바꿔치는 키로 그 틈을 결정적으로 연다.
    """

    from ohlryn.reference import build_reference_identity
    from ohlryn.server.console import risk

    path, root, now = runtime
    references = root.parent / "references"
    references.mkdir()
    (references / "fixture.ref.json").write_text(
        json.dumps({**reference_metadata(path, now), "trades": []})
    )
    identity = build_reference_identity(json.loads(path.read_text()), "fixture-runtime", "fixture")
    slot: list = [None]
    monkeypatch.setattr(risk, "_LAST_TRADES", slot)
    matched = ["matched"]
    other = ["another request's"]

    class Matches:
        def __eq__(self, _other):
            return True

    class SwapsWhileComparing(Matches):
        def __eq__(self, _other):
            slot[0] = ((Matches(),) * 5, other)
            return True

    slot[0] = ((SwapsWhileComparing(), *((Matches(),) * 4)), matched)
    status = read_reference_status_for(references, identity, pair="BTCUSDT")

    assert status["vanilla_trades"] == ["matched"]


def read_reference_status_for(references, identity, **kwargs):
    from ohlryn.server.console.risk import read_reference_status

    status = read_reference_status(
        "fixture", references, expected_identity=identity, include_trades="step1", **kwargs
    )
    assert status["availability"]["reference"] == "available", status["reference_reason"]
    return status


# --- C6: period-windowed candles, trades and reference trades ---------------


@contextlib.contextmanager
def _analyzed_fixture_btc(rows):
    """Publish an operator document for `fixture`/BTC and these analysed rows.

    The candle route refuses before it ever asks `analyzed_rows` unless the
    run has published at least one tick (`history`/`history_window` both read
    `operator()` first) -- so a period-window test needs this too, not just
    the accessor `operator_history`/`operator_reader` wire for the plain path.
    """

    data = {
        "strategies": [
            {
                "strategy_id": "fixture",
                "charts": {},
                "instruments": [{"instrument_id": "BTC/USDT:USDT", "analyzed": True}],
                "selection": {
                    "capability": "candle",
                    "instruments": ["BTC/USDT:USDT"],
                    "candidates": [],
                    "selected": [],
                    "held": [],
                },
            }
        ],
        "streams": {},
    }
    _CURRENT["document"] = data
    _SOURCES["analyzed_rows"] = rows_accessor({("fixture", "BTC/USDT:USDT"): rows})
    try:
        yield
    finally:
        _CURRENT["document"] = None
        _SOURCES["analyzed_rows"] = None


def _write_stored_candles(data_dir, instrument_id, label, opened, closes):
    """A stored seed file at the same path the live run's own seed reads."""

    import pandas as pd

    from ohlryn.backtest.engine.data import resolve_data_file
    from ohlryn.backtest.engine.market import MarketType

    file_path = resolve_data_file(
        instrument_id, label, data_dir=data_dir, exchange="binance", market_type=MarketType.CRYPTO
    )
    file_path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "date": opened,
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": [1.0] * len(closes),
        }
    ).to_feather(file_path)
    return file_path


@pytest.mark.asyncio
async def test_candles_period_window_merges_file_and_memory_with_memory_winning_at_the_boundary(
    runtime, monkeypatch, tmp_path
):
    """메모리가 비지 않은 뒤쪽은 메모리에서, 그 앞은 저장 파일에서 받아 하나로 잇는다."""

    import pandas as pd

    path, root, now = runtime
    monkeypatch.setenv("OHLRYN_ROOT", str(tmp_path / "ohlryn_root"))

    memory_start = datetime(2024, 1, 2, 21, tzinfo=UTC)
    # Memory retains hours 21-24; the request only covers up to (not including)
    # hour 24, so that last row must not survive the period's own end bound --
    # `since` alone would not stop it, as nothing asked memory for an upper one.
    memory_rows = [
        {
            "date": (memory_start + timedelta(hours=i)).isoformat(),
            "open": 200 + i,
            "high": 200 + i,
            "low": 200 + i,
            "close": 200 + i,
            "volume": 1,
        }
        for i in range(4)
    ]
    # The file covers hours 18-23; memory covers 21-23, so the file is only
    # asked for the 18-21 gap and the overlapping file rows must not survive.
    file_opened = pd.date_range(
        datetime(2024, 1, 2, 18, tzinfo=UTC), periods=6, freq="1h", tz="UTC"
    )
    file_closes = [float(100 + i) for i in range(6)]
    _write_stored_candles(
        tmp_path / "ohlryn_root" / "data", "BTC/USDT:USDT", "1h", file_opened, file_closes
    )

    start = int(file_opened[0].timestamp())
    end = int((memory_start + timedelta(hours=3)).timestamp())

    with _analyzed_fixture_btc(memory_rows):
        async with client_for(path) as client:
            response = await client.get(
                f"/api/v1/console/BTCUSDT/candles?config=fixture&start={start}&end={end}"
            )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["truncated"] is False
    rows = body["candles"]
    times = [row["time"] for row in rows]
    assert times == sorted(times)
    assert len(times) == len(set(times)), "memory and file rows duplicated at the boundary"
    assert len(rows) == 6
    assert times[0] == int(file_opened[0].timestamp())
    assert times[-1] == int((memory_start + timedelta(hours=2)).timestamp())
    # File-only bars (before memory's reach) have no indicators.
    assert rows[0]["indicators"] == {}
    # The boundary bar at hour 21 came from memory (close=200), not the file's
    # overlapping row at the same hour (close=103).
    boundary = next(row for row in rows if row["time"] == int(memory_start.timestamp()))
    assert boundary["close"] == 200


@pytest.mark.asyncio
async def test_candles_period_older_than_memory_asks_memory_for_only_that_period(
    runtime, monkeypatch, tmp_path
):
    """메모리보다 앞선 구간은 메모리에 그 구간만 묻고, 받은 것이 없으니 전부 파일에서 채운다.

    끝 경계 없이 묻던 때는 이 요청이 보유분 전체를 받아 dict로 만든 뒤 하나도 쓰지
    않았다. 접근자가 받은 경계와 돌려준 행 수로 그 변환이 사라졌음을 본다.
    """

    import pandas as pd

    path, root, now = runtime
    monkeypatch.setenv("OHLRYN_ROOT", str(tmp_path / "ohlryn_root"))
    memory_start = datetime(2024, 1, 2, 21, tzinfo=UTC)
    memory_rows = [
        {
            "date": (memory_start + timedelta(hours=i)).isoformat(),
            "open": 200 + i,
            "high": 200 + i,
            "low": 200 + i,
            "close": 200 + i,
            "volume": 1,
        }
        for i in range(4)
    ]
    file_opened = pd.date_range(
        datetime(2024, 1, 2, 0, tzinfo=UTC), periods=21, freq="1h", tz="UTC"
    )
    _write_stored_candles(
        tmp_path / "ohlryn_root" / "data",
        "BTC/USDT:USDT",
        "1h",
        file_opened,
        [float(100 + i) for i in range(21)],
    )
    start = int(file_opened[5].timestamp())
    end = int(file_opened[15].timestamp())

    asked = []
    with _analyzed_fixture_btc(memory_rows):
        inner = _SOURCES["analyzed_rows"]

        def spying(strategy_id, instrument_id, **bounds):
            rows = inner(strategy_id, instrument_id, **bounds)
            asked.append((bounds, len(rows)))
            return rows

        _SOURCES["analyzed_rows"] = spying
        async with client_for(path) as client:
            response = await client.get(
                f"/api/v1/console/BTCUSDT/candles?config=fixture&start={start}&end={end}"
            )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["truncated"] is False
    assert [row["time"] for row in body["candles"]] == [
        int(opened.timestamp()) for opened in file_opened[5:15]
    ]
    assert [row["close"] for row in body["candles"]] == [float(100 + i) for i in range(5, 15)]
    [(bounds, returned)] = [entry for entry in asked if "until" in entry[0]]
    assert bounds["until"] == datetime.fromtimestamp(end, UTC)
    assert returned == 0


@pytest.mark.asyncio
async def test_candles_period_with_no_file_and_nothing_retained_there_is_just_empty(
    runtime, monkeypatch, tmp_path
):
    """저장 파일이 없으면 그 구간은 빈 목록으로 답한다. 500이 아니다."""

    path, root, now = runtime
    monkeypatch.setenv("OHLRYN_ROOT", str(tmp_path / "ohlryn_root"))
    memory_start = datetime(2024, 1, 2, 21, tzinfo=UTC)

    start = int((memory_start - timedelta(hours=10)).timestamp())
    end = int(memory_start.timestamp())
    with _analyzed_fixture_btc([]):
        async with client_for(path) as client:
            response = await client.get(
                f"/api/v1/console/BTCUSDT/candles?config=fixture&start={start}&end={end}"
            )

    assert response.status_code == 200, response.text
    assert response.json() == {"candles": [], "truncated": False}


@pytest.mark.asyncio
async def test_candles_period_truncates_at_the_ceiling_and_says_so(runtime, monkeypatch, tmp_path):
    """기간 안의 메모리 행이 5,000을 넘으면 잘렸다고 응답에서 알린다."""

    path, root, now = runtime
    monkeypatch.setenv("OHLRYN_ROOT", str(tmp_path / "ohlryn_root"))
    window_start = datetime(2024, 1, 1, tzinfo=UTC)
    many_rows = [
        {
            "date": (window_start + timedelta(minutes=i)).isoformat(),
            "open": 1,
            "high": 1,
            "low": 1,
            "close": 1,
            "volume": 1,
        }
        for i in range(5001)
    ]
    start = int(window_start.timestamp())
    end = int((window_start + timedelta(minutes=6000)).timestamp())
    with _analyzed_fixture_btc(many_rows):
        async with client_for(path) as client:
            response = await client.get(
                f"/api/v1/console/BTCUSDT/candles?config=fixture&start={start}&end={end}"
            )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["truncated"] is True
    rows = body["candles"]
    assert len(rows) == 5000
    # Kept from the recent (end-ward) side -- the same side a truncated
    # stored-file gap keeps -- so the dropped bar is the period's oldest one.
    assert rows[0]["time"] == int((window_start + timedelta(minutes=1)).timestamp())
    assert rows[-1]["time"] == int((window_start + timedelta(minutes=5000)).timestamp())


@pytest.mark.asyncio
async def test_candles_period_reaches_memory_rows_at_the_start_of_a_long_retained_window(
    runtime, monkeypatch, tmp_path
):
    """메모리 보관이 5,000봉을 넘게 길어도 start 쪽 구간의 메모리 행을 놓치지 않는다 (C6-R S-M2).

    `analyzed_rows(since=start, limit=N)`은 since 이후 "최신" N개를 준다 --
    기간의 끝(end)이 아니라 지금(now)에 가까운 쪽이다. 보관이 요청 구간보다
    길면 그 N개가 통째로 end 밖에 있어 기간 안의 메모리 행이 사라진다.
    """

    path, root, now = runtime
    monkeypatch.setenv("OHLRYN_ROOT", str(tmp_path / "ohlryn_root"))
    window_start = datetime(2024, 1, 1, tzinfo=UTC)
    # Memory retains 6,000 hourly bars -- more than the request ceiling --
    # reaching well past the 1,000-hour period this request actually asks for.
    long_memory = [
        {
            "date": (window_start + timedelta(hours=i)).isoformat(),
            "open": i,
            "high": i,
            "low": i,
            "close": i,
            "volume": 1,
        }
        for i in range(6000)
    ]
    start = int(window_start.timestamp())
    end = int((window_start + timedelta(hours=1000)).timestamp())
    with _analyzed_fixture_btc(long_memory):
        async with client_for(path) as client:
            response = await client.get(
                f"/api/v1/console/BTCUSDT/candles?config=fixture&start={start}&end={end}"
            )

    assert response.status_code == 200, response.text
    body = response.json()
    rows = body["candles"]
    assert body["truncated"] is False
    assert len(rows) == 1000
    assert rows[0]["time"] == int(window_start.timestamp())
    assert rows[-1]["time"] == int((window_start + timedelta(hours=999)).timestamp())


@pytest.mark.asyncio
async def test_candles_period_caps_the_file_side_too_and_keeps_the_recent_end(
    runtime, monkeypatch, tmp_path
):
    """파일 구간도 남은 예산으로 자르고, 메모리에 가까운(최근) 쪽을 남긴다 (C6-R S-C1).

    고친 전에는 파일 쪽 변환에 상한이 없어, 큰 기간 요청 하나로 파일의 수십만
    행이 이벤트 루프 위에서(스레드로 나가는 것은 읽기뿐) dict로 변환됐다.
    """

    import pandas as pd

    path, root, now = runtime
    monkeypatch.setenv("OHLRYN_ROOT", str(tmp_path / "ohlryn_root"))

    memory_start = datetime(2025, 1, 1, tzinfo=UTC)
    memory_rows = [
        {
            "date": (memory_start + timedelta(hours=i)).isoformat(),
            "open": 900 + i,
            "high": 900 + i,
            "low": 900 + i,
            "close": 900 + i,
            "volume": 1,
        }
        for i in range(100)
    ]
    # The file holds far more than the 4,900-bar budget remaining after
    # memory's 100 rows -- the requested period spans all 6,000 of its bars.
    file_opened = pd.date_range(
        memory_start - timedelta(hours=6000), periods=6000, freq="1h", tz="UTC"
    )
    file_closes = [float(i) for i in range(6000)]
    _write_stored_candles(
        tmp_path / "ohlryn_root" / "data", "BTC/USDT:USDT", "1h", file_opened, file_closes
    )

    start = int(file_opened[0].timestamp())
    end = int((memory_start + timedelta(hours=100)).timestamp())
    with _analyzed_fixture_btc(memory_rows):
        async with client_for(path) as client:
            response = await client.get(
                f"/api/v1/console/BTCUSDT/candles?config=fixture&start={start}&end={end}"
            )

    assert response.status_code == 200, response.text
    body = response.json()
    rows = body["candles"]
    assert body["truncated"] is True
    assert len(rows) == 5000
    file_only = rows[: len(rows) - len(memory_rows)]
    assert len(file_only) == 4900
    # The kept file rows are the 4,900 most recent ones -- right up against
    # where memory begins -- not the 4,900 oldest.
    assert file_only[-1]["time"] == int((memory_start - timedelta(hours=1)).timestamp())
    assert file_only[0]["time"] == int((memory_start - timedelta(hours=4900)).timestamp())


@pytest.mark.asyncio
async def test_candles_period_skips_the_file_read_when_memory_alone_fills_the_ceiling(
    runtime, monkeypatch, tmp_path, caplog
):
    """메모리만으로 이미 상한을 채우면 파일을 읽지 않고도 잘렸음을 안다 (C6-R S-C1).

    파일을 실제로 읽었는지는 깨진 파일을 둬서 간접적으로 확인한다: 읽혔다면
    경고 로그가 남고, 건너뛰었다면 남지 않는다.
    """

    from ohlryn.backtest.engine.data import resolve_data_file
    from ohlryn.backtest.engine.market import MarketType

    path, root, now = runtime
    monkeypatch.setenv("OHLRYN_ROOT", str(tmp_path / "ohlryn_root"))

    memory_start = datetime(2025, 1, 1, tzinfo=UTC)
    full_memory = [
        {
            "date": (memory_start + timedelta(hours=i)).isoformat(),
            "open": i,
            "high": i,
            "low": i,
            "close": i,
            "volume": 1,
        }
        for i in range(5000)
    ]
    broken_path = resolve_data_file(
        "BTC/USDT:USDT",
        "1h",
        data_dir=tmp_path / "ohlryn_root" / "data",
        exchange="binance",
        market_type=MarketType.CRYPTO,
    )
    broken_path.parent.mkdir(parents=True, exist_ok=True)
    broken_path.write_bytes(b"not a feather file")

    start = int((memory_start - timedelta(hours=10)).timestamp())
    end = int((memory_start + timedelta(hours=5000)).timestamp())
    with _analyzed_fixture_btc(full_memory), caplog.at_level("WARNING"):
        async with client_for(path) as client:
            response = await client.get(
                f"/api/v1/console/BTCUSDT/candles?config=fixture&start={start}&end={end}"
            )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["truncated"] is True
    assert len(body["candles"]) == 5000
    assert "unreadable" not in caplog.text


@pytest.mark.asyncio
async def test_candles_rejects_a_since_that_is_explicitly_zero_combined_with_a_period(runtime):
    """`since=0`도 명시적으로 준 것이라 기간과 함께 오면 422다."""

    path, root, now = runtime
    with _analyzed_fixture_btc([]):
        async with client_for(path) as client:
            response = await client.get(
                "/api/v1/console/BTCUSDT/candles?config=fixture&since=0&start=1&end=2"
            )
    assert response.status_code == 422, response.text


@pytest.mark.asyncio
async def test_candles_rejects_an_end_outside_what_a_datetime_can_hold(runtime):
    """감당 못 할 epoch 값은 422다 -- fromtimestamp 오버플로로 500이 나지 않는다."""

    path, root, now = runtime
    with _analyzed_fixture_btc([]):
        async with client_for(path) as client:
            response = await client.get(
                "/api/v1/console/BTCUSDT/candles?config=fixture&start=0&end=99999999999999999999"
            )
    assert response.status_code == 422, response.text


@pytest.mark.asyncio
async def test_candles_period_rejects_since_and_a_one_sided_or_backwards_range(runtime):
    path, root, now = runtime
    with _analyzed_fixture_btc([]):
        async with client_for(path) as client:
            combined = await client.get(
                "/api/v1/console/BTCUSDT/candles?config=fixture&since=1&start=1&end=2"
            )
            assert combined.status_code == 422, combined.text

            one_sided = await client.get("/api/v1/console/BTCUSDT/candles?config=fixture&start=1")
            assert one_sided.status_code == 422, one_sided.text

            backwards = await client.get(
                "/api/v1/console/BTCUSDT/candles?config=fixture&start=10&end=5"
            )
            assert backwards.status_code == 422, backwards.text

            # No period params at all is still the legacy, unwrapped shape.
            legacy = await client.get("/api/v1/console/BTCUSDT/candles?config=fixture")
            assert legacy.status_code == 200, legacy.text
            assert legacy.json() == []


@pytest.mark.asyncio
async def test_pair_trades_period_keeps_only_trades_overlapping_it_including_open_ones(runtime):
    """기간과 겹치는 거래만 준다: 가로지르는 거래와 미청산 거래도 포함."""

    from ohlryn.application.live.trade_store import SqliteTradeStore
    from ohlryn.models.trade import PositionSide, Trade

    path, root, now = runtime
    period_start = now - timedelta(days=10)
    period_end = now - timedelta(days=5)

    def closed(entry_offset_days, exit_offset_days, pnl):
        return Trade(
            pair="BTC/USDT:USDT",
            strategy_id="fixture",
            side=PositionSide.LONG,
            entry_date=now - timedelta(days=entry_offset_days),
            entry_price=100,
            stake_amount=100,
            amount=1,
            leverage=1,
            is_open=False,
            exit_date=now - timedelta(days=exit_offset_days),
            exit_price=110,
            pnl=pnl,
        )

    before_period = closed(20, 15, 1)  # entirely before the period: excluded
    crosses_into_start = closed(12, 7, 2)  # exits inside the period: kept
    inside_period = closed(8, 6, 3)  # entirely inside the period: kept
    crosses_out_of_end = closed(6, 2, 4)  # enters inside, exits after: kept
    after_period = closed(3, 1, 5)  # entirely after the period: excluded

    def opened_at(entry_offset_days):
        return Trade(
            pair="BTC/USDT:USDT",
            strategy_id="fixture",
            side=PositionSide.LONG,
            entry_date=now - timedelta(days=entry_offset_days),
            entry_price=100,
            stake_amount=100,
            amount=1,
            leverage=1,
            is_open=True,
        )

    open_inside_period = opened_at(9)  # entered inside the period, never exited: kept
    open_after_period = opened_at(1)  # entered after the period ends: excluded

    store = SqliteTradeStore(root / "trades.db")
    try:
        for trade in (
            before_period,
            crosses_into_start,
            inside_period,
            crosses_out_of_end,
            after_period,
            open_inside_period,
            open_after_period,
        ):
            await store.save_trade(trade)
    finally:
        store.close()

    start = int(period_start.timestamp())
    end = int(period_end.timestamp())
    async with client_for(path) as client:
        response = await client.get(
            f"/api/v1/console/BTCUSDT/trades?config=fixture&start={start}&end={end}"
        )

    assert response.status_code == 200, response.text
    entry_times = {row["entry_time"] for row in response.json()}
    assert entry_times == {
        crosses_into_start.entry_date.isoformat(),
        inside_period.entry_date.isoformat(),
        crosses_out_of_end.entry_date.isoformat(),
        open_inside_period.entry_date.isoformat(),
    }


@pytest.mark.asyncio
async def test_risk_status_period_keeps_only_overlapping_reference_trades(runtime):
    """백테스트 거래도 기간과 겹치는 것만 준다. 기간이 없으면 전체를 그대로 준다."""

    from ohlryn.models.trade import PositionSide, Trade

    path, root, now = runtime
    references = root.parent / "references"
    references.mkdir()

    def trade(entry_offset_days):
        return Trade(
            pair="BTC/USDT:USDT",
            strategy_id="fixture",
            side=PositionSide.LONG,
            entry_date=now - timedelta(days=entry_offset_days),
            entry_price=100,
            stake_amount=100,
            amount=1,
            leverage=1,
            is_open=False,
            exit_date=now - timedelta(days=entry_offset_days - 1),
            exit_price=110,
            pnl=entry_offset_days,
        )

    inside = trade(8)
    outside = trade(20)
    document = {**reference_metadata(path, now), "trades": [inside.to_dict(), outside.to_dict()]}
    (references / "fixture.ref.json").write_text(json.dumps(document))

    period_start = now - timedelta(days=10)
    period_end = now - timedelta(days=5)
    async with client_for(path, reference_directory=references) as client:
        windowed = await client.get(
            "/api/v1/console/risk_status"
            f"?config=fixture&pair=BTCUSDT&include_trades=step1"
            f"&start={int(period_start.timestamp())}&end={int(period_end.timestamp())}"
        )
        assert windowed.status_code == 200, windowed.text
        windowed_pnls = {t["pnl"] for t in windowed.json()["vanilla_trades"]}
        assert windowed_pnls == {8}

        unwindowed = await client.get(
            "/api/v1/console/risk_status?config=fixture&pair=BTCUSDT&include_trades=step1"
        )
        assert unwindowed.status_code == 200, unwindowed.text
        unwindowed_pnls = {t["pnl"] for t in unwindowed.json()["vanilla_trades"]}
        assert unwindowed_pnls == {8, 20}


def test_a_trades_risk_is_computed_from_the_account_it_was_entered_against():
    """risk_pct는 저장하지 않고 진입 시점 계정으로 읽을 때마다 계산한다.

    그 전에 쓴 거래는 기록 당시의 custom_data 값을 그대로 보인다.
    """

    from types import SimpleNamespace

    from ohlryn.models.trade import PositionSide, Trade
    from ohlryn.server.console.stats import position, trade_history

    cost = SimpleNamespace(commission=None, funding=None)
    trade = Trade(
        pair="BTC/USDT:USDT",
        entry_date=datetime(2026, 10, 5, tzinfo=UTC),
        entry_price=86_589.2,
        side=PositionSide.LONG,
        stake_amount=1_567.26452,
        amount=0.181,
        leverage=10,
        initial_stop_loss=86_020.3756028638,
        stop_loss=86_020.3756028638,
        entry_account_capital=10_340.20116548,
        entry_account_unrealized_pnl=-200.0,
        entry_capital_weight=1.0,
        strategy_id="breakout",
    )

    for payload in (trade_history(trade, cost), position(trade, 86_600.0, cost)):
        assert payload["risk_pct"] == pytest.approx(0.009957, abs=1e-6)
        assert payload["risk_pct_equity"] == pytest.approx(
            0.009957 * 10_340.20116548 / 10_140.20116548, abs=1e-6
        )

    legacy = Trade(
        pair="BTC/USDT:USDT",
        entry_date=datetime(2026, 9, 1, tzinfo=UTC),
        entry_price=100.0,
        side=PositionSide.LONG,
        stake_amount=10.0,
        amount=1.0,
        leverage=10,
        initial_stop_loss=99.0,
        custom_data={"risk_pct": 0.012},
    )
    assert trade_history(legacy, cost)["risk_pct"] == 0.012
    assert trade_history(legacy, cost)["risk_pct_equity"] is None

    unstopped = Trade(
        pair="BTC/USDT:USDT",
        entry_date=datetime(2026, 10, 5, tzinfo=UTC),
        entry_price=100.0,
        side=PositionSide.LONG,
        stake_amount=10.0,
        amount=1.0,
        leverage=1,
        entry_account_capital=1_000.0,
        custom_data={"risk_pct": 0.5},
    )
    # Recorded but with no stop: no risk, and not the stale ratio either.
    assert trade_history(unstopped, cost)["risk_pct"] is None


async def _hold_manually(root, now) -> None:
    from ohlryn.application.live.position_ledger import LivePositionLedger

    store = SqliteTradeStore(root / "trades.db")
    try:
        await LivePositionLedger(store).adopt(
            "BTC/USDT:USDT",
            0.5,
            price=100,
            at=now - timedelta(minutes=30),
            client_order_id="manual-adopt:1",
        )
    finally:
        store.close()


@pytest.mark.asyncio
async def test_the_operators_own_holding_is_not_a_strategy_position_or_trade(runtime):
    """수동 보유분은 전략 포지션·거래·성과에 섞이지 않고 따로 보인다."""

    path, root, now = runtime
    await publish_market(root, now)
    await fill_trade(root, now)
    await _hold_manually(root, now)
    async with client_for(path) as client:
        positions = (await client.get("/api/v1/console/positions")).json()
        trades = (await client.get("/api/v1/console/trades")).json()
        bots = (await client.get("/api/v1/console/bots")).json()

    assert [position["strategy_id"] for position in positions] == ["fixture"]
    assert {trade["strategy_id"] for trade in trades} == {"fixture"}
    assert bots["open_position_count"] == 1


@pytest.mark.asyncio
async def test_manual_section_is_the_runs_own_and_unavailable_before_it_observed(runtime):
    path, _, _ = runtime
    manual = {
        "owner": "manual",
        "instruments": ["BTC/USDT:USDT"],
        "observed_at": "2026-10-13T11:40:00+00:00",
        "holdings": [],
        "residuals": [
            {
                "instrument_id": "BTC/USDT:USDT",
                "residual": 0.002,
                "strategies": -1.028,
                "manual": 0.0,
                "venue": -1.026,
                "entries_held": True,
            }
        ],
    }
    async with client_for(path, current=lambda: None) as client:
        before = await client.get("/api/v1/console/manual")
    async with client_for(path, current=lambda: {"strategies": [], "manual": manual}) as client:
        after = await client.get("/api/v1/console/manual")

    assert before.status_code == 503
    assert after.status_code == 200, after.text
    assert after.json() == manual


@pytest.mark.asyncio
async def test_what_the_bot_waits_on_a_person_for_is_one_list_of_records(runtime, tmp_path):
    """원장·계좌 불일치와 거부된 기준 데이터를 사람이 고를 수 있는 기록 하나로 읽는다."""

    from ohlryn.application.attention import attention_path, write_attention

    path, root, _ = runtime
    manual = {
        "residuals": [
            {
                "instrument_id": "RWM",
                "residual": -24.0,
                "strategies": 47.0,
                "manual": 0.0,
                "venue": 23.0,
                "entries_held": True,
            }
        ]
    }
    from ohlryn.application.attention import account_taken, attention_store_key

    taken = account_taken(
        symbol="TQQQ",
        ledger=10.0,
        account=20.0,
        at=datetime(2026, 12, 1, tzinfo=UTC),
        split="2-for-1 split",
        average_price=50.0,
    )
    store = SqliteTradeStore(root / "trades.db")
    try:
        await store.set_kv(attention_store_key("TQQQ"), taken)
    finally:
        store.close()
    references = tmp_path / "attention-references"
    references.mkdir()
    refused = {"version": 1, "kind": "reference_data_rejected", "choices": ["adopt", "hold"]}
    write_attention(attention_path(references, "fixture"), refused)
    async with client_for(
        path,
        current=lambda: {"strategies": [], "manual": manual},
        reference_directory=references,
    ) as client:
        response = await client.get("/api/v1/console/attention")

    assert response.status_code == 200, response.text
    mismatch, engine, reference = response.json()["items"]
    assert mismatch["kind"] == "position_mismatch"
    assert mismatch["instruments"] == [{"instrument_id": "RWM", "ledger": 47.0, "venue": 23.0}]
    assert mismatch["choices"] == ["restate_split", "hold"]
    assert mismatch["restate_split"] == {
        "split": "1-for-2 reverse split with 0.5 share paid in cash",
        "ratio": "23/47",
        "expected_venue_amount": 23.0,
    }
    # What the bot ended itself, by taking the account's count: said, nothing to choose.
    assert engine["resolution"]["taken"] == "account_quantity"
    assert engine["choices"] == [] and engine["bot"]
    assert reference == refused


@pytest.mark.asyncio
async def test_a_trade_says_whether_the_operator_or_the_signal_opened_and_closed_it(runtime):
    """운영자가 연 거래는 신호 거래와 구분해 보인다. 비교에서 빼지는 않는다."""

    from ohlryn.application.live.position_ledger import LivePositionLedger
    from ohlryn.live import OrderSide

    path, root, now = runtime
    await publish_market(root, now)
    store = SqliteTradeStore(root / "trades.db")
    try:
        ledger = LivePositionLedger(store)
        await ledger.apply_fill(
            pair="BTC/USDT:USDT",
            strategy_id="fixture",
            side=OrderSide.BUY,
            quantity=1,
            price=100,
            at=now - timedelta(hours=2),
            order_id="in",
            client_order_id="in",
            tag="operator_manual_entry",
        )
        await ledger.apply_fill(
            pair="BTC/USDT:USDT",
            strategy_id="fixture",
            side=OrderSide.SELL,
            quantity=1,
            price=105,
            at=now - timedelta(hours=1),
            order_id="out",
            client_order_id="out",
            tag="exit_signal",
        )
    finally:
        store.close()
    async with client_for(path) as client:
        (trade,) = (await client.get("/api/v1/console/trades")).json()

    assert (trade["entry_origin"], trade["exit_origin"]) == ("operator", "signal")


class _ManualMarket:
    """Stands where the run's own answers about any instrument stand."""

    def __init__(self):
        self.asked = []

    async def search(self, query, limit):
        self.asked.append(("search", query, limit))
        return [{"instrument_id": "SOL/USDT:USDT", "strategy_id": None, "held": False}]

    async def quote(self, instrument):
        self.asked.append(("quote", instrument))
        return {"instrument_id": instrument, "price": 141.2, "leverage": None}

    async def candles(self, instrument, timeframe, limit):
        self.asked.append(("candles", instrument, timeframe, limit))
        return [{"time": 1, "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 3}]

    def leverage(self, instrument):
        self.asked.append(("leverage", instrument))
        return {"leverage": 3, "fixed_by": "strategy"}


@pytest.mark.asyncio
async def test_the_manual_screen_asks_the_run_about_any_instrument(runtime):
    path, _, _ = runtime
    market = _ManualMarket()
    async with client_for(path, registered=registered_for(path, manual_market=market)) as client:
        search = await client.get("/api/v1/console/manual/instruments", params={"q": "sol"})
        quote = await client.get(
            "/api/v1/console/manual/quote", params={"instrument": "SOL/USDT:USDT"}
        )
        candles = await client.get(
            "/api/v1/console/manual/candles",
            params={"instrument": "SOL/USDT:USDT", "timeframe": "4h", "limit": 50},
        )
        bad = await client.get(
            "/api/v1/console/manual/candles",
            params={"instrument": "SOL/USDT:USDT", "timeframe": "soon"},
        )
    async with client_for(path) as client:
        missing = await client.get("/api/v1/console/manual/instruments")

    assert search.json()[0]["instrument_id"] == "SOL/USDT:USDT"
    assert quote.json()["price"] == 141.2
    assert candles.json()[0]["close"] == 1.5
    assert market.asked == [
        ("search", "sol", 30),
        ("quote", "SOL/USDT:USDT"),
        ("candles", "SOL/USDT:USDT", "4h", 50),
    ]
    assert bad.status_code == 422
    assert missing.status_code == 503


@pytest.mark.asyncio
async def test_the_pair_detail_carries_the_leverage_binding_without_asking_the_venue(runtime):
    """페어 상세는 레버리지 바인딩을 run의 상태에서 싣고, 거래소 quote는 묻지 않는다."""

    path, root, now = runtime
    await publish_market(root, now)
    market = _ManualMarket()
    async with client_for(path, registered=registered_for(path, manual_market=market)) as client:
        detail = await client.get("/api/v1/console/BTCUSDT/detail?config=fixture")

    assert detail.status_code == 200, detail.text
    assert detail.json()["leverage_binding"] == {"leverage": 3, "fixed_by": "strategy"}
    assert market.asked == [("leverage", "BTC/USDT:USDT")]


@pytest.mark.asyncio
async def test_a_leverage_binding_that_cannot_be_read_leaves_the_detail_answering(runtime):
    """바인딩을 읽지 못해도 페어 상세는 답하고, 레버리지만 비운다."""

    path, root, now = runtime
    await publish_market(root, now)

    class _Unreadable(_ManualMarket):
        def leverage(self, instrument):
            raise ValueError("not bound")

    market = _Unreadable()
    async with client_for(path, registered=registered_for(path, manual_market=market)) as client:
        detail = await client.get("/api/v1/console/BTCUSDT/detail?config=fixture")

    assert detail.status_code == 200, detail.text
    assert detail.json()["leverage_binding"] is None


@pytest.mark.asyncio
async def test_a_venue_that_cannot_answer_the_manual_screen_is_said_to_be_unavailable(runtime):
    path, _, _ = runtime

    class _Failing(_ManualMarket):
        async def candles(self, instrument, timeframe, limit):
            raise RuntimeError("binance: Invalid interval")

        async def quote(self, instrument):
            raise KeyError(instrument)

    market = _Failing()
    async with client_for(path, registered=registered_for(path, manual_market=market)) as client:
        candles = await client.get(
            "/api/v1/console/manual/candles",
            params={"instrument": "SOL/USDT:USDT", "timeframe": "7m"},
        )
        quote = await client.get("/api/v1/console/manual/quote", params={"instrument": "NOPE"})
        zero = await client.get(
            "/api/v1/console/manual/candles",
            params={"instrument": "SOL/USDT:USDT", "timeframe": "0m"},
        )

    assert candles.status_code == 503
    assert candles.json()["detail"]["section"] == "manual_candles"
    assert candles.json()["detail"]["reason"] == "venue-error:RuntimeError"
    assert quote.status_code == 503
    assert zero.status_code == 422


def test_a_run_without_a_ledger_yet_has_no_manual_risk_history(tmp_path):
    from ohlryn.application.live.trade_store import _read_manual_risk_events

    assert _read_manual_risk_events(tmp_path / "trades.db", None) == []


@pytest.mark.asyncio
async def test_a_manual_holdings_risk_history_and_the_closed_ones_are_read_from_the_ledger(
    runtime,
):
    path, root, _ = runtime
    store = SqliteTradeStore(root / "trades.db")

    def event(position_id, at, kind, risk_pct):
        return {
            "position_id": position_id,
            "symbol": "SOL/USDT:USDT",
            "side": "short",
            "at": at,
            "kind": kind,
            "cause": "dashboard",
            "quantity": 3.0,
            "average_price": 148.1,
            "stops": [{"price": 152.0, "quantity": 3.0}],
            "mark_price": 148.1,
            "capital": 4105.2,
            "unrealized_pnl": 12.4,
            "risk": 11.7,
            "risk_pct_capital": risk_pct,
            "risk_pct_equity": None,
            "coverage": 1.0,
        }

    try:
        await store.record_manual_risk_event(
            event(100, "2026-10-11T14:02:00+00:00", "sl_set", 0.0029)
        )
        await store.record_manual_risk_event(
            event(100, "2026-10-12T02:15:00+00:00", "closed", None)
        )
        await store.record_manual_risk_event(
            event(101, "2026-10-12T09:14:00+00:00", "opened", 0.01)
        )
    finally:
        store.close()
    async with client_for(path) as client:
        risk = (await client.get("/api/v1/console/manual/risk", params={"position_id": 100})).json()
        history = (await client.get("/api/v1/console/manual/history")).json()

    assert [e["kind"] for e in risk] == ["sl_set", "closed"]
    assert risk[0]["stops"] == [{"price": 152.0, "quantity": 3.0}]
    assert [row["position_id"] for row in history] == [100]
    assert history[0]["max_risk_pct_capital"] == pytest.approx(0.0029)


@pytest.mark.asyncio
async def test_the_bot_list_carries_the_manual_summary_and_the_blocks_in_force(runtime):
    path, _, _ = runtime
    document = {
        "strategies": [
            {
                "strategy_id": "fixture",
                "instruments": [{"instrument_id": "BTC/USDT:USDT", "analyzed": True}],
                "selection": {
                    "capability": "candle",
                    "instruments": ["BTC/USDT:USDT"],
                    "candidates": [],
                    "selected": [],
                    "held": [],
                },
            }
        ],
        "manual": {
            "holdings": [
                {"instrument_id": "ETH/USDT:USDT", "risk": {"amount": 20.0}},
                {"instrument_id": "PAXG/USDT:USDT", "risk": {"amount": -3.0}},
            ],
            "orders": [{"client_order_id": "x"}],
            "residuals": [],
        },
        "streams": {},
        "entry_blocks": [
            {"block_id": 1, "scope": "bot", "target": None, "status": "active"},
            {"block_id": 0, "scope": "bot", "target": None, "status": "ended"},
        ],
    }
    async with client_for(path, current=lambda: document) as client:
        bots = (await client.get("/api/v1/console/bots")).json()
        blocks = (await client.get("/api/v1/console/entry_blocks")).json()

    # A stop past the entry locks profit and adds nothing to the risk.
    assert bots["manual"] == {"positions": 2, "orders": 1, "review": 0, "sl_risk": 20.0}
    assert [block["block_id"] for block in bots["entry_blocks"]] == [1]
    assert [block["block_id"] for block in blocks] == [1, 0]


async def test_manual_chart_routes_are_optional_validated_reads(runtime):
    from ohlryn.application.live.manual_chart import ManualChartRead

    path, _, _ = runtime
    market = _ManualMarket()

    class Venue:
        async def fetch_chart_candles(self, instrument, timeframe, *, limit, before):
            return {"candles": [], "has_more": False, "boundary_reason": "fixture_start"}

    market.chart = ManualChartRead(Venue(), venue_id="bybit", canonical=str)
    async with client_for(path, registered=registered_for(path, manual_market=market)) as client:
        cap = await client.get(
            "/api/v1/console/manual/chart/capabilities", params={"instrument": "BTC"}
        )
        assert cap.status_code == 200
        assert len(cap.json()["indicators"]) == 102
        candles = await client.get(
            "/api/v1/console/manual/chart/candles",
            params={"instrument": "BTC", "timeframe": "1M", "before": 1800000000},
        )
        assert candles.status_code == 200
        assert candles.json()["has_more"] is False
        bad = await client.get(
            "/api/v1/console/manual/chart/candles", params={"instrument": "BTC", "timeframe": "10m"}
        )
        assert bad.status_code == 422
        assert bad.json()["detail"]["code"] == "unsupported_timeframe"
        invalid = await client.get(
            "/api/v1/console/manual/chart/indicators",
            params={
                "instrument": "BTC",
                "start": 1,
                "end": 10,
                "specs": json.dumps([{"id": "sma", "instance_id": "x", "params": {"length": 0}}]),
            },
        )
        assert invalid.status_code == 422
    del market.chart
    async with client_for(path, registered=registered_for(path, manual_market=market)) as client:
        missing = await client.get(
            "/api/v1/console/manual/chart/capabilities", params={"instrument": "BTC"}
        )
        assert missing.status_code == 404
        assert (
            await client.get("/api/v1/console/manual/candles", params={"instrument": "BTC"})
        ).status_code == 200


@pytest.mark.asyncio
async def test_manual_chart_reads_actual_fills_apart_from_strategy_and_registration(runtime):
    from ohlryn.models.trade import Order, OrderType, PositionEffect, PositionSide, Trade

    path, root, now = runtime
    store = SqliteTradeStore(root / "trades.db")
    trade = Trade(
        pair="SOL/USDT:USDT",
        entry_date=now,
        entry_price=100,
        side=PositionSide.SHORT,
        amount=4,
        stake_amount=400,
        leverage=1,
        strategy_id="manual",
    )
    for index, (effect, price, amount, tag, filled) in enumerate(
        [
            (PositionEffect.OPEN, 100, 4, None, True),
            (PositionEffect.ADD, 101, 1, None, True),
            (PositionEffect.REDUCE, 98, 2, None, True),
            (PositionEffect.CLOSE, 97, 3, None, True),
            (PositionEffect.OPEN, 99, 1, "manual_adopt", True),
            (PositionEffect.CLOSE, 99, 1, "manual_release", True),
            (PositionEffect.ADD, 99, 1, None, False),
        ]
    ):
        trade.orders.append(
            Order(
                order_id=f"venue-{index}",
                client_order_id=f"manual-{index}",
                timestamp=now + timedelta(seconds=index),
                order_type=OrderType.LIMIT,
                position_effect=effect,
                symbol=trade.pair,
                side=trade.side,
                price=price - 1,
                avg_price=price,
                amount=amount,
                stake_amount=amount * price,
                tag=tag,
                is_filled=filled,
                realized_pnl=6 if effect is PositionEffect.REDUCE else 0,
            )
        )
    trade.is_open = False
    try:
        await store.save_trade(trade)
        strategy = Trade(
            pair=trade.pair,
            entry_date=now,
            entry_price=100,
            side=PositionSide.LONG,
            amount=1,
            stake_amount=100,
            leverage=1,
            strategy_id="fixture",
            orders=[trade.orders[0]],
        )
        await store.save_trade(strategy)
    finally:
        store.close()
    params = {
        "instrument": trade.pair,
        "start": int(now.timestamp()) - 1,
        "end": int(now.timestamp()) + 10,
    }
    async with client_for(path) as client:
        response = await client.get("/api/v1/console/manual/chart/fills", params=params)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["status"] == "ready"
        assert [row["effect"] for row in result["fills"]] == ["open", "add", "reduce", "close"]
        assert [row["price"] for row in result["fills"]] == [100, 101, 98, 97]
        assert [row["quantity"] for row in result["fills"]] == [4, 1, 2, 3]
        assert result["fills"][2]["realized_pnl"] == 6
        assert result["fills"][0]["realized_pnl"] is None
        assert result["fills"][0]["side"] == "short"
        assert len({row["id"] for row in result["fills"]}) == 4
        limited = (
            await client.get("/api/v1/console/manual/chart/fills", params={**params, "limit": 2})
        ).json()
        assert len(limited["fills"]) == 2 and limited["truncated"]
        window = (
            await client.get(
                "/api/v1/console/manual/chart/fills",
                params={**params, "start": int(now.timestamp()) + 2},
            )
        ).json()
        assert [row["effect"] for row in window["fills"]] == ["reduce", "close"]
        other = (
            await client.get(
                "/api/v1/console/manual/chart/fills",
                params={**params, "instrument": "BTC/USDT:USDT"},
            )
        ).json()
        assert other["fills"] == [] and not other["truncated"]


@pytest.mark.asyncio
async def test_manual_fills_distinguish_empty_unrecorded_and_unreadable_and_validate_window(
    runtime,
):
    path, root, now = runtime
    params = {
        "instrument": "SOL/USDT:USDT",
        "start": int(now.timestamp()) - 1,
        "end": int(now.timestamp()) + 1,
    }
    async with client_for(path) as client:
        empty = await client.get("/api/v1/console/manual/chart/fills", params=params)
        assert empty.json() == {"status": "ready", "fills": [], "truncated": False, "omitted": 0}
        invalid = await client.get(
            "/api/v1/console/manual/chart/fills", params={**params, "end": params["start"]}
        )
        assert invalid.status_code == 422
        (root / "trades.db").unlink()
        missing = await client.get("/api/v1/console/manual/chart/fills", params=params)
        assert missing.json()["status"] == "not-recorded"
        assert not (root / "trades.db").exists()  # The reader never creates a ledger.
        (root / "trades.db").write_text("unreadable ledger")
        broken = await client.get("/api/v1/console/manual/chart/fills", params=params)
        assert broken.status_code == 503
        assert broken.json()["detail"]["reason"] == "artifact-unreadable"


@pytest.mark.asyncio
async def test_manual_fills_keep_partial_execution_identity_and_report_missing_values(runtime):
    from ohlryn.models.trade import Order, OrderType, PositionEffect, PositionSide, Trade

    path, root, now = runtime
    store = SqliteTradeStore(root / "trades.db")
    trade = Trade(
        pair="SOL/USDT:USDT",
        entry_date=now,
        entry_price=100,
        side=PositionSide.LONG,
        amount=2,
        stake_amount=200,
        leverage=1,
        strategy_id="manual",
    )
    # Same venue/client/time is still two distinct partial fills.
    for effect, price in [
        (PositionEffect.OPEN, 100),
        (PositionEffect.ADD, 101),
        (PositionEffect.ADD, 0),
    ]:
        trade.orders.append(
            Order(
                order_id="same",
                client_order_id="same",
                timestamp=now,
                order_type=OrderType.LIMIT,
                position_effect=effect,
                symbol=trade.pair,
                side=trade.side,
                price=price,
                avg_price=price,
                amount=1,
                stake_amount=100,
            )
        )
    try:
        await store.save_trade(trade)
        await store.save_trade(trade)
    finally:
        store.close()
    async with client_for(path) as client:
        response = await client.get(
            "/api/v1/console/manual/chart/fills",
            params={
                "instrument": trade.pair,
                "start": int(now.timestamp()) - 1,
                "end": int(now.timestamp()) + 1,
            },
        )
    result = response.json()
    assert [row["price"] for row in result["fills"]] == [100, 101]
    assert len({row["id"] for row in result["fills"]}) == 2
    assert result["omitted"] == 1


async def test_manual_history_uses_durable_fills_even_when_risk_events_were_not_written(runtime):
    from datetime import timedelta

    from _control_fixtures import NOW, PAIR

    from ohlryn.application.live.position_ledger import LivePositionLedger
    from ohlryn.live import OrderSide

    path, root, _ = runtime
    store = SqliteTradeStore(root / "trades.db")
    ledger = LivePositionLedger(store)
    try:
        for index, side, price in [(1, OrderSide.BUY, 100), (2, OrderSide.SELL, 110)]:
            await ledger.attribute_external(
                PAIR,
                order_id=str(index),
                execution_id=str(index),
                side=side,
                cumulative_quantity=0.2,
                cumulative_quote=0.2 * price,
                at=NOW - timedelta(minutes=3 - index),
                provenance={
                    "origin": "venue_external",
                    "execution_id": str(index),
                    "fee_status": "unknown",
                },
            )
    finally:
        store.close()
    async with client_for(path) as client:
        history = (await client.get("/api/v1/console/manual/history")).json()
    assert len(history) == 1
    assert history[0]["origins"] == ["venue_external"]
    assert [o["provenance"]["origin"] for o in history[0]["fills"]] == ["venue_external"] * 2
    assert history[0]["realized_pnl"] == pytest.approx(2)
    assert history[0]["fees"] is None

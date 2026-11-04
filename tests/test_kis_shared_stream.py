"""KIS logical feeds share one account socket without sharing subscription ownership."""

import asyncio
import json
import logging

import pytest
from _kis_fixtures import initialized_client

from ohlryn.live import Secret


class Socket:
    def __init__(self):
        self.frames = asyncio.Queue()
        self.sent = []
        self.closed = False

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    async def recv(self):
        return await self.frames.get()

    async def close(self):
        self.closed = True

    async def pong(self, raw):
        pass

    def ack(self, stream, *, cipher=True):
        transaction, _, key = stream.partition(":")
        self.frames.put_nowait(
            json.dumps(
                {
                    "header": {"tr_id": transaction, "tr_key": key},
                    "body": {
                        "msg_cd": "OPSP0000",
                        "output": {"key": "fake-cipher", "iv": "fake-iv"} if cipher else {},
                    },
                }
            )
        )


async def until(predicate):
    async with asyncio.timeout(0.5):
        while not predicate():
            await asyncio.sleep(0)


@pytest.mark.parametrize("order_first", [True, False])
async def test_price_and_notice_share_socket_but_ack_and_close_are_independent(
    monkeypatch,
    order_first,
    caplog,
):
    import websockets

    caplog.set_level(logging.INFO)
    client, _ = await initialized_client(hts_id=Secret("fake-private-hts"))
    prices = client.market_stream(("AAPL",)).manager
    orders = client.order_stream().manager
    sockets = []

    async def connect(endpoint):
        socket = Socket()
        sockets.append(socket)
        return socket

    monkeypatch.setattr(websockets, "connect", connect)
    first, second = (orders, prices) if order_first else (prices, orders)
    try:
        await asyncio.gather(first.start(), second.start())
        assert len(sockets) == 1
        await prices.subscribe("HDFSCNT0:DNASAAPL")
        await orders.subscribe("H0GSCNI0:fake-private-hts")
        assert not prices.connected and not orders.connected
        sockets[0].ack("HDFSCNT0:DNASAAPL")
        await until(lambda: prices.connected)
        assert not orders.connected
        sockets[0].ack("H0GSCNI0:fake-private-hts", cipher=False)
        await asyncio.sleep(0.01)
        assert not orders.connected
        sockets[0].ack("H0GSCNI0:fake-private-hts")
        await until(lambda: orders.connected)
        assert client._shared_stream._subscription_deadline is None
        assert (await prices.get_subscription_status())["active"] == ["HDFSCNT0:DNASAAPL"]
        assert (await orders.get_subscription_status())["active"] == ["H0GSCNI0:fake-private-hts"]
        await first.stop()
        assert not sockets[0].closed
        assert second.connected
        await second.stop()
        assert sockets[0].closed
        assert "fake-private-hts" not in caplog.text
    finally:
        await asyncio.gather(prices.stop(), orders.stop())
        await client.close()


async def test_price_sync_leaves_notice_subscribed_and_dispatches_both_feeds(monkeypatch):
    import websockets
    from test_live_kis import _NOTICE_IV, _NOTICE_KEY, _encrypted, _notice_body

    from ohlryn.application.live.streams import MarkPriceCache, StreamedPrices
    from ohlryn.live import StreamData

    client, _ = await initialized_client(hts_id=Secret("fake-hts"))
    price_binding = client.market_stream(("AAPL", "SPY"))
    orders = client.order_stream().manager
    cache = MarkPriceCache()
    feed = StreamedPrices(price_binding, cache)
    socket = Socket()
    fills = []

    async def connect(endpoint):
        return socket

    def on_notice(event: StreamData):
        fills.extend(orders.parse_order_streams(event))

    monkeypatch.setattr(websockets, "connect", connect)
    try:
        orders.add_user_stream_event_handler("H0GSCNI0", on_notice)
        await orders.start()
        await orders.subscribe("H0GSCNI0:fake-hts")
        socket.ack("H0GSCNI0:fake-hts")
        await until(lambda: orders.connected)
        await feed.sync(("AAPL", "SPY"))
        for stream in price_binding.mark_price_streams.values():
            socket.ack(stream)
        await until(lambda: price_binding.manager.connected)
        await feed.sync(("SPY",))
        requests = [
            request["body"]["input"]
            for request in socket.sent
            if request["header"]["tr_type"] == "2"
        ]
        assert requests == [
            {
                "tr_id": "HDFSCNT0",
                "tr_key": price_binding.mark_price_streams["AAPL"].partition(":")[2],
            }
        ]
        assert orders.connected
        socket.frames.put_nowait(
            json.dumps(
                {
                    "header": {"tr_id": "H0GSCNI0", "tr_key": "fake-hts"},
                    "body": {
                        "msg_cd": "OPSP0000",
                        "output": {"key": _NOTICE_KEY, "iv": _NOTICE_IV},
                    },
                }
            )
        )
        socket.frames.put_nowait(f"1|H0GSCNI0|001|{_encrypted(_notice_body())}")
        price = [
            price_binding.mark_price_streams["SPY"].partition(":")[2],
            "SPY",
            "4",
            "20261020",
            "20261020",
            "100000",
            "",
            "",
            "100",
            "101",
            "99",
            "100",
        ] + ["0"] * 14
        socket.frames.put_nowait("0|HDFSCNT0|001|" + "^".join(price))
        await until(lambda: bool(fills) and "SPY" in cache._prices)
        assert fills[0].exec_qty > 0
        assert cache._prices["SPY"].price == 100
        await feed.close()
        assert orders.connected
        await orders.stop()
    finally:
        await client.close()


async def test_shared_cap_and_duplicate_subscription_are_account_wide(monkeypatch):
    import websockets

    from ohlryn.live.exchange.kis._stream import KisSubscriptionLimitReached

    client, _ = await initialized_client(hts_id=Secret("fake-hts"))
    prices = client.market_stream(("AAPL",)).manager
    orders = client.order_stream().manager
    socket = Socket()

    async def connect(endpoint):
        return socket

    monkeypatch.setattr(websockets, "connect", connect)
    try:
        await orders.start()
        await prices.start()
        await orders.subscribe("H0GSCNI0:fake-hts")
        for index in range(40):
            await prices.subscribe(f"HDFSCNT0:DNAS{index:04d}")
        assert await prices.subscribe("HDFSCNT0:DNAS0000") == -1
        assert len(socket.sent) == 41
        with pytest.raises(KisSubscriptionLimitReached):
            await prices.subscribe("HDFSCNT0:DNASOVER")
        assert len(socket.sent) == 41
    finally:
        await asyncio.gather(prices.stop(), orders.stop())
        await client.close()


async def test_recovery_restores_all_intent_once_and_announces_each_feed_after_its_ack(monkeypatch):
    import websockets
    from _kis_fixtures import approval_response

    client, session = await initialized_client(hts_id=Secret("fake-hts"))
    prices = client.market_stream(("AAPL",)).manager
    orders = client.order_stream().manager
    sockets = []
    epochs = [[], []]
    session.queue("/oauth2/Approval", approval_response("renewed-fake-approval"))

    async def connect(endpoint):
        socket = Socket()
        sockets.append(socket)
        return socket

    monkeypatch.setattr(websockets, "connect", connect)
    try:
        for manager, seen in zip((prices, orders), epochs, strict=True):
            manager.add_connection_listener(seen.append)
            await manager.start()
        for stream in ("HDFSCNT0:DNASAAPL", "HDFSCNT0:DNASSPY"):
            await prices.subscribe(stream)
            sockets[0].ack(stream)
        await orders.subscribe("H0GSCNI0:fake-hts")
        sockets[0].ack("H0GSCNI0:fake-hts")
        await until(lambda: prices.connected and orders.connected)
        await prices.unsubscribe("HDFSCNT0:DNASSPY")  # lost cancellation ACK
        sockets[0].frames.put_nowait(
            json.dumps(
                {
                    "header": {"tr_id": "HDFSCNT0", "tr_key": "DNASAAPL"},
                    "body": {"msg_cd": "OPSP0011", "msg1": "do not log a credential"},
                }
            )
        )
        await until(lambda: len(sockets) == 2 and len(sockets[1].sent) == 2)
        restored = {
            request["body"]["input"]["tr_id"] + ":" + request["body"]["input"]["tr_key"]
            for request in sockets[1].sent
        }
        assert restored == {"HDFSCNT0:DNASAAPL", "H0GSCNI0:fake-hts"}
        assert epochs == [[], []]
        sockets[1].ack("H0GSCNI0:fake-hts")
        await until(lambda: orders.connected)
        assert not prices.connected
        assert epochs == [[], [2]]
        sockets[1].ack("HDFSCNT0:DNASAAPL")
        await until(lambda: prices.connected)
        assert epochs == [[2], [2]]
        assert len([r for r in session.requests if r["path"] == "/oauth2/Approval"]) == 1
    finally:
        await asyncio.gather(prices.stop(), orders.stop())
        await client.close()


@pytest.mark.parametrize("cancel_ack_first", [True, False])
async def test_restart_consumer_before_cancel_ack_and_final_restart(monkeypatch, cancel_ack_first):
    import websockets

    client, _ = await initialized_client(hts_id=Secret("fake-hts"))
    prices = client.market_stream(("AAPL",)).manager
    orders = client.order_stream().manager
    sockets = []

    async def connect(endpoint):
        socket = Socket()
        sockets.append(socket)
        return socket

    monkeypatch.setattr(websockets, "connect", connect)
    try:
        await prices.start()
        await orders.start()
        await prices.subscribe("HDFSCNT0:DNASAAPL")
        sockets[0].ack("HDFSCNT0:DNASAAPL")
        await orders.subscribe("H0GSCNI0:fake-hts")
        sockets[0].ack("H0GSCNI0:fake-hts")
        await until(lambda: prices.connected and orders.connected)
        await orders.stop()
        await orders.start()
        await orders.subscribe("H0GSCNI0:fake-hts")
        assert not orders.connected
        assert len(sockets) == 1
        cancellation = json.dumps(
            {
                "header": {"tr_id": "H0GSCNI0", "tr_key": "fake-hts"},
                "body": {"msg_cd": "OPSP0002"},
            }
        )
        if cancel_ack_first:
            sockets[0].frames.put_nowait(cancellation)
        sockets[0].ack("H0GSCNI0:fake-hts")
        await until(lambda: orders.connected)
        if not cancel_ack_first:
            sockets[0].frames.put_nowait(cancellation)
            await until(
                lambda: not client._shared_stream.subscription_manager.pending_subscriptions
            )
        assert orders.connected
        assert prices.connected
        await asyncio.gather(prices.stop(), orders.stop())
        await orders.start()
        await orders.subscribe("H0GSCNI0:fake-hts")
        assert len(sockets) == 2
        assert not orders.connected
        sockets[1].ack("H0GSCNI0:fake-hts")
        await until(lambda: orders.connected)
    finally:
        await asyncio.gather(prices.stop(), orders.stop())
        await client.close()


async def test_twelve_prices_do_not_admit_exposure_before_notice_ack_and_account_audit(
    tmp_path,
    monkeypatch,
    demo_credentials,
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import websockets
    from test_live_kis_readiness import _application

    from ohlryn.live import OrderStreamBinding

    client, _ = await initialized_client(hts_id=Secret("fake-hts"))
    prices = client.market_stream(("AAPL",)).manager
    orders = client.order_stream().manager
    app = _application(tmp_path)
    app._order_binding = OrderStreamBinding(orders, ("H0GSCNI0",), ("H0GSCNI0:fake-hts",))
    app._account_audited_stream_epoch = 0
    app._coordinator = SimpleNamespace(orders=lambda: ())
    app._live_context = SimpleNamespace(ledger=object())
    audit = AsyncMock()
    monkeypatch.setattr(app, "_observe_account", audit)
    monkeypatch.setattr(app, "_reconcile_stream_gap", AsyncMock())
    socket = Socket()

    async def connect(endpoint):
        return socket

    monkeypatch.setattr(websockets, "connect", connect)
    try:
        await orders.start()
        await prices.start()
        await orders.subscribe("H0GSCNI0:fake-hts")
        for index in range(12):
            stream = f"HDFSCNT0:DNAS{index:04d}"
            await prices.subscribe(stream)
            socket.ack(stream)
        await until(lambda: prices.connected)
        assert len((await prices.get_subscription_status())["active"]) == 12
        await app._run_reconnected(app._clock.now(), (1,))
        assert not app._exposure_ready
        audit.assert_not_awaited()
        socket.ack("H0GSCNI0:fake-hts", cipher=False)
        await asyncio.sleep(0.01)
        await app._run_reconnected(app._clock.now(), (1,))
        audit.assert_not_awaited()
        socket.ack("H0GSCNI0:fake-hts")
        await until(lambda: orders.connected)
        assert not app._exposure_ready
        await app._run_reconnected(app._clock.now(), (1,))
        audit.assert_awaited_once()
        assert app._exposure_ready
        assert app._account_audited_stream_epoch == 1
        announced = []
        orders.add_connection_listener(announced.append)
        await orders.stop()
        await orders.start()
        await orders.subscribe("H0GSCNI0:fake-hts")
        socket.ack("H0GSCNI0:fake-hts")
        await until(lambda: orders.connected)
        assert not app._exposure_ready  # same socket, new notice-subscription gap
        assert announced == [2]
        await app._run_reconnected(app._clock.now(), (2,))
        assert app._exposure_ready
        assert audit.await_count == 2
    finally:
        await asyncio.gather(prices.stop(), orders.stop())
        await client.close()


async def test_private_identity_and_callback_payloads_never_reach_logs(monkeypatch, caplog):
    import websockets

    from ohlryn.live import StreamData

    caplog.set_level(logging.DEBUG)
    client, _ = await initialized_client(hts_id=Secret("fake-private-hts"))
    orders = client.order_stream().manager
    socket = Socket()

    async def connect(endpoint):
        return socket

    def bad_handler(event):
        raise ValueError("fake-private-account-number")

    monkeypatch.setattr(websockets, "connect", connect)
    try:
        orders.add_user_stream_event_handler("H0GSCNI0", bad_handler)
        await orders.start()
        await orders.subscribe("H0GSCNI0:fake-private-hts")
        socket.ack("H0GSCNI0:fake-private-hts")
        await until(lambda: orders.connected)
        await client._shared_stream.subscription_manager.handle_user_data_stream_message(
            StreamData(stream="H0GSCNI0", timestamp=0, data={"ACNT_NO": "1234567801"})
        )
        await orders.stop()
        assert "fake-private-hts" not in caplog.text
        assert "fake-private-account-number" not in caplog.text
        assert "fake-cipher" not in caplog.text
        assert "fake-iv" not in caplog.text
        assert "test-approval-key" not in caplog.text
        assert "KIS stream handler failed (ValueError)" in caplog.text
    finally:
        await client.close()


async def test_delayed_ack_cannot_restore_a_cancelled_subscription(monkeypatch):
    from ohlryn.live.exchange.kis._stream import KisStreamManager

    manager = KisStreamManager(approval_key="fake-key")
    sent = []

    async def send(request):
        sent.append(request)

    monkeypatch.setattr(manager.connection_manager, "send_message", send)
    stream = "HDFSCNT0:DNASAAPL"
    await manager.subscribe(stream)
    await manager.unsubscribe(stream)
    for code in ("OPSP0002", "OPSP0000"):
        await manager._handle_exchange_message(
            {
                "kind": "control",
                "header": {"tr_id": "HDFSCNT0", "tr_key": "DNASAAPL"},
                "body": {"msg_cd": code},
            }
        )
    sent.clear()
    await manager._restore_subscriptions()
    assert sent == []


async def test_final_close_during_recovery_allows_a_fresh_start(monkeypatch):
    import websockets

    client, _ = await initialized_client(hts_id=Secret("fake-hts"))
    orders = client.order_stream().manager
    transport = client._shared_stream
    sockets = []
    renewal_started = asyncio.Event()

    async def connect(endpoint):
        socket = Socket()
        sockets.append(socket)
        return socket

    renewals = 0

    async def delayed_renewal(rejected):
        nonlocal renewals
        renewals += 1
        assert rejected == "test-approval-key"
        if renewals == 1:
            renewal_started.set()
            await asyncio.Event().wait()
        return "fresh-restart-approval"

    monkeypatch.setattr(websockets, "connect", connect)
    monkeypatch.setattr(transport, "_approval_key_provider", delayed_renewal)
    try:
        await orders.start()
        await orders.subscribe("H0GSCNI0:fake-hts")
        sockets[0].ack("H0GSCNI0:fake-hts")
        await until(lambda: orders.connected)
        sockets[0].frames.put_nowait(
            json.dumps(
                {
                    "header": {"tr_id": "H0GSCNI0", "tr_key": "fake-hts"},
                    "body": {"msg_cd": "OPSP0011"},
                }
            )
        )
        await asyncio.wait_for(renewal_started.wait(), 0.5)
        await orders.stop()
        await orders.start()
        await orders.subscribe("H0GSCNI0:fake-hts")
        assert sockets[1].sent[0]["header"]["approval_key"] == "fresh-restart-approval"
        assert renewals == 2
        sockets[1].ack("H0GSCNI0:fake-hts")
        await until(lambda: orders.connected)
    finally:
        await orders.stop()
        await client.close()


@pytest.mark.parametrize("provider_result", ["missing", "rejected", "fails"])
async def test_restart_cannot_open_with_a_known_rejected_approval(monkeypatch, provider_result):
    import websockets

    from ohlryn.live.exchange.kis._stream import KisStreamManager

    async def renew(rejected):
        if provider_result == "fails":
            raise ValueError("fake-private-approval")
        return rejected

    manager = KisStreamManager(
        approval_key="fake-private-approval",
        approval_key_provider=None if provider_result == "missing" else renew,
    )
    manager._rejected_key = "fake-private-approval"
    opened = []

    async def connect(endpoint):
        opened.append(endpoint)
        return Socket()

    monkeypatch.setattr(websockets, "connect", connect)
    with pytest.raises(RuntimeError) as failure:
        await manager.start()
    assert "fake-private-approval" not in str(failure.value)
    assert opened == []
    assert not manager.running


async def test_cancelled_pending_notice_never_retries_after_cleanup_timeout(monkeypatch):
    from ohlryn.live.exchange.kis._stream import KisStreamManager
    from ohlryn.live.models import ConnectionState

    manager = KisStreamManager(approval_key="fake-key")
    manager.running = True
    manager.connection_manager.state = ConnectionState.CONNECTED
    sent = []

    async def send(request):
        sent.append(request)

    monkeypatch.setattr(manager.connection_manager, "send_message", send)
    await manager.subscribe("HDFSCNT0:DNASAAPL")
    await manager._handle_control(
        {
            "header": {"tr_id": "HDFSCNT0", "tr_key": "DNASAAPL"},
            "body": {"msg_cd": "OPSP0000"},
        }
    )
    await manager.subscribe("H0GSCNI0:fake-hts")
    await manager.unsubscribe("H0GSCNI0:fake-hts")
    sent.clear()
    await manager.subscription_manager.cleanup_expired_requests(timeout_seconds=-1)
    await manager._retry_failed_subscriptions()
    assert sent == []
    assert manager.connected
    assert manager._subscription_deadline is None


async def test_failed_desired_subscription_retries_only_within_its_budget(monkeypatch):
    from ohlryn.live.exchange.kis._stream import KisStreamManager

    manager = KisStreamManager(approval_key="fake-key")
    sent = []

    async def send(request):
        sent.append(request)

    monkeypatch.setattr(manager.connection_manager, "send_message", send)
    await manager.subscribe("HDFSCNT0:DNASAAPL")
    for _ in range(4):
        await manager.subscription_manager.cleanup_expired_requests(timeout_seconds=-1)
        await manager._retry_failed_subscriptions()
    assert len(sent) == 4  # initial request and three retries


@pytest.mark.parametrize("account", ["1234567801", "12345678-01"])
async def test_notice_parser_keeps_only_the_configured_account(account):
    from test_live_kis import _notice_body

    from ohlryn.live import StreamData
    from ohlryn.live.exchange.kis._stream import _NOTICE_COLUMNS

    client, _ = await initialized_client(hts_id=Secret("fake-hts"))
    orders = client.order_stream().manager
    own = dict(zip(_NOTICE_COLUMNS, _notice_body(ACNT_NO=account).split("^"), strict=False))
    foreign = {**own, "ACNT_NO": "87654321"}
    try:
        assert orders.parse_order_streams(StreamData(stream="H0GSCNI0", timestamp=0, data=own))
        assert (
            orders.parse_order_streams(StreamData(stream="H0GSCNI0", timestamp=0, data=foreign))
            == []
        )
        for malformed in (
            "",
            "12345678",
            "12345679",
            "1234567802",
            "1234567",
            "12345678901",
            "1234x678",
            "12345678-xx",
        ):
            row = {**own, "ACNT_NO": malformed}
            assert (
                orders.parse_order_streams(StreamData(stream="H0GSCNI0", timestamp=0, data=row))
                == []
            )
    finally:
        await client.close()


async def test_foreign_account_same_order_id_cannot_fill_a_managed_order(monkeypatch):
    import websockets
    from test_live_kis import _notice_body
    from test_live_order_stream import _managed_doge

    from ohlryn.application.live.streams import StreamedFills
    from ohlryn.live import ExecutionStatus
    from ohlryn.models.trade import OrderType

    client, _ = await initialized_client(hts_id=Secret("fake-hts"))
    coordinator = await _managed_doge(OrderType.LIMIT)
    binding = client.order_stream()
    feed = StreamedFills(binding, coordinator)
    socket = Socket()

    async def connect(endpoint):
        return socket

    monkeypatch.setattr(websockets, "connect", connect)
    try:
        await feed.open()
        socket.ack("H0GSCNI0:fake-hts")
        await until(lambda: binding.manager.connected)
        fields = {
            "ODER_NO": "1",
            "STCK_SHRN_ISCD": "DOGEUSDT",
            "CNTG_QTY": "1",
            "ODER_QTY": "1",
            "CNTG_UNPR": "0.2",
        }
        for account in ("8765432101", "1234567802", "12345678", ""):
            await client._shared_stream._handle_notice(_notice_body(ACNT_NO=account, **fields))
            assert coordinator.get_order("client-doge").status is not ExecutionStatus.FILLED
        await client._shared_stream._handle_notice(_notice_body(ACNT_NO="1234567801", **fields))
        assert coordinator.get_order("client-doge").status is ExecutionStatus.FILLED
    finally:
        await feed.close()
        await client.close()


async def test_every_notice_leaves_a_masked_trace_from_frame_to_ledger(monkeypatch, caplog):
    import websockets
    from test_live_kis import _notice_body
    from test_live_order_stream import _managed_doge

    from ohlryn.application.live.streams import StreamedFills
    from ohlryn.live import ExecutionStatus
    from ohlryn.models.trade import OrderType

    caplog.set_level(logging.INFO)
    client, _ = await initialized_client(hts_id=Secret("fake-hts"))
    coordinator = await _managed_doge(OrderType.LIMIT)
    binding = client.order_stream()
    feed = StreamedFills(binding, coordinator)
    socket = Socket()

    async def connect(endpoint):
        return socket

    monkeypatch.setattr(websockets, "connect", connect)
    try:
        await feed.open()
        socket.ack("H0GSCNI0:fake-hts")
        await until(lambda: binding.manager.connected)
        fields = {
            "ODER_NO": "1",
            "STCK_SHRN_ISCD": "DOGEUSDT",
            "CNTG_QTY": "1",
            "ODER_QTY": "1",
            "CNTG_UNPR": "0.2",
        }
        stream = client._shared_stream
        # A well-formed notice for another account, a bare CANO, an empty
        # field, and an acceptance that is no fill: each is dropped for its own
        # reason, and none is dropped silently.
        for account, reason in (
            ("8765432101", "account_mismatch"),
            ("12345678", "account_format"),
            ("", "account_format"),
        ):
            caplog.clear()
            await stream._handle_notice(_notice_body(ACNT_NO=account, **fields))
            assert "kis notice received: order_no=1 symbol=DOGEUSDT" in caplog.text
            assert f"kis notice dropped: reason={reason} order_no=1 " in caplog.text
            assert "fill applied" not in caplog.text
        caplog.clear()
        await stream._handle_notice(_notice_body(CNTG_YN="1", **fields))
        assert "kis notice dropped: reason=not_a_fill order_no=1 " in caplog.text
        assert coordinator.get_order("client-doge").status is not ExecutionStatus.FILLED

        caplog.clear()
        await stream._handle_notice(_notice_body(**fields))
        assert coordinator.get_order("client-doge").status is ExecutionStatus.FILLED
        lines = [r.getMessage() for r in caplog.records if "order_no=1 " in r.getMessage()]
        assert [line.split(":")[0] for line in lines] == [
            "kis notice received",
            "kis notice parsed as a fill",
        ]
        assert "account=****01 account_format=9999999999" in lines[0]
        assert "fill applied: source=stream order=client-doge venue_order_id=1 " in caplog.text

        # The raw account number and the HTS ID never reach a log line.
        for secret in ("1234567801", "8765432101", "fake-hts"):
            assert secret not in caplog.text
    finally:
        await feed.close()
        await client.close()

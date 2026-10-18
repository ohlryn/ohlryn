"""An authenticated subscription must precede the audit that admits exposure."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_live_runner import _enabled_config

from ohlryn.application.live.composition import compose_live_run
from ohlryn.application.live.config import load_live_run_config
from ohlryn.application.live.runner import LiveApplication
from ohlryn.live import ConnectionState, OrderStreamBinding, SystemClock
from ohlryn.live.exchange.kis._stream import KisStreamManager

pytestmark = pytest.mark.usefixtures("demo_credentials")


async def _ack(manager):
    await manager._handle_exchange_message(
        {
            "kind": "control",
            "header": {"tr_id": "H0GSCNI0", "tr_key": "fake-hts"},
            "body": {"msg_cd": "OPSP0000", "output": {"key": "fake-key", "iv": "fake-iv"}},
        }
    )


def _application(tmp_path):
    composition = replace(
        compose_live_run(load_live_run_config(_enabled_config(tmp_path))),
        strategies=(),
    )
    return LiveApplication(composition, clock=SystemClock())


@pytest.mark.parametrize("drops_during_audit", [False, True])
async def test_subscription_ack_then_audit_must_both_complete_before_exposure(
    tmp_path,
    monkeypatch,
    drops_during_audit,
):
    app = _application(tmp_path)
    manager = KisStreamManager(approval_key="fake-approval")
    manager.running = True
    manager.connection_manager.state = ConnectionState.CONNECTED
    manager.connection_manager._connection_epoch = 2
    await manager.subscribe("H0GSCNI0:fake-hts")
    app._order_binding = SimpleNamespace(manager=manager)
    app._account_audited_stream_epoch = 1
    app._coordinator = SimpleNamespace(orders=lambda: ())
    app._live_context = SimpleNamespace(ledger=object())
    entered = asyncio.Event()
    complete = asyncio.Event()
    audits = []

    async def audit(*args, **kwargs):
        audits.append(manager.connection_epoch)
        entered.set()
        await complete.wait()

    monkeypatch.setattr(app, "_observe_account", audit)
    monkeypatch.setattr(app, "_reconcile_stream_gap", AsyncMock())
    app._sweep_stream_epoch()
    await asyncio.wait_for(app._scheduler.run_due(), 0.05)
    # Also cover a previously queued callback running before subscription ACK.
    await asyncio.wait_for(app._run_reconnected(app._clock.now(), (2,)), 0.05)
    assert audits == []
    assert app._account_audited_stream_epoch == 1
    assert not app._exposure_ready

    await _ack(manager)
    assert manager.connected
    assert not app._exposure_ready
    task = asyncio.create_task(app._run_reconnected(app._clock.now(), (2,)))
    await asyncio.wait_for(entered.wait(), 0.5)
    assert not app._exposure_ready
    if drops_during_audit:
        manager.connection_manager._connection_epoch = 3
        await manager.subscription_manager.clear_for_reconnection()
        await manager.subscribe("H0GSCNI0:fake-hts")
        await _ack(manager)  # ACK for socket 3 races the audit started on socket 2
    complete.set()
    await task
    if drops_during_audit:
        assert app._account_audited_stream_epoch == 1
        assert not app._exposure_ready
        await app._run_reconnected(app._clock.now(), (3,))
    assert app._exposure_ready
    assert app._account_audited_stream_epoch == manager.connection_epoch
    await manager.stop()


@pytest.mark.parametrize("ack_during_positions", [False, True])
async def test_startup_audit_cannot_cover_a_subscription_not_yet_acknowledged(
    tmp_path,
    monkeypatch,
    ack_during_positions,
):
    app = _application(tmp_path)
    manager = KisStreamManager(approval_key="fake-approval")
    binding = OrderStreamBinding(manager, ("H0GSCNI0",), ("H0GSCNI0:fake-hts",))
    monkeypatch.setattr(app._composition.venue, "order_stream", lambda: binding, raising=False)

    async def start():
        manager.running = True
        manager.connection_manager.state = ConnectionState.CONNECTED
        manager.connection_manager._connection_epoch = 1

    monkeypatch.setattr(manager, "start", start)
    original_positions = app._composition.venue.get_positions

    async def positions(*args, **kwargs):
        if ack_during_positions:
            await _ack(manager)
        return await original_positions(*args, **kwargs)

    monkeypatch.setattr(app._composition.venue, "get_positions", positions)
    checked = []

    class Ready(Exception):
        pass

    def ready():
        checked.append(True)
        assert app._account_audited_stream_epoch is None
        assert not app._exposure_ready
        raise Ready()

    with pytest.raises(Ready):
        await app.run(rounds=1, on_ready=ready)
    assert checked == [True]

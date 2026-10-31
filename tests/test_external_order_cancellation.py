"""The explicit cancel targets one reviewed external identity, never a position."""

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from _control_fixtures import PAIR, execute_accepted, venue_order
from test_live_manual_exits import _exits_setup

from ohlryn.application.live.control import parse_command
from ohlryn.application.live.external_manual_orders import (
    account_order_fingerprint,
    observe_account_order,
)
from ohlryn.live import OrderStatus
from ohlryn.models.trade import OrderType


@pytest.mark.parametrize("family", ["ordinary", "algo"])
@pytest.mark.parametrize(
    "case",
    [
        "success",
        "partial_changed",
        "wrong_family",
        "uncertain",
        "ownership_unknown",
        "other_family_survives",
        "ack_unpublished",
    ],
)
async def test_external_cancel_is_single_exact_and_does_not_change_positions(
    tmp_path, family, case
):
    store, ledger, _, coordinator, context, inbox, control, app = await _exits_setup(tmp_path)
    try:
        target = replace(
            venue_order(
                client_order_id="web_selected",
                order_id="selected",
                status=OrderStatus.PENDING,
                executed=0,
                original=0.4,
            ),
            symbol=PAIR,
            type=OrderType.LIMIT if family == "ordinary" else OrderType.TAKE_PROFIT_MARKET,
            order_family=family,
            price=120,
        )
        source = await observe_account_order(
            store, ledger, coordinator, target, PAIR, path="rest", identity_complete=True
        )
        if case == "ownership_unknown":
            source["origin"] = "unknown"
        app._external_account_orders[(PAIR, family, target.order_id)] = source
        fresh = replace(target, exec_qty=0.1) if case == "partial_changed" else target
        venue = app._composition.venue
        sibling = replace(
            target,
            client_order_id="web_other",
            order_family="algo" if family == "ordinary" else "ordinary",
            type=OrderType.TAKE_PROFIT_MARKET if family == "ordinary" else OrderType.LIMIT,
        )
        app._remember_external_orders(
            coordinator,
            [target, sibling] if case == "other_family_survives" else [target],
            complete=True,
        )
        venue.get_open_orders_strict = AsyncMock(
            side_effect=[
                [fresh, sibling] if case == "other_family_survives" else [fresh],
                [sibling] if case == "other_family_survives" else [],
            ]
        )
        venue.cancel_order = AsyncMock(
            side_effect=TimeoutError() if case == "uncertain" else None,
            return_value={"status": "CANCELED"},
        )
        venue.cancel_algo_order = AsyncMock(
            side_effect=TimeoutError() if case == "uncertain" else None,
            return_value={"algoStatus": "CANCELED"},
        )
        if case == "ack_unpublished":
            venue.cancel_order.return_value = {}
            venue.cancel_algo_order.return_value = {}
        control.handlers["manual_venue_order_cancel"] = app._manual_venue_order_cancel
        request = parse_command(
            {
                "request_id": "selected-once",
                "action": "manual_venue_order_cancel",
                "instrument_id": PAIR,
                "venue_order_id": target.order_id,
                "client_order_id": target.client_order_id,
                "order_family": "algo"
                if case == "wrong_family" and family == "ordinary"
                else "ordinary"
                if case == "wrong_family"
                else family,
                "cancel_fingerprint": account_order_fingerprint(target),
            }
        )
        before = [(p.strategy_id, p.current_amount) for p in ledger.positions()]
        inbox.accept(request)
        await execute_accepted(control, context)
        await control.execute(request["request_id"], context)
        expected = (
            "completed"
            if case in {"success", "other_family_survives", "ack_unpublished"}
            else "uncertain"
            if case == "uncertain"
            else "rejected"
        )
        assert inbox.get(request["request_id"])["status"] == expected
        attempted = int(
            case in {"success", "uncertain", "other_family_survives", "ack_unpublished"}
        )
        assert venue.cancel_order.await_count == (attempted if family == "ordinary" else 0)
        assert venue.cancel_algo_order.await_count == (attempted if family == "algo" else 0)
        assert [(p.strategy_id, p.current_amount) for p in ledger.positions()] == before
        assert coordinator.get_order(target.client_order_id) is None
        if case in {"success", "other_family_survives", "ack_unpublished"}:
            recorded = await store.account_order(PAIR, family, target.order_id)
            assert recorded["status"] == (
                OrderStatus.PENDING.value.lower() if case == "ack_unpublished" else "canceled"
            )
            assert recorded["origin"] == "venue_external"
        if case == "other_family_survives":
            assert any(
                order.order_family == sibling.order_family and order.order_id == sibling.order_id
                for order in app._listed_external_orders.values()
            )
    finally:
        store.close()

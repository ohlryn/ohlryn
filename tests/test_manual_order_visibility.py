"""A still-open order cannot disappear behind unrelated terminal history."""

from datetime import timedelta

from _control_fixtures import NOW, PAIR
from test_live_manual_holdings import _manual_setup, _venue_long


async def test_old_open_tp_survives_recent_activity_page(tmp_path):
    store, _, _, _, context, _, _, app = await _manual_setup(tmp_path, [_venue_long(1)])
    try:
        old = {
            "instrument_id": PAIR,
            "order_family": "algo",
            "venue_order_id": "old-tp",
            "updated_at": (NOW - timedelta(days=5)).isoformat(),
            "status": "new",
        }
        app._external_account_orders[(PAIR, "algo", "old-tp")] = old
        for i in range(205):
            row = {
                **old,
                "venue_order_id": str(i),
                "status": "filled",
                "updated_at": (NOW - timedelta(seconds=i)).isoformat(),
            }
            app._external_account_orders[(PAIR, "algo", str(i))] = row
        observed = app._manual_observation(context)
        assert "old-tp" in {r["venue_order_id"] for r in observed["account_orders"]}
        assert observed["account_order_history_truncated"] is True
        app._retain_account_orders()
        assert len(app._external_account_orders) == 201
        assert app._manual_observation(context)["account_order_history_truncated"] is True
        app._retain_account_orders()
        assert app._manual_observation(context)["account_order_history_truncated"] is True
    finally:
        store.close()

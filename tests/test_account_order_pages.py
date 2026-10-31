from _control_fixtures import NOW, PAIR
from test_live_manual_holdings import _manual_setup, _venue_long

from ohlryn.server.console.account_orders import read_account_orders


async def test_all_durable_orders_are_reachable_across_equal_timestamp_pages(tmp_path):
    store, _, _, _, _, _, _, _ = await _manual_setup(tmp_path, [_venue_long(1)])
    try:
        for i in range(205):
            await store.record_account_order(
                {
                    "instrument_id": PAIR,
                    "order_family": "algo",
                    "venue_order_id": str(i),
                    "updated_at": NOW.isoformat(),
                    "status": "new" if i == 0 else "filled",
                }
            )
        ids, cursor = [], None
        while True:
            page = await read_account_orders(store._path, limit=100, cursor=cursor)
            ids.extend(x["venue_order_id"] for x in page["orders"])
            cursor = page["next_cursor"]
            if cursor is None:
                break
        assert len(ids) == len(set(ids)) == 205
        assert "0" in {x["venue_order_id"] for x in await store.account_orders(include_open=True)}
    finally:
        store.close()

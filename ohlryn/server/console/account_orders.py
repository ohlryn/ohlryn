"""Keyset pages of durable account order observations, opened read-only."""

import asyncio
import base64
import json
import sqlite3
from contextlib import closing


async def read_account_orders(path, *, limit=100, cursor=None):
    if not 1 <= limit <= 200:
        raise ValueError("invalid-order-page-limit")
    before = None
    if cursor is not None:
        try:
            before = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        except (ValueError, TypeError, UnicodeError) as exc:
            raise ValueError("invalid-order-page-cursor") from exc
        if (
            not isinstance(before, list)
            or len(before) != 4
            or not all(isinstance(x, str) for x in before)
        ):
            raise ValueError("invalid-order-page-cursor")
    return await asyncio.to_thread(_read, path, limit, before)


def _read(path, limit, before):
    if not path.exists():
        return {"status": "not-recorded", "orders": [], "next_cursor": None}
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='account_order_observations'"
        ).fetchone():
            return {"status": "not-recorded", "orders": [], "next_cursor": None}
        where = (
            " WHERE COALESCE(json_extract(payload,'$.owner'),'uncertain') "
            "IN ('manual','uncertain','venue_system')"
        )
        if before is not None:
            where += " AND (updated_at,symbol,order_family,venue_order_id) < (?,?,?,?)"
        rows = db.execute(
            "SELECT * FROM account_order_observations"
            + where
            + " ORDER BY updated_at DESC,symbol DESC,order_family DESC,venue_order_id DESC LIMIT ?",
            (*(() if before is None else before), limit + 1),
        ).fetchall()
    page = rows[:limit]
    cursor = None
    if len(rows) > limit:
        tail = page[-1]
        cursor = base64.urlsafe_b64encode(
            json.dumps(
                [tail[k] for k in ("updated_at", "symbol", "order_family", "venue_order_id")]
            ).encode()
        ).decode()
    return {
        "status": "ready",
        "orders": [json.loads(row["payload"]) for row in page],
        "next_cursor": cursor,
    }

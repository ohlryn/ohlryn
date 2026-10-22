"""Actual Manual executions from the run's ledger, without opening a writer."""

from __future__ import annotations

import asyncio
import json
import math
import sqlite3
from pathlib import Path
from typing import Any, Literal, TypedDict


class ManualFill(TypedDict):
    id: str
    position_id: int
    instrument_id: str
    at: str
    effect: str
    side: str
    price: float
    quantity: float
    realized_pnl: float | None
    provenance: dict[str, Any]
    fees: float | None


class ManualFillPage(TypedDict):
    status: Literal["ready", "not-recorded"]
    fills: list[ManualFill]
    truncated: bool
    omitted: int


async def read_manual_fills(
    path: Path, instrument: str, start: int, end: int, limit: int
) -> ManualFillPage:
    return await asyncio.to_thread(_read, path, instrument, start, end, limit)


def _read(path: Path, instrument: str, start: int, end: int, limit: int) -> ManualFillPage:
    result: ManualFillPage = {
        "status": "not-recorded",
        "fills": [],
        "truncated": False,
        "omitted": 0,
    }
    if not path.exists():
        return result
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("BEGIN")
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
        if not {"trades", "orders"} <= tables:
            return result
        # orders are append-only per-fill accounting records, including partial
        # fills of the same venue order. Registration/release also book orders;
        # neither is a venue execution. Never use risk snapshots as fills.
        columns = {row[1] for row in connection.execute("PRAGMA table_info(orders)")}
        provenance_column = "o.provenance" if "provenance" in columns else "NULL"
        rows = connection.execute(
            "SELECT o.id, o.trade_id, o.timestamp, o.position_effect, t.side, "
            f"o.avg_price, o.amount, o.realized_pnl, o.fees, {provenance_column} AS provenance "
            "FROM orders o "
            "JOIN trades t ON t.id = o.trade_id "
            "WHERE t.strategy_id = 'manual' AND t.pair = ? AND o.is_filled = 1 "
            "AND COALESCE(o.tag, '') NOT IN ('manual_adopt', 'manual_release') "
            "AND julianday(o.timestamp) >= julianday(?, 'unixepoch') "
            "AND julianday(o.timestamp) < julianday(?, 'unixepoch') "
            "ORDER BY julianday(o.timestamp) DESC, o.id DESC LIMIT ?",
            (instrument, start, end, limit + 1),
        ).fetchall()
        result["status"] = "ready"
        result["truncated"] = len(rows) > limit
        for row in reversed(rows[:limit]):
            effect, side = row["position_effect"].lower(), row["side"].lower()
            price, quantity = row["avg_price"], row["amount"]
            if (
                effect not in {"open", "add", "reduce", "close"}
                or side not in {"long", "short"}
                or not all(
                    value is not None and math.isfinite(value) and value > 0
                    for value in (price, quantity)
                )
            ):
                result["omitted"] += 1
                continue
            pnl = row["realized_pnl"]
            provenance = (
                json.loads(row["provenance"]) if row["provenance"] else {"origin": "unknown"}
            )
            provenance.setdefault("origin", "unknown")
            result["fills"].append(
                {
                    "id": str(row["id"]),
                    "provenance": provenance,
                    "fees": row["fees"] if provenance.get("fee_status") == "confirmed" else None,
                    "position_id": row["trade_id"],
                    "instrument_id": instrument,
                    "at": row["timestamp"],
                    "effect": effect,
                    "side": side,
                    "price": price,
                    "quantity": quantity,
                    "realized_pnl": pnl
                    if effect in {"reduce", "close"} and pnl is not None and math.isfinite(pnl)
                    else None,
                }
            )
        return result
    finally:
        connection.close()

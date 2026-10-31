"""Collect external orders without granting the execution coordinator ownership.

Order snapshots and a replayable collection journal retain venue identities.
All position/price/PnL accounting goes through the existing position ledger.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from ohlryn.application.live.config import MANUAL_OWNER
from ohlryn.application.live.manual_attribution import placed_by_ohlryn, placed_by_the_venue
from ohlryn.application.live.position_ledger import NET_TOLERANCE, LivePositionLedger
from ohlryn.application.live.trade_store import SqliteTradeStore
from ohlryn.live import CONDITIONAL_ORDER_TYPES, ExchangeOrder, ExchangePositionSide, OrderSide
from ohlryn.live._quantity import quantity_difference, quantity_total
from ohlryn.models.trade import OrderType

STATE_KEY = "external_manual_cursor:"


def origin_detail(order: ExchangeOrder) -> str:
    """Return observed order source without changing ownership attribution."""
    for client_order_id in (order.client_order_id, order.parent_client_order_id):
        client_order_id = client_order_id.lower()
        for prefix, detail in (
            ("web_", "binance_app_web"),
            ("ios_", "binance_app_ios"),
            ("android_", "binance_app_android"),
            ("api_", "api_other"),
        ):
            if client_order_id.startswith(prefix):
                return detail
    if order.created_by == "CreateByUser":
        return "bybit_create_by_user"
    if order.created_by:
        normalized = re.sub(r"(?<!^)(?=[A-Z])", "_", order.created_by).lower()
        return f"venue_response_{normalized}"
    return "unknown"


async def observe_account_order(
    store: SqliteTradeStore,
    ledger: LivePositionLedger,
    coordinator: Any,
    order: ExchangeOrder,
    symbol: str,
    *,
    path: str,
    identity_complete: bool = False,
) -> dict[str, Any]:
    previous = await store.account_order(symbol, order.order_family, order.order_id)
    if previous is not None:
        order = replace(
            order,
            parent_order_id=order.parent_order_id or previous.get("parent_order_id", ""),
            parent_client_order_id=order.parent_client_order_id
            or previous.get("parent_client_order_id", ""),
        )
    stored = await store.managed_venue_order(symbol, order.order_id)
    managed = coordinator.knows(order) or stored is not None
    identity_complete = (
        identity_complete
        or order.order_family == "algo"
        or order.type in CONDITIONAL_ORDER_TYPES
        or bool(previous and previous.get("identity_complete"))
    )
    owned = (
        managed
        or placed_by_ohlryn(order.client_order_id)
        or placed_by_ohlryn(order.parent_client_order_id)
    )
    origin = "unknown"
    detail = origin_detail(order)
    owner = "uncertain"
    if placed_by_the_venue(order):
        origin, owner = "venue_system", "venue_system"
    elif owned:
        owner = "ohlryn" if stored is None else stored["owner"]
        origin = "unknown" if stored is None else stored["origin"]
        # Only a current coordinator identity proves which owner sent it.
        for candidate in coordinator.orders():
            if candidate.client_order_id == order.client_order_id:
                owner = candidate.strategy_id or "ohlryn"
                if owner == MANUAL_OWNER:
                    origin = "manual_tab"
                break
    elif (
        identity_complete
        and order.authorship_known
        and order.position_side is ExchangePositionSide.BOTH
    ):
        origin, owner = "venue_external", MANUAL_OWNER
    if previous is not None:
        # A later collection path or operator action cannot rewrite authorship.
        if previous["origin"] != "unknown":
            origin = previous["origin"]
        if detail == "unknown":
            detail = previous.get("origin_detail", "unknown")
        if previous["updated_at"] > order.updated_at.isoformat():
            row = {
                **previous,
                "owner": owner
                if owned or (identity_complete and order.authorship_known)
                else previous["owner"],
                "origin": origin,
                "origin_detail": detail,
                "identity_complete": identity_complete,
                "collection_paths": sorted({path, *previous.get("collection_paths", [])}),
                "parent_order_id": order.parent_order_id,
                "parent_client_order_id": order.parent_client_order_id,
            }
            await store.record_account_order(row)
            return row
    row = {
        "instrument_id": symbol,
        "venue_order_id": order.order_id,
        "client_order_id": order.client_order_id,
        "order_family": order.order_family,
        "origin": origin,
        "origin_detail": detail,
        "owner": owner,
        "order_type": order.type.value,
        "side": order.side.value.lower(),
        "status": order.status.value.lower(),
        "quantity": order.orig_qty,
        "remaining_quantity": quantity_difference(order.orig_qty, order.exec_qty),
        "cancel_fingerprint": account_order_fingerprint(order),
        "position_side": order.position_side.value,
        "position_side_known": order.position_side_known,
        "reduce_only": order.reduce_only,
        "close_position_known": order.close_position_known,
        "filled_quantity": order.exec_qty,
        "price": order.price,
        "average_price": order.avg_price,
        "updated_at": order.updated_at.isoformat(),
        "collection_path": path,
        "event_at": order.event_at.isoformat() if order.event_at is not None else None,
        "parent_order_id": order.parent_order_id,
        "parent_client_order_id": order.parent_client_order_id,
        "actual_order_id": order.actual_order_id,
        "authorship_known": order.authorship_known,
        "identity_complete": identity_complete,
        "collection_paths": sorted(
            {path, *(previous.get("collection_paths", []) if previous else [])}
        ),
        "conditional_triggered": order.conditional_triggered,
        "close_position": order.close_position,
        "actions": [] if previous is None else previous.get("actions", []),
        "legacy_booked_quantity": (
            await ledger.booked_external(symbol, order.order_id)
            if previous is None
            else previous.get("legacy_booked_quantity", 0.0)
        ),
    }
    await store.record_account_order(row)
    return row


def account_order_fingerprint(order):
    """Bind a future explicit cancel to the reviewed order, including partial fills."""
    values = [
        order.order_family,
        order.order_id,
        order.client_order_id,
        order.side.value,
        order.type.value,
        order.position_side.value,
        order.orig_qty,
        order.exec_qty,
        order.price,
        order.position_side_known,
        order.reduce_only,
        order.close_position,
        order.close_position_known,
        order.conditional_triggered,
    ]
    return hashlib.sha256(
        json.dumps(values, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def _execution_sequence(execution_id: str) -> tuple[int, int | str]:
    last = execution_id.rsplit(":", 1)[-1]
    return (0, int(last)) if last.isdecimal() else (1, execution_id)


async def sync_external_manual_orders(
    store: SqliteTradeStore,
    ledger: LivePositionLedger,
    venue: Any,
    coordinator: Any,
    symbol: str,
    now: datetime,
    *,
    leverage: int = 1,
    residual: float = 0.0,
) -> list[dict[str, Any]]:
    state = await store.get_kv(STATE_KEY + symbol) or {}
    cutoff = await store.latest_manual_booking(symbol)
    read_cursor = state.get("read_cursor") or state.get("cursor")
    if read_cursor:
        start = datetime.fromisoformat(read_cursor) - timedelta(minutes=5)
    else:
        began = await store.residual_episode_start(symbol)
        start = (cutoff or began or now - timedelta(days=7)) - timedelta(minutes=5)
    start = max(start, now - timedelta(days=89))
    resumable = getattr(venue, "get_account_order_history_resumable", None)
    pending_ids = {
        row["venue_order_id"] for row in await store.pending_external_manual_fills(symbol)
    }
    history = (
        await resumable(symbol, start, now, store, pending_order_ids=sorted(pending_ids))
        if callable(resumable)
        else await venue.get_account_order_history(symbol, start, now)
    )
    observations = {}
    for order in history.orders:
        row = await observe_account_order(
            store, ledger, coordinator, order, symbol, path="rest", identity_complete=True
        )
        observations[(order.order_family, order.order_id)] = row
    legacy_remaining = {
        key[1]: row["legacy_booked_quantity"]
        for key, row in observations.items()
        if key[0] == "ordinary"
    }
    # Journal facts before deciding authorship. A missing parent today must not
    # discard an execution, or let the collection cursor walk past it forever.
    for fill in sorted(
        history.executions,
        key=lambda f: (f.executed_at or now, _execution_sequence(f.execution_id)),
    ):
        old = await store.external_manual_fill(symbol, fill.execution_id)
        covered = min(fill.amount, legacy_remaining.get(fill.order_id, 0.0))
        legacy_remaining[fill.order_id] = max(
            0, legacy_remaining.get(fill.order_id, 0.0) - fill.amount
        )
        if old is not None:
            if old["state"] == "unresolved" and old["at"] is None and fill.executed_at is not None:
                at = fill.executed_at.isoformat()
                await store.record_external_manual_fill(
                    {
                        **old,
                        "at": at,
                        "provenance": {**old["provenance"], "exchange_at": at},
                    }
                )
            continue
        if not all(math.isfinite(v) and v > 0 for v in (fill.amount, fill.price)):
            raise ValueError("external execution has no valid price/quantity evidence")
        quantity = quantity_difference(fill.amount, covered)
        if cutoff is not None and fill.executed_at is not None and fill.executed_at <= cutoff:
            quantity = 0.0
        await store.record_external_manual_fill(
            {
                "instrument_id": symbol,
                "execution_id": fill.execution_id,
                "venue_order_id": fill.order_id,
                "side": fill.side.value,
                "quantity": max(0, quantity),
                "price": fill.price,
                "at": fill.executed_at.isoformat() if fill.executed_at else None,
                "collected_at": now.isoformat(),
                "state": "covered" if quantity <= NET_TOLERANCE else "unresolved",
                "provenance": {
                    "origin": "unknown",
                    "execution_id": fill.execution_id,
                    "collection_path": "rest",
                    "exchange_at": fill.executed_at.isoformat() if fill.executed_at else None,
                    "fee_status": "confirmed"
                    if fill.commission_asset == symbol.rsplit(":", 1)[-1]
                    else "unknown",
                    "commission": fill.commission,
                    "commission_asset": fill.commission_asset,
                },
                "fees": fill.commission * max(0, quantity) / fill.amount
                if fill.commission_asset == symbol.rsplit(":", 1)[-1]
                else 0.0,
            }
        )
    # The complete facts are durable even when attribution still needs a
    # parent. Keep retrying that journal without querying the same past again.
    collected_until = getattr(history, "collected_until", None) or now
    state = {**state, "read_cursor": collected_until.isoformat()}
    await store.set_kv(STATE_KEY + symbol, state)
    commit_history = getattr(venue, "commit_account_order_history", None)
    if callable(commit_history):
        await commit_history(symbol, store)
    pending = []
    unresolved = False
    for row in await store.pending_external_manual_fills(symbol):
        current = observations.get(("ordinary", row["venue_order_id"]))
        if current is None:
            current = await store.account_order(symbol, "ordinary", row["venue_order_id"])
        if current is None or row["at"] is None or current["owner"] == "uncertain":
            unresolved = True
            await store.record_external_manual_fill({**row, "state": "unresolved"})
            continue
        provenance = {
            **row["provenance"],
            "origin": current["origin"],
            "origin_detail": current.get("origin_detail", "unknown"),
            "venue_client_order_id": current["client_order_id"],
            "parent_order_id": current["parent_order_id"],
            "parent_client_order_id": current["parent_client_order_id"],
        }
        row = {**row, "provenance": provenance, "order_type": current["order_type"]}
        if current["owner"] != MANUAL_OWNER or current["origin"] != "venue_external":
            await store.record_external_manual_fill({**row, "state": "excluded"})
        elif cutoff is not None and datetime.fromisoformat(row["at"]) <= cutoff:
            await store.record_external_manual_fill({**row, "state": "covered"})
        else:
            row["state"] = "pending"
            await store.record_external_manual_fill(row)
            pending.append(row)
    if unresolved:
        await store.set_kv(STATE_KEY + symbol, {**state, "error": "identity_unresolved"})
        return await store.account_orders(symbol)
    # Bootstrap against the account unless a registration already represents
    # the opening balance. Subsequent genuine fills are independent of net
    # mismatches, including round trips whose signed sum is zero.
    if not state.get("initialized") and cutoff is None:
        explained = quantity_total(
            r["quantity"] if r["side"] == "BUY" else -r["quantity"] for r in pending
        )
        if abs(quantity_difference(explained, residual)) > NET_TOLERANCE:
            await store.set_kv(STATE_KEY + symbol, {**state, "error": "bootstrap_unverified"})
            return await store.account_orders(symbol)
    await store.set_kv(STATE_KEY + symbol, {**state, "initialized": True})
    for row in sorted(pending, key=lambda r: (r["at"], _execution_sequence(r["execution_id"]))):
        await ledger.attribute_external(
            symbol,
            order_id=row["venue_order_id"],
            side=OrderSide(row["side"]),
            cumulative_quantity=row["quantity"],
            cumulative_quote=row["quantity"] * row["price"],
            at=datetime.fromisoformat(row["at"]),
            leverage=leverage,
            execution_id=row["execution_id"],
            provenance=row["provenance"],
            fees=row["fees"],
            order_type=OrderType(row["order_type"]),
        )
        await store.record_external_manual_fill({**row, "state": "applied"})
    state.pop("error", None)
    await store.set_kv(
        STATE_KEY + symbol,
        {**state, "initialized": True, "cursor": collected_until.isoformat()},
    )
    return await store.account_orders(symbol)


async def record_manual_order_action(
    store: SqliteTradeStore,
    ledger: LivePositionLedger,
    coordinator: Any,
    order: ExchangeOrder,
    symbol: str,
    *,
    request_id: str,
    at: datetime,
    status: str,
) -> dict[str, Any]:
    row = await observe_account_order(store, ledger, coordinator, order, symbol, path="rest")
    actions = [a for a in row["actions"] if a["request_id"] != request_id]
    actions.append(
        {
            "request_id": request_id,
            "action": "cancel",
            "via": "manual_tab",
            "at": at.isoformat(),
            "status": status,
        }
    )
    row = {**row, "actions": actions}
    await store.record_account_order(row)
    return row

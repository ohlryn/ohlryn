"""A narrow read-only exception for verified Manual reduction-only protection.

Never adopts or modifies a venue order. Plain, close-all, unknown and overbooked
orders remain held; allowing those needs an explicit account netting policy.
"""

import math
from decimal import Decimal

from ohlryn.application.live.config import MANUAL_OWNER
from ohlryn.live import ExchangePositionSide, OrderSide
from ohlryn.live._quantity import quantity_difference
from ohlryn.models.trade import PositionSide


def manual_protection_hold_reason(symbol, orders, account_orders, context, intent):
    if context is None:
        return "manual_protection_context_unavailable"
    holding = context.ledger.position(symbol, MANUAL_OWNER)
    if holding is None:
        return "manual_protection_holding_missing"
    if not math.isfinite(holding.current_amount) or holding.current_amount <= 0:
        return "manual_protection_quantity_unverified"
    direction = 1 if holding.side is PositionSide.LONG else -1
    closing = OrderSide.SELL if direction == 1 else OrderSide.BUY
    reserved = Decimal(0)
    for order in orders:
        row = account_orders.get((symbol, order.order_family, order.order_id), {})
        if (
            row.get("owner") != MANUAL_OWNER
            or row.get("origin") != "venue_external"
            or not row.get("identity_complete")
            or not order.authorship_known
            or row.get("client_order_id") != order.client_order_id
        ):
            return "manual_protection_ownership_unverified"
        if (
            order.reduce_only is None
            or not order.close_position_known
            or not order.position_side_known
        ):
            return "manual_protection_flags_unknown"
        if order.reduce_only is not True or order.close_position:
            return "manual_protection_netting_policy_required"
        if order.position_side is not ExchangePositionSide.BOTH or order.side is not closing:
            return "manual_protection_direction_conflict"
        remaining = quantity_difference(order.orig_qty, order.exec_qty)
        if not math.isfinite(remaining) or remaining <= 0 or order.conditional_triggered:
            return "manual_protection_quantity_unverified"
        reserved += Decimal(str(remaining))
    if reserved > Decimal(str(holding.current_amount)):
        return "manual_protection_quantity_exceeds_holding"
    # Every opposite-side pending fill may precede the TP. Never spend a
    # same-side pending fill before it actually exists at the venue.
    net = context.ledger.net(symbol)
    if not math.isfinite(net):
        return "manual_protection_quantity_unverified"
    if intent is not None and (not math.isfinite(intent.amount) or intent.amount <= 0):
        return "manual_protection_quantity_unverified"
    available = Decimal(str(net)) * direction
    for order in context.order_book.pending(symbol, include_protective=True):
        if order.side is closing:
            if not all(
                math.isfinite(v) and v >= 0
                for v in (order.amount, order.cumulative_filled_quantity)
            ):
                return "manual_protection_quantity_unverified"
            available -= max(
                Decimal(0),
                Decimal(str(order.amount)) - Decimal(str(order.cumulative_filled_quantity)),
            )
    if intent is not None and intent.side is closing:
        available -= Decimal(str(intent.amount))
    if reserved > available:
        return "manual_protection_net_quantity_conflict"
    return None

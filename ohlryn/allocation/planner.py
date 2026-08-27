"""Pure deterministic planner for allocation order intents."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from decimal import ROUND_FLOOR, Decimal
from types import MappingProxyType

from ._validation import is_valid_symbol
from .models import (
    AccountSnapshot,
    DryRunPlan,
    PlannedOrder,
    PlannedOrderSide,
    PlanStatus,
)


def _decimal_text(value: Decimal) -> str:
    normalized = value.normalize()
    if normalized == 0:
        return "0"
    return format(normalized, "f")


def _quantity_payload(value: object) -> int | str:
    return value if type(value) is int else str(value)


def _intent_hash(
    *,
    snapshot: AccountSnapshot,
    target_weights: Mapping[str, Decimal],
    market_prices: Mapping[str, Decimal],
    allowed_universe: set[str],
    capital_utilization_pct: Decimal,
    rebalance_tolerance_pct: Decimal,
    target_quantities: Mapping[str, int],
) -> str:
    payload = {
        "version": 1,
        "account_fingerprint": snapshot.account_fingerprint,
        "capital_utilization_pct": _decimal_text(capital_utilization_pct),
        "rebalance_tolerance_pct": _decimal_text(rebalance_tolerance_pct),
        "cash_usd": _decimal_text(snapshot.cash_usd),
        "holdings": [
            {
                "symbol": holding.symbol,
                "quantity": _quantity_payload(holding.quantity),
                "mark_price": _decimal_text(holding.mark_price),
            }
            for holding in sorted(snapshot.holdings, key=lambda item: item.symbol)
        ],
        "open_orders": [
            {
                "symbol": order.symbol,
                "side": order.side.value,
                "quantity": _quantity_payload(order.quantity),
            }
            for order in sorted(
                snapshot.open_orders,
                key=lambda item: (item.symbol, item.side.value, item.quantity),
            )
        ],
        "allowed_universe": sorted(allowed_universe),
        "target_weights": {
            symbol: _decimal_text(weight) for symbol, weight in sorted(target_weights.items())
        },
        "market_prices": {
            symbol: _decimal_text(price) for symbol, price in sorted(market_prices.items())
        },
        "target_quantities": dict(sorted(target_quantities.items())),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def build_dry_run_plan(
    *,
    snapshot: AccountSnapshot,
    target_weights: Mapping[str, Decimal],
    market_prices: Mapping[str, Decimal],
    allowed_universe: set[str],
    capital_utilization_pct: Decimal,
    rebalance_tolerance_pct: Decimal,
) -> DryRunPlan:
    """Build integer deltas without exposing an order-submission capability."""
    account_nav = snapshot.account_nav
    deployable_nav = account_nav * capital_utilization_pct / Decimal("100")
    reasons: list[str] = []
    if not snapshot.cash_usd.is_finite() or snapshot.cash_usd < 0:
        reasons.append(f"invalid_cash_usd:{_decimal_text(snapshot.cash_usd)}")
    if not account_nav.is_finite() or account_nav <= 0:
        reasons.append(f"invalid_account_nav:{_decimal_text(account_nav)}")
    if not capital_utilization_pct.is_finite() or not 0 < capital_utilization_pct <= 100:
        reasons.append(f"invalid_capital_utilization_pct:{_decimal_text(capital_utilization_pct)}")
    if not rebalance_tolerance_pct.is_finite() or not 0 <= rebalance_tolerance_pct <= 100:
        reasons.append(f"invalid_rebalance_tolerance_pct:{_decimal_text(rebalance_tolerance_pct)}")

    reasons.extend(
        f"invalid_holding_quantity:{holding.symbol}:{holding.quantity}"
        for holding in sorted(snapshot.holdings, key=lambda item: item.symbol)
        if type(holding.quantity) is not int or holding.quantity < 0
    )
    seen_holding_symbols: set[str] = set()
    duplicate_holding_symbols: set[str] = set()
    for holding in snapshot.holdings:
        if holding.symbol in seen_holding_symbols:
            duplicate_holding_symbols.add(holding.symbol)
        seen_holding_symbols.add(holding.symbol)
    reasons.extend(f"duplicate_holding:{symbol}" for symbol in sorted(duplicate_holding_symbols))
    reasons.extend(
        f"invalid_holding_mark_price:{holding.symbol}:{_decimal_text(holding.mark_price)}"
        for holding in sorted(snapshot.holdings, key=lambda item: item.symbol)
        if holding.quantity != 0 and (not holding.mark_price.is_finite() or holding.mark_price <= 0)
    )
    reasons.extend(
        f"invalid_target_symbol:{symbol!r}"
        for symbol in sorted(target_weights)
        if not is_valid_symbol(symbol)
    )
    reasons.extend(
        f"unmanaged_holding:{holding.symbol}"
        for holding in sorted(snapshot.holdings, key=lambda item: item.symbol)
        if type(holding.quantity) is int
        and holding.quantity > 0
        and holding.symbol not in allowed_universe
    )
    invalid_weight_symbols = {
        symbol for symbol, weight in target_weights.items() if not weight.is_finite() or weight < 0
    }
    reasons.extend(
        f"invalid_target_weight:{symbol}:{_decimal_text(weight)}"
        for symbol, weight in sorted(target_weights.items())
        if symbol in invalid_weight_symbols
    )
    total = sum(target_weights.values(), start=Decimal("0"))
    if not invalid_weight_symbols and abs(total - Decimal("1")) > Decimal("0.000001"):
        reasons.append(f"invalid_target_weight_total:{_decimal_text(total)}")
    reasons.extend(
        f"target_outside_universe:{symbol}"
        for symbol, weight in sorted(target_weights.items())
        if weight.is_finite() and weight > 0 and symbol not in allowed_universe
    )
    reasons.extend(
        f"open_order:{order.side.value}:{order.symbol}:{order.quantity}"
        for order in sorted(
            snapshot.open_orders,
            key=lambda item: (item.symbol, item.side.value, item.quantity),
        )
    )
    priced_symbols = {
        symbol for symbol, weight in target_weights.items() if not weight.is_finite() or weight > 0
    } | {
        holding.symbol
        for holding in snapshot.holdings
        if type(holding.quantity) is int
        and holding.quantity > 0
        and holding.symbol in allowed_universe
    }
    reasons.extend(
        f"missing_price:{symbol}"
        for symbol in sorted(priced_symbols)
        if symbol not in market_prices
        or not market_prices[symbol].is_finite()
        or market_prices[symbol] <= 0
    )

    if reasons:
        return DryRunPlan(
            status=PlanStatus.BLOCKED,
            account_nav=account_nav,
            deployable_nav=deployable_nav,
            target_quantities=MappingProxyType({}),
            orders=(),
            estimated_residual_cash_usd=snapshot.cash_usd,
            intent_hash=_intent_hash(
                snapshot=snapshot,
                target_weights=target_weights,
                market_prices=market_prices,
                allowed_universe=allowed_universe,
                capital_utilization_pct=capital_utilization_pct,
                rebalance_tolerance_pct=rebalance_tolerance_pct,
                target_quantities={},
            ),
            block_reasons=tuple(reasons),
        )

    target_quantities = {
        symbol: int(
            (deployable_nav * weight / market_prices[symbol]).to_integral_value(
                rounding=ROUND_FLOOR
            )
        )
        for symbol, weight in sorted(target_weights.items())
        if weight > 0 and symbol in allowed_universe
    }
    current_quantities = {holding.symbol: holding.quantity for holding in snapshot.holdings}
    holdings = {holding.symbol: holding for holding in snapshot.holdings}
    current_symbols = {symbol for symbol, quantity in current_quantities.items() if quantity > 0}
    target_symbols = {symbol for symbol, weight in target_weights.items() if weight > 0}
    tolerance = rebalance_tolerance_pct / Decimal("100")
    utilization = capital_utilization_pct / Decimal("100")
    no_trade = current_symbols == target_symbols and all(
        abs(
            holdings[symbol].mark_price * current_quantities[symbol] / account_nav
            - target_weights[symbol] * utilization
        )
        <= tolerance
        for symbol in target_symbols
    )

    orders: list[PlannedOrder] = []
    if not no_trade:
        for symbol in sorted(set(current_quantities) | set(target_quantities)):
            delta = target_quantities.get(symbol, 0) - current_quantities.get(symbol, 0)
            if delta == 0:
                continue
            side = PlannedOrderSide.BUY if delta > 0 else PlannedOrderSide.SELL
            quantity = abs(delta)
            price = market_prices[symbol]
            orders.append(
                PlannedOrder(
                    symbol=symbol,
                    side=side,
                    quantity=quantity,
                    reference_price=price,
                    estimated_notional=price * quantity,
                )
            )
    orders.sort(key=lambda order: (order.side is PlannedOrderSide.BUY, order.symbol))
    sell_notional = sum(
        (order.estimated_notional for order in orders if order.side is PlannedOrderSide.SELL),
        start=Decimal("0"),
    )
    buy_notional = sum(
        (order.estimated_notional for order in orders if order.side is PlannedOrderSide.BUY),
        start=Decimal("0"),
    )
    residual_cash = snapshot.cash_usd + sell_notional - buy_notional
    intent_hash = _intent_hash(
        snapshot=snapshot,
        target_weights=target_weights,
        market_prices=market_prices,
        allowed_universe=allowed_universe,
        capital_utilization_pct=capital_utilization_pct,
        rebalance_tolerance_pct=rebalance_tolerance_pct,
        target_quantities=target_quantities,
    )
    return DryRunPlan(
        status=PlanStatus.NO_TRADE if no_trade else PlanStatus.READY,
        account_nav=account_nav,
        deployable_nav=deployable_nav,
        target_quantities=MappingProxyType(target_quantities),
        orders=tuple(orders),
        estimated_residual_cash_usd=residual_cash,
        intent_hash=intent_hash,
    )

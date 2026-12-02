"""Pure UI statistics for already validated canonical Trade snapshots."""

from collections import defaultdict
from dataclasses import dataclass

from ohlryn.application.attention import COST_ESTIMATED_KEY
from ohlryn.models.trade import PositionEffect


@dataclass(frozen=True)
class ObservedCosts:
    commission: float | None
    funding: float | None
    confirmed_commission: float
    confirmed_funding: float
    provisional_commission: float
    provisional_funding: float
    uses_stored_commission: bool
    uses_stored_funding: bool


def trade_order(order, costs_known):
    return {
        "order_id": order.order_id,
        "client_order_id": order.client_order_id,
        "provenance": order.provenance or {"origin": "unknown"},
        "pair": order.symbol,
        "side": order.side.name,
        "type": order.order_type.name,
        "price": order.avg_price,
        "amount": order.amount,
        "status": "FILLED" if order.is_filled else "NEW",
        "timestamp": order.timestamp,
        "position_effect": order.position_effect.value,
        "tag": order.tag,
        "fees": order.fees if costs_known else None,
        "slippage": order.slippage,
        "reference_price": order.reference_price,
        "slippage_availability": "available"
        if order.reference_price is not None
        else "unavailable",
        "slippage_pct": (
            (order.avg_price / order.reference_price - 1) * 100 * order.side.value
            if order.reference_price is not None
            else None
        ),
    }


def _risk(trade) -> dict[str, float | None]:
    """The initial stop's cost against the account at entry, computed when asked.

    A trade opened before the account was recorded still has the ratio it was
    written with; that one is against realized capital only.
    """

    realized = trade.entry_risk_pct()
    if realized is None and trade.entry_account_capital is None:
        legacy = trade.get_custom_data("risk_pct")
        realized = float(legacy) if isinstance(legacy, (int, float)) else None
    return {
        "risk_pct": realized,
        "risk_pct_equity": trade.entry_risk_pct(include_unrealized=True),
    }


def _origin(order) -> str:
    """Who decided an order: the operator from this screen, or the strategy's signal."""

    return "operator" if (order.tag or "").startswith("operator_") else "signal"


def origins(trade) -> dict[str, str | None]:
    """Who opened a trade and, once it is closed, who closed it."""

    closing = [o for o in trade.orders if o.position_effect is PositionEffect.CLOSE]
    return {
        "entry_origin": _origin(trade.orders[0]) if trade.orders else None,
        "exit_origin": _origin(closing[-1]) if closing and not trade.is_open else None,
    }


def trade_history(trade, cost):
    known = cost.commission is not None and cost.funding is not None
    total_costs = cost.commission + cost.funding if known else None
    measured = [o for o in trade.orders if o.reference_price is not None]
    complete = bool(trade.orders) and len(measured) == len(trade.orders)
    reference_notional = sum(o.reference_price * o.amount * trade.multiplier for o in measured)
    return {
        "trade_id": trade.id,
        "pair": trade.pair,
        "side": trade.side.name,
        "type": trade.orders[0].order_type.name if trade.orders else "UNKNOWN",
        "entry_price": trade.entry_price,
        "exit_price": trade.exit_price,
        "amount": trade.amount,
        "entry_time": trade.entry_date,
        "exit_time": trade.exit_date,
        "pnl": trade.pnl,
        "pnl_pct": trade.pnl_pct,
        "exit_reason": trade.get_custom_data("exit_tag"),
        **origins(trade),
        "leverage": trade.leverage,
        "is_open": trade.is_open,
        "fees": cost.commission,
        "funding_fee": cost.funding,
        "total_costs": total_costs,
        "net_pnl": trade.pnl - total_costs if known and not trade.is_open else None,
        "cost_availability": "available" if known else "unavailable",
        "slippage": trade.slippage,
        "slippage_availability": "available"
        if complete
        else "partial"
        if measured
        else "unavailable",
        "slippage_pct": (
            trade.slippage / reference_notional * 100
            if complete and reference_notional > 0
            else None
        ),
        "orders": [trade_order(o, cost.commission is not None) for o in trade.orders],
        "custom_data": trade.custom_data or None,
        "strategy_id": trade.strategy_id,
        **_risk(trade),
    }


def position(trade, mark, cost, *, mismatched=False):
    """One open holding priced at ``mark``.

    ``mismatched`` is a holding whose ledger quantity the account does not
    hold (a split the ledger has not been told of): priced off the ledger, its
    result would be one nobody made, so it is left unknown and said why.
    """
    request = trade.take_profit_request
    percent = None
    if request is not None:
        percent = request.percent
        if percent is None and request.amount is not None and trade.current_amount > 0:
            percent = request.amount / trade.current_amount
    return {
        "pair": trade.pair,
        "side": trade.side.name,
        "amount": trade.current_amount,
        "entry_price": trade.current_average_price,
        "current_price": mark,
        "unrealized_pnl": None if mismatched else trade.calculate_unrealized_pnl(mark),
        "unrealized_pnl_pct": None if mismatched else trade.calculate_unrealized_pnl_pct(mark),
        "venue_mismatch": mismatched,
        # Restated to the account's count with the money paid kept: the average
        # price is a cost per share estimated from then, not one paid.
        "cost_basis": "estimated_after_mismatch"
        if trade.get_custom_data(COST_ESTIMATED_KEY)
        else "ledger",
        "leverage": trade.leverage,
        "entry_time": trade.entry_date,
        "stop_loss": trade.stop_loss,
        "take_profit": trade.take_profit,
        "take_profit_percent": percent,
        "funding_fee": cost.funding,
        "cost_availability": "available"
        if cost.commission is not None and cost.funding is not None
        else "unavailable",
        "orders": [trade_order(o, cost.commission is not None) for o in trade.orders],
        "custom_data": trade.custom_data or None,
        "is_managed": trade.strategy_id is not None,
        "strategy_id": trade.strategy_id,
        **origins(trade),
        **_risk(trade),
    }


def stats(rows):
    """Match existing UI gross-PnL win/loss and signed-cost definitions."""
    trades = [trade for trade, _ in rows]
    pnls = [t.pnl for t in trades]
    gains = sum(p for p in pnls if p > 0)
    losses = -sum(p for p in pnls if p < 0)
    streak = longest = 0
    for pnl in pnls:
        streak = streak + 1 if pnl <= 0 else 0
        longest = max(longest, streak)
    fees = sum(cost.confirmed_commission for _, cost in rows)
    funding = sum(cost.confirmed_funding for _, cost in rows)
    unconfirmed_count = sum(cost.commission is None or cost.funding is None for _, cost in rows)
    known = unconfirmed_count == 0
    total_costs = fees + funding
    provisional_fees = sum(cost.provisional_commission for _, cost in rows)
    provisional_funding = sum(cost.provisional_funding for _, cost in rows)
    provisional_costs = provisional_fees + provisional_funding
    stored_count = sum(cost.uses_stored_commission or cost.uses_stored_funding for _, cost in rows)
    wins = sum(p > 0 for p in pnls)
    durations = [(t.exit_date - t.entry_date).total_seconds() / 60 for t in trades if t.exit_date]
    count = len(trades)
    return {
        "total_pnl": sum(pnls),
        "total_fees": fees,
        "total_funding_fee": funding,
        "total_costs": total_costs,
        "net_pnl": sum(pnls) - total_costs if known else None,
        "provisional_total_fees": provisional_fees,
        "provisional_total_funding_fee": provisional_funding,
        "provisional_total_costs": provisional_costs,
        "provisional_net_pnl": sum(pnls) - provisional_costs,
        "provisional_cost_source": (
            "confirmed_ledger" if stored_count == 0 else "stored_trade_and_confirmed_ledger"
        ),
        "stored_cost_trade_count": stored_count,
        "cost_availability": "available" if known else "unavailable",
        "unconfirmed_cost_trade_count": unconfirmed_count,
        "trade_count": count,
        "win_count": wins,
        "loss_count": count - wins,
        "win_rate": wins / count * 100 if count else 0,
        "avg_return_pct": sum(t.pnl_pct for t in trades) / count if count else 0,
        "profit_factor": gains / losses if losses else 0,
        "best_trade_pnl": max(pnls, default=0),
        "worst_trade_pnl": min(pnls, default=0),
        "max_consecutive_losses": longest,
        "avg_duration_minutes": sum(durations) / len(durations) if durations else 0,
        "long_count": sum(t.side.value == 1 for t in trades),
        "short_count": sum(t.side.value == -1 for t in trades),
    }


def periods(rows, fmt):
    groups = defaultdict(list)
    for trade, cost in rows:
        if trade.exit_date:
            groups[trade.exit_date.strftime(fmt)].append((trade, cost))
    result = []
    for key, group in sorted(groups.items()):
        values = stats(group)
        result.append(
            {
                "period": key,
                "pnl": values["total_pnl"],
                "fees": values["total_fees"],
                "funding_fee": values["total_funding_fee"],
                "total_costs": values["total_costs"],
                "net_pnl": values["net_pnl"],
                "provisional_total_fees": values["provisional_total_fees"],
                "provisional_total_funding_fee": values["provisional_total_funding_fee"],
                "provisional_total_costs": values["provisional_total_costs"],
                "provisional_net_pnl": values["provisional_net_pnl"],
                "provisional_cost_source": values["provisional_cost_source"],
                "stored_cost_trade_count": values["stored_cost_trade_count"],
                "cost_availability": values["cost_availability"],
                "unconfirmed_cost_trade_count": values["unconfirmed_cost_trade_count"],
                "trade_count": values["trade_count"],
                "win_rate": values["win_rate"],
            }
        )
    return result


def performance(rows, all_rows, positions, account, pairs, strategies):
    trades = [trade for trade, _ in rows]
    totals = stats(rows)
    known = totals["cost_availability"] == "available"
    by_pair = defaultdict(list)
    for trade, cost in rows:
        by_pair[trade.pair].append((trade, cost))
    cumulative = {}
    net = gross = provisional_net = 0
    for trade, cost in rows:
        if known:
            net += trade.pnl - cost.confirmed_commission - cost.confirmed_funding
        provisional_net += trade.pnl - cost.provisional_commission - cost.provisional_funding
        gross += trade.pnl
        at = int((trade.exit_date or trade.entry_date).timestamp())
        cumulative[at] = (net, gross, provisional_net)  # combine simultaneous closes
    return {
        **totals,
        "total_unrealized_pnl": None
        if any(p["unrealized_pnl"] is None for p in positions)
        else sum(p["unrealized_pnl"] for p in positions),
        "initial_capital": None,
        "current_capital": account["wallet_balance"],
        "roi_pct": None,
        "account_balance": account,
        "ath_capital": None,
        "ath_drawdown_pct": None,
        "first_trade_time": min((t.entry_date for t in trades), default=None),
        "last_trade_time": max((t.exit_date for t in trades if t.exit_date), default=None),
        "per_pair": [{"pair": pair, **stats(group)} for pair, group in sorted(by_pair.items())],
        "daily_returns": periods(rows, "%Y-%m-%d"),
        "weekly_returns": periods(rows, "%G-W%V"),
        "monthly_returns": periods(rows, "%Y-%m"),
        "yearly_returns": periods(rows, "%Y"),
        "cumulative_pnl": [
            {"time": at, "pnl": value[0]} for at, value in sorted(cumulative.items())
        ]
        if known
        else [],
        "cumulative_pnl_gross": [
            {"time": at, "pnl": value[1]} for at, value in sorted(cumulative.items())
        ],
        "cumulative_pnl_provisional": [
            {"time": at, "pnl": value[2]} for at, value in sorted(cumulative.items())
        ],
        "available_pairs": sorted({t.pair for t, _ in all_rows}),
        "available_strategies": sorted({t.strategy_id for t, _ in all_rows if t.strategy_id}),
        "scope": {"pairs": sorted(pairs), "strategy_ids": sorted(strategies)},
        "capital_basis": "unavailable",
        "availability": {
            "ath": "unavailable",
            "initial_capital": "unavailable",
            "net_pnl": totals["cost_availability"],
        },
    }

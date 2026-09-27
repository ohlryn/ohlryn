"""Project certified capital facts without treating startup sizing as a lifetime basis."""

from __future__ import annotations

import math
from datetime import datetime


def certified_initial(capital, trades, *, strategy_id=None):
    if not capital:
        return None
    account = capital.get("account") or {}
    basis = (
        account.get("basis")
        if strategy_id is None
        else next(
            (
                item.get("basis")
                for item in capital.get("strategies", ())
                if item["strategy_id"] == strategy_id
            ),
            None,
        )
    )
    if (
        not basis
        or basis.get("history_scope") != "full_history"
        or basis.get("certified") is not True
    ):
        return None
    try:
        amount = float(basis["amount"])
        at = datetime.fromisoformat(basis["effective_at"])
        relevant = [
            trade for trade in trades if strategy_id is None or trade.strategy_id == strategy_id
        ]
        if not math.isfinite(amount) or amount <= 0 or at.tzinfo is None:
            return None
        if any(trade.entry_date < at for trade in relevant):
            return None
    except (KeyError, TypeError, ValueError):
        return None
    return amount


def with_capital(report, capital, trades, *, pairs=(), strategy_ids=()):
    """Lifetime trade returns and observed account-window returns stay explicitly scoped."""
    result = dict(report)
    initial = None
    if not pairs and len(strategy_ids) <= 1:
        initial = certified_initial(
            capital, trades, strategy_id=strategy_ids[0] if strategy_ids else None
        )
    if initial is not None:
        result["initial_capital"] = initial
        result["capital_basis"] = "certified_full_history"
        result["roi_pct"] = (
            result["net_pnl"] / initial * 100 if result["net_pnl"] is not None else None
        )
        result["availability"] = {**result["availability"], "initial_capital": "available"}
    if not capital or pairs or strategy_ids:
        return result
    account = capital.get("account")
    if account:
        # The series has a point per tick -- 17k points and 3.6MB of a 3.6MB
        # response on a live account -- and the screen reads only the current
        # one. The projection keeps the whole path for the metrics above.
        result["account_capital"] = {
            **account,
            "equity_history": account.get("equity_history", [])[-1:],
        }
    return result

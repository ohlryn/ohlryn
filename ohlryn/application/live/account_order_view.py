"""Bound terminal history without ever dropping a still-open account order."""

TERMINAL_ACCOUNT_STATUSES = frozenset({"filled", "canceled", "cancelled", "rejected", "expired"})


def account_order_window(rows, limit=200):
    selected, history = [], 0
    for row in sorted(rows, key=lambda r: r["updated_at"], reverse=True):
        terminal = row["status"].lower() in TERMINAL_ACCOUNT_STATUSES
        if not terminal or history < limit:
            selected.append(row)
        if terminal:
            history += 1
    return selected, history > limit

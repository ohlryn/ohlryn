---
title: "Mark prices and liquidation"
section: "Engine behavior"
purpose: "Check which prices drive valuation and liquidation decisions."
---

# Mark and liquidation policy

How an open position is marked, and how a breach is decided under cross and isolated margin.

Every run declares both `mark_policy` and `liquidation_policy`; neither has an
implicit default. The exact mark identifiers are `position_worst` and
`underlying_netting`. `maintenance_margin_rate` is a finite decimal fraction in
`[0, 1)`. Cash requires `position_worst` and rate `0`. Cross and isolated require
a rate strictly between `0` and `1`; only cross may use `underlying_netting`,
while isolated requires `position_worst`.

With `position_worst`, each position is marked against itself: a long at the
candle low and a short at the candle high. `underlying_netting` groups positions
by their instrument's declared `currency` and marks every member of a group in
the group's net notional direction: a net-long group at its lows, a net-short
group at its highs, and a flat group with no intra-candle shock at all. A long spot and a short perpetual on the same coin therefore cancel
instead of both being marked against themselves. The equity curve and the
liquidation check use the same marks, so one run never reports one book two
ways.

Cross compares account equity at those marks with the maintenance margin at
those marks, `mark * quantity * multiplier * rate` summed over the open
positions in the settlement currency. Equity from one position offsets another under shared collateral. A
breach occurs at `equity <= maintenance`: every open position is closed at its
mark, and once none remains the account's cash is set to zero.

Isolated evaluates each position on its own. Its liquidation prices are
`entry * (1 - 1 / leverage + rate)` for a long and
`entry * (1 + 1 / leverage - rate)` for a short. A candle low at or below a
long's price, or a high at or above a short's, is a breach; only that position
is closed, at its liquidation price, and the rest stay open.
`ohlryn.backtest.resolve_isolated_liquidation_price` is the function the engine
prices them with. It is public so a caller holding its own positions gets the
same number; it requires a strictly positive entry price and a leverage of at
least `1`, and refuses a result that is not finite.

`margin.cash` covers one long cash position, the entry sufficiency check, and
per-event cash risk evaluation. The event-driven runtime runs a cash account at
leverage 1 with no short and resolves no liquidation for it, since it owes no
margin on what it paid for. `margin.cross` and `margin.isolated` are applied
by that runtime, long and short alike, at the leverage each strategy declares.
Neither implements partial liquidation or ADL, and the capability manifest
states what each runtime applies of what it offers.

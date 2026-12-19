---
title: "Stops, targets and shared accounts"
section: "Live operations"
purpose: "Choose where to place protective orders and check which positions the bot manages."
---

# Stops, targets and shared accounts

## Local and exchange protection

Choose `live.stop_loss` and `live.take_profit` independently. Both default to `local`.
For example, use `venue` for the stop if it must remain active while the bot is offline.
[Limit take profit](writing-a-strategy.md#take-profit-with-a-resting-limit) requires exchange placement.

While a position is open, Ohlryn calls `custom_stop_loss` and `custom_take_profit` once per
candle for updates, using the next candle's opening price, as in a backtest. Between closes,
the engine compares incoming prices with the latest levels. Backtests simulate when orders
can trigger but do not reproduce exchange-specific trigger rules.

| `placement` | What it does | What it costs |
|---|---|---|
| `local` (default) | The engine holds the level against every pushed price and closes at market when it is reached, resolved by the same function that resolves a backtest's stop | Protects nothing while the process is down |
| `venue` | A stop order rests at the exchange, replaced when the stop moves. Whatever quantity the venue holds no live stop for -- while it is being moved, after a refusal, on a venue that holds no conditional order -- the engine watches as it would a `local` one | Triggers on the venue's own rule rather than on the price this engine read, so it can fire where a backtest would not |

`both` -- a venue order and a local watch racing for one quantity -- is no
longer a placement; a document stating it is refused. A `venue` target on a
venue that holds no conditional order is watched by the engine as a `local`
one; `live doctor` and the start-up log say which it is for each strategy.

Outside the strategy's `calendar` nothing about a held position is decided: no
locally watched stop or target, no exit, no resize, no ladder. A breach while
the session is shut is acted on when the session opens.

What rests at the
venue fills there regardless, so a `venue` stop still protects a position
across a closed session -- and can fire on a move the strategy never trades
in. A backtest follows the same rule: it loads no candle outside the
calendar for a strategy that only watches locally, and for one with a venue
order it loads the market's candles and fills only that order on them.

A target may take the position whole or in part: a `TakeProfitRequest` whose
`percent` is below one, or whose `amount` is below what is held, reduces and
leaves the rest. The next close sees the smaller position and asks about the
level after this one — where a backtest walks the whole ladder inside one
candle, because its fill is instant and this one is an order that has not
filled yet.

## Fills, cancellations and replacement orders

When a fill changes the position, the engine checks protection against the quantity
in the strategy ledger. It can do this immediately when the strategy has already
analyzed the instrument. A position recovered before analysis waits for the next evaluation.

A stop and target can rest together. Changing one leaves the other in place.
When the position closes, the engine withdraws its remaining protection after settlement
and checks again at candle close. **Exchange take profits use `reduceOnly`. Strategy stops
use the strategy's remaining quantity**, which can differ from the account's net position.

- **Replacing a stop.** The engine watches the uncovered quantity while waiting for cancellation. If the price reaches the stop, it requests a market exit.
- **Checking a resting stop.** The deadline schedules a status check. It does not expire the stop.
- **Unknown conditional orders.** The bot reports orders it cannot identify as its own at startup and during audits. It leaves them in place, including manual orders and orders whose checkpoint is missing.

## Exchange stops per strategy

Setting `live.stop_loss` to `"venue"` submits a conditional market stop for the remaining quantity in that strategy's ledger. Binance USD-M uses `CONTRACT_PRICE` and Bybit uses `LastPrice` as the trigger source. Opposing strategies on one instrument each keep their own stop quantity. These stops do not use account-net `reduceOnly`: if A owns long 3 and B owns short 2, A's sell 3 leaves B's short 2 in the ledger. A venue may reject a triggered stop for insufficient margin or quantity limits.

Replace a stop only after the venue confirms cancellation and intervening fills reach the
ledger. The engine watches uncovered quantity on the price stream and closes it at market
at the stop. This covers cancellation gaps, refusals, pending acknowledgement and venues
without conditional orders. Resting venue stops cover their own quantity. Entry and
increase fills register protection immediately, without a candle fetch or close.

A `local`
stop uses the price watch. Venue `take_profit` is placed unless the stop already closed
the position. The next candle close adds no duplicate orders. Check
`positions[].stop_protection` for requested, independently observed resting and uncovered
quantities, unknown state and last confirmation time. An ACK establishes neither
protection nor future fill.

On a stop rejection or unknown-state alert, compare the strategy ledger quantity, venue conditional orders, and account net position before restoring protection. External/manual orders are recorded as reconciliation evidence; the run does not adopt or cancel them. Before enabling venue stops on a live account, decide whether the cancel/resubmit gap is acceptable and define when a failed stop pauses new entries and when that pause clears.

## Reconcile shared positions and orders

Use the venue for actual holdings and open orders. The fill ledger determines each strategy’s position and P&L. External balances and orders are never assigned to arbitrary strategies.

| Situation | Exposure-increasing orders |
| --- | --- |
| Startup or reconnect | Wait for full reconciliation. Hold mismatched symbols until a later read agrees. |
| External conditional order | Hold until a complete open-order read clears it. Ordinary limits and Bybit conditional limits reported as plain limits do not block entries. |
| Healthy stream | Periodic audits report discrepancies and release resolved holds without adding new ones. Venues without a stream use the latest audit. |

**Manual protection exception** — The venue must explicitly report one-way `BOTH`, `reduceOnly=true` and `closePosition=false`. After pending managed closes and the candidate intent, total remaining protection must fit both the Manual holding and the ledger net in that direction. Missing flags, close-all orders, overbooking or a possible net reversal keep entries held.

Admission survives restarts and is reassessed after fills and audits. It grants no external cancellation or replacement rights. Strategy decisions and risk reductions continue. Verified-run, order enablement, margin, leverage and safety checks still apply. The venue determines fills and rejections.

**Records** — Position discrepancies generate fresh evidence only when quantity or direction changes. `unmanaged_orders` counts newly observed external orders and recovered orders a read-only run must leave alone. Detected origin is informational (`origin_detail`).

The Manual console separates holdings, open orders, order history and closed positions or fills. Page beyond the 200-row cache for older recorded history. Uncollected history is unavailable. **Close only the Manual quantity.** Closing the account position can also close strategy quantity and reverse the Manual share. This raises a warning without a compensating order.

Take-profit estimates use linear contract quantity and multiplier before fees, funding and slippage. Inverse, unknown, oversized and close-all quantities have no estimate. Select X and confirm the order ID, side, remaining quantity and price to cancel. Review changes again and retain the same request ID if the receipt is uncertain.

### Manual positions

An operator can hold a position on the same account as their own, under the
reserved owner `manual` (see
[operator controls](operator-controls.md)). The account is then
expected to hold `Σ strategies + manual`; only what is left over is the
unexplained difference that holds entries back and raises the disagreement
alert. A portfolio strategy's account check and the funding attribution use the
same definition.

A manual holding comes from orders placed in that owner's
name, from fills the account's order history shows were placed outside Ohlryn
(the venue's app or API -- never a liquidation, auto-deleveraging or settlement
the venue made itself), or from a difference the operator explicitly registers.
No strategy is ever given it. Its own closing levels, stop-loss risk history and
leverage rules are in [operator controls](operator-controls.md).

On a one-way account the venue nets the manual holding and the strategies'
positions into one position, so these rules keep a strategy's decrease off the
manual quantity:

- A strategy's close is sized from its own ledger and is not reduce-only, so it
  takes exactly the strategy's quantity. Where the manual holding leans the
  other way -- a strategy short 1.028 and the operator's own long 0.002, which
  the account shows as short 1.026 -- the close buys 1.028, the account crosses
  to long 0.002, and that is the manual holding left as it was. A manual
  holding on the strategy's own side is left behind the same way.
- A venue take profit is reduce-only, which is account-net wire semantics, so
  it is placed for no more than the account holds on the side it closes: 1.026
  in that example. Binance documents refusing a reduce-only order larger than
  the position; Bybit trims or cancels it. A resting target whose size is no
  longer the one to send -- larger, or an untouched one cut down for the other
  owner, once that owner is gone -- is cancelled first and only then replaced, and when nothing
  is left on that side no target rests at all. The strategy's remainder stays
  its own: its venue stop covers it and its exits close it, neither
  reduce-only.
- A decrease below the venue's minimum order value goes reduce-only only when
  the account holds enough on that side, which a manual holding leaning the
  other way can prevent; it is then reported for a manual close, as before.

Funding is not split between a strategy and a manual holding on the same
instrument: while both hold it, that instrument's funding stays unattributed.
Manual PnL is shown with the holding, never in a strategy's figures. Hedge-mode
accounts are not supported: positions are reconciled per symbol and orders
carry no position side.

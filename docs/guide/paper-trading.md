---
title: "Paper trading"
section: "Live operations"
purpose: "Follow exchange prices and inspect simulated fills, fees and funding in a separate ledger."
---

# Paper trading

## Run one round from the new project

From `my-project`, copy `configs/my-strategy.jsonc` after [backtesting your revised
strategy](writing-a-strategy.md).

```bash
cp configs/my-strategy.jsonc configs/paper.jsonc
```

In `configs/paper.jsonc`, add this line after `"timeframe": "1h"` in the
`strategies[0]` object. Add a comma after the timeframe line.

```jsonc
"live": {"verified_run": "runs/revised-strategy"}
```

A relative `verified_run` starts one level above the folder containing the
bot file. For `configs/paper.jsonc`, that is the project root, so
`runs/revised-strategy` points to the saved backtest. If you backtested with a
different run ID, use that name here.

Add these three fields at the top level of `configs/paper.jsonc`, before
`"strategies"`. Keep the existing account, strategy and costs.

```jsonc
"workspace": {"source": "external", "path": "../strategies", "layout": "direct"},
"venue": {
  "exchange": "binance",
  "market": "futures",
  "position_mode": "one-way",
  "paper": {}
},
"runtime": {"directory": "../.ohlryn/paper", "orders": "enabled"},
```

The workspace path and runtime directory are relative to `configs/`.
`layout: "direct"` loads Python files directly from `strategies/`. The empty
`venue.paper` object takes the starting balance and trading costs from the
backtest settings.

```bash
ohlryn live doctor --config configs/paper.jsonc
ohlryn live safety re-arm --config configs/paper.jsonc --incident-id uninitialized
ohlryn live run --config configs/paper.jsonc --rounds 1
```

Look for `orders: paper` in the doctor output. The safety command allows the
new local ledger to accept simulated orders. The run reads public Binance
prices and exits after one round. A round can finish with zero orders when
there is no signal. The files `trades.db` and `paper_venue.db` are in
`.ohlryn/paper/`.

## Set up a paper account

For a public market, replace `venue.credentials` with `venue.paper` and set
`runtime.orders` to `"enabled"`. The exchange supplies candles, prices, instrument rules
and settled funding rates. The local paper ledger fills the orders. Use a separate
`runtime.directory` for each paper account.

Paper and live trading share the same order processing,
per-strategy ledger in `trades.db`, stops and targets, safety controls, monitor API,
console and Telegram notifications.

```jsonc
{
  "venue": {
    "exchange": "binance",
    "market": "futures",
    "position_mode": "one-way",
    "paper": {"starting_balance": 10000, "slippage_bps": 2}
  },
  "runtime": {"directory": "runtime", "orders": "enabled"}
}
```

<div class="field-list" markdown="1">

| Field | What it states |
|---|---|
| `venue.paper.starting_balance` | Settlement-currency balance a **new** book opens with. Defaults to `account.initial_cash`, the cash the verifying backtest started with. An existing book keeps its own balance |
| `venue.paper.maker_fee` / `taker_fee` | Fractions of notional. Both default to `cost_model.commission` unless `maker_commission` specifies the maker fee. The highest rate for each applies across strategies. |
| `venue.paper.slippage_bps` | What a taker fill pays against the price it saw, in basis points. Defaults to the backtest's `cost_model.slippage` (`0.0002` is 2), the highest where strategies differ |

</div>

Use `"paper": {}` to accept all defaults. Configuration validation fails if you combine
`venue.paper` with `venue.testnet` or `runtime.orders: "disabled"`.

Only include credentials the connector lists in `MARKET_DATA_CREDENTIALS` for reading
market data. Binance and Bybit require none. KIS requires an app key and secret.
The bot refuses to start if `venue.credentials` includes an account number or an
order-signing key.

## Verification before the first order

Each strategy must match its `verified_run` before the bot can place a paper order.
Paper authorization only allows changes to the local paper ledger.

`live doctor` prints `orders: paper`, the book's path
and the fees and slippage it fills with, and needs no key exported beyond what
reading the venue's market takes. Initialize
the [runtime safety state](live-safety.md#runtime-safety-controls). A new `trades.db` starts
`entry-halted` in paper too.

## Simulated fills and costs

- A market order fills at once at the price the run sees, moved against it by
  `slippage_bps`, and pays the taker fee — the backtest's sign rule.
- A limit order that crosses fills at once as a taker, no worse than its limit.
  One that does not rests and fills at its own price, as a maker, once the
  price reaches it. A post-only order that would cross expires; an IOC or FOK
  order that would rest expires.
- `STOP_MARKET` and `TAKE_PROFIT_MARKET` rest until the price crosses their
  trigger, report themselves triggered and fill as market orders. One that
  would trigger at once is refused, as the venues refuse it.
- `reduce_only` is held to the position, and an order that adds exposure the
  book cannot margin is refused. Leverage is what the run sets.
- Funding is charged at every settlement the venue published while a position
  was held, on the position held at that instant, at the settled rate and
  price. It reaches `trades.db` through the same cost ledger a funded run's
  venue ledger does.
- What the venue does not take, the book does not either: on a venue that
  declares no market order, no conditional order or no client order id, the
  book refuses that order as the venue would.

**On a cash-equity venue** (one that declares no margin, such as KIS):

- The book is a cash account. A buy is paid from cash -- the balance less what
  the holdings cost and what resting buys hold back, never an unrealized gain
  -- at leverage one, and a sell takes off at most the shares held and not
  already offered by a resting sell, so nothing opens a short.
- It keeps the exchange's hours (`nyse_rth`, as the backtest fills stocks):
  nothing fills while the exchange is shut, a market order then is refused, a
  limit that would cross rests until a price inside the next session reaches
  it, and an order expires at the close of the session it was placed for, as
  the broker cancels it.
- A cash dividend on the shares held going ex -- bought before the ex-date --
  is paid into cash once, gross, when the venue first states its amount (KIS
  states it around the payment). It is not a deposit, so it is not reported as
  a cash flow: like a funded account's dividend it shows as cash.

Resting orders are checked against every price pushed on the run's price
stream, before an order is placed or looked up, and once a second against a
price read by REST while none has been pushed recently, so a level crossed and
recrossed between two of those is not seen.

An account read never fills
anything; it reports the book as it stands. What the book fills on its own is
pushed to the run on an in-process order stream the moment it happens, the way
a funded run hears its venue while the venue's stream is connected.

## Saved orders and positions

`runtime/paper_venue.db` holds every order, fill, position,
leverage setting, funding charge, dividend paid and the balance. A restart reads it back and
recovers exactly as a funded run recovers from the venue, ledger-against-venue
reconciliation included. Deleting it starts a new account; keep it beside
`trades.db`, because each describes the other.

A paper run and a run on the account never share a `runtime.directory`. The
ledger in `trades.db` does not know which kind of account it describes, so
assembly refuses a directory that holds a paper book for a run on the account
(`disabled` included), and refuses a directory where a run on the account has
recorded orders or trades for a paper run. Moving a strategy from paper to the
account is a new directory, with its safety state initialized again.

## Compare trading modes

In paper mode, the monitor API shows both `orders_enabled: true` and
`order_mode: "paper"` under `process`. Look for the **Paper** badge in the console
and the server name `<name> · PAPER` in every Telegram message.

On small screens, swipe across the table to compare all four modes.

| Feature | `disabled` | `paper` | testnet | `enabled` |
|---|---|---|---|---|
| Market data | Live | Live | Testnet | Live |
| Order handling | No orders | Local paper ledger | Testnet | Live account |
| Ledger, protective orders and recovery | No | Yes | Yes | Yes |
| Credentials | Required | Only if needed for market data | Testnet keys | Required |
| `verified_run` | Optional | Required | Required | Required |

### Interpret the results

Paper trading shows how the strategy responds to live prices and how the engine
handles orders. Actual fills and returns can differ because the simulation omits
order book depth, queue position, partial fills, liquidation and auto-deleveraging (ADL).

All strategies on a paper account share commission and slippage rates because the
venue interface passes orders to the ledger without a strategy identifier.
For each rate omitted from `venue.paper`, the account uses the highest corresponding
value across the strategies’ backtest `cost_model` settings. A strategy that assumed
lower costs may pay more in paper trading. Set shared rates in `venue.paper` or
use separate paper bots to match different backtest rates.

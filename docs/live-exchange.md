---
title: "Exchange support"
section: "Engine behavior"
purpose: "Compare the order types and queries each connector supports."
---

# Live exchange access

`ohlryn.live` reads and writes a real exchange account: balances, positions,
orders, fills, funding, and the websocket streams that report them as they
happen.

Authenticated exchange transports are an optional extra. The connector layer
receives credentials from its caller; it never resolves them itself.

!!! warning "A connector is not the lifecycle owner"

    Nothing here decides what to trade. A connector performs authenticated
    transport and parsing. The separate [live execution lifecycle](live-execution.md)
    owns canonical order state and recovery. The [live application](guide/live-trading.md)
    composes strategies and drives their schedules; a custom host may compose
    these library seams itself.

## Installing

From a repository checkout (the package is not published to an index yet):

```
pip install '.[live]'
```

A default install has no HTTP or websocket client at all, because a backtest
never opens a socket. Calling into `ohlryn.live` without the extra raises
`LiveDependencyError`, which names the command above rather than failing with
an `ImportError` from inside a transport layer.

## Credentials are given, never found

A connector takes credential **values**:

```python
from ohlryn.live import BinanceFuturesClient, BybitFuturesClient, Secret

client = BinanceFuturesClient(api_key=Secret(api_key), secret_key=Secret(secret_key))
# The same credential boundary applies to Bybit.
bybit = BybitFuturesClient(api_key=Secret(api_key), secret_key=Secret(secret_key))
```

`ohlryn.live` never reads an environment variable, never resolves an account
profile, and never learns which account it is trading. The bot document names
the environment variables a deployment uses (`api_key_env`, `secret_key_env`,
…), and `ohlryn.application.live.account.resolve_credentials` reads them and
passes the results in here.

`Secret` redacts its string and representation; only its explicit `reveal()`
method returns the raw value at a signing or authenticated transport boundary.
Connector classes declare the required keyword names through
`REQUIRED_CREDENTIALS`, so a resolver can validate configuration before any
network access without branching on the venue.

That split is what lets one connector serve more than one account, and it is
why a credential cannot leak into a run artifact: this package never holds the
mapping between an account and its secret.

### Without credentials: the public market only

Binance and Bybit connectors can be built with no credentials at all, which
is how a paper run reads the market (see
[Paper trading](guide/live-trading.md#paper-trading)):

```python
market = BinanceFuturesClient()  # both keys or neither
await market.initialize()
frame = await market.fetch_ohlcv("BTC/USDT:USDT", "1m", limit=100)
```

Such a client reads candles, prices, instrument rules and settled funding
rates, and nothing that belongs to an account. A request that would need a
signature raises `CredentialsNotGiven` before anything is sent, and on Binance
an order is refused before it takes a rate-limit slot. On Binance,
`initialize()` skips the order rate limit, which only an account can be asked
for, and `get_max_leverage()` answers `None` (unknown) without asking for the
account's leverage brackets.
`order_stream()` raises `UnsupportedOperation`, because there is no account to
stream. `public_only` says which kind of client you hold. KIS has no public
half and always needs credentials.

## Clock synchronization and bounded timestamp recovery

On Binance and Bybit, `initialize()` first samples the venue's public
server-time endpoint (KIS authenticates with a token rather than a signed
timestamp and takes no clock sample). The
offset uses the midpoint between the local send and receive times, rather than
pretending the response arrived with zero latency. Concurrent timestamp
refusals share one refresh; a generation check keeps callers that were already
waiting from starting another.

| Venue | Explicit refusal | Automatic semantic retry |
| --- | --- | --- |
| Binance USDⓈ-M | signed `GET` returns `-1021` | synchronize, then send that read once more with a new timestamp and signature |
| Binance USDⓈ-M | signed write returns `-1021` | none; surface the refusal |
| Bybit V5 | any signed request returns `10002` | synchronize, then send the same query or JSON body once more with a new timestamp and signature |

The recovery is triggered only by the parsed venue refusal above. A timeout,
connection loss, ambiguous HTTP 5xx response, or unknown error never enters
this recovery or starts a clock refresh; this change does not expand the
connector's pre-existing transport/error retry policy. That pre-existing
policy can separately replay signed writes after some connection, server, or
rate-limit failures. The one request sent after timestamp recovery is final:
its transport or application error is surfaced rather than entering that
policy. If startup synchronization fails, initialization continues on the host
clock. If refusal recovery cannot synchronize, the refusal is surfaced; if the
retried request receives the timestamp refusal again, the second refusal is
surfaced.

This behavior was checked on 2026-08-23 against Binance's official
[timing security](https://developers.binance.com/docs/derivatives/usds-margined-futures/general-info),
[error codes](https://developers.binance.com/docs/derivatives/usds-margined-futures/error-code),
and [server-time endpoint](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Check-Server-Time),
and Bybit's official [authentication window](https://bybit-exchange.github.io/docs/v5/guide),
[`10002` definition](https://bybit-exchange.github.io/docs/v5/error),
[server-time endpoint](https://bybit-exchange.github.io/docs/v5/market/time), and
[`pybit` retry classification](https://github.com/bybit-exchange/pybit/blob/master/pybit/_http_manager.py).

## Reading an account

```python
await client.initialize()

balances = await client.get_balance()
settlement_balance = balances[client.balance_currency]
positions = await client.get_positions()

for position in positions:
    print(position.symbol, position.direction, position.position_amount)

await client.close()
```

After the best-effort clock sample where there is one, `initialize()` loads the venue's instrument
constraints and its order rate limit. Do it once before trading: quantities and
prices are quantized against what it loads, and an order that is not quantized
is rejected.

A pair may be spelled either way — `BTC/USDT:USDT` as Ohlryn writes it, or
`BTCUSDT` as the venue does.

## What a connector reports

Exchange responses are their own values, separate from the domain types a
strategy sees in `ohlryn.models.trade`. An `ExchangeOrder` is what the venue
says about an order; an `Order` is what a strategy's accounting made of it.
Converting between them is a consumer's policy, so no connector does it.

Two of those values are worth reading carefully.

**Position margin is quoted at entry.** Venues publish a position's initial
margin against the *mark* notional, which moves with the market.
`ExchangePosition.initial_margin` is instead the margin committed at the entry
average — what a caller reconciling against its own entries actually needs.

**Position slot and direction are separate facts.**
`ExchangePosition.position_side` preserves the venue's position-mode slot:
`BOTH` in one-way mode, or `LONG`/`SHORT` in hedge mode. `direction` says
whether the open quantity is actually long or short, and `position_amount` is
always absolute. Leverage is a `float` because venues may publish fractional
leverage.

**An observed cost is not a modeled one.** `ObservedCostEvent` is a charge the
exchange actually made. It is deliberately not the cost a backtest models, and
the two must not be added together. Its `amount` is signed the way a ledger
reads — **positive means paid, negative means received** — regardless of how
the venue happened to sign it.

An observed cost carries no account identifier and no raw payload. The account
is a deployment's secret and the raw row is the venue's private shape; a
consumer that needs either keeps its own record.

## What a venue does not do

Venues do not offer the same operations, and this contract does not pretend
otherwise. Where a venue cannot answer, it says so rather than answering
emptily:

- An operation the venue does not provide raises `UnsupportedOperation`. An
  unsupported ledger read is not an empty ledger, and reporting one as the
  other would say the account was charged nothing.
- `get_max_leverage()` returns `None` when the maximum is unknown. `None` means
  unknown, not zero — a caller guarding order entry must let it through, or it
  would block every pair on every venue that publishes no leverage brackets.
- `get_all_futures_pairs()` returns an empty list when a connector does not
  enumerate pairs, which is not the same as the venue listing none.
- `get_funding_rates(symbol, start, end)` returns the funding rates the venue
  *settled* and published to everyone, oldest first, as `FundingRate` values
  (`mark_price` is `None` where the venue publishes none beside the rate).
  It is market data, not an account's ledger — `get_funding_fee_events()` is
  the ledger. Binance and Bybit implement it; elsewhere it raises
  `UnsupportedOperation`.
- Bybit UTA exposes margin mode as an account-wide setting. The shared
  `set_margin_mode(symbol, ...)` operation is deliberately unsupported there:
  making that call change unrelated positions would violate its symbol-scoped
  contract.

### Margin assurance before trading

The live runner calls `ensure_margin_mode(symbols, desired_mode)` once per
binding batch, before setting any symbol's leverage, recovery or the first
order. Shared-symbol leverage conflicts are rejected before this call. The
connector owns the scope: the default implementation applies the existing
symbol setter to each instrument, preserving Binance's behavior.

Bybit linear reads signed `GET /v5/account/info` once for a nonempty batch and
requires a known UTA status (`3`, `4`, `5`, `6`) and an exact mode match:
`cross` → `REGULAR_MARGIN`, `isolated` → `ISOLATED_MARGIN`. Portfolio margin
does not match either policy. Unknown/classic accounts, missing or unknown
fields, a mismatch and lookup failures stop the binding before leverage or
orders. Unrelated optional/deprecated response fields are ignored. Neither
the abandoned symbol endpoint nor an account-wide margin write is called.
Changing account mode remains a separate operator action.

Assurance is a fresh observation on every binding batch, including universe
reselection; it is not a permanent cache or a guarantee against another actor
changing the account later. Existing transport retries remain in effect.
Orders-disabled runs skip margin assurance and leverage writes.

Verified against the official [account info](https://bybit-exchange.github.io/docs/v5/account/account-info),
[account modes](https://bybit-exchange.github.io/docs/v5/acct-mode),
[margin mode values](https://bybit-exchange.github.io/docs/v5/account/set-margin-mode)
and [V5 changelog](https://bybit-exchange.github.io/docs/changelog/v5) on 2026-09-11.

## Streams

A stream manager keeps a websocket connected and re-subscribes to what you
asked for after any reconnect:

```python
from ohlryn.live import BinanceStreamManager, BybitStreamManager, StreamType

stream = BinanceStreamManager(stream_type=StreamType.FUTURES)
await stream.start()
stream.add_stream_data_handler("btcusdt@markPrice@1s", on_mark_price)
await stream.subscribe("btcusdt@markPrice@1s")

bybit_stream = BybitStreamManager(stream_type=StreamType.FUTURES)
await bybit_stream.start()
await bybit_stream.subscribe("tickers.BTCUSDT")
```

What you subscribed to outlives the connection. Binance closes any single
connection after 24 hours, so a reconnect is normal operation rather than an
incident, and the manager replays your subscriptions onto the new socket.

Market streams carry a receive timeout because they push continuously — silence
means the venue stopped delivering, and only a timeout tells that apart from a
healthy socket. A private stream has none: an idle account is legitimately
quiet, and a timeout there would reconnect a connection that is working.

Bybit private sockets authenticate with an `auth` operation after every
connection, including reconnects. Its streams use a JSON `ping` operation
every twenty seconds. Linear ticker messages are a snapshot followed by
partial deltas, so the manager merges deltas into the last snapshot and emits
nothing if no complete snapshot is available yet.

Private order pushes can contain more than one order. Call
`parse_order_streams()` and consume every item in the returned list; a message
that is not an order push returns an empty list.

**Which stream needs credentials.** A market stream (`StreamType.FUTURES`:
Binance `markPrice`, Bybit `tickers`) is public and needs none. A private
stream is the account's: Binance opens it with a listen key that an API key
requests, and Bybit authenticates the socket, so both managers refuse
`StreamType.PRIVATE` without credentials.

**What a binding's manager has to be.** A venue hands its streams to a run as
a `MarketStreamBinding` or `OrderStreamBinding`. Their `manager` is typed by
what the run calls on it — `MarketStreamManager` and `OrderStreamManager`,
both protocols — so every `BaseStreamManager` is one, and so is anything else
with those members, such as a wrapper over another venue's stream. A run also
reads `get_subscription_status()`, `connected` and `connection_epoch` where a
manager has them; without the last two it cannot tell a live order stream
from a quiet one, and keeps polling as if there were no stream.

The Bybit V5 behavior above was checked against the official
[API documentation](https://bybit-exchange.github.io/docs/v5/guide),
[websocket contract](https://bybit-exchange.github.io/docs/v5/ws/connect), and
[changelog](https://bybit-exchange.github.io/docs/changelog/v5) on 2026-08-21.
Transport tests use deterministic response fixtures; they do not contact an
account or place orders.

## What a stream is for, and what a poll is for

A venue tells a run about its account twice: it pushes what changed, and it
answers what is. Those are different questions, and confusing them is how a
trading loop ends up waiting on a rate limit.

| Role | Means | Why |
|---|---|---|
| **Detection** — what changed | the stream | it arrives when there is something to say, and it arrives at once |
| **Audit** — did anything get missed | a poll, rarely | a stream cannot prove it delivered everything |
| **Action** — submit, amend, cancel | REST, then | that is a request, not an observation |

A poll used for detection is a poll that has to be frequent, and a frequent
poll is one that competes with order submission for the same budget.

### What is already derived from pushes

A position is not fetched. `ORDER_TRADE_UPDATE` (Binance) and `order` (Bybit)
carry fills, `LivePositionLedger.apply_fill` accumulates them, and
`expectation()` reports the position they imply — *the account position implied
by every strategy's durable ledger*.

Both venues publish account-wide rather than per-key, so a manual or external
order's fill **arrives** on the same socket. It is not accumulated: a fill that
names no strategy cannot be attributed to one, and `LivePositionLedger` states
that the external residual `Q_exchange - ΣQ_strategy - Q_manual` is advisory evidence
which is never adopted. So what a push updates is the ledger of orders this run
asked for; what an external order moved is visible as that residual, and only
from a poll.

Prices are the same shape: `MarkPriceCache` holds what the mark price stream
pushed and `IExchange.with_prices` reads it before reaching for
`/fapi/v1/ticker/price`. A cached price older than `PRICE_STALE_AFTER` is not
a cheap price but a wrong one, so the read falls through rather than using it.

A balance is pushed too — Binance in `a.B` of the same event, Bybit in its own
`wallet` topic, both with the account totals a monitor wants. A run that
consumes them has no reason to sample `/fapi/v2/balance` on a timer; what is
left for the poll is the audit below, on the audit's interval.

### What only a poll can tell you

- **Completeness after a gap.** Neither venue publishes a sequence a consumer
  can use to prove nothing was dropped between reconnects.
- **Changes with no order behind them.** Funding settlement, auto-deleveraging,
  liquidation, wallet transfers. A fill-derived ledger will keep believing in a
  position the venue already took away.
- **Drift on an instrument that never changes.** A push corrects the symbol it
  is about; one that has been quiet for a day is corrected by nothing.

That is the whole list, and it is what sets a sane audit interval: an interval
is long enough when the operator can tolerate learning about the items above
that late. `runtime.account_audit_interval_seconds` states it, and defaults to
a minute — the window a venue counts request weight in, so one audit per window
is the most a run can make without its own audits competing for the same
budget. One item on that list does not wait for the interval: a reconnected
order stream is audited at once, because the gap the dropped socket left is
precisely the fills nobody pushed.

The other way round, an audit the interval alone made due waits while a
strategy's entry lead window is open: it would otherwise run before the early
decision, which has seconds to reach the venue. The last audit succeeded, so its
reading stands, and the audit runs a moment after that candle's close.
The routine poll of a resting order the venue has already acknowledged waits the
same way. Nothing else waits — a failed or refused audit, a replaced socket, a
requested book read, an unhealthy stream, an order still owed its confirmation —
and a window straight after one that held does not hold.

### The venues do not push the same way

Verified against [Binance USDⓈ-M user data
streams](https://developers.binance.com/docs/derivatives/usds-margined-futures/user-data-streams/Event-Balance-and-Position-Update),
[Bybit position](https://bybit-exchange.github.io/docs/v5/websocket/private/position)
and [Bybit wallet](https://bybit-exchange.github.io/docs/v5/websocket/private/wallet),
and against live accounts on 2026-09-17.

| | Binance `ACCOUNT_UPDATE` | Bybit `position` / `wallet` |
|---|---|---|
| Fires when | balance or position actually changed | **every order create, amend or cancel**, changed or not |
| Carries | only the changed entries (`a.P`, `a.B`) | the instrument's current state, change or not |
| Balance | same event, `a.B` | a **separate** `wallet` topic |
| Reason | `a.m` (`ORDER`, `FUNDING_FEE`, …) | **none** — infer it |
| Per order round trip | 3 events | 6 events |

Two consequences for an adapter. Bybit needs de-duplication — a push is not
evidence that anything moved, and `seq` is what tells one apart from a repeat.
Binance needs its reason code read, because `a.m` is how one push is told from
another: `ORDER`, `FUNDING_FEE`, `DEPOSIT`, `WITHDRAW`, `WITHDRAW_REJECT`,
`ADJUSTMENT`, `INSURANCE_CLEAR`, `ADMIN_DEPOSIT`, `ADMIN_WITHDRAW`,
`MARGIN_TRANSFER`, `MARGIN_TYPE_CHANGE`, `ASSET_TRANSFER`,
`OPTIONS_PREMIUM_FEE`, `OPTIONS_SETTLE_PROFIT`, `AUTO_EXCHANGE`,
`COIN_SWAP_DEPOSIT`, `COIN_SWAP_WITHDRAW`. Funding moves a balance and no
position; a deposit moves a balance that no fill explains. Treating either as
an order would be wrong, and treating the balance as unexplained would be worse
— the run would have no account history at all between audits.

Money entering and leaving is therefore observable rather than inferred, which
matters for a return curve: an equity series that cannot tell a deposit from a
profit is not measuring a strategy.

There is already a place for that. `project_capital` measures return and
drawdown against a certified baseline and subtracts net cash flow from the
equity it compares — `flows` of `kind` `deposit` or `withdrawal`, each inside an
`observed_from`/`observed_to` window, and a point is only called complete when
those windows cover it. Today that record arrives as an operator-attested
document through `import_capital_evidence`. A stream that publishes `DEPOSIT`
and `WITHDRAW` with `bc` can supply the same flows, and the coverage window it
claims is simply the time the stream was connected — which is also why the
window exists rather than being assumed.

Both push authoritative numbers, not just the fact of a change: Binance sends
`pa`/`ep` for the position and `wb`/`cw`/`bc` for the balance, Bybit sends
`size`/`entryPrice` and a full account block. A consumer can therefore snap its
accumulated value to the venue's on every event it receives, which is drift
correction that no longer waits for the audit. Bybit additionally pushes
`liqPrice` and `adlRankIndicator`, so on that venue the risk of an
auto-deleverage is announced before it happens rather than discovered after.

### The budget is shared and the venue reports it

Binance answers every request with `X-MBX-USED-WEIGHT-1M`, and the number it
reports is **the whole IP's consumption**, not this process's. On a host
running several bots that is the only honest signal any one of them has.

Measured on a deployment host on 2026-09-17: the counter resets at each minute
boundary and climbs to about 1,600 of the 2,400 ceiling before it does. A run
that lives there is refused near the end of every minute, which is why refusals
look periodic even though the calls that draw them are not.

Candle reads are paced by that same number and by nothing else. A read goes out
at once unless the count reported for the current minute has reached 80% of the
IP's per-minute weight (`exchangeInfo.rateLimits`, 2,400 when this was written);
then it waits for the next minute boundary on the venue's clock. A count is
filed under the minute its request was sent in, so the busy end of one minute
never holds back the first read of the next — the read a candle-close decision
is waiting on. Orders and account reads are never held back by it, and the
venue's 429/418 refusal still stops every request until it expires.

Bybit's public candle endpoint answers with no usage header, so there is nothing
to pace its candle reads by beforehand, and they are not paced. Its refusal is
the signal: a `10006` on a candle read holds every candle read in the process —
not only the refused one — for that read's back-off (1s, doubling on a repeat),
so reads made side by side do not keep walking into the same refusal. Account
and order requests are not held by it.

A refusal answered by sleeping inside the queue turns venue congestion into
trading latency, so the audit's account reads are the ones that do not sleep.
`get_positions` and `get_open_orders` take `retry_rate_limit=False`, and the
connector raises `ExchangeRateLimited` rather than waiting and asking again.
Which of its own numbers means "too often" is the connector's to know: a run
that had to compare `-1003` against `10006` itself would be carrying a table it
has no way to keep current, and would count one venue's congestion as another's
silence.

The run's side of that bargain is to treat the refusal as being about the
minute rather than about the account. It skips the reading, leaves its
account-observation failure streak alone, and stands the reading down for a
minute — the window the venue counts in, so the next attempt is asked of a
fresh budget instead of the exhausted one.

An operator's command is carried out by the request that sends it, through
the run's queue: one that adds exposure is refused (`account_not_reconciled`)
while the run cannot add exposure -- the order stream down or unreconciled,
or on a venue without one the last audit failed -- while one that takes risk
off still goes out.
Binance and Bybit report a rate refusal, and every other refusal their error
pages name as a check on the request or the order, as
`DefinitiveOrderRejection`, so a refused order reads as refused rather than as
an ambiguous submission that may have landed. That includes the account
restrictions they name, and two codes their pages do not: Binance `-4411`
(the TradFi-Perps agreement is not signed) and Bybit `110126` (a required
agreement is not signed), both seen refusing an entry on 2026-10-13. A refused
entry is placed again while its candle is still the one being decided.

That excuse is spent after one window. A venue reports an hours-long IP ban
with the code it reports a busy minute with — Binance puts `banned until` in a
`-1003` — so a refusal that survives a whole window of the run not asking at
all is counted like any other failed observation, and a run without an order
stream reports itself as not having seen its account until it does. Otherwise a
banned run would stand down, report itself reconciled, and go on trading
against an account nothing had audited for as long as the ban lasted — and on
a default config, where the failure threshold is omitted, nothing else would
have stopped it. It keeps standing down rather than asking again: a banned
IP is not made less banned by being asked, and repetition is what extends the
ban.

### Adding a venue

Answer these before writing the adapter:

1. Which pushes carry fills, and do they include orders this key did not place?
2. Does a position push mean something changed, or only that something was
   asked?
3. Is there a reason code, and if not, what distinguishes funding from a fill?
4. What does the venue report about its own rate limit, and is it per key or
   per IP?
5. What does it publish before a forced reduction — a liquidation price, an ADL
   rank, nothing?

Questions 2 and 3 are where the two supported venues disagree most, so an
adapter that answers them explicitly is one whose behavior can be compared.

Question 4 is also the one the interface asks back. `get_positions`,
`get_open_orders` and `get_balance` accept a keyword-only `retry_rate_limit`,
and a run refuses to start against an adapter that does not take it. Under
`retry_rate_limit=False` the adapter must not sleep and must raise
`ExchangeRateLimited` — a plain `ExchangeAPIError` for a refusal that was about
request rate reads to the run as an account it cannot see, and after a couple
of them the run halts its own entries.

## What a KIS US stock account does and does not carry

`KisUsStockClient` reads a Korea Investment & Securities overseas account for
the three US markets — NASDAQ, NYSE and AMEX. It is a cash account, and it
declares what that means rather than absorbing it: `MAX_ACCOUNT_LEVERAGE` is
`1`, `MARGIN_SUPPORTED` and `SHORT_SELLING_SUPPORTED` are `False`, and Ohlryn
enforces all three — each where it can actually be enforced, which is not one
place. The leverage ceiling is refused at assembly, because a declared leverage
sizes every order and discovering it per candle would walk the whole run and
report a strategy that never traded. Margin binding is omitted: the runner
reads `MARGIN_SUPPORTED` and sets neither a margin mode nor leverage on the
venue, because that call does not exist on a venue with no margin; the connector
refuses the call if anything does make it. For the same reason assembly refuses a
bot document whose `account.margin.policy` is not `cash`: the console reads the
document's policy and notifications and the cost ledger read the venue's
declaration, so a disagreement would show one bot as two different accounts.

**Short selling is refused when an intent is actually a short**, in
`LiveExecutionCoordinator.submit`, and not at assembly: a strategy's `can_short`
defaults to true, so refusing on the declaration would reject every strategy
that never shorts. What makes an intent a short is that it *opens* exposure by
selling — the driver marks an entry `INCREASE` and an exit `DECREASE` — so
selling shares the account holds is unaffected, which is most of what a cash
account does.

### USD buying power and equity

`get_balance().free` uses `inquire-psamount`'s `ovrs_ord_psbl_amt`, the final
overseas orderable amount including reusable sale proceeds. Reading only
`ord_psbl_frcr_amt` loses those proceeds after a sale. Neither adding
`sll_ruse_psbl_amt` to it nor using the post-conversion
`echm_af_ord_psbl_amt` replaces the venue's final answer. A missing, invalid,
negative or non-finite final amount refuses the balance read; zero is valid.
Unused component fields may be absent.

`used` remains holdings at market value plus unfilled buy notional. Equity is
`free + used`, and wallet `total` subtracts unrealized PnL from that equity.
Sale proceeds are counted once, in `free`; a resting sell adds no cash reserve.
The reads remain separate observations, with the fee and timing limitations
described by the connector. These fields and real/demo transaction IDs were
checked against the [official KIS sample](https://github.com/koreainvestment/open-trading-api/tree/d8c7f7936793f85dc1e9c364ba5dc66832353f8c/examples_llm/overseas_stock/inquire_psamount)
on 2026-11-02.

### What a venue declares, and where each declaration is enforced

Nine declarations, and they are not all constraints. Four forbid something and
so produce a refusal; four say what the venue offers, which changes what this
framework does rather than turning anything away; one is what a connector needs
before it can be built at all. **The enforcement point differs on purpose** — a
ceiling that sizes every order cannot wait until the first order, and a refusal
that depends on what an intent actually is cannot happen at assembly. What does not
differ is how a declaration is *read*: `VenueDeclarations.of(venue)` reads them
all, from wherever the connector declares them, and refuses a malformed one
rather than letting it become the permissive default.

| Declaration | Kind | Enforced at | Why there |
|---|---|---|---|
| `REQUIRED_CREDENTIALS` | requirement | composition | Answerable without a network, so a missing key is a refusal before the run, not at the first authenticated call |
| `INSTRUMENT_CATALOG_SUPPORTED` | facility | composition | A dynamic universe has no source on a venue that publishes no catalog |
| `MAX_ACCOUNT_LEVERAGE` | constraint | assembly | The ceiling sizes every order; discovering it at entry means the whole run was sized against the wrong number |
| `MARGIN_SUPPORTED` | constraint | before the runner binds margin | A one-time account binding. `False` means the call does not exist here, not that it may be skipped |
| `SHORT_SELLING_SUPPORTED` | constraint | order submission | `can_short` defaults true on a strategy, so refusing on the declaration would reject every strategy that never shorts |
| `CLIENT_ORDER_ID_SUPPORTED` | facility | order submission and cancellation | Both, or the coordinator can open a position it cannot close |
| `CONDITIONAL_ORDERS_SUPPORTED` | facility | when a strategy's `venue` placement is resolved | A venue with no stop or target order type keeps the level local: the engine watches the price and closes at market, and a `venue` placement is honoured as `local` with the reason in the placement summary |
| `MARKET_ORDERS_SUPPORTED` | facility | composition | `False` runs only a portfolio strategy that declares its rebalance as limits (`execution = LimitLadder(...)`, [Portfolio rebalancing](portfolio-rebalance.md#order-execution)); one sent at market is refused at start. With `True` the strategy's declaration decides. The engine chooses that price; a connector never quietly turns one order type into another |
| `INSTRUMENT_ID_GRAMMAR` | constraint | run start, before the runtime directory is acquired | How a configured instrument id is spelled there: `BASE/QUOTE:QUOTE` for a linear perpetual by default, a ticker such as `AAPL` or `BRK/B` for KIS. An id in another venue's grammar is refused at start rather than met as an unknown symbol on the first order |

A connector declares these as `ClassVar`s, and an instance-level declaration is
honoured too — the reader does not care where they are, which is the point.

### Placing an order

Limit orders only. KIS publishes no market order for overseas stock, so
`create_order` refuses one by name rather than turning it into an aggressive
limit at a price nobody chose. An order rests for the session: the order
`create_order` returns carries `time_in_force` `DAY`, because the venue cancels
what is unfilled at the close and reporting that as `GTC` would say "until
cancelled" about something that disappears at the bell. Orders read back from
the open-order and history reads still report `GTC`.
The connector declares `MARKET_ORDERS_SUPPORTED = False` and the engine is the
one that picks a price: a portfolio strategy here declares
`execution = LimitLadder(...)`, and its rebalance goes out as a limit priced a
step through the current price, and is quoted
again a step wider when its deadline passes unfilled, up to the last step; then
the target waits for the next session.

**There is no client order id.** The order body names the account, the venue,
the ticker, a quantity and a price, and nothing else comes back out. A
`client_order_id` is therefore refused rather than echoed: returned from the
call it would look like an identity, and no later read would ever carry it.
Recognise your own resting orders here by the venue's order id.

The live candle driver still runs against this venue: the order identity it
uses is the coordinator's local id, never a venue-stored one.

The connector declares this: `CLIENT_ORDER_ID_SUPPORTED` is `False`, and it
says what the venue *stores* rather than what can drive it.
`LiveExecutionCoordinator` drives this venue. The id it keys its own book by is
local — chosen before the venue is called, and what its checkpoints, locks and
lookups all use — so the declaration only stops that id from being *sent*, and
`_find_order` falls back to the venue's own id for an update that carries no
label.

**What a venue like this costs is real: it removes a backstop.** A venue that
stores the caller's id rejects a second order carrying one it has already seen.

Ohlryn's own defences cover most of the same ground. A runtime directory is held
by one process at a time, a restart restores the order book from its checkpoint
so re-submitting the same intent is refused in-process, and an allocation run
will not plan at all while the account shows a resting order.

What the exchange covered and these did not was **two independently configured
processes on one account** — two live documents with their own runtime
directories, or an allocation submission running beside a live driver. Each held
a different lock and neither could see the other.

That is now closed on this machine. A venue that can name its account is locked
by the account rather than by any directory a document names, at
`~/.ohlryn/accounts/<fingerprint>/account.lock`, which a live run and an
allocation command both take. **Only a run that can place an order takes it** —
one with `runtime.orders` disabled cannot write, so locking it would refuse a
monitoring run or a read-only smoke test beside a live driver and buy nothing. The path comes from the account alone on purpose:
a lock under a configured directory cannot stop two documents that disagree
about that directory, which is the accident it exists to prevent. A venue that
cannot name an account keeps exactly the protection it had.

A run refused by it exits 2 with `another Ohlryn process is already acting on
this account` — `AccountInUse` from `ohlryn.application.accounts` — the same
shape as the runtime-directory refusal; an allocation command raises
`AllocationRunInProgress` over the same file, because "an allocation run is
already going" is what an operator of *that* command needs to read. Set
`OHLRYN_ACCOUNT_LOCK_ROOT` to move the lock tree — machine state rather than
document configuration, because a path a document could name is a path two
documents could disagree about, which is the accident the lock exists for.

**Two hosts are still two processes.** `flock` is a kernel lock on one machine.
An account reached from two machines needs a lock those machines share, and this
is not one. A submission interrupted mid-flight also remains something an
operator resolves against the account.

The rest is narrower. A submission whose acknowledgement never arrived has no
venue id either, so after a restart it cannot be attributed to this run; the
coordinator raises a recovery for it rather than letting it vanish, whether or
not an `AmbiguousOrderSubmission` was raised. And a fill observed before its
acknowledgement lives only in the unmatched-update buffer, which expires — on a
venue that carries the id, that update would have matched by label instead.

**A write is never retried on the network.** A read that times out can be asked
again for nothing; an order that times out may already be resting, and asking
again places a second one. The two outcomes are reported apart, because the
runtime does different things with them:

| What happened | Reported as | What follows |
| --- | --- | --- |
| KIS answered with a refusal | `DefinitiveOrderRejection` | the order is marked rejected; nothing was placed |
| KIS did not answer | `AmbiguousOrderSubmission` | recovery is opened; the order may be resting |
| KIS accepted but named no order id | `AmbiguousOrderSubmission` | same — the venue's id is the only handle it gives out |
| the connector refused before sending — not a limit order, no whole shares | `UnsupportedOperation` | the order is marked rejected; nothing was sent |

A refusal KIS *answered* is definitive because the venue spells one in the body
of an HTTP 200: a body at all means it read the request and declined it.

**A refused cancel is not a refused order.** Measured on a live account on
2026-09-17: cancelling immediately after an acknowledgement is refused with
`APBK0047`, *거래소 미접수* — KIS accepted the order but the US exchange had not,
and until it does the order can be neither amended nor cancelled. A second
attempt seconds later succeeded. So a cancellation's failure is raised as the
venue error it is rather than translated into a submission outcome.

Nothing retries it for you. `LiveExecutionEngine` re-requests a cancel for an
order left in `CANCEL_PENDING`, but not one whose intent `rests` — it skips
those deliberately, so that a long-lived resting order is not expired on a
deadline measured in seconds. A caller that must see a cancel through watches
for `KisAPIError.code == "APBK0047"` and asks again.

Cancelling states the order's own remaining quantity, read back from the book
rather than assumed. A cancel that names some other number cancels that many
shares and leaves the rest resting — silently, because the venue accepts it.
There is no bulk cancel, so `cancel_all_open_orders` issues one call per resting
order. It attempts all of them rather than stopping at the first failure — a
flatten that stops halfway leaves orders resting with no record of which ones —
and it returns only when every one went, naming the survivors in one refusal
otherwise. That is the contract the other connectors publish: it returned, so
the book is empty.

### Candle history is a rolling window, and the minute one is short

Measured against a live account on 2026-09-17, for AAPL:

| Timeframe | Reaches back | Asked for more |
| --- | --- | --- |
| `5m` and every other minute timeframe | **about 34 days** | `KisHistoryUnavailable`, naming the earliest candle the venue would serve, or that it served none |
| `1d` | at least five years (1,249 bars over 1,818 days) | served |

The minute limit is the venue's, not a page size: asking three weeks back
returns 2,688 bars, and five, seven and ten weeks back all refuse with the
*same* boundary. A separately measured figure of about five weeks on
2026-03-06 agrees, so this is stable rather than incidental.

Asked for a window by `since`, `fetch_ohlcv` refuses rather than returning the
shorter frame the venue was willing to give; asked by `limit` alone it returns
at most what the venue retains. A silently short warmup is an indicator computed over a window
nobody asked for, and it raises nothing on its own — which is the failure worth
one exception. Nothing is quantised or padded to hide the boundary.

Daily bars are split- and dividend-adjusted as of today by default (`MODP=1`);
`fetch_ohlcv(..., adjusted=False)` asks for the prices that traded (`MODP=0`).
A live series seeded from a stock store asks for the traded bars, because the
run adjusts the whole series by the store's own factors and a bar KIS had
already adjusted would be adjusted twice. Minute bars are always as traded.

Two consequences for a strategy:

- **A daily strategy needs nothing else.** The window is not a constraint at
  any warmup a live run would use.
- **A minute strategy has to fit its warmup inside those 34 days**, or take its
  warmup from somewhere else. Roughly 2,900 five-minute bars of regular hours,
  or 6,700 including extended hours. Ohlryn has no second source wired in for
  this today; `ohlryn.acquisition` owns stored history, and joining the two
  would have to prove the candles agree where the sources meet rather than
  assume it.

### Extended hours arrive whether or not they were asked for

KIS publishes minute candles from about 04:00 to 19:00 ET, so roughly half of a
session's bars sit outside regular hours. The connector reports what the venue
reports; selecting a session belongs to the trading calendar. Dropping them
here would make a live read disagree with the same instrument's stored history.

### The price frame is measured, not transcribed

A live `HDFSCNT0` frame carries **26 fields**, one more than the vendor's
published column list: the subscription key arrives first, and the documented
columns follow it. Every documented position is therefore off by one.

Reading the list literally puts the session low where the last price belongs —
a plausible number, close to the right one — and puts the subscription key
where the ticker belongs, which makes every price-cache lookup miss while the
socket stays open and says nothing. Both were found by comparing a real frame
against `LOW <= LAST <= HIGH` and `PBID < PASK`, not by reading either
document again.

### One account socket for prices and execution notices

The same KIS client shares one physical connection between its price and execution-notice feeds. Each feed becomes healthy only after its own subscriptions are acknowledged; notices also need their cipher key and IV. Refreshing the price universe or closing one feed leaves the other feed connected, and the last feed closes the socket. Restarting notices on a retained price socket creates a new feed epoch, so the runner reconciles the account before admitting exposure just as it does after a socket reconnect.

The [KIS service notice of 2026-04-20](https://apiportal.koreainvestment.com/community/10000000-0000-0011-0000-000000000001/post/d0d1a83f-6f8d-4437-9700-6d26702fd989) permits 41 registrations on one account connection. Execution notices use one HTS-ID subscription that may cover multiple linked accounts, leaving 40 slots for prices. The connector forwards a notice only when its full account identity (10 digits or 8-2 notation) matches the configured account exactly. An eight-digit account prefix, a missing or malformed identity, and another account are rejected; REST account reads remain the fallback. The live notice account format has not yet been verified. Exceeding the combined cap raises `KisSubscriptionLimitReached`. Without an HTS ID the client uses the price feed alone and learns fills through REST polling. HTS IDs, approval credentials, cipher keys/IVs and account payloads are kept out of stream logs.

## Related

- [Live execution lifecycle](live-execution.md) — canonical order identity,
  cumulative fills, cancellation, recovery, and query/command boundaries
- [Configuration and accounts](config-and-account.md) — where account and
  credential references are declared
- [Market data acquisition](market-data-acquisition.md) — historical candles,
  which are collected separately from live access
- [Cost kernel](cost-kernel.md) — the modeled costs a backtest applies, which
  observed costs are kept apart from

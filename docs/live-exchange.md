# Live exchange access

`ohlryn.live` reads and writes a real exchange account: balances, positions,
orders, fills, funding, and the websocket streams that report them as they
happen.

It is the only part of this package that authenticates and opens a socket, so
it is installed separately and it never resolves a credential itself.

!!! warning "A connector is not the lifecycle owner"

    Nothing here decides what to trade. A connector performs authenticated
    transport and parsing. The separate [live execution lifecycle](live-execution.md)
    owns canonical order state and recovery; strategy composition and scheduling
    remain a consumer's job.

## Installing

```
pip install 'ohlryn[live]'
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
profile, and never learns which account it is trading. A `LiveAccountProfile`
records the *names* of the environment variables a deployment uses, and
whatever resolves them passes the results in here.

`Secret` redacts its string and representation; only its explicit `reveal()`
method returns the raw value at a signing or authenticated transport boundary.
Connector classes declare the required keyword names through
`REQUIRED_CREDENTIALS`, so a resolver can validate configuration before any
network access without branching on the venue.

That split is what lets one connector serve more than one account, and it is
why a credential cannot leak into a run artifact: this package never holds the
mapping between an account and its secret.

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

`initialize()` loads the venue's instrument constraints and its order rate
limit. Do it once before trading: quantities and prices are quantized against
what it loads, and an order that is not quantized is rejected.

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
- Bybit UTA exposes margin mode as an account-wide setting. The shared
  `set_margin_mode(symbol, ...)` operation is deliberately unsupported there:
  making that call change unrelated positions would violate its symbol-scoped
  contract.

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

The Bybit V5 behavior above was checked against the official
[API documentation](https://bybit-exchange.github.io/docs/v5/guide),
[websocket contract](https://bybit-exchange.github.io/docs/v5/ws/connect), and
[changelog](https://bybit-exchange.github.io/docs/changelog/v5) on 2026-08-21.
Transport tests use deterministic response fixtures; they do not contact an
account or place orders.

## Related

- [Live execution lifecycle](live-execution.md) — canonical order identity,
  cumulative fills, cancellation, recovery, and query/command boundaries
- [Configuration and accounts](config-and-account.md) — where account and
  credential references are declared
- [Market data acquisition](market-data-acquisition.md) — historical candles,
  which are collected separately from live access
- [Cost kernel](cost-kernel.md) — the modeled costs a backtest applies, which
  observed costs are kept apart from

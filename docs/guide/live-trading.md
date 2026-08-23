# Trading live

Live trading is the one place in this framework where being wrong costs money,
so the whole shape of this chapter is: prove it without an account, then prove
it against an account without orders, and only then open orders deliberately.

The default is not a setting you remember to leave alone. A run that has not
been given all three of an order-enabling config, an order-enabling command,
and an accepted release lock holds a venue capability that **has no
order-writing method at all**. It cannot place an order by mistake, because
there is nothing to call.

## What Ohlryn owns, and what you bring

Ohlryn owns the process: it reads one config, binds an account profile's
environment references to secret values, loads your plugins, decides the order
gate, opens the venue, restores the last checkpoint, drives a tick, and unwinds
everything in reverse when it stops or is stopped.

You bring the decision. A live strategy is asked once per tick what it wants
done and answers with order commands. Where its opinion comes from — indicators
over candles, a model, a service — is its own business.

!!! note "This is not the backtest strategy contract"

    `IStrategy` is the vectorized backtest contract: it receives an
    instrument's whole executed timeline as a frame and answers with signal
    columns. Running it live means owning live candle assembly, indicator state
    and entry/exit resolution, which this release does not do. A backtested
    strategy is not automatically a live one; you write the live decision
    yourself, in terms of whatever produced the backtest signal.

## Install

Live connectors are the only part of this package that authenticate and open a
socket, so their transports are an optional extra. Follow
[Install and first run](installation.md) first, then add the extra:

```bash
uv sync --extra live
```

Without uv:

```bash
python -m pip install -e '.[live]'
```

## Run the offline example

The repository ships a live run that reaches no network at all. Its venue is a
plugin that lives in the same process, and its strategy places one order and
then recognises it. Nothing here can touch an exchange.

Its account profile names two environment variables, so export something for
them — the demo venue never signs anything with them:

```bash
export OHLRYN_DEMO_API_KEY=demo-key
export OHLRYN_DEMO_SECRET_KEY=demo-secret

ohlryn live doctor --config examples/live-walkthrough/config.jsonc
```

```
Ohlryn 0.0.1a0
config: examples/live-walkthrough/config.jsonc
account: demo-account  demo futures one-way
  credential api_key_env: $OHLRYN_DEMO_API_KEY resolved
  credential secret_key_env: $OHLRYN_DEMO_SECRET_KEY resolved
venue: demo_venue:make_connector -> demo
  no testnet requested: this run reaches the venue's own default endpoint
runtime: examples/live-walkthrough/runtime
  tick every 1s
  checkpoint portable file repository
  events portable JSONL event log
strategy 'demo' -> demo_strategy:DemoStrategy
  instruments BTC/USDT:USDT
release lock: none declared
orders: disabled
  closed because config states orders.mode 'disabled'
  closed because the command was run without --enable-orders
  closed because no verified release lock was accepted
status: ok
```

`live doctor` assembles the whole run and stops. Every refusal a live process
would reach in its first second — an unread config field, a plugin that will
not import, a strategy that does not answer the calls the loop makes, an
environment variable the deployment forgot, a release lock from another engine
— is reachable here, without a socket and without a production window.

Then run it. `--max-ticks` bounds the run so it stops on its own:

```bash
ohlryn live run --config examples/live-walkthrough/config.jsonc --max-ticks 2
```

The report is the same, and the last line says what the ticks did:

```
stopped after 2 ticks: 0 submitted, 0 cancelled, 2 suppressed, 0 refused
```

Two orders were wanted and neither was sent. What each would have been is on
the diagnostic stream, so a shadow run is readable by redirecting it:

```
orders are disabled: not sending primary BUY BTC/USDT:USDT 0.01 @ market (client id demo:BTC_USDT_USDT:1)
```

## What a live config states

```jsonc
{
  "schema_version": 1,
  "workspace": "workspace",
  "runtime": {
    "directory": "runtime",
    "tick_interval_seconds": 5
  },
  "account": {"profile": "account.jsonc"},
  "strategies": [
    {
      "strategy_id": "momentum-btc",
      "strategy": {
        "loader": "my_strategies.momentum:MomentumLive",
        "params": {"lookback": 20}
      },
      "instrument_ids": ["BTC/USDT:USDT"]
    }
  ],
  "orders": {"mode": "disabled"}
}
```

| Field | What it states |
|---|---|
| `workspace` | Directory put on the import path while plugins resolve, so a run keeps its code beside its config |
| `runtime.directory` | Where the checkpoint, the event log and the process lock live |
| `runtime.tick_interval_seconds` | How often every strategy is asked. Defaults to 5 |
| `account.profile` | A `LiveAccountProfile` document, by path |
| `connector` | Only when the account's exchange is not one Ohlryn ships. `binance` and `bybit` need no line |
| `venue.testnet` | Ask the connector for its rehearsal endpoint. A connector that cannot be asked for one refuses rather than quietly using the live one |
| `strategies[]` | One live decision maker each: a stable id, a plugin reference, its parameters, its instruments |
| `orders.mode` | `disabled` (the default) or `enabled`. `enabled` requires `orders.release_lock` |
| `plugins.repository` | Your own `ExecutionRepository`, instead of the portable file one |
| `plugins.event_sink` | Your own `EventSink`, instead of the portable JSONL log |

Every path resolves against the config file, so the same config is the same run
wherever it is checked out. A field this runtime does not read is refused rather
than ignored.

## The account profile and its credentials

An account profile names the **environment variables** its credentials live in.
No key, secret, passphrase or `.env` content is ever a field of it, of a run
artifact, or of a release lock.

```jsonc
{
  "schema_version": 1,
  "account_id": "redacted_1f8eecd84180eb13",
  "exchange": "binance",
  "market": "futures",
  "position_mode": "one-way",
  "credentials": {
    "api_key_env": "redacted_1f8eecd84180eb13_API_KEY",
    "secret_key_env": "redacted_1f8eecd84180eb13_SECRET_KEY"
  }
}
```

The command that starts the process is the only thing that reads those
variables; `ohlryn.live` itself never does, which is what lets one connector
serve more than one deployment. A resolved value goes to the connector
constructor and nowhere else: it has no printable form, so it cannot appear in
a report, a refusal, a checkpoint or an event. `live doctor` prints the
variable **names** and says they resolved.

An unset or empty variable is refused by name before anything opens:

```
  refused: these environment variables are unset or empty: redacted_1f8eecd84180eb13_API_KEY
status: error
```

## Writing a live strategy

A live strategy needs a `strategy_id`, and three methods. It is constructed with
keyword arguments taken from its config entry.

```python
from ohlryn.application.live import LiveContext, SubmitOrder
from ohlryn.live import OrderIntent, OrderSide
from ohlryn.models.trade import OrderType


class MomentumLive:
    def __init__(self, *, strategy_id, params, instrument_ids):
        self.strategy_id = strategy_id
        self.instrument_ids = tuple(instrument_ids)
        self.stake = float(params["stake"])

    async def start(self, context: LiveContext) -> None:
        """Open whatever the run needs. Raising here refuses the whole run."""

    async def on_tick(self, context: LiveContext):
        symbol = self.instrument_ids[0]
        client_order_id = f"{self.strategy_id}:{symbol}:{context.now:%Y%m%d%H}"
        if context.order_book.get(client_order_id) is not None:
            return ()
        price = await context.market.get_current_price(symbol)
        if not self.wants_to_buy(price):
            return ()
        return (
            SubmitOrder(
                OrderIntent(
                    client_order_id=client_order_id,
                    symbol=symbol,
                    side=OrderSide.BUY,
                    order_type=OrderType.LIMIT,
                    amount=self.stake / price,
                    price=price,
                    strategy_id=self.strategy_id,
                )
            )
        )

    async def stop(self) -> None:
        """Called on every shutdown path, including one where `start` refused."""
```

Three things about that shape are the contract rather than style:

**The client order id is yours, and it must be reproducible.** The coordinator
registers it durably *before* the connector is called, so an id a restarted
process can compute again is what stops a retry from becoming a second
position. Deriving it from something stable — the strategy, the instrument, the
bar it belongs to — is the whole technique.

**`context.market` is read-only, always.** Even on a run authorized to trade,
the venue a strategy holds cannot write. Order identity and the cumulative fill
watermark belong to the coordinator, and a strategy that wrote directly would
be keeping a second, unreconciled book.

**A tick that raises loses that tick and nothing else.** One strategy's bad
afternoon does not stop another's orders from being managed. Refusing in
`start` is the way to say a run must not begin at all.

Ask for a cancellation with `CancelOrder(client_order_id)`. On a read-only run
both commands are reported and dropped, which is what makes such a run a
readable dry run rather than a silent one.

The venue seam is the same idea: `connector` names a callable that receives the
account profile's resolved credentials as keywords and returns anything
implementing `IExchange`. `plugins.repository` and `plugins.event_sink` receive
`runtime_directory` and return an `ExecutionRepository` and an `EventSink`. See
the [live exchange contract](../live-exchange.md) and the
[live execution lifecycle](../live-execution.md) for what those must promise.

## State, shutdown and restart

`runtime.directory` holds up to three things:

| File | What it is | When it appears |
|---|---|---|
| `live.lock` | Exclusive ownership. A second process on the same directory is refused, because two coordinators would each believe they own the order book | Every run |
| `checkpoint.json` | One aggregate, replaced atomically on every change. After any crash it holds the previous state or the new one, never half of either | Once there is order state to save |
| `events.jsonl` | One line per delivered execution event | Once an order produces one |

A default read-only run has no order state, so it leaves the lock and nothing
else. That is the run working, not a run that failed to write.

Delivery is **at-least-once** by design: an event stays in the checkpoint until
its sink call succeeds, so a crash between the two redelivers the same
`event_id` rather than losing it. Anything that must act once per event keys on
`event_id` rather than counting lines.

`SIGINT` and `SIGTERM` are a normal shutdown: the tick in progress finishes and
every resource is released in the reverse of the order it was acquired. The
same unwinding happens when startup itself fails halfway — a venue session that
was opened is closed, and the lock is released — so a refused start never
leaves the next run blocked.

On restart the process loads the checkpoint and reconciles it against what the
venue reports. **Absence from the venue's open-order list is not terminal
evidence**: a known order stays owned until an observation names a terminal
status, so a restart cannot quietly turn uncertainty into a cancellation.

## Opening orders

Three independent things must agree. Each is a different act, so no single
edit, flag or file opens the write path.

**1. The config states it, and names a release lock.**

```jsonc
{
  "orders": {
    "mode": "enabled",
    "release_lock": "release.lock"
  }
}
```

**2. The release lock is accepted.** A lock is a generated strict-JSON
projection from a verified run artifact. It is parsed strictly — duplicate keys
and non-finite numbers are refused before its shape is examined — held to the
published `release-lock.schema.json`, required to carry the `verified` verdict,
and required to name the engine that is about to run. It is **not** compared
with this run's account or strategies — no field in a lock names one — so
`live doctor` prints the lock's fingerprints for you to compare against the
release you meant to run.

!!! warning "Rehearse on a testnet where the venue has one"

    `venue.testnet` is how a run says it wants the rehearsal endpoint:

    ```jsonc
    {"venue": {"testnet": true}}
    ```

    Of the connectors this package ships, Binance USDⓈ-M publishes one and
    Bybit V5 does not, so a Bybit rehearsal needs a `connector` plugin of your
    own.

    `live doctor` states which of three things happened, on its own line:
    no testnet was asked for; one was asked for and the connector **confirms**
    it is on one; or one was asked for and the connector does not report which
    endpoint it uses. The third is not a rehearsal you may rely on — a
    connector that takes arbitrary keyword arguments can accept `testnet` and
    ignore it. A connector whose signature cannot take the argument at all, and
    one that takes it and then reports it is *not* on a testnet, are both
    refused outright.

**3. The command asks for it, this time.**

```bash
ohlryn live doctor --config live.jsonc --enable-orders
ohlryn live run --config live.jsonc --enable-orders
```

Run `live doctor --enable-orders` first. It performs the whole gate and reports
what it proved, without opening anything.

A config that allows orders, started without the flag, runs read-only and says
so — that is the intended everyday shape, and it is how you watch a real
account before trading it. The reverse is refused rather than downgraded: a
command that asks for orders against a config that forbids them is two
statements about the same run that disagree.

```
  closed because the command was run without --enable-orders
```

!!! danger "Beyond this point orders reach a real account"

    With all three gates passed, `ohlryn live run` places and cancels orders on
    the account the profile names. Before the first such run: check the
    account is the one you meant, check the instruments and sizes the config
    states, run `live doctor --enable-orders` and read every line of it, and
    start with a runtime directory that has no checkpoint from another
    strategy.

## When something is wrong

| What you see | What it means |
|---|---|
| `another process already owns this runtime directory` | A live process is already running on it, or one was killed in a way that kept the file open. Point the new run elsewhere with `--runtime-dir`, or stop the old one |
| `these environment variables are unset or empty` | The deployment did not export what the account profile names. The message names the variable, never its value |
| `does not answer the live strategy contract` | The plugin built something without `strategy_id`, `start`, `on_tick` and `stop` |
| `must be spelled 'module.path:attribute'` | A plugin reference is missing its attribute half |
| `was generated by Ohlryn <version>, but this process is Ohlryn <version>` | The release lock was verified against a different engine. Regenerate it, or run the engine it names |
| `--enable-orders was given but the config states orders.mode 'disabled'` | The command and the config disagree. Change one of them rather than running something neither states |
| `orders a read-only run cannot manage` | The checkpoint has live orders and this run cannot cancel them. Their timeouts are not driven until a run with orders enabled takes the directory over |
| `strategy <id> failed this tick` | Your strategy raised. The tick was lost, the run continued, and the traceback is on the diagnostic stream |
| `<command> was refused` | The coordinator or the venue rejected an order command — an expired key, an IP ban, too little margin, a duplicate id. The run continues and **exits non-zero**, because a run whose every command was refused otherwise looks exactly like a quiet one |
| `publishes no testnet endpoint to ask for` | `venue.testnet` was asked of a connector whose signature cannot take it. Bring a connector that has a rehearsal endpoint — dropping the line instead points the run at the live endpoint |
| `accepted venue.testnet and reports it is not on a testnet endpoint` | The connector took the argument and did not act on it. That is its defect to fix, not yours to work around |

Diagnostics go to stderr and results go to stdout, so a service can capture the
two separately.

## What this cannot tell you

Being honest about the edge of the evidence is part of the contract:

- **The release-lock check is not full projection preflight.** It reads the
  lock, holds it to the published shape, requires the `verified` verdict and
  requires the engine to match. It does **not** recompute the five component
  fingerprints from a verified run artifact and rebind them, and it does not
  read the originating build and verification receipts. `live doctor` prints
  both lists so you read what was proved rather than assume it.
- **No field in a lock names an account, a config or a strategy**, so gate 3
  cannot prove that *this* run is the verified one. It proves a verified
  release of this engine exists and was deliberately pointed at. Read it as
  two operator-authored declarations plus a well-formedness check.
- **A read-only run observes fills but drives nothing.** It applies what the
  venue reports about orders it recovered, so its checkpoint and event log
  stay honest — but no timeout expires and no cancellation is requested until
  a run with orders enabled takes the runtime directory over. That honesty
  costs one venue read per open order per tick, with no backoff, so a
  read-only run left over an order book on a short interval spends a real
  request budget. Lengthen `tick_interval_seconds` for a long watch.
- **A testnet that is asked for is not always a testnet that was given.** A
  connector that accepts arbitrary keyword arguments can swallow the request.
  `live doctor` distinguishes confirmed from unconfirmed; treat unconfirmed as
  unknown.
- **There is no circuit breaker.** Refusals are counted, logged and reflected
  in the exit status; how many are too many is your policy, and this package
  does not invent a threshold for it.
- **The offline example is a teaching fixture, not a paper venue.** It has no
  market, no latency and no rejections. A run against it is evidence about this
  package, never about a strategy.
- **Nothing here is tested against a real venue's authentication, rate limits,
  long websocket staleness, or a live fill-versus-cancel race.** Those are the
  failures a first real run finds.
- **A no-order run does not prove sizing.** It proves what would have been
  asked for, not that the venue would have accepted it.

Deployment targets, plans and rollback receipts are specified but not
executable, and this runner does not implement them.

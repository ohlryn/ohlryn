---
title: "Restart, recovery and logs"
section: "Live operations"
purpose: "Locate the trade ledger, recover a stopped bot and follow its logs and alerts."
---

# Restart, recovery and logs

## Stop and restart a bot

`runtime.directory` holds five public runtime artifacts:

<div class="field-list" markdown="1">

| File | What it is | When it appears |
|---|---|---|
| `live.lock` | Exclusive ownership. A second process on the same directory is refused, because two coordinators would each believe they own the order book | Every run |
| `safety.lock` | The process lock the safety latch is transitioned under. Zero bytes; the latch itself is a row in `trades.db` | Once the latch is first armed or halted |
| `checkpoint.json` | One aggregate, replaced atomically on every change. After any crash it holds the previous state or the new one, never half of either | Once there is order state or position-reconciliation evidence to save |
| `trades.db` | The run's trades, its capital series and certified baseline, the operator inbox, and whatever a strategy stored through its `Repository`. SQLite, written one row per change | Every run |
| `events.jsonl` | One line per delivered execution or reconciliation event | Once either produces one |
| `bot.log` | The run's own log, rotated at midnight and kept for 30 days. Every line is also written to stderr, and every credential this run was handed is removed from both | Every run |

</div>

A default read-only run has no order state, so it normally leaves the lock and
`trades.db`, but no checkpoint or event log. Missing order artifacts mean
“not recorded”, not an empty healthy order book.

Process lifecycle and the market view are **not** among these. They used to be
written as `observation.json` and `monitor.json`, so that a second process could
watch a runtime it did not own. Nothing does that any more — the observation API
is served from inside the run — and a reader at a distance had to pay for the
distance twice: once in the write, and again in refusing whatever it could not
prove the run had not changed underneath it.

The API is handed the run's own
state instead: the document the recorder holds, and the coordinator's own order
snapshots. Both are as fresh as the last task, and neither can be outrun, so an
answer of `runtime-updating` no longer exists. What has to survive the process
— the account baseline a return is measured from — is in `trades.db`.

Each trade also records the account it was entered against: the account's
realized capital before any strategy weight (`entry_account_capital`, the
wallet balance), the unrealized profit then open across the account, and the
strategy's `capital_weight`. The console computes a trade's risk from them when
asked — what the initial stop would cost as a fraction of that realized
capital (`risk_pct`), or of the equity (`risk_pct_equity`) — rather than storing
a ratio.

A backtest records the same three on its trades. The unrealized figure
comes from the account reading the run already makes, so it can be up to one
reading old. `trades.db` gains columns the schema adds when a run opens it, so
an older ledger needs no separate migration.

Delivery is **at-least-once** by design: an event stays in the checkpoint until
its sink call succeeds, so a crash between the two redelivers the same
`event_id` rather than losing it. Anything that must act once per event keys on
`event_id` rather than counting lines.

`SIGINT` and `SIGTERM` are a normal shutdown: the task in progress finishes and
every resource is released in the reverse of the order it was acquired — and
each step that talks to a network is given a bounded time to finish. What is
released last is the store and then the directory lock, and those are the two
that must not be skipped: a store left open holds a worker thread that keeps
the process alive, and a lock left held refuses the next run.

A venue session
that hangs rather than fails would otherwise take both of them with it. The
same unwinding happens when startup itself fails halfway — a venue session that
was opened is closed, and the lock is released — so a refused start never
leaves the next run blocked.

On restart the process loads the checkpoint and reconciles it against what the
venue reports. **Absence from the venue's open-order list is not terminal
evidence**: a known order stays owned until an observation names a terminal
status, so a restart cannot quietly turn uncertainty into a cancellation.

## Run multiple bots

A deployment manifest names the strategy documents for each bot, its
environment file, monitor port, and explicit placement. It is TOML; the
old JSONC `config`/`live` manifest is not accepted.

```bash
ohlryn live run    --deploy deploy.toml --bot paper
ohlryn live doctor --deploy deploy.toml --bot paper
```

```toml
repository = "."

[monitor]
host = "0.0.0.0"
allow_origin = "http://127.0.0.1:5173"

[servers.server1]
host = "ops@10.0.1.20"
root = "/var/lib/ohlryn"

[bots.bot_a]
server = "server1"
strategies = ["configs/strategy-a.json", "configs/strategy-b.json"]
environment_file = "env/bot-a.env"
monitor_port = 8014

[bots.paper]
server = "local"
strategies = ["configs/strategy-a.json"]
environment_file = "env/paper.env"
monitor_port = 8114
notifications = "none"
```

Strategy paths resolve against `repository`; environment paths resolve
against the manifest. The environment file declares the exchange in
`EXCHANGE` (`binance` or `bybit`), which decides the credential variable names,
the venue, and the data the candidate is verified on.

A local bot must say `server = "local"`, while a
remote bot names a declared server. Monitor host and allowed browser origins are
shared. Each bot supplies its port, and Basic authentication always reads
`WEB_USERNAME` and `WEB_PASSWORD` from its environment file.

During assembly, Ohlryn combines every listed strategy document into one
generated bot document under `OHLRYN_ROOT`. Shared account and risk settings
must match. The bot's leverage comes from its strategies; a strategy document
may set `account.margin.max_leverage` as an account-wide ceiling, and the
deploy adds none of its own. Each source document keeps its own `cost_model`, which is copied to
its strategies and used for their fills.

**`live doctor --deploy` answers the question no single bot can be asked.** It
checks the assembled input and rejects enabled bots that collide on a server
port or use the same exchange API key. The key is hashed for comparison and is
never printed.

## Deploy a bot

`ohlryn build-candidate` seals a verified candidate. `deploy plan` reads its
rollout steps without writing. `deploy apply --candidate DIGEST` rechecks the
target state, shows the comparison and asks for confirmation in a terminal.
Noninteractive use requires `--yes`.

```bash
ohlryn build-candidate --deploy deploy.toml --bot bot_a
ohlryn deploy plan --deploy deploy.toml --bot bot_a --candidate <digest>
ohlryn deploy apply --deploy deploy.toml --bot bot_a --candidate <digest> --yes
```

Candidate building assembles the bot, snapshots its source, builds the exact
Ohlryn Git commit supplying the installed CLI, and runs a verification
backtest. Strategy code remains owned by the strategy project, not Ohlryn; the
candidate contains only its immutable deployment snapshot. Candidate selection
is not a manifest field; `--candidate <digest>` selects a previously built one.

The remote order is **ship, check, then restart**:

1. ship and verify the immutable capsule and candidate;
2. materialize the release;
3. run `live doctor` while the old process still runs;
4. register and activate the candidate and install the systemd unit;
5. install and verify the needrestart exclusion;
6. restart and wait until the run prints that it finished starting (recovery
   passed, every strategy started) while the same unit process stays active.

A bot that already runs the same content is not restarted unless `--restart` is
given, and a stopped bot is not started unless `--start` is given
([Deploying](deploying.md)). Otherwise, applying the candidate that is already active skips steps 1 and 2, and step 4
confirms the candidate is still active instead of activating it: only the
environment files and unit are reinstalled before the restart, and the
registry is left unchanged.

`ohlryn deploy status --bot bot_a` checks a deployed bot at any later time without
changing it ([Deploying](deploying.md)).

A local bot is run with `ohlryn live run --deploy ...`; it is not a remote
deployment target. Moving an account away from another writer is still a
separate operational cutover.

## Read the runtime logs

`ohlryn live run` writes `bot.log` into `runtime.directory` and the same lines to
stderr. Both, deliberately: the file is what the operator screen's `/logs` reads
and what survives a restart, and stderr is what a service manager collects.
stdout is left for what a caller reads.

A value shorter than eight characters is left to the shape rules instead of
being matched: at that length a "credential" is indistinguishable from ordinary
text, and matching `s` would turn every line containing the letter into noise.
The run says which variables those are, once, at startup — a protection that
quietly is not there is worse than one that was never claimed.

**Credentials never reach either.** The values behind
`venue.credentials.*_env` and `runtime.notifier.token_env` are removed at format
time, so the same line is cleaned on its way to both destinations -- and so is a
traceback, whose text only exists once it has been formatted. Values that merely
*look* like secrets are removed too: an `Authorization` header, a field named
like a key, a URL with a password in it. A third-party library logging its own
request is not obliged to say which of its values are secret.

`--log-level` sets the level for one run; it defaults to `INFO`. It is a
diagnostic flag rather than a deployment setting.

The engine owns this rather than leaving it to whatever starts the process,
because the two facts the log needs are facts only the engine holds: which
directory outlives releases, and which values are this run's credentials. A bot
started without a host would otherwise keep no log and print its keys into the
journal.

## Telegram alerts

Install `ohlryn[live]` and select the built-in provider in the bot document. It
runs directly under `ohlryn live run`; no consumer adapter or event-sink plugin
is needed. Values below are environment variable **names**, never credentials:

```json
{
  "runtime": {
    "directory": "runtime",
    "notifier": {
      "type": "telegram",
      "token_env": "TELEGRAM_TOKEN",
      "chat_id_env": "TELEGRAM_CHAT_ID",
      "server_name_env": "SERVER_NAME"
    }
  }
}
```

This provider sends startup success/failure, ERROR logs, shutdown, accepted LIMIT
orders, first entry, additional/partial reduction fills, and final exit.
Cross-sectional rebalance results
are sent as one summary per target, with a follow-up once fees are confirmed.

Missing token/chat values keep logging-only behavior. Without
`runtime.notifier`, the default remains log-only; `runtime.plugins.notifier`
continues to accept a custom `module:factory`. Selecting both is an error.
`live doctor` names the provider without opening Telegram or reporting secrets.

The native runner attaches the provider after the durable trade projection and
fans out to the configured event sink (the default is `events.jsonl`). Custom
repository and event-sink plugins remain usable. An accepted LIMIT event whose
order has already retired produces one unavailable-details warning, so it cannot
block subsequent fill events. Terminal events do not manufacture fill alerts.

Delivery uses an in-memory FIFO with three HTTP attempts, a 10-second request
timeout and 1/2-second connection backoff. Telegram's `parameters.retry_after`
controls rate-limit retries (a proxy `Retry-After` header is also accepted).
Startup failure receives a 40-second drain; normal drain and final worker stop
have separate 10-second budgets.

ERROR forwarding stays attached through venue
and strategy teardown, then the provider closes its HTTP session and handler.
Failures before notifier creation (config parsing, composition or runtime lock
acquisition) are still reported through the command/log, not Telegram.

`telegram-receipts.sqlite3` deduplicates **local dispatch admission** by durable
event ID, including replay after a restart. It is not a remote-delivery receipt
or exactly-once guarantee: a crash after claiming an ID, exhausted retries, or a
drain timeout can lose an alert; an ambiguous HTTP retry can send a duplicate.
JSONL still records every attempted event delivery. The provider's tests use fake
HTTP; deployment and actual Telegram receipt are separate operator checks.

Transport reference: [Telegram sendMessage and formatting](https://core.telegram.org/bots/api#sendmessage)
and [ResponseParameters](https://core.telegram.org/bots/api#responseparameters),
checked 2026-09-13 against Bot API 10.3.

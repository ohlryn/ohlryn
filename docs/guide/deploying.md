# Deploying a bot

A deployment turns one or more backtested strategy documents into one bot. The
deployment manifest says only where that bot runs and which operator-owned
environment file it uses. Ohlryn assembles the bot document, builds the exact
engine revision pinned by the strategy project, verifies it with a backtest,
and then presents a deployment plan.

[Trading live](live-trading.md) explains the live process itself. This chapter
covers the standalone deployment boundary.

## Inputs

A project needs three kinds of input:

- strategy documents, which own trading behavior and each strategy's
  `cost_model`;
- one secret environment file per bot, which also declares the exchange; and
- one TOML deployment manifest for placement.

The project must pin Ohlryn to an exact Git commit in `uv.lock`. Candidate
building uses that revision, so verification and deployment cannot silently use
a different engine. Strategy code remains owned by the strategy project; it is
not added to the Ohlryn repository or package. A candidate carries only an
immutable deployment snapshot of that code.

A typical layout is:

```text
strategy-project/
  pyproject.toml
  uv.lock
  deploy.toml
  strategy_configs/
    strategy-a.json
    strategy-b.json
  workspace/
    strategies/
      strategy_a.py
      strategy_b.py
```

Tool-owned data does not belong in the project. By default local candidates,
generated bot documents, receipts, and shared market data live under
`~/.local/share/ohlryn`; set the absolute `OHLRYN_ROOT` to choose another root.
On a server the default is `/var/lib/ohlryn`. When the server root or its
`runtime`, `data` and `reference` directories are missing, deploy creates them
with sudo and leaves them owned by the ssh login account; directories that
already exist keep their ownership. A bot's runtime directory must belong to
that account and be writable by nobody else. Bots and the reference timer run
as the same account. There is no setting for a separate runtime account: it is
whatever `user@` in `host` or `User` in `~/.ssh/config` resolves to, and it
needs passwordless sudo.

## Strategy documents and the environment file

The entries in one bot's `strategies` array are resolved against `repository`
and assembled in order. Their settlement currency, `initial_cash`, margin
policy, mark policy, and liquidation policy must match. Duplicate strategy IDs
are rejected. `capital_weight` is preserved exactly; it is not renormalized.

Each source document's `cost_model` is copied to its strategies and used for
their own fills. Cost models therefore do not need to match. Parameter schedule
files are resolved and inlined into the generated bot document.

A bot's leverage comes from its strategies. A strategy document may also set
`account.margin.max_leverage` as an optional account-wide ceiling; like the
rest of the margin profile it must then match across the bot's documents, and
the deploy adds none of its own.

The environment file declares the exchange in `EXCHANGE` (`binance` or
`bybit`). It decides the fixed credential variable names, the venue the bot
trades on, and the data the assembled bot document reads, so candidate
verification and references run on the exchange the bot trades. A strategy
document's `data.exchange` applies only when that document is backtested on its
own, and bots on different exchanges can share one strategy document. A
missing, empty or unsupported `EXCHANGE` is refused; the refusal names only the
file and the variable, never a value from the file.

The environment file holds the exchange, its credential values, the monitor
login and, unless notifications are off, the Telegram settings:

| Variable | Required | Used for |
|---|---|---|
| `EXCHANGE` | always | `binance` or `bybit`: the venue, the credential names below, and the data the candidate is verified on |
| `BINANCE_API_KEY`, `BINANCE_SECRET_KEY` | when `EXCHANGE=binance` | exchange credentials |
| `BYBIT_API_KEY`, `BYBIT_SECRET_KEY` | when `EXCHANGE=bybit` | exchange credentials |
| `WEB_USERNAME`, `WEB_PASSWORD` | always | Basic login of the bot's monitor |
| `TELEGRAM_TOKEN`, `TELEGRAM_CHAT_ID` | unless `notifications = "none"` | where the bot sends its messages |
| `SERVER_NAME` | unless `notifications = "none"` | the label every Telegram message starts with |

A Binance bot's file looks like this:

```bash
EXCHANGE=binance
BINANCE_API_KEY=...
BINANCE_SECRET_KEY=...
WEB_USERNAME=operator
WEB_PASSWORD=...
TELEGRAM_TOKEN=...
TELEGRAM_CHAT_ID=...
SERVER_NAME=trading1
```

A Bybit bot writes `EXCHANGE=bybit` with `BYBIT_API_KEY` and
`BYBIT_SECRET_KEY` instead. Credentials of the exchange `EXCHANGE` does not
name, and any variable not in the table, are not read by the deploy; the whole
file is still installed on the server as the unit's environment, so keep it to
what the bot needs.

Use mode `0600`. Set `notifications = "none"` for a bot that should not require
the three Telegram variables. Ohlryn hashes the API key only to reject two
enabled bots that would own the same exchange account; it never prints or stores
the key.

## The TOML manifest

`server` is required. Use a declared server name for a remote bot or the
reserved value `"local"` for a process run on the current machine.

```toml
schema_version = 2
repository = "."

[monitor]
host = "0.0.0.0"
allow_origin = "http://127.0.0.1:5173,http://localhost:5173"

[servers.trading1]
host = "ops@10.0.1.20"
root = "/var/lib/ohlryn"
ohlryn = "/opt/ohlryn/bin/ohlryn"

[bots.bot_a]
server = "trading1"
strategies = ["strategy_configs/strategy-a.json", "strategy_configs/strategy-b.json"]
environment_file = ".secrets/bot-a.env"
monitor_port = 8014

[bots.paper]
server = "local"
strategies = ["strategy_configs/strategy-a.json"]
environment_file = ".secrets/paper.env"
monitor_port = 8114
notifications = "none"
```

All relative manifest paths use the manifest directory except strategy paths,
which use `repository`. `local` cannot also be declared under `[servers]`.
Runtime IDs and systemd unit names are derived from bot names (`bot_a` becomes
`bot-a` and `ohlryn-bot-a.service`). Monitor authentication always uses
`WEB_USERNAME` and `WEB_PASSWORD`; token authentication is not part of this
manifest.

The default manifest is `~/.config/ohlryn/deploy.toml`. Pass `--deploy`, or set
`OHLRYN_DEPLOY`, to use another file.

## Run a local bot

A local bot is assembled into a generated document under `OHLRYN_ROOT`; the
authored strategy documents are not modified.

```bash
ohlryn live doctor --deploy deploy.toml --bot paper
ohlryn live run --deploy deploy.toml --bot paper
```

`doctor` validates the assembled document and environment before opening the
live process. The order gate still requires a matching verified run.

## Build and deploy a candidate

Building is explicit and never activates anything:

```bash
ohlryn build-candidate --deploy deploy.toml --bot bot_a
```

Ohlryn assembles one bot document, snapshots the declared strategy source,
builds the project-pinned Ohlryn revision, runs a verification backtest, and
seals the result. Identical capsule content reuses the already verified
candidate.

`deploy` builds or reuses the candidate for current project state and prints a
comparison and plan. Without `--yes`, the server is unchanged:

```bash
ohlryn deploy --deploy deploy.toml --bot bot_a
ohlryn deploy --deploy deploy.toml --bot bot_a --yes
```

To deploy an already-built candidate instead, state its digest on the command
line. Candidate choice is deliberately not written into the manifest.

```bash
ohlryn deploy --deploy deploy.toml --bot bot_a --candidate <digest>
```

The remote flow ships and verifies immutable bytes, materializes the release,
runs `live doctor`, activates the candidate, installs one stable `.before` unit
backup, verifies the needrestart exclusion, and only then restarts the bot.
The bot document is sealed before its verification backtest exists, so it
cannot name a `verified_run` itself. Instead the deploy ships the one
`manifest.json` of the run the candidate sealed (never its datasets), checks
its digest, places it under `<OHLRYN_ROOT>/runtime/verified/<candidate-digest>/`,
and the unit names that directory through `OHLRYN_VERIFIED_RUN` as the verified
run of every strategy. A strategy that also names its own `verified_run` is
refused. No manifest ships with the release, so the unit states the monitor the
manifest declares (`monitor_port`, and `host`/`allow_origin` under `[monitor]`)
through `live run`'s `--serve-id`, `--serve-host`, `--serve-port` and
`--allow-origin`.
Receipts are written both to local `<OHLRYN_ROOT>/deploy-records` and to
`<OHLRYN_ROOT>/runtime/receipts/<receipt-id>.json` on the target. Registry
`prepare`, `activate`, `rollback`, and `retire` events are appended to per-bot
JSONL history. Read all remote events, or only one bot's, as timestamp-ordered
JSON Lines:

```bash
ohlryn deploy history --deploy deploy.toml
ohlryn deploy history --deploy deploy.toml --bot bot_a
```

## Roll back and prune

Rollback selects a retained remote candidate. It ships nothing and is also a
dry run until `--yes` is present:

```bash
ohlryn rollback --deploy deploy.toml --bot bot_a --to <digest-prefix>
ohlryn rollback --deploy deploy.toml --bot bot_a --to <digest-prefix> --yes
```

Candidate selection is an event in the deployment registry. A later default
deploy evaluates current project state again; it does not edit the manifest.

Raw verification artifacts can be pruned only when neither local deployment
references nor any reachable remote registry keeps the candidate active,
pending, or retained:

```bash
ohlryn prune-candidates --deploy deploy.toml
```

## Keep references fresh

A remote deploy installs a reference refresh next to the bot unit:
`ohlryn-reference-<runtime-id>.service` and a timer of the same name that runs
it every 15 minutes. The service runs the bot's own release,
`<release>/bin/ohlryn reference refresh --config <bot document> --bot <runtime-id>`,
so the reference is produced by the engine and strategy the bot runs. A
rollback points it at the rolled-back release. Local bots get no timer.

Every bot on a host takes the same lock, `<OHLRYN_ROOT>/runtime/reference.lock`,
through `flock -w 900`, so refreshes run one at a time. A refresh that waits
longer than that fails its run and the timer tries again later.

Results are written under `<OHLRYN_ROOT>/reference/<runtime-id>/`, which is where
the bot's monitor reads them. Market data goes to the shared
`<OHLRYN_ROOT>/data/` store. Each strategy's outcome, and a summary for the bot,
goes to the journal:

```bash
journalctl -u ohlryn-reference-<runtime-id>
systemctl list-timers 'ohlryn-reference-*'
```

A failed strategy makes the run exit 1 and the unit fail. Alerting is up to the
operator; one way is an `OnFailure=` drop-in that starts a unit running your
own alerting command.

To refresh once by hand, run the same command as the service user on the
host (`--root` overrides `OHLRYN_ROOT`).

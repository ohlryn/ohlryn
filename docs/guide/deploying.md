---
title: "Deploy a bot"
section: "Live operations"
purpose: "Review the target environment and the rollback procedure."
---

# Deploying a bot

A deployment combines backtested strategy documents into one bot. Its manifest selects the
target and operator-owned environment file. Ohlryn seals the installed engine and resolved
dependencies, verifies the candidate and shows a plan. Apply selects the candidate by
digest.

[Trading live](live-trading.md) explains the live process itself. This chapter
covers the standalone deployment boundary.

## Start from a new project

Install the CLI and run `ohlryn init` to create a demo with two strategies and their
documents, a local deployment manifest, synthetic candles and fixture-only credentials.
The initializer creates the first Git commit. Use Python 3.12 or 3.13, `uv`, Git and a configured
Git author.

```bash
uv tool install "ohlryn @ git+https://github.com/ohlryn/ohlryn.git"
export PROJECT="$(mktemp -d)/ohlryn-demo"
ohlryn init "$PROJECT"
cd "$PROJECT"
ohlryn backtest --config configs/crossover-spot.json --output runs --no-report
ohlryn backtest --config configs/crossover-oi.json --output runs --no-report
ohlryn build-candidate --deploy deploy.toml --bot demo
ohlryn deploy plan --deploy deploy.toml --bot demo
```

See [Project layout](project-layout.md) for `strategies/`, `configs/`, `data/` and `.ohlryn/`. `ohlryn.toml` sets defaults. A strategy document can override its source directory. After cloning or moving the project, update `[paths].root` to its new absolute path. `.gitignore` excludes credentials, new market data, candidate state, outputs and virtual environments. The committed synthetic data makes the demo reproducible. If the CLI is missing from `PATH`, run `uv tool update-shell`.

The candidate seals the CLI's Git revision, wheel and lock for `ohlryn[deploy]` (downloads, live connectors and operator server). If the project has a `uv.lock`, the candidate uses [its package versions](project-layout.md#package-versions-in-a-candidate). Without one, versions are chosen afresh and stage 1 says so. To fix them, run `uv lock` and commit `uv.lock`. Check the intended branch. An editable CLI uses its clean local commit without a remote URL. A wheel install needs `build-candidate --engine-source git+URL@FULL_40_CHARACTER_COMMIT`. Use `build-candidate --verbose` for installation logs.

As in `backtest` and `wfa`, `--engine` selects the verifier backend. With `--engine rust`, compile the provider beside the CLI using `ohlryn provider build` from the project. A `uv tool` install does not install it. Keep `pyproject.toml` and `crates/strategies/Cargo.toml` pinned to the CLI commit and rebuild when upgrading. `ohlryn doctor` detects mismatches. The verifier requires a commit-pinned provider. Deployment is the same for both backends.

Expect one trade from `crossover-spot.json`, two from `crossover-oi.json`, then a printed candidate
digest. `plan` reports a local execution target and unresolved remote rollout
steps. These commands do not start a live bot, contact an exchange, or deploy.

`build-candidate` **verifies and seals a candidate. Deployment is separate.**

| Stage | What to check |
| --- | --- |
| 1. Prepare capsule | Reuses the engine commit’s wheel in `engine-builds/`. Changed bytes and editable installs trigger a rebuild. |
| 2. Check local inputs | Checks existing files without downloading. |
| 3. Backtest locally | Reuses `verify-runtime/` when the engine and dependencies match. A project that [turns the backtest off](#seal-without-a-backtest) only assembles its strategies here. |
| 4. Prepare server data | Checks that the server holds the market data the candidate reads and adds only what is missing. Installs nothing, imports no strategy and changes no bot. |
| 5. Seal | Check elapsed time, candidate digest, dates, days, trades, return, CAGR and MDD. These are historical results. |

On failure, read the stage, cause and next action. The candidate stays unsealed. Test checkpoint resume separately in your strategy project with `ohlryn candidate-resume-check`.

The terminal retains stage times and reuse details. Redirected output also keeps limited progress messages. Use `--verbose` for full logs, versions, fingerprints and metrics. Independent refreshes can produce different local and remote fingerprints.

Numbers read the same way in `build-candidate` and `deploy` output: counts
with thousands separated (`7,944`), percentages to two decimals (`79.63%`),
digests to their first 12 characters unless `--verbose`, and times to the
minute in UTC (`2026-10-16 21:32 UTC`). A period return of 1,000% or more is
shown as the ending equity's multiple of the starting equity, since seven
digits of percentage are not read at a glance: `2,074,086.58%` reads
`20,742x`, and a note under the table says what `x` means.

Every build that began a stage leaves a record in the candidate store's
`build-records/<UTC time>-<bot>-<id>.json`: each stage's seconds and what it
reused, with the candidate digest, or for a failed build the stage, cause and
seconds it failed at. A record is never part of a candidate or capsule digest,
and one that cannot be written prints a note without changing the build's
result. To see where the latest build spent its time:

```bash
ls -t <candidate_root>/build-records | head -1
jq '.stages[] | {name, seconds, outcome}' <candidate_root>/build-records/<record>.json
```

To update the engine for future candidates, upgrade the installed CLI and
build a new candidate. An existing candidate keeps its sealed engine and
dependencies. Applying a candidate never rebuilds it.

The host checks execution compatibility separately from the recorded target
identity. A change in only `platform_release` or `platform_version` (kernel
observations) prints `WARNING kernel observations changed` with the old and
current values; launch, inspect and materialize can continue. Python version,
implementation, ABI, CPU, OS and platform-tag changes still fail.

Missing,
unknown or invalid target fields also fail. Capsule, dependency and receipt
digests retain their original target; these documents are never resealed for a
kernel update. Materialize/inspect verify payload, installed dependency, wheel and launcher
bytes. Starting a release checks only the bootstrap, the capsule identity and the
target; it does not read the installed files again. Releases built by earlier
versions keep their own launcher, which still compares every file on each start
and reports a difference without stopping.

This behavior belongs to the bootstrap shipped inside a capsule. Upgrading the
operator's CLI does not replace an older release's immutable bootstrap. A release
whose bootstrap still rejects kernel drift needs a newly built and explicitly
deployed candidate; do not edit its stored capsule, receipt or launcher.

Dependencies are compiled once, when their environment is installed, and releases run with `-B`, so starting a bot or a server command reads the compiled files and writes none. New capsules are marked `"bytecode": "compiled"`, and the marker is part of the environment's name: the first deploy of such a capsule installs a new environment, and later ones with the same dependencies reuse it. An uncompiled environment already on the server is never changed; unmarked capsules keep deploying and rolling back with it.

`local` means **where the process executes**, not paper trading or a testnet.
The assembled bot has orders enabled and a live endpoint by default; a bot
trades a paper account instead only when its environment file says
`ACCOUNT=paper` (see
[Strategy documents and the environment file](#strategy-documents-and-the-environment-file)).
Never use
`ohlryn live run --deploy ...` with fixture credentials.

For a real remote bot,
change the manifest to a reviewed `[servers.NAME]` and `server = "NAME"`, use
real reviewed data and credentials, build a candidate, inspect
`deploy plan --candidate DIGEST`, and explicitly run
`deploy apply --candidate DIGEST`. `apply`, `live run`, and `rollback --yes` can affect a running
bot; the fixture walkthrough stops before those commands.

## Inputs

A project needs three kinds of input:

- strategy documents, which own trading behavior and each strategy's
  `cost_model`;
- one secret environment file per bot, which also declares the exchange; and
- one TOML deployment manifest for placement.

The project does not need to pin Ohlryn. Candidate building records the exact
engine revision, wheel and resolved runtime dependencies inside the immutable
candidate. Strategy code remains owned by the strategy project; it is not
added to the Ohlryn repository or package. A candidate carries only a snapshot
of that code.

A typical layout is:

```text
strategy-project/
  ohlryn.toml
  deploy.toml
  configs/
    strategy-a.json
    strategy-b.json
  strategies/
    strategy_a.py
    strategy_b.py
  env/
    bot-a.env.example
    bot-a.env
  data/
  .ohlryn/
```

In an `ohlryn.toml` project, authored data defaults to `data/` and generated
state defaults to `.ohlryn/`. The data path may be changed in `ohlryn.toml`;
with `[paths].root`, data and backtest runs use `<root>/data` and `<root>/runs`,
while local bot state, candidates and receipts use `<root>/.ohlryn/`.
`OHLRYN_ROOT` overrides the project root locally.

Older projects keep the
machine-wide default under `~/.local/share/ohlryn`.
On a server the default is `/var/lib/ohlryn`. When the server root or its
`runtime`, `data` and `reference` directories are missing, deploy creates them
with sudo and leaves them owned by the ssh login account; directories that
already exist keep their ownership.

A bot's runtime directory must belong to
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

The environment file declares the exchange in `EXCHANGE` (`binance`, `bybit`
or `kis`). It decides the fixed credential variable names, the venue the bot
trades on, and the data the assembled bot document reads, so candidate
verification and references run on the exchange the bot trades. A US stock
broker publishes no history of its own to verify against: a `kis` bot reads the
`us` store, the same one its strategies were researched on.

A strategy
document's `data.exchange` applies only when that document is backtested on its
own, and bots on different exchanges can share one strategy document. A
missing, empty or unsupported `EXCHANGE` is refused; the refusal names only the
file and the variable, never a value from the file.

A strategy document's `data.start`, by contrast, is carried into the bot: it
is where the history that candidate verification downloads and walks begins,
and so where every reference refresh begins too.

Without it that history runs
from each instrument's listing, which for a one-minute strategy is millions of
candles walked again on every refresh. Every strategy document of one bot
states the same `data.start` or none. `data.end` is not carried, because a
deployed bot's reference has to keep reaching the candle that just closed.

`data.sources` is carried the same way, and every strategy document of one bot states the same
sources or none. They are what the bot's reference refresh downloads from the vendors, with the
keys in the environment file; without them the bot reads, and keeps, the unlabeled files.
`ohlryn live doctor` on the bot document names the sources, where each one's key is found, and
the newest ex-date of each declared dividend.

The environment file holds the exchange, its credential values, the monitor
login and, unless notifications are off, the Telegram settings:

| Variable | Required | Used for |
|---|---|---|
| `EXCHANGE` | always | `binance`, `bybit` or `kis`: the venue, the credential names below, and the data the candidate is verified on |
| `ACCOUNT` | optional | `paper` for a paper account the bot keeps itself; unset for the account the keys open |
| `BINANCE_API_KEY`, `BINANCE_SECRET_KEY` | when `EXCHANGE=binance`, unless `ACCOUNT=paper` | exchange credentials |
| `BYBIT_API_KEY`, `BYBIT_SECRET_KEY` | when `EXCHANGE=bybit`, unless `ACCOUNT=paper` | exchange credentials |
| `KIS_APP_KEY`, `KIS_APP_SECRET`, `KIS_ACCOUNT_NO` | when `EXCHANGE=kis`; with `ACCOUNT=paper` the app key and secret only | app key, app secret and account number (`12345678-01`). A paper bot reads quotes with the app's keys and names no account |
| `KIS_HTS_ID` | optional, `EXCHANGE=kis` | HTS ID for the execution-notice stream; without it fills are learned by polling |
| `EODHD_API_KEY`, `MASSIVE_API_KEY`, `FRED_API_KEY` | when the strategies' `data.sources`, `macro` or `signal_inputs` name that source | the data vendor's key, which the bot's reference refresh reads under this fixed name -- so a bot that names one has its reference unit load this file, whatever its exchange; a missing one is a deploy check finding |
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

A paper bot's file names a paper account instead of keys:

```bash
EXCHANGE=binance
ACCOUNT=paper
WEB_USERNAME=operator
WEB_PASSWORD=...
```

A Bybit bot writes `EXCHANGE=bybit` with `BYBIT_API_KEY` and
`BYBIT_SECRET_KEY` instead. Credentials of the exchange `EXCHANGE` does not
name, and any variable not in the table, are not read by the deploy; the whole
file is still installed on the server as the unit's environment, so keep it to
what the bot needs.

A KIS bot trades a cash US stock account:

```bash
EXCHANGE=kis
KIS_APP_KEY=...
KIS_APP_SECRET=...
KIS_ACCOUNT_NO=12345678-01
KIS_HTS_ID=...
WEB_USERNAME=operator
WEB_PASSWORD=...
TELEGRAM_TOKEN=...
TELEGRAM_CHAT_ID=...
SERVER_NAME=trading1
```

KIS bots record `venue.market: "stock"` and credential names, including `KIS_HTS_ID` only when set. They require `account.margin.policy: "cash"`. Verification backtests use leverage 1 and disallow shorts.

- [Paper trading](paper-trading.md) — For `ACCOUNT=paper` supply only `KIS_APP_KEY` and `KIS_APP_SECRET` to sign quotes. **Adding `KIS_ACCOUNT_NO` supplies everything needed for real orders.** The paper account follows venue hours.
- Use a separate app key per active bot. Each app has one request budget. Deployment checks catch shared keys and account numbers in paper configs.
- [Reference refresh](#keep-references-fresh) — The service uses the bot’s environment file and token at up to two requests per second.

Use mode `0600`. Set `notifications = "none"` for a bot that should not require
the three Telegram variables. Ohlryn hashes the API key (for `kis`, the
account number) only to reject two enabled bots that would own the same
exchange account; it never prints or stores the value.

With `ACCOUNT=paper` the assembled document keeps `runtime.orders: "enabled"`
and states `venue.paper` in place of credentials, so the bot decides on the
venue's real market and fills its orders in a paper account in its runtime
directory at the cash, commission and slippage its backtest assumed
([Paper trading](paper-trading.md)). It is held to the same
verified-run gate.

It needs only the keys reading its venue's market takes --
none on Binance and Bybit, the app's two on KIS -- and none of its keys claims
an account. `ACCOUNT` is `paper` or unset, and any other
value is refused rather than guessed. Give a paper bot a name of its own: a
runtime directory that holds an account's ledger refuses a paper run, and the
reverse.

## The TOML manifest

`server` is required. Use a declared server name for a remote bot or the
reserved value `"local"` for a process run on the current machine.

```toml
repository = "."

[monitor]
host = "0.0.0.0"
allow_origin = "http://127.0.0.1:5173,http://localhost:5173"

[servers.trading1]
host = "ops@10.0.1.20"
root = "/var/lib/ohlryn"
ohlryn = "/opt/ohlryn/bin/ohlryn"
keep_rollbacks = 3

[bots.bot_a]
server = "trading1"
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

All relative manifest paths use the manifest directory except strategy paths,
which use `repository`. `local` cannot also be declared under `[servers]`.
Runtime IDs and systemd unit names are derived from bot names (`bot_a` becomes
`bot-a` and `ohlryn-bot-a.service`). Monitor authentication always uses
`WEB_USERNAME` and `WEB_PASSWORD`; token authentication is not part of this
manifest.

Without `--deploy`, a command reads `OHLRYN_DEPLOY` if it is set; otherwise,
inside a project, the `deploy.toml` beside its `ohlryn.toml`; and elsewhere
`~/.config/ohlryn/deploy.toml`. In a project that has its own manifest while
`~/.config/ohlryn/deploy.toml` also exists, the command refuses until
`--deploy` or `OHLRYN_DEPLOY` names one.
If an older manifest still has `schema_version`, its value is ignored.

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

Ohlryn assembles one bot document and snapshots the declared strategy source
and installed CLI's exact engine wheel. **The full backtest runs locally**, never on the server,
inside a local capsule, on a snapshot of the local data root resolved from
`ohlryn.toml` (or `OHLRYN_ROOT` when set). Missing local candles or funding fail
the build; this step does not download or copy market data from the server.

A download on the server is stricter than the local check about *why* a series is
incomplete, with one exception. For a strategy that declares
`live.instrument_universe`, the fixed `instruments` are only a historical
snapshot: live trades what the exchange lists as trading.

An instrument such
a strategy alone requires is **excluded with a `WARNING excluded` line** instead
of failing the candidate when the source positively says nothing can fill it:
Binance answers its klines with `-1121 Invalid symbol` (a delisted contract),
or the venue's current listing no longer trades it, or the source was asked
for every missing span and answered nothing (a permanent hole at the exchange,
such as ICP's 2022-09 daily candles).

Any other incompleteness (a span never
requested, a failed request, data not yet downloaded) still fails, an instrument
any fixed strategy also uses is never excluded, and a universe strategy left
with no instrument fails. The candidate records excluded instruments as `excluded`.

The server acquires only the public candles and funding of a `binance` or
`bybit` candidate. What it does not -- a stock's bars, `data.sources` layers,
macro series, dividend ledgers, `signal_inputs` -- it reads from stores a keyed
refresh keeps, and before a bot first runs there it holds none, with no vendor
key to fetch them.

So each such input the server lacks is **sent** from the frozen local file the
local backtest read: shipped in one archive, its bytes checked against the local
digest, and placed only where nothing is yet. One the server already holds is
left as it is; from then on the bot's own reference refresh keeps it current
with the keys in its environment file.

A selector-only strategy states no list at all. The build resolves its members
once, from the local data root's candles and preserved classification
observations, and carries them in the capsule as
`candidate/universe-membership.json`. The server prepares exactly those
members, without the history they were resolved from, and treats every one as
a snapshot member above.

The local snapshot also freezes the classification
observations, so a new observation changes the local data fingerprint. A
server starting the bot validates the document without resolving any history,
and its reference refresh is run on that same membership, read from the
release beside the bot document (see [Reference artifacts](../reference-artifacts.md)).

Remote and local capsules must match on engine commit, wheel bytes, strategy source, bot document and dependency lock. Platform-specific dependencies and digests are recorded separately.

A build installs no runtime on the server. Stage 4 checks the candles and funding the candidate's settings read under `<OHLRYN_ROOT>/data`.

- **Window** — From the configured start (2017-01-01 by default, subject to listing dates) through the last candle the local backtest read, with no holes. A file that covers less counts as missing. The bot's reference refresh adds later candles.
- **Nothing missing** — The stage ends without downloading or sending anything. When the server holds every candle the local backtest read but fewer candles than the strategy's `required_history_bars`, the bot's first decision could be short of history, so the server downloads once to see whether the exchange has earlier candles. If it has none, that is recorded in `.origin-answer.json` beside the candle file and later builds do not download again. If that download fails, nothing is recorded and the next build tries again.
- **Something missing** — A release already deployed on the server downloads the missing Binance and Bybit candles and funding.
- **The first candle, when the listing falls inside it** — The server's download starts with the first candle that opens after the listing, so it cannot fill this one. It is a real candle the local backtest read, so it is sent from the local files, with any funding settled inside it. Values the server already holds are not changed. The build fails if any other candle is still missing after the download.
- **No deployed release, or the download fails** — The files the local backtest read are sent. Candles the server already holds are merged, not removed. The build fails if data is still missing.

The candidate records `local-performance-server-data` evidence: the actual local
execution capsule, original run manifest, local data fingerprint, and when the
server's market data was checked, with one result per file.

| Result | Meaning |
| --- | --- |
| `complete` | The whole window the settings read is there. |
| `backtest-window` | The window the local backtest read is there. Nothing on the server attests an earlier start, or that the source was asked for all funding. |
| `present` | An input the server does not download. Only its existence was checked, not its window. |
| `excluded` | The source confirmed it cannot be filled. |

**This evidence covers no server installation, no strategy import and no backtest
under the target Linux dependencies.** `deploy apply` installs the release and
loads the strategies while the old bot runs, and leaves that bot running if either
fails. `deploy plan` displays those sources and limits. Candidates built by earlier
versions keep their `local-performance-target-smoke` evidence and deploy and roll
back as before.

An intact local run is reused when its local capsule and data digest match.
Every build checks the server's market data again and records it in a new candidate
without repeating the local backtest. Pruned or corrupt local artifacts require
a new run. Both the CLI and the selected engine wheel must support this evidence
contract; a candidate that an older `--engine-source` engine cannot read is not stored.
Local-only bots retain the existing same-capsule verification path.

### Seal without a backtest

A backtest is the default. A project that already compares trades elsewhere, such
as in a pull request check, can turn it off for every bot in the manifest:

```toml
[candidate]
backtest = false
```

Stage 3 then assembles the strategies on the local data and runs no candle. The
candidate records mode `capsule-only`, and `deploy plan`, `live doctor` and the
deploy receipt (`verification_backtest`) say that no backtest ran. There are no
performance figures to show.

**Orders still open only for what was sealed.** At every start the bot compares its
installed settings, strategy source, engine and package files with the candidate and
refuses to start with orders if one differs. This reads the whole installed release,
so a start takes a little longer. `live run` without a deployed candidate still
needs a backtest named by `verified_run`; that includes bots with `server = "local"`.

**An open position does not get the bot past this check.** It does not start, so it
sends no closing order either. A bot already running is unaffected until its next
start. A candidate sealed with a backtest differs: it still starts when only installed
package files have changed.

Roll back to an earlier candidate or deploy a new one. Candidates on a server share
package and engine directories, so what works depends on the error:

- `payload digest mismatch` (settings or strategy source): each capsule (code, settings
  and packages) has one installed copy, shared by its candidates. Use a candidate with a
  different capsule. One rebuilt from unchanged inputs is refused too.
- A `dependencies/` directory (packages): use a candidate with different package versions, or
  roll back to one sealed with a backtest. A capsule-only candidate with the same
  packages is refused too.
- A `wheels/` directory (engine): use a candidate with a different engine commit.

| Still refused at build | No longer noticed at build |
| --- | --- |
| Source that does not load, unknown or invalid settings and schedules, unsupported strategy features, leverage above the account's ceiling | Errors inside indicator, entry, exit, sizing and other per-candle callbacks |
| Missing candles, funding, informative candles or signal inputs | A strategy that never trades, or a period without usable candles |
| Errors in `bot_start()` | Changed trades or performance |

Check the right-hand column in your own project before turning the backtest off.
Candidates with and without a backtest can replace and roll back to each other. The
sealed engine must support this; an older `--engine-source` commit is refused at
stage 3. `build-candidate --engine rust` selects a backtest backend, so it is refused.

`deploy plan` is an **optional, read-only preview** of the manifest, local candidates and remote registry. `deploy apply` shows the same review and rechecks the server before asking for confirmation.

| Display | Meaning |
| --- | --- |
| No digest | Build or select a candidate to see exact steps. |
| Comparison with active candidate | Compare dates, days, trades, return, CAGR and MDD. Different periods cannot isolate the effect of strategy changes. |
| New candidate only | First deployment or already active. With `cannot compare` the active candidate was unreadable. A registry error leaves deployment history unknown. |

Review engine revisions, strategy files, packages, bot settings, service and steps. Commit titles require both revisions locally. Use `--verbose` for all changes and evidence, and `--show-commands` for the commands.

```bash
ohlryn deploy plan --deploy deploy.toml --bot bot_a
ohlryn deploy plan --deploy deploy.toml --bot bot_a --candidate <digest>
ohlryn deploy plan --deploy deploy.toml --bot bot_a --candidate <digest> --verbose
ohlryn deploy plan --deploy deploy.toml --bot bot_a --candidate <digest> --show-commands
ohlryn deploy plan --deploy deploy.toml --bot bot_a --candidate <digest> --json
```

`deploy apply` requires an already verified `--candidate DIGEST`. It reads the
target registry and first shows the new and current candidates, performance,
changes and an execution summary. In a terminal it asks for confirmation after
showing them; declining writes no receipt and changes nothing on the server.

In scripts, supply `--yes`; without a terminal or `--yes`, it exits before
deployment. `--yes` skips only that question. Right after confirmation it
reads target state again and stops if it changed during review. Execution is
reported in stages -- shipping and verifying the release, activating the
candidate, installing the service, restarting and checking status.

On
completion it sums up the deploy: the bot, the previous and new candidate and
the total time; how the bot started; its startup warnings counted by kind; the
three slowest steps; and the command that undoes it -- then the receipt path. A
previous `plan` is not a saved execution.

```bash
ohlryn deploy apply --deploy deploy.toml --bot bot_a --candidate <digest>
ohlryn deploy apply --deploy deploy.toml --bot bot_a --candidate <digest> --yes
```

**What the bot already runs decides what `apply` does.** `plan` and `apply` read the installed unit, its release and the process on the server, and compare them with the candidate by content: engine files, the whole strategy folder, packages, and settings including the environment file. A different digest or commit alone is not a change.

| Bot on the server | `apply` | To do it anyway |
| --- | --- | --- |
| Runs the same content | Changes nothing and exits 0. The registry keeps the candidate it had | `--restart` |
| Is stopped or failed | Refuses with exit 2 | `--start` |
| Runs a strategy the new settings do not name | Refuses with exit 2 and names it | `--remove-strategies` |
| Has a release that cannot be read | Refuses with exit 2, since a removed strategy would go unnoticed | `--remove-strategies` |
| Its state cannot be read | Refuses with exit 2 | Fix the cause first |

A first deployment needs none of these. A process started before its unit was last installed counts as changed, so retrying a deploy that stopped before the restart restarts the bot.

`plan --candidate <digest> --json` prints the comparison as one JSON object. `running` is `null` when the state is unknown, and `refusals` lists why `apply` would refuse with the same options. `part` is `engine`, `strategies`, `packages`, `settings`, `service`, `bot` (first deployment) or `unknown`. A plan with refusals still exits 0.

```json
{
  "active_candidate": "<digest>",
  "bot": "bot_a",
  "candidate": "<digest>",
  "changed": true,
  "changes": [{"detail": "strategies/sample.py", "part": "strategies"}],
  "refusals": [],
  "running": true,
  "server": "prod"
}
```

**To change only environment files or the service unit**, select the active candidate again. `plan` and `apply` show the reapply steps.

1. Install the verified run and managed environment files. Server-side `live doctor` checks the sealed document with the release’s own engine.
2. Confirm the candidate is still active. A concurrent deployment changing it stops the operation before the unit changes.
3. Reinstall the unit and restart. A missing ready line on older releases is a warning. On startup failure use the printed command to restore `.before`.

Reapply skips capsule transfer, installation, `prepare` and `activate`. Registry and history stay unchanged. The receipt records `reapply: true`. A stale pending marker for the active candidate is overwritten on the next deployment.

Bare `ohlryn deploy --bot ...` and its old `--yes` form are rejected; state
`plan` or `apply`. `ohlryn deploy` alone prints the available actions. A bot
with `server = "local"` can be planned and have a candidate built locally, but
`apply` has no server to deploy to.

**Remote deployment**

1. Send the capsule and sealed candidate together, then the verified run. Check each file’s digest on the target and verify managed environment files individually.
2. Install the release and run `live doctor`. Only after it passes, register and activate the candidate in one step, back up the unit to `.before` and check the needrestart exclusion.
3. **Starting a bot with apply can authorize its first entry.** Just before restart, apply arms only a new runtime with no previous latch (`uninitialized`). A bot whose ledger already records a latch skips this without starting Python. Disabled bots (`enabled = false`) and unreadable latches stay untouched. Existing incidents require `live safety re-arm` with the incident ID. [Safety controls](live-safety.md#runtime-safety-controls)

**Check the result**

| State | Criteria and next steps |
| --- | --- |
| `deployed` | The unit journal must show `live run ready: recovered and started every strategy` within 120 seconds and the same main process must stay active for at least 10 seconds. |
| `Startup warnings` | `startup_warnings` records up to 200 lines at WARNING or higher. Review external orders and ledger discrepancies. With warnings, `--strict` exits with code 3 and leaves the new release running. |
| Startup failed | For a missing ready message, exit or restart, check `.before` and the printed `ohlryn rollback` command. When rolling back to older releases only a missing ready message is a warning. |

Before activation the old candidate keeps running. Between activation and restart only the registry has switched. After restart the bot may be down. Retrying `deploy apply` creates a new plan from the current state.

**Check again later**

`apply` watches only the start. `deploy status` answers at any later time whether the bot is up, runs the candidate, has restarted by itself, or has logged errors. It only reads. It looks once and does not wait; the caller decides when and how often to ask.

```bash
ohlryn deploy status --deploy deploy.toml --bot bot_a
ohlryn deploy status --deploy deploy.toml --bot bot_a --candidate <digest> --since 2026-01-01T09:00:00Z --json
```

| Exit code | Meaning |
| --- | --- |
| 0 | Everything was checked and no problem was found |
| 1 | `problems` is not empty: the bot is not running, does not run the candidate, restarted by itself or logged errors |
| 2 | No problem was found, but `unverified` names something that could not be checked, such as an unreachable server. Invalid options and settings also exit 2, with only a message on stderr |

- `--candidate` defaults to the registered candidate. A different digest with the same content passes, as in `plan`. That comparison needs the candidate in the local store. If the content cannot be compared, `changed` is `null` and the reason is in `unverified`.
- `--since` takes a UTC time ending in `Z`. Without it, errors count from the start of the current process, and automatic restarts from the last start by hand or by a deploy.
- Automatic restarts are those systemd made after a failure. A server reboot after `--since` counts too.
- `errors` counts the bot's journal lines at ERROR or CRITICAL. The lines themselves are not printed.
- Reading the journal needs the same `sudo -n` as `apply`. If the journal does not reach back to the start of the period, the counts are unverified.

`--json` uses the field names of `plan --json`. `null` means unknown.

```json
{
  "active_candidate": "<digest>",
  "automatic_restarts": 0,
  "bot": "bot_a",
  "candidate": "<digest>",
  "changed": false,
  "changes": [],
  "errors": 2,
  "problems": ["the bot logged 2 error line(s); read them on prod with: sudo journalctl -u ohlryn-bot-a.service"],
  "running": true,
  "server": "prod",
  "since": "2026-01-01T09:00:00Z",
  "unverified": []
}
```

**Verification and records**

- `OHLRYN_VERIFIED_RUN` points all strategies to `<OHLRYN_ROOT>/runtime/verified/<candidate-digest>/`. Only the verified `manifest.json` and, for local performance candidates, `candidate.json` are transferred. A candidate without a backtest sends only `candidate.json`. Datasets stay local. A separate `verified_run`, missing or inconsistent evidence, or mismatched source or settings blocks verification.
- The unit passes `monitor_port` and `[monitor]` settings to `live run` through `--serve-id`, `--serve-host`, `--serve-port` and `--allow-origin`.
- Stage durations and failure codes appear in `<root>/.ohlryn/deploy-records` (legacy settings use `<OHLRYN_ROOT>/deploy-records`) and on the server in `<OHLRYN_ROOT>/runtime/receipts/<receipt-id>.json`. Use `--verbose` for timing.
- Read the append-only JSONL history of `prepare`, `activate`, `rollback` and `retire` events across all bots or by bot.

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

The same command removes from `verify-runtime/` every release, engine wheel and
dependency environment no kept candidate's local run used, once it is an hour
old. While a build is using that root it is left as it is and the command says
so.

### Remove old runtimes from the server

Each deploy installs a release under `<OHLRYN_ROOT>/runtime/`. By default none is
removed. Set `keep_rollbacks` under `[servers.NAME]` to the number of rollback
versions to keep for each bot, 1 or more.

After a new version has started, `deploy apply` keeps that many of the deployed
bot's most recent rollback versions, removes the releases, dependency
environments and wheels no bot on the server uses, and prints how many went and
the space freed. Dropped versions can no longer be selected by `rollback`.

- Running and pending versions, and everything other bots keep, stay. Other
  bots' rollback versions are not reduced until those bots are deployed.
- Releases installed within the last hour stay until a later deploy.
- Reapplying the active candidate and `rollback` remove nothing.
- If the cleanup fails, the deploy still succeeds and prints a warning.
- A version whose start failed also counts as a rollback version. Keep 2 or more
  so that an earlier working version remains after a failed deploy.

See what the bot's next new version would remove, and its size, without
changing anything:

```bash
ohlryn deploy cleanup-preview --deploy deploy.toml --bot bot_a
```

### Remove the check runtimes earlier builds left

Earlier versions of `build-candidate` installed runtimes under
`<OHLRYN_ROOT>/verify-runtime/` on the server. Nothing uses them now. Look at the
size first, then remove them with `--yes`. The deployed `runtime/` is not touched.

```bash
ohlryn deploy remove-check-runtime --deploy deploy.toml --bot bot_a
ohlryn deploy remove-check-runtime --deploy deploy.toml --bot bot_a --yes
```

`--bot` only selects the server. The command refuses, and says why, when a build of
an earlier version used the directory within the last day or it holds files no
build made.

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

A failed strategy makes the run exit 1 and the unit fail. `binance` and `bybit`
history comes from their public, unauthenticated sources. A `kis` bot's comes
from KIS itself, signed with the bot's key: the daily bars of every instrument,
and the cash dividends of every symbol a strategy declares under `dividends`
([US equity history a KIS bot keeps](data.md#us-equity-history-a-kis-bot-keeps)).

KIS keeps daily history only, so a strategy reading any other timeframe fails
with `reference-unavailable`; and until KIS has published the newest NYSE
session closed an hour ago, the refresh fails rather than publishing a reference
a session short.

A KIS bot that names `data.sources` goes on past a failed vendor
refresh when an earlier vendor history is stored, for up to five sessions: the unit
succeeds and the journal says `WARNING vendor refresh: ...`
([US equity history a KIS bot keeps](data.md#us-equity-history-a-kis-bot-keeps)).
Alerting is up to the
operator; one way is an `OnFailure=` drop-in that starts a unit running your
own alerting command.

To refresh once by hand, run the same command as the service user on the
host (`--root` overrides `OHLRYN_ROOT`).

### First and later reference checks

After the first remote `apply`, inspect `systemctl list-timers 'ohlryn-reference-*'`
and `journalctl -u ohlryn-reference-<runtime-id>`. The timer runs every 15 minutes;
a first reference may be absent until a successful run. A later refresh logs each strategy's state and reason (for example `SKIP_NOT_DUE`
when no update is due); any failed strategy makes the service exit 1 and keeps
the prior valid artifact. To retry once, run the release's `ohlryn reference
refresh --config <bot-document> --bot <runtime-id> --root <server-root>` as the
service user on the host. This command writes reference data and may fetch market
data; it is outside the fixture walkthrough.

The Console's Reference summary reads `GET /api/v1/console/risk_status` (or
`/api/v1/console/risk_status?config=<strategy-id>`) from the bot monitor. Interpret the
`availability.reference` field for each strategy: `available` shows historical
backtest figures; `stale` means coverage is behind the required completed bar;
`unavailable` with `reference-not-found` means no artifact exists yet, while
`reference-refresh-failed` reports a failed attempt.

`unverified` and
`mismatch` mean the artifact cannot be trusted for this identity. Read
`ref_data_end`, `ref_generated_at`, `reference_reason`, and any
`reference_failure` beside the status. The answer describes the historical
reference only; the engine has no live risk state to report beside it.

# Deploying a bot

A deployment turns one or more backtested strategy documents into one bot. The
deployment manifest says where that bot runs and which operator-owned
environment file it uses. Ohlryn assembles the bot document, seals the exact
installed engine and resolved dependencies into a verified candidate, and then
shows a deployment plan. Apply deploys that candidate by digest.

[Trading live](live-trading.md) explains the live process itself. This chapter
covers the standalone deployment boundary.

## Start from a new project

Install Ohlryn as a CLI tool, then let `ohlryn init` create a demo project.
It includes two strategy documents, their source, a local deployment manifest,
synthetic candle data, and fixture-only credentials. The initializer creates
the project's first Git commit. Python 3.12+, `uv`, Git, and a configured Git
author are required for the full walkthrough.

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

The [project layout](project-layout.md) puts source in `strategies/`, run
documents in `configs/`, market data in `data/`, and generated state in
`.ohlryn/`. `ohlryn.toml` supplies the default paths; a strategy document may
override its source directory. The candidate captures the installed CLI's
exact Git revision, engine wheel, and dependency lock. An editable CLI uses
the current commit of its clean local Git checkout without a remote URL.
The candidate locks the `ohlryn[deploy]` runtime, including data acquisition,
live exchange access, and the operator server. Package installation details
are hidden in normal progress output and available with `build-candidate --verbose`.
Check that the checkout is on the intended branch before building. If the CLI
was installed from a wheel, pass `--engine-source git+URL@FULL_40_CHARACTER_COMMIT`
to `build-candidate` instead. Its `--engine` option is the backtest backend, as
for `backtest` and `wfa`. `--engine rust` verifies the candidate with the
provider installed beside the CLI; the candidate deploys like any other. A
`uv tool` CLI does not install the project, so build the project's provider into
it first with `ohlryn provider build`, run from the project. A provider runs
only beside the Ohlryn it was compiled against, and the candidate carries the
CLI's: keep the project's two Ohlryn pins (`pyproject.toml` and
`crates/strategies/Cargo.toml`) at the CLI's commit, move both and rebuild
after updating the CLI, and let `ohlryn doctor` in the project say when they
part. A provider compiled from an editable checkout cannot verify a candidate,
which carries a commit; pin the commit instead.
The `.gitignore` excludes credentials, newly downloaded market data, candidate
state, run output, and virtual environments. The small synthetic fixture data
is committed so a clone can repeat the walkthrough. If `ohlryn` is not on your
`PATH`, run `uv tool update-shell`. After cloning or moving the project, update
the committed `[paths].root` to its new absolute path before running the demo.

Expect one trade from `crossover-spot.json`, two from `crossover-oi.json`, then a printed candidate
digest. `plan` reports a local execution target and unresolved remote rollout
steps. These commands do not start a live bot, contact an exchange, or deploy.

`build-candidate` shows five English progress stages: preparing the capsule,
checking existing local data, the local backtest, verifying the target
environment, and sealing the candidate. The local input check downloads
nothing, and the remote target's data check and refresh run only after the
local backtest succeeds. The remote stage neither runs a backtest on the server
nor changes a live bot. The build does not check checkpoint resumes; a
strategy project's tests do that (`ohlryn candidate-resume-check`, see the
backtest engine guide). The local backtest runs in the local candidate
store's `verify-runtime/`, which later builds reuse: one whose dependency
closure and engine an earlier build installed skips the install and the slow
first start of a fresh environment.
A build of an engine commit
the store has built before (`--engine-source`, or a Git-installed CLI) reuses
the wheel kept under the store's `engine-builds/` instead of cloning and
building it again; an entry whose bytes no longer match its record is rebuilt.
On a TTY, detailed progress
appears beneath the current stage and is cleared when it finishes; completed
stages and their durations remain. With output redirected, stage starts and
completions and a bounded set of progress messages are written as new lines.
Other tools' own output (git, uv, the installed package list) is shown only with
`build-candidate --verbose`, together with lasting per-instrument and
per-timeframe detail; each verbose line starts with the seconds into its stage.
Each finished stage says how long it took and what it reused or did afresh:
whether the engine wheel was reused from the store, built for a commit new to
the store, or built from an editable checkout (rebuilt every build); whether
the local check environment was reused or installed; how many local files were
checked (nothing is downloaded); whether the verified local run was reused or
the backtest ran; and whether the server check environment was reused or
installed, with the server's file counts and any inputs seeded from local.
The completed output leads with the verdict -- ready and not deployed, how
long the build took and the short candidate digest -- then the candidate's
verification backtest as one table (period, days, trades, return, CAGR, MDD),
marked as a check rather than a forecast, then the next commands: `deploy
apply`, and `deploy plan` as an optional preview. A data line appears only when
the local and server sides prepared different file sets; their fingerprints
differing is normal, since each side refreshes its own copy and the backtest
read only the local data. `--verbose` adds the full candidate and capsule
digests, both data fingerprints and how they relate, the provider's full
version and every metric. A failure names its stage and then, each on its own
line, its cause, that no running bot changed, and what to do next; a failed
candidate is neither sealed nor deployed.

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
implementation, ABI, CPU, OS and platform-tag changes still fail. Missing,
unknown or invalid target fields also fail. Capsule, dependency and receipt
digests retain their original target; these documents are never resealed for a
kernel update. Materialize/inspect still verify payload, installed dependency,
wheel and launcher bytes; restart keeps its existing integrity-warning policy.

This behavior belongs to the bootstrap shipped inside a capsule. Upgrading the
operator's CLI does not replace an older release's immutable bootstrap. A release
whose bootstrap still rejects kernel drift needs a newly built and explicitly
deployed candidate; do not edit its stored capsule, receipt or launcher.

A dependency environment is compiled to bytecode once, when it is installed,
and the compiled files are part of that layer's recorded inventory. A release
runs with `-B`, so it never writes bytecode; it reads what was compiled, which
saves every process started from the environment -- `live doctor`, the bot,
each reference refresh -- compiling its imports again (about two seconds per
start on a two-core host). Engine and strategy wheels and the payload are not
compiled: they are checked file for file against their own inventories. A
capsule records this as `"bytecode": "compiled"` in its dependencies, and that
marker is part of the environment's name, so a new capsule never reuses an
environment installed before bytecode was compiled: the first deploy of such a
capsule on a host installs its environment once more (its materialize step takes
that much longer, about 16 seconds of compiling on a two-core host), and later
ones reuse it. The older environment is never changed -- releases still running
from it, and rollback targets, start and are checked exactly as before -- and a
capsule without the marker keeps the environment name it always had.

`local` means **where the process executes**, not paper trading or a testnet.
The assembled bot has orders enabled and a live endpoint by default; a bot
trades a paper account instead only when its environment file says
`ACCOUNT=paper` (see
[Strategy documents and the environment file](#strategy-documents-and-the-environment-file)).
Never use
`ohlryn live run --deploy ...` with fixture credentials. For a real remote bot,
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
`OHLRYN_ROOT` overrides the project root locally. Older projects keep the
machine-wide default under `~/.local/share/ohlryn`.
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

The environment file declares the exchange in `EXCHANGE` (`binance`, `bybit`
or `kis`). It decides the fixed credential variable names, the venue the bot
trades on, and the data the assembled bot document reads, so candidate
verification and references run on the exchange the bot trades. A US stock
broker publishes no history of its own to verify against: a `kis` bot reads the
`us` store, the same one its strategies were researched on. A strategy
document's `data.exchange` applies only when that document is backtested on its
own, and bots on different exchanges can share one strategy document. A
missing, empty or unsupported `EXCHANGE` is refused; the refusal names only the
file and the variable, never a value from the file.

A strategy document's `data.start`, by contrast, is carried into the bot: it
is where the history that candidate verification downloads and walks begins,
and so where every reference refresh begins too. Without it that history runs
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

The assembled document states `venue.market: "stock"` and the KIS credential
names, and names `KIS_HTS_ID` only when the file holds it. The account is the
connector's to declare: KIS has no margin, so a KIS bot's strategy documents
must state `account.margin.policy: "cash"` -- which also holds them to leverage
1 and no shorts in the backtest that verifies them -- and assembly refuses any
other policy. With `ACCOUNT=paper` a KIS bot holds `KIS_APP_KEY` and
`KIS_APP_SECRET` only, because KIS signs every quote: the document names those
two and no account number, and its paper book is a cash account in the
exchange's hours ([Paper trading](live-trading.md#paper-trading)). Its file
must not hold `KIS_ACCOUNT_NO`: beside the app's keys it is all an order takes.
Its keys claim no account, but an app is one request budget at KIS, so two
enabled bots -- paper or funded -- may not use the same `KIS_APP_KEY`; give a
paper bot an app of its own. Both are deploy check findings. A KIS bot's reference refresh
keeps its own history current with the bot's key: its reference unit loads the
same environment file as the bot, and reads with the bot's token and at most two
requests a second ([Keep references fresh](#keep-references-fresh)).

Use mode `0600`. Set `notifications = "none"` for a bot that should not require
the three Telegram variables. Ohlryn hashes the API key (for `kis`, the
account number) only to reject two enabled bots that would own the same
exchange account; it never prints or stores the value.

With `ACCOUNT=paper` the assembled document keeps `runtime.orders: "enabled"`
and states `venue.paper` in place of credentials, so the bot decides on the
venue's real market and fills its orders in a paper account in its runtime
directory at the cash, commission and slippage its backtest assumed
([Paper trading](live-trading.md#paper-trading)). It is held to the same
verified-run gate. It needs only the keys reading its venue's market takes --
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
and installed CLI's exact engine wheel. **The full backtest always runs locally**,
inside a local capsule, on a snapshot of the local data root resolved from
`ohlryn.toml` (or `OHLRYN_ROOT` when set). Missing local candles or funding fail
the build; this step does not download or copy market data from the server.

The server's data check is stricter than the local one about *why* a series is
incomplete, with one exception. For a strategy that declares
`live.instrument_universe`, the fixed `instruments` are only a historical
snapshot: live trades what the exchange lists as trading. An instrument such
a strategy alone requires is **excluded with a `WARNING excluded` line** instead
of failing the candidate when the source positively says nothing can fill it:
Binance answers its klines with `-1121 Invalid symbol` (a delisted contract),
or the venue's current listing no longer trades it, or the source was asked
for every missing span and answered nothing (a permanent hole at the exchange,
such as ICP's 2022-09 daily candles). Any other incompleteness (a span never
requested, a failed request, data not yet downloaded) still fails, an instrument
any fixed strategy also uses is never excluded, and a universe strategy left
with no instrument fails. Excluded instruments contribute no files to the
server data fingerprint.

The server acquires only the public candles and funding of a `binance` or
`bybit` candidate. What it does not -- a stock's bars, `data.sources` layers,
macro series, dividend ledgers, `signal_inputs` -- it reads from stores a keyed
refresh keeps, and before a bot first runs there it holds none, with no vendor
key to fetch them. So each such input the server lacks is **seeded** from the
frozen local file the local backtest read: copied by `scp`, its bytes checked
against the local digest, and placed only where nothing is yet. One the server
already holds is left as it is; from then on the bot's own reference refresh
keeps it current with the keys in its environment file.

A selector-only strategy states no list at all. The build resolves its members
once, from the local data root's candles and preserved classification
observations, and carries them in the capsule as
`candidate/universe-membership.json`. The server prepares exactly those
members, without the history they were resolved from, and treats every one as
a snapshot member above. The local snapshot also freezes the classification
observations, so a new observation changes the local data fingerprint. A
server starting the bot validates the document without resolving any history,
and its reference refresh is run on that same membership, read from the
release beside the bot document (see [Reference artifacts](../reference-artifacts.md)).

For a remote bot, a separate capsule is built for the target. Both capsules
must carry the same engine commit and wheel bytes, strategy source, bot documents
and dependency lock. Their platform-selected dependencies and capsule digests
remain distinct. The capsule is shipped as one archive over one ssh session,
and every file is read back from the server's disk against its digest before
anything uses it. The server materializes it in `<OHLRYN_ROOT>/verify-runtime/`,
a runtime root of its own beside the deployment's (`runtime/`, never touched by a
check), and keeps it: the next build with the same dependency closure reuses the
installed environment. Each build leases the release it checks, and when it
finishes, releases that are not leased and that no build has used for seven
days are removed, then every wheel and dependency layer that no remaining
release needs and no build has used for seven days; a release it cannot
classify leaves every layer in place. The capsule itself is staged per build under
`<OHLRYN_ROOT>/verify-incoming/` and removed afterwards. Then one process of
that release prepares missing public Binance/Bybit candles and funding in the
server's own `<OHLRYN_ROOT>/data` and checks that the strategy imports and
fingerprints resolve (60-second import-check timeout). It does not run a
backtest or send market data back. Without a data start, acquisition checks from 2017-01-01,
limited by the exchange's published listing boundary.

The candidate records `local-performance-target-smoke` evidence: the actual
local execution capsule, original run manifest, local data fingerprint, and the
separate server data fingerprint/time plus target installation/import check.
This proves common code and target startup checks; **it does not prove a full
backtest under the target Linux dependency combination**, nor equal local/server
data or performance. `deploy plan` displays those sources and limits.

An intact local run is reused when its local capsule and data digest match.
Changing only server data refreshes the server evidence and seals a new candidate
without repeating the local backtest. Pruned or corrupt local artifacts require
a new run. Both the CLI and the selected engine wheel must support this evidence
contract; a target running an older engine is rejected by the import check.
Local-only bots retain the existing same-capsule verification path.

`deploy plan` is an **optional read-only preview**; `deploy apply` does not
require running it first, because apply shows the same candidate, changes and
performance summary, rechecks server state, and then asks before deploying.
`plan` reads the manifest, local candidate store and (for a remote bot)
the target registry. It does not build a candidate, upload anything, run a
backtest, change a unit or registry, or write a receipt. If no candidate digest
is supplied, the current project's candidate match and exact rollout steps are
unknown; the output says that a build or candidate selection is needed. A
registry read failure is shown as unknown, never as a first deployment.
With a selected candidate, plan reviews it against the active one. One table
puts the two verification backtests side by side -- period, days, trades,
return, CAGR and MDD -- and its title says whether they cover the same period;
when they do not, it says the comparison is not like-for-like, since those
numbers then measure more than the strategy change. Below the table is what
changed: the engine revisions with their commit titles, newest first, when this
CLI's editable Git checkout holds both commits (otherwise the revisions alone;
nothing is fetched); the changed strategy source files; packages whose version
changed, as `name old -> new`; the first changed fields of the bot document;
other changed documents; and, when the periods differ, how far each end moved.
What was verified is said once: a local backtest, a server install and import
check, no server backtest, and that the server's own data normally differs from
the local copy. Data detail appears only when the two sides prepared different
file sets. A first deployment, or the active candidate again, shows the new
candidate alone. An active candidate that cannot be read -- an unreachable
registry, or one this store no longer holds -- is said in a `cannot compare`
line before the new candidate is shown alone, and a review that cannot be
rendered falls back to the new candidate alone and then to one line; it never
fails the command. The default view also shows the target service, the number
of managed environment files and rollout steps, and the execution flow.
`--verbose` adds every changed field and commit title, each candidate's full
digest, evidence, data fingerprints and metrics, and the step names;
`--show-commands` adds the actual commands. Plan is read-only and apply
rechecks target state.

```bash
ohlryn deploy plan --deploy deploy.toml --bot bot_a
ohlryn deploy plan --deploy deploy.toml --bot bot_a --candidate <digest>
ohlryn deploy plan --deploy deploy.toml --bot bot_a --candidate <digest> --verbose
ohlryn deploy plan --deploy deploy.toml --bot bot_a --candidate <digest> --show-commands
```

`deploy apply` requires an already verified `--candidate DIGEST`. It reads the
target registry and first shows the new and current candidates, performance,
changes and an execution summary. In a terminal it asks for confirmation after
showing them; declining writes no receipt and changes nothing on the server.
In scripts, supply `--yes`; without a terminal or `--yes`, it exits before
deployment. `--yes` skips only that question. Right after confirmation it
reads target state again and stops if it changed during review. Execution is
reported in stages -- shipping and verifying the release, activating the
candidate, installing the service, restarting and checking status. On
completion it sums up the deploy: the bot, the previous and new candidate and
the total time; how the bot started; its startup warnings counted by kind; the
three slowest steps; and the command that undoes it -- then the receipt path. A
previous `plan` is not a saved execution.

```bash
ohlryn deploy apply --deploy deploy.toml --bot bot_a --candidate <digest>
ohlryn deploy apply --deploy deploy.toml --bot bot_a --candidate <digest> --yes
```

Naming the candidate that is already active makes apply **reapply** it, the
path for changing only an environment file or the unit. Nothing is shipped or
materialized and the registry is not prepared or activated: apply installs the
verified run and managed environment files, checks the release with
`live doctor`, confirms in place of activating that the candidate is still the
active one, then reinstalls the unit, restarts and checks startup. As with
`ohlryn rollback`, a missing ready line is only a warning, since the release
being reapplied may predate it. Nor are its sealed bot documents read again
with this CLI's loader: `live doctor` on the server checks them with the
release's own engine, so a candidate stays reapplicable after document rules
change. The registry
and its event history are unchanged, and the receipt records `reapply: true`.
If another deploy replaced the active candidate before the confirmation, apply
stops before touching the unit. `plan` and the apply review list the reapply
steps, and a reapplied bot that does not finish starting is shown the command
that restores the replaced `.before` unit. Under earlier versions, an apply of
the active candidate registered it and then failed to activate it, which can
leave the active candidate pending as well. That pointer drives nothing and the
next deploy of another candidate overwrites it; `plan` and apply say it is not
a candidate waiting to be activated.

Bare `ohlryn deploy --bot ...` and its old `--yes` form are rejected; state
`plan` or `apply`. `ohlryn deploy` alone prints the available actions. A bot
with `server = "local"` can be planned and have a candidate built locally, but
`apply` has no server to deploy to.

The remote flow ships and verifies immutable bytes (the capsule and its sealed
candidate in one archive, then the verified run in another, each file checked
against its digest on the target before it takes its name; managed environment
files are still copied and checked one by one), materializes the release,
runs `live doctor`, activates the candidate, installs one stable `.before` unit
backup, verifies the needrestart exclusion, and only then restarts the bot.
Just before that restart, an apply that starts the bot arms its safety latch
if the runtime directory has never had one: a new bot's directory starts
entry-halted under the `uninitialized` incident (see
[Runtime safety-control](live-trading.md#runtime-safety-control)), and
applying a plan that starts the bot is the decision to let it trade, made with
the plan in view. Nothing else is armed: a halt an incident latched still waits
for `live safety re-arm` with that incident's id, and a latch that cannot be
read is left for an operator. A bot declared `enabled = false` is not armed.
Apply reports `deployed` only after the restarted run prints
`live run ready: recovered and started every strategy` -- once startup recovery
has passed and every strategy has started -- in that unit invocation's journal,
within 120 seconds, and the same main process has stayed active for at least 10
seconds. A run that exits, restarts or stays silent until then fails the apply
step, and apply prints where the replaced unit is kept (`.before`) and the
`ohlryn rollback` command back to the previous candidate. `ohlryn rollback`
waits the same way but only warns when the line never comes, because a release
built before the line existed never prints it; a crash or restart still fails it.
Once the run is up, apply reads the WARNING and ERROR lines that invocation
logged (by the `[WARNING]`/`[ERROR]`/`[CRITICAL]` level text the run writes, up to 200) and
prints them under `Startup warnings`, naming venue orders the run does not own
and ledger/venue disagreements apart from the rest. The receipt keeps them in
`startup_warnings`. Apply still succeeds with warnings; `--strict` makes it exit
3 when there are any. Either way the new release is already running and nothing
is rolled back.
The bot document is sealed before its verification backtest exists, so it
cannot name a `verified_run` itself. Instead the deploy ships the one
`manifest.json` of the run the candidate sealed (never its datasets), checks
its digest, places it under `<OHLRYN_ROOT>/runtime/verified/<candidate-digest>/`,
and the unit names that directory through `OHLRYN_VERIFIED_RUN` as the verified
run of every strategy. Local-performance candidates also ship `candidate.json`
to that directory. The order gate verifies this evidence, the original manifest
hash, the local execution identity and the current target capsule before checking
strategy source and settings. Missing or mismatched evidence is rejected; legacy
runs retain their existing exact-build check. A strategy that also names its own `verified_run` is
refused. No manifest ships with the release, so the unit states the monitor the
manifest declares (`monitor_port`, and `host`/`allow_origin` under `[monitor]`)
through `live run`'s `--serve-id`, `--serve-host`, `--serve-port` and
`--allow-origin`.
A receipt keeps every completed step with the seconds it took, and a failed
step with its exit code and seconds. A failure is printed as the failed step,
then its cause (the step's last lines, each on its own line), what it left
running, read from where the step stopped -- before activation the bot still
runs the previous candidate; after it, the registry names the new one while the
old process runs until the restart; from the restart on, the bot may be down --
and the next thing to do. `--verbose` lists each finished step and its time, and
completion prints the total. A receipt records a run; it is never resumed: a
retry is a new `deploy apply`, which plans again from the target's current state.
For projects with `[paths].root`, local receipts go to
`<root>/.ohlryn/deploy-records`; older local layouts use
`<OHLRYN_ROOT>/deploy-records`. Remote receipts go to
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

The same command removes from `verify-runtime/` every release, engine wheel and
dependency environment no kept candidate's local run used, once it is an hour
old. While a build is using that root it is left as it is and the command says
so.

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
a session short. A KIS bot that names `data.sources` goes on past a failed vendor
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
`reference-refresh-failed` reports a failed attempt. `unverified` and
`mismatch` mean the artifact cannot be trusted for this identity. Read
`ref_data_end`, `ref_generated_at`, `reference_reason`, and any
`reference_failure` beside the status. The answer describes the historical
reference only; the engine has no live risk state to report beside it.

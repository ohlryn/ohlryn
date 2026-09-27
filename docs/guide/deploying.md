# Deploying a bot

One bot, from a strategy you have backtested to a process running on a server
with its own screen and its own log. Nothing here needs another repository.

[Trading live](live-trading.md) is the chapter before this one: it explains what
a live run is and gets one running offline. This one is about the three documents
a deployment is made of, and the two commands that use them.

## What you need first

- **The offline example running.** Work through
  [Trading live](live-trading.md#run-the-offline-example) first. A deployment of
  a bot that has never assembled is a deployment with two problems at once.
- **A venue account and its API keys.** Read-only is enough to start: the order
  gate is closed by default and opening it is a separate step.
- **A server you can `ssh` into**, with `sudo` for `systemctl`, and the engine
  installed there — in a virtualenv the manifest's `servers.X.ohlryn` points at,
  or on the service user's `PATH`. **That environment also has to hold whatever
  your strategies import.** A deploy ships your workspace; it does not install
  its dependencies, because the workspace is your code and its requirements are
  yours to state. A missing one is caught by the plan's check step, before the
  restart, and named: `did not import: ModuleNotFoundError: No module named 'x'`. Or no server at all — everything up to the last section works
  on the machine you are typing on.

## Three documents

A deployment is three files, and each answers one question:

| | Answers | Holds |
|---|---|---|
| `strategy-run.jsonc` | **What is traded** | `strategies`, `calendar`, `account`, `cost_model`, `data`, `execution_policy`, `mark_policy`, `liquidation_policy`, `workspace` |
| `live-a.jsonc` | **Which account** | `venue`, `runtime` |
| `ohlryn-deploy.jsonc` | **Where, and who looks** | `servers`, `bots` |

The first is the file a backtest reads — the same one, not a copy of it. That is
the point of splitting: the bot trades what was verified, because it is given
what was verified.

Lay them out like this:

```
~/trading/bot-a/            <- the bundle: everything shipped together
  ohlryn-deploy.jsonc
  strategy-run.jsonc
  live-a.jsonc
  workspace/
    strategies/
      momentum.py

/srv/ohlryn/bot-a/          <- the runtime directory: NOT in the bundle
  bot.log  trades.db  checkpoint.json  events.jsonl  live.lock
```

**The runtime directory is deliberately outside.** It holds the ledger, the
checkpoint and the log, and those have to survive a release; the bundle is
replaced every release. Keeping them together would start a new, empty ledger on
every deploy — and the log that recorded whatever made the deploy necessary would
go with it. `runtime.directory` is absolute for that reason, and `workspace` is
relative because it belongs to the release.

Everything else resolves against the file that names it, so a bundle is the same
bundle wherever it is checked out.

### The strategy document

This is the document you backtested. Nothing is added to it for live trading:

```bash
ohlryn backtest --config strategy-run.jsonc
```

If yours currently states `venue` and `runtime` as well, it is a single-document
bot and still works that way — see
[One document, or two](live-trading.md#one-document-or-two). Splitting is what
lets one strategy document serve several accounts.

### The live document

Which venue, which account, where the process keeps what it must not lose:

```jsonc
// live-a.jsonc
{
  "schema_version": 1,
  "venue": {
    "exchange": "binance",
    "market": "linear",
    "position_mode": "one-way",
    "credentials": {
      "api_key_env": "BOT_A_API_KEY",
      "secret_key_env": "BOT_A_SECRET_KEY"
    }
  },
  "runtime": {
    "directory": "/srv/ohlryn/bot-a",
    "tick_interval_seconds": 5,
    "orders": "disabled"
  }
}
```

It names **environment variables**, never their values. A document carrying a
secret is a document nobody can check into anything, and the one field it saved
would cost the file its whole reason for existing.

`orders` stays `disabled` until you have watched the bot for a while. Opening it
needs this field *and* a verified run that still matches — see
[Opening orders](live-trading.md#opening-orders).

### The manifest

Where the process runs, and who may watch it:

```jsonc
// ohlryn-deploy.jsonc
{
  "schema_version": 1,
  "servers": {
    "trading1": {
      "host": "ops@10.0.1.20",
      "release_root": "/srv/ohlryn/releases",
      "service_user": "ohlryn",
      "ohlryn": "/srv/ohlryn/venv/bin/ohlryn"
    }
  },
  "bots": {
    "bot-a": {
      "config": "strategy-run.jsonc",
      "live": "live-a.jsonc",
      "server": "trading1",
      "serving": {
        "host": "0.0.0.0",
        "port": 8014,
        "allow_origins": ["http://10.0.1.20:5173"],
        "auth": { "username_env": "BOT_A_CONSOLE_USER", "password_env": "BOT_A_CONSOLE_PASSWORD" }
      },
      "logging": { "level": "INFO" },
      "env_files": ["/etc/ohlryn-bots/secrets/bot-a/0123...full-sha256....env"]
    },
    "here": {
      "config": "strategy-run.jsonc",
      "live": "live-a.jsonc",
      "serving": {
        "port": 8014,
        "auth": { "username_env": "BOT_A_CONSOLE_USER", "password_env": "BOT_A_CONSOLE_PASSWORD" }
      }
    }
  }
}
```

Two entries over the same two documents: one on the server, one with no `server`
at all, which runs wherever the command is typed. That is how the same account is
tried out locally without a fourth file. Field by field, see
[One manifest, several bots](live-trading.md#one-manifest-several-bots).

## The environment files

The documents name variables; something has to hold the values. On the server
that is the service manager, which reads `env_files` **before** the process
starts — so the process never opens them.

Keep one local file for one bot, outside the bundle:

```bash
BOT_A_API_KEY=...
BOT_A_SECRET_KEY=...
BOT_A_CONSOLE_USER=...
BOT_A_CONSOLE_PASSWORD=...
```

Give it mode `0600`. A managed deploy copies only the selected bot's file. The
remote path in `env_files` includes the local file's full SHA-256, so changing a
value creates a new immutable path. The previous unit still names the previous
path and can therefore restore the exact code-and-environment pair.

Calculate the digest, then put that complete value in the remote filename:

```bash
chmod 0600 ~/.config/ohlryn/env/bot-a.env
sha256sum ~/.config/ohlryn/env/bot-a.env
```

Use a dedicated parent such as `/etc/ohlryn-bots/secrets/bot-a`. Ohlryn creates
it with mode `0700`, owned by the service user, or refuses an existing parent
whose mode or owner differs.

The local file is not part of the release bundle. Its values do not enter the
manifest, unit, command line, plan output, or receipt.

Locally, export them in the shell instead.

## Run it here first

The local entry needs no server and no ssh:

```bash
export BOT_A_API_KEY=... BOT_A_SECRET_KEY=...
export BOT_A_CONSOLE_USER=operator BOT_A_CONSOLE_PASSWORD=...

ohlryn live doctor --deploy ohlryn-deploy.jsonc --bot here
```

`doctor` answers what the process asks in its first second — does the pair of
documents resolve, do the plugins import, are the credentials in the
environment, is the order gate open — and stops before opening anything. No
credential value is ever printed.

Then run it:

```bash
ohlryn live run --deploy ohlryn-deploy.jsonc --bot here
```

It trades on its tick interval with orders closed, writes `bot.log` into the
runtime directory, and serves its API on port 8014.

### Opening the screen

**The bot serves an API; it does not serve the screen.** The console is a
separate app that you host, and it reads one or more bots over that API:

```bash
cd apps/console
npm install
npm run dev
```

Register one connection per bot: a display name, the bot's base URL
(`http://127.0.0.1:8014`), and the Basic credentials from the env file. The URL
needs its scheme — `127.0.0.1:8014` on its own is not one.

`serving.allow_origins` is the origin **the console is served from**, not the bot's
own address. Vite's dev server is `http://localhost:5173`, so that is what a local
entry allows; a console hosted on the trading host is `http://10.0.1.20:5173`.
Getting this backwards is the usual reason a screen loads and then answers
nothing.

## Then put it on the server

```bash
ohlryn deploy --deploy ohlryn-deploy.jsonc --bot bot-a \
  --environment-file ~/.config/ohlryn/env/bot-a.env
```

That prints a short plan and does not contact the server. Read the bot, unit,
release, bundle digest, verified run paths, and step order. A JSON receipt in
`<OHLRYN_ROOT>/deploy-records/` (locally
`~/.local/share/ohlryn/deploy-records/`) records the plan ID and exact bundle
file hashes. Add `--show-commands` when you need every command. When it looks right:

```bash
ohlryn deploy --deploy ohlryn-deploy.jsonc --bot bot-a \
  --environment-file ~/.config/ohlryn/env/bot-a.env --yes
```

This command makes a new receipt with its completed steps and final status.
Keep the receipt path printed by the command when investigating a failed or
completed deploy. The plan ID changes if the bundle, unit, destination, or
underlying commands change. A managed environment's target path and SHA-256 are
recorded, while its values are not. `--receipt-dir` selects another local history
directory. The receipt records run paths named in the bot documents; the
server-side `live doctor` checks those artifacts before restart. When a
strategy or its settings change, generate and review a matching verified run
before using this generic deploy command. It does not download market data.

The order is ship, check, then restart — the new release is assembled by
`live doctor` while the old process is still running, so a bundle that does not
hold together never becomes a stopped bot. See
[Putting a bot on a machine](live-trading.md#putting-a-bot-on-a-machine) for what
each step does.

Two things the plan refuses rather than carries out. `release_root` has to be an
absolute path and not the filesystem root — the plan creates directories under it
and removes a staging one with `rm -rf`, so a relative path would put the release
wherever the ssh session happened to start and `/` is a typo. And a deployed bot
cannot keep its runtime directory inside the bundle: a release replaces the
bundle, so the ledger and the log would start empty on every deploy. Resolving
inside it is the right answer for a bot that runs where you are sitting, so it is
refused only for one being shipped.

Before the first deploy, the server needs three things that are not the engine's
to create: `release_root` writable by the ssh user, the runtime directory
writable by `service_user`, and the env files in place. Everything else the plan
does itself.

## After the first deploy

```bash
ssh ops@10.0.1.20 'systemctl status ohlryn-bot-a --no-pager'
ssh ops@10.0.1.20 'journalctl -u ohlryn-bot-a -n 50 --no-pager'
```

The same lines are in `bot.log` inside the runtime directory, which is also what
the console's log view reads. Credentials are removed from both.

When more than one bot is deployed, ask the manifest about all of them:

```bash
ohlryn live doctor --deploy ohlryn-deploy.jsonc
```

That is the one question a single bot cannot be asked — whether two of them
collide on a port, on a runtime directory, or on an account. The last is the
expensive one: the process lock guards a *directory*, so two bots with different
directories and the same credentials both start, and both believe they own the
order book.

## Releasing again, and going back

Change a document or a strategy file and deploy again. The release directory is
named after the bundle's contents, so a new one appears and the old one stays
where it is. Going back is deploying the bundle that produced the earlier digest
— the files are what the name means, so the same contents publish to the same
place.

Nothing prunes old releases. They are small (documents and strategy source), and
the one you would want is the one an automatic cleanup would have taken.

### Moving an already running Ohlryn bot to this deploy command

An older Ohlryn bot may already run under `ohlryn-bot-<name>.service`. State that
exact unit in its manifest so the first deploy replaces that service instead of
starting a second process for the same account:

```jsonc
"unit_name": "ohlryn-bot-bot-a.service"
```

Only `ohlryn-<name>.service` and `ohlryn-bot-<name>.service` are accepted. The
plan first refuses an active or enabled competing unit. It ships the new bundle
and runs `live doctor` with the selected server executable before replacing the
unit, saves the previous unit as `<unit>.before-<bundle-digest>`, then restarts
that same unit. Keep the existing `runtime.directory`,
account credentials, serving port, and environment files in the new documents.
Moving a legacy writer and its database remains a separate cutover.

If a strategy imports sibling Python packages beside its workspace, name their
files or directories in `bots.<name>.sources`. They are included in the same
bundle digest and placed on the deployed process's import path:

```jsonc
"sources": ["consumer_package"]
```

An explicit file list is useful when a source directory also contains local
caches or other files that must not enter a release.

Prepare the server executable and its dependencies at the exact version chosen
for the release. `ohlryn deploy` ships documents and source; it does not install
Python dependencies. Review the dry-run plan, retain the previous executable
path for a manual rollback, and switch one bot at a time. Check live
positions and open orders against the venue after the restart.

## Keeping references fresh

A bot's reference is the same backtest re-run on a schedule, so its own
recorded performance can be checked against what the strategy would have done
with no drift. One host may run several bots; one call refreshes whichever of
them the release registry currently names active:

```bash
ssh ops@10.0.1.20 ohlryn reference refresh-host
```

A server states at most one path, `root` (defaults to `/var/lib/ohlryn`, the
same reasoning Docker keeps its own images and layers under
`/var/lib/docker` rather than asking every host to decide) -- `managed_root`
(materialized releases, wheels, the release registry), `reference_root`
(this refresh loop's own artifacts), and the shared market-data store are all
derived from it: `<root>/runtime`, `<root>/reference`, and `<root>/data`. Raw
candles and funding stay only under `data`; per-bot reference artifacts stay
under `reference`. A server
whose disk layout genuinely differs states `"root": "/srv/ohlryn"` (say) once,
and everything else follows; running `refresh-host` by hand with no manifest
at hand takes `--root` the same way.

Each bot is refreshed independently -- one failing does not stop the rest --
and every failure or skip is reported through the shared `notify` CLI, since a
silent run is indistinguishable from one that never happened at all.

Run that on a schedule with a systemd timer, not a crontab entry: this
project's own bot units are already systemd services, `journalctl` already
holds their logs, and a timer answers "did this run, and when will it run
again" directly, where a crontab entry answers neither without extra work.

```bash
ohlryn reference install-timer \
  --deploy ohlryn-deploy.jsonc --server main --interval 15 --yes
```

This ships `ohlryn-reference.service` (one oneshot run of `refresh-host`,
against that server's own `root`) and `ohlryn-reference.timer` (fires it every
15 minutes, and again 15 minutes after boot) to the named server and enables
the timer immediately. Reinstalling with a different `--interval` updates the
schedule in place -- neither unit holds state of its own, so there is nothing
to preserve across a reinstall the way a bot's own service is backed up
before being replaced. `ohlryn reference uninstall-timer --deploy ... --server
... --yes` stops and removes both units.

Moving a bot's reference refresh off an existing crontab entry onto this timer
is an operational cutover, not a deploy: install the timer, confirm it runs
successfully at least once (`systemctl status ohlryn-reference.timer` and
`journalctl -u ohlryn-reference.service` on the server), and only then remove
the old crontab entry -- leaving both in place at once means the same
refresh can run twice at once.

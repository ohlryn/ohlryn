# Ohlryn Operator Console

The screen a live bot serves. An operator watches a run here and acts on it:
the read routes below are one half, `POST /api/v1/commands` is the other.

One console observes several isolated bots, each registered by its own URL, and
reads the routes a bot hosts from inside its own run — there is no second process
and no file in between.

## Local development

```bash
cd apps/console
npm install
npm run dev
```

Then register one connection per bot. A connection is a display name, a server
base URL, and the bot's Basic credentials.

## Design preview

With the Vite development server running, open `/design-preview.html`. Select
a screen and a state to inspect it with synthetic data. The screen links cover
the dashboard, connection list, bot detail and its chart and order tabs,
performance, capital, strategy, universe, logs, and manual trading.

The preview renders the same screen components as the console. Its fixtures
live in `src/preview/`, and controls use page-local sample data and mock
actions. Reloading resets those changes. You can link to a particular case
using `?screen=bot&state=loading`. The preview entry is served by Vite in
development and is excluded from the production build.

## What a bot has to serve

The endpoint is hosted by the live run itself, so each bot serves its own. A
deploy manifest is what turns these routes on, and the engine assembles the rest:

```jsonc
// ohlryn-deploy.jsonc
"bots": {
  "bot-a": {
    "config": "strategy-run.jsonc",
    "live": "live-a.jsonc",
    "serving": {
      "port": 8010,
      "allow_origins": ["http://127.0.0.1:5173"],
      "auth": { "username_env": "WEB_USERNAME", "password_env": "WEB_PASSWORD" }
    }
  }
}
```

```bash
ohlryn live run --deploy ohlryn-deploy.jsonc --bot bot-a
```

Use a different port and runtime directory for every bot; the manifest refuses a
collision on either. The endpoint lives and dies with the run: it starts once the
runtime directory is held and is taken down before it is released, so it can
never answer for a runtime this process does not own.

A host that assembles its own application instead calls `create_app` directly and
attaches the result — the manifest is the supported path, not the only one. See
[Deploying a bot](../../docs/guide/deploying.md) for the whole walkthrough.

## Reaching bots that are not on this machine

A bot binds its console port on the private network, and this console runs on the
machine you are sitting at. Register the bot's address directly:

```bash
npm run dev -- --host 127.0.0.1 --port 5173
```

| Connection name | Server base URL | Credentials |
|---|---|---|
| `Bot A` | `http://10.0.1.20:8010` | that bot's `WEB_USERNAME` / `WEB_PASSWORD` |
| `Bot B` | `http://10.0.1.20:8011` | that bot's `WEB_USERNAME` / `WEB_PASSWORD` |

Two things have to agree for this to work. The bot must bind an address this
machine can reach rather than loopback only, and it must name **this console's
origin** — `http://127.0.0.1:5173` — in its allowed origins. That origin is the
browser page's, not the bot's: they are different hosts, so every read is a
cross-origin request the bot has to have opted into. Wildcards, credentials,
paths, queries and fragments are rejected.

A connection stores the bot's **host**, not any API path, so the paths these
routes answer on can be renamed without touching what a browser has saved.

This carries the Basic credentials over plain HTTP, so it belongs on a private
network you trust and not on one you share. An SSH tunnel
(`ssh -N -L 18010:127.0.0.1:8010 operator@bot-server`, then register
`http://127.0.0.1:18010`) keeps the port off the network entirely, and a reviewed
HTTPS reverse proxy fronting the bot lets you register the HTTPS URL instead.
Either changes only which address goes in the table above. TLS termination,
firewall rules and network topology stay operator-owned and are not decided by
this repository.

## Where the credentials live

Connections are persisted under the `bot-connections` key in the browser's
**localStorage**, credentials included and in the clear. They survive closing the
browser, which is what makes the console convenient to reopen and also what
makes a shared or unlocked machine a real exposure. Remove a connection to
remove its credentials.

These are the bot's operator credentials — the pair that authorizes
`POST /api/v1/commands` as well as reads. They are not exchange API keys, and
exchange credentials never enter the browser.

## Verification

```bash
npm run check     # lint, tests, build
```

Or individually:

```bash
npm run lint
npm run test:run
npm run build
```

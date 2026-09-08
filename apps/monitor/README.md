# Ohlryn Monitor

Local-first, read-only React client for the Ohlryn v1 observation API. It ports the
app shell and supported interaction patterns from vector `web_ui` while keeping
the transport boundary limited to registered runtime read models and WebSocket
updates.

The UI deliberately keeps Vector's `Dashboard -> /bots/:connectionId ->
/bot/:connectionId/:pair` route shape, compact process list, bot-card grid, and
BotDetail sidebar/tab workspace. Ohlryn-specific behavior stays behind the
observation adapter and appears as safety, availability, and connection-state
projections inside that shared shell rather than as a separate page design.

## Local development

```bash
cd apps/monitor
npm install
npm run dev
```

Open `http://127.0.0.1:5173`. Each URL identifies one isolated bot endpoint. The
connection manager stores only a display name and server base URL in browser
local storage. The separate monitor access token is kept in browser
`sessionStorage`: it survives refresh but is removed when that browser session
ends. It is never placed in the connection document, URL, or application log.
Exchange credentials and account IDs are not accepted. New connections default
to the monitor origin, which lets the local Vite server proxy the versioned REST
and WebSocket paths to the loopback observation server on
`http://127.0.0.1:8000`.

## Monitor remote bots like Vector web UI

Vector's operator flow is preserved: run this React client locally, register one
URL per bot, and use the dashboard to observe all registered endpoints. Ohlryn
uses a monitor-only token instead of Vector's username/password and requires the
browser origin to be explicitly allowed.

The safest immediately usable path does not expose a bot port. On each bot
server, install the server extra and run one observation server beside each live
bot. The runtime directory is the directory declared by that bot's live config:

```bash
uv sync --extra live --extra server
export OHLRYN_MONITOR_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
uv run python -m ohlryn.server \
  --runtime redacted_7a6a475244eadee5=/absolute/path/to/redacted_7a6a475244eadee5-runtime \
  --host 127.0.0.1 --port 8010 \
  --auth-token-env OHLRYN_MONITOR_TOKEN \
  --allow-origin http://127.0.0.1:5173
```

Use a different port and runtime directory for every bot. Keep those observation
processes under the same process supervisor that keeps the live bots running;
the observer is read-only and may restart without stopping the bot.

Forward the bot ports over SSH from the machine running `web_ui`. One SSH
connection can forward several bots from the same server:

```bash
ssh -N \
  -L 18010:127.0.0.1:8010 \
  -L 18011:127.0.0.1:8011 \
  operator@bot-server
```

Start the UI on a fixed origin:

```bash
cd apps/monitor
npm install
npm run dev -- --host 127.0.0.1 --port 5173
```

Open `http://127.0.0.1:5173`, then add, for example:

| Connection name | Server base URL | Monitor access token |
|---|---|---|
| `Binance Sub` | `http://127.0.0.1:18010` | value of the bot server's `OHLRYN_MONITOR_TOKEN` |
| `Bybit Adjust` | `http://127.0.0.1:18011` | value of the bot server's `OHLRYN_MONITOR_TOKEN` |

The two connections remain independent and appear together on the dashboard.
The token survives a refresh in `sessionStorage`, but closing the browser session
removes it.

If a reviewed HTTPS reverse proxy already fronts a bot endpoint, register that
HTTPS URL directly and pass the UI's exact origin to `--allow-origin`. Repeat the
flag for each trusted UI origin. Wildcards, credentials, paths, queries, and
fragments are rejected. Plain remote HTTP would expose the monitor token in
transit; do not use it outside a loopback tunnel. TLS termination, firewall
rules, and production deployment remain operator-owned and are not changed by
this repository.

For a fixture-only visual review without a running Ohlryn server, open
`http://127.0.0.1:5173/?demo=1` in development mode. The demo uses the published
public v1 fixture and performs no network or production access.

For an API-only local runtime check, start the loopback-only observation server
in another terminal:

```bash
uv run python -m ohlryn.server \
  --runtime canary=/absolute/path/to/runtime \
  --host 127.0.0.1 --port 8000
```

Then add a connection with the prefilled monitor URL. `canary` remains the
server-owned identity returned in snapshots; it is not browser connection
input. The loopback bind may run without monitor authentication for local
development. To exercise the authenticated path, place a random token in an
environment variable and name that variable at server startup. Tokens must
contain 32-256 URL-safe ASCII characters:

```bash
export OHLRYN_MONITOR_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
uv run python -m ohlryn.server \
  --runtime canary=/absolute/path/to/runtime \
  --host 127.0.0.1 --port 8000 \
  --auth-token-env OHLRYN_MONITOR_TOKEN
```

Enter the value of `OHLRYN_MONITOR_TOKEN` in the connection manager. This token
authenticates the monitor only; it is not an exchange API key. REST uses a Bearer
header, and WebSocket uses the versioned `ohlryn.monitor.v1` plus encoded auth
subprotocol. The repo-local Vite dev/preview server proxies only `/api`
HTTP and WebSocket traffic. To use a different loopback API port, set the
server-side-only target when starting Vite:

```bash
OHLRYN_MONITOR_API_TARGET=http://127.0.0.1:8010 npm run dev
```

This local proxy does not expose the server or define a production deployment
topology. A non-loopback server bind refuses to start without
`--auth-token-env`, but the shared token is not a substitute for TLS. A client
that directly reads another origin must be named with `--allow-origin`; a
production browser client still needs reviewed TLS termination.

The live runner publishes `monitor.json` beside its existing observation,
event, and trade artifacts. It contains only selected account totals, bounded
closed candles/current prices, public strategy metadata, and explicitly
observed cash-flow rows. It never contains credentials, account IDs, private
strategy parameters, source, or raw venue payloads.

## Verification

```bash
npm run test:run
npm run lint
npm run build
npm run audit:read-only
```

The production client issues only endpoint-local `GET` requests for `snapshot`,
`market`, `performance`, and `diagnostics`, and connects to `/api/v1/ws`. One
observation server process accepts exactly one `--runtime ID=PATH`, so its URL
identifies one bot. The server can require one environment-backed shared token
across those REST and WebSocket reads. Explicitly allowlisted UI origins receive
GET-only CORS and WebSocket access; wildcard origins are not accepted. Hosting
topology, reverse proxying, TLS, public exposure, and static serving are not
changed here. The Vite proxy is a loopback development/preview seam only; a
production browser deployment must provide separately reviewed TLS and routing.

The full source-by-source disposition is in [PORTING_MANIFEST.md](PORTING_MANIFEST.md).

## Importing an existing Vector live database

Inspect first; this writes nothing:

```bash
uv run python scripts/migrate_vector_live_db.py /path/to/vector.db \
  --output /path/to/new-ohlryn.db --dry-run
```

Stop the Vector process that owns the database and ensure SQLite has
checkpointed/removed any non-empty `-wal` or `-journal` sidecar first. Migration
refuses an active sidecar because a one-file backup could otherwise omit live
transactions. It requires both a new output and a new backup path. The source
is opened read-only, the backup SHA-256 is verified, the source digest is
checked again before publish, and the converted temporary database is accepted
by Ohlryn's own reader before it is atomically published:

```bash
uv run python scripts/migrate_vector_live_db.py /path/to/vector.db \
  --backup /path/to/vector.before-ohlryn.db \
  --output /path/to/new-ohlryn.db
```

Run this once per bot/account database. A database may contain multiple
strategies; their `strategy_id`, trades, orders, latest strategy state, internal
`custom_data`, and public-safe cost attribution move together. Re-running the
same source/output pair verifies and reuses the recorded source digest; a
different or unrelated existing output is never overwritten.

---
title: "Chart tools"
section: "Live operations"
purpose: "Chart lookups run independently of order commands."
---

# Manual chart tools

Manual keeps chart reads separate from order commands. The optional authenticated
console endpoints are:

- `GET /api/v1/console/manual/chart/capabilities?instrument=…`
- `GET /api/v1/console/manual/chart/candles?instrument=…&timeframe=…&limit=300&before=…`
- `GET /api/v1/console/manual/chart/indicators?instrument=…&timeframe=…&start=…&end=…&specs=…`

Times are UTC seconds; `before` is exclusive. `has_more: false` means a confirmed
venue boundary. `null` means unknown, including a session gap; three empty pages
pause automatic loading and expose Retry. A failed request retains its cursor.
The legacy recent-candle endpoint is unchanged. A 404 capability endpoint keeps
that chart working and labels the additional features unavailable.

The catalog includes all 102 public `ohlryn.indicators` functions. Parameters use
canonical annotations and defaults, allowlisted enums and individual numeric
constraints. Fibonacci/Pascal weighted means have smaller maximum lengths because
the canonical floating-point weights overflow above those limits. Settings are
local to connection + instrument, independent of strategy configuration.

Each calculation uses at most 5,000 output candles + 5,000 preceding seed candles,
10 venue pages, 10 instances and 100 outputs. `calculation_origin` identifies the
actual seed start; insufficient seed and null/warming columns are explicit.
Recursive and cumulative values can change when that origin changes. Recalculation
replaces an entire revision; it never joins old and new indicator values.
Heikin Ashi uses its own candle series; selecting only some OHLC outputs displays
those canonical values as lines. Order prices, chips and mark coordinates
continue to use actual price candles in the main pane.

Reads share a 64-key / 64MiB cache (retained Python object sizes), with a 2s TTL
for current bars and 60s for closed pages. Venue reads are limited to two at once,
calculation to one worker, and pending shared requests to 16. The calculation
scratch + output estimate is capped at 256MiB; larger requests return an explicit
budget error. A 15s budget is checked between canonical function calls. Running
Python threads cannot be forcibly killed, so cancellation stops future pages,
discards results and holds the calculation slot until the bounded worker exits.
These are application budgets, not a process RSS or hard wall-clock guarantee.

## Order and fill provenance

Binance external user orders (ordinary LIMIT/MARKET and algo TP/SL) are tracked as
Manual activity without being adopted by the execution coordinator. Strategy
identities and venue liquidations/ADL keep their separate owners. Actual trade
IDs drive fills, including partials and round trips with zero net change;
position residuals alone never create fills.

Manual API order/fill metadata distinguishes `manual_tab`, `venue_external`,
`venue_system` and legacy `unknown`. Holdings expose all their `origins`; mixed
sources remain visible. A subsequent Manual-tab cancellation records its route,
time and result separately from the original source. Chart fill details and
Position History retain per-fill source. Missing fees are unconfirmed, not zero.

The activity snapshot contains up to 200 recently updated order observations;
the durable ledger retains their executions. Collection uses configured, saved,
currently observed and streamed instruments. Binance retention and complete
parent/identity evidence bound backfill. Collection progress is separate from
attribution: a fully journaled read advances `read_cursor`, while unresolved
fills remain pending and their order IDs are explicitly refreshed. This does not promise recovery of every
historical account trade or change the entry hold for conflicting account exits.

Binance background history uses time-only `allOrders`/`allAlgoOrders` requests;
ID-plus-time queries were refused with `-1106` on the managed account. Full
1000-row windows are bisected with inclusive, non-overlapping millisecond bounds
until every leaf is below the cap. A saturated single millisecond stays incomplete.
This partitioning is our collector policy, not a Binance pagination guarantee.
The [official REST contract](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/trade)
documents the history endpoints, their weights, retention and query windows;
`userTrades` continues to use mutually exclusive time and `fromId` modes.

Each audit shares a background allowance across symbols: 200 reserved weight,
40 attempts and 2 seconds of cumulative request waiting. The durable minute
allowance is 10% of the venue's advertised minute limit (240 weight with the
2400 fallback). History also yields when observed IP usage plus its reservation
would exceed 60% of that limit. IP limits are shared with other clients; this
headroom check cannot reserve capacity on their behalf. Ordinary/algo/fill
requests conservatively reserve 5 each, including failed/replayed attempts;
clock recovery reserves 1. Budget or priority contention yields without sleeping
or completing the cursor, and symbol order rotates between audits.

Frozen query bounds, successful pages and parent identities survive process
restart in the existing SQLite KV store. Replay pages are deleted only after
all collected facts are journaled. Parent identities remain available to later
reads, including an empty completed baseline, so restart does not repeat the
initial 90-day parent scan. Validation refusals `-1106`, `-1102`, `-1130` retain
progress and impose a durable 15-minute retry cooldown. Deferred collection
remains visible as `history_deferred:<reason>`; initial backfill may take several
audits under these budgets.
Incomplete cumulative fills invalidate only the affected order's fill pages for
another bounded read. Malformed successful payloads discard replay pages and
cool down for one minute. A cached incomplete response cannot permanently block
healing when later venue evidence becomes complete.

## Local verification without a venue or account

Run a separate read-only fixture backend:

```sh
PYTHONPATH=. .venv/bin/python scripts/manual_chart_mock.py --port 19001
npm --prefix apps/console run dev -- --host 127.0.0.1 --port 15173 --strictPort
```

Connect the console at `http://127.0.0.1:15173` to
`http://127.0.0.1:19001`, without credentials. The backend generates deterministic
candles, calls the canonical Python calculation service, refuses all writes and
exposes write-attempt/history/calculation counts at `GET /metrics`. Its CORS
allowlist is limited to that console origin. Do not load a live console login
state into this verification session.

Contract references checked 2026-10-21:
[Lightweight Charts 5.2 panes](https://tradingview.github.io/lightweight-charts/docs/panes),
[Bybit V5 Kline](https://bybit-exchange.github.io/docs/v5/market/kline),
[Binance official connector Kline parameters](https://github.com/binance/binance-futures-connector-python/blob/main/binance/um_futures/market.py),
[KIS official minute chart example](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/overseas_stock/inquire_time_itemchartprice/inquire_time_itemchartprice.py).

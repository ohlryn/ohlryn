---
title: "Choose a data source"
section: "Research"
purpose: "Check the available sources and inputs for your market."
---

# Data sources

This page covers each source Ohlryn reads data from: what it provides, how to connect it, and
how to use it from a strategy. The storage rules they share -- one layer per source, the one view
a run reads, adjustment rebuilt from corporate actions -- are in
[Preparing data](data.md#storage-by-source-and-the-one-view-a-run-reads). The exact
acquisition rules are in the [acquisition contract](../market-data-acquisition.md).

| Source | What it provides | Key | How it is fetched | Where it writes |
|---|---|---|---|---|
| [Exchanges](#exchanges) (`binance`, `bybit`, `okx`, `hyperliquid`) | crypto candles, funding, OI, taker volume | none | `ohlryn download --source <venue>` | `{venue}/...feather` |
| [EODHD](#eodhd) | US equity daily bars, splits, dividends | `EODHD_API_KEY` | `ohlryn download --source eodhd` | `eodhd/us/{1d,splits,dividends}/` |
| [Massive](#massive) | US equity dividends and splits; minute, hour and daily bars on request | `MASSIVE_API_KEY` | `ohlryn download --source massive` | `massive/us/{tf,splits,dividends}/` |
| [FRED](#fred) | published macro series (unemployment, yield spreads, ...) | `FRED_API_KEY` | `ohlryn download --source fred`, or a strategy's `macro` declaration | `fred/macro/` |
| [KIS](#kis) | the recent US sessions and dividends a KIS bot receives | the bot's KIS keys | the bot's reference refresh only | `kis/us/{1d,dividends}/` |

## Which source to use

- **A long daily history for a backtest:** EODHD. A paid plan holds decades; the free plan
  holds one year.
- **Minute or hour bars:** Massive. The free plan holds two years. EODHD minute bars are not
  supported.
- **Dividends:** either. Both state the amount actually paid per share at the time, before any
  later split. Massive's free plan covers dividends and splits for the whole history.
- **Macro series:** FRED.
- **A KIS bot's latest sessions:** nothing to choose. The bot's KIS layer fills the sessions
  the main source has not published yet.

A common setup takes daily bars and corporate actions from EODHD and minute bars from Massive:

```jsonc
"data": {
  "exchange": "us",
  "sources": {"bars": {"1d": "eodhd", "1m": "massive"}, "splits": "eodhd", "dividends": "eodhd"}
}
```

## Setting up keys

Every keyed source reads one fixed variable: `EODHD_API_KEY`, `MASSIVE_API_KEY` or
`FRED_API_KEY`. A config never names a key, and no flag takes one. Ohlryn looks in two places,
in this order:

1. the process environment;
2. `~/.config/ohlryn/.env` (`$XDG_CONFIG_HOME/ohlryn/.env`), one `KEY=VALUE` per line.

```bash
mkdir -p ~/.config/ohlryn
cat >> ~/.config/ohlryn/.env <<'EOF'
EODHD_API_KEY=...
MASSIVE_API_KEY=...
FRED_API_KEY=...
EOF
chmod 600 ~/.config/ohlryn/.env
```

The file is refused when anyone but its owner can read it:

```
download error: ~/.config/ohlryn/.env can be read by other users; restrict it with: chmod 600 ~/.config/ohlryn/.env
```

A missing key stops the command before any request, and the error names the variable and the
file looked in, never a value:

```
download error: eodhd needs EODHD_API_KEY; set it in the environment or add EODHD_API_KEY=... to ~/.config/ohlryn/.env (mode 600)
```

`ohlryn doctor --config <config>` says, for each source the config declares, whether the key was
found and where:

```
  key     eodhd: EODHD_API_KEY from environment
  key     massive: MASSIVE_API_KEY not found (downloads need it)
```

On a server, the key goes in the bot's environment file under the same name
([Deploying](deploying.md)); the deploy check reports a declared source whose key is missing.
Keys never appear in output, errors, request URLs or the HTTP client's log.

## EODHD

[EODHD](https://eodhd.com) provides US equity daily bars, splits and dividends.

**Plan.** As of 2026-10, the free plan allows 20 requests a day and one year of history. The EOD
Historical Data plan allows 100,000 a day and 30+ years. One symbol takes three requests (bars,
splits, dividends), so the free plan refreshes about six symbols a day. Get a key from your
account page after signing up.

**Download.**

```bash
ohlryn download --source eodhd --pair SPY AAPL --data ./data
ohlryn download --source eodhd --pair SPY --full --data ./data
```

- The first run fetches the whole history. Later runs fetch again from the last five stored
  sessions; the vendor's answer for those sessions replaces what was stored, and every restated
  session is reported.
- Splits and dividends are fetched whole on every run, because that is the only way a correction
  to an old event is seen. An event stated differently from its stored version is kept as a new
  version with the moment it was observed. When an event changed before the sessions a refresh
  asked for, the whole history is fetched and checked again.
- `--full` takes the whole history again as the history. Use it after a vendor correction you
  want to apply in full.
- `--start`, `--end` and `--timeframe` are refused: EODHD refreshes the whole stored history.

Each symbol reports one line:

```
eodhd: 2 symbols into ./data (key from environment)
  eodhd SPY: 8495 bars 1993-01-29..2026-10-14, 0 split and 135 dividend versions, adjustment checked on 8495 rows (largest gap 0.0011%)
```

**What is checked.** `adjusted_close` is rebuilt from the splits and dividends and compared with
EODHD's own adjusted close on every bar. Beyond EODHD's four-decimal rounding, the two may
differ by at most 0.05%. A larger gap means a split or dividend is missing or wrong, and nothing
is written for that symbol:

```
eodhd SPY: failed -- the adjustment rebuilt from the splits and dividends differs from the vendor's adjusted close by 0.4100% (allowed 0.0500%, on 2020-08-31); a split or dividend is missing or wrong, so nothing is written
```

A symbol's three files are written together or not at all. The command exits `0` when every
symbol was written, `1` when some were and `2` when none was. A failed symbol's stored files are
left exactly as they were.

**Kept as stated.** Prices are as traded. EODHD's volume is already restated for later splits,
and is kept that way. A dividend with no amount is left out and reported. A bar with one price
and no volume is reported, not repaired.

## Massive

[Massive](https://massive.com) provides US equity dividends and splits, and bars of any minute,
hour or daily timeframe on request.

**Plan.** As of 2026-10, the free Basic plan allows five requests a minute, two years of history
and end-of-day data; it includes minute bars and corporate actions. Paid plans hold more history.
Ohlryn keeps to five requests a minute whatever the plan.

**Dividends and splits.**

```bash
ohlryn download --source massive --pair SPY --data ./data
```

Both are fetched whole on every run. `cash_amount` -- the amount paid per share then, before
later splits -- is kept as the amount. The payment type is kept as the kind (`recurring` is
filed as `regular`). Massive sometimes restates a payment's type; the old version is then
withdrawn and the new one stands. A symbol for which both endpoints answer nothing is checked
against Massive's ticker list, so an unknown symbol is refused rather than written as one that
never paid.

**Bars.**

```bash
ohlryn download --source massive --pair SPY --timeframe 1d 1m --start 2024-10-16 --data ./data
```

- Timeframes are minutes, hours or `1d` (`1m`, `15m`, `1h`, `1d`, ...); `2d` and `1w` are
  refused. Each run also refreshes dividends and splits.
- `--start` is needed on a plan with limited history; without it, the first run asks for
  Massive's whole history, which the free plan refuses:

  ```
  Massive refused SPY 1m bars from 2003-09-10 (HTTP 403); the plan may hold less history than that -- pass a later --start
  ```

  `--start` is accepted only with `--timeframe`. Bars stored before `--start` are kept.
- Later runs fetch again from the last five stored sessions. Only closed bars are stored.
- Daily bars carry `adjusted_close` rebuilt from the ledger. Massive's own adjusted close
  adjusts for splits only, so the split part of the factor is compared with it, and a gap
  writes nothing for that symbol.
- Minute and hour bars include pre- and post-market trading. A run reads them through its
  exchange calendar, which keeps the regular session. They are adjusted by their date's daily
  factor, so a strategy reading minute bars needs daily bars too; `download --config` plans
  them.
- Two years of one-minute bars take about 20 requests, roughly four minutes on the free plan.

## FRED

[FRED](https://fred.stlouisfed.org) publishes macro series. Its API key is free: sign up at
[fredaccount.stlouisfed.org](https://fredaccount.stlouisfed.org) and request one on the API
keys page.

**Declared by a strategy.** A strategy names the series it reads, and `download --config` and a
bot's reference refresh fetch them with `FRED_API_KEY`:

```jsonc
{"id": "income", "timeframe": "1d", "instruments": ["TQQQ"], "macro": ["FRED:UNRATE:1mo"]}
```

```python
series = self.dp.load_macro_series("FRED:UNRATE:1mo")
series.visible_through(t)   # the values public by moment t
```

**By hand.** Name the series with `--pair`, by FRED code or as `CODE:CADENCE`. A series
this engine knows (`UNRATE`, `T10Y2Y`, `T10Y3M`) states its own cadence; for any other, FRED is
asked:

```bash
ohlryn download --source fred --pair UNRATE T10Y2Y --start 2000-01-01 --data ./data
ohlryn download --source fred --pair CPIAUCSL:1mo --data ./data
```

- Without `--start`, the whole history is asked for. Later runs resume at the newest stored
  observation, which FRED may since have restated.
- `--full` honours a `--start` earlier than the stored history.
- Every series is fetched and merged before any is written. One failure writes none of them
  and exits `2`.
- `--end` and `--timeframe` are refused.

Series are written to `fred/macro/{CODE}-{cadence}.parquet` (`fred/macro/UNRATE-1mo.parquet`).
Each row carries the day the value became public (`released_date`), taken from ALFRED's release
history. Much history predates that record; such a row's `release_attested` is false, and
`visible_through` returns it only on request. The details are in the
[acquisition contract](../market-data-acquisition.md#published-macro-series-come-from-outside-every-venue).

## KIS

KIS is a broker, not a download source. A KIS bot's reference refresh writes the recent sessions
and dividends it receives into the `kis/us/1d/` and `kis/us/dividends/` layers, as traded. That
layer fills only the days the main source has not published yet, and the adjustment is rebuilt
from the main source's ledger. `kis` cannot be a main source for `download --config`. See
[US equity history a KIS bot keeps](data.md#us-equity-history-a-kis-bot-keeps).

## Exchanges

Binance, Bybit, OKX and Hyperliquid are read through their public endpoints with no key.
Choose the market with the pair (`BTC/USDT` spot, `BTC/USDT:USDT` future) and the exchange with
`--source`:

```bash
ohlryn download --source binance --pair BTC/USDT:USDT --timeframe 1h --start 2024-01-01 --data ./data
```

Resuming, exit codes, parallel jobs and non-price series are in [Preparing data](data.md).

## Putting it together

A stock strategy declares its sources and inputs once. One command then fetches them all:

```jsonc
{
  "data": {
    "exchange": "us",
    "sources": {"bars": "eodhd", "splits": "eodhd", "dividends": "massive"}
  },
  "strategies": [
    {"id": "income", "timeframe": "1d", "instruments": ["TQQQ", "IEF"],
     "dividends": ["SPY"], "macro": ["FRED:UNRATE:1mo"]}
  ]
}
```

```bash
ohlryn doctor --config configs/income.json        # every declared source has a key
ohlryn download --config configs/income.json      # bars, corporate actions, macro
ohlryn backtest --config configs/income.json
```

- `download --config` reads and checks everything before writing anything. One failure writes
  nothing and exits `2`, so a strategy's inputs are never half refreshed.
- The run manifest records, under `input_sources`, which source each row came from and the
  digest of each file read ([What a run records](data.md#what-a-run-records)).
- A bot with this config refreshes the same inputs on its reference refresh, with the keys in
  its environment file.

A config without `data.sources` reads the older `stocks/us/...` files exactly as before. To move
an existing data root onto source layers, see
[Moving existing data over](data.md#moving-existing-data-over).

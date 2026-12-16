---
title: "Store and load data"
section: "Research"
open_sections: 1
guide_step: data
---

# Find market data files {#preparing-data}

The first backtest reads this daily candle file for `DEMO/USDT`.

## Find the synthetic candle file

```text
examples/guide-walkthrough/data/
└── demo-venue/
    └── DEMO_USDT-1d.feather
```

<details class="opt" markdown="1">
<summary>Check the file from your terminal</summary>

```bash
python -c "from pathlib import Path; print(Path('examples/guide-walkthrough/data/demo-venue/DEMO_USDT-1d.feather').is_file())"
```

Run this from the repository directory and look for `True`.

</details>

| Check | Example |
|---|---|
| Data directory | `examples/guide-walkthrough/data` |
| Exchange | `demo-venue` |
| Instrument · interval | `DEMO/USDT` · `1d` |

If the check fails, start in the repository directory. See the next section for default storage paths and filename rules.

[Download market data →](market-data.md)
{ .guide-next }

## Storage paths and filenames

Ohlryn keeps market data under the selected storage root. A project with
`[paths].root` reads `<root>/data` unless it declares `[paths].data`; older
local workflows default to `~/.local/share/ohlryn/data`, and servers to
`/var/lib/ohlryn/data`. The absolute `OHLRYN_ROOT` environment variable
overrides the root, while `--data` overrides data for one command. Use one
file per instrument and timeframe: **feather for crypto, parquet for equities**. Readers prefer
a parquet copy wherever one exists, and sources such as equity vendors keep their own
directories ([Storage by source](#storage-by-source-and-the-one-view-a-run-reads)).

The full local directory map is in [Project paths](project-layout.md#project-paths).
The current server layout derives `runtime/`, `reference/`, and shared `data/`
from its server root. Config files remain authored inputs outside these
generated directories.

Ohlryn uses the file path to identify the data. The rows alone do not identify
the instrument. The path combines `data.exchange`, the registered instrument ID,
and the strategy's timeframe:

| Instrument | Path under the data root |
|---|---|
| spot `DEMO/USDT` | `demo-venue/DEMO_USDT-1d.feather` |
| perpetual `DEMOPERP/USDT:USDT` | `demo-venue/futures/DEMOPERP_USDT_USDT-1d-futures.feather` |
| equity `AAPL` | `stocks/{exchange}/1d/AAPL.parquet` |

Replace `/` and `:` in instrument IDs with `_` when forming filenames.
Ohlryn opens only files that match declared instruments. It does not discover
instruments from other files in the folder.

## Where the data comes from

Use `ohlryn download` to save public exchange candles in the required folders.
No format conversion is needed afterward:

```bash
ohlryn download --pair BTC/USDT:USDT --timeframe 1h --start 2024-01-01 --data ./data
```

The [standard installation](installation.md) includes download dependencies.

Choose the market with the pair: `BTC/USDT` means spot and `BTC/USDT:USDT`
means a USD-margined future. Choose the exchange with `--source`: `binance`,
`bybit`, `okx`, or `hyperliquid`. Use that exchange's folder name in your run
config. The download uses public endpoints and does not read, require, or
accept an API key.

US equities are downloaded with `--source eodhd --pair SPY`. That source needs a
key, read from `EODHD_API_KEY` in the environment or `~/.config/ohlryn/.env`, and
writes raw daily bars, splits and dividends to
[its own layer](#storage-by-source-and-the-one-view-a-run-reads). See
[Market data acquisition](../market-data-acquisition.md). Getting each source's key, its plan
limits, its commands and what to do when a check fails are in [Data sources](data-sources.md).

Check these points before relying on the downloaded data:

- **Use a complete Ohlryn install.** The HTTP client is included by default.
  If it is missing, the download reports the dependency and asks you to repair
  or reinstall Ohlryn with your package manager.
- **You can resume a download.** Running it again starts from the last stored
  candle and merges new data with existing data.
- **Check the exit code for completeness.** `0` means all requested intervals
  are present. `1` means files were saved but gaps remain. `2` means no usable
  data arrived. Gaps are reported; Ohlryn does not invent missing candles.

## Parallel jobs and progress

`--jobs` controls concurrent download jobs (default: **4**). A candle job is
one pair/timeframe/window; funding and instrument metadata are counted as
separate stages. All config batches share one plan. Exact duplicates are
merged, and jobs targeting the same file run one at a time. An omitted end
resolves to one UTC instant for the whole plan.

`--concurrency` keeps its existing meaning: archive files fetched at once
**per Binance job** (default: **8**). It does not set the number of pair jobs.
For example, `--jobs 2 --concurrency 3` allows two jobs, each fetching up to
three archive files. REST request limits are shared within the process.

On a TTY, a temporary Rich screen shows completed/total jobs, active
pair/timeframe, elapsed time, the latest outcome, and network, retry or request
budget waits. Narrow panes and resize use the actual terminal cell width;
there is no invented per-page percentage. Worker logs use one terminal writer.
The temporary screen is restored on completion or cancellation, followed by
the result lines and one final summary. Non-TTY output uses flushed,
append-only planning/start/wait/completion/error messages without cursor codes.

Ctrl+C stops new jobs, retries and budget waits, checks cancellation between
response chunks, closes clients and returns **130**. An in-flight socket read
keeps the existing transport timeout; an atomic file write already started is
allowed to finish. Other job failures preserve the existing 0/1/2 completeness
codes and do not discard successful jobs.

## What else it records

The download also saves order rules in `{venue}/{instrument}-instrument.jsonl`:
price and quantity increments, minimums, and settlement currency where the
exchange publishes it. You do not need to enter these in the config.

Read the metadata with these limits in mind:

- **The timestamp says when Ohlryn first saw the content.** It does not say
  when the exchange introduced the rule. Do not apply it to earlier candles.
  Backtests do not apply these metadata rules yet.
- **Unchanged rules add no new line.** Changed rules are appended; earlier
  records are kept.
- **Missing values are not zero.** Binance spot publishes no settlement
  currency, and none of the supported markets publishes a contract multiplier.
  Each absent value includes a reason.

Metadata is collected for `binance` and `bybit`. Other sources report that it
is unsupported and continue. The pass costs one request per pair; use
`--no-instrument-metadata` to skip it. If a pair's metadata cannot be read,
the command exits `1`, still saves the candles, and names the pair on stderr.
See [Market data acquisition](../market-data-acquisition.md) for source-specific rules.

You can also write your own feather files with pandas. Use the paths above and
the columns below. `examples/guide-walkthrough/make_data.py` shows how. Its
prices are synthetic, but real data is saved the same way.

## Columns

Include timezone-aware `date`, plus `open`, `high`, `low`, `close`, and `volume`.
Other columns are ignored. The walkthrough writes them like this:

```python
pd.DataFrame({
    "date": pd.date_range("2026-01-01", periods=180, freq="1D", tz="UTC"),
    "open": opens, "high": highs, "low": lows, "close": closes, "volume": volumes,
}).to_feather(path)
```

Equity files may also include `adjusted_close`. When present, Ohlryn adjusts
OHLC prices for splits and dividends.

## Storage by source, and the one view a run reads

Data that several sources state -- US equities above all -- is stored **per source**.
No source overwrites another's values, so what remains is where each value came from
and what the other sources said about the same day. Paths start with the source's name,
the same rule as crypto paths, which start with the venue.

| Data | Path under the data root |
|---|---|
| Raw daily bars (OHLCV) | `{source}/us/1d/{SYMBOL}.parquet` -- e.g. `eodhd/us/1d/SPY.parquet` |
| Splits | `{source}/us/splits/{SYMBOL}.parquet` |
| Cash dividends | `{source}/us/dividends/{SYMBOL}.parquet` -- e.g. `massive/us/dividends/SPY.parquet` |
| Macro series | `{source}/macro/{CODE}-{cadence}.parquet` -- e.g. `fred/macro/UNRATE-1mo.parquet` |

A source is a lowercase directory name (`eodhd`, `kis`, `massive`, `fred`, ...); `stocks`
and `macro` are reserved. The older `stocks/us/...` layout is still read, as the
**unlabeled layer** (`unlabeled`). A macro series whose source directory has no file is
read from the older path (`macro/FRED_UNRATE-1mo.feather`).

### Main source, and filling the days it lacks

`data.sources` in the run config names a **main source** per kind -- `bars`, `splits`,
`dividends`. Under `symbols` a symbol can name its own main source; a symbol's own entry
wins over the default. Bars may name one per timeframe --
`"bars": {"1d": "eodhd", "1m": "massive"}` reads the long daily history from EODHD and the
minute bars from Massive -- and a timeframe the mapping leaves out takes the default's.

```jsonc
"data": {
  "exchange": "us",
  "sources": {
    "bars": "eodhd", "splits": "eodhd", "dividends": "massive",
    "symbols": {"SPY": {"dividends": "eodhd"}}
  }
}
```

A backtest reads one view per symbol. The main source's rows govern, and only the dates
it lacks are filled from the other sources: the remaining sources in name order, the
unlabeled layer last. A recent session a KIS bot received before EODHD published it, for
example, comes from the `kis` layer and nothing else does. Every row of the view says which
source it came from. When the main source has no file for the symbol, a warning is logged
and the view is read from the other layers.

Where a filling source also holds a date the view already took, the two are compared:
closes more than 0.2% apart are reported (for dividends, the amounts; for splits, the
ratios). Differences are reported, never quietly reconciled; the view keeps the earlier
layer's value.

A run without `data.sources` reads the single `stocks/{exchange}/{tf}/{SYMBOL}.parquet`
file exactly as before, and its dividends from `stocks/{exchange}/dividends/{SYMBOL}.parquet`
alone. A source directory another run downloaded into the same data root is not its input.

### Adjustment is rebuilt from corporate actions

The record of truth is the raw prices and the corporate-action ledger (splits and
dividends). `adjusted_close` is a derived value, rebuilt over the whole merged view on
every read:

```
f(t) = Π(1 / split ratio | split ex-date > t) × Π(1 − dividend / previous close | ex-date > t)
```

The previous close is the raw close of the last bar before the ex-date, so an ex-date on a
closed day still applies. A dividend with no amount yet (`pending`), or one before the first
bar, adjusts nothing. Because no source's adjusted column is continued, appending a recent
session can never leave a step in the factor at the point it was appended.

The ledger is used when the main sources of `splits` and `dividends` **both** hold a file
for the symbol. With neither, the bars' own stored `adjusted_close` is used as before. With
only one, the read is refused: half a ledger adjusts for the splits and silently not for the
dividends. A read is also refused when there is no ledger and only some rows carry an
`adjusted_close`, since adjusted and raw prices would share one column. Bars shorter than a
day take the factor of their date's daily bar.

A live run's candle store reads the same layered view **as traded**. The bars the venue
appends after it are as traded too, so no step appears when an ex-date passes while the run
is up -- the same basis the single-file live store always had. The adjustment is the
backtest's and the reference's; an indicator computed on adjusted prices is therefore not
guaranteed to agree exactly between live and backtest.

### What a run records

A run that names `data.sources` records what it read under `input_sources` in its run
manifest, keyed by `SYMBOL:segment` (`AAPL:1d`, `SPY:dividends`): per layer the source, the
path, the file's sha256 and the rows it contributed to the view; the comparisons; the
adjustment (`ledger`, `stored` or `none`) and the ledger files it used. A run that reads
dividends records a `SPY:dividends` entry even without `data.sources`; a run that does
neither writes no such key.

### When a corporate action became known

Split and dividend rows carry `observed_at`, the moment Ohlryn **first saw that value**. A
correction does not change a row; it is a new row with a later `observed_at`. A
point-in-time read takes, per event, the latest row observed by then, and a dividend
stated with an amount supersedes a `pending` announcement of the same ex-date. An event a
whole-history refresh no longer states gets a `withdrawn` row, and an event whose latest
row withdraws it is not read -- so a source that restates a dividend under another kind
does not leave it in the ledger twice. An empty answer withdraws nothing.

History fetched in bulk after the fact carries no evidence that anyone observed it earlier,
so it is not visible by default. A backtest over years of vendor history asks for it with
`include_unattested=True`: a dividend no one observed until after its ex-day has its first row
read as known from that ex-date, while a later correction is still known only once it was
observed -- the same opt-in the macro series contract uses for unattested releases.

A strategy reads the dividends of the symbols it declared in `dividends`, and no others:
those are the ones a live reference refresh keeps current. Read while the engine decides a
candle, the history holds only the rows known by that candle's moment, each with the moment it
became known in `known_at`. Read where no candle is being decided -- a whole-frame analysis
pass -- it holds every row, and `current()` is refused: name each row's moment with
`visible_through(t)`, or earlier rows would see later dividends.

```python
history = self.dp.load_dividends("SPY", include_unattested=True)
history.visible_through(t)   # each dividend as known at moment t
history.current()            # as known at the candle being decided (refused outside one)
```

### Moving existing data over

Files in the older layout are still read; nothing has to move for a run to keep working. To
move onto source layers:

1. Name `data.sources` in the strategy config, and declare `macro` where needed.
2. Run `ohlryn download --config <config> --full` to fetch the main sources' layers and the
   macro series from the start.
3. Run `ohlryn data legacy` to see what became of each older file. It reports one of four:

| Status | Meaning |
|---|---|
| `covered` | a source layer holds every date of it, so a run naming `data.sources` takes nothing from it; a run naming none still reads it as its only input |
| `shadowed` | an older-layout macro file whose series now has a file in its source directory, which current readers open instead |
| `in-use` | it still fills a date no source layer has |
| `unread` | no Ohlryn reader opens it -- another tool's companion file, or a macro file under a name no reader resolves; a strategy may still open it by path |

```sh
ohlryn data legacy --data ~/.local/share/ohlryn/data
```

The command changes nothing. Whether a file can go depends on every reader of the root --
other configs, bots built from an older engine, other tools -- which no listing of the root
can see, so removing one is left to whoever can check them. A macro file under another
naming is not converted, because that would mean inventing its release dates
(`released_date`); declare it in `macro` and fetch it again from FRED instead. A series held
only in the older FRED path is continued into its source directory's parquet by the next
refresh, after which run receipts and deploy candidates name the new file and its digest.

### Format: parquet first

New sources are written as parquet (zstd). Readers read both parquet and feather; where
the same data exists in both, parquet is read and a disagreement is reported. Existing
feather files are not converted. When an incremental update touches a feather file, the
merged result is published atomically as parquet and the feather file is then removed, so
two different statements never sit side by side. That rule applies once exchange candle
downloads write parquet; until then they write feather.

## Signal inputs: deciding on data the venue does not quote

A strategy trades what its bot's venue quotes, and every order and fill stays
there. What it decides *on* can come from another market's store: a crypto
future that tracks a fund can be rebalanced on the fund's daily closes. That
data is declared on the strategy as `signal_inputs`.

**Spot and futures.** Assign each Binance or Bybit candle input a unique ID.
A strategy can read both venues and markets together. The example uses a synthetic pair.

Named candles default to `kind: "candles"` and one required closed bar.
Set `required_history_bars` to the number of consecutive bars your strategy needs.
Use `kind: "series"` for a FRED observation. Its `cadence` describes the series.
The confirmed release date determines when each value becomes visible.

```jsonc
"signal_inputs": [
  {"id": "cash", "kind": "candles", "exchange": "bybit", "market_type": "spot",
   "symbol": "EXAMPLE/USDT", "timeframe": "15m", "required_history_bars": 32},
  {"id": "swap", "exchange": "binance", "market_type": "futures",
   "symbol": "EXAMPLE/USDT:USDT", "timeframe": "1h", "required_history_bars": 12}
]
```

```python
bars = self.dp.signal_data.candles(["cash", "swap"])
last_cash = bars["cash"]["close"].iloc[-1]
```

The index is the UTC opening time. At decision time, `candles` raises
`SignalInputUnavailable` if the last `required_history_bars` closed bars are not consecutive.
For whole-history analysis use `self.dp.signal_data.aligned_to(frame, "swap", "15m")`
to align each row to its close. Both `download --config` and Reference refresh the
venue store. A candidate freezes the input files. A newly closed bar may be
unavailable until the next refresh.

**Read US stocks and macro series by ID.** Use unique names within a strategy.
US stocks provide regular-session daily closes. FRED provides observations with confirmed release dates.

```jsonc
"signal_inputs": [
  {"id": "fund", "exchange": "us", "source": "eodhd", "symbol": "SPY", "timeframe": "1d"},
  {"id": "bond", "exchange": "us", "source": "kis", "symbol": "TLT", "timeframe": "1d"},
  {"id": "jobs", "kind": "series", "source": "fred", "code": "UNRATE", "cadence": "1mo"}
]
```

```python
signals = self.dp.signal_data.at(decision_time)
bars = signals.candles(["fund", "bond"])
rate = signals.series("jobs")
latest_value = rate["value"].iloc[-1]
latest_release = rate["released_date"].iloc[-1]
```

Pass a UTC decision time to `at` in whole-history analysis. At a live decision the
default is the current clock, which also caps a requested future time. A series
becomes visible after its confirmed release day ends in UTC. Its observation date
may differ. An empty confirmed history raises `SignalInputUnavailable`. Check
`released_date` for the age of the last available value.

Configuration downloads and Reference use `EODHD_API_KEY` and `FRED_API_KEY`.
KIS history comes from a KIS bot refreshing the same store. For symbols it
does not trade, configure that bot's signal inputs and `data.sources`.
A different venue's bot reads the store without connecting to KIS.
The input's preferred source and the normal gap-filling rules apply.
Existing `macro` arrays still work.

**US stocks.** Session-based daily inputs continue to use tickers.

```jsonc
"signal_inputs": [
  {"kind": "candles", "exchange": "us", "source": "eodhd", "delivery": "closed",
   "timeframe": "1d", "calendar": "nyse_rth", "symbols": ["SPY", "TLT", "GLD"]}
]
```

| Field | Meaning |
|---|---|
| `kind` | `candles` for closed bars or `series` for FRED observations |
| `exchange` | The market store read, named as `data.exchange` names it: `us` |
| `source` | The input's main source. Its layer is read first and only the dates it lacks are filled from the others ([Storage by source](#storage-by-source-and-the-one-view-a-run-reads)). The run's `data.sources` does not apply to signal inputs |
| `delivery` | `closed`: values read from the store once their session has closed. `live` (streamed) is reserved and refused |
| `timeframe` | `1d`: one bar per session |
| `calendar` | `nyse_rth`: the sessions the bars are aligned to |
| `symbols` | Tickers read. A ticker appears in one entry only. They are not instruments, and a target weight on one is refused |

A backtest, candidate verification, `live doctor` and a live run read the
declaration with the same parser, so a declaration outside what is delivered is
refused with the same message in each.

**Aligned to sessions.** Sources stamp the same daily bar differently -- a
research vendor at 00:00 UTC of the session date, a broker at 00:00 New York
time -- and the source-layered view can hold both. Each bar is put on the one
session its interval overlaps, and a strategy reads frames indexed by the
session's date at 00:00 UTC with `open`, `high`, `low`, `close`, `volume` and
`raw_close`. A bar on no session (a weekend placeholder) is left out; a bar
overlapping two sessions, or two bars on one session, is refused.

**Adjusted prices, and the close as traded.** `open`, `high`, `low` and `close` are
[adjusted](#adjustment-is-rebuilt-from-corporate-actions) for every split and dividend the
store holds, those after the decision included. A ratio of two closes is so a total return,
the same whenever it is read; a close's level is not. A backtest's store holds the dividends
after its decision and a live one's does not yet, so a level computed from `close` differs
between them. Read a level -- a dividend yield, a price threshold -- from `raw_close`, the
session's close as traded.

**What a moment sees.** A closed value is known at its session's close. A read
at a decision moment sees the sessions closed by then and expects the last one
the calendar closed. When the store does not hold it, the read is refused with
`SignalInputUnavailable` rather than answered with an older session.

- A portfolio strategy reads `context.signal_data` in `compute_target`, as of
  the cycle's `data_through`. Before asking, the engine checks every declared
  symbol: when one is behind, no target is decided. A backtest logs the cycle
  as incomplete; a live run reports the reason to the operator and asks again
  at its next decision, so a refresh that lands late is picked up then. A
  re-derived live request fingerprints the signal bars it was decided on.
- Any strategy reads `self.dp.signal_data`. In a backtest's whole-history
  analysis (`calculate_indicators`, run once over every candle) it returns every
  stored session and expects none, as the candles are whole there too. To put
  the values on candles without seeing ahead, use `aligned_to`: each candle gets
  the session its close could see, and NaN where the store does not hold that
  session -- the same rows a live run computing one candle at a time gets, once
  its store holds each session.

```python
async def calculate_indicators(self, pair, dataframe):
    spy = self.dp.signal_data.aligned_to(dataframe, "SPY", self.timeframe)
    frame = dataframe.copy()
    frame["spy_close"] = spy["close"].to_numpy()
    return frame

async def compute_target(self, context):  # a PortfolioStrategy
    closes = context.signal_data.candles(["SPY", "TLT"])
    momentum = {symbol: frame["close"].iloc[-1] / frame["close"].iloc[-22] - 1
                for symbol, frame in closes.items()}
```

**Where they are read from.** The machine's data directory
(`<OHLRYN_ROOT>/data`), whatever the bot's `data.exchange`. A backtest, a
candidate or a live run whose declared symbol has no bars in any layer is
refused before it starts, and a backtest whose stored sessions end before its
window begins is refused too. Files are read again when they change, so a store
refreshed while a bot runs is seen at its next decision.

**How they are kept current.** Like the rest of a strategy's declared data, from
each input's own `source`:

- `ohlryn download --config` fetches every input's daily bars, and the splits and
  dividends that adjust them, whatever market the strategy trades -- a perpetual
  strategy's fund closes included.
- A bot's reference refresh asks that source at most once per cadence slot, and
  an hour after a failure. A KIS bot that names `data.sources` also fills a signal
  symbol of its own market from its broker, as it does a traded one. One that
  names none keeps only the symbols it trades or reads dividends of, and fails the
  refresh for any other signal symbol, naming it, since nothing would keep it.
  A bot of another venue has no broker to fill it: when the vendor goes without --
  or answers without the session a decision is owed, which is then asked again an
  hour later rather than in the next slot -- the stored sessions stand, the refresh
  says so in a warning, and a decision that needs a later session waits for it.
- The source's key (`EODHD_API_KEY`) is one `doctor`, `live doctor` and the deploy
  check ask for.

A backtest has every session from its close. A live store has it only once the
refresh lands, minutes to hours later, so a strategy that decides right after
the close -- an hourly candle ending at it, a schedule anchored on it -- waits
in live: a portfolio cycle is held (and reported as not started if the refresh
lands after the strategy's rebalance window), and `aligned_to` reads NaN on that
candle. Decide after the store is refreshed, such as at the next session's
open, and the two modes agree.

**Dividends of a signal input.** A symbol declared in both `signal_inputs` and `dividends`
has its dividends read where the input is -- its market and its source as the main one -- with
the same `self.dp.load_dividends(symbol)` and the same bound to the decision's moment, in a
backtest and a live run alike. A crypto strategy can so compute a fund's yield from the
fund's own dividends and its `raw_close`. Its other dividend symbols are read from its own market as
before, which a crypto venue does not have.

A symbol a strategy reads both as a signal input and through `data.sources` -- one it trades or
declares dividends of in the same market, or one `data.sources.symbols` names -- has to be read
from one source. Where `data.sources` names another source for its bars, splits or dividends,
the config is refused: the download would fill that source's layer while the decision read the
input's.

**What is recorded.** A run manifest records each symbol under `input_sources`
as `signal:{exchange}:{source}:{SYMBOL}:{timeframe}` (main source, layer files, sha256), and a
signal input's dividends as `signal:{exchange}:{source}:{SYMBOL}:dividends`.
A candidate freezes the same layer files with its other inputs. The declaration
is part of the release data fingerprint and of what the verified-run gate
compares, so changing it asks for a new backtest.

## US equity history a KIS bot keeps

> A KIS bot whose config names `data.sources` keeps source layers instead of what follows.
> Its reference refresh first refreshes the main sources' layers (EODHD, say) and the
> declared macro series by the same download rules, with the keys under their fixed names
> in the bot's environment file. Then it continues the KIS history raw into `kis/us/1d/` and
> its dividends into `kis/us/dividends/`. The KIS layer fills only the recent sessions the
> main source has not published yet, and the adjustment is rebuilt from the main source's
> ledger.
>
> The vendors are asked at most once per refresh slot (a day, for a daily strategy): once
> they have answered, a retry in the same slot -- KIS not having published the session yet,
> say -- does not ask them again. The exception is a refresh refused because KIS priced a
> split or dividend the stored ledger does not hold: only the vendor can state it, so it is
> asked again once an hour has passed since that refusal. Each step in KIS's adjustment --
> more than a cent and a half, or 0.01%, off the factor of the session before -- has to match
> a ledger action between that session and the one before; an action elsewhere does not
> account for it. KIS states closes to the cent, so a dividend of a cent and a half a share or
> less that no source holds is not seen this way; it is adjusted once the vendor states it.
>
> When a vendor refresh fails and the main layers already hold an earlier history, the
> refresh goes on: KIS fills the sessions after that history, adjusted by its ledger. The
> journal says `WARNING vendor refresh: ...` and the reference records it under
> `refresh.warnings`. A failed vendor is not asked again for an hour. The refresh still fails
> -- and so alerts -- where KIS priced an action the ledger lacks, where a symbol's main bar
> source holds no history yet (or the sources name none), and where that history ends more
> than five sessions before the newest one owed. The state is kept in
> `reference/<runtime-id>/<strategy-id>.vendor.json`. Declared macro series have no
> second source, so a failed one still fails the refresh. What follows is how a bot without
> `data.sources` keeps its history.

A KIS bot's reference refresh continues the research store with KIS's own data,
signed with the bot's key. Two files per symbol, both beside the research
candles:

- `stocks/us/1d/{SYMBOL}.parquet` -- the daily bars. Rows the research download
  wrote keep their prices and every column they carry; only `adjusted_close` is
  rewritten. The sessions after them are appended **as traded**
  (`source` is `kis`), never as adjusted: an adjusted series moves backwards
  every time a dividend is paid, so appending one would stitch prices adjusted
  as of different days into one column. `adjusted_close` is rebuilt on every
  refresh from KIS's own adjustment -- its adjusted close divided by the price
  that traded, as of that refresh. The research rows' original
  `adjusted_close` is kept once in `base_adjusted_close` and scaled by that ratio
  on the last research session, so a refresh repeated never compounds it. That
  carry is refused where the two sources do not meet cleanly: the last research
  row already adjusted, or its close and KIS's more than 0.2% apart. A session
  is appended only once it closed an hour ago, never while it trades.
- `stocks/us/dividends/{SYMBOL}.parquet` -- the cash dividends of every symbol a
  strategy declares under `dividends` (it need not trade them; a ticker with a
  `/` cannot be declared). One row per version of each `ex_date` and `kind`
  (`regular`, `special`), with `amount` per share in `currency`, `record_date`,
  `pay_date`, `announced_date`, `confirmed`, `withdrawn` and `observed_at`.

KIS states a dividend's amount only around its payment, weeks after it went ex.
Until then the dividend is a row of kind `pending`: its dates, no `amount`, not
`confirmed`. A strategy summing a trailing year of dividends can therefore tell
"no dividend" from "a dividend whose amount is not known yet", and decide what
to do about the second. The file keeps every version it was told, each with the
`observed_at` it was first seen: a stated amount is a new version beside the
announcement, a restated amount another, and an announcement a later read no
longer makes is a `withdrawn` version rather than an erased row. A confirmed
dividend is never withdrawn by a later read that omits it. A point-in-time
reader takes the latest version seen by its moment, so a dividend announced
before its ex-date stays pending there until its amount was actually seen -- an
overwritten announcement would have made the amount look known from the ex-date.
Files written before versions were kept read as they are. Dividends are read
from T+1 settlement (2024-05-28) on, when the record date KIS states became the
ex-date.

```jsonc
{"id": "income", "timeframe": "1d", "instruments": ["AAPL"], "dividends": ["AAPL"]}
```

## The run window

Set `data.start` and `data.end` if you want a smaller date range. If omitted,
Ohlryn uses the files' available dates. With several instruments, it starts at
the earliest start date and runs to the newest data, so an instrument listed
late does not shorten the others' history. Each instrument trades only while it
has candles; see [`data.end`](../backtest-config-reference.md) for how an
instrument whose data stops early is treated.

## Calendars

A strategy's `calendar` decides which candles it reads and when it acts. It
reads a candle if any order-eligible time overlaps its interval
`[open_time, open_time + timeframe)`; the opening instant is included and the
ending instant is excluded. The instrument itself is valued, funded and
liquidated on every candle it has: a stock's are its regular sessions, and
anything else trades around the clock.

Check the **interval**, not just the timestamp. A 24-hour market's daily candle
covers its whole UTC day, so it is not a regular-session candle: `nyse_rth` on
such a candle is refused, and `session_bars_from` builds one per session from
finer candles instead. A 24-hour market's intraday candle must split every
session open and close. The [trading calendar contract](../trading-calendar.md) describes all
five profiles, their exact boundaries and which configurations it refuses.

## Non-price series (OI · taker volume · observed funding)

Strategies can also read open interest (OI), taker volume, and recorded funding
settlements. Store them in `futures/` under the **same venue** as the candles.
Use the same instrument spelling and feather format, with these names:
`{instrument}-{timeframe}-oi`, `{instrument}-{timeframe}-taker_volume`, and
`{instrument}-8h-funding_rate`. The walkthrough uses
`DEMOPERP_USDT_USDT-8h-funding_rate.feather`.

The acquisition library can write these files directly through
`download_binance_funding_rate`, `download_binance_open_interest`,
`download_binance_taker_volume`, `download_bybit_funding_rate`, and
`download_okx_funding_rate`. The CLI also downloads actual funding settlements via `--funding` or the config funding cost switch.

```python
class OpenInterestCrossoverStrategy(CrossoverStrategy):
    async def calculate_indicators(self, pair, dataframe):
        rows = await super().calculate_indicators(pair, dataframe)
        series = self.dp.load_oi_data(pair, self.timeframe)
        rows = rows.merge(series[["date", "open_interest"]], on="date", how="left")
        rows.index = dataframe.index
        rows["oi_building"] = rows["open_interest"] > rows["open_interest"].shift(1)
        return rows
```

These calls return the **whole run window at once**. Join the series by date
and use the values available at each row. Using a whole-series average or maximum that includes future rows to decide
an earlier row would use future information. Row-wise `rolling` and `shift`
calculations can still process the frame at once.

A missing file stops the run:

```
backtest error: oi series for DEMOPERP/USDT:USDT 1d was asked for and this run has
no file for it: .../data/demo-venue/futures/DEMOPERP_USDT_USDT-1d-oi.feather
```

An existing empty frame is valid: the series exists, but no interval has ended
yet. A missing file cannot establish that.

> **Note**: `cost_model.funding` (`true`/`false`) controls whether accounting uses the
> recorded funding series. A strategy can read the same file. An existing empty
> file means no settlements in the window; a missing file stops a run with
> funding enabled.

---

## Download from a config

Ohlryn reads instruments, primary/informative
candle timeframes -- and the finer ones a strategy's session candles are built
from -- sources, dates and the funding cost switch from strategy configs. It imports no strategy classes and requires no existing candle files,
so a fresh data directory can be prepared.

```sh
ohlryn download --config configs/demo-rank.json --start 2019-09-01
ohlryn download --config configs/demo-rank.json --all --start 2019-09-01
```

The first command uses the configured instruments; the second expands to all
symbols matching its source/market/quote. A selector-only
`live.instrument_universe` bootstraps from the public historical list, leaving
out the pairs no classification evidence names a class for -- the stored
observations plus the exchangeInfo this download records (stored observations
alone with `--no-universe-metadata`). Their candles would stop the next
selector-only backtest as unclassified, so the run names them on a
`left out N unclassified selector pairs: ...` line and still exits `0`. A pair a
fixed list or `--pair` states, and `--all`, are downloaded as stated. Multiple
configs are accepted, with each strategy's required timeframes and overlapping
requests merged. Explicit CLI pair/timeframe/source/venue/dates/data override
matching config fields. Default storage follows the config's project/Ohlryn
root. Without `data.start/end`, the request spans 2017-01-01 through now. Use
`--start` to choose the history you need to prepare.

### Stock strategies and macro series

A config with stock strategies (`data.exchange: us`) is downloaded from the main sources its
`data.sources` names, per symbol where `symbols` says so. What is downloaded:

- the raw daily bars of every instrument and of every symbol declared in `dividends`
- the splits and dividends that adjust those bars
- the FRED series the strategies declare in `macro`

```jsonc
{"id": "income", "timeframe": "1d", "instruments": ["TQQQ"],
 "dividends": ["SPY"], "macro": ["FRED:UNRATE:1mo"]}
```

```sh
ohlryn download --config configs/income.json
ohlryn download --config configs/income.json --full
```

Every symbol and series is read and checked before anything is written, and one failure
writes nothing and exits `2`, so the inputs one strategy reads are never half refreshed.
This differs from the exchange candle download, which writes what it got and exits `1`. A
config that also holds exchange strategies keeps that rule for them. Keys are read under
each source's fixed name (`EODHD_API_KEY`, `MASSIVE_API_KEY`, `FRED_API_KEY`); a missing one
stops the download before any request. The following are refused before any request: a
symbol with no main source, a main source that cannot state that kind (`kis`, which its
bot's reference refresh keeps), and a timeframe its main source does not state (EODHD's
minute bars, say). A strategy reading minute bars also gets the daily bars that adjust them.
Every strategy's signal inputs are planned too, whatever market it trades, from the input's
own `source`.

A strategy reads a declared series with `self.dp.load_macro_series("FRED:UNRATE:1mo")`, in a
backtest and live alike. The result is a `MacroSeriesFrame`; read it as of a moment with
`visible_through(t)`. An undeclared series cannot be read. `ohlryn doctor` says, for each
declared source, whether its key was found and where -- never the key.

A portfolio decision is held while a declared series has no observation published by the
cycle's `data_through` -- a backtest logs the cycle as incomplete, a live run reports it and
asks again at its next decision. How old the last observation may be depends on the series'
release schedule, so that is the strategy's to judge from `visible_through`.

## All symbols for DEMO-RANK

```sh
ohlryn download --all --source binance --market-type perpetual --quote USDT \
  --timeframe 1d --start 2019-09-01 --funding
ohlryn download --all --source binance --market-type spot --quote USDT \
  --timeframe 1h --start 2024-01-01
```

`--all` currently supports Binance. Defaults are perpetual/USDT, or the config's
market/quote when present. Discovery paginates the daily and monthly public
archives and adds current newly listed symbols, retaining historical members
absent from today's listing. Symbols identified by current metadata as another
contract product (such as TRADIFI_PERPETUAL) are excluded from ordinary
perpetuals. This is not a crypto-only catalog attesting every historical
instrument's economic classification. Other sources keep their explicit-pair
download support and refuse unsupported historical `--all` discovery.

Configs enabling funding costs also acquire actual settlements for their
perpetual instruments. `--funding`/`--no-funding` overrides the switch; spot
instruments request no funding. Unavailable instruments/windows do not stop the
remaining requests; exit codes stay 0 (complete), 1 (partial), 2 (failed).
OI/taker-volume acquisition remains a library operation. Backtests read prepared
local data and never start acquisition themselves. Public listings and source
availability may change the next download's candidates.

## Prepare historical product classifications

Selector-only backtests require local classification evidence in addition to
candles. `ohlryn download` records it for you: any Binance download that
includes a USDⓈ-M perpetual (named pairs, `--config` or `--all`) stores the
exchangeInfo its candle jobs already read, once per data directory and venue.
The response is stored only when it classifies a pair the stored observations
do not, so repeated downloads do not grow the history or change the snapshot
list a selector receipt records; the line then reads `unchanged`. A failure or
a class that conflicts with stored evidence exits `1`, keeps the candles, and
writes nothing. `--no-universe-metadata` skips the pass, independently of
`--no-instrument-metadata`.

To capture or import an observation without downloading candles, use the
dedicated command:

```sh
ohlryn download-universe-metadata --data /path/to/data
ohlryn download-universe-metadata --data /path/to/data --input old-exchange-info.json
```

`--venue` names the local source directory (default `binance`), including an
alias used by `data.exchange`. This command supports Binance metadata only;
other sources require explicit instruments until their classification adapters
exist. It changes no candle files and downloads no price history. A public API
failure exits 2 and retains every earlier observation. Re-importing the same
content leaves its bytes and timestamp unchanged.

Observations live at `<data>/<venue>/futures/universe-metadata/<sha256>.json`.
Each version-1 record contains `source: binance`, UTC `observed_at`, and the
complete raw `payload`. The filename hashes canonical JSON of the payload;
readers recompute it. Keep these files with the candles for replay. The timestamp
records capture/import time, not historical trading eligibility. Product
classification does not apply current execution constraints to past candles.

### Archived official announcements

When a historical USDⓈ-M USDT perpetual is absent from the supplied current
exchangeInfo, import an **operator assessment** of official Binance announcements:

```sh
ohlryn download-universe-metadata --data /isolated/data --announcements assessment.json
```

`--announcements` and `--input` are mutually exclusive. This path is entirely
offline. It requires a current raw exchangeInfo capture for the absence check,
and the exact original announcement files. Source paths resolve relative to the
manifest (absolute paths also work). Each source contains `path`, public `url`,
actual `request_url`, UTC `retrieved_at`, and the lowercase SHA-256 of the original
**bytes**, before JSON
parsing or HTML processing. `current_exchange_info.url` must be
`https://fapi.binance.com/fapi/v1/exchangeInfo`. Announcement URLs must be HTTPS
`binance.com` or `www.binance.com` support announcement detail URLs; CMS JSON
captures use the corresponding public announcement as `url` and the actual CMS
API URL as `request_url`. The request URL must be the public URL itself or the
matching Binance CMS `article/detail/query?articleCode=<article-code>` URL.
For current exchangeInfo, both URLs must be the official endpoint above.
The importer does not fetch URLs or verify capture freshness. The operator must supply the current
capture and verify that each retained file belongs to its declared official URL.
A hash checks integrity, not the origin or truth of an assessment.

The manifest has `version: 1`, one `current_exchange_info` source, and a nonempty
`instruments` array. Each instrument has a local `pair` (e.g. `DOTECO/USDT:USDT`),
`sources` (the announcement sources), and `assessment`; other instrument keys are
rejected. Every assessment field
is an object with `value`, `basis`, `rationale`, and `sources` (zero-based source
indices). Required fields and allowed values are:

| Field | Value |
| --- | --- |
| `asset_class` | `crypto` |
| `product_type` | `perpetual` |
| `underlying` | `crypto_asset` or `crypto_index` |
| `base_asset` | Local base ticker; DOTECO names a basket, not a separate token |
| `quote_asset` | `USDT` |
| `settlement_asset` | `USDT`, or explicit unknown as described below |
| `listed_at` | UTC timestamp, no later than the current capture |
| `delisted_at` (optional) | UTC timestamp after listing, no later than the current capture |

Use `basis: stated` for explicit source facts and `basis: interpreted` for an
operator's mapping, with a rationale and at least one source index for each.
For example, mapping the DOTECO token basket to `crypto_index` is an
interpretation; it does not assert an exchangeInfo `underlyingType: INDEX`.
If settlement is not explicit in retained sources, preserve the gap:
`{"value": null, "basis": "unknown", "rationale": "Not specified in retained sources.", "sources": []}`.
The local `:USDT` identity is not a claim that a source proves settlement.
Omit `delisted_at` when unknown; do not invent an endpoint or a wire field.
These judgments establish economic product class only, never live eligibility,
contract constraints, or permission to trade.

For example, this Python snippet builds a complete input from two captures in
the current directory. Review the assessment against the retained announcement
before importing it:

```python
import hashlib
import json
from pathlib import Path


def source(path, url, request_url, retrieved_at):
    return {
        "path": path, "url": url, "request_url": request_url, "retrieved_at": retrieved_at,
        "sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest(),
    }


def claim(value, basis, rationale):
    return {"value": value, "basis": basis, "rationale": rationale, "sources": [0]}


manifest = {
    "version": 1,
    "current_exchange_info": source(
        "current-exchange-info.json", "https://fapi.binance.com/fapi/v1/exchangeInfo",
        "https://fapi.binance.com/fapi/v1/exchangeInfo", "2026-10-31T17:42:23.364739+00:00",
    ),
    "instruments": [{
        "pair": "MBL/USDT:USDT",
        "sources": [source(
            "official-mbl-launch.json",
            "https://www.binance.com/en/support/announcement/detail/d7e84d0cbade4525bd55e61e7ee0f83a",
            "https://www.binance.com/bapi/composite/v1/public/cms/article/detail/query"
            "?articleCode=d7e84d0cbade4525bd55e61e7ee0f83a",
            "2026-10-31T17:43:56.650955+00:00",
        )],
        "assessment": {
            "asset_class": claim("crypto", "interpreted", "Crypto token perpetual."),
            "product_type": claim("perpetual", "stated", "Launch names a perpetual contract."),
            "underlying": claim("crypto_asset", "interpreted", "MBL token underlying."),
            "base_asset": claim("MBL", "stated", "Underlying Asset MBL in the launch table."),
            "quote_asset": claim("USDT", "interpreted", "USDT quote from MBLUSDT identity."),
            "settlement_asset": claim("USDT", "stated", "Settlement Asset USDT in the table."),
            "listed_at": claim("2023-11-14T15:00:00+00:00", "stated", "UTC launch time."),
        },
    }],
}
Path("assessment.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
```

The import validates the whole batch before writing. It rejects current members,
unofficial URLs, altered source bytes, inconsistent pair identities and incomplete
assessments. The stored version-2 record explicitly has
`evidence_kind: announcement` and embeds each announcement's original bytes as
base64, along with public/request URLs, retrieval times, hashes and judgments.
Current exchangeInfo is stored once as original bytes at
`universe-metadata/current-exchange-info/<sha256>.json`; each announcement record
contains only its hash, URLs, retrieval time and a `reference` relative to the
metadata folder. It is used for the absence check, not as classification evidence.
The record filename hashes the canonical payload. Replay checks both the record
fingerprint and source hashes, including the referenced capture. Missing or
altered captures fail; reimport does not overwrite corrupt captures. Reimporting
identical valid content preserves all timestamps and bytes. Keep the records
and referenced captures with the candles: candidate data snapshots include both
for offline replay without the original input directory.

Raw version-1 exchangeInfo evidence always takes precedence for a pair, regardless
of import order, even if it disagrees with the assessment or leaves the class
unknown. Conflicting raw observations still fail as before. Announcements never
change the classifier used for current live exchange rows.

### Classification rules

The common historical/live classifier accepts Binance `PERPETUAL` with `COIN`
or `INDEX` underlying types (older responses may omit the underlying type).
By default, `TRADIFI_PERPETUAL` products are excluded; equity/commodity are
explicit opt-ins through `asset_classes`. Dated contracts remain excluded. INDEX includes crypto
indices such as BTCDOM and the retired DEFI contract, even older rows without a
`Crypto` subtype. Unfamiliar/conflicting fields stay unclassified. PAXG/XAUT-type
crypto tokens remain crypto under this contract; issuer-backed commodity token
policy is a separate decision.

Existing caches need this bootstrap before their first selector-only backtest,
including caches prepared by `download --all` or ordinary instrument-constraint
acquisition. A current response cannot classify a historical symbol it no longer
contains. Import authentic older exchangeInfo observations or an official
announcement assessment for those members; never infer crypto from names or archive presence. The loader lists every
unclassified local candidate and stops instead of shrinking the historical
cohort. Earlier crypto observations survive absence in newer snapshots and
current non-TRADING status. Conflicting preserved classifications and damaged
snapshots are errors. Explicit `instruments` bypass automatic discovery and can
still run intentional stock/commodity research or a reviewed fixed cohort.

New discovery receipts use `local-asset-class-candle-files-v3` with classification
basis `binance-asset-class-v2`, carrying the selected policy, product classes,
evidence hashes, observation paths/times and excluded candidate IDs.
Previously resolved v1/v2 discovery receipts remain readable as frozen registries.
Old v2 `other` is preserved as `other`, not reinterpreted as equity or commodity.
Attaching a non-default asset policy to a legacy receipt is refused; re-resolve
the selector from preserved inputs instead.
Stored raw metadata records remain version 1 and need no rewrite. Re-resolve the
selector from preserved inputs to apply the new asset-class policy.

`live.instrument_universe.asset_classes` is optional and defaults to `["crypto"]`.
Allowed values are `crypto`, `equity`, and `commodity`; any non-empty combination,
including equity-only or commodity-only, is supported. Arrays must contain unique
exact strings. Empty arrays, null, strings, booleans, duplicates, and unknown
values are config errors. Order does not affect selection. There are no separate
asset-class CLI flags. For example, the selector value can be:

```json
{
  "source": "exchange", "quote": "USDT", "contract": "perpetual",
  "status": "trading", "refresh_interval_seconds": 300,
  "asset_classes": ["crypto", "equity", "commodity"]
}
```

On Binance, `contract: perpetual` selects the perpetual family. `PERPETUAL`
COIN/INDEX products are crypto; `TRADIFI_PERPETUAL` EQUITY, HK_EQUITY, KR_EQUITY,
CN_EQUITY, and PREMARKET products (including ETFs/pre-IPO) are equity, and
COMMODITY products are commodity. FX, unsupported TradFi subtypes, and dated
contracts are excluded for every supported combination. Unclear crypto metadata
remains unclassified. PAXG/XAUT-type tokens keep their venue crypto classification;
commodity opt-in does not reclassify those tokens. Historical selection uses
preserved product evidence without a current TRADING intersection; live selection
still requires TRADING. Explicit historical instruments remain a fixed cohort.

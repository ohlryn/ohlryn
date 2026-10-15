# Preparing data

Ohlryn keeps market data under the selected storage root. A project with
`[paths].root` reads `<root>/data` unless it declares `[paths].data`; older
local workflows default to `~/.local/share/ohlryn/data`, and servers to
`/var/lib/ohlryn/data`. The absolute `OHLRYN_ROOT` environment variable
overrides the root, while `--data` overrides data for one command. Use one
file per instrument and timeframe: **feather for crypto, parquet for equities**.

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
uv sync
ohlryn download --pair BTC/USDT:USDT --timeframe 1h --start 2024-01-01 --data ./data
```

Download dependencies are included by default. For an editable pip install:

```bash
python -m pip install -e .
```

Choose the market with the pair: `BTC/USDT` means spot and `BTC/USDT:USDT`
means a USD-margined future. Choose the exchange with `--source`: `binance`,
`bybit`, `okx`, or `hyperliquid`. Use that exchange's folder name in your run
config. The download uses public endpoints and does not read, require, or
accept an API key.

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

## US equity history a KIS bot keeps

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
  `/` cannot be declared). One row per
  `ex_date` and `kind` (`regular`, `special`), with `amount` per share in
  `currency`, `record_date`, `pay_date`, `announced_date`, `confirmed` and
  `observed_at`.

KIS states a dividend's amount only around its payment, weeks after it went ex.
Until then the dividend is a row of kind `pending`: its dates, no `amount`, not
`confirmed`. A strategy summing a trailing year of dividends can therefore tell
"no dividend" from "a dividend whose amount is not known yet", and decide what
to do about the second. A confirmed dividend is never removed by a later read;
a restated amount replaces it. `observed_at` is when the row's current amount was
first seen, which is what a point-in-time reader keys on. Dividends are read
from T+1 settlement (2024-05-28) on, when the record date KIS states became the
ex-date.

```jsonc
{"id": "income", "timeframe": "1d", "instruments": ["AAPL"], "dividends": ["AAPL"]}
```

## The run window

Set `data.start` and `data.end` if you want a smaller date range. If omitted,
Ohlryn uses the files' available dates. With several instruments, it starts at
the latest start date and ends at the earliest end date. Every instrument must
have data for the shared window.

## Calendars

Ohlryn filters candles once, when loading them. It keeps a candle if any
order-eligible time overlaps its interval `[open_time, open_time + timeframe)`.
The opening instant is included and the ending instant is excluded.
Removed candles do not take part in valuation, fills, or liquidation checks.

Check the **interval**, not just the timestamp. A daily candle covers a whole
day. Setting `nyse_rth` on 24-hour data therefore filters nothing at daily
resolution. To filter sessions, use data finer than a session. The
[trading calendar contract](../trading-calendar.md) describes all five profiles
and their exact boundaries.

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

Like Vector's config download, Ohlryn reads instruments, primary/informative
candle timeframes, sources, dates and the funding cost switch from strategy
configs. It imports no strategy classes and requires no existing candle files,
so a fresh data directory can be prepared.

```sh
ohlryn download --config configs/sampletrend.json --start 2019-09-01
ohlryn download --config configs/sampletrend.json --all --start 2019-09-01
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

## All symbols for sampletrend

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
contains. Import authentic older exchangeInfo observations for those members;
never infer crypto from names or archive presence. The loader lists every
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

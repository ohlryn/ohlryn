# Preparing data

Candles are read from local tabular files under `data.dir`: **feather for a
crypto venue, parquet for an equity one**. One file holds one instrument at one
timeframe, so `data.dir` points at a directory rather than at a file.

A tabular file stores rows only, so it never says which instrument it is. **The
path is that declaration**, and the path is assembled from what the config
already states — `data.exchange` names the venue directory, the instrument
registry names the instrument, and the strategy trading it names the timeframe.

| Instrument | Path (under `data.dir`) |
|---|---|
| spot `DEMO/USDT` | `demo-venue/DEMO_USDT-1d.feather` |
| perpetual `DEMOPERP/USDT:USDT` | `demo-venue/futures/DEMOPERP_USDT_USDT-1d-futures.feather` |
| equity `AAPL` | `stocks/{exchange}/1d/AAPL.parquet` |

**An instrument id is a market's spelling, not a filename.** `/` and `:` each
become `_`. Nothing infers in the other direction — a file no declared
instrument resolves to is simply never opened.

## Where the data comes from

`ohlryn download` acquires public exchange candles **into the paths above**, so
what it writes needs no further conversion before a run reads it.

```bash
uv sync --extra download
ohlryn download --pair BTC/USDT:USDT --timeframe 1h --start 2024-01-01 --data ./data
```

If you used the pip fallback during installation, install the extra into that editable
checkout instead:

```bash
python -m pip install -e '.[download]'
```

The pair states the market: `BTC/USDT` is spot, `BTC/USDT:USDT` a USD-margined
future. `--source` picks the exchange — `binance`, `bybit`, `okx` or
`hyperliquid` — and names the venue directory a run then declares. Only public
endpoints are used; **no API key is read, required or accepted**.

Three things worth knowing before you rely on it:

- **The network client is an optional extra.** Everything else in Ohlryn runs
  without it, which is why `doctor` does not check for it. Reaching the network
  without it installed names what to install rather than failing obscurely.
- **A repeat run resumes** from the last stored candle and merges rather than
  replaces, so a backfill is safe to re-issue.
- **The exit code is the answer, not the absence of an error.** `0` means every
  interval asked for is present, `1` that files were written with gaps left,
  `2` that nothing usable arrived. A gap is reported, never interpolated.

## What else it records

Alongside the candles, each pair's published execution constraints are recorded
in `{venue}/{instrument}-instrument.jsonl` — the price and quantity increments
an order has to respect, the minimums, and the settlement currency where the
venue declares one. You do not put these in a config: the exchange already
publishes them, so the download collects them.

You can read the file, and it is worth knowing what it does and does not say:

- **It says when we looked, not when the rule started.** A line records the
  first moment we saw that content. It is not an effective date, so it cannot be
  applied to a candle from before it — and nothing in a backtest applies it at
  all yet.
- **Running again writes nothing** when the exchange says the same thing. When
  the exchange changes something, a line is appended and the earlier one stays.
- **A value the venue does not publish is absent, not zero.** Binance spot
  declares no settlement currency and none of the supported markets declares a
  contract multiplier; each blank names why it is blank.

It is collected for `binance` and `bybit`; other sources say so and carry on.
`--no-instrument-metadata` skips the pass, which costs one request per pair.
A pair whose metadata could not be read exits `1` with the candles still
written, and names the pair on the error stream.

What each source does differently — and each one does something differently —
is in [Market data acquisition](../market-data-acquisition.md).

You can also supply files yourself: a feather file with the columns below, at
the path in the table above, saved with pandas.
`examples/guide-walkthrough/make_data.py` is the minimal shape of that. It uses
synthetic prices, but **the way a file is written is the same for real data.**

## Columns

`date` (tz-aware) plus `open`, `high`, `low`, `close`, `volume`. Other columns
are ignored. This is what `examples/guide-walkthrough/make_data.py` actually
does:

```python
pd.DataFrame({
    "date": pd.date_range("2026-01-01", periods=180, freq="1D", tz="UTC"),
    "open": opens, "high": highs, "low": lows, "close": closes, "volume": volumes,
}).to_feather(path)
```

An equity file may also carry `adjusted_close`, in which case the OHLC is
adjusted for splits and dividends.

## The run window

Leave `data.start` and `data.end` out and the run walks **whatever the files
hold**. Across several instruments it takes the latest start and the earliest
end, so no instrument is walked past the data it has.

## Calendars

The declared `calendar` filters candles **once, at load time**. A bar survives
when its half-open `[open_time, open_time + timeframe)` interval overlaps an
order-eligible instant. A candle outside the session is absent from the timeline
entirely, so no marking, no fill and no liquidation evaluation happens on it.

**One trap.** That judgement is interval overlap, not a point in time. A daily
bar's interval is the whole day, so it overlaps every session — which means
putting `nyse_rth` on 24-hour data **filters nothing at daily resolution**. If
you meant to filter a session, the data has to be finer than the session. The
five profiles and their exact boundaries are owned by the
[trading calendar contract](../trading-calendar.md).

## Non-price series (OI · taker volume · observed funding)

A strategy can read three series alongside its candles. They live under the
**same venue** as the candles, in `futures/`, named `{instrument}-{timeframe}-oi`,
`{instrument}-{timeframe}-taker_volume` and `{instrument}-8h-funding_rate`, with
the same id spelling and the same feather format.
The walkthrough's concrete file is
`DEMOPERP_USDT_USDT-8h-funding_rate.feather`.

The acquisition library now writes these reader-owned files directly:
`download_binance_funding_rate`, `download_binance_open_interest`,
`download_binance_taker_volume`, `download_bybit_funding_rate` and
`download_okx_funding_rate`. The current CLI acquisition surface remains
candle-only.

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

**A series also arrives as the whole run window at once**, exactly as the candle
frame does. So join it by date and read it one row at a time; reducing over the
whole series is reading your own future.

**A missing file is a refusal, not an empty frame.**

```
backtest error: oi series for DEMOPERP/USDT:USDT 1d was asked for and this run has
no file for it: .../data/demo-venue/futures/DEMOPERP_USDT_USDT-1d-oi.feather
```

An empty frame is a legitimate answer — "the series exists and no interval of it
has ended yet" — so answering absence the same way makes the two
indistinguishable.

> **Note**: `cost_model.funding.enabled` decides whether accounting consumes the
> observed funding series. The same file may also be read by a strategy. A
> present empty file means no settlement in the window; a missing file refuses
> an enabled funding run.

---

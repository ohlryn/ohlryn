---
title: "Download market data"
section: "Research"
purpose: "Download public prices without an account key."
---

# 1. Get market data

Choose the market, instrument, timeframe and dates you want to test.

## Currently supported data

`ohlryn download` can fetch **candles (open, high, low, close and volume)**
from the following exchanges. These are public data; no account keys are needed.

| Exchange | Supported markets | `--source` |
| --- | --- | --- |
| Binance | Spot, USDⓈ-M futures settled in USDT or USDC | `binance` |
| Bybit | Spot, linear futures settled in USDT or USDC | `bybit` |
| OKX | Spot, perpetual swaps settled in USDT or USDC | `okx` |
| Hyperliquid | USDC-settled perpetuals | `hyperliquid` |

Available instruments, timeframes and historical ranges depend on the exchange
and market. Write spot pairs as `BTC/USDT` and USDT-settled futures as
`BTC/USDT:USDT`. For Hyperliquid, use a pair such as `BTC/USDC:USDC`.
Inverse contracts settled in the underlying coin are not currently supported.

This table covers data acquisition. **Built-in live connectors support Binance
USDⓈ-M and Bybit V5 futures, and KIS US stocks**. There are no built-in live
connectors for crypto spot, OKX or Hyperliquid.

## Data used in the example

This guide uses **Binance USDⓈ-M, BTC/USDT:USDT, one-hour candles** as its example
and keeps the same `examples/trading-workflow/bot.jsonc` through backtesting and
live execution. Run the commands from the repository root.

If needed, follow [installation](installation.md), then install the extras used
by the four chapters:

```bash
python -m pip install -e '.[live,server]'
```

## Download the prices

```bash
ohlryn download --source binance --pair BTC/USDT:USDT --timeframe 1h --start 2024-01-01 --end 2024-04-01 --data ./data
```

The command reads public market data and needs no account keys. A successful
run stores candles at `data/binance/futures/BTC_USDT_USDT-1h-futures.feather`.
Exit code `0` means the requested range is complete. If the command reports a
gap or an error, inspect that before using the file.

The starter reads its sibling `data/` folder and sets `data.exchange` to `binance`.

To use Bybit data, download it with:

```bash
ohlryn download --source bybit --pair BTC/USDT:USDT --timeframe 1h --start 2024-01-01 --end 2024-04-01 --data ./data
```

The file is stored at `data/bybit/futures/BTC_USDT_USDT-1h-futures.feather`.
Change `data.exchange` to `bybit` in the same bot file to read these prices in
the next chapter. The live exchange is selected separately by `venue.exchange`.

Choose different dates in the command to test another period.
For another market or timeframe, update the download and bot settings together.
See [data preparation](data.md) for file paths and missing data.
[Market data acquisition details](../market-data-acquisition.md) describe
exchange support and Python APIs for additional data such as funding and open interest.

**Next:** [Backtest the strategy](backtesting.md) using these prices.

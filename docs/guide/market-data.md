---
title: "Download market data"
section: "Research"
purpose: "Download public prices without an account key."
---

# 1. Get market data

Choose the market, instrument, timeframe and dates you want to test.

## Currently supported data

`ohlryn download` fetches public **candles (open, high, low, close and volume)** without account keys.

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

## Download prices for the new project

Run this from `my-project`, created in [Install Ohlryn](installation.md).
`configs/my-strategy.jsonc` selects Binance USDⓈ-M, BTC/USDT:USDT and one-hour
candles. The command reads those settings and also fetches the funding rates
the strategy’s backtest uses.

```bash
ohlryn download --config configs/my-strategy.jsonc --start 2024-01-01 --end 2024-04-01 --data ./data
```

The candles are saved to `data/binance/futures/BTC_USDT_USDT-1h-futures.feather`.
Exit code `0` means the requested data is available. Check any errors or gaps
before running the backtest.

The next command will read the same `./data` directory. Downloads merge with
existing files. To test a different period in isolation, use a fresh directory
and pass it as `--data` to both commands.

**Next** · [Run the backtest and read the results](backtesting.md).

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme-dark.png">
    <img src="docs/assets/readme-light.png" alt="Ohlryn" width="244">
  </picture>
</p>

<p align="center"><strong>Backtest, paper trade, and go live with the same Python strategy.</strong><br>
Trace each trade from signal to fill and see what it cost.</p>

<p align="center"><a href="#quick-start">Quick start</a> · <a href="https://docs.ohlryn.dev/">Documentation</a> · <a href="https://docs.ohlryn.dev/ko/">한국어 가이드</a> · <a href="https://pypi.org/project/ohlryn/">PyPI</a></p>

![From a Python strategy to the backtest report and a sample paper position](docs/assets/tour.gif)

**24-second tour** · [Results](#backtest-results) · [Trade details](#inspect-a-trade) · [Paper console](#paper-trading-console)

Historical Binance prices · Simulated fills and sample console position · [TradingView Lightweight Charts™](https://www.tradingview.com/)<br>
Copyright (с) 2025 TradingView, Inc. · [Third-party notices](https://github.com/ohlryn/ohlryn/blob/main/NOTICE)

## Why Ohlryn?

- **Test on live prices.** Run your backtested code in paper mode before placing a real order.
- **Check execution costs.** Compare the requested price with the fill and review commission and funding for the run.
- **Share one account.** See how one strategy’s orders change the cash available to the next.

## Quick start

Install [Git](https://git-scm.com/downloads) and [uv](https://docs.astral.sh/uv/getting-started/installation/). The example uses public prices and needs no account or API key. **Live orders are off by default.**

```bash
uv tool install --python 3.13 'ohlryn[live]'
ohlryn init my-project && cd my-project
ohlryn download --config configs/my-strategy.jsonc --start 2024-01-01 --end 2024-04-01
ohlryn backtest configs/my-strategy.jsonc --report
```

The project’s `ohlryn.toml` sets the data directory. Use `--data` only to override it.

In **Overview**, select the March 22 trade and choose **View price chart**. Press `Ctrl+C` in the terminal to close the report. The run stays in `runs/`.

Alpha · Python 3.12–3.13 · [Installation help](https://docs.ohlryn.dev/guide/installation/) · [Offline example](https://docs.ohlryn.dev/guide/installation/#synthetic-walkthrough) · [Share feedback](https://github.com/ohlryn/ohlryn/issues/new?template=first-run.yml)

## Write a strategy

Open `strategies/my_strategy.py`. The starter uses the relative strength index (RSI) to enter below 30 and exit above 60.

```python
import ohlryn.indicators as indicators
from ohlryn.strategy import IStrategy


class MyStrategy(IStrategy):
    can_short = False
    rsi_length = 14

    async def calculate_indicators(self, pair, dataframe):
        dataframe["rsi"] = indicators.rsi(dataframe, length=self.rsi_length)
        return dataframe

    async def calculate_entry_trend(self, pair, dataframe):
        dataframe["enter_long"] = (dataframe["rsi"] < 30).astype(int)
        return dataframe

    async def calculate_exit_trend(self, pair, dataframe):
        dataframe["exit_long"] = (dataframe["rsi"] > 60).astype(int)
        return dataframe
```

Change the entry threshold from `30` to `35` and save the file. Run the same period again and compare the entry markers.

```bash
ohlryn backtest configs/my-strategy.jsonc --run-id revised-strategy --report
```

[Strategy guide](https://docs.ohlryn.dev/guide/writing-a-strategy/) · [Indicator reference](https://docs.ohlryn.dev/indicators/) · [Try paper trading](https://docs.ohlryn.dev/guide/paper-trading/)

## Backtest results

The example runs on hourly BTC/USDT perpetual futures prices. Start with the number of trades and the largest drawdown, then check how much the account paid in commission and funding.

![Ohlryn Overview with 12 simulated trades, drawdown and costs](docs/assets/overview.png)

## Inspect a trade

Find the entry on March 22 at 14:00 UTC in **Trades (net PnL)**. Choose **View price chart** to see the blue entry and the green exit on March 23.

![The selected trade on the BTC hourly chart](docs/assets/chartfocus.png)

Select the blue marker. In this example, the order requested 63,097.10 USDT and filled at 63,109.72 USDT. The fill already reflects slippage. The difference between gross and net profit was 14.97 USDT, including commission and funding.

The cost breakdown and separate requested and filled prices were added after 0.1.0a4. See the [changelog](https://github.com/ohlryn/ohlryn/blob/main/CHANGELOG.md).

![Order details for the March 22 entry](docs/assets/inspect.png)

## Paper trading console

[Start a paper run](https://docs.ohlryn.dev/guide/paper-trading/) to watch your strategy on live prices. In the console, check the open position, its average entry price and unrealized profit or loss.

![Console preview with a sample BTC position](docs/assets/bot.png)

This console example uses historical candles and a sample position. It illustrates the controls and does not represent a live account.

## How it works

The Python file defines entry and exit signals. The run configuration determines where prices and fills come from.

| Mode | Prices | Fills |
| --- | --- | --- |
| Backtest | Historical candles | Simulated |
| Paper trading | Live feed | Simulated |
| Live trading | Live feed | Exchange or broker |

Before enabling live orders, [review the account requirements](https://docs.ohlryn.dev/guide/account-and-trading/). Actual fills can differ from a simulation.

For backtests, you can also [port a strategy to Rust](https://docs.ohlryn.dev/rust-providers/). Shared test scenarios compare the Python and Rust engines.

## Execution model

| What happens if… | Ohlryn’s rule |
| --- | --- |
| Two strategies share 100 USDT and the first spends 70? | The second has 30 USDT left before costs. [Shared accounts](https://docs.ohlryn.dev/design/#multiple-strategies-share-one-account) |
| A candle touches both the stop and the target? | The candle cannot tell us which came first. The backtest checks the stop first. [Event order](https://docs.ohlryn.dev/execution-policy/) |
| A connection drops after order submission? | The bot checks order and fill records. If it cannot confirm the outcome, the order needs reconciliation. [Order recovery](https://docs.ohlryn.dev/live-execution/#order-identity-and-state) |

## Supported markets

| Venue | Download and backtest | Paper and live trading |
| --- | --- | --- |
| Binance | Spot and USDⓈ-M futures | USDⓈ-M futures |
| Bybit | Spot and linear futures | V5 linear futures |
| OKX | Spot and perpetual swaps | No built-in connector |
| Hyperliquid | USDC perpetuals, candles only | No built-in connector |
| Korea Investment & Securities (KIS) | US stocks via separate historical data sources | US stocks, cash accounts, limit orders only |

**US stocks.** Use [EODHD or Massive](https://docs.ohlryn.dev/guide/data-sources/) for historical prices. A KIS bot can refresh recent daily bars and dividends. KIS is not a standalone `download --source` option. Even in [paper mode](https://docs.ohlryn.dev/guide/paper-trading/), KIS quotes require an app key and secret.

**Other data sources.** The [download command](https://docs.ohlryn.dev/guide/data-sources/) also supports dividends and splits from Massive and macroeconomic series from FRED. EODHD, Massive and FRED each require an API key.

**Crypto.** [Funding history](https://docs.ohlryn.dev/guide/market-data/) is available for Binance, Bybit and OKX. For Hyperliquid, turn off funding downloads. Crypto spot is for research only.

[Market coverage and limits](https://docs.ohlryn.dev/#current-support) · [Trading calendars](https://docs.ohlryn.dev/trading-calendar/) ([source](https://github.com/ohlryn/ohlryn/blob/main/docs/trading-calendar.md))

## Documentation

[English](https://docs.ohlryn.dev/) · [한국어](https://docs.ohlryn.dev/ko/)

- **Research** · [Market data](https://docs.ohlryn.dev/guide/market-data/) · [Configuration](https://docs.ohlryn.dev/guide/configuration/) · [Read results](https://docs.ohlryn.dev/guide/reading-results/)
- **Operations** · [Paper trading](https://docs.ohlryn.dev/guide/paper-trading/) · [Monitor a bot](https://docs.ohlryn.dev/guide/monitoring-and-notifications/)

<details>
<summary>Load a strategy from a trusted Python workspace</summary>

Strategy files execute on import. Only load code you trust. To select a class defined under `workspace/strategies/`, point the loader at its workspace.

```python
from pathlib import Path

from ohlryn.strategy import IStrategy, StrategyLoader, WorkspaceStrategySource

source = WorkspaceStrategySource(Path("/absolute/path/to/workspace"))
catalog = StrategyLoader(IStrategy).load(source)
strategy_type = catalog.select("MomentumStrategy")
```

See the [strategy loader](https://docs.ohlryn.dev/strategy-loader/) for discovery rules and diagnostics.

</details>

<details>
<summary>Installation and package contents</summary>

The PyPI package contains the Python CLI and the starter project used by `ohlryn init`. The walkthrough and other files under `examples/` come from the repository.

Rust backtests need a compiled provider built with a Rust toolchain and matching Ohlryn source. The repository contains the [Rust candle engine](https://github.com/ohlryn/ohlryn/blob/main/crates/ohlryn-engine/README.md). It excludes private trading strategies, account credentials and production settings. Your project supplies its own [Rust strategies][rust].

</details>

## Contributing and license

[Contributing](https://github.com/ohlryn/ohlryn/blob/main/CONTRIBUTING.md) · [Contributor agreement](https://github.com/ohlryn/ohlryn/blob/main/CLA.md) · [Security](https://github.com/ohlryn/ohlryn/blob/main/SECURITY.md) · [Code of conduct](https://github.com/ohlryn/ohlryn/blob/main/CODE_OF_CONDUCT.md) · [Changelog](https://github.com/ohlryn/ohlryn/blob/main/CHANGELOG.md)

[AGPL-3.0 with an additional permission for external strategies](https://github.com/ohlryn/ohlryn/blob/main/LICENSE) · [Third-party notices](https://github.com/ohlryn/ohlryn/blob/main/NOTICE)

Ohlryn is research and execution software. It provides no investment advice and comes without warranty.

[rust]: https://docs.ohlryn.dev/rust-providers/ "Rust strategies; a strategy project keeps its own"

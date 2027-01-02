<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://docs.ohlryn.dev/assets/logo-en-dark.svg">
  <img src="https://docs.ohlryn.dev/assets/logo-en-light.svg" alt="Ohlryn" width="186">
</picture>

**Backtest a Python strategy, then run the same file live.**

For Python traders who already have a strategy and want to know what each trade cost.

[![Performance summary and drawdown chart from a synthetic Ohlryn backtest](https://docs.ohlryn.dev/assets/backtest-preview.png)](https://docs.ohlryn.dev/assets/backtest-preview.png)

Synthetic example · Charts by [TradingView Lightweight Charts](https://www.tradingview.com/lightweight-charts/).

## Get started

With Git and [uv](https://docs.astral.sh/uv/getting-started/installation/) installed:

```bash
uv tool install --python 3.13 'ohlryn[live]'
ohlryn init my-project && cd my-project
ohlryn download --config configs/my-strategy.jsonc --start 2024-01-01 --end 2024-04-01
ohlryn backtest configs/my-strategy.jsonc --report
```

With Ohlryn 0.1.0a3 or earlier, run `ohlryn backtest --config configs/my-strategy.jsonc --report` instead.

Pre-alpha. Supports Python 3.12 and 3.13. Your first run uses public prices and needs no exchange account or API key.

[Installation help](https://docs.ohlryn.dev/guide/installation/) · [Edit your strategy](https://docs.ohlryn.dev/guide/writing-a-strategy/) · [Try paper trading](https://docs.ohlryn.dev/guide/paper-trading/) · [한국어 가이드](https://docs.ohlryn.dev/ko/)

[Share first-run feedback](https://github.com/ohlryn/ohlryn/issues/new?template=first-run.yml)

[![CI](https://github.com/ohlryn/ohlryn/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/ohlryn/ohlryn/actions/workflows/ci.yml)
[![Python 3.12 and 3.13](https://img.shields.io/badge/Python-3.12%20%7C%203.13-306998)](https://github.com/ohlryn/ohlryn/blob/main/pyproject.toml)
[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-147d70)](https://github.com/ohlryn/ohlryn/blob/main/LICENSE)

Ohlryn records orders, fills and costs separately. When a live trade differs from a simulation, you can check the signal, the cash available at order time and the fill price.

## From strategy to fill

| Run a Python strategy in | Fills come from |
| --- | --- |
| Backtest | Simulation on historical data |
| Live run in paper mode | Simulation on live data |
| Live run with orders enabled | The exchange |

The same Python strategy can run against historical or live data. A backtest can also use a [Rust port](https://docs.ohlryn.dev/rust-providers/) of the strategy. Shared test scenarios compare the Python and Rust engines.

| Scenario | How Ohlryn handles it |
| --- | --- |
| Two strategies share 100 in cash | If the first spends 70, the second has 30 left before costs. [Shared accounts](https://docs.ohlryn.dev/design/#multiple-strategies-share-one-account) |
| One candle hits a stop at 95 and a target at 105 | A low of 94 and a high of 106 leave the sequence unknown. The backtest checks the stop before the target. [Event order](https://docs.ohlryn.dev/execution-policy/) |
| The connection drops after submission | On restart, the bot checks the original order ID and the amount already filled to avoid a duplicate order. [Order recovery](https://docs.ohlryn.dev/live-execution/#order-identity-and-state) |

## Build your own project

Follow the [new project guide](https://docs.ohlryn.dev/guide/) to download public prices, edit your strategy and try paper trading. To run without downloading market data, use the [repository walkthrough](https://docs.ohlryn.dev/guide/installation/#synthetic-walkthrough).

- [Write a strategy](https://docs.ohlryn.dev/guide/writing-a-strategy/) · [Prepare data](https://docs.ohlryn.dev/guide/data/) · [Configure a backtest](https://docs.ohlryn.dev/guide/configuration/)
- [Check supported markets and limits](https://docs.ohlryn.dev/#current-support) · [Trading calendars](https://docs.ohlryn.dev/trading-calendar/) ([source](https://github.com/ohlryn/ohlryn/blob/main/docs/trading-calendar.md))
- [Try paper trading](https://docs.ohlryn.dev/guide/paper-trading/) · [Monitor a bot](https://docs.ohlryn.dev/guide/monitoring-and-notifications/)

**Live orders are disabled by default.** Before connecting an account, review the [live trading requirements](https://docs.ohlryn.dev/guide/account-and-trading/).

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

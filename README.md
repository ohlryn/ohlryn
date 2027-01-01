# Ohlryn

[![CI](https://github.com/ohlryn/ohlryn/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/ohlryn/ohlryn/actions/workflows/ci.yml)
[![Python 3.12 and 3.13](https://img.shields.io/badge/Python-3.12%20%7C%203.13-306998)](https://github.com/ohlryn/ohlryn/blob/main/pyproject.toml)
[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-147d70)](https://github.com/ohlryn/ohlryn/blob/main/LICENSE)

**Backtest a Python strategy, run it live, and trace each trade from signal to fill.**

Ohlryn records orders, fills and costs separately. When a live trade differs from a simulation, you can check the signal, the cash available at order time and the fill price.

[Quick start](https://docs.ohlryn.dev/guide/installation/) · [How it works](https://docs.ohlryn.dev/design/) · [Documentation](https://docs.ohlryn.dev/) · [한국어 가이드](https://docs.ohlryn.dev/ko/)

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

## Quick start

Install Ohlryn 0.1.0a1 from PyPI with Python 3.12 or 3.13. On macOS or Linux, run the following in a terminal. For Windows, see [installation](https://docs.ohlryn.dev/guide/installation/).

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install ohlryn==0.1.0a1
ohlryn doctor
```

On Python 3.14 or newer, pip reports an incompatible Python version. With uv installed, create a fresh environment with `uv venv --python 3.13 --seed .venv` in place of the first command.

For a standalone CLI with uv, run `uv tool install --python 3.13 ohlryn==0.1.0a1`. Select Python 3.13 explicitly because uv ignores the upper Python limit of packages it installs.

When this alpha is the only compatible release on the index, `python -m pip install ohlryn` can install it without `--pre`. Use the version pin above to install exactly 0.1.0a1. Use `python -m pip install --pre ohlryn` to include pre-releases when letting pip choose a version.

### Run the repository walkthrough

The walkthrough uses two strategies and synthetic prices from the repository. It needs Git and runs locally without an exchange account or API keys. Keep the virtual environment active.

```bash
git clone https://github.com/ohlryn/ohlryn.git
cd ohlryn

ohlryn doctor --config examples/guide-walkthrough/config.jsonc \
  --data examples/guide-walkthrough/data

ohlryn backtest --config examples/guide-walkthrough/config.jsonc \
  --data examples/guide-walkthrough/data --run-id walkthrough --output runs
```

Look for `status: ok` from `doctor`, then check the first three lines of the backtest output.

```text
run_id: walkthrough
trades: 5
artifact: runs/walkthrough
```

### Inspect the first trade

The first trade lost **7.11 USDT before costs** and **11.91 USDT after costs**. [Follow the 4.80 USDT difference](https://docs.ohlryn.dev/guide/reading-results/#follow-the-first-trade) in `runs/walkthrough/data/trades.parquet`.

Read the saved run without repeating the backtest.

```bash
ohlryn report runs/walkthrough --definition generic-summary
ohlryn report --list
```

To repeat the backtest, choose a new `--run-id` and pass the printed artifact path to `ohlryn report`.

## Build your own project

With Git configured and the virtual environment active, run `ohlryn init my-project` outside the checkout. It creates a separate Git repository with sample strategies, data and configuration bundled in the wheel. Run `uv sync` in the new project to install the same Ohlryn release in its own environment.

- [Write a strategy](https://docs.ohlryn.dev/guide/writing-a-strategy/) · [Prepare data](https://docs.ohlryn.dev/guide/data/) · [Configure a backtest](https://docs.ohlryn.dev/guide/configuration/)
- [Check supported markets and limits](https://docs.ohlryn.dev/#current-support) · [Trading calendars](https://docs.ohlryn.dev/trading-calendar/) ([source](https://github.com/ohlryn/ohlryn/blob/main/docs/trading-calendar.md))
- [Try paper trading](https://docs.ohlryn.dev/guide/paper-trading/) · [Monitor a bot](https://docs.ohlryn.dev/guide/monitoring-and-notifications/)

**Live orders are disabled by default.** Before connecting an account, review the [live trading requirements](https://docs.ohlryn.dev/guide/account-and-trading/). To install the optional connectors for this alpha, run `python -m pip install 'ohlryn[live]==0.1.0a1'`.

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

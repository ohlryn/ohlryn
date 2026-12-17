# Ohlryn

[![CI](https://github.com/ohlryn/ohlryn/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/ohlryn/ohlryn/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-306998)](pyproject.toml)
[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-147d70)](LICENSE)

**Backtest a Python strategy, run it live, and trace each trade from signal to fill.**

Ohlryn records orders, fills and costs separately. When a live trade differs from a simulation, you can check the signal, the cash available at order time and the fill price.

[Quick start](#quick-start) · [How it works](https://ohlryn.github.io/ohlryn/design/) · [Documentation](https://ohlryn.github.io/ohlryn/) · [한국어 가이드](https://ohlryn.github.io/ohlryn/ko/)

## From strategy to fill

```mermaid
flowchart LR
    S[Python strategy] --> B[Backtest]
    S --> L[Live run]
    B --> H[Simulated fills]
    L --> P[Paper fills]
    L --> E[Exchange fills]
```

The same Python strategy can run against historical or live data. A backtest can also use a [Rust port](https://ohlryn.github.io/ohlryn/rust-providers/) of the strategy. Shared test scenarios compare the Python and Rust engines.

| Scenario | How Ohlryn handles it |
| --- | --- |
| Two strategies share 100 in cash | If the first spends 70, the second has 30 left before costs. [Shared accounts](https://ohlryn.github.io/ohlryn/design/#multiple-strategies-share-one-account) |
| One candle hits a stop at 95 and a target at 105 | A low of 94 and a high of 106 leave the sequence unknown. The backtest checks the stop before the target. [Event order](https://ohlryn.github.io/ohlryn/execution-policy/) |
| The connection drops after submission | On restart, the bot checks the original order ID and the amount already filled to avoid a duplicate order. [Order recovery](https://ohlryn.github.io/ohlryn/live-execution/#order-identity-and-state) |

## Quick start

Run two strategies on synthetic prices. You need Git and Python 3.12 or later. The example runs locally without an exchange account or API keys.

On macOS or Linux, run the following in a terminal. For Windows, see [installation](https://ohlryn.github.io/ohlryn/guide/installation/).

```bash
git clone https://github.com/ohlryn/ohlryn.git
cd ohlryn
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .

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

The first trade lost **7.11 USDT before costs** and **11.91 USDT after costs**. [Follow the 4.80 USDT difference](https://ohlryn.github.io/ohlryn/guide/reading-results/#follow-the-first-trade) in `runs/walkthrough/data/trades.parquet`.

Read the saved run without repeating the backtest.

```bash
ohlryn report runs/walkthrough --definition generic-summary
ohlryn report --list
```

To repeat the backtest, choose a new `--run-id` and pass the printed artifact path to `ohlryn report`.

## Build your own project

With the virtual environment active, run `ohlryn init my-project` outside the checkout. It creates a separate Git repository with sample strategies, data and configuration.

- [Write a strategy](https://ohlryn.github.io/ohlryn/guide/writing-a-strategy/) · [Prepare data](https://ohlryn.github.io/ohlryn/guide/data/) · [Configure a backtest](https://ohlryn.github.io/ohlryn/guide/configuration/)
- [Check supported markets and limits](https://ohlryn.github.io/ohlryn/#current-support) · [Trading calendars](https://ohlryn.github.io/ohlryn/trading-calendar/) ([source](docs/trading-calendar.md))
- [Try paper trading](https://ohlryn.github.io/ohlryn/guide/live-trading/#paper-trading) · [Monitor a bot](https://ohlryn.github.io/ohlryn/guide/monitoring-and-notifications/)

**Live orders are disabled by default.** Before connecting an account, review the [live trading requirements](https://ohlryn.github.io/ohlryn/guide/account-and-trading/). To install the optional connectors from the repository root, run `python -m pip install -e '.[live]'`.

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

See the [strategy loader](https://ohlryn.github.io/ohlryn/strategy-loader/) for discovery rules and diagnostics.

</details>

<details>
<summary>Installation and package contents</summary>

Ohlryn is in pre-alpha. Use the source install above. Once a stable release is on PyPI, you can also run `python -m pip install ohlryn`. The walkthrough requires the repository examples.

The public repository includes synthetic examples, the Python CLI and the [Rust candle engine](crates/ohlryn-engine/README.md). It excludes private trading strategies, account credentials and production settings. Your project supplies its own [Rust strategies][rust].

</details>

## Contributing and license

[Contributing](CONTRIBUTING.md) · [Contributor agreement](CLA.md) · [Security](SECURITY.md) · [Code of conduct](CODE_OF_CONDUCT.md) · [Changelog](CHANGELOG.md)

[AGPL-3.0 with an additional permission for external strategies](LICENSE) · [Third-party notices](NOTICE)

Ohlryn is research and execution software. It provides no investment advice and comes without warranty.

[rust]: https://ohlryn.github.io/ohlryn/rust-providers/ "Rust strategies; a strategy project keeps its own"

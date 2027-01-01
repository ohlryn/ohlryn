---
template: home.html
hide: [navigation, toc, footer]
---

# Ohlryn

Ohlryn is a trading framework for strategy research and live trading.

Get the market data you want to test, run a backtest, and connect the strategy
to your account. Watch the running bot on the monitor and receive notifications
through Telegram or another provider.

## Start here

Follow the [user guide](guide/index.md) without an exchange account or API key.

| Step | What you do |
|---|---|
| [Install and create a project](guide/installation.md) | Set up Ohlryn and generate a sample strategy |
| [Get market data](guide/market-data.md) | Download public prices for that project |
| [Run a backtest](guide/backtesting.md) | Review trades, profit and loss, and costs |
| [Edit the strategy](guide/writing-a-strategy.md) | Change a rule and test it on the same prices |
| [Try paper trading](guide/paper-trading.md) | Run the revised strategy on current prices with simulated orders |

For live trading, see [account setup](guide/account-and-trading.md) and
[monitoring and alerts](guide/monitoring-and-notifications.md).

## Current support

Ohlryn is pre-alpha. Research support and live venue support differ:

| Use | Included support | Boundary |
|---|---|---|
| Historical research | Crypto feather and equity parquet inputs; cash/cross/isolated margin | A cash account runs at leverage 1 with no short |
| Market data download | [Binance, Bybit, OKX and Hyperliquid](guide/market-data.md) sources | Markets and history coverage depend on the source |
| Built-in live trading | Binance USDⓈ-M and Bybit V5 futures; KIS US stocks (cash account, limit orders) | No built-in crypto spot live connector |
| Rehearsal | Built-in Binance USDⓈ-M testnet | Bybit testnet needs a custom connector |
| Offline examples | Synthetic data and a teaching connector | No realistic paper exchange or market-edge evidence |
| Observation and deployment | Monitor and operator commands served by the run, trade/cost records, `deploy`/`rollback` commands | Server provisioning and network exposure are yours to set up |

`verified_run` compares selected research and live settings. It cannot certify a matching engine build, account or investment suitability. [Scope of live checks](guide/live-trading.md)

## Reference documents

The following documents give exact field rules, supported behavior and calculation
methods. Read them as needed while following the [guide](guide/index.md).

## Writing and running a strategy

- [Strategy source contract](strategy-contract.md) — canonical imports,
  callbacks, injected services, compatibility inventory, and capability states.
- [External strategy loader](strategy-loader.md) — trusted workspace source,
  deterministic catalog diagnostics, and explicit class selection.
- [Indicator reference](indicators.md) — the complete 55-callable public
  surface, required OHLCV inputs, parameters, returns, and causal warm-up
  behavior.
- [Backtest engine](backtest-engine.md) — the executable backtest, with the
  fixed per-candle stage order, pandas DataFrame strategy callbacks,
  point-in-time signals, next-open fills, deterministic artifacts, and
  fail-closed unsupported scope.

## Configuring a run

- [Configuration, account and costs](config-and-account.md) — what one resolved
  configuration states, and the vocabulary it states it in.
- [Backtest config JSON Schema](backtest-config-schema.md) — versioned Complete
  config, Profile config, and Strategy config resources plus schema/runtime
  boundaries.

## What the engine decides

- [Execution policy and stage order](execution-policy.md) — the order stages
  resolve in within one candle, and why liquidation precedes a declared stop.
- [Mark and liquidation policy](risk-kernel.md) — marking policies,
  maintenance margin, and what a breach means under each margin policy.
- [Cost accounting kernel](cost-kernel.md) — proportional commission and
  slippage, funding, and the cost ledger.
- [Trade runtime contract](trade-runtime-contract.md) — canonical runtime
  model parity, legacy codec fallbacks, and excluded consumer-specific behavior.
- [Read-only allocation kernel](allocation-kernel.md) — arbitrary Python target
  strategies, completed-period context, and deterministic integer dry-run intents.
- [Allocation backtest loop](allocation-backtest.md) — the calendar a rebalancing
  portfolio walks, next-open fills, declared forced defense, turnover costs, and
  what stops a run.

## Data in, artifacts out

- [Candle inputs](candles.md) — the immutable candle and frame contracts every
  data source normalises into.
- [Market data contract](market-data.md) — canonical CandleFrame identity,
  interval-complete reads, strategy DataFrame projection, source adapters,
  historical/live lifecycle, and application query boundary.
- [Market data acquisition](market-data-acquisition.md) — obtaining public
  exchange candles and derivative series into that same layout: verified
  archives, current REST contracts, and how absence, failure and gaps are kept
  apart.
- [Trading calendar runtime](trading-calendar.md) — canonical profiles,
  order-eligibility and next-open semantics, candle-overlap filtering, and
  library-backed NYSE holiday and early-close boundaries.
- [Run artifacts and randomness](run-artifacts.md) — what a published run
  attests, how it is stored, and the seed contract.
- [Run artifact reporting](run-artifact-reporting.md) — strict v1 artifact
  reading, immutable canonical report inputs, scalar and structured metric
  values, and the query-time metric-set definitions registered over them.

## Trading live

- [Live exchange access](live-exchange.md) — authenticated connector transport,
  normalized venue observations, and reconnect behavior.
- [Live execution lifecycle](live-execution.md) — canonical order identity,
  monotonic cumulative fills, fail-closed cancellation, checkpoint recovery,
  and stateless query/command boundaries.

## Choosing parameters

- [Walk-forward windows](wfa-windows.md) — the declared inputs a window plan is
  a function of, why each window's run loads its own history, midnight
  boundaries, and what a truncated tail is labelled rather than refused for.

- [Walk-forward search](wfa-search.md) — what a search may try, how a winner
  is chosen, the four comparisons and what their numbers do not carry, and the
  schedule and witness that come out.

## Validation

- [Generic validation tools](validation-tools.md) — Monte Carlo trade
  resampling and candle perturbation, the mechanism/policy boundary that keeps
  risk cutoffs out of the package, and the seed contract.

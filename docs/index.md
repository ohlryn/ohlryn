# Ohlryn

Ohlryn is a research-to-live trading framework for external strategies.

New here? The [backtest guide](guide/index.md) walks one strategy from install
to reading its results. The documents below are the contracts that guide links
to: what is true, stated normatively, for when you need the exact rule.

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
- [Mark and liquidation risk kernel](risk-kernel.md) — marking policies,
  maintenance margin, and what a breach means under each margin policy.
- [Cost accounting kernel](cost-kernel.md) — proportional commission and
  slippage, funding, and the cost ledger.
- [Trade runtime contract](trade-runtime-contract.md) — canonical runtime
  model parity, legacy codec fallbacks, and excluded vector-only behavior.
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
  a function of, the warm-up budget the first window opens past, midnight
  boundaries, and what a truncated tail is labelled rather than refused for.

- [Walk-forward search](wfa-search.md) — what a search may try, how a winner
  is chosen, the four comparisons and what their numbers do not carry, and the
  schedule and witness that come out.

## Validation

- [Generic validation tools](validation-tools.md) — Monte Carlo trade
  resampling and candle perturbation, the mechanism/policy boundary that keeps
  risk cutoffs out of the package, and the seed contract.

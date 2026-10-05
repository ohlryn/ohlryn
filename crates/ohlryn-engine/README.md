# ohlryn-engine

A pure-Rust port of the candle loop in the canonical Python backtest engine
(`ohlryn.backtest.engine`). It is a library for building a native execution
provider — see [backtest execution providers](../../docs/backtest-backends.md) —
not a provider itself: it has no Python bindings, no strategy catalog, no config
parser and no file reader.

## What the crate owns

| Module | Contents |
| --- | --- |
| `backtester` | `Backtester`, `BacktestConfig`, `StrategyConfig`, the candle loop, parameter-schedule variants |
| `position_manager` | Positions, orders, fees, slippage, funding accrual, margin and equity bars |
| `strategy` | `IStrategy` and the callback contexts it receives |
| `portfolio` | The portfolio rebalance stage and the target types a portfolio strategy declares and returns |
| `quantity` | Portfolio quantity arithmetic in Python's decimal context, and lot rules |
| `trade` | `Trade`, `Order`, `EquityPoint`, `GridEntry`, entry and take-profit results |
| `candle_cache` | Per-(pair, strategy) arrays aligned to the run timeline |
| `data` | `DataFrame`, `merge_informative_pair`, `resample_ohlcv`, funding series lookup |
| `indicators` | The indicator functions strategies compute their columns with |
| `risk_manager` | `RiskManager`, the engine-facing questions of the Python risk-service protocol |

## What the caller supplies

The loop reads nothing from disk. A caller:

1. resolves the run (instruments, window, costs, margin) into a `BacktestConfig`;
2. loads candles into one `DataFrame` per pair, merges informative timeframes
   and calls `Backtester::analyze_data` (or computes the signal columns itself);
3. passes every futures pair's funding series with `with_funding_series` when
   funding is enabled — a missing series is an error, never a zero rate;
4. computes parameter-schedule variants with `schedule_variant_params` when a
   strategy has a schedule;
5. for a portfolio strategy, passes each pair's lot step and minimums with
   `with_quantity_rules` (a pair without one trades continuous units) and the
   series its `PortfolioData::additional_data` declares with
   `with_auxiliary_frames` -- a declared series missing is an error;
6. runs with `run_with_analyzed_data`, `run_with_analyzed_variants` or
   `run_analyzed` (the last also takes an optional `RiskManager`).

History before `start_date` is the caller's to load: `Backtester::history_start`
gives the earliest bar the canonical warm-up budget asks for. The budget is the
strategy's `required_history_bars` setting, carried on `StrategyConfig`
(`RequiredHistoryBars::Uniform` or `::PerTimeframe`), resolved by
`resolve_warmup_budget` to `max(DEFAULT_WARMUP_BARS, required)` bars of the primary
and every stored informative timeframe. `IStrategy` has no `warmup_bars`: a
strategy states its history in its settings, as in the Python engine.

## Staying in step with the Python engine

`tests/python_parity.rs` replays `tests/fixtures/python_parity.json` — candles,
funding, strategy rules and the trades and equity bars the Python engine
produced for them — through a Rust strategy with the same rules and requires
the recorded trade fields, exit reasons and every equity bar to agree. The
scenarios cover signalled entries and exits, initial and trailing stops, full
take profits, additions, costs, funding, isolated liquidation of longs and
shorts, ranked entries under an open-trade budget, several strategies on mixed
timeframes, partial take profits, a cross liquidation pending across steps and
per-strategy costs, and portfolio targets: new slots under a budget the account
can only partly fund, resizes up and down, dropped and flipped slots, lot steps
and minimums leaving dust, cycles skipped for history, undecidable, kept or in
cash, transactions retried within their budget, a cycle lost to a liquidation
and a portfolio beside a signal strategy, a parameter schedule across windows
with a gap and a tail, an informative timeframe joined over missing base
candles, grid levels filling and adding, and a `RiskManager` closing positions
and scaling or refusing entries. The repository's Python suite
(`tests/test_rust_engine_parity.py`) reruns the same scenarios and requires the
file to still match the Python engine, so a change to either loop fails one side
until the other agrees.

When a Python engine change is intended to move those results, rewrite the
fixture from the repository root and make the Rust loop agree with it:

```bash
uv run python -m tests._rust_engine_parity
cargo test
```

## Building

Rust 1.85 or newer (edition 2024). From the repository root:

```bash
cargo test
```

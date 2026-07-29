# Ohlryn

Research-to-live trading framework for external strategies.

Ohlryn is the clean extraction target for the trading engine currently being
separated from `vector-backtester`. This repository starts private while the
engine boundary, examples, documentation, and monitoring client are scrubbed for
public release.

## Scope

- Python core package and CLI
- External strategy interface
- Backtesting, validation, dry-run/live execution
- Personal monitoring client
- English canonical docs with Korean translations

## Not Included

- Real strategy code or parameters
- Private research reports and results
- Production deployment scripts
- Allocation, refresh, or rejudge decision rules
- Private risk thresholds or live operations runbooks
- Rust strategy acceleration remains in `vector-backtester` as a private extension

## Development Status

Pre-alpha. The executable backtest runs one or more external strategies over one
or more instruments on a single shared timeframe, with same-currency cash, cross,
or isolated margin; long or short entries; strategy parameters injected from the
configuration, per instrument where declared; and a local OHLCV input in JSON,
feather, or parquet. It executes every public trading-calendar profile by
filtering candles into the declared session at load time.

Each strategy and instrument still completes exactly one entry-to-exit cycle,
scheduled parameters do not yet execute, and open-interest and taker-volume
inputs are unsupported. These are the current implementation limits; `## Scope`
above states the intended range, and the two should not be read as the same
thing.

## Trading calendar runtime

The public runtime resolves four canonical, versioned profiles:
`always_open`, `us_rth`, `cme_globex`, and `off_us_rth`. It evaluates
order-eligible instants, finds DST-aware next openings, and filters candle
intervals by half-open session overlap. See the
[trading calendar contract](docs/trading-calendar.md) for exact metadata,
imports, boundaries, and unsupported holiday behavior.

## External strategy discovery

Ohlryn can build an immutable startup catalog from trusted local Python files
under an explicit `workspace/strategies` directory. Discovery is recursive,
does not follow nested directory symlinks, and requires the caller to select a
strategy class explicitly:

```python
from pathlib import Path

from ohlryn.strategy import IStrategy, StrategyLoader, WorkspaceStrategySource

source = WorkspaceStrategySource(Path("/absolute/path/to/workspace"))
catalog = StrategyLoader(IStrategy).load(source)
strategy_type = catalog.select("MomentumStrategy")
```

Import failures, files without strategies, invalid classes, and duplicate
class names remain visible through `catalog.diagnostics` or selection errors.
Strategy files are trusted code and execute during import. Loader discovery is
still a separate startup boundary and retains trusted namespace and symlink
helper compatibility; the narrow runner composes a stricter attested execution
profile explicitly. See the [strategy loader contract](docs/strategy-loader.md).

## Causal bar-event toy tracer

The committed fixture under `examples/event-driven-toy` is runnable from any
working directory when every path and reproducibility input is explicit:

```bash
ohlryn backtest \
  --config /absolute/path/to/ohlryn/examples/event-driven-toy/config.jsonc \
  --workspace /absolute/path/to/ohlryn/examples/event-driven-toy/workspace \
  --strategy-class PublicToyStrategy \
  --data /absolute/path/to/ohlryn/examples/event-driven-toy/candles.json \
  --output /absolute/path/to/output \
  --run-id public-toy-run \
  --created-at 2026-01-02T00:00:00Z \
  --build-version docs-example \
  --seed 7
```

The expected canonical v1 artifact (`manifest.json` plus indexed raw JSONL
datasets under `data/`) is committed beside the fixture. The three
strategy callbacks preserve the existing vector-backtester Python strategy
surface by receiving and returning pandas DataFrames. Strategies can therefore
use vectorized `rolling`, `shift`, and column operations while adding boolean
`enter_long` / `exit_long` signal columns. Each callback receives only the
current candle prefix, and a signal can fill only at the next candle open. This
toy prefix loop proves causality, not full-history vectorized performance.
Unsupported multi-strategy/instrument, short, adjustment, stop/take-profit,
grid/ranking, funding/liquidation application, and reaggregation inputs fail
before execution.
The runner also requires a canonical non-symlink `workspace/strategies` tree of
ordinary source modules and regular packages; namespace packages, symlinked
sources, and non-source local loaders fail before callbacks or artifacts.
See [the exact tracer contract](docs/event-driven-toy.md).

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

Pre-alpha extraction scaffold.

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
Strategy files are trusted code and execute during import. This loader does not
provide callback execution or a backtest engine yet; see the
[strategy loader contract](docs/strategy-loader.md) for the exact boundary.

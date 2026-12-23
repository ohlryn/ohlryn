# Changelog

This file records user-facing changes to Ohlryn. It follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and uses
[PEP 440](https://peps.python.org/pep-0440/) version identifiers.

## [Unreleased]

### Fixed

- Portfolio rebalances close a dropped or flipped futures holding worth less
  than the exchange's minimum order value with a reduce-only order instead of
  keeping it. Both backtests follow the same rule, so results can change for
  runs that declare `min_notional`.
- A live rebalance that has to keep a holding outside its target ends
  `INCOMPLETE` and names it instead of reporting `COMPLETE`.

## [0.1.0a1]

<!-- Add the release date when cutting the first public alpha. -->

### Added

- First public alpha of the Python trading framework.
- CLI commands to check an installation, initialize a workspace, and run the
  bundled example backtest.
- A Python strategy interface and configuration guides for research and
  live trading.

[Unreleased]: https://github.com/ohlryn/ohlryn/compare/v0.1.0a1...HEAD
[0.1.0a1]: https://github.com/ohlryn/ohlryn/releases/tag/v0.1.0a1

# Changelog

This file records user-facing changes to Ohlryn. It follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and uses
[PEP 440](https://peps.python.org/pep-0440/) version identifiers.

## [Unreleased]

### Changed

- New backtests record commission and slippage on each fill and funding on each
  trade. Trade results and PnL calculations are unchanged.
- The browser report shows requested and filled prices separately and breaks
  down each trade's costs. Runs recorded before this change show the total cost
  and mark the missing parts "Not recorded". Rerun the backtest to fill them in.

## [0.1.0a4] - 2027-01-02

### Added

- `ohlryn backtest` accepts one config path directly, as in
  `ohlryn backtest configs/my-strategy.jsonc --report`. `--config` still works,
  including repeated and multiple paths, and `--data` still overrides the data
  directory. Passing both a direct path and `--config` is an error.

### Changed

- The `ohlryn init` instructions, starter README and first-run guides use the
  direct path and omit `--data`, because a new project already reads and writes
  its own `data` directory.

## [0.1.0a3] - 2027-01-01

### Added

- `ohlryn init` creates an editable Python strategy, a config for public market
  data and a README with commands to download candles and open a report. The
  synthetic examples and deployment configuration remain available. The first
  commit can use a fallback identity when Git user details are missing.
- A GitHub issue form collects feedback from the first run.

### Changed

- The README and bilingual docs introduce Ohlryn with a real report from a
  synthetic run and a shared four-command PyPI quickstart. The guides cover
  public prices, editing a strategy and paper trading. CLI help groups commands
  for getting started, research and operations.
- The browser report and docs use the new Ohlryn branding, and the console has
  a matching tab icon. The report uses clearer date and month labels, moves
  accounting notes to the bottom and puts the JSON download next to the tabs.
- The starter README identifies the legacy `crossover-spot` file as a long-only
  synthetic perpetual futures example.

### Fixed

- Terminal backtests use the browser report's net trade PnL, win rate and
  profit factor. In the synthetic walkthrough, total PnL changes from
  `+2,912.0` to `+2,767.5` and PF from `410.53` to `233.44` because commission
  and funding are included. Groups without losing trades show `no loss`.
- Calmar uses CAGR divided by the close-marked drawdown before display rounding.
  In the walkthrough it changes from `94.59` to `28.33`. The cost line separates
  commission (`-23.3`) and slippage (`-7.2`), previously combined as `-30.6`.
- The win-rate test counts wins from unrounded net results and reports which
  side of 50% the evidence supports. The CAGR confidence interval warns about
  small samples. Table headings and month names are in English, and saved runs
  print a command to open the report. Trades, returns and run artifacts are unchanged.
- Strategy charts initially fit the available candles and keep the same view
  when older candles load. The report keeps the asset line visible above the
  high-water mark, improves Full range button contrast and distinguishes
  rising and falling candles in the volume chart.
- The documentation site serves its linked JSON Schemas.

## [0.1.0a2] - 2027-01-01

### Added

- Clean Python distributions record their source commit, including wheels
  rebuilt from the source distribution. Rust providers load when their source
  commit matches, and `ohlryn doctor` reports a mismatch.
- `build-candidate` can use the Ohlryn wheel pinned by version and SHA-256 in
  `uv.lock`. It checks the installed engine against that wheel before sealing
  the candidate.

## [0.1.0a1] - 2027-01-01

### Added

- First public alpha of the Python trading framework, installable from PyPI.
- A Python strategy interface, candle and allocation backtests, and reports
  from saved runs.
- A CLI that checks the installation and creates a starter project with
  synthetic data, example strategies and backtest configurations.
- Paper trading and live execution, with optional exchange connectors.
- Bilingual guides for strategy research, backtesting, and live operation.

- Live runs log one status line a minute in `bot.log` at the level of their
  worst unresolved problem, log new problems at once, and log each recovery once.
- `scripts/query_live_trace.py` reads gzip trace files and prints per-minute
  counts of routine work with `--rollups`.
- `keep_rollbacks` under `[servers.NAME]` in `deploy.toml` makes `deploy apply`
  remove old runtimes once the new version has started. It keeps that many
  rollback versions of the deployed bot and everything other bots use. Without
  the setting nothing is removed. `ohlryn deploy cleanup-preview` shows what the
  next deploy would remove, and its size.

- `[candidate] backtest = false` in `deploy.toml` seals candidates without a
  verification backtest. The build only assembles the strategies on local data. A bot
  deployed from such a candidate opens orders while its installed settings, strategy
  source, engine and packages match the sealed candidate, checked at every start.
  `deploy plan`, `live doctor` and the deploy receipt say that no backtest ran. The
  default is unchanged, and `live run` without a candidate still needs a backtest.

- `ohlryn deploy remove-check-runtime` shows, and with `--yes` removes, the runtimes
  earlier builds left under `verify-runtime/` on the server.

- `ohlryn deploy plan --candidate DIGEST --json` prints what differs from the running
  bot, whether it runs, and why `deploy apply` would refuse.

- `ohlryn deploy status --bot NAME` checks a deployed bot at any later time without changing
  it: whether it is up, runs the candidate, restarted by itself or logged errors, since
  `--since` if given. It exits 1 on a problem and 2 when something could not be verified.

### Changed

- `deploy apply` compares the candidate with what the bot runs. It leaves a bot that
  runs the same engine, strategies, packages and settings alone unless `--restart` is
  given. It refuses to start a stopped bot without `--start`, and to drop a running
  strategy without `--remove-strategies`.
- `build-candidate` no longer installs a runtime or imports strategies on the
  server. It checks that the server holds the market data the candidate reads, and
  adds data only when some is missing. The candidate and `deploy plan` record just
  that. Installation and strategy imports are checked by `deploy apply` before the
  old bot stops, as before; that check now also loads the operator server.
  Candidates built earlier still deploy and roll back.
- `deploy apply` finishes sooner. New candidates compile their dependencies once,
  when the environment is installed, and starting a release no longer compares
  every installed file with its record; installing still does. The candidate is
  registered and activated in one step after the assembly check, and a bot whose
  safety latch is already recorded skips the arming step. The first deploy of a
  new candidate installs its dependency environment once more. A changed file is
  no longer reported at startup.
- `build-candidate` in an `ohlryn.toml` project uses the package versions in the
  project's `uv.lock` for both the local check and the server. It stops when the
  lock is stale or lacks a package the candidate needs, and lists what to add.
  Projects that list plain `ohlryn` need `uv add "ohlryn[deploy]"`; `ohlryn init`
  now writes it. Without a `uv.lock`, versions are still chosen afresh and the
  output says so.
- Live traces combine routine successful work into per-minute rows and count
  history reads postponed by the request budget on their account audit. Closed
  trace files rotate at 16 MiB, are compressed, and are kept for 30 days within
  512 MiB. Dated trace files from earlier versions are no longer removed.
- `capital_weight` caps a portfolio rebalance only when its quantities are sized.
  A price rise while orders go out no longer stops or cuts the round as long as
  the free balance pays for the rest, and no instrument is bought past its sized
  quantity. A market round short of funds stops with the amounts needed and
  available, and retries on the balance at that time. Before upgrading, check
  portfolio targets left `INCOMPLETE`: the new engine can resume their remaining
  orders. Backtest rounds that finish within one candle are unchanged; a round
  short of funds now sends no opening or increase instead of some of them.

### Fixed

- A first deploy to a new server that fails before its release is installed no
  longer makes every later deploy fail with `refuse unmanaged runtime root`.
- `build-candidate` includes stored open interest, taker volume and funding in the
  data its local backtest reads. Before, a strategy that loads them, such as the
  one in the `ohlryn init` demo, failed at the backtest. Files on the server are
  not touched.
- Portfolio rebalances close a dropped or flipped futures holding worth less
  than the exchange's minimum order value with a reduce-only order instead of
  keeping it. Both backtests follow the same rule, so results can change for
  runs that declare `min_notional`.
- A live rebalance that has to keep a holding outside its target ends
  `INCOMPLETE` and names it instead of reporting `COMPLETE`.
- `build-candidate` no longer fails with `server market data incomplete` when the
  server lacks only the first candle an instrument was listed in, or the funding
  settled inside it. Both are sent from the local files.
- `build-candidate` no longer downloads all market data again on every build when the
  server already holds what the candidate reads.
- Two first candidate builds started at once against a new store no longer fail
  with `refuse unmanaged runtime root`; one waits for the other.

[Unreleased]: https://github.com/ohlryn/ohlryn/compare/v0.1.0a4...HEAD
[0.1.0a4]: https://github.com/ohlryn/ohlryn/compare/v0.1.0a3...v0.1.0a4
[0.1.0a3]: https://github.com/ohlryn/ohlryn/compare/v0.1.0a2...v0.1.0a3
[0.1.0a2]: https://github.com/ohlryn/ohlryn/compare/v0.1.0a1...v0.1.0a2
[0.1.0a1]: https://github.com/ohlryn/ohlryn/releases/tag/v0.1.0a1

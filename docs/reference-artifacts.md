# Hourly reference backtests

A reference is a historical simulation for one configured strategy, not live
RiskManager state. The producer is Vector; Ohlryn owns identity, market-data
coverage and the Console reader. Deployment never starts a simulation in the
Console process.

## Version 2 contract

The deployment declares a directory unique to its serving runtime, for example
`data/references/redacted_7a6a475244eadee5/`. It contains `<strategy_id>.ref.json`; runtime and
strategy IDs must be safe single path components. The document contains:

- `schema_version: 2` and `identity`, produced by
  `ohlryn.reference.build_reference_identity(bot_document, runtime_id, strategy_id)`.
- Identity includes runtime ID, exchange/market, strategy ID/class, timeframes,
  parameters (including pair parameters and the complete parameter schedule),
  instruments or dynamic universe selector, and a SHA-256 fingerprint of the
  simulation-relevant bot/strategy settings. Account, costs, capital allocation,
  execution, mark and liquidation settings participate. Credentials, physical
  paths, live order enablement, verification receipt paths and RiskManager policy
  do not. Dynamic registry membership is evidence, not the live selector identity.
- `data_start` and `data_end` describe the actual candle coverage used by the run.
  `data_end` is the UTC **close boundary** of the last fully covered primary bar,
  never the time of the last trade. Per-series coverage records include venue,
  pair, timeframe, last open/close and completeness, including informative bars.
- `generated_at` is publication time. `coverage` records acquisition/validation
  evidence and the requested as-of boundary; it cannot be inferred from trades.
- `trades`, `equity_curve`, `trade_mdd` and optional `risk_managed_trades` retain
  their existing shapes. A flat, complete run with no trades is valid.
- A failed refresh records its failure separately and exits nonzero. It does not
  replace a valid result with an apparently successful stale simulation.
  Publication uses an atomic file replacement.

A consumer checks identity before exposing performance or trades. Legacy files
without identity/coverage are `unverified`; a different identity is `mismatch`;
coverage behind the required boundary is `stale`; incomplete or failed acquisition
is unavailable with its reason. Metadata (last data end and generated time) stays
visible for rejected files. A bad file affects its strategy only.

## Hourly freshness

The producer captures one UTC as-of instant per refresh. Only fully closed bars
are requested/used. Freshness compares every required series with its expected
completed boundary, not generated time, trade count or requested history length.
The Console allows the hourly producer one hour plus fifteen minutes of completion
time: calculate the required close boundary from `now - 75 minutes`, floored to
each timeframe. A future boundary or a forming candle is invalid. Longer outages
remain stale even when the producer rewrites a file.

Already complete closed data requires no candle download. Missing tails/interior
holes are requested through Ohlryn acquisition; HTTP/API failures and unresolved
gaps remain failures. The exception is a hole the venue answered for: every
source answered and it lies between two candles the venue published. The series
row records it as `source_gaps` (inclusive open-time spans), and the backtest --
its checkpoint included -- steps over it, so a daily refresh continues from the
checkpoint rather than replaying the whole history. Funding uses source observation evidence, never an invented
fixed settlement cadence. A hash-bound sidecar records each successfully queried
funding interval. An unverified legacy file triggers a full interval query into
an empty temporary store; subsequent runs reuse verified intervals and fetch
only their missing suffix. Failed queries never extend observation coverage,
and changed file contents invalidate the evidence. No paid data acquisition is
part of this change.

## Flat point

`refresh.flat_point` records where a later refresh could restart rather than
replay the whole history. It is the latest bar every strategy acts on after
which the run held no position, and after whose next such bar it still held
none, with nothing filled in between. The second condition exists because a
restart does not read its first bar's signal: the bar after it must be one
where nothing happened. A grid ladder resting while flat does not count as
open: with no position the engine computes the ladder again on the next candle.

The record holds that bar's `timestamp` (its open), the account `equity` there
(all realized), and what restarting there assumes: `producer_fingerprint`
(engine, runner and strategy source), `identity_fingerprint` (simulation
settings) and `history_fingerprint`, a digest of every stored candle and funding
row opening at or before `timestamp`. `null` means the run had no such bar, for
example a position held from its second bar to the end, or a checkpoint resume
that held one through all it replayed. Readers that do not know the field
ignore it.

A strategy without its own checkpoint restarts there when new data arrives: a
fresh engine and strategy run from `timestamp` with `equity` as cash, loading
the strategy's warmup (`max(1000, required_history_bars)`) before
it. What was published up to the flat point is kept, the run's trades follow
it with their order numbers continued, and drawdown is recomputed over the
joined curve. The refresh logs `FLAT_RESUME_SUCCESS reason=flat_point:<timestamp>`.
It replays everything instead, and says why, when the flat point is missing,
`null`, malformed, more than 30 days old, recorded by another producer or under
other settings, or when any stored row at or before it has changed.

The first restart for a producer also runs the full replay and publishes that,
recording `refresh.flat_restart_verified` only if the two match exactly. After
that the existing weekly audit compares them. A mismatch either time writes the
existing resume-policy latch, and that strategy replays in full until the
producer changes.

## Dynamic historical universe

A selector-only strategy (no fixed `instruments`, only
`live.instrument_universe`) uses the current strategy parameters and selector,
with the historical cohort its candidate was verified on: the members the build
resolved from local candles and classification evidence, active **and
delisted**, which the release carries beside the bot document as
`payload/candidate/universe-membership.json`. The refresh reads them from the
directory of the `--config` document, so a server whose data holds no listing
files or classification metadata references the same cohort. Record the sorted
members, their digest and the membership source (document and strategy id,
not file bytes: the file names every selector-only strategy in the bot) under
basis `candidate-membership-cohort-v1`, plus per-instrument candle coverage.
The existing engine sees only bars available at simulation time (including its
history requirement); an instrument with no bar at that time is not a
candidate. The cohort must never be replaced by today's active registry or by
the host's local store: a missing membership file or strategy entry fails the
refresh, naming both. Which members have delisted is decided at refresh time by
the rule a fixed list follows (the stored candles trail the newest pair by more
than the backtest's delisting threshold **and** the venue no longer lists the
pair); delisted members end at that recorded historical boundary, active
members must reach the requested completed bar. The cohort changes only with a
new release; an instrument the live selector adds after the build is traded
live but not referenced until the next candidate.

## Console

Performance shows reference trade count, realized maximum drawdown (`trade_mdd`),
reference equity/peak, data coverage and generation times separately from live
risk state/drawdown. Bot Detail keeps the existing reference trade overlay and
provides reference trades through the existing authenticated `/risk_status`
query. No removed backtest execution routes return. A disabled RiskManager does
not hide reference results. Rejected references show reasons and timestamps and
never contribute normal-looking performance or trade overlays.

## Synthetic migration regression

`tests/fixtures/reference/synthetic-22-instances.json` exercises 22 neutral
strategy instances across ten synthetic bots. Seven rows deliberately differ by
venue, parameters, or missing historical-universe attestation. The fixture owns
only the public comparison shape; private project strategy names, parameters,
paths, hosts, and observations remain in the strategy project that owns them.

Tests separately cover both no-recent-trade and genuinely stale data cases.

# Hourly reference backtests

A reference is a historical simulation for one configured strategy. The producer is Vector; Ohlryn owns identity, market-data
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
  paths, live order enablement and verification receipt paths do not. Dynamic registry membership is evidence, not the live selector identity.
- `data_start` and `data_end` describe the actual candle coverage used by the run.
  `data_end` is the UTC **close boundary** of the last fully covered primary bar,
  never the time of the last trade. Per-series coverage records include venue,
  pair, timeframe, last open/close and completeness, including informative bars.
- `generated_at` is publication time. `coverage` records acquisition/validation
  evidence and the requested as-of boundary; it cannot be inferred from trades.
- `trades`, `equity_curve` and `trade_mdd` retain their existing shapes. A flat,
  complete run with no trades is valid.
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

## Checkpoint fallback memory

When restore fails, the failure reason is retained as a string. The failed
exception handler and session end before a fresh full run begins, and cycles
are collected at that boundary. The old raw/analyzed frames, candle cache and
timeline must not remain reachable through the exception traceback. A reference
holds its previous checkpoint in the existing compact `BacktestCheckpoint`
representation; its decoded continuation belongs to the engine session. After
planning and flat-point selection, the producer keeps only previous refresh
metadata, plus any performance prefix a flat restart actually needs. Publication
still writes the checkpoint before the reference marker and retains the previous
successful generation when calculation fails. Stored JSON and result precision
are unchanged.

Local measurements on 2026-10-14 used CPython 3.12.6 on macOS, three synthetic
instruments with 2400 hourly candles and 24 indicator columns each, and a 2300-bar
checkpoint. One historical close was revised. Each row has two sequential runs
in fresh processes. RSS/USS were sampled every 10 ms; tracemalloc measures Python
allocations separately. Peaks include adapter execution and atomic checkpoint
and performance JSON serialization. All values below are MiB.

| Source and mode | RSS peak | USS peak | Python traced peak |
| --- | --- | --- | --- |
| Baseline full | 175.22–175.94 | 134.34–138.34 | 19.01 |
| Baseline fallback | 189.33–190.97 | 150.88–152.58 | 33.40 |
| Traceback/session fix only, fallback | 157.61–190.34 | 120.19–145.42 | 29.79 |
| All fixes, full | 173.42–175.22 | 137.62–139.42 | 19.00 |
| All fixes, fallback | 176.42–182.33 | 126.83–134.39 | 21.51 |
| All fixes, resume | 181.38–182.45 | 137.44–144.55 | 30.38 |

At the fallback boundary, baseline retained one session, three raw frames,
three analyzed frames, three source frames and one candle cache; all were gone
with the fix. Frame footprints were 345996 / 2016000 / 403200 bytes respectively;
these are logical sizes and may share allocations. Dropping previous performance
released about 1.64 MiB of traced allocations. The saved checkpoint was 2610099
bytes and reference was 800327 bytes on disk. New decoded continuation/history,
serialization and native allocators remain costs; a successful resume also needs
its previous continuation while restoring. RSS varied substantially even when
traced allocations matched. This reduced local fixture does not establish that
the production OOM is resolved or predict an AWS memory limit.
That #394 fixture did not measure weekly audit or production-sized checkpoints.
The separate follow-up below measures strategy boundaries and larger audits.

The [measurement record](measurements/reference-memory-2026-10-14.json) pins the
baseline and records every trial. The final profile models the producer's
metadata-only handoff with `--drop-previous-performance`; a real `refresh_bot`
regression separately verifies that lifetime. Reproduce with a fresh fixture
directory and pass a frozen source directory as `--source-root` for a baseline:

```bash
uv run --all-extras --group test --with psutil==7.2.2 python scripts/profile_reference_memory.py --source-root . --fixture /tmp/ohlryn-memory-example --prepare
uv run --all-extras --group test --with psutil==7.2.2 python scripts/profile_reference_memory.py --source-root . --fixture /tmp/ohlryn-memory-example --mode full --output /tmp/ohlryn-memory-full.json
uv run --all-extras --group test --with psutil==7.2.2 python scripts/profile_reference_memory.py --source-root . --fixture /tmp/ohlryn-memory-example --mode fallback --drop-previous-performance --output /tmp/ohlryn-memory-fallback.json
uv run --all-extras --group test --with psutil==7.2.2 python scripts/profile_reference_memory.py --source-root . --fixture /tmp/ohlryn-memory-example --mode resume --drop-previous-performance --output /tmp/ohlryn-memory-resume.json
```

## Strategy lifetime and binary checkpoints

Each strategy's planning, acquisition, execution and publication has a function
lifetime. Engine/provider cycles are collected before the next strategy starts,
including success, skip and failure. Funding caches keep observation or failure
metadata, preserving one acquisition per equal coverage without keeping frames.
Candle acquisition frames are released before engine execution.

The engine captures continuation once after the simulation loop, **before the
result-only terminal valuation closes open positions**. New snapshots stream the
existing tagged state into a privately owned temporary MessagePack file, using a
1 MiB write buffer plus the largest individual value record. The original engine
state is not expanded into a second complete dict/list tree or a full binary
memory buffer. SHA-256 is updated as bytes are written; native `msgpack_v2`
needs no additional JSON checksum pass. Big integers and float bits are preserved.
`BacktestCheckpoint(payload_json)`, `payload_json`, `to_dict()` and `from_dict()`
retain their JSON behavior, including the legacy logical checksum; the reference
execution's public checkpoint dict remains mutable. These compatibility
projections are computed only on request. Copies share the immutable temporary
file until the last owner is released. Capture/read failures close partial files.
Temporary storage must accommodate the snapshot; RSS measurements do not measure
filesystem cache charged to a production cgroup.
No history is deleted. After restore, the engine drops the old decoded state
while retaining funding evidence needed for its next checkpoint.

Reference results remain `.ref.json`. New checkpoints are generation-named
`.bin` files with a versioned header, generation metadata and SHA-256 integrity.
`refresh.checkpoint_format` selects `msgpack_v2`, `msgpack_v1` or `json_v1`;
older binary and JSON files remain readable. Native v2 reads validate SHA-256
while copying into a private file, so replacing the source cannot alter the
accepted snapshot. Producer, generation, cursor and data evidence checks remain. A damaged, missing or mismatched checkpoint falls back to full.
Publication remains checkpoint-first, and retention covers both extensions.
Changing a generation's format removes its counterpart only after the reference
marker commits; the marker still selects the right file if cleanup is deferred.
The default JSON writer callback and optional binary writer remain compatible.

`capture_checkpoint=True` preserves the engine's default. A disabled producer
and a flat suffix that cannot publish its continuation use `False`, avoiding
capture as well as saving. A flat audit's **full** run keeps capture enabled:
its checkpoint may allow the next refresh to use supported resume.

A weekly/first-flat audit writes the resumed result's complete canonical JSON
into a temporary file, releases its objects, then calculates full. Comparison
checks every character of performance and continuation (or flat point), with no
tolerance. The derived legacy checksum is omitted from this comparison because
all source values are compared and file integrity was already validated. The
fast C JSON encoder is retained; audit projection can still allocate a full JSON
string. Native capture and publication do not use that projection. The mismatch latch still commits before publication,
and a newly latched result does not save an unusable continuation.

Resume indicator preparation uses each timeframe's declared history budget,
`required_history_bars` (1000 where nothing is declared), plus new candles. Old raw-input validation
scans series separately and retains only each required runtime window. A saved
`warmup_boundary_v1` digest checks the last indicator/signal row at the cursor;
a mismatch falls back to full. Older analyzed evidence keeps its original full
prefix check once before upgrading. The boundary check is not a proof about all
future trades: the weekly exact full audit remains required. See the
[engine contract](backtest-engine.md#checkpoint-continuation-python-engine).

The [bounded warmup measurement](measurements/reference-checkpoint-warmup-2026-10-15.json)
compares file-capture baseline `0ba32bc` with bounded resume, using the same
16-pair × 12,000-bar input. Three fresh subprocesses per revision/path measured
time including publication and sampled RSS/USS. Both input checkpoints use v2
binary and identical state/raw evidence; analyzed evidence uses the respective
validation contract. The 11,901-bar prefix leaves 99 new bars, so indicator
input per pair falls from 12,000 to 1,099 rows.

| Path | Seconds, before → after | RSS MiB, before → after | USS MiB, before → after |
| --- | ---: | ---: | ---: |
| Full | 5.35 → 5.32 | 275.44 → 273.34 | 239.95 → 237.81 |
| Resume | 5.06 → 4.67 | 498.95 → 416.67 | 463.42 → 381.22 |
| Weekly audit | 11.76 → 11.66 | 629.41 → 621.97 | 462.39 → 426.50 |

These are medians, with substantial wall-time variance retained in the record.
All measured trade/equity/MDD and continuation-state hashes matched. Regression
tests also compare complete new-format full/resume checkpoints. Full raw-prefix
scans, tagged-history restore and complete funding validation remain; bounded
indicator input does not eliminate their cost. The earlier diagnostic runs,
including an audit timing outlier, are recorded separately because prefix-copy
optimization followed them. Process peaks do not establish a KS cgroup cap.

The [2026-10-15 follow-up](measurements/reference-checkpoint-streaming-2026-10-15.json)
compares buffered baseline `35a9dd3` with file capture. Each row summarizes three
fresh subprocesses on the same original 16-pair × 12,000-bar input, without
tracemalloc. Resume starts from equivalent native binary prefixes (v1 before,
v2 after), prepared outside measurement. Values are medians of wall time and
sampled process RSS/USS peaks; publication is included and parity checks follow.

| Path | Seconds, before → after | RSS MiB, before → after | USS MiB, before → after |
| --- | ---: | ---: | ---: |
| Full | 6.01 → 5.26 | 502.09 → 275.53 | 466.72 → 240.05 |
| Resume | 6.35 → 5.12 | 680.81 → 495.00 | 587.98 → 459.58 |
| Weekly audit | 13.74 → 11.95 | 854.02 → 626.56 | 587.75 → 462.45 |

All performance/continuation hashes matched. Full with no checkpoint measured
4.21 seconds and 274.50 MiB RSS: capture now has nearly the same memory peak,
while about 1.05 seconds of capture/validation/publication overhead remains.
Native resume still decodes tagged history before restoring objects, and audit
still projects canonical JSON, so their peaks remain above a fresh full run.
These process measurements do not establish the operational KS cgroup limit.
Use `--data-version original` for the above full/resume/audit comparison;
`--mode full --no-checkpoint` measures the omission case.

The earlier [measurement record](measurements/reference-strategy-memory-2026-10-14.json)
pins baseline `9d7b431` (#394), source/input SHA-256 and fresh subprocess results.
Both revisions use the same frozen candles and initial legacy JSON checkpoint,
including migration-read costs. Refresh replaces only local acquisition, wraps
histories for weak references, and verifies parity after measurement.

For 6 pairs × 4,000 hourly bars and a 7,782,753-byte input checkpoint (one
sequential trial per revision/configuration):

| Path | RSS MiB, before → after | USS MiB, before → after | Python peak MiB, before → after |
| --- | ---: | ---: | ---: |
| Full | 245.53 → 190.12 | 185.11 → 146.20 | 52.84 → 46.64 |
| Resume | 310.52 → 237.42 | 273.02 → 182.06 | 87.62 → 61.51 |
| Revised-input fallback | 315.41 → 213.67 | 255.27 → 150.70 | 64.62 → 58.42 |
| Weekly audit | 341.08 → 250.62 | 276.00 → 178.30 | 99.65 → 61.50 |
| Public refresh, 1 strategy | 209.41 → 187.75 | 162.03 → 145.17 | 52.90 → 46.67 |
| Public refresh, 3 strategies | 238.95 → 199.84 | 165.06 → 148.25 | 56.64 → 46.71 |

All six performance/continuation hashes matched. At the second/third refresh
boundary surviving previous histories went from two to zero. The larger
16-pair × 12,000-bar weekly audit, with a 58,057,286-byte legacy input, measured
RSS **1256.34 → 855.23 MiB**, USS
**1164.02 → 653.89 MiB**, and Python peak
**687.57 → 431.94 MiB**, with equal hashes.
Its newly published binary checkpoint was 43,650,642 bytes.

With tracemalloc disabled, three sequential large-audit trials measured
**19.05–21.67 → 13.73–17.04 seconds** (median
**19.36 → 14.37 seconds**).
Sampled RSS ranges were **1017.12–1029.67 → 622.23–668.75 MiB**.
No runtime increase was observed in these trials. The earlier Python token
encoder was rejected after it made this workload slower; final results use the
C encoder and direct binary publication.

Phase RSS/USS values are boundary snapshots; tracked peaks include interval
maxima. Tracemalloc and sampling add overhead, so timing trials disable tracing.
Raw data, indicators, timelines, complete continuation state, and canonical
checksum/audit JSON remain costs. Both large traced trials stayed below 2 GiB
locally, but macOS synthetic results do not certify the production KS Linux
cgroup. #394's rollout acceptance remains open; no production data or service
was used or changed.

[MessagePack](https://msgpack-python.readthedocs.io/en/latest/api.html) fits the
checkpoint's heterogeneous nested state. Feather/Parquet suit tabular histories;
using them for the whole checkpoint would require table schemas and reconstruction,
beyond this serialization change.

```bash
uv run --all-extras --group test --with psutil==7.2.2 python scripts/profile_reference_memory.py --source-root . --fixture /tmp/ohlryn-memory-followup --prepare --bars 4000 --pairs 6
uv run --all-extras --group test --with psutil==7.2.2 python scripts/profile_reference_memory.py --source-root . --fixture /tmp/ohlryn-memory-followup --mode refresh --strategies 3 --output /tmp/ohlryn-memory-refresh3.json
uv run --all-extras --group test --with psutil==7.2.2 python scripts/profile_reference_memory.py --source-root . --fixture /tmp/ohlryn-memory-followup --mode audit --no-tracemalloc --output /tmp/ohlryn-memory-audit-time.json
```

Use a new output stem for each refresh run: its publication directory must be
new to avoid cadence skips. Use the same harness and frozen fixture with
`--source-root` pointing at an extracted baseline for comparison.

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
the strategy's warmup (`required_history_bars`, 1000 where undeclared) before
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
reference equity/peak, data coverage and generation times. Bot Detail keeps the existing reference trade overlay and
provides reference trades through the existing authenticated `/risk_status`
query. No removed backtest execution routes return. Rejected references show reasons and timestamps and
never contribute normal-looking performance or trade overlays.

## Synthetic migration regression

`tests/fixtures/reference/synthetic-22-instances.json` exercises 22 neutral
strategy instances across ten synthetic bots. Seven rows deliberately differ by
venue, parameters, or missing historical-universe attestation. The fixture owns
only the public comparison shape; private project strategy names, parameters,
paths, hosts, and observations remain in the strategy project that owns them.

Tests separately cover both no-recent-trade and genuinely stale data cases.

---
title: "Run files"
section: "Analysis and validation"
purpose: "Check which inputs and random seeds are recorded for replay."
---

# Run artifacts and randomness

What a published run attests, how it is stored, and where a seed does and does not belong.

External execution providers add an optional, content-hashed `backend` object
with `name` and `version`. Its absence retains the built-in Python meaning.
See [backtest providers](backtest-backends.md) for compatibility and source
fingerprint responsibilities.

`ohlryn.backtest.RunManifest` records artifact schema version `1`, one safe
run ID, an exact UTC creation timestamp, the Ohlryn package version, a detached
canonical `BacktestSpec` snapshot and its SHA-256 fingerprint, and sorted
strategy, data, schedule and series fingerprint maps. Every strategy payload
must declare a non-empty unique `id`, and strategy fingerprint keys must exactly
equal those IDs. Data fingerprint keys must exactly equal the declared
instrument IDs; v1 records one aggregate normalized `CandleFrame`/data
fingerprint per run instrument.

The manifest records no build version and no seed. Neither is a fact about the
run: the loop consumes no randomness, so a seed recorded here would attest a
number nothing could have used, and a release identity is something only a
caller that has one can state. Observed funding is attested in the existing
`series_fingerprints` map as `{instrument}:funding:8h`; there is no separate
funding fingerprint field. Funding rows are signed settlement events, and the
historical `8h` reader label identifies their path without promising that
settlements have a uniform cadence. A present zero-row file receives an empty
series fingerprint, a missing file is refused before a funded run starts, and a
run with funding disabled opens no file and emits no entry. The config snapshot
records only whether funding was enabled; it has no `fixed_rate` and does not
duplicate the observed rates the series fingerprint covers.

A run that reads source-layered stock data or declared dividends records the
optional `input_sources` map, keyed by `SYMBOL:segment` (`AAPL:1d`,
`SPY:dividends`): the main source, each stored layer's path, sha256 and the rows
it contributed, what filling layers disagreed about, and how bars were adjusted.
A strategy's signal inputs are recorded the same way under
`signal:{exchange}:{source}:{SYMBOL}:{timeframe}` (`signal:us:eodhd:SPY:1d`). A run that reads none of
these writes no such key. See
[Storage by source](guide/data.md#storage-by-source-and-the-one-view-a-run-reads).

Fingerprint-map keys are exact trimmed UTF-8 strings of at most 4096 encoded
bytes; values are lowercase 64-character SHA-256 hex strings. Stable keys reject
every Unicode `Cc` control, including C0, DEL, and C1. Surrogates are rejected as `SpecValidationError` rather than failing
later during serialization. Multiple strategies remain separately keyed rather
than collapsed into one aggregate fingerprint.

`resolve_seed` preserves an explicit seed, including `0`, and resolves 64 bits
from the operating system's cryptographic entropy source when given none. It is
consumed by the validation tools, which genuinely draw randomness.
`derive_child_seed(parent, stable_key)`
is independent of Python hash randomization and iteration order. Its exact v1
preimage is the ASCII domain `ohlryn.backtest.child-seed.v1` plus a NUL byte,
the parent as eight big-endian bytes, the UTF-8 key length as eight big-endian
bytes, and the exact UTF-8 key; the first eight bytes of SHA-256 become the
big-endian child seed. Stable keys are non-empty, trimmed, control-free exact
UTF-8 strings of at most 4096 encoded bytes and are never case-folded or
path-normalized.

`RunArtifact` detaches an in-memory summary plus ordered strict JSON raw
datasets. Canonical persistence is `manifest.json` and every present dataset as
a zstd-compressed Parquet file, `data/<name>.parquet`; the in-memory summary is
deliberately excluded. The closed
manifest content index records availability, canonical path, media type,
record-schema version, SHA-256, row count, and ordering key. The manifest uses
sorted object keys, compact separators, unescaped non-ASCII and finite
numbers; each record dataset is one column per key, sorted by key, with fixed
writer settings. The same artifact therefore produces byte-identical files and
a stable content fingerprint under one pyarrow version.

`LocalRunArtifactStore` is POSIX-only and fails explicitly when directory-FD,
no-follow, and `flock` support are unavailable. It pins an opened non-symlink
root directory, writes the complete canonical tree into an owned sibling
temporary directory,
and atomically renames that complete directory into place. A root-local
exclusive reservation serializes cooperating `LocalRunArtifactStore` writers;
inside that reservation the destination is rechecked before publication. Thus
cooperating writers get atomic visibility and no overwrite: concurrent writes
of one run ID yield one success and one `FileExistsError`, while different run
IDs accumulate. Write or publication failures remove only the writer's owned
temporary directory.

External mutation of the artifact root during a write and crash durability are
unsupported. In particular, this local coordination contract does not claim to
prevent an unrelated process from racing publication with an arbitrary empty
target. The store does not implement a general security boundary or cloud
storage.

The event-driven engine supports `report.run_artifact` and
`randomness.seeded` by requiring an explicit seed and producing this exact local
artifact. The kernel itself remains reusable and storage-agnostic. Existing v1
artifacts can be read into an immutable canonical report model and queried for
any registered metric set described in
[run artifact reporting](run-artifact-reporting.md). Release-lock workflows,
broader performance metrics, WFA orchestration or fitness, and private
assets remain outside the tracer.

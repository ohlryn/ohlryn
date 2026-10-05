# Releases

Until the repository is published, Ohlryn has no tags and no registry releases:
a consumer pins a Git commit, and the version numbers below still move with
the code. Tags, PyPI and crates.io start when the repository is published;
the tag step of [cutting a release](#cutting-a-release) is for then.

## Two version numbers

Each package moves its own version, only for its own reason.

| Number | Declared in | Raised when |
| --- | --- | --- |
| `ohlryn` version (PEP 440) | `pyproject.toml` `[project] version` and `ohlryn/__init__.py` `__version__` | every release; the tag is named after it |
| `ohlryn-engine` version (SemVer) | `crates/ohlryn-engine/Cargo.toml` `version` | the crate's public Rust API changes, by SemVer rules |

The two are not kept equal, and neither decides whether a Rust provider may
run: see [Rust providers and Ohlryn changes](#rust-providers-and-ohlryn-changes).

The `ohlryn` version is also the `engine_version` every run manifest records,
and the live order gate requires a strategy's verified run to carry the
running Ohlryn's `engine_version`. Before deploying a release with a new
`ohlryn` version, verify each live strategy again with that release (build its
candidate again). The committed example artifacts record it too, and the tests
that compare them fail until they are rewritten in the same change.

## Rust providers and Ohlryn changes

A Rust provider is compiled against one Ohlryn: the Git commit its crates came
from, or the crate sources of the checkout it was built from. It records that
build and refuses to load beside any other, so nothing has to be raised by
hand when the candle loop changes: every other Ohlryn is another build. A
project that installs its provider with uv rebuilds it when its Ohlryn pin
moves, since the project's lock is one of the provider's cache keys; a provider
installed beside a global CLI is rebuilt with `ohlryn provider build`.

The parity fixture, `crates/ohlryn-engine/tests/fixtures/python_parity.json`,
holds the Rust loop to the Python engine's results; it is a test, not a
version. When a change moves those results, rewrite it and make the Rust loop
agree:

```bash
uv run python -m tests._rust_engine_parity
cargo test
```

## Cutting a release

1. On a branch, raise the `ohlryn` version in both places that declare it, and
   the crate version if its public API changed.
2. Rewrite the committed example artifacts and the documented `ohlryn doctor`
   output that print the version, and run the full suite and `cargo test`.
3. Merge to `main`. Consumers pin the merge commit. Once the repository is
   published, also tag the merge commit `v` followed by the `ohlryn` version
   and push the tag; a tag never moves.
4. Before deploying the release to live bots, verify each live strategy again
   as described above.

## Pinning a release

Pin the Python package and the provider crate to the same commit (`ohlryn init`
writes both). The provider's crate and the Ohlryn that loads it then come from
one revision.

```toml
# pyproject.toml
[tool.uv.sources]
ohlryn = { git = "ssh://git@github.com/ohlryn/ohlryn.git", rev = "<commit>" }
```

```toml
# crates/strategies/Cargo.toml
[dependencies]
ohlryn-provider = { git = "ssh://git@github.com/ohlryn/ohlryn.git", rev = "<commit>" }
```

Pinned to different commits, the provider refuses to load, and `ohlryn doctor`
warns about the difference first. After publication a tag (`tag = "v…"`) pins
the same way. To build against a local checkout without committing its path,
put a Cargo `[patch]` in your user-level `.cargo/config.toml` and run Python
with `uv run --with-editable` on the checkout.

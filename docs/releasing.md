# Releases

Ohlryn is released as Git tags on this repository. Neither the `ohlryn` Python
package nor the `ohlryn-engine` crate is published to a registry yet; PyPI and
crates.io wait for the decision to publish the repository. No release has been
tagged yet: until the first tag, pin a commit.

## Three numbers

A release carries three numbers, and each one moves only for its own reason.

| Number | Declared in | Raised when |
| --- | --- | --- |
| `ohlryn` version (PEP 440) | `pyproject.toml` `[project] version` and `ohlryn/__init__.py` `__version__` | every release; the tag is named after it |
| `ohlryn-engine` version (SemVer) | `crates/ohlryn-engine/Cargo.toml` `version` | the crate's public Rust API changes, by SemVer rules |
| Engine contract (integer) | `ENGINE_CONTRACT` in `ohlryn/backtest/backends.py` and `crates/ohlryn-engine/src/lib.rs` | the candle-loop rules change |

The two package versions are not kept equal. An Ohlryn release that changes
only the CLI or the console raises the `ohlryn` version and leaves the crate
version and the engine contract alone, so a provider built for the previous
release still loads.

The `ohlryn` version is also the `engine_version` every run manifest records,
and the live order gate requires a strategy's verified run to carry the
running Ohlryn's `engine_version`. Before deploying a release with a new
`ohlryn` version, verify each live strategy again with that release (build its
candidate again). The committed example artifacts record it too, and the tests
that compare them fail until they are rewritten in the same change.

## Engine contract {#engine-contract}

The engine contract names the candle-loop rules both engines follow. A native
provider declares the number of the crate it linked as `engine_contract`, and
`load_backend` refuses one whose number is not this Ohlryn's -- see the
[provider contract](backtest-backends.md#provider-contract-version-1).

The rules are written down in the parity fixture,
`crates/ohlryn-engine/tests/fixtures/python_parity.json`. The record beside it,
`crates/ohlryn-engine/tests/fixtures/engine_contract.json`, lists every
contract with the SHA-256 of the fixture that defined it. The suite requires:

- **The last entry hashes the current fixture.** A rewritten fixture fails the
  suite until a new entry is recorded for it.
- **Contracts are numbered 1, 2, 3, ... with none skipped or reused.** A new
  fixture therefore takes the next number rather than replacing the last hash.
- **Both constants equal the last entry.** `pytest` checks the Python and Rust
  constants; `cargo test` checks the Rust one.

To raise the contract after rewriting the fixture, append the next number with
the new hash and raise both constants to it:

```bash
uv run python -m tests._rust_engine_parity
shasum -a 256 crates/ohlryn-engine/tests/fixtures/python_parity.json
```

A Rust refactor or a performance change that leaves the fixture byte-identical
keeps the number. A fixture change that only adds scenarios raises it as well:
the check cannot tell new coverage from new rules, and a provider rebuilt one
contract early costs a rebuild, while one loaded under changed rules costs
wrong results.

## Cutting a release

1. On a branch, raise the `ohlryn` version in both places that declare it, and
   the crate version if its public API changed. The engine contract is already
   current, since the suite fails otherwise.
2. Rewrite the committed example artifacts and the documented `ohlryn doctor`
   output that print the version, and run the full suite and `cargo test`.
3. Merge to `main`, tag the merge commit `v` followed by the `ohlryn` version,
   and push the tag. A tag never moves.
4. Before deploying the release to live bots, verify each live strategy again
   as described above.

## Pinning a release

Pin both packages to the same tag. The provider's crate and the Ohlryn that
loads it then come from one revision, and share its engine contract.

```toml
# pyproject.toml
[tool.uv.sources]
ohlryn = { git = "ssh://git@github.com/ohlryn/ohlryn.git", tag = "v0.1.0a1" }
```

```toml
# Cargo.toml
[dependencies]
ohlryn-engine = { git = "ssh://git@github.com/ohlryn/ohlryn.git", tag = "v0.1.0a1" }
```

Pinned to different tags, the provider loads only when the two tags declare the
same engine contract. To build against a local checkout without committing its
path, put a Cargo `[patch]` in your user-level `.cargo/config.toml` and run
Python with `uv run --with-editable` on the checkout.

# Releases

Ohlryn releases follow [PEP 440](https://peps.python.org/pep-0440/). The first
public version is planned as `0.1.0a1`, rehearsed on TestPyPI before PyPI.
Pin live bot installs to an exact version, for example `ohlryn==0.1.0a1`.

## Two version numbers

Each package moves its own version, only for its own reason.

| Number | Declared in | Raised when |
| --- | --- | --- |
| `ohlryn` version (PEP 440) | `ohlryn/__init__.py` `__version__` | every release; the tag is named after it |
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

Before pushing a release tag, a repository administrator configures the
following on the public `ohlryn/ohlryn` repository:

- Create the GitHub environments `testpypi` and `pypi`. In both, require
  maintainer approval, disable administrator bypass and allow deployments
  only from tags matching `v*`.
- Register a GitHub Actions Trusted Publisher on each index for the `ohlryn`
  project, using owner `ohlryn`, repository `ohlryn`, workflow filename
  `release.yml`, and the corresponding environment name.
- Set the [public-boundary inventory secret](public-boundary.md) in the repository.
- Enable [private vulnerability reporting](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/configure-vulnerability-reporting/configure-for-a-repository)
  so the reporting form in the security policy is available.

1. Update `ohlryn/__init__.py` on a branch. Hatch uses it for the package
   metadata. Update the crate version when its public API changes.
2. Rewrite the committed example artifacts and the documented `ohlryn doctor`
   output that print the version, and run the full suite and `cargo test`.
3. Tag the release commit with `v` followed by the Ohlryn version. Pushing the
   tag builds the sdist and wheel and scans both before making them available
   to the publishing jobs. A tag and an uploaded release filename are permanent.
4. Approve the `testpypi` deployment and verify the release from TestPyPI.
   Approve the `pypi` deployment after that rehearsal passes. Both deployments
   use the same checked distributions.
5. Before deploying the release to live bots, verify each live strategy again
   as described above.

## Building a Rust provider

The wheel includes the Python engine and its report viewer. Use a source
checkout for development with a Rust provider or the operator console. Pin
the provider crate and the Python checkout to the same commit. Use an editable
Python install of that checkout while building the provider. See
[Rust providers](rust-providers.md) for the full setup.

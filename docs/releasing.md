# Releases

## Python versioning policy

Ohlryn uses [PEP 440](https://peps.python.org/pep-0440/) versions. Before
1.0, releases follow `0.MINOR.PATCH`. A MINOR release may introduce breaking
changes. A PATCH release contains bug fixes and preserves compatibility.

- The first public alpha is `0.1.0a1`. Prereleases progress through alpha
  (`aN`), beta (`bN`), and release candidate (`rcN`) as needed before the
  final release, for example `0.1.0` after feedback on the alpha.
- Announce a breaking change in the changelog and affected documentation at
  least one MINOR release before removing the old behavior. Include the
  migration path.
- Release 1.0 when the public CLI (`doctor`, `init`, `backtest`), strategy
  interface, and configuration format are stable enough to support as public
  compatibility contracts.

The Git release tag is the source of the Python version. For example, a build
from `v0.1.0a1` has distribution version `0.1.0a1`. Untagged builds get a
development version. The installed distribution metadata supplies both
`ohlryn.__version__` and `ohlryn --version`.

The Rust crate `ohlryn-engine` follows SemVer for its public Rust API. Its
version is declared in `crates/ohlryn-engine/Cargo.toml`. See
[Rust providers and Ohlryn changes](#rust-providers-and-ohlryn-changes) for
provider compatibility.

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

- Create the GitHub environment `pypi`. Require maintainer approval, disable
  administrator bypass and allow deployments only from tags matching `v*`.
- In [PyPI account publishing settings](https://pypi.org/manage/account/publishing/),
  register a GitHub Actions publisher. Set the project name, owner and
  repository to `ohlryn`, workflow filename to `release.yml` and environment
  to `pypi`. A [pending publisher](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/)
  stays pending until the first upload and does not reserve the name.
- Set the [public-boundary inventory secret](public-boundary.md) in the repository.
- Enable [private vulnerability reporting](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/configure-vulnerability-reporting/configure-for-a-repository)
  so the reporting form in the security policy is available.

Cut releases manually as needed.

1. Prepare the [changelog](https://github.com/ohlryn/ohlryn/blob/main/CHANGELOG.md) on a branch. Move the release's
   changes into a version heading and add the release date. Run the Python
   test suite and `cargo test`.
2. Once the release changes are on `main`, create an annotated tag at the
   reviewed release commit. Build and inspect the distributions before pushing
   the tag. For the first alpha, run these commands from that commit:

   ```bash
   git tag -a v0.1.0a1 -m "Ohlryn 0.1.0a1"
   uv build
   git push origin refs/tags/v0.1.0a1
   ```

3. The tag push runs `release.yml`, which checks the sdist and wheel versions
   against the tag and scans both files. A separate job installs that wheel
   in a clean environment without a source checkout. It runs `ohlryn doctor`
   and `ohlryn init`, backtests synthetic data and reads a summary from the
   saved run.
4. After verification passes, review the logs and version before approving the
   `pypi` deployment. Trusted Publishing uploads the same checked sdist and
   wheel. Treat published tags and distribution filenames as permanent.

## Updating live bots

Pin the engine to an exact PyPI version, for example `ohlryn==0.1.0a1`.
Open a PR in each bot's repository to change the pin and update its lockfile.

The Python distribution version is recorded as `engine_version` in run
manifests. The live order gate requires a strategy's verified run to use the
same engine version as the running bot. Rebuild and verify each strategy's
candidate with the new pin before deploying the bot update.

## Building a Rust provider

The wheel includes the Python engine and its report viewer. Use a source
checkout for development with a Rust provider or the operator console. Pin
the provider crate and the Python checkout to the same commit. Use an editable
Python install of that checkout while building the provider. See
[Rust providers](rust-providers.md) for the full setup.

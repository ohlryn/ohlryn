---
title: "Package releases"
section: "Project maintenance"
purpose: "Follow the packaging and verification steps for a release."
---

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

Starting with `0.1.0a2`, a distribution built from a clean checkout records
the full source commit. A wheel rebuilt from the sdist keeps that commit.
Builds from a checkout with uncommitted changes omit the commit.

The Rust crate `ohlryn-engine` follows SemVer for its public Rust API. Its
version is declared in `crates/ohlryn-engine/Cargo.toml`. See
[Rust providers and Ohlryn changes](#rust-providers-and-ohlryn-changes) for
provider compatibility.

## Rust providers and Ohlryn changes

A Rust provider loads only with the Ohlryn commit or local crate source it was built against. In uv projects the lock triggers a rebuild when the pin changes. For a global CLI run `ohlryn provider build`.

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

- Create the GitHub environment `pypi`. Allow deployments only from
  tags matching `v*`. The environment has had no required reviewers since
  2027-01-01.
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
2. Once the release changes are on `main`, use the reviewed release commit
   to create an annotated tag and build the distributions. The following
   example uses the fourth alpha. Set `version` to the release you are cutting.

   ```bash
   version=0.1.0a4
   git tag -a "v${version}" -m "Ohlryn ${version}"
   uv build
   ```

   Inspect the distributions and obtain release approval before pushing the tag.

   ```bash
   git push origin "refs/tags/v${version}"
   ```

3. The tag push runs `release.yml`, which checks the sdist and wheel versions
   against the tag, checks the wheel's source commit and scans both files. A
   separate job installs that wheel in a clean environment without a source
   checkout. It runs `ohlryn doctor`
   and `ohlryn init`, backtests synthetic data and reads a summary from the
   saved run.
4. When the checks pass, Trusted Publishing automatically uploads the same
   checked sdist and wheel to PyPI. Treat published tags and distribution filenames as permanent.

## Updating live bots

Pin the engine to the exact PyPI version you are deploying using `ohlryn[deploy]==<version>`.
Open a PR in each bot's repository to change the pin and update its lockfile.

Run `uv run --locked ohlryn build-candidate --bot NAME` from the bot project.
The builder checks the downloaded wheel's SHA-256 against `uv.lock` and
compares the installed package files with the locked wheel. The candidate
carries that wheel and its source commit.

The Python distribution version is recorded as `engine_version` in run
manifests. The live order gate requires a strategy's verified run to use the
same engine version as the running bot. Rebuild and verify each strategy's
candidate with the new pin before deploying the bot update.

## Building a Rust provider

The wheel includes the Python engine and its report viewer. Pin the Rust
provider crate to the PyPI wheel's source commit or to the commit named by
your Git installation. An editable install still pairs with a local crate
checkout. See [Rust providers](rust-providers.md) for the full setup.

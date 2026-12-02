# Public-boundary checks

Maintainers run these checks before pushing. The checks compare files and
metadata against a keyed inventory of private names and parameter objects,
reject imports from private Python packages, and scan for credentials with
Gitleaks. Strategies and production configuration belong in their own workspaces.
Use synthetic strategies and fixtures when reproducing bugs here.

## Set up the maintainer hook

Install Python 3.12 or newer, uv, and Gitleaks. Run these commands from a
checkout of Ohlryn.

```sh
uv sync --all-extras --group dev
git config --local core.hooksPath .githooks
```

The tracked hooks run the repository's pre-commit checks. The pre-push hook
first checks each outgoing committed tree and its outgoing commit messages and
diffs. For a feature branch, save the proposed or current PR title and body to
a text file and pass that file to the hook. Use the same text when opening or
updating the PR.

```sh
export OHLRYN_PRIVATE_NAME_KEY_FILE=/path/outside/git/private-name.key
OHLRYN_PR_BODY_FILE=/path/to/pr-text.md git push
```

The maintainer provisions the matching 32-byte key as 64 lowercase hex
characters in a regular file with permissions at most `0600` outside any Git
repository. A single trailing newline is allowed. In GitHub Actions, set the
matching repository secret `OHLRYN_PRIVATE_NAME_HMAC_KEY`. Keep the key out of command
arguments and logs. The checked-in inventory contains one HMAC digest per line.
When the private inventory changes, regenerate the list with the private
inventory tool and update the checked-in list. A key rotation requires a new list.

## Require checks before merging

In the public repository's `main` ruleset, require the GitHub Actions checks
`Python 3.12`, `Python 3.13`, `Rust`, and `Public boundary`. Require the branch
to be up to date with `main` and apply the ruleset to maintainers as well.
`Public boundary` checks the prospective merge tree, the PR's outgoing commits,
and its title and body using the same checks as the pre-push hook.

Contributors can run the individual development checks with
`uv run --group dev pre-commit run --all-files`. GitHub withholds the inventory
key from fork PRs. To accept an external contribution, a maintainer reviews
the changes and runs the keyed check locally before opening a PR with those
reviewed commits on a branch in this repository. The required check runs on
that PR with the repository secret.

## Check a commit, PR, or built distribution

```sh
python3 scripts/check_public_boundary.py --tree HEAD \
    --commit-range origin/main..HEAD --pr-body-file /path/to/pr-text.md
uv build
python3 scripts/check_public_boundary.py \
    --artifact dist/ohlryn-VERSION.tar.gz --artifact dist/ohlryn-VERSION-py3-none-any.whl
```

Names are Unicode NFKC-normalized and case-folded. The check compares complete
tokens and contiguous components separated by dots, hyphens or underscores.
It compares structured parameter objects using compact, key-sorted JSON.
The inventory omits common names, loopback addresses, short names and
letters-only strategy IDs. Review strategy code, configuration, and changes
to PR text with these limits in mind.

If a public file legitimately needs a matching value, record the exact
`scope` (`tree`, `sdist`, or `wheel`), relative POSIX `path`, inventory
`hmac`, and public `reason` in `private-name-hmac-exceptions-v1.json`.
Exceptions apply only to file contents at the specified path.

---
title: "Public release checks"
section: "Project maintenance"
purpose: "Check files and history for material that must stay out of a public release."
---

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
export OHLRYN_PRIVATE_NAME_KEY_FILE=~/.config/ohlryn/private-name.key
export OHLRYN_PRIVATE_NAME_INVENTORY_FILE=~/.config/ohlryn/private-name-hmac-sha256-v2.txt
export OHLRYN_PRIVATE_NAME_EXCEPTIONS_FILE=~/.config/ohlryn/private-name-hmac-exceptions-v1.json
OHLRYN_PR_BODY_FILE=/path/to/pr-text.md git push
```

The key, the HMAC inventory and the exceptions list are private inputs. None of
them is stored in this repository. The maintainer keeps each one in a regular
file with permissions at most `0600` outside any Git repository, such as
`~/.config/ohlryn/`, and names it with the variable above. The check fails if
any of the three is missing or lies inside a Git repository. The exceptions
file may contain an empty JSON array.

The key is 32 bytes written as 64 lowercase hex characters. A single trailing
newline is allowed. Keep the key out of command arguments and logs. The v2
inventory declares folded digests explicitly. Regenerate it with the
[public history inventory command](https://github.com/ohlryn/ohlryn/blob/main/scripts/public_history/README.md). That
command uses the private Q6 collector as input. Its standalone v1 output cannot
serve as the v2 inventory. Key rotation requires regenerating the list and the
reviewed history path and blob HMACs.

GitHub Actions reads the same inputs from repository secrets.
`OHLRYN_PRIVATE_NAME_HMAC_KEY` holds the key.
`OHLRYN_PRIVATE_NAME_INVENTORY` holds the gzip-compressed, base64-encoded
inventory, which keeps it well under the 48 KB secret limit.
`OHLRYN_PRIVATE_NAME_EXCEPTIONS` holds the exceptions JSON. The workflows write
them to files under the runner's temporary directory. After regenerating a list,
update its secret:

```sh
gzip -9c "$OHLRYN_PRIVATE_NAME_INVENTORY_FILE" | base64 \
    | gh secret set OHLRYN_PRIVATE_NAME_INVENTORY
gh secret set OHLRYN_PRIVATE_NAME_EXCEPTIONS < "$OHLRYN_PRIVATE_NAME_EXCEPTIONS_FILE"
```

## Require checks before merging

In the public repository's `main` ruleset, require the GitHub Actions checks
`Python 3.12`, `Python 3.13`, `Rust`, and `Public boundary`. Require the branch
to be up to date with `main` and apply the ruleset to maintainers as well.
`Public boundary` checks the prospective merge tree, the PR's outgoing commits,
and its title and body using the same checks as the pre-push hook.

Contributors can run the individual development checks with
`uv run --group dev pre-commit run --all-files`. GitHub withholds the key and
lists from fork PRs. To accept an external contribution, a maintainer reviews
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
Hangul adjacent to a name forms a separate boundary. A second HMAC domain,
`name-folded\0`, inventories strategy IDs and bot names after removing
hyphens and underscores. It catches joined and separator-swapped spellings.
The v2 file carries the existing exact-name and parameter digests and separate
`name-folded` records. The checker requires both sets.
It compares structured parameter objects using compact, key-sorted JSON.
The inventory omits common names, loopback addresses, short names and
letters-only strategy IDs. Review strategy code, configuration, and changes
to PR text with these limits in mind.

If a public file legitimately needs a matching value, record the exact
`scope` (`tree`, `sdist`, or `wheel`), relative POSIX `path`, inventory
`hmac`, and public `reason` in the private exceptions file.
Exceptions apply only to file contents at the specified path.

A reviewed overlap in outgoing history may use `scope: history` with the exact
path, keyed Git blob HMAC, folded HMAC and public reason. This applies to the specified
blob’s name match only. The committed tree, artifacts, messages, imports,
parameters and the full history audit still run their own checks.

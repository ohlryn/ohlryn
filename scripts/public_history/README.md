# Public history rehearsal

Run from the checkout containing this script with Python 3.12+, Git,
git-filter-repo, Gitleaks and the project dependencies, including PyArrow. Use a local Git source whose refs are the intended
publication refs and whose HEAD is main. For a rehearsal before integration,
prepare a separate local source with main set to the simulated Q1 and Q2 merge.
For the final run, take a fresh local snapshot after Q1, Q2 and Q3 are merged.
Include every branch and tag intended for publication in that snapshot.

```sh
export OHLRYN_PRIVATE_NAME_KEY_FILE=/absolute/path/outside/git/private-name.key
export OHLRYN_PRIVATE_NAME_INVENTORY_FILE=/absolute/path/outside/git/private-name-hmac-sha256-v2.txt
uv run python scripts/public_history/rewrite.py \
    --source "$LOCAL_SOURCE" \
    --q1-base "$Q1_BASE" \
    --q1-head "$Q1_HEAD" \
    --short-name-review "$LOCAL_SHORT_NAME_REVIEW" \
    --inventory-repo "$LOCAL_INVENTORY_REPO" \
    --inventory-ref "$VERIFIED_Q6_COMMIT" \
    --legacy-inventory-repo "$LOCAL_LEGACY_INVENTORY_REPO"
```

Use the Q1 base and last cleanup head from its reviewed diff, before any
unrelated integrations. The source HEAD is the comparison baseline. The script
derives excluded paths from that Q1 diff and the two D4 directory prefixes,
then follows renames into those paths across the source refs. It also drops
the retired reviewed-location file that used unkeyed path digests.
It runs the verified Q6 collector against the local inventory inputs and
requires the regenerated HMAC inventory to cover the baseline inventory read
from `OHLRYN_PRIVATE_NAME_INVENTORY_FILE`.
Use the same command with `--write-inventory NEW_PATH` in place of the source and Q1
options to write only the v2 inventory. `NEW_PATH` must not exist and must lie
outside any Git repository. The file is created with mode `0600`. The standalone
private collector supplies inventory data and emits the old v1 format for its
existing callers. The public checker requires the v2 typed folded records.

Keep the maintainer's short-name review JSON outside Git. Its `names` map
records candidate labels and byte regexes for terms that need human review.
Its `exclude` map records finding IDs and paths to remove across history.
Each entry in `rules` has a `finding` ID, a `path`, a byte regex `pattern`
and a regex `replacement`. Use `*` for a rule that applies throughout
history, including paths and messages. A specific path selects the blobs
that appeared there. Identical blobs share the replacement at every path.
The rewrite audits the original patterns and excluded paths in the resulting
history. Candidate counts include ordinary uses of common words and are
available for the maintainer's review. The HMAC inventory stays separate.

The rewrite preserves commit topology and checks author and committer
email addresses. Git filter-repo strips old signatures when rewriting objects.
Names in blobs, messages, paths and refs become deterministic placeholders.
The rewrite replaces exact Q6 parameter objects in historical JSON with empty
objects. For credential detections, a second rewrite masks the captured value
within its exact matching context while preserving the surrounding syntax. It
then runs the full checks on that result. The 26 reviewed fixture and example
findings are matched by exact source commit, keyed path HMAC, rule and line, and
their original content is kept. Other detections still go through the rewrite
and final scan. The private rule file is consumed by the rewrite and removed. Temporary mirror
and scan inputs are removed when the command finishes. An optional `--output` retains a bare mirror at a new local path
after the checks pass. The mirror has no configured remote or filter-repo
mapping files.

The JSON report records reachable object counts, replacement counts, tree
comparison, object IDs for boundary findings, and sanitized Gitleaks
locations before and after credential redaction. The scanner reads all
reachable blobs, every historical filename,
commit messages, and annotated and lightweight tags. It checks all applicable
file types when the same blob has several names. Parquet and Feather text
fields and metadata are checked after decoding. Gitleaks runs on all Git
patch history and separately on commit messages and tag metadata. Findings
or incomplete checks produce a nonzero exit code. For a rotation candidate,
the rule ID, source commit when available, keyed path HMAC and line identify the
location without exposing the value. Confirm whether each detection is a
credential and rotate any real credential before publication.

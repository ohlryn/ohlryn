"""Regression checks for the public-history rewrite and boundary."""

import hmac
import json
import os
import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
KEY = bytes(range(32))


def probe(tmp_path, name, values):
    key_path = tmp_path / "key"
    key_path.write_text(KEY.hex())
    key_path.chmod(0o600)
    manifest = tmp_path / "manifest"
    exact = hmac.digest(KEY, b"name\0" + name.encode(), "sha256").hex()
    folded = hmac.digest(
        KEY, b"name-folded\0" + name.replace("_", "").replace("-", "").encode(), "sha256"
    ).hex()
    manifest.write_text("\n".join(sorted([exact, f"name-folded {folded}"])) + "\n")
    rules = tmp_path / "rules"
    rules.write_text(
        json.dumps(
            {
                "names": {name: "anonymous"},
                "folded_names": {name.replace("_", "").replace("-", ""): "anonymous"},
                "parameters": [],
                "credentials": {},
            }
        )
    )
    env = dict(
        os.environ, PYTHONPATH=os.pathsep.join(map(str, (SCRIPTS, SCRIPTS / "public_history")))
    )
    env.update(
        OHLRYN_PRIVATE_NAME_KEY_FILE=str(key_path),
        OHLRYN_HISTORY_RULE_FILE=str(rules),
        OHLRYN_HISTORY_COUNT_FILE=str(tmp_path / "counts"),
    )
    env.pop("OHLRYN_PRIVATE_NAME_HMAC_KEY", None)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import json, sys
from pathlib import Path
from audit import HistoryBoundary
from check_public_boundary import Boundary, fold_name
from replacements import rewrite
path = Path(sys.argv[1])
names = frozenset([sys.argv[2]])
checks = (Boundary(path), HistoryBoundary(path, names, frozenset(map(fold_name, names))))
rows = [(all(check.name_matches(text) for check in checks),
         rewrite(text.encode(), 'message').decode()) for text in sys.argv[3:]]
print(json.dumps(rows))
""",
            str(manifest),
            name,
            *values,
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def test_hangul_particle_preserves_prose_boundary(tmp_path):
    rows = probe(tmp_path, "samplebot42", ["SampleBot42는", "앞 SampleBot42에서"])
    assert rows == [[True, "anonymous는"], [True, "앞 anonymous에서"]]


def test_separator_variants_match_the_same_name(tmp_path):
    rows = probe(
        tmp_path,
        "sample_bot42",
        ["sample-bot42", "SAMPLEBOT42", "prefix_sample-Bot42_suffix", "sample－bot42"],
    )
    assert rows == [
        [True, "anonymous"],
        [True, "anonymous"],
        [True, "prefix_anonymous_suffix"],
        [True, "anonymous"],
    ]


def test_historical_exclusion_follows_renames_across_branches(tmp_path):
    def git(*args):
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    git("init", "-qb", "main")
    git("config", "user.email", "synthetic@example.com")
    git("config", "user.name", "Synthetic")
    (tmp_path / "early.md").write_text("Excluded historical document\n")
    git("add", ".")
    git("commit", "-qm", "Add old path")
    git("mv", "early.md", "middle.md")
    git("commit", "-qm", "Move old path")
    git("branch", "archive", "HEAD^")
    (tmp_path / "spec").mkdir()
    git("mv", "middle.md", "spec/current.md")
    git("commit", "-qm", "Move into excluded directory")
    base = git("rev-parse", "HEAD")
    git("rm", "spec/current.md")
    git("commit", "-qm", "Clean current tree")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
from pathlib import Path
import sys
from rewrite import excluded_paths
print(all(name in excluded_paths(Path.cwd(), sys.argv[1], "HEAD")
          for name in (b"early.md", b"middle.md")))
""",
            base,
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
        env=dict(os.environ, PYTHONPATH=str(SCRIPTS / "public_history")),
    )
    assert result.stdout.strip() == "True"


def test_reviewed_fixture_retains_its_original_value_after_filename_rewrite(tmp_path):
    def git(*args):
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    git("init", "-qb", "main")
    git("config", "user.email", "synthetic@example.com")
    git("config", "user.name", "Synthetic")
    (tmp_path / "sample_bot42.txt").write_text("Example configuration\n")
    git("add", ".")
    git("commit", "-qm", "Add reviewed example")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import json, sys
from pathlib import Path
import rewrite
from audit import path_hmac
key = bytes(range(32))
source, commit = Path.cwd(), sys.argv[1]
manifest = source / "reviewed.json"
manifest.write_text(json.dumps([{
    "source_commit": commit,
    "path_hmac": path_hmac(key, b"sample_bot42.txt"),
    "line": 1,
    "rule": "example-detector",
}]))
rewrite.REVIEWED_CREDENTIALS = manifest
rules = {"names": {}, "folded_names": {"samplebot42": "anonymous"},
         "credentials": {}, "parameters": []}
reviewed = rewrite.reviewed_fixtures(source, rules, key)
predicate = rewrite.fixture_review({commit.encode(): b"new"}, reviewed)
finding = {"object": "new", "path_hmac": path_hmac(key, b"anonymous.txt"),
           "line": 1, "rule": "example-detector"}
print(predicate(finding) and not predicate(dict(finding, line=2)))
""",
            git("rev-parse", "HEAD"),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
        env=dict(os.environ, PYTHONPATH=str(SCRIPTS / "public_history")),
    )
    assert result.stdout.strip() == "True"

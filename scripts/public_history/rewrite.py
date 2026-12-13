"""Rewrite and audit a local mirror for the Ohlryn public release."""

from __future__ import annotations

import argparse
import hmac
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from functools import cache
from pathlib import Path
from types import ModuleType
from typing import Never

SCRIPTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS))

from audit import (  # noqa: E402
    CredentialFinding,
    audit_credentials,
    audit_objects,
    catalog,
    git,
    path_hmac,
    write_metadata,
)
from check_public_boundary import (  # noqa: E402
    FOLDED_DIGEST_PREFIX,
    INVENTORY_FILE,
    BoundaryError,
    fold_name,
    read_key,
    read_private_file,
    within_git,
)
from replacements import COUNT_FILE, RULE_FILE, NameRewriter, Rules  # noqa: E402
from short_names import audit_short_names, load_review, path_versions, rule_indexes  # noqa: E402

REVIEWED_CREDENTIALS = Path(__file__).with_name("reviewed-gitleaks-hmac.json")
MANIFEST = "inventory.txt"
LEGACY_REVIEWED_PATH = b"scripts/public_history/reviewed-gitleaks.json"
Q6_TOOL = "scripts/refresh_private_name_hashes.py"
EXCLUDED_ROOTS = (b"docs/measurements/", b"spec/")


class Arguments(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        super().error("use --help for the required options")


def revision(repo: Path, ref: str, kind: str = "commit") -> str:
    return (
        git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{{kind}}}").decode().strip()
    )


def q6_tool(private_repo: Path, q6_ref: str, scratch: Path) -> ModuleType:
    oid = revision(private_repo, q6_ref)
    source = git(private_repo, "show", f"{oid}:{Q6_TOOL}")
    spec = importlib.util.spec_from_loader("q6_inventory", loader=None)
    assert spec is not None
    tool = importlib.util.module_from_spec(spec)
    sys.modules[tool.__name__] = tool
    exec(compile(source, str(scratch / "inventory.py"), "exec"), vars(tool))
    return tool


def replacement_rules(
    args: argparse.Namespace,
    scratch: Path,
    baseline_manifest: bytes | None = None,
) -> Rules:
    tool = q6_tool(args.inventory_repo, args.inventory_ref, scratch)
    key = read_key()
    inventory = tool.collect_inventory(args.inventory_repo, args.legacy_inventory_repo)
    digests = set(tool.manifest_bytes(inventory, key).splitlines())
    folded_names = {
        folded: hmac.digest(key, b"name-folded\0" + folded.encode(), "sha256").hex()
        for name in inventory.strategy_ids | inventory.bots
        if (folded := fold_name(name.strip()))
    }
    folded_digests = {digest.encode("ascii") for digest in folded_names.values()}
    marker = FOLDED_DIGEST_PREFIX.encode("ascii")
    digests.update(marker + digest for digest in folded_digests)
    if not folded_digests:
        raise BoundaryError("The Q6 inventory contains no folded aliases.")
    # Earlier rehearsals used a flat list, including their then-untagged folded digests.
    if baseline_manifest is not None and not (
        set(baseline_manifest.splitlines()) <= digests | folded_digests
    ):
        raise BoundaryError("Q6 inventory or key does not cover the baseline manifest.")
    (scratch / MANIFEST).write_bytes(b"\n".join(sorted(digests)) + b"\n")
    source_names = {
        tool.normalized_name(value)
        for group in (
            inventory.strategy_classes,
            inventory.strategy_ids,
            inventory.bots,
            inventory.hosts,
        )
        for value in group
    }
    names = {
        name: "redacted_"
        + (
            folded_names.get(fold_name(name))
            or hmac.digest(key, b"name\0" + name.encode(), "sha256").hex()
        )[:16]
        for name in sorted(source_names)
    }
    return {
        "names": names,
        "folded_names": {name: "redacted_" + digest[:16] for name, digest in folded_names.items()},
        "credentials": {},
        "parameters": sorted(inventory.parameter_sets),
    }


def write_rules(scratch: Path, rules: Rules) -> Path:
    target = scratch / "replacement-rules.json"
    with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
        json.dump(rules, stream)
    return target


def local_clone(source: Path, mirror: Path) -> None:
    subprocess.run(
        ["git", "clone", "--mirror", "--no-local", "--quiet", str(source), str(mirror)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        check=True,
    )


def excluded_paths(
    source: Path, q1_base: str, q1_head: str, reviewed: tuple[str, ...] = ()
) -> set[bytes]:
    deleted = git(
        source,
        "diff",
        "--name-only",
        "-z",
        "--diff-filter=D",
        "--no-renames",
        q1_base,
        q1_head,
    ).split(b"\0")[:-1]
    paths = {*EXCLUDED_ROOTS, *deleted, LEGACY_REVIEWED_PATH, *map(os.fsencode, reviewed)}
    changes = git(
        source,
        "log",
        "--all",
        "--diff-merges=separate",
        "--format=",
        "--name-status",
        "--diff-filter=R",
        "--find-renames",
        "-l0",
        "-z",
    ).split(b"\0")[:-1]
    renames = set(zip(changes[1::3], changes[2::3], strict=True))
    while True:
        earlier = {old for old, new in renames if is_excluded(new, paths)}
        if earlier <= paths:
            return paths
        paths.update(earlier)


def is_excluded(path: bytes, paths: set[bytes]) -> bool:
    return path in paths or path.startswith(EXCLUDED_ROOTS)


def filter_mirror(mirror: Path, exclusions: set[bytes], rules: Path, counts: Path) -> None:
    module_path = os.pathsep.join((str(SCRIPTS), str(Path(__file__).resolve().parent)))
    env = dict(os.environ, PYTHONPATH=module_path, PYTHONDONTWRITEBYTECODE="1")
    env.pop("OHLRYN_PRIVATE_NAME_HMAC_KEY", None)
    env.pop("OHLRYN_PRIVATE_NAME_KEY_FILE", None)
    env[RULE_FILE] = str(rules)
    env[COUNT_FILE] = str(counts)
    paths = [part for path in sorted(exclusions) for part in ("--path", os.fsdecode(path))]
    tool = shutil.which("git-filter-repo")
    if tool is None:
        raise BoundaryError("git-filter-repo is required.")
    try:
        subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().with_name("filter_driver.py")),
                tool,
                "--quiet",
                "--prune-empty",
                "never",
                "--prune-degenerate",
                "never",
                "--replace-refs",
                "delete-no-add",
                *(["--invert-paths", *paths] if paths else []),
            ],
            cwd=mirror,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            check=True,
        )
    finally:
        rules.unlink(missing_ok=True)


def filtered_tree(repo: Path, ref: str, exclusions: set[bytes]) -> set[bytes]:
    entries = git(repo, "ls-tree", "-rz", "--full-tree", ref).split(b"\0")[:-1]
    return {
        record
        for record in entries
        for path in (record.split(b"\t", 1)[1],)
        if not is_excluded(path, exclusions)
    }


def commit_emails(repo: Path) -> dict[bytes, tuple[bytes, bytes]]:
    records = git(repo, "log", "--all", "-z", "--format=%H%x00%ae%x00%ce").split(b"\0")[:-1]
    return {
        oid: (author, committer)
        for oid, author, committer in zip(records[::3], records[1::3], records[2::3], strict=True)
    }


def commit_map(mirror: Path) -> dict[bytes, bytes]:
    lines = (mirror / "filter-repo" / "commit-map").read_bytes().splitlines()
    return dict(line.split() for line in lines[1:])


def ref_count(repo: Path) -> int:
    return len(git(repo, "for-each-ref", "--format=%(objectname)").splitlines())


def credential_locations(
    findings: list[CredentialFinding],
    mapping: dict[bytes, bytes],
) -> list[dict[str, object]]:
    originals: dict[str, list[str]] = {}
    for old, new in sorted(mapping.items()):
        originals.setdefault(new.decode("ascii"), []).append(old.decode("ascii"))
    return [
        {**finding, "source_commits": originals.get(finding["object"], [])} for finding in findings
    ]


ReviewedFinding = tuple[str, str, int, str]


def reviewed_fixtures(source: Path, rules: Rules, key: bytes) -> set[ReviewedFinding]:
    renamer = NameRewriter(rules["names"], rules["folded_names"])

    @cache
    def paths_at(commit: str) -> dict[str, bytes]:
        try:
            paths = git(source, "ls-tree", "-rz", "--name-only", commit).split(b"\0")[:-1]
        except subprocess.CalledProcessError:
            return {}
        return {path_hmac(key, path): path for path in paths}

    reviewed: set[ReviewedFinding] = set()
    for row in json.loads(REVIEWED_CREDENTIALS.read_bytes()):
        source_commit, digest = row["source_commit"], row["path_hmac"]
        path = paths_at(source_commit).get(digest)
        if path is not None:
            rewritten, _ = renamer.replace(path)
            reviewed.add(
                (
                    source_commit,
                    path_hmac(key, rewritten),
                    row["line"],
                    row["rule"],
                )
            )
    return reviewed


def fixture_review(
    mapping: dict[bytes, bytes],
    reviewed: set[ReviewedFinding],
) -> Callable[[CredentialFinding], bool]:
    originals: dict[str, list[str]] = {}
    for old, new in mapping.items():
        originals.setdefault(new.decode("ascii"), []).append(old.decode("ascii"))

    def is_reviewed(finding: CredentialFinding) -> bool:
        return any(
            (source, finding["path_hmac"], finding["line"], finding["rule"]) in reviewed
            for source in originals.get(finding["object"], [])
        )

    return is_reviewed


def run(args: argparse.Namespace, scratch: Path, report: dict[str, object]) -> bool:
    source = args.source.resolve(strict=True)
    baseline = revision(source, "HEAD")
    start = revision(source, args.q1_base)
    end = revision(source, args.q1_head)
    report.update(
        source_head=revision(source, "HEAD"), baseline=baseline, q1_base=start, q1_head=end
    )
    review = load_review(args.short_name_review)
    exclusions = excluded_paths(source, start, end, tuple(review["exclude"].values()))
    report["excluded_paths"] = len(exclusions)
    expected = filtered_tree(source, baseline, exclusions)
    config = scratch / "gitleaks.toml"
    config.write_bytes(git(source, "show", f"{baseline}:.gitleaks.toml"))
    mirror = scratch / "public.git"
    report["stage"] = "mirror"
    local_clone(source, mirror)
    report["stage"] = "replacement rules"
    initial_rules = replacement_rules(args, scratch, read_private_file(INVENTORY_FILE))
    short_rules = review["rules"]
    scoped_paths = {rule["path"] for rule in short_rules if rule["path"] != "*"}
    initial_rules["short_rules"] = short_rules
    initial_rules["short_blobs"] = rule_indexes(short_rules, path_versions(source, scoped_paths))
    names = frozenset(initial_rules["names"])
    folded = frozenset(initial_rules["folded_names"])
    key = read_key()
    reviewed_fixtures_for_run = reviewed_fixtures(source, initial_rules, key)
    rules = write_rules(scratch, initial_rules)
    del initial_rules
    counts = scratch / "counts"
    counts.touch()
    source_refs = ref_count(mirror)
    source_emails = commit_emails(mirror)
    report["stage"] = "history rewrite"
    filter_mirror(mirror, exclusions, rules, counts)

    report["stage"] = "credential preparation"
    metadata = scratch / "metadata"
    objects = catalog(mirror)
    tag_refs = write_metadata(mirror, metadata, objects)
    initial_mapping = commit_map(mirror)
    found, redactions, reviewed = audit_credentials(
        mirror,
        metadata,
        config,
        key,
        fixture_review(initial_mapping, reviewed_fixtures_for_run),
        collect_redactions=True,
    )
    report["reviewed_credential_findings"] = reviewed
    report["rotation_candidates"] = credential_locations(found, initial_mapping)
    if redactions:
        report["stage"] = "credential rewrite"
        rules = write_rules(
            scratch, {"names": {}, "folded_names": {}, "credentials": redactions, "parameters": []}
        )
        del redactions
        filter_mirror(mirror, set(), rules, counts)
        shutil.rmtree(metadata)
        objects = catalog(mirror)
        tag_refs = write_metadata(mirror, metadata, objects)

    totals: Counter[str] = Counter()
    for line in counts.read_text().splitlines():
        kind, count = line.split()
        totals[kind] += int(count)
    report.update(
        replacements=dict(sorted(totals.items())),
        rewritten_head=revision(mirror, "HEAD"),
        baseline_tree=revision(source, baseline, "tree"),
        rewritten_tree=revision(mirror, "HEAD", "tree"),
    )
    actual = filtered_tree(mirror, "HEAD", set())
    tree_differences = len({record.split(b"\t", 1)[1] for record in expected ^ actual})
    mapping = commit_map(mirror)
    rewritten_emails = commit_emails(mirror)
    email_differences = sum(
        rewritten_emails.get(mapping.get(old, b"")) != emails
        for old, emails in source_emails.items()
    )
    rewritten_refs = ref_count(mirror)
    report.update(
        tree_differences=tree_differences,
        source_commits=len(source_emails),
        author_email_differences=email_differences,
        source_refs=source_refs,
        rewritten_refs=rewritten_refs,
    )
    report["stage"] = "object audit"
    object_counts = {
        kind.decode("ascii"): len(objects[kind]) for kind in (b"blob", b"commit", b"tag")
    }
    object_counts["tag_refs"] = tag_refs
    boundary_findings = audit_objects(mirror, metadata, objects, scratch / MANIFEST, names, folded)
    report.update(objects=object_counts, boundary_findings=boundary_findings)
    report["stage"] = "short-name audit"
    short_name_audit = audit_short_names(mirror, metadata, objects, review)
    report["short_name_audit"] = short_name_audit
    report["stage"] = "credential audit"
    credentials, _, reviewed = audit_credentials(
        mirror, metadata, config, key, fixture_review(mapping, reviewed_fixtures_for_run)
    )
    report["reviewed_credential_findings"] = reviewed
    report["credentials"] = credential_locations(credentials, mapping)
    report["stage"] = "complete"
    passed = not any(
        (
            tree_differences,
            email_differences,
            source_refs != rewritten_refs,
            len(source_emails) != object_counts["commit"],
            boundary_findings,
            any(short_name_audit["findings"].values()),
            credentials,
            git(mirror, "remote"),
        )
    )
    if passed and args.output is not None:
        shutil.rmtree(mirror / "filter-repo")
        mirror.rename(args.output)
    return passed


def main() -> int:
    parser = Arguments(description=__doc__)
    parser.add_argument("--source", type=Path, help="local Git repository to mirror")
    parser.add_argument("--q1-base", help="Q1 base before tree cleanup")
    parser.add_argument("--q1-head", help="Q1 head after tree cleanup")
    parser.add_argument("--inventory-repo", type=Path, required=True)
    parser.add_argument("--inventory-ref", required=True, help="trusted Q6 inventory-tool revision")
    parser.add_argument("--legacy-inventory-repo", type=Path, required=True)
    parser.add_argument("--short-name-review", type=Path, help="maintainer's local review JSON")
    parser.add_argument(
        "--output", type=Path, help="new local mirror path, retained only after passing"
    )
    parser.add_argument(
        "--write-inventory",
        type=Path,
        help="write only the extended HMAC inventory to a new 0600 file outside Git",
    )
    args = parser.parse_args()
    if not args.write_inventory and not (
        args.source and args.q1_base and args.q1_head and args.short_name_review
    ):
        parser.error(
            "source, Q1 endpoints and short-name review are required for history rehearsal"
        )
    args.inventory_repo = args.inventory_repo.resolve()
    args.legacy_inventory_repo = args.legacy_inventory_repo.resolve()
    if args.output is not None:
        args.output = args.output.resolve()
        if args.output.exists() or within_git(args.output):
            parser.error("output must be a new path outside any Git repository")
    if args.write_inventory is not None:
        args.write_inventory = args.write_inventory.absolute()
        if args.write_inventory.exists() or within_git(args.write_inventory):
            parser.error("inventory must be a new path outside any Git repository")

    started = time.monotonic()
    report: dict[str, object] = {"stage": "inputs"}
    try:
        with tempfile.TemporaryDirectory(prefix="ohlryn-public-history-") as directory:
            scratch = Path(directory).resolve()
            if within_git(scratch):
                raise BoundaryError("Set TMPDIR to a directory outside Git repositories.")
            if args.write_inventory:
                replacement_rules(args, scratch)
                descriptor = os.open(
                    args.write_inventory, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                )
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write((scratch / MANIFEST).read_bytes())
                return 0
            passed = run(args, scratch, report)
    except (
        OSError,
        ValueError,
        subprocess.CalledProcessError,
        RuntimeError,
        SyntaxError,
        LookupError,
        TypeError,
    ):
        passed = False
        report["error"] = "stage did not complete"
    if args.write_inventory:
        print("Could not generate the HMAC inventory.", file=sys.stderr)
        return 1
    report.update(passed=passed, seconds=round(time.monotonic() - started, 2))
    print(json.dumps(report, sort_keys=True))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())

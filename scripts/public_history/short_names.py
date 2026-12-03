"""Apply and audit maintainer-reviewed short-name rules kept outside Git."""

from __future__ import annotations

import json
import os
import re
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath
from typing import TypedDict

from audit import git, object_reader
from check_public_boundary import BoundaryError, within_git


class ShortRule(TypedDict):
    finding: str
    path: str
    pattern: str
    replacement: str


class ShortNameReview(TypedDict):
    names: dict[str, str]
    exclude: dict[str, str]
    rules: list[ShortRule]


class ShortNameAudit(TypedDict):
    findings: dict[str, list[str]]
    candidate_objects_and_entries: dict[str, int]


def load_review(path: Path) -> ShortNameReview:
    path = path.resolve(strict=True)
    if within_git(path):
        raise BoundaryError("Keep the short-name review input outside Git.")
    review: ShortNameReview = json.loads(path.read_bytes())
    if not (review["names"] and review["exclude"] and review["rules"]):
        raise BoundaryError("The short-name review input must include names, paths and rules.")
    for value in (*review["exclude"].values(), *(rule["path"] for rule in review["rules"])):
        path_parts = PurePosixPath(value)
        if not path_parts.parts or path_parts.is_absolute() or ".." in path_parts.parts:
            raise BoundaryError("Use relative Git paths in the short-name review input.")
    return review


def path_versions(repo: Path, paths: set[str]) -> dict[bytes, set[str]]:
    versions: dict[bytes, set[str]] = defaultdict(set)
    if paths:
        trees = set(git(repo, "log", "--all", "--format=%T").splitlines())
        for tree in sorted(trees):
            entries = git(
                repo, "--literal-pathspecs", "ls-tree", "-rz", tree.decode(), "--", *sorted(paths)
            )
            for entry in entries.split(b"\0")[:-1]:
                info, path = entry.split(b"\t", 1)
                if (name := os.fsdecode(path)) in paths:
                    versions[info.split()[2]].add(name)
    return versions


def rule_indexes(rules: list[ShortRule], versions: dict[bytes, set[str]]) -> dict[str, list[int]]:
    return {
        oid.decode("ascii"): indexes
        for oid, paths in versions.items()
        if (indexes := [i for i, rule in enumerate(rules) if rule["path"] in paths])
    }


def audit_short_names(
    repo: Path, metadata: Path, objects: dict[bytes, list[bytes]], review: ShortNameReview
) -> ShortNameAudit:
    rules = review["rules"]
    paths = set(review["exclude"].values()) | {
        rule["path"] for rule in rules if rule["path"] != "*"
    }
    versions = path_versions(repo, paths)
    indexes = rule_indexes(rules, versions)
    checks = [re.compile(rule["pattern"].encode()) for rule in rules]
    broad = [i for i, rule in enumerate(rules) if rule["path"] == "*"]
    names = {label: re.compile(pattern.encode()) for label, pattern in review["names"].items()}
    findings = {
        label: set() for label in {*review["exclude"], *(rule["finding"] for rule in rules)}
    }
    counts: Counter[str] = Counter()

    def scan(oid: str, content: bytes, scoped: list[int]) -> None:
        for label, pattern in names.items():
            if pattern.search(content):
                counts[label] += 1
        for index in (*broad, *scoped):
            if checks[index].search(content):
                findings[rules[index]["finding"]].add(oid)

    with object_reader(repo) as read:
        for oid in objects[b"blob"]:
            label = oid.decode("ascii")
            scan(label, read(oid, b"blob"), indexes.get(label, []))
        for oid in objects[b"tree"]:
            # A tree stores raw entry names followed by binary object IDs.
            data = read(oid, b"tree")
            offset = 0
            while offset < len(data):
                end = data.index(b"\0", offset)
                scan(oid.decode("ascii"), data[offset:end].split(b" ", 1)[1], [])
                offset = end + 1 + len(oid) // 2
    for file in metadata.iterdir():
        scan(file.name.removesuffix("-refs"), file.read_bytes(), [])
    for oid, object_paths in versions.items():
        for finding, path in review["exclude"].items():
            if path in object_paths:
                findings[finding].add(oid.decode("ascii"))

    return {
        "findings": {label: sorted(ids) for label, ids in sorted(findings.items())},
        "candidate_objects_and_entries": {label: counts[label] for label in names},
    }

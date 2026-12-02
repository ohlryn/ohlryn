"""Audit reachable Git objects without printing their contents or paths."""

from __future__ import annotations

import hmac
import json
import os
import subprocess
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import TypedDict

from check_public_boundary import (
    Boundary,
    BoundaryError,
    fold_name,
    name_candidates,
    parameter_candidates,
)


def git(repo: Path, *args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        input=data,
        capture_output=True,
        check=True,
    ).stdout


@contextmanager
def object_reader(repo: Path) -> Iterator[Callable[[bytes, bytes], bytes]]:
    with subprocess.Popen(
        ["git", "-C", str(repo), "cat-file", "--batch"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as proc:
        request, response = proc.stdin, proc.stdout
        assert request is not None and response is not None

        def read(oid: bytes, kind: bytes) -> bytes:
            request.write(oid + b"\n")
            request.flush()
            actual, actual_kind, size = response.readline().split()
            content = response.read(int(size))
            if (actual, actual_kind, len(content), response.read(1)) != (
                oid,
                kind,
                int(size),
                b"\n",
            ):
                raise BoundaryError("Could not read a reachable Git object.")
            return content

        try:
            yield read
        finally:
            request.close()


class HistoryBoundary(Boundary):
    def __init__(self, manifest: Path, names: frozenset[str], folded: frozenset[str]) -> None:
        super().__init__(manifest)
        self.exceptions.clear()
        self.names = names
        self.folded = folded
        self.findings: dict[str, set[str]] = defaultdict(set)
        self.oid = ""
        self.match = lru_cache(maxsize=131_072)(self.match_name)

    def match_name(self, domain: bytes, candidate: str) -> str | None:
        return next(iter(super().matches(domain, iter((candidate,)))), None)

    def matches(self, domain: bytes, candidates: Iterator[str]) -> set[str]:
        return {
            digest
            for candidate in set(candidates)
            if (digest := self.match(domain, candidate)) is not None
        }

    def name_matches(self, text: str) -> set[str]:
        normalized = unicodedata.normalize("NFKC", text).casefold()
        if not any(name in normalized for name in self.names):
            folded = fold_name(normalized)
            if not any(name in folded for name in self.folded):
                return set()
        candidates = set(name_candidates(text))
        folded_candidates = {fold_name(candidate) for candidate in candidates} & self.folded
        return self.matches(b"name", iter(candidates & self.names)) | self.matches(
            b"name-folded", iter(folded_candidates)
        )

    def report(self, location: str, kind: str) -> None:
        self.findings[kind.partition(" (")[0].partition(" at line ")[0]].add(self.oid)

    def metadata(self, label: str, data: bytes) -> None:
        text = data.decode("utf-8", errors="replace")
        if self.name_matches(text):
            self.report(label, "private-name")
        if self.matches(b"params", parameter_candidates(text, "", None)):
            self.report(label, "private parameter combination")


def catalog(repo: Path) -> dict[bytes, list[bytes]]:
    objects = git(repo, "rev-list", "--objects", "--all", "--no-object-names")
    typed = git(repo, "cat-file", "--batch-check=%(objectname) %(objecttype)", data=objects)
    result: dict[bytes, list[bytes]] = defaultdict(list)
    for line in typed.splitlines():
        oid, kind = line.split()
        if kind not in {b"blob", b"commit", b"tree", b"tag"}:
            raise BoundaryError("Could not classify a reachable Git object.")
        result[kind].append(oid)
    return result


def tree_suffixes(
    read: Callable[[bytes, bytes], bytes],
    boundary: HistoryBoundary,
    trees: list[bytes],
) -> dict[bytes, set[str]]:
    suffixes: dict[bytes, set[str]] = defaultdict(set)
    for tree in trees:
        boundary.oid = tree.decode("ascii")
        data = read(tree, b"tree")
        hash_bytes = len(tree) // 2
        offset = 0
        while offset < len(data):
            end = data.index(b"\0", offset)
            mode, name = data[offset:end].split(b" ", 1)
            offset = end + 1 + hash_bytes
            oid = data[end + 1 : offset].hex().encode("ascii")
            path = os.fsdecode(name)
            if boundary.name_matches(path):
                boundary.report("", "private-name in path")
            if mode == b"160000":
                boundary.report("", "unscannable Git submodule")
            elif mode != b"40000":
                suffixes[oid].add(PurePosixPath(path).suffix)
    return suffixes


def write_metadata(repo: Path, metadata: Path, objects: dict[bytes, list[bytes]]) -> int:
    refs = git(repo, "for-each-ref", "--format=%(objectname)%00%(refname)").splitlines()
    metadata.mkdir()
    with object_reader(repo) as read:
        for kind in (b"commit", b"tag"):
            for oid in objects[kind]:
                headers, separator, message = read(oid, kind).partition(b"\n\n")
                if not separator:
                    raise BoundaryError("A Git metadata object has no message boundary.")
                if kind == b"tag":
                    tag_name = next(
                        line[4:] for line in headers.splitlines() if line.startswith(b"tag ")
                    )
                    message = tag_name + b"\n" + message
                (metadata / oid.decode("ascii")).write_bytes(message)
    for record in refs:
        oid, name = record.split(b"\0")
        with (metadata / (oid.decode("ascii") + "-refs")).open("ab") as stream:
            stream.write(name + b"\n")
    return sum(b"\0refs/tags/" in record for record in refs)


def arrow_text(value: object) -> Iterator[bytes]:
    if isinstance(value, bytes):
        yield value
    elif isinstance(value, str):
        yield value.encode()
    elif isinstance(value, dict):
        for key, entry in value.items():
            yield from arrow_text(key)
            yield from arrow_text(entry)
    elif isinstance(value, (list, tuple)):
        for entry in value:
            yield from arrow_text(entry)


def audit_columnar(boundary: HistoryBoundary, suffix: str, content: bytes) -> None:
    import pyarrow as arrow
    import pyarrow.feather as feather
    import pyarrow.parquet as parquet

    loader = parquet.read_table if suffix == ".parquet" else feather.read_table
    table = loader(arrow.BufferReader(content))
    boundary.metadata("", b"\n".join(arrow_text(table.schema.metadata)))
    for field, column in zip(table.schema, table.columns, strict=True):
        boundary.metadata("", b"\n".join(arrow_text((field.name, field.metadata))))
        if not (
            arrow.types.is_boolean(field.type)
            or arrow.types.is_integer(field.type)
            or arrow.types.is_floating(field.type)
            or arrow.types.is_temporal(field.type)
            or arrow.types.is_decimal(field.type)
        ):
            for chunk in column.chunks:
                boundary.metadata("", b"\n".join(arrow_text(chunk.to_pylist())))


def audit_objects(
    repo: Path,
    metadata: Path,
    objects: dict[bytes, list[bytes]],
    manifest: Path,
    names: frozenset[str],
    folded: frozenset[str],
) -> dict[str, list[str]]:
    boundary = HistoryBoundary(manifest, names, folded)
    for file in metadata.iterdir():
        boundary.oid = file.name.removesuffix("-refs")
        boundary.metadata("", file.read_bytes())
    with object_reader(repo) as read:
        suffixes = tree_suffixes(read, boundary, objects[b"tree"])
        for oid in objects[b"blob"]:
            boundary.oid = oid.decode("ascii")
            content = read(oid, b"blob")
            for suffix in suffixes[oid] or {""}:
                boundary.content("history", "blob" + suffix, content)
                if suffix in {".parquet", ".feather"}:
                    audit_columnar(boundary, suffix, content)
    return {kind: sorted(ids) for kind, ids in sorted(boundary.findings.items())}


class CredentialFinding(TypedDict):
    rule: str
    object: str
    path_hmac: str
    line: int


def path_hmac(key: bytes, path: bytes) -> str:
    return hmac.digest(key, b"history-path\0" + path, "sha256").hex()


def mask_credential(secret: str) -> str:
    # Keep delimiters: a regex capture can contain syntax in a false positive.
    return "".join("x" if char.isalpha() else "0" if char.isdigit() else char for char in secret)


def audit_credentials(
    repo: Path,
    metadata: Path,
    config: Path,
    key: bytes,
    is_reviewed: Callable[[CredentialFinding], bool],
    *,
    collect_redactions: bool = False,
) -> tuple[list[CredentialFinding], dict[str, str], int]:
    empty_ignore = metadata.parent / "empty-ignore"
    empty_ignore.touch()
    findings: list[CredentialFinding] = []
    redactions: dict[str, str] = {}
    reviewed = 0
    for mode, target, options in (
        ("git", repo, ["--log-opts=--all --full-history --root --diff-merges=first-parent --text"]),
        ("dir", metadata, []),
    ):
        result = subprocess.run(
            [
                "gitleaks",
                mode,
                "--no-banner",
                "--redact=0" if collect_redactions else "--redact=100",
                "--exit-code=47",
                "--ignore-gitleaks-allow",
                "--gitleaks-ignore-path",
                str(empty_ignore),
                "--config",
                str(config),
                "--report-format=json",
                "--report-path=-",
                *options,
                str(target),
            ],
            cwd=metadata.parent,
            capture_output=True,
        )
        if result.returncode == 0:
            continue
        if result.returncode != 47:
            raise BoundaryError(f"Gitleaks {mode} scan failed.")
        for item in json.loads(result.stdout):
            file = item["File"]
            finding: CredentialFinding = {
                "rule": item["RuleID"],
                "object": item["Commit"] or Path(file).name.removesuffix("-refs"),
                "path_hmac": path_hmac(key, os.fsencode(file)) if mode == "git" else "",
                "line": item["StartLine"],
            }
            if is_reviewed(finding):
                reviewed += 1
                continue
            findings.append(finding)
            if collect_redactions:
                match, secret = item["Match"], item["Secret"]
                if secret and secret in match:
                    redactions[match] = redactions.get(match, match).replace(
                        secret, mask_credential(secret)
                    )
    findings.sort(key=lambda item: (item["object"], item["path_hmac"], item["line"], item["rule"]))
    return findings, redactions, reviewed

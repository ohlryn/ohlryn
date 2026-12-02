"""Check committed files, distribution archives, and outgoing Git/PR metadata."""

from __future__ import annotations

import argparse
import ast
import hmac
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import unicodedata
import zipfile
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

MANIFEST = "private-name-hmac-sha256-v1.txt"
EXCEPTIONS = "private-name-hmac-exceptions-v1.json"
KEY_FILE = "OHLRYN_PRIVATE_NAME_KEY_FILE"
KEY_SECRET = "OHLRYN_PRIVATE_NAME_HMAC_KEY"
HEX = re.compile(r"[0-9a-f]{64}")
TOKEN = re.compile(r"[\w-]+(?:\.[\w-]+)*")
PART = re.compile(r"[^._-]+")
PRIVATE_MODULES = frozenset(("vector", "vector_backtester", "trading_strategies"))
TRAILING_COMMA = re.compile(r'"(?:[^"\\]|\\.)*"|,(?=\s*[}\]])')
JSONC = re.compile(r'"(?:[^"\\]|\\.)*"|//[^\n]*|/\*[\s\S]*?\*/')


class BoundaryError(ValueError):
    pass


def git(*args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(["git", *args], input=data, capture_output=True, check=True).stdout


def within_git(path: Path) -> bool:
    return any(
        (parent / ".git").exists()
        or ((parent / "HEAD").is_file() and (parent / "objects").is_dir())
        for parent in path.parents
    )


def read_key() -> bytes:
    filename = os.environ.get(KEY_FILE)
    secret = os.environ.get(KEY_SECRET)
    if filename and secret:
        raise BoundaryError("Configure one HMAC key source.")
    if filename:
        path = Path(filename).absolute()
        resolved = path.resolve(strict=True)
        if within_git(path) or within_git(resolved):
            raise BoundaryError("Keep the HMAC key file outside Git repositories.")
        with os.fdopen(os.open(resolved, os.O_RDONLY | os.O_NONBLOCK), "rb") as stream:
            mode = os.fstat(stream.fileno()).st_mode
            if not stat.S_ISREG(mode) or stat.S_IMODE(mode) & ~0o600:
                raise BoundaryError("Use a regular HMAC key file with permissions at most 0600.")
            secret = stream.read(66).decode("ascii").removesuffix("\n")
    if secret is None or HEX.fullmatch(secret) is None:
        raise BoundaryError(f"Set {KEY_FILE} or {KEY_SECRET} to use the 32-byte hex HMAC key.")
    return bytes.fromhex(secret)


def safe_path(path: str) -> bool:
    return (
        isinstance(path, str)
        and "\\" not in path
        and not any(component in {"", ".", ".."} for component in path.split("/"))
    )


def read_exceptions(digests: set[str]) -> set[tuple[str, str, str]]:
    path = Path(EXCEPTIONS)
    if not path.exists():
        return set()
    rows = json.loads(path.read_bytes())
    result: set[tuple[str, str, str]] = set()
    if not isinstance(rows, list):
        raise BoundaryError("Expected an array of public-boundary exceptions.")
    for row in rows:
        if (
            not isinstance(row, dict)
            or set(row) != {"scope", "path", "hmac", "reason"}
            or not all(isinstance(value, str) for value in row.values())
            or row["scope"] not in {"tree", "sdist", "wheel"}
            or not safe_path(row["path"])
            or any(char in row["path"] for char in "*?[]")
            or row["hmac"] not in digests
            or not row["reason"].strip()
        ):
            raise BoundaryError("Invalid public-boundary exception.")
        entry = (row["scope"], row["path"], row["hmac"])
        if entry in result:
            raise BoundaryError("Duplicate public-boundary exception.")
        result.add(entry)
    return result


def name_candidates(text: str) -> Iterator[str]:
    for match in TOKEN.finditer(unicodedata.normalize("NFKC", text)):
        token = match[0]
        yield token.casefold()
        parts = list(PART.finditer(token))
        if len(parts) == 1 and parts[0][0] == token:
            continue
        for left, first in enumerate(parts):
            for right in range(left, len(parts)):
                yield token[first.start() : parts[right].end()].casefold()


def objects(value: object) -> Iterator[dict]:
    if isinstance(value, dict):
        if len(value) >= 2:
            yield value
        for child in value.values():
            yield from objects(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from objects(child)


def keep_json_string(match: re.Match[str]) -> str:
    return match[0] if match[0].startswith('"') else " "


def parameter_candidates(text: str, suffix: str, syntax: ast.AST | None) -> Iterator[str]:
    if suffix == ".toml":
        values = (tomllib.loads(text),)
    elif suffix in {".json", ".jsonc"}:
        cleaned = JSONC.sub(keep_json_string, text)
        if suffix == ".jsonc":
            cleaned = TRAILING_COMMA.sub(keep_json_string, cleaned)
        values = (json.loads(cleaned),)
    else:
        values = embedded_json(text)
    for value in values:
        for entry in objects(value):
            yield from canonical_params(entry)
    if syntax is not None:
        for node in ast.walk(syntax):
            if isinstance(node, ast.Dict) and len(node.keys) >= 2:
                try:
                    value = ast.literal_eval(node)
                except (TypeError, ValueError):
                    continue
                yield from canonical_params(value)


def embedded_json(text: str) -> Iterator[object]:
    decoder = json.JSONDecoder()
    end = 0
    for match in re.finditer(r'\{\s*"', text):
        if match.start() < end:
            continue
        try:
            result, end = decoder.raw_decode(text, match.start())
        except ValueError:
            continue
        yield result


def canonical_params(value: dict) -> Iterator[str]:
    if not all(isinstance(key, str) for key in value):
        return
    try:
        yield json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
    except (TypeError, ValueError):
        return


def private_imports(syntax: ast.AST) -> Iterator[int]:
    dynamic_names = {"__import__", "import_module"}
    for node in ast.walk(syntax):
        if isinstance(node, ast.ImportFrom) and node.module == "importlib" and not node.level:
            dynamic_names.update(
                alias.asname or alias.name for alias in node.names if alias.name == "import_module"
            )
    for node in ast.walk(syntax):
        modules: list[str] = []
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            modules = [node.module]
        elif isinstance(node, ast.Call) and node.args:
            target = node.func
            literal = node.args[0]
            is_import = (isinstance(target, ast.Name) and target.id in dynamic_names) or (
                isinstance(target, ast.Attribute) and target.attr == "import_module"
            )
            if is_import and isinstance(literal, ast.Constant) and isinstance(literal.value, str):
                modules = [literal.value]
        if any(module.partition(".")[0] in PRIVATE_MODULES for module in modules):
            yield node.lineno


class Boundary:
    def __init__(self) -> None:
        self.key = read_key()
        data = Path(MANIFEST).read_bytes().decode("ascii")
        lines = data.splitlines()
        self.digests = set(lines)
        if (
            not lines
            or data != "\n".join(sorted(self.digests)) + "\n"
            or not all(HEX.fullmatch(line) for line in lines)
        ):
            raise BoundaryError("Invalid sorted HMAC inventory.")
        self.exceptions = read_exceptions(self.digests)
        self.failed = False

    def matches(self, domain: bytes, candidates: Iterator[str]) -> set[str]:
        found = set()
        for candidate in set(candidates):
            try:
                message = candidate.encode()
            except UnicodeEncodeError:
                # These values cannot be emitted by the inventory generator.
                continue
            digest = hmac.digest(self.key, domain + b"\0" + message, "sha256").hex()
            if digest in self.digests:
                found.add(digest)
        return found

    def report(self, location: str, kind: str) -> None:
        self.failed = True
        print(f"{location}: {kind}", file=sys.stderr)

    def content(self, scope: str, path: str, content: bytes) -> None:
        path_match = self.matches(b"name", name_candidates(path))
        location = f"{scope} [redacted path]" if path_match else f"{scope} {path!r}"
        if path_match:
            self.report(location, "private-name in path")
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            # Names can appear in text fields of binary resources as well.
            text = content.decode("utf-8", errors="replace")
        suffix = PurePosixPath(path).suffix
        syntax = None
        if suffix in {".py", ".pyi"}:
            try:
                syntax = ast.parse(text)
            except SyntaxError:
                self.report(location, "cannot parse Python for private imports")
            else:
                for line in private_imports(syntax):
                    self.report(location, f"private import at line {line}")
        for label, domain, candidates in (
            ("private-name", b"name", name_candidates(text)),
            (
                "private parameter combination",
                b"params",
                parameter_candidates(text, suffix, syntax),
            ),
        ):
            try:
                hits = self.matches(domain, candidates)
            except ValueError:
                self.report(location, "cannot parse structured parameters")
                continue
            allowed = {digest for digest in hits if (scope, path, digest) in self.exceptions}
            if hits - allowed:
                self.report(location, f"{label} ({len(hits - allowed)} distinct matches)")

    def files(self, scope: str, entries: Iterator[tuple[str, bytes]]) -> None:
        with tempfile.TemporaryDirectory(prefix="ohlryn-boundary-") as directory:
            target = Path(directory)
            for path, content in entries:
                if not safe_path(path):
                    raise BoundaryError("Unsupported path in checked files.")
                self.content(scope, path, content)
                destination = target / path
                destination.parent.mkdir(parents=True, exist_ok=True)
                with destination.open("xb") as stream:
                    stream.write(content)
            self.leaks(scope, ["dir", directory])

    def leaks(self, label: str, args: list[str], data: bytes | None = None) -> None:
        result = subprocess.run(
            [
                "gitleaks",
                "--no-banner",
                "--redact=100",
                "--exit-code=47",
                "--config",
                str(Path(".gitleaks.toml").resolve()),
                *args,
            ],
            input=data,
            capture_output=True,
        )
        if result.returncode:
            kind = "gitleaks findings" if result.returncode == 47 else "gitleaks failure"
            self.report(label, kind)

    def metadata(self, label: str, data: bytes) -> None:
        text = data.decode("utf-8", errors="replace")
        hits = self.matches(b"name", name_candidates(text))
        hits |= self.matches(b"params", parameter_candidates(text, "", None))
        if hits:
            self.report(label, f"private-name or parameters ({len(hits)} distinct matches)")
        if data.strip():
            self.leaks(label, ["stdin"], data)


def tree_objects(ref: str) -> set[tuple[str, bytes]]:
    entries = set()
    for entry in git("ls-tree", "-rz", "--full-tree", ref).split(b"\0")[:-1]:
        info, path = entry.split(b"\t", 1)
        _, kind, oid = info.split()
        if kind != b"blob":
            raise BoundaryError("Cannot check a Git submodule as part of the public tree.")
        entries.add((os.fsdecode(path), oid))
    return entries


def changed_objects(revisions: list[str]) -> set[tuple[str, bytes]]:
    changes = git(
        "log",
        "--raw",
        "--format=",
        "--root",
        "--diff-merges=first-parent",
        "--diff-filter=AMT",
        "--no-renames",
        "--no-abbrev",
        "-z",
        *revisions,
        "--",
    ).split(b"\0")[:-1]
    entries = set()
    for info, path in zip(changes[::2], changes[1::2], strict=True):
        _, mode, _, oid, _ = info.split()
        if mode == b"160000":
            raise BoundaryError("Cannot check a Git submodule as part of the public tree.")
        entries.add((os.fsdecode(path), oid))
    return entries


def git_blobs(entries: set[tuple[str, bytes]]) -> Iterator[tuple[str, bytes]]:
    if not entries:
        return
    paths, ids = zip(*sorted(entries), strict=True)
    contents = git("cat-file", "--batch", data=b"\n".join(ids) + b"\n")
    offset = 0
    for path, oid in zip(paths, ids, strict=True):
        end = contents.index(b"\n", offset)
        actual, kind, size = contents[offset:end].split()
        if actual != oid or kind != b"blob":
            raise BoundaryError("Cannot read a Git file.")
        offset = end + 1
        size = int(size)
        yield path, contents[offset : offset + size]
        offset += size + 1


def archive_entries(path: Path, scope: str) -> Iterator[tuple[str, bytes]]:
    if scope == "wheel":
        with zipfile.ZipFile(path) as archive:
            for entry in archive.infolist():
                if not entry.is_dir():
                    yield entry.filename, archive.read(entry)
    else:
        with tarfile.open(path, "r:gz") as archive:
            for member in archive:
                if member.isdir():
                    continue
                if not member.isfile():
                    raise BoundaryError("Expected regular files in the source distribution.")
                stream = archive.extractfile(member)
                assert stream is not None
                with stream:
                    yield member.name, stream.read()


def commit_messages(boundary: Boundary, revisions: list[str]) -> None:
    records = git("log", "-z", "--format=%H%x00%B", *revisions, "--").split(b"\0")[:-1]
    for oid, body in zip(records[::2], records[1::2], strict=True):
        boundary.metadata(f"commit {oid.decode('ascii')[:12]}", body)


def check_history(
    boundary: Boundary, revisions: list[str], checked: set[tuple[str, bytes]]
) -> None:
    commit_messages(boundary, revisions)
    for path, content in git_blobs(changed_objects(revisions) - checked):
        boundary.content("tree", path, content)
    boundary.leaks("outgoing Git changes", ["git", f"--log-opts={shlex.join(revisions)}", "."])


def check_push(boundary: Boundary, remote: str, has_pr_body: bool) -> None:
    for line in sys.stdin:
        _, head, target, previous = line.split()
        if not head.strip("0"):
            continue
        if target.startswith("refs/heads/") and target != "refs/heads/main" and not has_pr_body:
            raise BoundaryError("Set OHLRYN_PR_BODY_FILE to the proposed or current PR body.")
        for oid in (head, previous):
            if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid) is None:
                raise BoundaryError("Invalid object ID in Git pre-push input.")
        git("rev-parse", "--verify", f"{head}^{{commit}}")
        tree = tree_objects(head)
        boundary.files("tree", git_blobs(tree))
        if previous.strip("0"):
            revisions = [f"{previous}..{head}"]
        else:
            revisions = [head, "--not", f"--remotes={remote}"]
        check_history(boundary, revisions, tree)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--tree", metavar="REF", help="scan the exact committed tree (default HEAD)")
    scope.add_argument(
        "--artifact", action="append", type=Path, help="scan a wheel or .tar.gz sdist"
    )
    scope.add_argument("--pre-push", metavar="REMOTE", help="read outgoing refs from Git on stdin")
    parser.add_argument("--commit-range", metavar="BASE..HEAD")
    parser.add_argument("--pr-body-file", type=Path, default=os.environ.get("OHLRYN_PR_BODY_FILE"))
    args = parser.parse_args()
    try:
        boundary = Boundary()
        checked_tree: set[tuple[str, bytes]] = set()
        if args.pr_body_file is not None:
            boundary.metadata("PR body", args.pr_body_file.read_bytes())
        if args.pre_push:
            check_push(boundary, args.pre_push, args.pr_body_file is not None)
        elif args.artifact:
            for archive in args.artifact:
                if archive.name.endswith(".whl"):
                    kind = "wheel"
                elif archive.name.endswith(".tar.gz"):
                    kind = "sdist"
                else:
                    raise BoundaryError("Expected a wheel or .tar.gz source distribution.")
                boundary.files(kind, archive_entries(archive, kind))
        else:
            ref = (args.tree or "HEAD") + "^{tree}"
            oid = git("rev-parse", "--verify", "--end-of-options", ref)
            checked_tree = tree_objects(oid.decode("ascii").strip())
            boundary.files("tree", git_blobs(checked_tree))
        if args.commit_range:
            start, separator, end = args.commit_range.partition("..")
            if not separator or not start or not end or end.startswith("."):
                raise BoundaryError("Expected a two-dot Git revision range.")
            commits = [
                git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
                .decode("ascii")
                .strip()
                for ref in (start, end)
            ]
            check_history(boundary, ["..".join(commits)], checked_tree)
        if not boundary.failed:
            print("Public boundary passed.")
        return int(boundary.failed)
    except BoundaryError as error:
        print(error, file=sys.stderr)
    except (
        OSError,
        ValueError,
        RuntimeError,
        subprocess.SubprocessError,
        tarfile.TarError,
        zipfile.BadZipFile,
    ):
        print("Public boundary could not read its inputs or run Git/gitleaks.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

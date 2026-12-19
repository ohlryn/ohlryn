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

FOLDED_DIGEST_PREFIX = "name-folded "
INVENTORY_FILE = "OHLRYN_PRIVATE_NAME_INVENTORY_FILE"
EXCEPTIONS_FILE = "OHLRYN_PRIVATE_NAME_EXCEPTIONS_FILE"
KEY_FILE = "OHLRYN_PRIVATE_NAME_KEY_FILE"
KEY_SECRET = "OHLRYN_PRIVATE_NAME_HMAC_KEY"
DEFAULT_KEY_FILE = "~/.config/ohlryn/private-name-hmac-v1.key"
HEX = re.compile(r"[0-9a-f]{64}")
TOKEN = re.compile(r"[\w-]+(?:\.[\w-]+)*")
PART = re.compile(r"[^._-]+")
SCRIPT_RUN = re.compile(r"[가-힣]+|(?:(?![가-힣])[\w.-])+")
NAME_SEPARATORS = str.maketrans("", "", "_-")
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


def read_private_file(variable: str, *, default: str | None = None) -> bytes:
    """Read a private input outside Git repositories."""
    filename = os.environ.get(variable)
    if filename:
        path = Path(filename).absolute()
    elif default is not None:
        path = Path(default).expanduser().absolute()
    else:
        raise BoundaryError(f"Set {variable} to a private file outside Git repositories.")
    try:
        resolved = path.resolve(strict=True)
    except FileNotFoundError:
        if not filename:
            raise BoundaryError(
                f"Default HMAC key file {default} is missing. Set {variable}."
            ) from None
        raise
    if within_git(path) or within_git(resolved):
        raise BoundaryError(f"Keep {variable} outside Git repositories.")
    with os.fdopen(os.open(resolved, os.O_RDONLY | os.O_NONBLOCK), "rb") as stream:
        mode = os.fstat(stream.fileno()).st_mode
        if not stat.S_ISREG(mode) or stat.S_IMODE(mode) & ~0o600:
            raise BoundaryError(f"Use a regular {variable} file with permissions at most 0600.")
        return stream.read()


def read_key() -> bytes:
    filename = os.environ.get(KEY_FILE)
    secret = os.environ.get(KEY_SECRET)
    if filename and secret:
        raise BoundaryError("Configure one HMAC key source.")
    if filename or (filename is None and secret is None):
        data = read_private_file(KEY_FILE, default=DEFAULT_KEY_FILE)
        secret = data.decode("ascii").removesuffix("\n") if len(data) <= 65 else None
    if secret is None or HEX.fullmatch(secret) is None:
        raise BoundaryError(f"Set {KEY_FILE} or {KEY_SECRET} to use the 32-byte hex HMAC key.")
    return bytes.fromhex(secret)


def safe_path(path: str) -> bool:
    return (
        isinstance(path, str)
        and "\\" not in path
        and not any(component in {"", ".", ".."} for component in path.split("/"))
    )


def read_inventory(data: bytes) -> tuple[set[str], set[str]]:
    text = data.decode("ascii")
    lines = text.splitlines()
    exact: set[str] = set()
    folded: set[str] = set()
    for line in lines:
        target = folded if line.startswith(FOLDED_DIGEST_PREFIX) else exact
        digest = line.removeprefix(FOLDED_DIGEST_PREFIX)
        if HEX.fullmatch(digest) is None:
            raise BoundaryError("Invalid HMAC inventory digest.")
        target.add(digest)
    if not exact or not folded or lines != sorted(set(lines)) or not text.endswith("\n"):
        raise BoundaryError("The v2 HMAC inventory requires sorted exact and folded digests.")
    return exact, folded


def read_exceptions(
    data: bytes,
    digests: set[str],
    folded: set[str],
) -> tuple[set[tuple[str, str, str]], dict[tuple[str, str], set[str]]]:
    result: set[tuple[str, str, str]] = set()
    history: dict[tuple[str, str], set[str]] = {}
    rows = json.loads(data)
    if not isinstance(rows, list):
        raise BoundaryError("Expected an array of public-boundary exceptions.")
    for row in rows:
        fields = {"scope", "path", "hmac", "reason"}
        if not isinstance(row, dict) or not all(isinstance(value, str) for value in row.values()):
            raise BoundaryError("Invalid public-boundary exception.")
        is_history = row.get("scope") == "history"
        if (
            set(row) != (fields | {"blob_hmac"} if is_history else fields)
            or not safe_path(row["path"])
            or any(char in row["path"] for char in "*?[]")
            or not row["reason"].strip()
        ):
            raise BoundaryError("Invalid public-boundary exception.")
        if is_history:
            if HEX.fullmatch(row["blob_hmac"]) is None or row["hmac"] not in folded:
                raise BoundaryError(
                    "History exceptions require a keyed blob digest and a folded name digest."
                )
            approved = history.setdefault((row["path"], row["blob_hmac"]), set())
            if row["hmac"] in approved:
                raise BoundaryError("Duplicate public-boundary exception.")
            approved.add(row["hmac"])
        else:
            if row["scope"] not in {"tree", "sdist", "wheel"} or row["hmac"] not in digests:
                raise BoundaryError("Invalid public-boundary exception.")
            entry = (row["scope"], row["path"], row["hmac"])
            if entry in result:
                raise BoundaryError("Duplicate public-boundary exception.")
            result.add(entry)
    return result, history


def fold_name(text: str) -> str:
    if not text.isascii():
        text = unicodedata.normalize("NFKC", text)
    return text.casefold().translate(NAME_SEPARATORS)


def name_spans(token: str) -> Iterator[tuple[int, int]]:
    yield 0, len(token)
    if token.isascii() and not any(separator in token for separator in "._-"):
        return
    ranges = [(0, len(token))]
    if not token.isascii() and len(runs := list(SCRIPT_RUN.finditer(token))) > 1:
        ranges.extend(run.span() for run in runs)
    for start, end in ranges:
        parts = list(PART.finditer(token, start, end))
        for left, first in enumerate(parts):
            for right in range(left, len(parts)):
                yield first.start(), parts[right].end()


def name_candidates(text: str) -> Iterator[str]:
    for match in TOKEN.finditer(unicodedata.normalize("NFKC", text)):
        token = match[0]
        for start, end in name_spans(token):
            yield token[start:end].casefold()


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
    def __init__(self, manifest: Path | None = None) -> None:
        """Read the private inventory and exceptions, or a generated inventory without them."""
        self.key = read_key()
        if manifest is None:
            inventory = read_private_file(INVENTORY_FILE)
            exceptions = read_private_file(EXCEPTIONS_FILE)
        else:
            inventory, exceptions = manifest.read_bytes(), b"[]"
        self.digests, self.folded_digests = read_inventory(inventory)
        self.exceptions, self.history_exceptions = read_exceptions(
            exceptions, self.digests | self.folded_digests, self.folded_digests
        )
        self.failed = False

    def matches(self, domain: bytes, candidates: Iterator[str]) -> set[str]:
        found = set()
        inventory = self.folded_digests if domain == b"name-folded" else self.digests
        for candidate in set(candidates):
            try:
                message = candidate.encode()
            except UnicodeEncodeError:
                # These values cannot be emitted by the inventory generator.
                continue
            digest = hmac.digest(self.key, domain + b"\0" + message, "sha256").hex()
            if digest in inventory:
                found.add(digest)
        return found

    def name_matches(self, text: str) -> set[str]:
        candidates = set(name_candidates(text))
        return self.matches(b"name", iter(candidates)) | self.matches(
            b"name-folded", (fold_name(candidate) for candidate in candidates)
        )

    def report(self, location: str, kind: str) -> None:
        self.failed = True
        print(f"{location}: {kind}", file=sys.stderr)

    def content(self, scope: str, path: str, content: bytes, *, blob: str = "") -> None:
        path_match = self.name_matches(path)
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
        names = self.name_matches(text)
        if scope == "history" and blob:
            blob_digest = hmac.digest(
                self.key, b"history-blob\0" + blob.encode("ascii"), "sha256"
            ).hex()
            names -= self.history_exceptions.get((path, blob_digest), set())
        self.report_matches(scope, path, location, "private-name", names)
        try:
            params = self.matches(b"params", parameter_candidates(text, suffix, syntax))
        except ValueError:
            self.report(location, "cannot parse structured parameters")
        else:
            self.report_matches(scope, path, location, "private parameter combination", params)

    def report_matches(
        self, scope: str, path: str, location: str, label: str, hits: set[str]
    ) -> None:
        unexpected = {digest for digest in hits if (scope, path, digest) not in self.exceptions}
        if unexpected:
            self.report(location, f"{label} ({len(unexpected)} distinct matches)")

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
        hits = self.name_matches(text)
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


def git_blob_records(entries: set[tuple[str, bytes]]) -> Iterator[tuple[str, bytes, bytes]]:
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
        yield path, oid, contents[offset : offset + size]
        offset += size + 1


def git_blobs(entries: set[tuple[str, bytes]]) -> Iterator[tuple[str, bytes]]:
    for path, _, data in git_blob_records(entries):
        yield path, data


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
    for path, oid, content in git_blob_records(changed_objects(revisions) - checked):
        boundary.content("history", path, content, blob=oid.decode("ascii"))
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

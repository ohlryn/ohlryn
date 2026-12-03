"""git-filter-repo callbacks. The rule file is private and lives outside Git."""

from __future__ import annotations

import json
import os
import re
import unicodedata
from functools import cache, lru_cache
from pathlib import Path
from typing import NotRequired, TypedDict

from check_public_boundary import TOKEN, canonical_params, fold_name, name_spans
from short_names import ShortRule

RULE_FILE = "OHLRYN_HISTORY_RULE_FILE"
COUNT_FILE = "OHLRYN_HISTORY_COUNT_FILE"


class Rules(TypedDict):
    names: dict[str, str]
    folded_names: dict[str, str]
    credentials: dict[str, str]
    parameters: list[str]
    short_rules: NotRequired[list[ShortRule]]
    short_blobs: NotRequired[dict[str, list[int]]]


@cache
def rules() -> Rules:
    path = Path(os.environ[RULE_FILE])
    data = path.read_bytes()
    path.unlink()
    return json.loads(data)


class NameRewriter:
    def __init__(self, names: dict[str, str], folded: dict[str, str]) -> None:
        self.names = names
        self.folded = folded
        self.ascii_names = tuple(name.encode() for name in names if name.isascii())
        self.ascii_folded = tuple(name.encode() for name in folded if name.isascii())
        self.token = lru_cache(maxsize=32_768)(self.replace_token)

    def replace_token(self, token: str) -> tuple[str, int]:
        normalized = unicodedata.normalize("NFKC", token)
        pieces: list[str] = []
        end = 0
        count = 0
        spans = sorted(set(name_spans(normalized)), key=lambda span: (span[0], -span[1]))
        for start, stop in spans:
            if start < end:
                continue
            candidate = normalized[start:stop]
            replacement = self.names.get(candidate.casefold())
            if replacement is None:
                replacement = self.folded.get(fold_name(candidate))
            if replacement is not None:
                pieces.extend((normalized[end:start], replacement))
                end = stop
                count += 1
        return ("".join((*pieces, normalized[end:])), count) if count else (token, 0)

    def replace(self, data: bytes) -> tuple[bytes, int]:
        if not (self.names or self.folded):
            return data, 0
        if data.isascii():
            lowered = data.lower()
            if not any(name in lowered for name in self.ascii_names):
                folded = lowered.translate(None, b"_-")
                if not any(name in folded for name in self.ascii_folded):
                    return data, 0
        count = 0

        def replace(match: re.Match[str]) -> str:
            nonlocal count
            rewritten, hits = self.token(match[0])
            count += hits
            return rewritten

        def segment(match: re.Match[str]) -> str:
            before = count
            original = match[0]
            normalized = TOKEN.sub(replace, unicodedata.normalize("NFKC", original))
            return normalized if count != before else original

        text = data.decode("utf-8", errors="surrogateescape")
        rewritten = TOKEN.sub(replace, text) if text.isascii() else re.sub(r"\S+", segment, text)
        return (rewritten.encode("utf-8", errors="surrogateescape"), count) if count else (data, 0)


@cache
def name_rewriter() -> NameRewriter:
    return NameRewriter(rules()["names"], rules()["folded_names"])


def record(kind: str, count: int) -> None:
    with Path(os.environ[COUNT_FILE]).open("a", encoding="ascii") as stream:
        stream.write(f"{kind} {count}\n")


@cache
def credential_rules() -> list[tuple[bytes, bytes]]:
    credentials = rules()["credentials"]
    return [
        (match.encode(), credentials[match].encode())
        for match in sorted(credentials, key=lambda match: (-len(match), match))
    ]


@cache
def parameter_rules() -> frozenset[str]:
    return frozenset(rules()["parameters"])


def scrub_json(value: object) -> tuple[object, int]:
    if isinstance(value, dict):
        if len(value) >= 2 and any(item in parameter_rules() for item in canonical_params(value)):
            return {}, 1
        entries = [(key, *scrub_json(child)) for key, child in value.items()]
        return {key: child for key, child, _ in entries}, sum(count for _, _, count in entries)
    if isinstance(value, list):
        items = [scrub_json(child) for child in value]
        return [child for child, _ in items], sum(count for _, count in items)
    return value, 0


def rewrite_parameters(data: bytes) -> bytes:
    if not parameter_rules() or not data.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(
        (b"{", b"["),
    ):
        return data
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        return data
    result, count = scrub_json(value)
    if not count:
        return data
    record("parameter_objects", count)
    return (json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode(
        "utf-8", errors="backslashreplace"
    )


@cache
def short_rules() -> tuple[list[int], list[tuple[re.Pattern[bytes], bytes]]]:
    specs = rules().get("short_rules", [])
    return (
        [i for i, spec in enumerate(specs) if spec["path"] == "*"],
        [(re.compile(spec["pattern"].encode()), spec["replacement"].encode()) for spec in specs],
    )


def rewrite(data: bytes, kind: str, oid: bytes | None = None) -> bytes:
    if kind == "blob":
        data = rewrite_parameters(data)
    for match, replacement in credential_rules():
        count = data.count(match)
        if count:
            data = data.replace(match, replacement)
            record(f"credential_{kind}", count)
    result, count = name_rewriter().replace(data)
    if count:
        record(kind, count)
    broad, compiled = short_rules()
    scoped = rules().get("short_blobs", {}).get(oid.decode("ascii"), []) if oid else []
    for index in (*broad, *scoped):
        pattern, replacement = compiled[index]
        result, count = pattern.subn(replacement, result)
        if count:
            record(f"short_{kind}", count)
    return result

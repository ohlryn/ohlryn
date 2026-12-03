"""Run git-filter-repo with callbacks and drain its fast-import replies."""

from __future__ import annotations

import runpy
import sys
from collections.abc import Callable, Mapping
from typing import Protocol

from replacements import rewrite


class Commit(Protocol):
    original_id: bytes | None


class Blob(Protocol):
    data: bytes
    original_id: bytes | None


def rewrite_blob(blob: Blob, _: object) -> None:
    blob.data = rewrite(blob.data, "blob", blob.original_id)


def rewrite_filename(filename: bytes | None) -> bytes | None:
    return rewrite(filename, "path") if filename is not None else None


def main() -> None:
    tool = runpy.run_path(sys.argv[1])
    tool["setup_gettext"]()
    options = tool["FilteringOptions"].parse_args(sys.argv[2:])
    previous: bytes | None = None

    def drain_import(commit: Commit, metadata: Mapping[str, Callable[[bytes], bytes]]) -> None:
        nonlocal previous
        # Keep fast-import from filling its reply pipe while filter-repo writes the next blob.
        if previous is not None:
            metadata["commit_rename_func"](previous)
        previous = commit.original_id

    tool["RepoFilter"](
        options,
        blob_callback=rewrite_blob,
        filename_callback=rewrite_filename,
        message_callback=lambda value: rewrite(value, "message"),
        refname_callback=lambda value: rewrite(value, "ref"),
        commit_callback=drain_import,
    ).run()


if __name__ == "__main__":
    main()

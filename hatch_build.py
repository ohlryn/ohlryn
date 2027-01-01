from __future__ import annotations

import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

SOURCE_COMMIT = "ohlryn/_source_commit.txt"


def _source_commit(root: Path) -> str:
    try:
        if not (root / ".git").exists():
            return (root / SOURCE_COMMIT).read_text(encoding="ascii").strip()
        status = subprocess.check_output(
            ["git", "status", "--porcelain", "--untracked-files=all"], cwd=root, text=True
        )
        if not status:
            return subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=root, text=True
            ).strip()
    except (OSError, UnicodeError, subprocess.CalledProcessError):
        pass
    return ""


class SourceCommitHook(BuildHookInterface):
    def initialize(self, version: str, build_data: dict) -> None:
        self._temporary = None
        if version == "editable":
            return
        commit = _source_commit(Path(self.root))
        if re.fullmatch(r"[0-9a-f]{40}", commit):
            self._temporary = TemporaryDirectory()
            marker = Path(self._temporary.name) / "_source_commit.txt"
            marker.write_text(commit + "\n", encoding="ascii")
            build_data["force_include"][str(marker)] = SOURCE_COMMIT

    def finalize(self, version: str, build_data: dict, artifact_path: str) -> None:
        if self._temporary is not None:
            self._temporary.cleanup()

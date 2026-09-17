"""What keeps two allocation dry-runs from planning the same account at once.

A dry-run submits nothing, so running two is not a trading accident. It is
still worth preventing: both read the same account, both spend the same
per-second budget, and an operator reading two interleaved plans for one
account cannot tell which one the account is actually in.

The lock is per account rather than per process or per host. Two accounts are
two independent runs and have no reason to wait for each other; the same
account twice is the case worth refusing.
"""

from __future__ import annotations

import fcntl
import re
from pathlib import Path
from types import TracebackType
from typing import Final, TextIO

#: The fingerprint is used as a directory name, so it has to be one. A
#: SHA-256 hex digest already is; this refuses anything that is not rather
#: than letting a crafted value walk out of the state root.
_FINGERPRINT: Final = re.compile(r"^[A-Za-z0-9_-]+$")

_LOCK_NAME: Final = "allocation-dry-run.lock"


class AllocationRunInProgress(RuntimeError):
    """Another dry-run holds this account's lock."""


class AllocationAccountLock:
    """A non-blocking, account-scoped lock held for one dry-run.

    Non-blocking on purpose. A dry-run is something an operator starts and
    watches; queueing behind another one would leave them looking at a process
    that says nothing until the first finishes.
    """

    def __init__(self, state_root: Path, account_fingerprint: str) -> None:
        if not _FINGERPRINT.fullmatch(account_fingerprint):
            raise ValueError("allocation account fingerprint is not a usable directory name")
        self.path = state_root / account_fingerprint / _LOCK_NAME
        self._file: TextIO | None = None

    def __enter__(self) -> AllocationAccountLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            handle.close()
            raise AllocationRunInProgress(
                "an allocation dry-run is already running for this account"
            ) from exc
        self._file = handle
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self._file is None:
            return
        fcntl.flock(self._file.fileno(), fcntl.LOCK_UN)
        self._file.close()
        self._file = None


__all__ = ["AllocationAccountLock", "AllocationRunInProgress"]

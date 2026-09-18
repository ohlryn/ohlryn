"""One lock per account, wherever the documents that reach it happen to live.

**Why this is not under a directory a document names.** The thing worth
preventing is two *independently configured* processes acting on one account --
two live documents with their own runtime directories, an allocation submission
running beside a live driver, a local test pointed at production credentials.
A lock that lives under a path each document supplies cannot prevent that: the
two documents disagreeing about the path is the same mistake, one level up. So
the path is derived from the account alone, and configuration has no say in
whether two runs collide.

That leaves one root, on one machine, per user. `flock` is a kernel lock on an
open descriptor, so a process that dies without unwinding still releases it, and
two processes on **different machines** are not covered by this or by anything
else here. An account reached from two hosts needs a lock those hosts share, and
this is not one.

Ohlryn already had two locks for this and they could not see each other:
`RuntimeDirectory` held a live run's directory, and the allocation lock held a
subdirectory of whatever `state_directory` the allocation document named. Both
were right about the danger and wrong about its scope -- the account is what two
runs actually share, not a directory.
"""

from __future__ import annotations

import fcntl
import os
import re
from pathlib import Path
from types import TracebackType
from typing import Final, TextIO

#: The fingerprint names a directory, so it has to be one. A SHA-256 hex digest
#: already is; anything else is refused rather than allowed to walk out of the
#: root with a `..` in it.
_FINGERPRINT: Final = re.compile(r"^[A-Za-z0-9_-]+$")

#: Per user, not per project. See the module docstring: a project-relative root
#: would be a path two documents could disagree about, which is the failure this
#: lock exists to prevent.
DEFAULT_ACCOUNT_LOCK_ROOT: Final = Path("~/.ohlryn/accounts")

#: Machine state, not document configuration -- which is why it is an
#: environment variable and not a config field. A document naming this path
#: would reopen the hole: two documents could then name two different ones.
#: What it is actually for is a process that must not touch the operator's real
#: locks, and the only such process is a test, including one this suite starts
#: as a subprocess where a patched module constant cannot reach.
ACCOUNT_LOCK_ROOT_ENV: Final = "OHLRYN_ACCOUNT_LOCK_ROOT"

_LOCK_NAME: Final = "account.lock"


class AccountInUse(RuntimeError):
    """Another Ohlryn process already holds this account."""


class AccountLock:
    """Exclusive use of one account, for one process on this machine at a time.

    Non-blocking on purpose. Both holders are things an operator starts and
    watches; queueing behind the other would leave them looking at a process
    that says nothing until the first finishes, which reads as a hang.
    """

    __slots__ = ("path", "_file")

    def __init__(self, account_fingerprint: str, *, root: Path | None = None) -> None:
        if not _FINGERPRINT.fullmatch(account_fingerprint):
            raise ValueError("account fingerprint is not a usable directory name")
        base = Path(root) if root is not None else _configured_root()
        self.path = base.expanduser() / account_fingerprint / _LOCK_NAME
        self._file: TextIO | None = None

    def __enter__(self) -> AccountLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            handle.close()
            raise AccountInUse(
                f"another Ohlryn process is already acting on this account (lock: {self.path})"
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


def _configured_root() -> Path:
    override = os.environ.get(ACCOUNT_LOCK_ROOT_ENV)
    if override:
        return Path(override)
    return DEFAULT_ACCOUNT_LOCK_ROOT


def account_fingerprint_of(venue: object) -> str | None:
    """The account a venue can name, or `None` for one that cannot.

    An optional capability rather than an `IExchange` method, the same way
    `CLIENT_ORDER_ID_SUPPORTED` is: a venue that cannot name its account keeps
    the protection it had, and no existing adapter has to grow a member to say
    something it does not know. When a venue does name one, two runs reaching
    that account collide here instead of at the exchange.
    """

    # Read directly rather than through `declared()`. That reader is for the
    # `ClassVar`s `IExchange` declares, and it asks whether the venue really
    # wrote the name down before reading it -- which is right for those and
    # wrong for this one. An account fingerprint is instance-level by nature and
    # a connector may well answer it from `__getattr__`; asking first would read
    # that as "no account" and drop the lock, silently, which is the failure
    # this whole function exists to avoid.
    #
    # `getattr(..., None)` is still not it: absence and breakage look the same
    # to it. So the `AttributeError` is caught and then asked why -- something
    # on the class declaring the name means a property or slot raised, and a
    # broken venue is not an account-less one.
    try:
        fingerprint = venue.account_fingerprint  # type: ignore[attr-defined]
    except AttributeError:
        if hasattr(type(venue), "account_fingerprint"):
            raise
        return None
    if not isinstance(fingerprint, str) or not _FINGERPRINT.fullmatch(fingerprint):
        return None
    return fingerprint


__all__ = [
    "ACCOUNT_LOCK_ROOT_ENV",
    "DEFAULT_ACCOUNT_LOCK_ROOT",
    "AccountInUse",
    "AccountLock",
    "account_fingerprint_of",
]

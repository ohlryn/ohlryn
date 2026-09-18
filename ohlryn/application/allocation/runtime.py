"""What keeps two allocation runs from acting on the same account at once.

A dry-run submits nothing, so running two is not a trading accident. It is
still worth preventing: both read the same account, both spend the same
per-second budget, and an operator reading two interleaved plans for one
account cannot tell which one the account is actually in. A submission is the
trading accident, and the same lock covers it.

**The lock moved out of this package.** It used to live under the
`state_directory` this document names, which made it invisible to a live driver
holding its own runtime directory on the same account. What two runs share is
the account, not a directory, so the lock is derived from the account alone --
see `ohlryn.application.accounts`. `AllocationRunInProgress` stays as the name
this package raises, because "an allocation run is already going" is what an
operator of *this* command needs to read.
"""

from __future__ import annotations

from pathlib import Path

from ohlryn.application.accounts import AccountInUse, AccountLock


class AllocationRunInProgress(RuntimeError):
    """Another Ohlryn process holds this account."""


class AllocationAccountLock:
    """Exclusive use of one account for the length of one allocation command.

    A thin naming layer over `AccountLock`: the file is the shared one, so a
    live driver on this account is refused here and this run is refused there.
    """

    __slots__ = ("_lock",)

    def __init__(self, account_fingerprint: str, *, root: Path | None = None) -> None:
        self._lock = AccountLock(account_fingerprint, root=root)

    @property
    def path(self) -> Path:
        return self._lock.path

    def __enter__(self) -> AllocationAccountLock:
        try:
            self._lock.__enter__()
        except AccountInUse as exc:
            raise AllocationRunInProgress(str(exc)) from exc
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self._lock.__exit__(None, None, None)


__all__ = ["AllocationAccountLock", "AllocationRunInProgress"]

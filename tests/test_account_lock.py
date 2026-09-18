"""One account, one Ohlryn process -- across documents that never met.

The danger this closes is two *independently configured* runs on one account:
two live documents with their own runtime directories, or an allocation
submission beside a live driver. Each used to hold its own lock and neither
could see the other.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ohlryn.application.accounts import (
    AccountInUse,
    AccountLock,
    account_fingerprint_of,
)
from ohlryn.application.allocation import AllocationAccountLock, AllocationRunInProgress

_ACCOUNT = "a" * 64
_OTHER = "b" * 64


def test_two_runs_on_one_account_collide_even_from_different_directories() -> None:
    """This is the whole point: neither side names the path, so neither can miss.

    Before, a live run locked `config.runtime.directory` and an allocation run
    locked a subdirectory of `account.state_directory`. Two documents naming
    different directories produced two locks and no protection at all.
    """

    with AccountLock(_ACCOUNT):
        with pytest.raises(AccountInUse):
            with AccountLock(_ACCOUNT):
                pass


def test_an_allocation_run_and_a_live_run_refuse_each_other() -> None:
    """The two paths have different names for the same file, and that is fine.

    An operator of the allocation command reads "an allocation run is already
    going"; a live run reads its own. What matters is that the file is one.
    """

    with AccountLock(_ACCOUNT):
        with pytest.raises(AllocationRunInProgress):
            with AllocationAccountLock(_ACCOUNT):
                pass

    # And the other way round -- a live run started second is the same accident.
    with AllocationAccountLock(_ACCOUNT):
        with pytest.raises(AccountInUse):
            with AccountLock(_ACCOUNT):
                pass

    assert AccountLock(_ACCOUNT).path == AllocationAccountLock(_ACCOUNT).path


def test_two_accounts_do_not_wait_for_each_other() -> None:
    with AccountLock(_ACCOUNT), AccountLock(_OTHER):
        pass


def test_the_lock_is_released_for_the_next_run() -> None:
    with AccountLock(_ACCOUNT):
        pass
    with AccountLock(_ACCOUNT):
        pass


def test_a_fingerprint_that_is_not_a_directory_name_is_refused() -> None:
    # A fingerprint reaches this from a connector; one carrying `..` would walk
    # the lock out of the root and stop locking anything.
    for bad in ("../escape", "a/b", "", "with space"):
        with pytest.raises(ValueError, match="fingerprint"):
            AccountLock(bad)


def test_a_venue_that_cannot_name_an_account_keeps_what_it_had() -> None:
    """An optional capability, so no existing adapter has to grow a member."""

    class Anonymous:
        pass

    class Named:
        account_fingerprint = _ACCOUNT

    class Confused:
        account_fingerprint = 17

    class Unusable:
        account_fingerprint = "../escape"

    assert account_fingerprint_of(Anonymous()) is None
    assert account_fingerprint_of(Named()) == _ACCOUNT
    # A venue answering something unusable is treated as one that cannot answer,
    # not as a crash at run start and not as a lock on a path outside the root.
    assert account_fingerprint_of(Confused()) is None
    assert account_fingerprint_of(Unusable()) is None


def test_the_default_root_is_per_user_rather_than_per_project() -> None:
    """Loaded past the conftest's redirect, because that is what hides a break.

    Every other test here runs against a redirected root, so a default quietly
    changed to something project-relative -- the one shape that would undo this
    whole mechanism, since two documents could then sit under different ones --
    would leave the suite entirely green. This reads the module as shipped.
    """

    import importlib.util

    spec = importlib.util.find_spec("ohlryn.application.accounts")
    assert spec is not None and spec.loader is not None
    shipped = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(shipped)

    root = shipped.DEFAULT_ACCOUNT_LOCK_ROOT
    assert root == Path("~/.ohlryn/accounts")
    # `~`-anchored, so it resolves per user rather than per working directory.
    assert str(root).startswith("~")


def test_the_one_shipped_venue_that_names_an_account_is_actually_bound() -> None:
    """Every other test here uses a toy, and a toy cannot catch a rename.

    `KisUsStockClient` is the only venue in the tree that can name an account.
    If its property stopped answering something the lock accepts -- a rename, a
    changed digest, a stray space -- the runner would take no lock and nothing
    else in this file would notice.
    """

    from ohlryn.live import KisUsStockClient, Secret

    client = KisUsStockClient(
        app_key=Secret("k"),
        app_secret=Secret("s"),
        account_no=Secret("12345678-01"),
    )

    assert account_fingerprint_of(client) == client.account_fingerprint
    # And it is usable as a directory name, which is what the lock needs of it.
    assert AccountLock(client.account_fingerprint).path.parent.name == client.account_fingerprint


def test_a_venue_whose_account_property_raises_is_not_read_as_having_none() -> None:
    """The failure that would delete this mechanism without failing a test."""

    class Broken:
        @property
        def account_fingerprint(self) -> str:
            raise AttributeError("_account_no")

    with pytest.raises(AttributeError):
        account_fingerprint_of(Broken())


@pytest.mark.parametrize("shape", ["instance-attribute", "dataclass-field", "slots", "property"])
def test_a_venue_may_name_its_account_in_any_ordinary_way(shape: str) -> None:
    """네 모양 다 계좌를 말한 것이다. 클래스만 물으면 두 개가 조용히 빠진다.

    `__init__` 에서 속성을 세우는 것과 기본값 없는 dataclass 필드는 파이썬에서
    이것을 쓰는 가장 흔한 두 방식인데, `hasattr(type(venue), ...)` 는 둘 다
    "계좌 없음" 으로 읽는다 — 락이 통째로 빠지고 아무 경고도 없다.
    """

    from dataclasses import dataclass

    class Attribute:
        def __init__(self) -> None:
            self.account_fingerprint = _ACCOUNT

    @dataclass
    class Field:
        account_fingerprint: str

    class Slotted:
        __slots__ = ("account_fingerprint",)

        def __init__(self) -> None:
            self.account_fingerprint = _ACCOUNT

    class Property:
        @property
        def account_fingerprint(self) -> str:
            return _ACCOUNT

    venue = {
        "instance-attribute": Attribute,
        "dataclass-field": lambda: Field(_ACCOUNT),
        "slots": Slotted,
        "property": Property,
    }[shape]()

    assert account_fingerprint_of(venue) == _ACCOUNT

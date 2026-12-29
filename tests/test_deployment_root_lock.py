from __future__ import annotations

import fcntl
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from ohlryn.deployment import _host
from ohlryn.deployment.integrity import canonical_bytes


def _enter(root: Path) -> None:
    with _host._root_lock(root):
        pass


def test_a_second_first_use_waits_while_the_first_adopts_an_empty_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_thread = threading.current_thread()
    second_waits_or_ends = threading.Event()
    second: list = []
    link, flock = _host.os.link, fcntl.flock

    def enter_second() -> None:
        try:
            _enter(tmp_path)
        finally:
            second_waits_or_ends.set()

    def link_after_second_arrives(source, target) -> None:
        if not second:
            second.append(pool.submit(enter_second))
            second_waits_or_ends.wait()
        link(source, target)

    def flock_announcing_second(descriptor, operation) -> None:
        if threading.current_thread() is not first_thread:
            second_waits_or_ends.set()
        flock(descriptor, operation)

    monkeypatch.setattr(_host.os, "link", link_after_second_arrives)
    monkeypatch.setattr(_host.fcntl, "flock", flock_announcing_second)
    with ThreadPoolExecutor(max_workers=1) as pool:
        _enter(tmp_path)
        second[0].result()

    assert (tmp_path / ".owner.json").read_bytes() == canonical_bytes(_host.OWNER)


@pytest.mark.parametrize(
    ("name", "contents", "reason"),
    [
        ("user-file", b"preserve", "refuse unmanaged runtime root"),
        (".owner.json", b'{"kind": "someone-else"}', "immutable artifact differs"),
    ],
)
def test_a_refused_root_is_left_as_it_was(
    tmp_path: Path, name: str, contents: bytes, reason: str
) -> None:
    (tmp_path / name).write_bytes(contents)

    with pytest.raises(ValueError, match=reason):
        _enter(tmp_path)

    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == {name: contents}

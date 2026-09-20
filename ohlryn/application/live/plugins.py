"""Importing the strategies, venue and adapters a live run is composed from.

Every external part of a live run arrives the same way: a ``module:attribute``
reference the config states and this module resolves. One mechanism rather than
one per role, because the direction of the dependency is what matters -- Ohlryn
never learns a consumer's module names -- and a second loading convention would
only be a second thing to document.

Referenced code is trusted and executes on import, exactly as strategy sources
do. A ``workspace`` directory is put on the import path for the length of the
resolution so a standalone run can keep its plugins beside its config without
installing them.
"""

from __future__ import annotations

import importlib
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ohlryn.application.live.errors import LivePluginError


@contextmanager
def plugin_path(workspace: Path | None) -> Iterator[None]:
    """Put ``workspace`` first on the import path, and take it off again.

    Scoped rather than permanent: a library host that composes a run itself
    should not find its own import path quietly rewritten afterwards.
    """

    if workspace is None:
        yield
        return
    if not workspace.is_dir():
        raise LivePluginError(f"plugin workspace is not a directory: {workspace}")
    entry = str(workspace)
    sys.path.insert(0, entry)
    try:
        yield
    finally:
        try:
            sys.path.remove(entry)
        except ValueError:  # pragma: no cover - another caller already removed it
            pass


def load_plugin(reference: str, *, label: str) -> Any:
    """Resolve one ``module:attribute`` reference to the object it names."""

    module_name, _, attribute = reference.partition(":")
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        raise LivePluginError(f"{label} {reference!r} cannot be imported: {exc}") from exc
    try:
        return getattr(module, attribute)
    except AttributeError as exc:
        raise LivePluginError(
            f"{label} {reference!r} names no attribute {attribute!r} in {module_name}"
        ) from exc


def call_plugin(reference: str, *, label: str, **keywords: Any) -> Any:
    """Resolve a reference and call it, reporting a refusal rather than a trace.

    A plugin that raises while being built is a caller's problem to fix, so the
    reference that produced it is named. The original exception stays chained
    for whoever needs the detail.

    The keywords are named in the refusal as well, because the usual way to get
    here is a factory whose signature does not match the one this call site
    passes -- and the exception a wrong signature raises says what was *not*
    accepted without saying what was offered. "takes no arguments" is a
    complete sentence and a useless one; the reader needs to know the call was
    made with `runtime_directory`.
    """

    factory = load_plugin(reference, label=label)
    if not callable(factory):
        raise LivePluginError(f"{label} {reference!r} is not callable")
    try:
        return factory(**keywords)
    except Exception as exc:  # noqa: BLE001 - the reference is the useful context
        offered = ", ".join(sorted(keywords)) or "no keywords"
        raise LivePluginError(
            f"{label} {reference!r} failed to build, called with {offered}: {exc}"
        ) from exc


__all__ = ["call_plugin", "load_plugin", "plugin_path"]

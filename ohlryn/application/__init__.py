"""Application use cases over public domain contracts."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ohlryn.application.data_queries import (
        CandleQuery,
        CandleQueryResult,
        CandleQueryService,
    )


__all__ = ["CandleQuery", "CandleQueryResult", "CandleQueryService"]

_SOURCE_MODULES = {
    "CandleQuery": "ohlryn.application.data_queries",
    "CandleQueryResult": "ohlryn.application.data_queries",
    "CandleQueryService": "ohlryn.application.data_queries",
}


def __getattr__(name: str) -> Any:
    module_name = _SOURCE_MODULES.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))

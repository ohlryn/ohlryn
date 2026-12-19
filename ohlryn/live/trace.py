"""Task-local tracing for live operations.

Only code-defined stages and outcomes enter a record. IDs are generated here,
and exceptions are classified without reading their message or traceback.
The completion timestamp uses the Unix clock and the duration is monotonic.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
from secrets import token_hex
from time import perf_counter_ns, time_ns
from typing import Literal, NotRequired, TypedDict


class TraceStage(StrEnum):
    LIVE_RUN = "live.run"


_Outcome = Literal["ok", "error", "cancelled"]
_ErrorCode = Literal["timeout", "exception"]


TraceRecord = TypedDict(
    "TraceRecord",
    {
        "run_id": str,
        "trace_id": str,
        "span_id": str,
        "parent_span_id": str | None,
        "timestamp_ns": int,
        "duration_ns": int,
        "stage": TraceStage,
        "outcome": _Outcome,
        "error.type": NotRequired[_ErrorCode],
    },
)


@dataclass(frozen=True, slots=True)
class _Run:
    run_id: str
    submit: Callable[[TraceRecord], None]


@dataclass(frozen=True, slots=True)
class _Span:
    trace_id: str
    span_id: str


_run: ContextVar[_Run | None] = ContextVar("trace_run", default=None)
_span: ContextVar[_Span | None] = ContextVar("trace_span", default=None)


def _id(size: int) -> str:
    value = token_hex(size)
    while not value.strip("0"):
        value = token_hex(size)
    return value


@contextmanager
def trace_run(submit: Callable[[TraceRecord], None]) -> Iterator[None]:
    """Bind a new run to this task and tasks it starts."""
    run_token = _run.set(_Run(_id(16), submit))
    span_token = _span.set(None)
    try:
        yield
    finally:
        _span.reset(span_token)
        _run.reset(run_token)


@contextmanager
def trace_span(stage: TraceStage, *, root: bool = False) -> Iterator[None]:
    """Record the completed span. Use root for independent work in the run."""
    run = _run.get()
    if run is None or type(stage) is not TraceStage:
        yield
        return

    parent = None if root else _span.get()
    span = _Span(_id(16) if parent is None else parent.trace_id, _id(8))
    span_token = _span.set(span)
    started = perf_counter_ns()
    outcome: _Outcome = "ok"
    error: _ErrorCode | None = None
    try:
        yield
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    except BaseException as exc:
        outcome = "error"
        error = "timeout" if isinstance(exc, TimeoutError) else "exception"
        raise
    finally:
        _span.reset(span_token)
        record: TraceRecord = {
            "run_id": run.run_id,
            "trace_id": span.trace_id,
            "span_id": span.span_id,
            "parent_span_id": None if parent is None else parent.span_id,
            "timestamp_ns": time_ns(),
            "duration_ns": perf_counter_ns() - started,
            "stage": stage,
            "outcome": outcome,
        }
        if error is not None:
            record["error.type"] = error
        run.submit(record)

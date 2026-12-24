"""Task-local tracing for live operations.

Only code-defined stages and outcomes enter a record. IDs are generated here,
and exceptions are classified without reading their message or traceback.
The completion timestamp uses the Unix clock and the duration is monotonic.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
from functools import wraps
from hashlib import blake2b
from secrets import token_hex
from time import perf_counter_ns, time_ns
from typing import Any, Literal, NotRequired, ParamSpec, TypedDict, TypeVar


class TraceStage(StrEnum):
    LIVE_RUN = "live.run"
    HTTP_REQUEST = "http.server.request"
    API_SNAPSHOT = "api.snapshot"
    API_PERFORMANCE = "api.performance"
    API_VENUE_READ = "api.venue_read"
    API_TRADE_READ = "api.trade_read"
    API_CHART_READ = "api.chart_read"
    API_COMMAND = "api.command"
    EXCHANGE_OPERATION = "exchange.operation"
    EXCHANGE_REQUEST = "exchange.request"
    EXCHANGE_WIRE = "exchange.wire"
    EXCHANGE_WAIT = "exchange.wait"
    EXCHANGE_RETRY = "exchange.retry"
    SCHEDULED_WORK = "live.scheduled_work"
    STRATEGY_DECISION = "strategy.decision"
    STRATEGY_SIGNAL = "strategy.signal"
    ORDER_PLANNED = "order.planned"
    ORDER_ADMISSION = "order.admission"
    ORDER_CONNECTOR = "order.connector"
    ORDER_ACKNOWLEDGEMENT = "order.acknowledgement"
    ORDER_EVENT = "order.event"
    ORDER_RECOVERY = "order.recovery"
    POSITION_FILL = "position.fill_projected"
    POSITION_PROTECTION = "position.protection"
    POSITION_AUDIT = "position.audit"
    POSITION_RECONCILIATION = "position.reconciliation"


_Outcome = Literal["ok", "error", "cancelled"]
TraceAttributes = dict[str, str | int | list[str]]
_P = ParamSpec("_P")
_T = TypeVar("_T")


TraceRecord = TypedDict(
    "TraceRecord",
    {
        "run_id": str,
        "trace_id": str,
        "span_id": str,
        "parent_span_id": str | None,
        "timestamp_ns": int,
        "duration_ns": int,
        "started_at_ns": NotRequired[int],
        "attributes": NotRequired[TraceAttributes],
        "stage": TraceStage,
        "outcome": _Outcome,
        "error.type": NotRequired[str],
    },
)


@dataclass(frozen=True, slots=True)
class _Run:
    run_id: str
    submit: Callable[[TraceRecord], None]
    roll_up: Callable[[TraceRecord], bool]


@dataclass(slots=True)
class _Span:
    trace_id: str
    span_id: str
    stage: TraceStage
    attributes: TraceAttributes
    parent: _Span | None
    has_children: bool = False
    folded: bool = False
    rolled_up: TraceRecord | None = None

    def adopt_child(self, submit: Callable[[TraceRecord], None]) -> None:
        self.has_children = True
        if self.rolled_up is not None:
            record, self.rolled_up = self.rolled_up, None
            record["attributes"] = {**record.get("attributes", {}), ROLLED_UP: 1}
            submit(record)


ROLLED_UP = "ohlryn.trace.rolled_up"


def _keep_every_record(record: TraceRecord) -> bool:
    return False


_run: ContextVar[_Run | None] = ContextVar("trace_run", default=None)
_span: ContextVar[_Span | None] = ContextVar("trace_span", default=None)


def _id(size: int) -> str:
    value = token_hex(size)
    while not value.strip("0"):
        value = token_hex(size)
    return value


@contextmanager
def trace_run(
    submit: Callable[[TraceRecord], None],
    *,
    roll_up: Callable[[TraceRecord], bool] = _keep_every_record,
) -> Iterator[None]:
    """Bind a new run to this task and tasks it starts."""
    run_token = _run.set(_Run(_id(16), submit, roll_up))
    span_token = _span.set(None)
    try:
        yield
    finally:
        _span.reset(span_token)
        _run.reset(run_token)


@contextmanager
def trace_span(stage: TraceStage, *, root: bool = False) -> Iterator[TraceAttributes]:
    """Record the completed span. Use root for independent work in the run."""
    run = _run.get()
    if run is None or type(stage) is not TraceStage:
        yield {}
        return

    parent = None if root else _span.get()
    attributes: TraceAttributes = {}
    if parent is not None:
        parent.adopt_child(run.submit)
    span = _Span(_id(16) if parent is None else parent.trace_id, _id(8), stage, attributes, parent)
    span_token = _span.set(span)
    started = perf_counter_ns()
    started_at = time_ns()
    outcome: _Outcome = "ok"
    error: str | None = None
    try:
        yield attributes
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    except BaseException as exc:
        outcome = "error"
        error = "timeout" if isinstance(exc, TimeoutError) else "exception"
        raise
    finally:
        _span.reset(span_token)
        classified = attributes.pop("error.type", None)
        if isinstance(classified, str):
            error = classified
            if outcome == "ok":
                outcome = "error"
        record: TraceRecord = {
            "run_id": run.run_id,
            "trace_id": span.trace_id,
            "span_id": span.span_id,
            "parent_span_id": None if parent is None else parent.span_id,
            "timestamp_ns": time_ns(),
            "started_at_ns": started_at,
            "duration_ns": perf_counter_ns() - started,
            "stage": stage,
            "outcome": outcome,
        }
        if error is not None:
            record["error.type"] = error
        if attributes:
            record["attributes"] = attributes.copy()
        if span.has_children:
            run.submit(record)
        elif not span.folded:
            if run.roll_up(record):
                span.rolled_up = record
            else:
                run.submit(record)


def trace_current(stage: TraceStage, *, include_ancestors: bool = False) -> TraceAttributes | None:
    """Access the active span, optionally searching its nearest enclosing spans."""
    span = _span.get()
    while span is not None and span.stage is not stage:
        span = span.parent if include_ancestors else None
    return span.attributes if span is not None else None


def trace_fold_into_parent(counter: str, *, parent: TraceStage, where: tuple[str, str]) -> bool:
    span = _span.get()
    if span is None or span.has_children or span.folded:
        return False
    enclosing = span.parent
    attribute, expected = where
    if (
        enclosing is None
        or enclosing.stage is not parent
        or enclosing.attributes.get(attribute) != expected
    ):
        return False
    counted = enclosing.attributes.get(counter, 0)
    enclosing.attributes[counter] = (counted if isinstance(counted, int) else 0) + 1
    span.folded = True
    return True


def trace_key(kind: Literal["order", "event", "position", "instrument"], identity: str) -> str:
    """Correlate local facts across runs without writing the original identity."""
    return blake2b(
        identity.encode("utf-8", "surrogatepass"), person=kind.encode(), digest_size=16
    ).hexdigest()


def trace_active() -> bool:
    return _run.get() is not None


def traced(
    stage: TraceStage,
) -> Callable[[Callable[_P, Awaitable[_T]]], Callable[_P, Coroutine[Any, Any, _T]]]:
    def decorate(function: Callable[_P, Awaitable[_T]]) -> Callable[_P, Coroutine[Any, Any, _T]]:
        @wraps(function)
        async def call(*args: _P.args, **kwargs: _P.kwargs) -> _T:
            with trace_span(stage):
                return await function(*args, **kwargs)

        return call

    return decorate

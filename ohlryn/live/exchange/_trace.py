"""Trace transport facts without retaining requests, responses or credentials."""

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from typing import Literal, Protocol

from ohlryn.live.trace import TraceStage, trace_span


class _Response(Protocol):
    status: int

    async def read(self) -> bytes: ...


@asynccontextmanager
async def exchange_response[ResponseT: _Response](
    request: AbstractAsyncContextManager[ResponseT],
    *,
    venue: Literal["binance", "bybit", "kis"],
    attempt: int | None = None,
) -> AsyncIterator[tuple[ResponseT, bytes]]:
    """Time dispatch through body read, leaving response cleanup to the caller's scope."""
    async with AsyncExitStack() as stack:
        with trace_span(TraceStage.EXCHANGE_WIRE) as span:
            span["ohlryn.exchange.venue"] = venue
            if attempt is not None:
                span["http.request.resend_count"] = attempt
            response = await stack.enter_async_context(request)
            span["http.response.status_code"] = response.status
            if response.status >= 400:
                span["error.type"] = str(response.status)
            content = await response.read()
        yield response, content


def exchange_retry(
    attempt: int,
    reason: Literal["rate_limit", "transport", "clock_sync", "token_refresh", "refused"],
) -> None:
    with trace_span(TraceStage.EXCHANGE_RETRY) as span:
        span["http.request.resend_count"] = attempt
        span["ohlryn.exchange.retry_reason"] = reason

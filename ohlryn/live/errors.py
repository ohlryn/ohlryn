"""Failures reaching a live exchange, named so a caller can tell them apart.

An exchange refusal and a transport failure need different reactions — one is
an answer, the other is the absence of one — so they are different types here
rather than one exception carrying a status code a caller has to interpret.

Venue error *codes* stay venue-specific on purpose. Binance answers ``-2013``
for an unknown order and Bybit answers ``110001``; mapping both onto one
invented enum would either lose the code an operator needs to look up or
require this package to keep a translation table current with two changelogs.
So the taxonomy is shared and the codes are not: callers that handle a specific
refusal match on the venue subclass and its ``code``.

The exception is :class:`ExchangeRateLimited`, and it is an exception because
the caller that needs it is the one furthest from the codes. A trading loop has
to tell "the venue is busy" from "this run cannot see its account" on every
venue it runs against, and it would learn nothing useful from being handed two
numbers to compare against.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal


class LiveError(Exception):
    """Base for every failure raised by ``ohlryn.live``."""


class HistoryReadDeferred(LiveError):
    """Background history yielded with its durable progress still incomplete."""

    def __init__(self, reason: str, *, pages_saved: int = 0) -> None:
        super().__init__(reason)
        self.pages_saved = pages_saved


class HistoryBudgetDeferred(HistoryReadDeferred):
    def __init__(self, reason: Literal["batch_budget", "minute_budget", "ip_weight"]) -> None:
        super().__init__(reason)
        self.reason = reason


class LiveDependencyError(LiveError):
    """Raised when the optional live transport dependency is not installed.

    Live connectors are the only part of this package that open a socket, so
    what they need is an optional extra and this is the sentence a caller sees
    instead of an ``ImportError`` from somewhere inside a transport layer.
    """


class CredentialsNotGiven(LiveError):
    """A connector built without credentials was asked to sign a request.

    Raised before anything is sent. A connector built this way reads the
    venue's public market -- candles, prices, instrument rules -- and nothing
    else, which is what a paper run is: it decides on the real market and
    keeps its account in its own book, so there is no account to sign for.
    """


class InvalidClientOrderIdentity(ValueError, LiveError):
    """A local or restored client order id cannot cross a venue boundary."""


class ExchangeAPIError(LiveError):
    """An exchange answered, and the answer was a refusal.

    ``code`` is the venue's own error code, kept as the venue spells it. Its
    type differs between venues (Binance signs its codes, Bybit does not), so
    it is stored rather than normalized.

    ``status`` is the HTTP status the refusal arrived with, and it is not a
    severity. Some venues answer ``200`` and put the refusal in the body — a
    server error included — so ``status >= 500`` is not a test for "retry
    this". Match on ``code`` and the venue subclass instead.
    """

    venue = "exchange"

    def __init__(
        self,
        code: Any,
        message: str,
        *,
        status: int | None = None,
        endpoint: str | None = None,
    ) -> None:
        super().__init__(f"{self.venue} API error {code}: {message}")
        self.code = code
        self.message = message
        self.status = status
        self.endpoint = endpoint


class ExchangeRateLimited(ExchangeAPIError):
    """A refusal about how often the caller asked, not about the account.

    This is the one refusal whose subject is the caller's cadence rather than
    the venue's answer, and the two need opposite reactions. A read that failed
    means the run cannot see the account and has to say so. A read the venue
    throttled means the run asked during a busy minute; the account is fine,
    and what it should do is ask again later.

    So this one refusal is in the shared taxonomy while the codes stay venue
    specific, for the reason stated above: no caller above a connector should
    have to carry a table of which number each venue spells "too often" with,
    and a caller that guessed wrong would count venue congestion as a run that
    had gone blind.
    """


class BinanceAPIError(ExchangeAPIError):
    """A refusal from Binance USDⓈ-M futures."""

    venue = "binance"


class BinanceRateLimited(BinanceAPIError, ExchangeRateLimited):
    """Binance refused for request weight or for an IP ban that follows one."""


class BybitAPIError(ExchangeAPIError):
    """A refusal from Bybit V5."""

    venue = "bybit"


class BybitRateLimited(BybitAPIError, ExchangeRateLimited):
    """Bybit refused for request rate."""


class KisAPIError(ExchangeAPIError):
    """A refusal from Korea Investment & Securities.

    KIS answers ``200`` with ``rt_cd`` set to something other than ``"0"``, so
    ``code`` here is the venue's ``msg_cd`` string rather than the HTTP status.
    """

    venue = "kis"


class KisAuthError(LiveError):
    """The token endpoint did not issue what was asked for.

    Defined here rather than beside the code that raises it. It was a
    startup-only failure while the connector only minted a token in
    `initialize`; now every read and every write can mint one on demand, so it
    is part of the vocabulary a caller has to be able to name -- and a caller
    reaching into `ohlryn.live.exchange.kis._auth` for the name would be
    importing a private module to write an `except`.
    """


class KisRateLimited(KisAPIError, ExchangeRateLimited):
    """KIS refused for calls-per-second, its own ``EGW00201``."""


class KisUnanswered(LiveError):
    """A KIS request came back as something other than a KIS answer.

    Not a `KisAPIError`, and that distinction is the whole point of the class.
    KIS spells a refusal in the body of an HTTP 200 with ``rt_cd`` set, so a
    well-formed envelope means the venue read the request and declined it --
    nothing was done. A gateway's HTML 502, a truncated body, or a JSON object
    with no ``rt_cd`` means the opposite: the request may have reached the
    matching engine and the answer was lost on the way back.

    On a read the two are interchangeable; on a write they are not. Reporting
    the second as a refusal records an order as never placed while it rests on
    a funded account.
    """


class KisUnreachable(LiveError, OSError):
    """A KIS read failed in transport, told without the request that failed.

    The HTTP library's own exception is not raised in its place, because it
    carries the request: the URL with its query string -- every account read
    names the account number there -- and, on a response error, the request
    headers holding the app secret and the bearer token. Anything that logs or
    forwards that exception writes all of it. This one carries the method, the
    path and what went wrong, and nothing chained beneath it.

    An ``OSError`` because that is what callers already treat a network failure
    as: a step that could not see the venue stops short instead of failing the
    run, and that has to stay true for a read that timed out.
    """


class KisHistoryUnavailable(LiveError):
    """A candle window reaches further back than KIS will answer for.

    KIS serves overseas minute candles from a rolling window — measured at
    about five weeks on 2026-03-06 — and answers a cursor older than that by
    stopping rather than by refusing. Returning the bars it did give would
    report a shorter window as the requested one, and an indicator warmed on a
    window it did not ask for is wrong without ever raising, so the shortfall
    is this exception instead.
    """

    def __init__(
        self,
        symbol: str,
        timeframe: str,
        since: datetime,
        earliest: datetime | None = None,
    ) -> None:
        reach = (
            f"the earliest candle it would serve is {earliest.isoformat()}"
            if earliest is not None
            else "it served no candles at all"
        )
        super().__init__(
            f"kis has no {timeframe} history for {symbol} at {since.isoformat()}; {reach}"
        )
        self.symbol = symbol
        self.timeframe = timeframe
        self.since = since
        self.earliest = earliest


class OrderSubmissionError(LiveError):
    """A create-order attempt whose outcome is safe to act on explicitly."""

    def __init__(self, venue: str, code: Any, message: str) -> None:
        super().__init__(f"{venue} order submission {code}: {message}")
        self.venue = venue
        self.code = code
        self.message = message


class DefinitiveOrderRejection(OrderSubmissionError):
    """The venue definitively refused the order before accepting it."""


class AmbiguousOrderSubmission(OrderSubmissionError):
    """The request left the process without a trustworthy acceptance outcome."""


class OrderNotSent(OrderSubmissionError, ValueError):
    """The connector refused the order before any request left the process.

    As final as `DefinitiveOrderRejection` -- nothing exists at the venue, so
    a caller may close the attempt and try again -- but not one of them,
    because the venue never saw it. An operator told "the venue refused" goes
    looking for a venue error code that does not exist; the cause is a
    quantity that rounds to nothing, a missing price, an instrument with no
    step, all of it local.

    A `ValueError` as well, because that is what these refusals were before
    they had a name, and a caller written against that keeps working.
    """


__all__ = [
    "AmbiguousOrderSubmission",
    "BinanceAPIError",
    "BinanceRateLimited",
    "BybitAPIError",
    "BybitRateLimited",
    "CredentialsNotGiven",
    "DefinitiveOrderRejection",
    "ExchangeAPIError",
    "ExchangeRateLimited",
    "InvalidClientOrderIdentity",
    "KisAPIError",
    "KisAuthError",
    "KisHistoryUnavailable",
    "KisRateLimited",
    "KisUnanswered",
    "KisUnreachable",
    "LiveDependencyError",
    "LiveError",
    "OrderNotSent",
    "OrderSubmissionError",
]

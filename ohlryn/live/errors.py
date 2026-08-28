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
"""

from __future__ import annotations

from typing import Any


class LiveError(Exception):
    """Base for every failure raised by ``ohlryn.live``."""


class LiveDependencyError(LiveError):
    """Raised when the optional live transport dependency is not installed.

    Live connectors are the only part of this package that open a socket, so
    what they need is an optional extra and this is the sentence a caller sees
    instead of an ``ImportError`` from somewhere inside a transport layer.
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


class BinanceAPIError(ExchangeAPIError):
    """A refusal from Binance USDⓈ-M futures."""

    venue = "binance"


class BybitAPIError(ExchangeAPIError):
    """A refusal from Bybit V5."""

    venue = "bybit"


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


__all__ = [
    "AmbiguousOrderSubmission",
    "BinanceAPIError",
    "BybitAPIError",
    "DefinitiveOrderRejection",
    "ExchangeAPIError",
    "InvalidClientOrderIdentity",
    "LiveDependencyError",
    "LiveError",
    "OrderSubmissionError",
]

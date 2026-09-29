"""Failures acquiring market data from a public exchange source."""

from __future__ import annotations


class AcquisitionError(Exception):
    """Raised when a source cannot be read into the canonical candle contract."""


class AcquisitionDependencyError(AcquisitionError):
    """Raised when the optional download dependency is not installed.

    Acquisition is the only part of this package that opens a socket, so the
    dependency it needs is optional and this is the sentence a caller sees
    instead of an ``ImportError`` from somewhere inside the transfer layer.
    """


class HttpRefusal(AcquisitionError):
    """The source answered with a status that asking again will not change.

    Carries the status so a caller reading many things from one source can tell
    a refusal of *this* request from a refusal of *this caller* -- a 403 from a
    venue's rate limiter says stop asking anything, not skip this one.
    """

    def __init__(self, status: int, url: str) -> None:
        super().__init__(f"HTTP {status} for {url}")
        self.status = status


__all__ = ["AcquisitionDependencyError", "AcquisitionError", "HttpRefusal"]

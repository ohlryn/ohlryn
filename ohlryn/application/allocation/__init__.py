"""Wiring between a KIS account and the read-only allocation kernel.

`ohlryn.allocation` plans; this composes. Everything the kernel declared
outside itself — transport, credentials, account reads, the process lock a
deployment needs — lives here.
"""

from __future__ import annotations

from ohlryn.application.allocation.kis import KisAccountReadClient, KisAllocationReader
from ohlryn.application.allocation.runtime import (
    AllocationAccountLock,
    AllocationRunInProgress,
)

__all__ = [
    "AllocationAccountLock",
    "AllocationRunInProgress",
    "KisAccountReadClient",
    "KisAllocationReader",
]

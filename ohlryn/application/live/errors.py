"""Refusals the live application answers with instead of a traceback.

One base type, because a caller who mis-stated a live run has the same thing to
fix whichever layer caught it: the config parser, the plugin import, the
credential resolver, the release lock reader or the runtime lock. Anything
outside this hierarchy is a defect in Ohlryn, and a traceback is the honest
report for that.
"""

from __future__ import annotations


class LiveApplicationError(Exception):
    """Base for every refusal the live application answers a caller with."""


class LiveConfigError(LiveApplicationError):
    """The live run config does not state a run this package can assemble."""


class LivePluginError(LiveApplicationError):
    """A plugin reference could not be imported, or is not what it must be."""


class LiveCredentialError(LiveApplicationError):
    """An account profile names an environment variable the process does not have.

    The message names the *variable*, never its value: a resolver that echoed
    what it found would put a live credential in a log the moment it was
    slightly wrong.
    """


class LiveReleaseLockError(LiveApplicationError):
    """The release lock a run wants to enable orders against is not usable."""


class OrdersNotEnabledError(LiveApplicationError):
    """An order write was attempted on a venue capability that has none.

    Reaching this is not a caller mistake to be handled: it means something
    asked a read-only venue to write, which the default run must make
    impossible rather than merely refuse.
    """


class LiveRuntimeLockError(LiveApplicationError):
    """Another process already owns this runtime directory."""


__all__ = [
    "LiveApplicationError",
    "LiveConfigError",
    "LiveCredentialError",
    "LivePluginError",
    "LiveReleaseLockError",
    "LiveRuntimeLockError",
    "OrdersNotEnabledError",
]

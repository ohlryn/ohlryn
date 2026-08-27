"""Refusals the live application answers with instead of a traceback.

One base type, because a caller who mis-stated a live run has the same thing to
fix whichever layer caught it: the config parser, the plugin import, the
credential resolver, the verified-run reader or the runtime lock.

The venue is here too, and it is not a caller mistake: an exchange that
rejects a drifted clock, an endpoint that is down, a key that was revoked are
the outside world failing, and the operator still has something to fix. What
they must not get is a traceback, which reads as a bug in this package.

Anything outside this hierarchy is a defect in Ohlryn, and a traceback is the
honest report for that.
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


class LiveVerificationError(LiveApplicationError):
    """What is about to trade is not what the named backtest run verified.

    Its own type because the operator's move is specific: nothing here is
    misconfigured, and nothing failed. A strategy moved since it was verified,
    and the answer is to back-test what is about to trade rather than to edit a
    setting.
    """


class OrdersNotEnabledError(LiveApplicationError):
    """An order write was attempted on a venue capability that has none.

    Reaching this is not a caller mistake to be handled: it means something
    asked a read-only venue to write, which the default run must make
    impossible rather than merely refuse.
    """


class LiveRuntimeLockError(LiveApplicationError):
    """Another process already owns this runtime directory."""


class SafetyControlError(LiveApplicationError):
    """The durable runtime safety-control could not be read or changed safely."""


class SafetyTransitionError(SafetyControlError):
    """An operator requested a state transition that is no longer current."""


class LiveVenueError(LiveApplicationError):
    """The venue would not open, or would not answer while the run was opening.

    A connector raising is not a defect in Ohlryn -- an exchange rejecting a
    clock that drifted, an endpoint that is down, a key that was revoked are
    all the outside world, and the operator has something to fix. Left
    unwrapped they leave the boundary as a traceback, which reads as a bug in
    this package and buries the one line that says what to do.

    Named after the phase rather than after the exchange's own code, because
    every venue spells its refusals differently and the phase is what tells an
    operator whether to look at the clock, the key or the network.
    """


__all__ = [
    "LiveApplicationError",
    "LiveConfigError",
    "LiveCredentialError",
    "LivePluginError",
    "LiveVerificationError",
    "LiveRuntimeLockError",
    "SafetyControlError",
    "SafetyTransitionError",
    "LiveVenueError",
    "OrdersNotEnabledError",
]

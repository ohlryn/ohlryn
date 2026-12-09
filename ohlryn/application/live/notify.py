"""Getting a live process's bad news to a person, and the order that decides it.

The lifecycle contract is transport-neutral. A run can select the built-in
Telegram provider or supply a custom notifier plugin.
The order is the whole lesson. A notifier opened after the things that can fail
cannot report them failing -- the messages go somewhere nothing is draining, and
an outage is silent for as long as it takes somebody to notice by other means.
So this is started before the venue, before recovery, before any strategy, and
a startup failure is sent and *flushed* before the stack unwinds. Flushed rather
than closed: closing here would leave the errors raised by the teardown that
follows with no consumer, which is the same failure one layer down.

A run that names no notifier gets one that does nothing, so every caller can
say what happened without asking whether anyone is listening.
"""

from __future__ import annotations

import logging
from typing import Any, Protocol, runtime_checkable

from ohlryn.live import EventSink, ExecutionRepository

logger = logging.getLogger("ohlryn.live")

#: How long a dying process waits for its last message to leave. Long enough for
#: a network round trip, short enough that a hung transport does not hold a
#: process that is already going down.
STARTUP_DRAIN_TIMEOUT = 10.0

#: The log-record attribute that says "this line is that one again". A record
#: carrying it is a repeat of every earlier record with an equal value -- the
#: same refusal of the same order for the same reason -- and a handler that
#: forwards errors to a person may send the first and a periodic count instead
#: of each one. The log keeps every line; only the forwarding is coalesced.
REPEAT_KEY = "notify_repeat_key"

#: The log-record attribute that says "a person hears about this another way".
#: The code that logged it already sent, or will send, the alert in its own
#: words -- a durable projection with its own recovery, or the first of a run of
#: failures whose end is announced with their count. A handler that forwards
#: errors to a person skips a record carrying it; the log keeps the line.
ALERT_OWNED = "notify_alert_owned"


@runtime_checkable
class Notifier(Protocol):
    """Somewhere a live process's news reaches a person.

    Three calls, because a transport that has to be started and stopped is the
    ordinary case and one that does not can ignore both.
    """

    async def start(self) -> None: ...

    async def notify(self, level: str, message: str) -> None: ...

    async def drain(self, timeout: float) -> None: ...


@runtime_checkable
class EventNotifier(Notifier, Protocol):
    """Optional provider that also consumes events and owns transport resources."""

    def connect_events(self, repository: ExecutionRepository, events: EventSink) -> EventSink: ...

    async def close(self) -> None: ...


class SilentNotifier:
    """The notifier a run gets when it names none.

    Not a no-op: it logs. A run with nowhere to send news still has news, and
    the log is where it goes when nobody has said where else.

    Not for `runtime.plugins.notifier`. That field is for an implementation
    this package does not have, and the factory it names is called with
    `runtime_directory` -- which this one does not take, because a run that
    reaches it has already decided the log is where news goes. Naming it there
    is the same request as leaving the field out, and only one of the two
    starts: leave it out. The portable repository and event sink are the same
    shape, bound to their paths by the run rather than by a reference.
    """

    async def start(self) -> None:
        return None

    async def notify(self, level: str, message: str) -> None:
        logger.log(
            logging.ERROR if level == "error" else logging.INFO,
            "%s",
            message,
        )

    async def drain(self, timeout: float) -> None:
        return None


async def announce(notifier: Notifier, level: str, message: str) -> None:
    """Send one message without letting the transport take the run with it.

    A notifier is somebody else's code talking to somebody else's server. The
    thing it is being told about is already the thing that matters, and losing
    it because the telling failed would be the worst of both.
    """

    try:
        await notifier.notify(level, message)
    except Exception:
        logger.exception("could not send a notification: %s", message)


async def drain(notifier: Notifier, timeout: float = STARTUP_DRAIN_TIMEOUT) -> None:
    """Wait for what has been sent to actually leave, and give up on time."""

    try:
        await notifier.drain(timeout)
    except Exception:
        logger.exception("could not flush the notifier before shutting down")


def as_notifier(adapter: Any) -> Notifier:
    """Read a plugin as a notifier, filling in the calls it does not need."""

    for name in ("start", "drain"):
        if not callable(getattr(adapter, name, None)):
            setattr(adapter, name, _ignored(name))
    return adapter


def _ignored(name: str):
    async def _call(*arguments: Any, **keywords: Any) -> None:
        return None

    _call.__name__ = name
    return _call


__all__ = [
    "ALERT_OWNED",
    "REPEAT_KEY",
    "STARTUP_DRAIN_TIMEOUT",
    "Notifier",
    "SilentNotifier",
    "announce",
    "as_notifier",
    "drain",
]

"""One live run's own log: where it goes, and what never reaches it.

A deployed bot needs a log of its own — the operator's `/logs` screen reads it,
and it is what survives the restart that made someone want to read it. The
engine writes it rather than leaving it to a host, because the two things the
log needs are facts only the engine holds: which directory outlives releases,
and which values are this run's credentials.

**Credentials are removed at format time, not in a handler.** The same line goes
to a file and to the journal, and both must be clean. A traceback's text only
exists once it is formatted, so cleaning there is also what stops an exception
from carrying a key out.

**Narration goes to stderr, not stdout.** This is Ohlryn's own split — stdout
carries what a caller reads, so a run that also narrated there could not be
piped. It is the one place this differs from the launcher it replaces, which
wrote narration to stdout because nothing else was using that stream.
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import sys
import time
from collections.abc import Iterator, Sequence

from ohlryn.application.live.config import LiveRunConfig
from ohlryn.application.live.operator_observation import (
    MIN_REDACTABLE_LENGTH,
    redact,
    unredactable,
)

#: Where a bot's own log lives, inside the runtime directory. Not beside the
#: code: a process runs from a directory that changes every release, so a log
#: written there would start empty on each deploy and lose the one that recorded
#: whatever made the deploy necessary. The runtime directory outlives releases,
#: which is why the trade store is there too.
#:
#: Named here because this module writes the file and the console's `/logs`
#: route reads it. One owner, imported by the reader.
RUNTIME_LOG_NAME = "bot.log"

#: How many days of rotated logs a run keeps.
LOG_BACKUP_DAYS = 30

#: Marks every handler this module installs, so a second call replaces its own
#: work and leaves a handler somebody else installed alone. The CLI's own
#: narration handler carries it too, so that installing a run's logging takes
#: that narration over rather than doubling it.
OWNED = "_ohlryn_runtime_logging"

_FILE_FORMAT = (
    "[%(asctime)s] [%(levelname)s] [%(process)d:%(threadName)s] "
    "[%(name)s:%(filename)s:%(funcName)s:%(lineno)d] %(message)s"
)
_STREAM_FORMAT = "[%(asctime)s] [%(levelname)s] %(message)s"


def configure_runtime_logging(config: LiveRunConfig, *, level: str = "INFO") -> None:
    """Give one live run a log of its own, beside the state it already keeps.

    Everything needed is already in ``config``: the directory the run acquired,
    the environment names its credentials are read from, and the notifier token
    if it has one. Nothing is passed in that the caller would have to look up,
    because a caller that had to assemble the secret list is a caller that can
    assemble it incompletely.
    """

    log_file = config.runtime.directory / RUNTIME_LOG_NAME
    log_file.parent.mkdir(parents=True, exist_ok=True)
    held = dict(_secrets(config))
    secrets = tuple(held.values())

    stream = logging.StreamHandler(stream=sys.stderr)
    stream.setFormatter(_RedactingFormatter(_STREAM_FORMAT, secrets=secrets))
    rotating = logging.handlers.TimedRotatingFileHandler(
        log_file, when="midnight", backupCount=LOG_BACKUP_DAYS, encoding="utf-8"
    )
    rotating.setFormatter(_RedactingFormatter(_FILE_FORMAT, secrets=secrets))

    root = logging.getLogger()
    _release_owned(root)
    # Taken over from the CLI, which narrates to stderr before a config has been
    # read. Left in place it would write every line a second time, and the copy
    # reads as the run having done the work twice.
    _release_owned(logging.getLogger("ohlryn"))
    # Reset so the level asked for here is the level that applies. A logger
    # holding its own level would keep answering at that level no matter what
    # the deployment stated, which is the same as the setting not working.
    logging.getLogger("ohlryn").setLevel(logging.NOTSET)
    root.setLevel(level)
    for handler in (stream, rotating):
        setattr(handler, OWNED, True)
        root.addHandler(handler)
    # Said out loud, once, on the handlers just installed. A value this short
    # cannot be removed by matching it -- the shape rules still cover an
    # `api_key=` field or an `Authorization` header, but a bare appearance goes
    # through. An operator who is told can lengthen it; one who is not believes
    # in a protection that is not there.
    short = unredactable(held)
    if short:
        logging.getLogger(__name__).warning(
            "credentials shorter than %d characters cannot be removed from logs "
            "by value, so only their labelled forms are: %s",
            MIN_REDACTABLE_LENGTH,
            ", ".join(short),
        )


def _release_owned(logger: logging.Logger) -> None:
    for existing in [handler for handler in logger.handlers if getattr(handler, OWNED, False)]:
        logger.removeHandler(existing)
        existing.close()


def _secrets(config: LiveRunConfig) -> Iterator[tuple[str, str]]:
    """Each credential this run was handed, as the name it came from and its value.

    The values are what a line is dangerous for; the names are what can be said
    out loud when a value cannot be removed by matching it. A name the
    environment does not hold is skipped rather than refused — whether a missing
    credential stops the run is the venue's decision, made later and with a
    better message than a logging helper could give.
    """

    names = list(config.venue.credential_envs.values())
    if config.runtime.telegram is not None:
        names.append(config.runtime.telegram.token_env)
    for name in names:
        value = os.environ.get(name)
        if value:
            yield name, value


class _RedactingFormatter(logging.Formatter):
    """A formatter that will not hand a credential to whatever writes the line."""

    #: UTC, so lines from bots on different hosts can be read in one order.
    #: Set on this class rather than on ``logging.Formatter`` -- a library that
    #: reassigned the stdlib converter would silently move every timestamp in
    #: whatever process imported it, including its host's own logs.
    converter = staticmethod(time.gmtime)

    def __init__(self, fmt: str, *, secrets: Sequence[str] = ()) -> None:
        super().__init__(fmt)
        self._secrets = tuple(secret for secret in secrets if secret)

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record), self._secrets)


__all__ = [
    "LOG_BACKUP_DAYS",
    "OWNED",
    "RUNTIME_LOG_NAME",
    "configure_runtime_logging",
]

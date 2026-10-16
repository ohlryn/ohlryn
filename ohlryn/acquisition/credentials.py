"""Where a keyed data source's API key is found, without ever showing it.

Each keyed source has one fixed variable name -- the same name a bot's
environment file uses on a server -- so a config never has to say what a
secret is called. The value is looked for in two places, in order:

1. the process environment;
2. the user's key file, ``$XDG_CONFIG_HOME/ohlryn/.env`` (by default
   ``~/.config/ohlryn/.env``), one ``KEY=VALUE`` per line.

The key file is refused when anyone but its owner can read it: a key that the
machine's other accounts can read has already leaked. What an error says is
the variable's name and the files that were looked in, never a value.
"""

from __future__ import annotations

import logging
import os
import stat
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Final

from ohlryn.acquisition.errors import AcquisitionError

#: The variable each keyed source reads its key from.
SOURCE_KEY_VARIABLES: Final[Mapping[str, str]] = MappingProxyType(
    {
        "eodhd": "EODHD_API_KEY",
        "massive": "MASSIVE_API_KEY",
        "fred": "FRED_API_KEY",
    }
)


class MissingCredentialError(AcquisitionError):
    """A keyed source's key was found nowhere it is looked for."""


@dataclass(frozen=True)
class SourceKey:
    """A found key and where it came from. ``repr`` never shows the value."""

    variable: str
    origin: str
    value: str

    def __repr__(self) -> str:
        return f"SourceKey(variable={self.variable!r}, origin={self.origin!r})"

    def redact(self, text: str) -> str:
        """``text`` with every occurrence of the key replaced."""

        return text.replace(self.value, "***") if self.value else text

    def guard_logs(self) -> None:
        """Keep the key out of the HTTP client's own request log.

        The client logs each request's full URL, query included, at INFO; a
        process that raises the root logger to INFO would print the key.
        """

        for name in ("httpx", "httpcore"):
            logger = logging.getLogger(name)
            if not any(isinstance(f, _Redacting) and f.value == self.value for f in logger.filters):
                logger.addFilter(_Redacting(self.value))


class _Redacting(logging.Filter):
    """Rewrite a log record so it no longer contains one secret value."""

    def __init__(self, value: str) -> None:
        super().__init__()
        self.value = value

    def filter(self, record: logging.LogRecord) -> bool:
        if self.value:
            message = record.getMessage()
            if self.value in message:
                record.msg = message.replace(self.value, "***")
                record.args = None
        return True


def declared_sources(data: object, strategies: Iterable[object]) -> set[str]:
    """Every source a document names: ``data.sources`` (by default and per symbol), macro
    and each strategy's signal inputs.

    Read from the authored shapes without validating them, so a check that only
    asks which keys a document needs can run before the document is loaded.
    """

    named: set[str] = set()
    sources = data.get("sources") if isinstance(data, Mapping) else None
    if isinstance(sources, Mapping):
        for kind, value in sources.items():
            if kind == "symbols" and isinstance(value, Mapping):
                for kinds in value.values():
                    for source in kinds.values() if isinstance(kinds, Mapping) else ():
                        if isinstance(source, Mapping):  # bars by timeframe
                            named.update(str(name) for name in source.values())
                        else:
                            named.add(str(source))
            elif isinstance(value, str):
                named.add(value)
            elif isinstance(value, Mapping):  # bars by timeframe
                named.update(str(source) for source in value.values())
    for strategy in strategies:
        if not isinstance(strategy, Mapping):
            continue
        for series in strategy.get("macro") or ():
            if isinstance(series, str) and ":" in series:
                named.add(series.split(":", 1)[0].casefold())
        signal_inputs = strategy.get("signal_inputs")
        # A list as authored, a tuple once a spec has loaded it.
        for declared in signal_inputs if isinstance(signal_inputs, (list, tuple)) else ():
            if isinstance(declared, Mapping) and isinstance(declared.get("source"), str):
                named.add(declared["source"])
    return named


def source_key_lines(declared: Iterable[str]) -> list[str]:
    """Where each declared keyed source's key would be read from, never the key itself."""

    lines = []
    for source in sorted(set(declared) & set(SOURCE_KEY_VARIABLES)):
        try:
            found = resolve_source_key(source)
        except MissingCredentialError:
            lines.append(f"{source}: {SOURCE_KEY_VARIABLES[source]} not found (downloads need it)")
        except AcquisitionError as exc:
            lines.append(f"{source}: {exc}")
        else:
            lines.append(f"{source}: {found.variable} from {found.origin}")
    return lines


def user_key_file(environ: Mapping[str, str] | None = None) -> Path:
    """The user's key file: ``$XDG_CONFIG_HOME/ohlryn/.env``, by default under ``~/.config``."""

    environ = os.environ if environ is None else environ
    base = environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "ohlryn" / ".env"


def _read_key_file(path: Path) -> dict[str, str]:
    try:
        return _parse_key_file(path)
    except (OSError, UnicodeDecodeError) as exc:
        raise AcquisitionError(f"cannot read {path}: {type(exc).__name__}") from None


def _parse_key_file(path: Path) -> dict[str, str]:
    mode = path.stat().st_mode
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise AcquisitionError(
            f"{path} can be read by other users; restrict it with: chmod 600 {path}"
        )
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip().removeprefix("export ").strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = (part.strip() for part in line.split("=", 1))
        values[name] = value.strip("'\"")
    return values


def resolve_source_key(
    source: str,
    *,
    environ: Mapping[str, str] | None = None,
    key_file: Path | None = None,
) -> SourceKey:
    """The API key of ``source``: the environment first, then the user's key file."""

    variable = SOURCE_KEY_VARIABLES.get(source)
    if variable is None:
        raise AcquisitionError(f"source {source!r} takes no API key")
    environ = os.environ if environ is None else environ
    value = environ.get(variable, "").strip()
    if value:
        return SourceKey(variable, "environment", value)
    path = user_key_file(environ) if key_file is None else key_file
    if path.is_file():
        value = _read_key_file(path).get(variable, "").strip()
        if value:
            return SourceKey(variable, str(path), value)
    raise MissingCredentialError(
        f"{source} needs {variable}; set it in the environment or add {variable}=... to "
        f"{path} (mode 600)"
    )


__all__ = [
    "SOURCE_KEY_VARIABLES",
    "MissingCredentialError",
    "SourceKey",
    "declared_sources",
    "resolve_source_key",
    "source_key_lines",
    "user_key_file",
]

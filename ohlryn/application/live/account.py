"""Binding one account profile's environment-variable names to secret values.

This is the one place in Ohlryn that reads the environment, and it is outside
``ohlryn.live`` on purpose: a connector that resolved its own credentials would
keep working on the machine that happens to export the right names and bind the
package to one deployment. ``LiveAccountProfile`` names the variables; this
module reads them and hands the results on as ``Secret`` values.

A resolved value never travels further than the connector constructor. It is
not stored on the profile, not put in a refusal message, and not printable:
``Secret`` has no string form that discloses its contents.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from ohlryn.application.live.documents import require_exact_schema_version
from ohlryn.application.live.errors import LiveConfigError, LiveCredentialError
from ohlryn.config import parse_jsonc
from ohlryn.live import Secret

SCHEMA_VERSION = 1

_MARKETS = ("spot", "margin", "futures")
_POSITION_MODES = ("one-way", "hedge")
_ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_TOP_LEVEL_FIELDS = frozenset(
    {"schema_version", "account_id", "exchange", "market", "position_mode", "credentials"}
)
# The keyword each credential reference becomes when the connector is built.
# ``LiveAccountProfile`` closes its credential object, so this mapping is the
# whole vocabulary rather than a prefix convention a profile could extend.
_CREDENTIAL_KEYWORDS = {
    "api_key_env": "api_key",
    "secret_key_env": "secret_key",
    "passphrase_env": "passphrase",
}
_REQUIRED_CREDENTIAL_FIELDS = ("api_key_env", "secret_key_env")


@dataclass(frozen=True, slots=True)
class LiveAccountProfile:
    """One resolved ``LiveAccountProfile`` document: identity and env references.

    ``credentials`` holds environment-variable *names*. No API key, secret,
    passphrase or ``.env`` content is a field of this type.
    """

    schema_version: int
    account_id: str
    exchange: str
    market: str
    position_mode: str
    credentials: Mapping[str, str]

    @property
    def credential_variables(self) -> tuple[str, ...]:
        """Every environment variable a run of this account has to be given."""

        return tuple(self.credentials[name] for name in sorted(self.credentials))


def load_live_account_profile(path: Path) -> LiveAccountProfile:
    """Read one ``LiveAccountProfile`` document."""

    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise LiveConfigError(f"cannot read account profile {path}: {exc}") from exc

    document = parse_jsonc(text)
    if not isinstance(document, dict):
        raise LiveConfigError("account profile must be an object")
    unknown = sorted(set(document) - _TOP_LEVEL_FIELDS)
    if unknown:
        raise LiveConfigError(f"unknown account profile field: {unknown[0]}")
    require_exact_schema_version(
        document.get("schema_version"),
        expected=SCHEMA_VERSION,
        label="account profile",
        error=LiveConfigError,
    )

    market = document.get("market")
    if market not in _MARKETS:
        raise LiveConfigError(f"account profile market must be one of {list(_MARKETS)}")
    position_mode = document.get("position_mode")
    if position_mode not in _POSITION_MODES:
        raise LiveConfigError(
            f"account profile position_mode must be one of {list(_POSITION_MODES)}"
        )

    return LiveAccountProfile(
        schema_version=SCHEMA_VERSION,
        account_id=_text(document.get("account_id"), "account profile account_id"),
        exchange=_text(document.get("exchange"), "account profile exchange"),
        market=market,
        position_mode=position_mode,
        credentials=_credentials(document.get("credentials")),
    )


def resolve_credentials(profile: LiveAccountProfile) -> Mapping[str, Secret]:
    """Read every variable the profile names, as connector keyword arguments.

    An unset or blank variable is refused by *name*. Echoing what was found
    would put a live credential into a log the moment a deployment exported
    the wrong one.
    """

    resolved: dict[str, Secret] = {}
    missing: list[str] = []
    for field, keyword in _CREDENTIAL_KEYWORDS.items():
        variable = profile.credentials.get(field)
        if variable is None:
            continue
        value = os.environ.get(variable)
        if value is None or not value.strip():
            missing.append(variable)
            continue
        resolved[keyword] = Secret(value)
    if missing:
        raise LiveCredentialError(
            "these environment variables are unset or empty: " + ", ".join(sorted(missing))
        )
    return MappingProxyType(resolved)


def _credentials(value: object) -> Mapping[str, str]:
    if not isinstance(value, dict):
        raise LiveConfigError("account profile credentials must be an object")
    unknown = sorted(set(value) - set(_CREDENTIAL_KEYWORDS))
    if unknown:
        raise LiveConfigError(f"unknown account profile credential field: {unknown[0]}")
    for required in _REQUIRED_CREDENTIAL_FIELDS:
        if required not in value:
            raise LiveConfigError(f"account profile credentials requires {required}")
    references = {}
    for field, variable in value.items():
        name = _text(variable, f"account profile credential {field}")
        if not _ENV_NAME.match(name):
            raise LiveConfigError(
                f"account profile credential {field} must name an environment variable, "
                f"not {name!r}"
            )
        references[field] = name
    return MappingProxyType(references)


def _text(value: object, label: str) -> str:
    if type(value) is not str or not value.strip():
        raise LiveConfigError(f"{label} must be a non-empty string")
    return value


__all__ = ["LiveAccountProfile", "load_live_account_profile", "resolve_credentials"]

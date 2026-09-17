"""Binding one account profile's environment-variable names to secret values.

This is the one place in Ohlryn that reads the environment, and it is outside
``ohlryn.live`` on purpose: a connector that resolved its own credentials would
keep working on the machine that happens to export the right names and bind the
package to one deployment. The bot document names the variables; this module
reads them and hands the results on as ``Secret`` values.

A resolved value never travels further than the connector constructor. It is
not stored on the profile, not put in a refusal message, and not printable:
``Secret`` has no string form that discloses its contents.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from types import MappingProxyType

from ohlryn.application.live.errors import LiveConfigError, LiveCredentialError
from ohlryn.live import Secret

_ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
# The keyword each credential reference becomes when the connector is built.
# The bot document closes its credential object, so this mapping is the whole
# vocabulary rather than a prefix convention a document could extend.
#: Which document field names which connector keyword. A venue that spells
#: its credentials differently gets its own entries rather than borrowing
#: another venue's: an operator copying from KIS's documentation should find
#: the words they read there, and a brokerage account number is not a
#: passphrase however similarly it is handled.
_CREDENTIAL_KEYWORDS = {
    "api_key_env": "api_key",
    "secret_key_env": "secret_key",
    "passphrase_env": "passphrase",
    "app_key_env": "app_key",
    "app_secret_env": "app_secret",
    "account_no_env": "account_no",
    "hts_id_env": "hts_id",
}


def resolve_credentials(envs: Mapping[str, str]) -> Mapping[str, Secret]:
    """Read every variable a document names, as connector keyword arguments.

    An unset or blank variable is refused by *name*. Echoing what was found
    would put a live credential into a log the moment a deployment exported
    the wrong one.
    """

    resolved: dict[str, Secret] = {}
    missing: list[str] = []
    for field, keyword in _CREDENTIAL_KEYWORDS.items():
        variable = envs.get(field)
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


def _text(value: object, label: str) -> str:
    if type(value) is not str or not value.strip():
        raise LiveConfigError(f"{label} must be a non-empty string")
    return value


__all__ = ["resolve_credentials"]

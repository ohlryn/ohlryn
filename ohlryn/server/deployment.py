"""Turning a manifest's serving block into the transport a run attaches.

This is where the two halves meet. The manifest says which port to bind and
which environment holds the credentials; the run holds the state the screen
reads. Neither can assemble the other: the trading layers must not know a
transport exists (`test_trading_layers_never_depend_on_the_server_transport`),
and the transport must not read a document.

So this lives in the server package and is handed to the run as a callable. The
run calls it once, after the application exists and before the first tick, and
keeps whatever it returns alive for exactly as long as it is alive itself.

**Environment names become values here, and nowhere earlier.** A manifest that
carried a credential would be a manifest nobody can check into anything; a
manifest that carried the name and was resolved by three callers would be three
chances to resolve it differently.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - import shape, not behaviour
    from ohlryn.application.live.config import LiveRunConfig
    from ohlryn.application.live.deploy import ServingSettings
    from ohlryn.application.live.runner import AttachedService, LiveApplication


class CredentialMissing(RuntimeError):
    """A credential the manifest named is not in this process's environment.

    Raised rather than served without it. A console that came up unauthenticated
    because a variable was unset would be the one failure mode nobody notices
    until somebody else does.
    """


def serving_attachment(
    serving: ServingSettings, config: LiveRunConfig
) -> Callable[[LiveApplication], Iterable[AttachedService]]:
    """Build what `run_live_application(attach=...)` wants from one serving block.

    The runtime directory comes from the resolved config rather than the
    manifest, so the API answers for the directory the run actually acquired.
    Restating it in the manifest would let the screen read one directory while
    the run wrote another -- the same answer, about a different bot.

    The reference directory is derived the same way the refresh writes it:
    ``<root>/reference/<runtime id>``, and ``serving.id`` is the runtime id. On
    a server the unit states ``OHLRYN_ROOT``; locally it is the local root.
    """

    from ohlryn.application.root import resolve_ohlryn_root

    reference_root = resolve_ohlryn_root("local", anchor=config.config_path)
    reference_directory = reference_root.reference / serving.id

    def attach(application: LiveApplication) -> Iterable[AttachedService]:
        from ohlryn.server.app import create_app
        from ohlryn.server.service import ApiService

        app = create_app(
            serving.id,
            config.runtime.directory,
            observations=application.observations,
            market=application.market,
            access_token=_credential(serving.token_env),
            basic_username=_credential(serving.username_env),
            basic_password=_credential(serving.password_env),
            allowed_origins=serving.allow_origins,
            operator_writes_enabled=serving.operator_writes,
            bot_config=config.config_path,
            live_config=config.live_path,
            workspace=config.workspace,
            reference_directory=reference_directory,
            current=application.operator_document,
            analyzed_rows=application.analyzed_rows,
            operator_commands=application.operator_command,
        )
        return (ApiService(app, host=serving.host, port=serving.port),)

    return attach


def _credential(name: str | None) -> str | None:
    if name is None:
        return None
    value = os.environ.get(name)
    if not value:
        raise CredentialMissing(f"environment variable {name} is unset or empty")
    return value


__all__ = ["CredentialMissing", "serving_attachment"]

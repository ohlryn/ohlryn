"""Resolve generated state and market data for local projects and servers."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

OHLRYN_ROOT_ENV = "OHLRYN_ROOT"
SERVER_DEFAULT_ROOT = Path("/var/lib/ohlryn")


class OhlrynRootError(ValueError):
    """The configured machine root is unsafe or cannot be resolved."""


@dataclass(frozen=True, slots=True)
class OhlrynRoot:
    """The directories derived from one machine's Ohlryn root."""

    path: Path
    data_override: Path | None = None
    project_storage: bool = False

    @property
    def generated(self) -> Path:
        return self.path / ".ohlryn" if self.project_storage else self.path

    @property
    def data(self) -> Path:
        return self.data_override or self.path / "data"

    @property
    def runtime(self) -> Path:
        return self.generated / "runtime"

    @property
    def reference(self) -> Path:
        return self.generated / "reference"

    @property
    def candidates(self) -> Path:
        return self.generated / "candidates"

    @property
    def deploy_records(self) -> Path:
        return self.generated / "deploy-records"

    def bot_state(self, runtime_id: str) -> Path:
        """The durable directory for one local or deployed bot."""

        return (
            self.generated / "bots" / runtime_id if self.project_storage else self.path / runtime_id
        )


def runtime_id(bot_name: str) -> str:
    """The name one bot's state goes by under a root: its runtime directory,
    its unit and its reference directory all use it."""

    return bot_name.replace("_", "-")


def _generated_bot_root(anchor: Path) -> Path | None:
    """Recover the storage root from a generated local bot document's location."""

    location = Path(anchor).resolve()
    bot_directory = location if location.is_dir() else location.parent
    bots = bot_directory.parent
    state = bots.parent
    if bots.name == "bots" and state.name == ".ohlryn":
        return state.parent
    return None


def resolve_ohlryn_root(
    environment_kind: Literal["local", "server"],
    *,
    override: Path | None = None,
    environment: Mapping[str, str] | None = None,
    home: Path | None = None,
    anchor: Path | None = None,
) -> OhlrynRoot:
    """Resolve the root for a local tool or a process running on a server.

    An explicit command input wins over ``OHLRYN_ROOT``, followed by a local
    project's ``[paths].root``. Other strategy projects default to
    ``.ohlryn/``; legacy local work uses the XDG data convention. Server state
    follows the FHS convention.
    """

    from ohlryn.project import find_project

    values = os.environ if environment is None else environment
    project = find_project(anchor or Path.cwd()) if environment_kind == "local" else None
    generated_root = (
        _generated_bot_root(anchor)
        if environment_kind == "local" and anchor is not None and project is None
        else None
    )
    stated = values.get(OHLRYN_ROOT_ENV)
    if override is not None:
        path = Path(override)
    elif stated is not None:
        if not stated.strip():
            raise OhlrynRootError(f"{OHLRYN_ROOT_ENV} must not be empty")
        path = Path(stated)
    elif environment_kind == "local" and project is not None and project.storage_root is not None:
        path = project.storage_root
    elif environment_kind == "local" and generated_root is not None:
        path = generated_root
    elif environment_kind == "local":
        path = (
            project.root / ".ohlryn"
            if project is not None
            else (Path.home() if home is None else Path(home)) / ".local" / "share" / "ohlryn"
        )
    elif environment_kind == "server":
        path = SERVER_DEFAULT_ROOT
    else:  # pragma: no cover - Literal callers; defensive at runtime
        raise OhlrynRootError(f"unknown Ohlryn environment: {environment_kind}")
    if not path.is_absolute():
        raise OhlrynRootError(f"{OHLRYN_ROOT_ENV} must be an absolute path: {path}")
    if path == Path(path.anchor):
        raise OhlrynRootError(f"{OHLRYN_ROOT_ENV} must not be the filesystem root: {path}")
    data_override = None
    if project is not None:
        data_override = project.data
        if data_override is None and project.storage_root is None:
            data_override = project.root / "data"
    project_storage = environment_kind == "local" and (
        (project is not None and project.storage_root is not None) or generated_root is not None
    )
    return OhlrynRoot(path, data_override, project_storage)


__all__ = [
    "OHLRYN_ROOT_ENV",
    "SERVER_DEFAULT_ROOT",
    "OhlrynRoot",
    "OhlrynRootError",
    "resolve_ohlryn_root",
    "runtime_id",
]

"""What one live process is, stated in one document.

A live run config is deliberately narrower than the shared backtest/live target
contract in ``spec/shared-backtest-live-config.md``. That contract owns strategy
*meaning* across two modes -- fingerprints, schedules, deployment targets -- and
has no runtime behind it. This one owns only what a running process needs and
no other contract states: which strategies to drive, where durable state lives,
how often a tick fires, which account profile to bind, and whether order writes
are opened at all.

Where a field already has a published spelling it keeps it: the account profile
is a ``LiveAccountProfile`` document, and the release lock is the generated
``release.lock`` projection. Nothing here restates their content.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from ohlryn.application.live.documents import require_exact_schema_version
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.config import parse_jsonc

SCHEMA_VERSION = 1

#: The two order modes. ``disabled`` is not a default a caller may drift out of
#: by editing one field: opening writes needs this *and* the CLI's own opt-in
#: *and* a verified release lock.
ORDER_MODES = ("disabled", "enabled")

_TOP_LEVEL_FIELDS = frozenset(
    {
        "schema_version",
        "workspace",
        "runtime",
        "account",
        "connector",
        "venue",
        "strategies",
        "orders",
        "plugins",
    }
)
_RUNTIME_FIELDS = frozenset({"directory", "tick_interval_seconds"})
_ACCOUNT_FIELDS = frozenset({"profile"})
_ORDER_FIELDS = frozenset({"mode", "release_lock"})
_VENUE_FIELDS = frozenset({"testnet"})
_PLUGIN_FIELDS = frozenset({"repository", "event_sink"})
_STRATEGY_FIELDS = frozenset({"strategy_id", "strategy", "instrument_ids"})
_STRATEGY_SOURCE_FIELDS = frozenset({"loader", "params"})


@dataclass(frozen=True, slots=True)
class LiveStrategyDeclaration:
    """One strategy this process drives, and the plugin reference that supplies it."""

    strategy_id: str
    loader: str
    params: Mapping[str, Any]
    instrument_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class LiveRuntimeSettings:
    """Where durable state lives and how often the scheduler fires."""

    directory: Path
    tick_interval_seconds: float


@dataclass(frozen=True, slots=True)
class LiveOrderSettings:
    """The config half of the order gate."""

    mode: str
    release_lock: Path | None

    @property
    def requested(self) -> bool:
        return self.mode == "enabled"


@dataclass(frozen=True, slots=True)
class LiveRunConfig:
    """One resolved live run, with every declared path made absolute."""

    schema_version: int
    config_path: Path
    workspace: Path | None
    runtime: LiveRuntimeSettings
    account_profile: Path
    connector: str | None
    testnet: bool
    strategies: tuple[LiveStrategyDeclaration, ...]
    orders: LiveOrderSettings
    repository: str | None
    event_sink: str | None


def load_live_run_config(
    path: Path,
    *,
    runtime_directory: Path | None = None,
    workspace: Path | None = None,
) -> LiveRunConfig:
    """Read one live run config, resolving its paths against its own location.

    A config that names its inputs relatively is the same run wherever it is
    checked out, so relative references resolve against the config file rather
    than against the working directory the command happened to start in.
    """

    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise LiveConfigError(f"cannot read live config {path}: {exc}") from exc

    document = _require_object(parse_jsonc(text), "live config")
    unknown = sorted(set(document) - _TOP_LEVEL_FIELDS)
    if unknown:
        raise LiveConfigError(f"unknown live config field: {unknown[0]}")
    require_exact_schema_version(
        document.get("schema_version"),
        expected=SCHEMA_VERSION,
        label="live config",
        error=LiveConfigError,
    )

    root = path.parent.resolve()
    repository, event_sink = _plugins(document.get("plugins"))

    return LiveRunConfig(
        schema_version=SCHEMA_VERSION,
        config_path=path.resolve(),
        workspace=_workspace(workspace, document.get("workspace"), root),
        runtime=_runtime(document.get("runtime"), root, runtime_directory),
        account_profile=_account_profile(document.get("account"), root),
        connector=(
            None
            if document.get("connector") is None
            else _require_plugin_reference(document["connector"], "live config connector")
        ),
        testnet=_testnet(document.get("venue")),
        strategies=_strategies(document.get("strategies")),
        orders=_orders(document.get("orders"), root),
        repository=repository,
        event_sink=event_sink,
    )


def _workspace(override: Path | None, declared: object, root: Path) -> Path | None:
    if override is not None:
        return override.resolve()
    if declared is None:
        return None
    return _resolve(root, _require_text(declared, "live config workspace"))


def _runtime(value: object, root: Path, override: Path | None) -> LiveRuntimeSettings:
    if value is None:
        raise LiveConfigError("live config requires runtime")
    settings = _require_object(value, "live config runtime")
    _reject_unknown(settings, _RUNTIME_FIELDS, "live config runtime")
    if "directory" not in settings:
        raise LiveConfigError("live config runtime requires directory")
    directory = (
        override.resolve()
        if override is not None
        else _resolve(root, _require_text(settings["directory"], "live config runtime directory"))
    )
    interval = settings.get("tick_interval_seconds", 5)
    if type(interval) is bool or not isinstance(interval, (int, float)) or interval <= 0:
        raise LiveConfigError("live config runtime tick_interval_seconds must be a positive number")
    return LiveRuntimeSettings(directory=directory, tick_interval_seconds=float(interval))


def _account_profile(value: object, root: Path) -> Path:
    if value is None:
        raise LiveConfigError("live config requires account")
    account = _require_object(value, "live config account")
    _reject_unknown(account, _ACCOUNT_FIELDS, "live config account")
    if "profile" not in account:
        raise LiveConfigError("live config account requires profile")
    return _resolve(root, _require_text(account["profile"], "live config account profile"))


def _testnet(value: object) -> bool:
    """Whether this run asks its venue for a rehearsal endpoint.

    Stated by the run rather than by the account profile: ``LiveAccountProfile``
    is a published closed contract that has no such field, and inventing one
    would fork a schema this package only consumes.
    """

    if value is None:
        return False
    venue = _require_object(value, "live config venue")
    _reject_unknown(venue, _VENUE_FIELDS, "live config venue")
    requested = venue.get("testnet", False)
    if type(requested) is not bool:
        raise LiveConfigError("live config venue testnet must be true or false")
    return requested


def _strategies(value: object) -> tuple[LiveStrategyDeclaration, ...]:
    if not isinstance(value, list) or not value:
        raise LiveConfigError("live config requires a non-empty strategies array")
    declarations = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        entry = _require_object(item, f"live config strategies[{index}]")
        _reject_unknown(entry, _STRATEGY_FIELDS, f"live config strategies[{index}]")
        strategy_id = _require_text(entry.get("strategy_id"), "strategy_id")
        if strategy_id in seen:
            raise LiveConfigError(f"live config repeats strategy_id {strategy_id!r}")
        seen.add(strategy_id)
        instruments = entry.get("instrument_ids")
        if not isinstance(instruments, list) or not instruments:
            raise LiveConfigError(f"strategy {strategy_id!r} requires a non-empty instrument_ids")
        if len(set(instruments)) != len(instruments):
            raise LiveConfigError(f"strategy {strategy_id!r} repeats an instrument")
        source = _require_object(entry.get("strategy"), f"strategy {strategy_id!r} strategy")
        _reject_unknown(source, _STRATEGY_SOURCE_FIELDS, f"strategy {strategy_id!r} strategy")
        declarations.append(
            LiveStrategyDeclaration(
                strategy_id=strategy_id,
                loader=_require_plugin_reference(
                    source.get("loader"), f"strategy {strategy_id!r} loader"
                ),
                params=MappingProxyType(
                    dict(
                        _require_object(
                            source.get("params", {}), f"strategy {strategy_id!r} params"
                        )
                    )
                ),
                instrument_ids=tuple(
                    _require_text(instrument, f"strategy {strategy_id!r} instrument")
                    for instrument in instruments
                ),
            )
        )
    return tuple(declarations)


def _orders(value: object, root: Path) -> LiveOrderSettings:
    if value is None:
        return LiveOrderSettings(mode="disabled", release_lock=None)
    orders = _require_object(value, "live config orders")
    _reject_unknown(orders, _ORDER_FIELDS, "live config orders")
    mode = orders.get("mode", "disabled")
    if mode not in ORDER_MODES:
        raise LiveConfigError(f"live config orders mode must be one of {list(ORDER_MODES)}")
    declared_lock = orders.get("release_lock")
    lock = (
        None
        if declared_lock is None
        else _resolve(root, _require_text(declared_lock, "live config orders release_lock"))
    )
    if mode == "enabled" and lock is None:
        raise LiveConfigError("live config orders mode 'enabled' requires release_lock")
    return LiveOrderSettings(mode=mode, release_lock=lock)


def _plugins(value: object) -> tuple[str | None, str | None]:
    """The optional adapter references, validated as one block rather than twice."""

    if value is None:
        return None, None
    plugins = _require_object(value, "live config plugins")
    _reject_unknown(plugins, _PLUGIN_FIELDS, "live config plugins")
    if not plugins:
        raise LiveConfigError("live config plugins must name at least one adapter")
    return tuple(  # type: ignore[return-value]
        None
        if plugins.get(name) is None
        else _require_plugin_reference(plugins[name], f"live config plugins {name}")
        for name in ("repository", "event_sink")
    )


def _resolve(root: Path, declared: str) -> Path:
    candidate = Path(declared)
    return candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()


def _reject_unknown(document: Mapping[str, object], allowed: frozenset[str], label: str) -> None:
    unknown = sorted(set(document) - allowed)
    if unknown:
        raise LiveConfigError(f"unknown {label} field: {unknown[0]}")


def _require_object(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise LiveConfigError(f"{label} must be an object")
    return value


def _require_text(value: object, label: str) -> str:
    if type(value) is not str or not value.strip():
        raise LiveConfigError(f"{label} must be a non-empty string")
    return value


def _require_plugin_reference(value: object, label: str) -> str:
    reference = _require_text(value, label)
    module, separator, attribute = reference.partition(":")
    if not separator or not module.strip() or not attribute.strip():
        raise LiveConfigError(f"{label} must be spelled 'module.path:attribute', not {reference!r}")
    return reference


__all__ = [
    "ORDER_MODES",
    "SCHEMA_VERSION",
    "LiveOrderSettings",
    "LiveRunConfig",
    "LiveRuntimeSettings",
    "LiveStrategyDeclaration",
    "load_live_run_config",
]

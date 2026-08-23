"""Answering for a live run without starting one.

The value of this command is entirely in what it refuses to do. It assembles
the run -- config, account profile, credential binding, venue, strategies,
release lock, order gate -- and then stops, so every refusal a live process
would reach in its first second is reachable without a socket, an order, or a
production window.

It prints environment-variable *names* and never their values. A preflight that
echoed what it resolved would be the easiest place in the system to leak a key.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

from ohlryn.application.live.composition import LiveComposition, compose_live_run
from ohlryn.application.live.config import LiveRunConfig
from ohlryn.application.live.errors import LiveConfigError
from ohlryn.application.live.release_lock import DEFERRED_CHECKS, PERFORMED_CHECKS


def describe(composition: LiveComposition) -> Iterator[str]:
    """Every line the report prints, in the order a reader needs them."""

    config = composition.config
    profile = composition.profile

    yield f"config: {_display(config.config_path)}"
    yield (
        f"account: {profile.account_id}  "
        f"{profile.exchange} {profile.market} {profile.position_mode}"
    )
    for field in sorted(profile.credentials):
        yield f"  credential {field}: ${profile.credentials[field]} resolved"
    yield f"venue: {composition.venue_reference} -> {composition.venue.name}"
    yield f"  {_endpoint(composition)}"
    yield f"runtime: {_display(config.runtime.directory)}"
    yield f"  tick every {config.runtime.tick_interval_seconds:g}s"
    yield f"  checkpoint {_repository_label(config)}"
    yield f"  events {_event_sink_label(config)}"

    for declaration in config.strategies:
        yield f"strategy {declaration.strategy_id!r} -> {declaration.loader}"
        yield f"  instruments {', '.join(declaration.instrument_ids)}"

    yield from _release(composition)
    yield f"orders: {composition.gate.summary}"
    for reason in composition.gate.reasons:
        yield f"  closed because {reason}"


def _release(composition: LiveComposition) -> Iterator[str]:
    lock = composition.release_lock
    if lock is None:
        yield "release lock: none declared"
        return
    # A lock exists only where the config declared its path, so this is
    # narrowing rather than a second case -- but not an assert, which `python -O`
    # would drop, on the one path an operator reads before enabling orders.
    declared = composition.config.orders.release_lock
    if declared is None:  # pragma: no cover - the loader binds the two together
        raise LiveConfigError("a release lock was read but the config declares no path to it")
    yield f"release lock: {_display(declared)}"
    yield f"  verified run {lock.source_run_id} on Ohlryn {lock.engine_package_version}"
    # Printed because nothing in a lock names an account, a config or a
    # strategy, so this check cannot bind the release to this run. An operator
    # comparing these against the release they meant to run is the only binding
    # available until the resolved-bundle preflight exists.
    yield f"  semantic fingerprint {lock.semantic_fingerprint}"
    yield f"  strategy source fingerprint {lock.strategy_source_fingerprint}"
    yield f"  strategy config fingerprint {lock.strategy_config_fingerprint}"
    for check in PERFORMED_CHECKS:
        yield f"  checked: {check}"
    for check in DEFERRED_CHECKS:
        yield f"  not checked: {check}"


def _endpoint(composition: LiveComposition) -> str:
    """Which endpoint family this run reaches, and whether that is confirmed.

    Asking is not the same as being on one. A connector that takes arbitrary
    keywords can accept ``testnet`` and report nothing, so a request that cannot
    be confirmed says so rather than being reported as a fact.
    """

    if not composition.config.testnet:
        return "no testnet requested: this run reaches the venue's own default endpoint"
    if composition.testnet_confirmed:
        return "testnet endpoint requested, and the connector confirms it is on one"
    return (
        "testnet endpoint requested, but this connector does not report which "
        "endpoint it uses -- confirm it yourself before enabling orders"
    )


def _display(path: Path) -> str:
    """A path as the reader is standing: relative when it is under them.

    Every declared path is resolved before it is used, so printing the resolved
    form would put this machine's home directory in a report meant to be pasted
    into an issue. A path outside the working directory stays absolute, because
    a relative walk up out of it would be less readable, not more.
    """

    try:
        relative = os.path.relpath(path)
    except ValueError:  # pragma: no cover - a different drive on Windows
        return str(path)
    return str(path) if relative.startswith("..") else relative


def _repository_label(config: LiveRunConfig) -> str:
    return config.repository if config.repository is not None else "portable file repository"


def _event_sink_label(config: LiveRunConfig) -> str:
    return config.event_sink if config.event_sink is not None else "portable JSONL event log"


def check_live_config(
    path: Path,
    *,
    runtime_directory: Path | None = None,
    workspace: Path | None = None,
    command_requested_orders: bool = False,
) -> tuple[bool, list[str]]:
    """Assemble the run this config states and report it, without running it.

    Every refusal a caller can cause is answered here as a report rather than
    raised, so the command has one printing path: a config that resolves and
    one that does not are the same shape of answer to the same question.
    """

    from ohlryn.application.live.config import load_live_run_config
    from ohlryn.application.live.errors import LiveApplicationError
    from ohlryn.config import SpecValidationError

    try:
        config = load_live_run_config(
            path, runtime_directory=runtime_directory, workspace=workspace
        )
        composition = compose_live_run(config, command_requested_orders=command_requested_orders)
        # Drained inside the try as well: ``describe`` is a generator, so a
        # refusal raised while rendering would otherwise escape as a traceback
        # from the one function that promises to answer with a report.
        lines = list(describe(composition))
    except (LiveApplicationError, SpecValidationError) as exc:
        return False, [f"config: {_display(path)}", f"  refused: {exc}"]
    return True, lines


__all__ = ["check_live_config", "describe"]

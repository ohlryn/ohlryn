"""Holding what is about to trade against the backtest that verified it.

The verified-run gate used to be a generated document an operator produced with a
separate command and pointed the config at -- which made it a step to forget on
the way to a deployment, and a safety control that depends on somebody
remembering is a bad safety control.

So there is no document. A strategy names the backtest run that verified it, and
this recomputes the strategy's resolved components and compares them with what
that run attested. A strategy whose source, parameters, instruments, margin,
requirements or calendar have moved since resolves differently and does not
match. Nothing to generate, nothing to keep in step, and the artifact is one the
operator already produced.

**What this still does not prove.** ``spec/shared-backtest-live-config.md``
describes a projection preflight over three inputs: the run artifact, an engine
build receipt and a verification receipt. Ohlryn publishes the first and has no
artifact for the other two, so "this run was verified" means "an operator
pointed at a run they verified" rather than a receipt chain saying so. That
limit is reported rather than implied away.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from ohlryn import __version__
from ohlryn.application.live.errors import LiveVerificationError
from ohlryn.application.live.fingerprints import resolve_fingerprints
from ohlryn.application.live.shared_config import SharedStrategyConfig

logger = logging.getLogger("ohlryn.live")

#: What binding a strategy to its verified run proves, in the order it is
#: proved. Reported by ``live doctor`` so an operator reads what was checked
#: rather than assuming it.
PERFORMED_CHECKS = (
    "the run manifest parses and names this strategy",
    "the engine that produced the run is the engine about to run",
    "the strategy source resolves to the digest that run attested",
    "the resolved components and their aggregate are recomputed from this document",
)

#: What it does not. Named for the same reason.
DEFERRED_CHECKS = (
    "no engine build receipt or verification receipt is read, so 'verified' means "
    "an operator pointed at a run they verified",
    "nothing binds the run to the account this process trades on",
)


def require_verified(strategies: tuple[SharedStrategyConfig, ...], workspace: Path | None) -> None:
    """Refuse to open orders unless every strategy still matches its verified run.

    Every strategy, not any: a process that traded three strategies on the
    strength of one being verified would be trading two that were not.
    """

    for shared in strategies:
        if shared.verified_run is None:
            raise LiveVerificationError(
                f"strategy {shared.strategy_id!r} names no verified_run, so this run has "
                "nothing to hold it against; point it at the backtest that verified it, or "
                "run with orders disabled"
            )
        _require_match(shared, workspace)


def _require_match(shared: SharedStrategyConfig, workspace: Path | None) -> None:
    assert shared.verified_run is not None  # noqa: S101 - narrowed by the caller
    manifest = _manifest(shared.verified_run)
    ran_on = _text(manifest, "engine_version", shared)
    if ran_on != __version__:
        raise LiveVerificationError(
            f"strategy {shared.strategy_id!r} was verified by Ohlryn {ran_on} and this is "
            f"Ohlryn {__version__}; a run verified by one engine is not verified for another"
        )
    attested = manifest.get("strategy_fingerprints")
    if not isinstance(attested, dict):
        raise LiveVerificationError(
            f"the run that verified strategy {shared.strategy_id!r} attests no strategies"
        )
    ran = attested.get(shared.strategy_id)
    if ran is None:
        raise LiveVerificationError(
            f"the run named by strategy {shared.strategy_id!r} attested {sorted(attested)}; "
            "a strategy cannot be verified by a run that did not run it"
        )
    fingerprints = resolve_fingerprints(shared, workspace)
    if ran != fingerprints.source_only:
        raise LiveVerificationError(
            f"strategy {shared.strategy_id!r} was verified as {ran} and now resolves to "
            f"{fingerprints.source_only}; it changed after the run that verified it, so "
            "back-test what is about to trade and point verified_run at that"
        )
    logger.info(
        "strategy %s matches the run that verified it (semantic %s)",
        shared.strategy_id,
        fingerprints.semantic,
    )


def _manifest(artifact: Path) -> dict[str, Any]:
    path = artifact / "manifest.json"
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise LiveVerificationError(
            f"cannot read the verified run's manifest {path}: {exc}"
        ) from exc
    try:
        document = json.loads(text)
    except ValueError as exc:
        raise LiveVerificationError(
            f"the verified run's manifest {path} is not JSON: {exc}"
        ) from exc
    if not isinstance(document, dict):
        raise LiveVerificationError(f"the verified run's manifest {path} must be an object")
    return document


def _text(manifest: dict[str, Any], field: str, shared: SharedStrategyConfig) -> str:
    value = manifest.get(field)
    if type(value) is not str or not value:
        raise LiveVerificationError(
            f"the run that verified strategy {shared.strategy_id!r} states no {field}"
        )
    return value


__all__ = ["DEFERRED_CHECKS", "PERFORMED_CHECKS", "require_verified"]

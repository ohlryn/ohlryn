"""Publishing a finished allocation run as the same artifact a candle run writes.

The reporting half landed first: an allocation run could already be *rendered*
through the canonical model. What it could not do was leave a receipt -- the run
printed its numbers and kept nothing, so `ohlryn report` had nothing to open and
no run could be pointed at afterwards as evidence of how a strategy did.

Everything here mirrors `ohlryn.backtest.engine.artifact`, deliberately. The two
engines produce different runs; what they attest is the same thing, and a
second vocabulary for it would be a second answer to "what happened".

What is not mirrored is what this engine does not have. It charges commission
and no funding, and it takes no slippage that is not already inside the fill
price it records -- so costs carry commission alone. It forms no order to be
accepted or rejected, and it has no leverage to be liquidated at, so both of
those datasets say they do not apply rather than reporting zero.
"""

from __future__ import annotations

import hashlib
import inspect
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ohlryn._validation import SpecValidationError
from ohlryn.backtest.allocation.engine import AllocationBacktester
from ohlryn.backtest.allocation.models import AllocationRun
from ohlryn.backtest.allocation.report import COMMISSION_COMPONENT
from ohlryn.backtest.allocation.spec import AllocationSpec
from ohlryn.backtest.allocation.trades import round_trips
from ohlryn.backtest.artifact_equity import utc_microsecond_column
from ohlryn.backtest.artifacts import (
    ArtifactDataset,
    ArtifactEquityColumns,
    LocalRunArtifactStore,
    RunArtifact,
    RunManifest,
    current_build_attestation,
)


class AllocationArtifactError(RuntimeError):
    """Every reason a finished allocation run could not be published."""


@dataclass(frozen=True, slots=True)
class AllocationRunPublication:
    """The published artifact and where it landed."""

    artifact: RunArtifact
    artifact_path: Path


def publish_allocation_run(
    engine: AllocationBacktester,
    run: AllocationRun,
    *,
    spec: AllocationSpec,
    output_root: Path,
    run_id: str | None = None,
    created_at: datetime | None = None,
) -> AllocationRunPublication:
    """Publish one finished allocation run as an immutable canonical artifact.

    Args:
        engine: the loop that produced `run`. Provenance is read off it -- the
            prices it loaded, the strategy it held -- rather than supplied, so
            the datasets and the fingerprints attesting them cannot come from
            two different runs. The candle side states the same reason.
        run: what that engine returned.
        spec: what this run declared it was. Held against the manifest before
            anything is written.
        output_root: the store root a new run directory is created under.
        run_id: this run's name, generated when unstated.
        created_at: the artifact's own timestamp, not a measurement of the
            period the run walked -- that lives in the spec.

    Raises:
        AllocationArtifactError: for every reason the run could not be published.
    """

    if not isinstance(spec, AllocationSpec):
        raise AllocationArtifactError(
            "an allocation artifact is published against an AllocationSpec"
        )
    if not len(run.equity_curve):
        raise AllocationArtifactError("an allocation run publishes at least one equity observation")

    resolved_run_id = run_id if run_id is not None else f"alloc-{secrets.token_hex(8)}"
    moment = created_at if created_at is not None else datetime.now(UTC)

    try:
        manifest = RunManifest(
            run_id=resolved_run_id,
            created_at=moment,
            spec=spec,
            strategy_fingerprints={spec.strategy: _strategy_fingerprint(engine)},
            data_fingerprints=_data_fingerprints(engine, spec.universe),
            build_attestation=current_build_attestation(),
        )
        artifact = RunArtifact(
            manifest,
            trades=ArtifactDataset.present(_trade_records(resolved_run_id, run)),
            equity=_equity_columns(run),
            costs=ArtifactDataset.present(_cost_records(resolved_run_id, run)),
            liquidations=ArtifactDataset.not_applicable(_NO_LIQUIDATIONS),
            orders=ArtifactDataset.not_applicable(_NO_ORDERS),
        )
    except SpecValidationError as exc:
        # The canonical vocabulary is narrower than what a run holds, so a run
        # can produce observations the artifact refuses. That is a publishing
        # failure rather than a foreign error escaping this call.
        raise AllocationArtifactError(f"the run cannot be recorded canonically: {exc}") from exc
    try:
        artifact_path = LocalRunArtifactStore(output_root).write(artifact)
    except (OSError, SpecValidationError, RuntimeError) as exc:
        raise AllocationArtifactError(f"could not publish run artifact: {exc}") from exc
    return AllocationRunPublication(artifact, artifact_path)


def _strategy_fingerprint(engine: AllocationBacktester) -> str:
    """Attest the strategy by the source that decided the weights.

    The class, not the name a document wrote: two documents naming the same
    strategy differently still ran the same code, and one name over two
    definitions would attest a source that decided only some of the weights.
    """

    strategy = engine._strategy
    source = f"{type(strategy).__module__}.{type(strategy).__qualname__}"
    try:
        body = inspect.getsource(type(strategy))
    except (OSError, TypeError):
        # A strategy defined somewhere with no readable source -- a REPL, an
        # exec'd string -- is attested by its identity alone rather than
        # refused: the run happened, and a digest of a name is still a digest
        # of what this artifact claims ran.
        body = ""
    return hashlib.sha256(f"ohlryn-allocation-strategy:{source}:{body}".encode()).hexdigest()


def _data_fingerprints(engine: AllocationBacktester, universe: tuple[str, ...]) -> dict[str, str]:
    """Attest each symbol by the prices the run actually read for it."""

    fingerprints: dict[str, str] = {}
    for symbol in sorted(universe):
        frame = engine._price_data.get(symbol)
        if frame is None:
            raise AllocationArtifactError(
                f"cannot attest {symbol}: the run loaded no prices for it"
            )
        digest = hashlib.sha256()
        digest.update(f"ohlryn-allocation-prices:{symbol}:".encode())
        digest.update(pd.util.hash_pandas_object(frame, index=True).values.tobytes())
        fingerprints[symbol] = digest.hexdigest()
    return fingerprints


_NO_LIQUIDATIONS = "an allocation run holds a cash portfolio with nothing to force-close"
_NO_ORDERS = "an allocation run fills a target weight at a session price, forming no order"


def _trade_records(run_id: str, run: AllocationRun) -> list[dict[str, Any]]:
    return [
        {
            "trade_id": f"{run_id}-trade-{index:06d}",
            "instrument_id": trade.instrument_id,
            # Long only: this engine has no way to open a short.
            "side": "long",
            "quantity": float(trade.quantity),
            "entry_execution_price": float(trade.entry_execution_price),
            "entry_time": _timestamp(trade.opened_at),
            "exit_time": _timestamp(trade.closed_at),
            "initial_quantity": float(trade.initial_quantity),
            "initial_entry_price": float(trade.initial_entry_price),
            # Written as null rather than omitted: "this position stated no
            # risk" is an answer, and an omitted key could not be told from a
            # producer that records no stops at all.
            "initial_stop_loss": None,
            "gross_pnl": float(trade.gross_pnl),
            "net_pnl": float(trade.net_pnl),
            "exit_reason": "rebalance",
        }
        for index, trade in enumerate(round_trips(run.rebalances))
    ]


def _equity_columns(run: AllocationRun) -> ArtifactEquityColumns:
    """The session marks as stored columns. This engine marks closes only and
    banks no capital separately, so it states neither optional mark."""

    return ArtifactEquityColumns(
        timestamps=utc_microsecond_column(run.equity_curve["date"].tolist()),
        equity=run.equity_curve["equity"].to_numpy(dtype=np.float64),
    )


def _cost_records(run_id: str, run: AllocationRun) -> list[dict[str, Any]]:
    """Commission only. Slippage is already inside the price each fill records,
    and this engine charges no funding."""

    return [
        {
            "event_id": f"{run_id}-cost-{index:06d}",
            "timestamp": _timestamp(rebalance.execution_at),
            "component": COMMISSION_COMPONENT,
            "amount": float(rebalance.commission),
        }
        for index, rebalance in enumerate(run.rebalances)
    ]


def _timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


__all__ = [
    "AllocationArtifactError",
    "AllocationRunPublication",
    "publish_allocation_run",
]
